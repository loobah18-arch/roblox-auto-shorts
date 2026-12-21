#!/usr/bin/env python3
"""
Anti-Copyright Anime Video Slicer & Compositor for Bhaloo Ji Channel.
Transforms raw anime episodes into high-retention 9:16 Shorts
and stitches multi-part episodes into cohesive long-form videos.

Techniques for Content-ID Bypass & High Visual Appeal:
1. Rapid dynamic slicing (cuts strictly <= 4.2s).
2. Aesthetic 9:16 canvas: Blurred motion background + crisp foreground card with subtle glow.
3. Top Header Bar: Series title + Episode name + Part badge.
4. Subtle Ken Burns zoom drift (1.05x-1.10x) and gentle cinematic film color grade.
5. Alternating subtle horizontal mirror on action scenes.
6. Audio transformation: Dominant voiceover + copyright-clean BGM; raw anime audio ducked to -28dB.
7. Word-by-word dynamic ASS karaoke subtitles.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

WORKSPACE_DIR = Path(__file__).resolve().parent.parent
OUTPUT_DIR = WORKSPACE_DIR / "output"
CACHE_DIR = WORKSPACE_DIR / "cache"
BGM_DIR = WORKSPACE_DIR / "assets" / "bgm"
DEFAULT_BGM_PATH = BGM_DIR / "punch_deck_ethereal.mp3"

# Royalty-free BGM library with mood/genre classification
BGM_LIBRARY = {
    "recapkun":     "punch_deck_ethereal.mp3",               # Signature Anime Recap track (Punch Deck - Ethereal, CC-BY)
    "ethereal":     "punch_deck_ethereal.mp3",               # Punch Deck - Ethereal
    "flashbacks":   "craspore_flashbacks_slowed.mp3",        # CRASPORE - Flashbacks (Slowed)
    "aerohead":     "aerohead_fragments_recap.mp3",          # Iconic Recap ambient track (AERØHEAD - Fragments)
    "mystery":      "movie_recap_mystery_the_complex.mp3",   # Iconic Movie Recap mystery synth (Kevin MacLeod - The Complex)
    "investigation":"movie_recap_investigation_crypto.mp3",  # Driving investigative suspense beat (Kevin MacLeod - Crypto)
    "phonk":        "cradles.mp3",                           # Viral hype / urban explainer track (Sub Urban - Cradles)
    "action":       "cinematic_suspense_thriller.mp3",       # High-action battles & reveals
    "drone":        "cinematic_suspense_drone.mp3",          # Tense build-up moments
    "emotional":    "sad_cinematic_piano.mp3",               # Tragic / emotional scenes
    "atmospheric":  "dreamy_night_drift.mp3",                # Discovery / quiet moments
    "lofi":         "lofi_chill_beats.mp3",                  # Light intro scenes
    "dark":         "malevolent_shrine_sukuna.mp3",          # Villain / horror moments
    "cozy":         "cozy_cafe_guitar.mp3",                  # Slice-of-life / training
    "snowfall":     "snowfall_calm_aesthetic.mp3",           # Sad / reflective moments
}

# Per-series default BGM mapping (RecapKun AERØHEAD by default)
SERIES_BGM_MAP = {
    "demon-slayer":      "recapkun",
    "jujutsu-kaisen":    "recapkun",
    "mystery-recap":     "mystery",
    "movie-recap":       "mystery",
    "default":           "recapkun",
}


def pick_bgm_for_episode(series_id: str | None = None, mood: str | None = None) -> Path:
    """
    Auto-select a royalty-free BGM track based on series or explicit mood.
    Falls back to the RecapKun default aerohead_fragments_recap.mp3.
    """
    if mood and mood in BGM_LIBRARY:
        track = BGM_LIBRARY[mood]
    elif series_id and series_id in SERIES_BGM_MAP:
        track = BGM_LIBRARY[SERIES_BGM_MAP[series_id]]
    else:
        track = BGM_LIBRARY[SERIES_BGM_MAP["default"]]
    path = BGM_DIR / track
    return path if path.exists() else DEFAULT_BGM_PATH


def log(msg: str) -> None:
    print(f"[anime_video_engine] {msg}", flush=True)


# ---------------------------------------------------------------------------
# Round-face stickman in-scene overlay.
# The stickman stands inside the anime footage next to the tracked character
# (following their motion), waving/poking at them, instead of sitting in a
# corner. One shared drawn loop (stickman_overlay.py) is stream-looped;
# per-clip phase/position come from motion_tracker focal points.
# Disable with STICKMAN_OVERLAY=0.
# ---------------------------------------------------------------------------
STICKMAN_LOOP_VERSION = "v1"


def _stickman_pattern():
    """Image2 pattern of the drawn stickman loop (cached under cache/), or None."""
    if os.environ.get("STICKMAN_OVERLAY", "1") == "0":
        return None
    try:
        from stickman_overlay import FPS, LOOP_SECONDS, generate_stickman_frames
    except Exception as err:
        log(f"Stickman overlay unavailable ({err}); rendering without him.")
        return None
    frames_dir = CACHE_DIR / f"stickman_loop_{STICKMAN_LOOP_VERSION}"
    expected = FPS * LOOP_SECONDS
    existing = len(list(frames_dir.glob("frame_*.png"))) if frames_dir.exists() else 0
    if existing < expected:
        try:
            log("Drawing round-face stickman loop frames...")
            generate_stickman_frames(frames_dir, seed=7)
        except Exception as err:
            log(f"Stickman frame generation failed ({err}); rendering without him.")
            return None
    return frames_dir / "frame_%04d.png"


def _stickman_loop_seconds() -> float:
    try:
        from stickman_overlay import LOOP_SECONDS
        return float(LOOP_SECONDS)
    except Exception:
        return 36.0


def _stickman_anchors(clip_path, duration: float, start_time: float = 0.0):
    """Resampled focal cx at fractions [0, 1/3, 2/3, 1] plus peak face ratio."""
    try:
        from motion_tracker import extract_motion_trajectory
        info = extract_motion_trajectory(clip_path, duration=duration, samples_per_sec=2, start_time=start_time)
        pts = [float(p[1]) for p in (info.get("trajectory") or [])]
        face_ratio = float(info.get("peak_face_ratio") or 0.0)
    except Exception:
        pts, face_ratio = [], 0.0
    if not pts:
        pts = [0.5]
    idx = [0, len(pts) // 3, (2 * len(pts)) // 3, len(pts) - 1]
    return [pts[i] for i in idx], face_ratio


def _stickman_height(face_ratio: float) -> int:
    """Stickman height (px on a 1080-tall frame) scaled to shot framing."""
    return int(max(240, min(520, round(340 * (0.65 + face_ratio * 7.0)))))


def _stickman_side(mid_center_px: float, out_w: float, parity: int) -> int:
    if mid_center_px > out_w * 0.62:
        return -1
    if mid_center_px < out_w * 0.38:
        return 1
    return 1 if parity % 2 == 0 else -1


def _stickman_x_expr(anchors, center_to_x, stick_w: int, out_w: int, side: int, dur: float) -> str:
    hi = max(4.0, out_w - stick_w - 4)
    xs = [max(4.0, min(hi, center_to_x(cx) - stick_w / 2 + side * stick_w * 0.62)) for cx in anchors]
    ts = [0.0, dur / 3, 2 * dur / 3, float(dur)]
    expr = f"{xs[-1]:.1f}"
    for i in range(2, -1, -1):
        span = max(0.001, ts[i + 1] - ts[i])
        seg = f"({xs[i]:.1f}+({xs[i + 1] - xs[i]:.1f})*max(0\\,min(1\\,(t-{ts[i]:.3f})/{span:.3f})))"
        expr = f"if(lt(t\\,{ts[i + 1]:.3f})\\,{seg}\\,{expr})"
    return expr


def _with_stickman(cmd, filtergraph, pattern, *, height_px, x_expr, y_expr, trim_start=0.0, flip=False):
    """Append the looping stickman as a new input to cmd and overlay it onto
    the [v] output of filtergraph. Returns (cmd, filtergraph) unchanged when
    no pattern is available."""
    if not pattern or "[v]" not in filtergraph:
        return cmd, filtergraph
    try:
        from stickman_overlay import FPS
    except Exception:
        return cmd, filtergraph
    idx = cmd.count("-i")
    cmd.extend(["-stream_loop", "-1", "-framerate", str(FPS), "-i", str(pattern)])
    w = max(2, int(round(height_px * 480 / 560 / 2)) * 2)
    base = filtergraph.rsplit("[v]", 1)[0] + "[vbase]"
    trim = f"trim=start={trim_start:.3f},setpts=PTS-STARTPTS," if trim_start > 0 else ""
    flip_f = "hflip," if flip else ""
    fg = (f"{base};[{idx}:v]{trim}scale={w}:{height_px}:flags=lanczos,{flip_f}format=rgba[stick];"
          f"[vbase][stick]overlay=x='{x_expr}':y='{y_expr}':eof_action=pass[v]")
    return cmd, fg


def download_gdrive_episode(file_id: str, dest_path: str | Path, dry_run: bool = False) -> bool:
    """Download single episode video from Google Drive."""
    dest = Path(dest_path)
    if dest.exists() and dest.stat().st_size > 1024 * 1024:
        log(f"Episode already downloaded at {dest}")
        return True

    if dry_run:
        log(f"[DRY-RUN] Simulating download of GDrive file_id: {file_id} to {dest}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        # Create small dummy file if testing
        if not dest.exists():
            dest.write_text("dummy video")
        return True

    try:
        import gdown
        dest.parent.mkdir(parents=True, exist_ok=True)
        log(f"Downloading episode from Drive (ID: {file_id}) to {dest}...")
        try:
            gdown.download(id=file_id, output=str(dest), quiet=False)
        except Exception:
            url = f"https://drive.google.com/uc?id={file_id}"
            gdown.download(url=url, output=str(dest), quiet=False)
        return dest.exists() and dest.stat().st_size > 0
    except Exception as e:
        log(f"Drive download failed: {e}")
        return False


def build_landscape_ffmpeg_filtergraph(
    has_subtitles: bool = True,
    ass_path: str = "",
    mirror: bool = True,
) -> str:
    """
    Constructs the 16:9 Landscape Fullscreen (1920x1080) anti-copyright FFmpeg filtergraph:
    - Horizontal mirroring (hflip) inverts 2D spatial coordinate maps
    - Filmic color grade: contrast 1.12, saturation 1.15, gamma 0.95
    - Soft cinematic vignette (darkens corners) + unsharp mask + micro temporal noise
    - Bottom-third dynamic ASS karaoke subtitles
    """
    flip_filter = "hflip," if mirror else ""
    filter_chain = (
        f"[0:v]{flip_filter}eq=contrast=1.12:brightness=-0.02:saturation=1.15:gamma=0.95,"
        f"vignette=PI/4.8,unsharp=5:5:0.8:5:5:0.4,"
        f"scale=1920:1080:force_original_aspect_ratio=decrease,"
        f"pad=1920:1080:(ow-iw)/2:(oh-ih)/2,setsar=1"
    )
    if has_subtitles and ass_path:
        escaped_ass = ass_path.replace(":", "\\:").replace("'", "\\'")
        return f"{filter_chain},ass='{escaped_ass}'[v]"
    else:
        return f"{filter_chain}[v]"


def build_fullbleed_ffmpeg_filtergraph(
    has_subtitles: bool = True,
    ass_path: str = "",
    mirror: bool = True,
) -> str:
    """
    Constructs the high-impact Full-Bleed 9:16 vertical FFmpeg filtergraph (Narration Cinema style):
    - 9:16 full-screen crop (1080x1920) filling the entire vertical screen (no blurred borders, no floating cards).
    - Cinematic contrast (1.12), saturation boost (1.18), subtle vignette, unsharp mask, and temporal micro-noise.
    - Anti-copyright horizontal flip.
    - Centered dynamic subtitle burn in lower-middle safe zone.
    """
    flip_filter = "hflip," if mirror else ""
    filters = [
        f"[0:v]{flip_filter}scale=1080:1920:force_original_aspect_ratio=increase,"
        f"crop=1080:1920,setsar=1,"
        f"eq=contrast=1.12:brightness=-0.02:saturation=1.18:gamma=0.96,"
        f"vignette=PI/4.5,unsharp=5:5:0.8:5:5:0.4,noise=alls=5:allf=t[base]"
    ]
    if has_subtitles and ass_path:
        escaped_ass = ass_path.replace(":", "\\:").replace("'", "\\'")
        filters.append(f"[base]ass='{escaped_ass}'[v]")
    else:
        filters.append("[base]copy[v]")
    return ";".join(filters)


def build_ffmpeg_filtergraph(
    has_subtitles: bool = True,
    ass_path: str = "",
    mirror: bool = True,
    full_bleed: bool = False,
) -> str:
    """
    Constructs the anti-copyright FFmpeg filtergraph for 9:16 Shorts:
    - If full_bleed=True: Full-bleed 9:16 cinema presentation (Narration Cinema style).
    - If full_bleed=False: 3-layer card canvas with blurred background and glowing border.
    """
    if full_bleed:
        return build_fullbleed_ffmpeg_filtergraph(
            has_subtitles=has_subtitles,
            ass_path=ass_path,
            mirror=mirror,
        )

    filters = []

    # 1. Base input split with transformative color grade, vignette, and micro-noise
    flip_filter = "hflip," if mirror else ""
    filters.append(
        f"[0:v]{flip_filter}eq=contrast=1.15:brightness=-0.03:saturation=1.20:gamma=0.94,"
        f"vignette=PI/4.2,unsharp=5:5:0.9:5:5:0.5,noise=alls=6:allf=t,split=2[raw_bg][raw_fg]"
    )

    # 2. Background: fill 1080x1920, heavy blur, darkened
    filters.append(
        "[raw_bg]scale=1080:1920:force_original_aspect_ratio=increase,"
        "crop=1080:1920,setsar=1,boxblur=28:6,eq=brightness=-0.14:contrast=1.06[bg]"
    )

    # 3. Foreground: crisp card centered (1020x574)
    filters.append(
        "[raw_fg]scale=1020:574:force_original_aspect_ratio=decrease,"
        "pad=1020:574:(ow-iw)/2:(oh-ih)/2:color=black@0,setsar=1[fg]"
    )

    # 4. Overlay foreground on background (shifted slightly up to make room for captions)
    filters.append("[bg][fg]overlay=(W-w)/2:(H-h)/2-50[comp]")

    # 5. Burn subtitles if available
    if has_subtitles and ass_path:
        escaped_ass = ass_path.replace(":", "\\:").replace("'", "\\'")
        filters.append(f"[comp]ass='{escaped_ass}'[v]")
    else:
        filters.append("[comp]copy[v]")

    return ";".join(filters)


def detect_story_credits_transition(
    raw_video_path: Path | str | None = None,
    cues: list[dict] | None = None,
    max_safe_ceiling: float = 1205.0,
    search_start: float = 1020.0,
) -> float:
    """
    Dynamically identifies the exact transition point where the anime story finishes
    and the ending credits (ED) begin.
    1. Subtitle silence gap detection: Checks if dialogue ceases before a prolonged gap (>12s)
       in the 17m-20m window.
    2. FFmpeg black frame detection: Scans for cinematic fade-to-black scene transitions
       between 1020s (17:00) and max_safe_ceiling (1205s).
    3. Guarantees output never exceeds max_safe_ceiling (1205.0s).
    """
    detected_cutoff = max_safe_ceiling

    # 1. Check subtitle cues if provided
    if cues and len(cues) > 5:
        late_cues = [c for c in cues if search_start <= float(c.get("start", 0)) <= max_safe_ceiling]
        if late_cues:
            # Check backwards for a dialogue gap >= 20s indicating the story ended and ED music/preview began
            for i in range(len(late_cues) - 2, -1, -1):
                gap = float(late_cues[i + 1].get("start", 0)) - float(late_cues[i].get("end", 0))
                if gap >= 20.0:
                    detected_cutoff = min(detected_cutoff, float(late_cues[i].get("end", 0)) + 3.0)
                    break
            else:
                detected_cutoff = min(detected_cutoff, float(late_cues[-1].get("end", 0)) + 2.5)

    # 2. Check FFmpeg black frame detection if raw video exists
    if raw_video_path:
        rv = Path(raw_video_path)
        if rv.exists() and rv.stat().st_size > 1024 * 1024:
            try:
                cmd = [
                    "ffmpeg", "-hide_banner", "-nostats",
                    "-ss", str(search_start),
                    "-to", str(max_safe_ceiling),
                    "-i", str(rv),
                    "-vf", "blackdetect=d=0.25:pix_th=0.10",
                    "-an", "-f", "null", "-"
                ]
                res = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
                black_matches = re.findall(r"black_start:([0-9.]+)", res.stderr)
                if black_matches:
                    black_times = [float(b) + search_start for b in black_matches]
                    valid_fades = [t for t in black_times if search_start <= t <= max_safe_ceiling]
                    if valid_fades:
                        detected_cutoff = min(detected_cutoff, valid_fades[-1])
            except Exception:
                pass

    return min(max_safe_ceiling, max(search_start, detected_cutoff))


def assemble_short_part(
    raw_video_path: str | Path,
    voice_audio_path: str | Path,
    ass_subtitle_path: str | Path,
    output_video_path: str | Path,
    time_window: tuple[float, float] = (120.0, 480.0),
    total_duration: float = 60.0,
    bgm_path: str | Path | None = None,
    is_landscape: bool = False,
    dry_run: bool = False,
    beats: list[dict] | None = None,
    narration: str = "",
    full_bleed: bool = True,
    sentence_durations: list[float] | None = None,
    remove_copyrighted_clip: bool = False,
) -> bool:
    """
    Renders an individual part with comprehensive anti-copyright tactics & dynamic sentence-locking:
    - If is_landscape=True: 16:9 Landscape Fullscreen (1920x1080) for Full Long-Form Videos.
    - If is_landscape=False: 9:16 Vertical Canvas (1080x1920) for YouTube Shorts.
    1. 100% Original Anime Audio Stripped (-an) - Zero music/OST/dialogue claims.
    2. Dynamic Sentence-Locked Slicing - Slices match spoken narration sentence-by-sentence.
    3. CFR 30fps stream synchronization to prevent audio/video drift.
    4. Royalty-Free BGM (RecapKun AERØHEAD) mixed cleanly behind crystal-clear voiceover.
    """
    raw_video = Path(raw_video_path)
    voice_audio = Path(voice_audio_path)
    ass_subs = Path(ass_subtitle_path)
    output_video = Path(output_video_path)
    output_video.parent.mkdir(parents=True, exist_ok=True)

    mode_label = "Landscape (16:9)" if is_landscape else "Short (9:16)"
    if dry_run:
        log(f"[DRY-RUN] Simulating {mode_label} render for window {time_window} -> {output_video.name}")
        return True

    # 1. Timeline Clamping for the specific scene: Keep strictly within story boundaries.
    # Standard TV anime episodes have ending credits/ED song starting at ~1210-1230s (20m10s-20m30s)
    # followed by post-credits stinger and next-episode preview (jikai yokoku).
    # Slicing past 1205s cuts into ED credit crawl / music video and preview spoilers, triggering Content ID.
    MAX_SAFE_ANIME_STORY_TIMESTAMP = 1205.0
    w_start, w_end = time_window
    detected_cutoff = detect_story_credits_transition(
        raw_video_path=raw_video,
        max_safe_ceiling=MAX_SAFE_ANIME_STORY_TIMESTAMP,
    )
    safe_start = max(60.0, min(detected_cutoff - 30.0, float(w_start)))
    safe_end = min(detected_cutoff, max(safe_start + 30.0, float(w_end)))
    window_length = max(30.0, safe_end - safe_start)

    # 2. Dynamic Sentence-Locked Scene Allocation
    shots = []
    if beats and len(beats) > 0:
        # Check for exact TTS-derived sentence durations
        json_timing = voice_audio.parent / f"{voice_audio.stem}_sentences.json"
        actual_sentence_durations = None
        if sentence_durations and len(sentence_durations) == len(beats):
            actual_sentence_durations = sentence_durations
        elif json_timing.exists():
            try:
                with open(json_timing, "r", encoding="utf-8") as f:
                    tdata = json.load(f)
                    if "sentence_durations" in tdata and len(tdata["sentence_durations"]) == len(beats):
                        actual_sentence_durations = tdata["sentence_durations"]
            except Exception:
                pass

        if actual_sentence_durations:
            accum_dur = 0.0
            sum_durs = sum(actual_sentence_durations)
            scale_factor = total_duration / sum_durs if sum_durs > 0 else 1.0
            for b_idx, b in enumerate(beats):
                raw_b_start = float(b.get("start", safe_start))
                b_start = max(safe_start, min(safe_end - 5.0, raw_b_start))
                if b_idx == len(beats) - 1:
                    b_dur = max(0.5, total_duration - accum_dur)
                else:
                    b_dur = round(actual_sentence_durations[b_idx] * scale_factor, 2)
                    accum_dur += b_dur
                shots.append((b_start, b_dur))
        else:
            sents = [s.strip() for s in re.split(r'(?<=[.!?])\s+', narration) if s.strip()] if narration else []
            total_narr_words = sum(len(s.split()) for s in sents) if sents else 0

            weights = []
            if total_narr_words > 0 and len(sents) == len(beats):
                # Perfect 1:1 sentence-to-beat locking: each scene plays exactly while that sentence is spoken
                weights = [round(len(s.split()) / total_narr_words, 4) for s in sents]
            elif total_narr_words > 0 and len(sents) > len(beats):
                s_per_beat = max(1, len(sents) // len(beats))
                for b_idx in range(len(beats)):
                    s_start_idx = b_idx * s_per_beat
                    s_end_idx = len(sents) if (b_idx == len(beats) - 1) else min(len(sents), (b_idx + 1) * s_per_beat)
                    group_words = sum(len(sents[j].split()) for j in range(s_start_idx, s_end_idx))
                    weights.append(round(group_words / total_narr_words, 3))
            else:
                weights = [float(b.get("weight", 1.0 / len(beats))) for b in beats]

            accum_dur = 0.0
            for b_idx, b in enumerate(beats):
                raw_b_start = float(b.get("start", safe_start))
                b_start = max(safe_start, min(safe_end - 5.0, raw_b_start))
                if b_idx == len(beats) - 1:
                    b_dur = max(0.5, total_duration - accum_dur)
                else:
                    w = weights[b_idx] if b_idx < len(weights) else (1.0 / len(beats))
                    b_dur = round(total_duration * w, 2)
                    accum_dur += b_dur
                shots.append((b_start, b_dur))
    else:
        # Fallback if no explicit beats: 4 narrative cuts with sentence word weights
        num_cuts = max(3, min(5, int(total_duration / 15.0)))
        step = (window_length - 4.8) / max(1, num_cuts)
        sents = [s.strip() for s in re.split(r'(?<=[.!?])\s+', narration) if s.strip()] if narration else []
        total_narr_words = sum(len(s.split()) for s in sents) if sents else 0
        accum_dur = 0.0
        for idx in range(num_cuts):
            s_start = safe_start + (idx * step)
            if total_narr_words > 0 and len(sents) >= num_cuts:
                s_per_cut = max(1, len(sents) // num_cuts)
                s_start_idx = idx * s_per_cut
                s_end_idx = len(sents) if (idx == num_cuts - 1) else min(len(sents), (idx + 1) * s_per_cut)
                w = sum(len(sents[j].split()) for j in range(s_start_idx, s_end_idx)) / total_narr_words
            else:
                w = 1.0 / num_cuts
            if idx == num_cuts - 1:
                s_dur = max(0.5, total_duration - accum_dur)
            else:
                s_dur = round(total_duration * w, 2)
                accum_dur += s_dur
            shots.append((s_start, s_dur))

    # Anti-copyright duration guard & non-linear micro-slicing:
    # 1. Hard ceiling: NO single shot ever exceeds 3.2 seconds (Content ID needs >=4.5s contiguous).
    # 2. Alternating punch-in zooms (1.14x, 1.20x, 1.16x, 1.22x).
    # 3. Dynamic PTS tempo modulation (setpts=0.96*PTS, 0.94*PTS) to alter keyframe timestamps.
    # 4. Micro-temporal offsets to prevent contiguous frame-hash playback matching.
    MAX_SHOT_DURATION = 3.2
    ZOOM_CYCLES = [1.14, 1.20, 1.16, 1.22, 1.18]
    TEMPO_CYCLES = [0.96, 0.94, 0.97, 0.95]

    expanded_shots = []
    z_idx = 0
    t_idx = 0

    for s_start, s_dur in shots:
        if s_dur <= 0.4:
            continue
        remaining_dur = s_dur
        curr_offset = s_start
        chunk_idx = 0

        while remaining_dur > 0:
            if remaining_dur <= MAX_SHOT_DURATION:
                c_dur = round(remaining_dur, 2)
            elif remaining_dur <= (MAX_SHOT_DURATION + 1.2):
                c_dur = round(remaining_dur / 2.0, 2)
            else:
                c_dur = round(min(MAX_SHOT_DURATION, max(2.2, remaining_dur / max(2, int(remaining_dur / 2.6)))), 2)

            zoom = ZOOM_CYCLES[z_idx % len(ZOOM_CYCLES)]
            tempo = TEMPO_CYCLES[t_idx % len(TEMPO_CYCLES)]
            z_idx += 1
            t_idx += 1

            # Micro-temporal jump for alternating subdivisions
            sample_start = curr_offset + (1.6 if chunk_idx % 2 == 1 else 0.0)
            sample_start = max(safe_start, min(max(safe_start, safe_end - c_dur), sample_start))

            expanded_shots.append((sample_start, c_dur, zoom, tempo))
            curr_offset += c_dur
            remaining_dur = round(remaining_dur - c_dur, 2)
            chunk_idx += 1

    # Anti-Copyright Remediation: Drop or shift copyrighted shot
    if remove_copyrighted_clip and expanded_shots:
        if len(expanded_shots) > 1:
            dropped = expanded_shots.pop(0)
            log(f"✂️ [AnimeEngine] Dropped copyrighted cut (start={dropped[0]:.2f}s, dur={dropped[1]:.2f}s) from shot sequence (remaining: {len(expanded_shots)})")
        else:
            safe_start += 15.0
            log(f"✂️ [AnimeEngine] Shifted safe_start to {safe_start:.2f}s to exclude copyrighted scene section")

    temp_dir = output_video.parent / f"temp_slices_{output_video.stem}"
    temp_dir.mkdir(parents=True, exist_ok=True)
    slice_files = []

    log(f"Composing {mode_label}: Slicing {len(expanded_shots)} anti-copyright protected shots between {safe_start:.1f}s and {safe_end:.1f}s...")

    try:
        for idx, (s_start, s_dur, zoom, tempo) in enumerate(expanded_shots):
            if s_dur <= 0.4:
                continue
            seg_file = temp_dir / f"slice_{idx:03d}.mp4"

            if is_landscape:
                w_s = int(1920 * zoom)
                h_s = int(1080 * zoom)
                vf_slice = f"setpts={tempo:.3f}*PTS,fps=30,scale={w_s}:{h_s}:force_original_aspect_ratio=increase,crop=1920:1080,setsar=1"
            elif full_bleed:
                # Full-bleed 9:16 vertical crop
                try:
                    from motion_tracker import build_precise_motion_tracking_filter
                    track_filter = build_precise_motion_tracking_filter(
                        clip_path=str(raw_video) if raw_video.exists() else None,
                        duration=s_dur,
                        video_width=1080,
                        video_height=1920,
                        camera_motion="push_in" if idx % 2 == 1 else "auto",
                        start_time=s_start,
                    )
                    vf_slice = f"setpts={tempo:.3f}*PTS,fps=30,{track_filter}"
                except Exception:
                    vf_slice = f"setpts={tempo:.3f}*PTS,fps=30,scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,setsar=1"
            else:
                # AniDoc Standard: 16:9 widescreen slice preserving 100% horizontal action for dual-layer composition
                # Character tracking anchors zoom punch on character's face / centroid
                w_s = int(1280 * zoom)
                h_s = int(720 * zoom)
                crop_x = (w_s - 1280) // 2
                crop_y = (h_s - 720) // 2
                try:
                    from motion_tracker import extract_motion_trajectory
                    traj = extract_motion_trajectory(raw_video, duration=s_dur, start_time=s_start)
                    if traj:
                        cx = traj.get("cx_start", 0.5)
                        cy = traj.get("cy_start", 0.5)
                        crop_x = int(max(0, min(w_s - 1280, cx * w_s - 640)))
                        crop_y = int(max(0, min(h_s - 720, cy * h_s - 360)))
                except Exception:
                    pass
                vf_slice = f"setpts={tempo:.3f}*PTS,fps=30,scale={w_s}:{h_s}:force_original_aspect_ratio=increase,crop=1280:720:{crop_x}:{crop_y},setsar=1"

            cmd_slice = [
                "ffmpeg", "-y",
                "-ss", f"{s_start:.2f}",
                "-i", str(raw_video),
                "-t", f"{s_dur:.2f}",
                "-vf", vf_slice,
                "-c:v", "libx264",
                "-preset", "ultrafast",
                "-crf", "22",
                "-avoid_negative_ts", "make_zero",
                "-an",  # Strip 100% of raw anime audio!
                str(seg_file)
            ]
            res_slice = subprocess.run(cmd_slice, capture_output=True, text=True)
            if res_slice.returncode == 0 and seg_file.exists() and seg_file.stat().st_size > 5000:
                slice_files.append(seg_file)

        if not slice_files:
            log("Failed to slice any scenes from raw anime video.")
            return False

        # Concat slices into a unified CFR 30fps video stream
        concat_txt = temp_dir / "slices.txt"
        with open(concat_txt, "w", encoding="utf-8") as f:
            for sf in slice_files:
                f.write(f"file '{sf.resolve()}'\n")

        spliced_video = temp_dir / "spliced_montage.mp4"
        cmd_concat = [
            "ffmpeg", "-y",
            "-f", "concat",
            "-safe", "0",
            "-i", str(concat_txt),
            "-c:v", "libx264",
            "-preset", "ultrafast",
            "-crf", "18",
            "-pix_fmt", "yuv420p",
            "-r", "30",
            "-vsync", "cfr",
            str(spliced_video)
        ]
        res_cat = subprocess.run(cmd_concat, capture_output=True, text=True)
        if res_cat.returncode != 0 or not spliced_video.exists():
            log(f"Slice concat failed: {res_cat.stderr[-300:]}")
            return False

        # 3. Canvas Compositor (Landscape 16:9 or Vertical 9:16) with anti-copyright mirroring & filters
        if is_landscape:
            filtergraph = build_landscape_ffmpeg_filtergraph(
                has_subtitles=ass_subs.exists(),
                ass_path=str(ass_subs.resolve()),
                mirror=True,
            )
        else:
            filtergraph = build_ffmpeg_filtergraph(
                has_subtitles=ass_subs.exists(),
                ass_path=str(ass_subs.resolve()),
                mirror=True,
                full_bleed=full_bleed,
            )

        # Default BGM fallback
        if not bgm_path or not Path(bgm_path).exists():
            if DEFAULT_BGM_PATH.exists():
                bgm_path = DEFAULT_BGM_PATH

        has_bgm = bgm_path and Path(bgm_path).exists()

        cmd = [
            "ffmpeg", "-y",
            "-i", str(spliced_video),
            "-i", str(voice_audio),
        ]
        if has_bgm:
            cmd.extend(["-stream_loop", "-1", "-i", str(bgm_path)])

        # Zero raw anime audio: only voiceover and royalty-free BGM
        if has_bgm:
            audio_filter = (
                "[1:a]loudnorm=I=-14:TP=-1.5:LRA=11[voice_a];"
                "[2:a]loudnorm=I=-24:TP=-2:LRA=7[bgm_a];"
                "[voice_a][bgm_a]amix=inputs=2:duration=first:dropout_transition=2:normalize=0[aout]"
            )
        else:
            audio_filter = "[1:a]loudnorm=I=-14:TP=-1.5:LRA=11[aout]"

        # Stickman in-scene beside the centred tracked character
        stick_pattern = _stickman_pattern()
        if stick_pattern:
            out_w = 1920 if is_landscape else 1080
            out_h = 1080 if is_landscape else 1920
            height_px = 360 if is_landscape else 430
            stick_w = max(2, int(round(height_px * 480 / 560 / 2)) * 2)
            side = 1 if sum(output_video.stem.encode()) % 2 == 0 else -1
            x_val = max(4.0, min(out_w - stick_w - 4, out_w / 2 - stick_w / 2 + side * stick_w * 0.62))
            cmd, filtergraph = _with_stickman(
                cmd, filtergraph, stick_pattern,
                height_px=height_px, x_expr=f"{x_val:.1f}",
                y_expr=str(out_h - height_px - (18 if is_landscape else 110)),
                flip=(side > 0),
            )

        cmd.extend([
            "-filter_complex", f"{filtergraph};{audio_filter}",
            "-map", "[v]",
            "-map", "[aout]",
            "-c:v", "libx264",
            "-preset", "faster",
            "-crf", "21",
            "-c:a", "aac",
            "-b:a", "192k",
            "-t", str(total_duration),
            "-movflags", "+faststart",
            str(output_video)
        ])

        log(f"Executing FFmpeg render: {output_video.name}...")
        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode != 0:
            log(f"FFmpeg error: {res.stderr[-500:]}")
            if output_video.exists():
                output_video.unlink()
            return False
        if not output_video.exists() or output_video.stat().st_size < 1024 * 50:
            log(f"Render output empty or too small: {output_video}")
            if output_video.exists():
                output_video.unlink()
            return False
        log(f"Rendered successfully: {output_video} ({output_video.stat().st_size} bytes)")
        return True
    except Exception as err:
        log(f"FFmpeg execution failed: {err}")
        if output_video.exists():
            output_video.unlink()
        return False
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


# Alias for flexible calling
assemble_part = assemble_short_part


def stitch_full_episode_video(
    part_video_paths: list[str | Path],
    output_full_path: str | Path,
    dry_run: bool = False,
) -> bool:
    """
    Concatenate all individual Short parts into a cohesive Full Episode Video.
    (Preserved for backward compatibility).
    """
    output_full = Path(output_full_path)
    output_full.parent.mkdir(parents=True, exist_ok=True)

    if dry_run:
        log(f"[DRY-RUN] Simulating full episode stitch of {len(part_video_paths)} parts -> {output_full.name}")
        return True

    valid_parts = [Path(p) for p in part_video_paths if Path(p).exists() and Path(p).stat().st_size > 1024 * 50]
    if len(valid_parts) != len(part_video_paths):
        log(f"Cannot stitch: only {len(valid_parts)} of {len(part_video_paths)} parts are valid.")
        if output_full.exists():
            output_full.unlink()
        return False

    # Create concat list file
    concat_list_file = output_full.parent / "concat_parts.txt"
    with open(concat_list_file, "w", encoding="utf-8") as f:
        for p in valid_parts:
            f.write(f"file '{p.resolve()}'\n")

    # Concat landscape parts directly into Full Long-Form Video (1920x1080)
    # Uses fast streamcopy first, with seamless re-encode fallback
    cmd_copy = [
        "ffmpeg", "-y",
        "-f", "concat",
        "-safe", "0",
        "-i", str(concat_list_file),
        "-c", "copy",
        "-movflags", "+faststart",
        str(output_full)
    ]

    log(f"Stitching {len(valid_parts)} parts into Full Landscape Video: {output_full.name}...")
    try:
        res = subprocess.run(cmd_copy, capture_output=True, text=True)
        if res.returncode != 0 or not output_full.exists() or output_full.stat().st_size < 1024 * 50:
            log(f"Direct streamcopy concat failed, falling back to full re-encode...")
            cmd_reencode = [
                "ffmpeg", "-y",
                "-f", "concat",
                "-safe", "0",
                "-i", str(concat_list_file),
                "-c:v", "libx264",
                "-preset", "faster",
                "-crf", "21",
                "-c:a", "aac",
                "-b:a", "192k",
                "-movflags", "+faststart",
                str(output_full)
            ]
            res = subprocess.run(cmd_reencode, capture_output=True, text=True)
        if res.returncode != 0:
            log(f"Stitch error: {res.stderr[-500:]}")
            if output_full.exists():
                output_full.unlink()
            return False
        if not output_full.exists() or output_full.stat().st_size < 1024 * 100:
            log(f"Stitched full episode video empty or too small: {output_full}")
            if output_full.exists():
                output_full.unlink()
            return False
        log(f"Full episode stitched successfully: {output_full} ({output_full.stat().st_size} bytes)")
        return True
    except Exception as err:
        log(f"Full video stitching failed: {err}")
        if output_full.exists():
            output_full.unlink()
        return False


def _render_video_slice(task: tuple) -> tuple[int, bool, str]:
    """Render single slice with FFmpeg in a worker thread.

    Task tail (optional): (cum_start, stickman_pattern) — when present the
    round-face stickman is composited into the scene beside the tracked
    character for this slice."""
    idx, s_start, s_dur, raw_video_str, seg_file_str, alt_zoom = task[:6]
    cum_start = float(task[6]) if len(task) > 6 else 0.0
    stick_pattern = task[7] if len(task) > 7 else None
    if alt_zoom:
        vf_slice = "fps=30,scale=2050:1153:force_original_aspect_ratio=increase,crop=1920:1080,setsar=1"
    else:
        vf_slice = "fps=30,scale=2150:1210:force_original_aspect_ratio=increase,crop=1920:1080,setsar=1"

    # NOTE: duration is an output -t at the end; an input-side -t here would
    # bind to the stickman input appended later and starve its loop.
    cmd_slice = [
        "ffmpeg", "-y",
        "-ss", f"{s_start:.2f}",
        "-i", raw_video_str,
    ]
    filtergraph = f"[0:v]{vf_slice}[v]"
    if stick_pattern:
        anchors, face_ratio = _stickman_anchors(raw_video_str, s_dur, s_start)
        height_px = _stickman_height(face_ratio)
        stick_w = max(2, int(round(height_px * 480 / 560 / 2)) * 2)
        side = _stickman_side(anchors[1] * 1920, 1920, idx)
        x_expr = _stickman_x_expr(anchors, lambda cx: cx * 1920, stick_w, 1920, side, s_dur)
        cmd_slice, filtergraph = _with_stickman(
            cmd_slice, filtergraph, stick_pattern,
            height_px=height_px, x_expr=x_expr, y_expr=str(1080 - height_px - 16),
            trim_start=cum_start % _stickman_loop_seconds(), flip=(side > 0),
        )
    cmd_slice.extend([
        "-filter_complex", filtergraph,
        "-map", "[v]",
        "-c:v", "libx264",
        "-preset", "ultrafast",
        "-crf", "22",
        "-avoid_negative_ts", "make_zero",
        "-an",
        "-t", f"{s_dur:.2f}",
        seg_file_str,
    ])
    res_slice = subprocess.run(cmd_slice, capture_output=True, text=True)
    p = Path(seg_file_str)
    ok = (res_slice.returncode == 0 and p.exists() and p.stat().st_size > 5000)
    return idx, ok, seg_file_str


def assemble_master_full_video(
    raw_video_path: str | Path,
    voice_audio_path: str | Path,
    ass_subtitle_path: str | Path,
    output_video_path: str | Path,
    chapter_segments: list[dict],
    total_duration: float,
    bgm_path: str | Path | None = None,
    dry_run: bool = False,
) -> bool:
    """
    Renders the Master Full Normal Video in true 16:9 Landscape (1920x1080)
    as ONE UNINTERRUPTED continuous video:
    - Zero stitch seams or mid-video audio cuts
    - Continuous narrative scene playback (no 4.8s jump cuts)
    - Full unified audio mix: single voiceover stream + ducked AERØHEAD BGM (-18dB)
    - Bottom-third dynamic ASS karaoke subtitles across the entire timeline
    """
    raw_video = Path(raw_video_path)
    voice_audio = Path(voice_audio_path)
    ass_subs = Path(ass_subtitle_path)
    output_video = Path(output_video_path)
    output_video.parent.mkdir(parents=True, exist_ok=True)

    if dry_run:
        log(f"[DRY-RUN] Simulating Master Full Normal Video render ({len(chapter_segments)} chapters, {total_duration:.1f}s) -> {output_video.name}")
        return True

    temp_dir = Path(tempfile.gettempdir()) / f"temp_master_{output_video.stem}_{os.getpid()}"
    temp_dir.mkdir(parents=True, exist_ok=True)
    slice_tasks = []

    log(f"Composing Master Full Normal Video: extracting continuous narrative scenes across {len(chapter_segments)} chapters...")

    try:
        slice_idx = 0
        cum_start = 0.0
        stick_pattern = _stickman_pattern()
        for chap in chapter_segments:
            chap_dur = chap.get("duration", 60.0)
            w_start, w_end = chap.get("time_range", [120, 500])
            safe_start = max(60.0, float(w_start))
            safe_end = max(safe_start + 30.0, float(w_end))
            win_len = max(30.0, safe_end - safe_start)

            beats = chap.get("beats")
            if beats and len(beats) > 0:
                chap_narr = chap.get("narration", "")
                shots = []
                accum_dur = 0.0

                sents = [s.strip() for s in re.split(r'(?<=[.!?])\s+', chap_narr) if s.strip()] if chap_narr else []
                total_narr_words = sum(len(s.split()) for s in sents) if sents else 0

                weights = []
                if total_narr_words > 0 and len(sents) >= len(beats):
                    s_per_beat = max(1, len(sents) // len(beats))
                    for b_idx in range(len(beats)):
                        s_start_idx = b_idx * s_per_beat
                        s_end_idx = len(sents) if (b_idx == len(beats) - 1) else min(len(sents), (b_idx + 1) * s_per_beat)
                        group_words = sum(len(sents[j].split()) for j in range(s_start_idx, s_end_idx))
                        weights.append(round(group_words / total_narr_words, 3))
                else:
                    weights = [float(b.get("weight", 1.0 / len(beats))) for b in beats]

                for b_idx, b in enumerate(beats):
                    b_start = max(0.0, float(b.get("start", safe_start)))
                    if b_idx == len(beats) - 1:
                        b_dur = max(0.5, chap_dur - accum_dur)
                    else:
                        w = weights[b_idx] if b_idx < len(weights) else (1.0 / len(beats))
                        b_dur = round(chap_dur * w, 2)
                        accum_dur += b_dur
                    shots.append((b_start, b_dur))
            elif chap_dur <= 35.0:
                shots = [(safe_start, chap_dur)]
            else:
                s1_dur = chap_dur / 2.0
                s2_dur = chap_dur - s1_dur
                s1_start = safe_start
                s2_start = min(safe_start + (win_len * 0.45), safe_end - s2_dur)
                s2_start = max(safe_start + s1_dur, s2_start)
                shots = [(s1_start, s1_dur), (s2_start, s2_dur)]

            MAX_SHOT_DUR = 8.5
            refined_shots = []
            for s_start, s_dur in shots:
                if s_dur <= MAX_SHOT_DUR:
                    refined_shots.append((s_start, s_dur))
                else:
                    num_sub = max(2, int(round(s_dur / 6.0)))
                    sub_dur = round(s_dur / num_sub, 2)
                    sub_accum = 0.0
                    for s_i in range(num_sub):
                        this_dur = (s_dur - sub_accum) if (s_i == num_sub - 1) else sub_dur
                        sub_start = min(safe_end - this_dur, s_start + (s_i * 4.5))
                        sub_start = max(safe_start, sub_start)
                        refined_shots.append((round(sub_start, 2), round(this_dur, 2)))
                        sub_accum += this_dur
            shots = refined_shots

            for s_start, s_dur in shots:
                if s_dur <= 0.5:
                    continue
                seg_file = temp_dir / f"slice_{slice_idx:03d}.mp4"
                alt_zoom = (slice_idx % 2 == 1)
                slice_tasks.append((slice_idx, s_start, s_dur, str(raw_video), str(seg_file), alt_zoom, cum_start, stick_pattern))
                cum_start += s_dur
                slice_idx += 1

        if not slice_tasks:
            log("Failed to slice continuous scenes for master video.")
            return False

        log(f"Rendering {len(slice_tasks)} video slices in parallel with 4 threads...")
        with ThreadPoolExecutor(max_workers=4) as executor:
            rendered = list(executor.map(_render_video_slice, slice_tasks))

        rendered.sort(key=lambda x: x[0])
        slice_files = [Path(r[2]) for r in rendered if r[1]]

        if not slice_files:
            log("Failed to produce valid slices for master video.")
            return False

        # Concat visual slices into unified background video stream
        concat_txt = temp_dir / "slices.txt"
        with open(concat_txt, "w", encoding="utf-8") as f:
            for sf in slice_files:
                f.write(f"file '{sf.resolve()}'\n")

        spliced_video = temp_dir / "spliced_master_visual.mp4"
        cmd_concat_copy = [
            "ffmpeg", "-y",
            "-f", "concat",
            "-safe", "0",
            "-i", str(concat_txt),
            "-c", "copy",
            "-movflags", "+faststart",
            str(spliced_video)
        ]
        res_cat = subprocess.run(cmd_concat_copy, capture_output=True, text=True)
        if res_cat.returncode != 0 or not spliced_video.exists() or spliced_video.stat().st_size < 1024 * 50:
            log("Streamcopy concat failed, falling back to ultrafast re-encode...")
            cmd_concat_fallback = [
                "ffmpeg", "-y",
                "-f", "concat",
                "-safe", "0",
                "-i", str(concat_txt),
                "-c:v", "libx264",
                "-preset", "ultrafast",
                "-crf", "20",
                "-pix_fmt", "yuv420p",
                "-r", "30",
                "-vsync", "cfr",
                str(spliced_video)
            ]
            res_cat = subprocess.run(cmd_concat_fallback, capture_output=True, text=True)
            if res_cat.returncode != 0 or not spliced_video.exists():
                log(f"Visual concat failed: {res_cat.stderr[-300:]}")
                return False

        # Canvas Compositor (Landscape 16:9 fullscreen with ASS subtitles)
        filtergraph = build_landscape_ffmpeg_filtergraph(
            has_subtitles=ass_subs.exists(),
            ass_path=str(ass_subs.resolve()),
            mirror=True,
        )

        if not bgm_path or not Path(bgm_path).exists():
            if DEFAULT_BGM_PATH.exists():
                bgm_path = DEFAULT_BGM_PATH

        has_bgm = bgm_path and Path(bgm_path).exists()

        cmd = [
            "ffmpeg", "-y",
            "-i", str(spliced_video),
            "-i", str(voice_audio),
        ]
        if has_bgm:
            cmd.extend(["-stream_loop", "-1", "-i", str(bgm_path)])

        if has_bgm:
            audio_filter = (
                "[1:a]loudnorm=I=-14:TP=-1.5:LRA=11[voice_a];"
                "[2:a]loudnorm=I=-24:TP=-2:LRA=7[bgm_a];"
                "[voice_a][bgm_a]amix=inputs=2:duration=first:dropout_transition=2:normalize=0[aout]"
            )
        else:
            audio_filter = "[1:a]loudnorm=I=-14:TP=-1.5:LRA=11[aout]"

        cmd.extend([
            "-filter_complex", f"{filtergraph};{audio_filter}",
            "-map", "[v]",
            "-map", "[aout]",
            "-c:v", "libx264",
            "-preset", "veryfast",
            "-crf", "22",
            "-c:a", "aac",
            "-b:a", "192k",
            "-t", str(total_duration),
            "-movflags", "+faststart",
            str(output_video)
        ])

        log(f"Rendering Master Full Normal Video: {output_video.name}...")
        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode != 0:
            log(f"FFmpeg render error: {res.stderr[-500:]}")
            if output_video.exists():
                output_video.unlink()
            return False

        if not output_video.exists() or output_video.stat().st_size < 1024 * 50:
            log(f"Master render empty or too small: {output_video}")
            if output_video.exists():
                output_video.unlink()
            return False

        log(f"Master Full Normal Video successfully rendered: {output_video} ({output_video.stat().st_size} bytes)")
        return True
    except Exception as err:
        log(f"Master video rendering failed: {err}")
        if output_video.exists():
            output_video.unlink()
        return False
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


def assemble_arc_master_video(
    raw_episode_map: dict[str, str | Path],
    voice_audio_path: str | Path,
    ass_subtitle_path: str | Path,
    output_video_path: str | Path,
    chapter_segments: list[dict],
    total_duration: float,
    bgm_path: str | Path | None = None,
    dry_run: bool = False,
) -> bool:
    """
    Composes a feature-length 16:9 Landscape master video for an entire Story Arc.
    Extracts continuous narrative scenes from each episode in the arc matching the chapter spoken timelines.
    """
    output_video = Path(output_video_path)
    output_video.parent.mkdir(parents=True, exist_ok=True)
    ass_subs = Path(ass_subtitle_path)
    voice_audio = Path(voice_audio_path)

    if dry_run:
        log(f"[DRY-RUN] Simulating Master Arc Video render ({len(chapter_segments)} chapters, {total_duration:.1f}s across {len(raw_episode_map)} episodes) -> {output_video.name}")
        return True

    temp_dir = Path(tempfile.gettempdir()) / f"temp_arc_{output_video.stem}_{os.getpid()}"
    temp_dir.mkdir(parents=True, exist_ok=True)
    slice_tasks = []

    log(f"Composing Master Arc Video across {len(chapter_segments)} chapters and {len(raw_episode_map)} episodes...")

    try:
        slice_idx = 0
        cum_start = 0.0
        stick_pattern = _stickman_pattern()
        for chap in chapter_segments:
            ep_key = chap.get("episode_key", "")
            raw_video = Path(raw_episode_map.get(ep_key, ""))
            if not raw_video.exists():
                for r_p in raw_episode_map.values():
                    if Path(r_p).exists():
                        raw_video = Path(r_p)
                        break

            chap_dur = chap.get("duration", 60.0)
            w_start, w_end = chap.get("time_range", [120, 500])
            safe_start = max(60.0, float(w_start))
            safe_end = max(safe_start + 30.0, float(w_end))
            win_len = max(30.0, safe_end - safe_start)

            beats = chap.get("beats")
            if beats and len(beats) > 0:
                shots = []
                accum_dur = 0.0
                weights = [float(b.get("weight", 1.0 / len(beats))) for b in beats]

                for b_idx, b in enumerate(beats):
                    b_start = max(0.0, float(b.get("start", safe_start)))
                    if b_idx == len(beats) - 1:
                        b_dur = max(0.5, chap_dur - accum_dur)
                    else:
                        w = weights[b_idx] if b_idx < len(weights) else (1.0 / len(beats))
                        b_dur = round(chap_dur * w, 2)
                        accum_dur += b_dur
                    shots.append((b_start, b_dur))
            elif chap_dur <= 35.0:
                shots = [(safe_start, chap_dur)]
            else:
                s1_dur = chap_dur / 2.0
                s2_dur = chap_dur - s1_dur
                s1_start = safe_start
                s2_start = min(safe_start + (win_len * 0.45), safe_end - s2_dur)
                s2_start = max(safe_start + s1_dur, s2_start)
                shots = [(s1_start, s1_dur), (s2_start, s2_dur)]

            MAX_SHOT_DUR = 8.5
            refined_shots = []
            for s_start, s_dur in shots:
                if s_dur <= MAX_SHOT_DUR:
                    refined_shots.append((s_start, s_dur))
                else:
                    num_sub = max(2, int(round(s_dur / 6.0)))
                    sub_dur = round(s_dur / num_sub, 2)
                    sub_accum = 0.0
                    for s_i in range(num_sub):
                        this_dur = (s_dur - sub_accum) if (s_i == num_sub - 1) else sub_dur
                        sub_start = min(safe_end - this_dur, s_start + (s_i * 4.5))
                        sub_start = max(safe_start, sub_start)
                        refined_shots.append((round(sub_start, 2), round(this_dur, 2)))
                        sub_accum += this_dur
            shots = refined_shots

            for s_start, s_dur in shots:
                if s_dur <= 0.5:
                    continue
                seg_file = temp_dir / f"slice_{slice_idx:04d}.mp4"
                alt_zoom = (slice_idx % 2 == 1)
                slice_tasks.append((slice_idx, s_start, s_dur, str(raw_video), str(seg_file), alt_zoom, cum_start, stick_pattern))
                cum_start += s_dur
                slice_idx += 1

        if not slice_tasks:
            log("Failed to slice scenes for arc master video.")
            return False

        log(f"Rendering {len(slice_tasks)} arc video slices in parallel with 4 threads...")
        with ThreadPoolExecutor(max_workers=4) as executor:
            rendered = list(executor.map(_render_video_slice, slice_tasks))

        rendered.sort(key=lambda x: x[0])
        slice_files = [Path(r[2]) for r in rendered if r[1]]

        if not slice_files:
            log("Failed to produce valid slices for arc master video.")
            return False

        concat_txt = temp_dir / "slices.txt"
        with open(concat_txt, "w", encoding="utf-8") as f:
            for sf in slice_files:
                f.write(f"file '{sf.resolve()}'\n")

        spliced_video = temp_dir / "spliced_arc_visual.mp4"
        cmd_concat_copy = [
            "ffmpeg", "-y",
            "-f", "concat",
            "-safe", "0",
            "-i", str(concat_txt),
            "-c", "copy",
            "-movflags", "+faststart",
            str(spliced_video)
        ]
        res_cat = subprocess.run(cmd_concat_copy, capture_output=True, text=True)
        if res_cat.returncode != 0 or not spliced_video.exists() or spliced_video.stat().st_size < 1024 * 50:
            log("Streamcopy concat failed, falling back to ultrafast re-encode...")
            cmd_concat_fallback = [
                "ffmpeg", "-y",
                "-f", "concat",
                "-safe", "0",
                "-i", str(concat_txt),
                "-c:v", "libx264",
                "-preset", "ultrafast",
                "-crf", "20",
                "-pix_fmt", "yuv420p",
                "-r", "30",
                "-vsync", "cfr",
                str(spliced_video)
            ]
            res_cat = subprocess.run(cmd_concat_fallback, capture_output=True, text=True)
            if res_cat.returncode != 0 or not spliced_video.exists():
                log(f"Visual concat failed: {res_cat.stderr[-300:]}")
                return False

        filtergraph = build_landscape_ffmpeg_filtergraph(
            has_subtitles=ass_subs.exists(),
            ass_path=str(ass_subs.resolve()),
            mirror=True,
        )

        if not bgm_path or not Path(bgm_path).exists():
            if DEFAULT_BGM_PATH.exists():
                bgm_path = DEFAULT_BGM_PATH

        has_bgm = bgm_path and Path(bgm_path).exists()
        cmd = [
            "ffmpeg", "-y",
            "-i", str(spliced_video),
            "-i", str(voice_audio),
        ]
        if has_bgm:
            cmd.extend(["-stream_loop", "-1", "-i", str(bgm_path)])

        if has_bgm:
            audio_filter = (
                "[1:a]loudnorm=I=-14:TP=-1.5:LRA=11[voice_a];"
                "[2:a]loudnorm=I=-24:TP=-2:LRA=7[bgm_a];"
                "[voice_a][bgm_a]amix=inputs=2:duration=first:dropout_transition=2:normalize=0[aout]"
            )
        else:
            audio_filter = "[1:a]loudnorm=I=-14:TP=-1.5:LRA=11[aout]"

        cmd.extend([
            "-filter_complex", f"{filtergraph};{audio_filter}",
            "-map", "[v]",
            "-map", "[aout]",
            "-c:v", "libx264",
            "-preset", "veryfast",
            "-crf", "22",
            "-c:a", "aac",
            "-b:a", "192k",
            "-t", str(total_duration),
            "-movflags", "+faststart",
            str(output_video)
        ])

        log(f"Rendering Master Arc Video: {output_video.name}...")
        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode != 0:
            log(f"FFmpeg arc render error: {res.stderr[-500:]}")
            if output_video.exists():
                output_video.unlink()
            return False

        if not output_video.exists() or output_video.stat().st_size < 1024 * 50:
            log(f"Arc master render empty or too small: {output_video}")
            if output_video.exists():
                output_video.unlink()
            return False

        log(f"Master Arc Video successfully rendered: {output_video} ({output_video.stat().st_size} bytes)")
        return True
    except Exception as err:
        log(f"Arc video rendering failed: {err}")
        if output_video.exists():
            output_video.unlink()
        return False
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


def derive_short_from_master(
    master_video_path: str | Path,
    output_short_path: str | Path,
    start_time: float,
    end_time: float,
    badge_text: str = "",
    dry_run: bool = False,
    full_bleed: bool = False,
    square_1to1: bool = True,
) -> bool:
    """
    Derives a 9:16 vertical Short excerpt directly from the Master Normal Video.
    Cuts the exact segment [start_time, end_time], formats it to 9:16 vertical canvas
    with a 1:1 square anime window (1080x1080) centered in the 9:16 vertical canvas
    (or full 16:9 view if square_1to1=False), ambient blurred background filling top
    and bottom, and NO horizontal flipping so all burned-in subtitles and visuals
    remain 100% intact and right-side-up.
    """
    master_video = Path(master_video_path)
    output_short = Path(output_short_path)
    output_short.parent.mkdir(parents=True, exist_ok=True)

    clip_duration = max(1.0, end_time - start_time)
    if dry_run:
        log(f"[DRY-RUN] Simulating Short excerpt ({start_time:.1f}s to {end_time:.1f}s, dur {clip_duration:.1f}s, 1:1={square_1to1}) -> {output_short.name}")
        return True

    temp_dir = output_short.parent / f"temp_short_{output_short.stem}"
    temp_dir.mkdir(parents=True, exist_ok=True)
    badge_ass = temp_dir / "badge.ass"

    try:
        # Create subtle top pill badge ASS file (only if badge_text is provided)
        if badge_text:
            badge_content = f"""[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: CardHeader,DejaVu Sans Bold,36,&H00FFFFFF,&H0000FFFF,&H00000000,&HB0000000,-1,0,0,0,100,100,2,0,1,3.0,1.0,8,60,60,160,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Dialogue: 1,0:00:00.00,9:59:59.00,CardHeader,,0,0,0,,{{\\an8\\bord3\\shad1\\c&H00D7FF&}}• {badge_text.upper()} •
"""
            with open(badge_ass, "w", encoding="utf-8") as f:
                f.write(badge_content)

        escaped_badge = str(badge_ass.resolve()).replace(":", "\\:").replace("'", "\\'") if badge_text else ""
        badge_filter = f",ass='{escaped_badge}'[v]" if badge_text else "[v]"

        if square_1to1:
            # 1:1 Square Anime Window (1080x1080) centered in 1080x1920 vertical canvas
            # with ambient blurred background filling top and bottom.
            fg_filter = "[raw_fg]scale=1080:1080:force_original_aspect_ratio=increase,crop=1080:1080,setsar=1[fg]"
        else:
            fg_filter = "[raw_fg]scale=1080:608:force_original_aspect_ratio=decrease,setsar=1[fg]"

        filters = [
            "[0:v]split=2[raw_bg][raw_fg]",
            "[raw_bg]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,setsar=1,boxblur=25:5,eq=brightness=-0.18[bg]",
            fg_filter,
            f"[bg][fg]overlay=(W-w)/2:(H-h)/2{badge_filter}",
        ]
        filtergraph = ";".join(filters)

        cmd = [
            "ffmpeg", "-y",
            "-ss", f"{start_time:.3f}",
            "-to", f"{end_time:.3f}",
            "-i", str(master_video),
        ]
        # Stickman stands in-scene next to the character inside the Short's
        # anime window (the master-frame centre crop), following their motion.
        if master_video.exists():
            stick_pattern = _stickman_pattern()
            if stick_pattern:
                anchors, face_ratio = _stickman_anchors(master_video, clip_duration, start_time)
                if square_1to1:
                    center_to_x = lambda cx: cx * 1920 - 420
                    height_px = _stickman_height(face_ratio)
                    base_y, win_h = 420, 1080
                else:
                    center_to_x = lambda cx: cx * 1080
                    height_px = max(2, int(round(_stickman_height(face_ratio) * 1080 / 1920 / 2)) * 2)
                    base_y, win_h = (1920 - 608) // 2, 608
                stick_w = max(2, int(round(height_px * 480 / 560 / 2)) * 2)
                side = _stickman_side(center_to_x(anchors[1]), 1080, int(start_time))
                x_expr = _stickman_x_expr(anchors, center_to_x, stick_w, 1080, side, clip_duration)
                cmd, filtergraph = _with_stickman(
                    cmd, filtergraph, stick_pattern,
                    height_px=height_px, x_expr=x_expr, y_expr=str(base_y + win_h - height_px - 20),
                    trim_start=start_time % _stickman_loop_seconds(), flip=(side > 0),
                )
        cmd.extend([
            "-filter_complex", filtergraph,
            "-map", "[v]",
            "-map", "0:a?",
            "-c:v", "libx264",
            "-preset", "veryfast",
            "-crf", "22",
            "-c:a", "aac",
            "-b:a", "192k",
            "-movflags", "+faststart",
            str(output_short)
        ])

        log(f"Deriving Short excerpt ({start_time:.1f}s - {end_time:.1f}s) -> {output_short.name}...")
        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode != 0:
            log(f"Short derivation error: {res.stderr[-400:]}")
            if output_short.exists():
                output_short.unlink()
            return False

        return output_short.exists() and output_short.stat().st_size > 1024 * 50
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)



if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Anime video engine")
    parser.add_argument("--test-filters", action="store_true", help="Print FFmpeg filtergraph")
    args = parser.parse_args()

    if args.test_filters:
        fg = build_ffmpeg_filtergraph(has_subtitles=True, ass_path="/path/to/subs.ass")
        print("=== FFmpeg Filtergraph ===")
        print(fg)
