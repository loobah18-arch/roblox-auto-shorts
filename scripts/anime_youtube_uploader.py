#!/usr/bin/env python3
"""
YouTube Uploader for Bhaloo Ji Anime Explanation Channel.
Uploads both multi-part Shorts and long-form Full Episode Videos to YouTube.
Uses YouTube Data API v3 OAuth credentials from environment variables:
  - CLIENT_ID, CLIENT_SECRET, REFRESH_TOKEN
"""

import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
from pathlib import Path
from typing import Any

WORKSPACE_DIR = Path(__file__).resolve().parent.parent
OUTPUT_DIR = WORKSPACE_DIR / "output"
TRACKER_DIR = WORKSPACE_DIR / "tracker"
HISTORY_PATH = TRACKER_DIR / "anime_history.json"

from anime_catalog import load_history, save_history
from anime_copyright_filter import MultiAgentCopyrightShield



def _stored_refresh_token(client_secret):
    """Fresh refresh token saved by the yt_auth.yml workflow (analytics/token.enc,
    encrypted with the OAuth client secret). None when absent or unreadable."""
    import os as _os, subprocess as _sp
    from pathlib import Path as _P
    if _os.environ.get("IGNORE_STORED_TOKEN") or not client_secret:
        return None
    here = _P(__file__).resolve().parent
    for base in (_P.cwd(), here, here.parent):
        p = base / "analytics" / "token.enc"
        if p.exists():
            break
    else:
        return None
    try:
        r = _sp.run(["openssl", "enc", "-d", "-aes-256-cbc", "-pbkdf2", "-iter", "200000", "-a",
                     "-pass", "env:_YT_TOKPASS", "-in", str(p)],
                    env={**_os.environ, "_YT_TOKPASS": str(client_secret).strip()},
                    capture_output=True, timeout=30)
    except Exception:
        return None
    if r.returncode != 0:
        return None
    tok = r.stdout.decode(errors="ignore").strip()
    return tok or None

def log(msg: str) -> None:
    print(f"[anime_uploader] {msg}", flush=True)


def get_youtube_service():
    """Build authorized YouTube client from OAuth refresh token."""
    client_id = os.environ.get("CLIENT_ID", "").strip()
    client_secret = os.environ.get("CLIENT_SECRET", "").strip()
    refresh_token = os.environ.get("REFRESH_TOKEN", "").strip()
    refresh_token = _stored_refresh_token(client_secret) or refresh_token

    if not all([client_id, client_secret, refresh_token]):
        log("Missing CLIENT_ID / CLIENT_SECRET / REFRESH_TOKEN in environment.")
        return None

    try:
        from google.oauth2.credentials import Credentials
        from googleapiclient.discovery import build
    except ImportError:
        log("google-api-python-client not installed. Run 'pip install google-api-python-client google-auth-oauthlib'")
        return None

    creds = Credentials(
        token=None,
        refresh_token=refresh_token,
        token_uri="https://oauth2.googleapis.com/token",
        client_id=client_id,
        client_secret=client_secret,
    )
    return build("youtube", "v3", credentials=creds)


def find_uploaded_part(parts_list: list, ep_key: str, p_num: int | None = None, is_full: bool = False) -> dict | None:
    """Find existing upload record for deduplication."""
    for item in parts_list:
        if item.get("episode_key") == ep_key:
            if is_full and item.get("is_full_video"):
                return item
            if not is_full and item.get("part") == p_num:
                return item
    return None


def parse_iso_datetime(dt_str: str | None) -> datetime | None:
    """Safely parse ISO-8601 strings into UTC datetime."""
    if not dt_str or not isinstance(dt_str, str):
        return None
    try:
        clean_str = dt_str.strip().replace("Z", "+00:00")
        dt = datetime.fromisoformat(clean_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def get_latest_upload_time(history: dict | None, is_full: bool | None = None) -> datetime | None:
    """Finds the most recent upload timestamp from anime_history.json.
    If is_full=True, checks only 16:9 full videos.
    If is_full=False, checks only 9:16 Shorts.
    If is_full=None, checks all uploads.
    """
    if not history or not isinstance(history, dict):
        return None

    timestamps: list[datetime] = []
    for item in history.get("uploaded_parts", []):
        if isinstance(item, dict):
            if is_full is not None:
                item_is_full = bool(item.get("is_full_video", False))
                if item_is_full != is_full:
                    continue
            up_at = item.get("uploaded_at")
            dt = parse_iso_datetime(up_at)
            if dt:
                timestamps.append(dt)

    if is_full is None:
        last_up = history.get("last_updated")
        dt_last = parse_iso_datetime(last_up)
        if dt_last:
            timestamps.append(dt_last)

    if not timestamps:
        return None
    return max(timestamps)


def ensure_upload_cadence(
    history: dict | None,
    cadence_hours: float = 24.0,
    max_wait_seconds: float = 1800.0,
    allow_override: bool = False,
    now: datetime | None = None,
    is_full: bool | None = None,
) -> tuple[bool, datetime | None, float]:
    """Ensures a strict cadence between YouTube uploads (24h for Shorts, 52h for 3 Long Videos/week).

    Returns:
        (can_proceed: bool, next_allowed_time: datetime | None, remaining_seconds: float)
    """
    if allow_override or (os.environ.get("ALLOW_CADENCE_OVERRIDE", "false").lower() == "true" and not slot_run_requested()):
        log("⚡ [CadenceManager] Cadence override active. Bypassing upload gap check.")
        return True, None, 0.0

    last_upload = get_latest_upload_time(history, is_full=is_full)
    if not last_upload:
        media_type = "Long Video" if is_full is True else ("Short" if is_full is False else "video")
        log(f"ℹ️ [CadenceManager] No previous {media_type} uploads found in history. Proceeding with upload.")
        return True, None, 0.0

    now_utc = now or datetime.now(timezone.utc)
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)

    next_allowed = last_upload + timedelta(hours=cadence_hours)
    remaining = (next_allowed - now_utc).total_seconds()

    media_label = "Long Video (3/week)" if is_full is True else ("Daily Short (1/day)" if is_full is False else "Upload")
    if remaining <= 0:
        elapsed_h = (now_utc - last_upload).total_seconds() / 3600.0
        log(f"✅ [CadenceManager] {media_label} cadence met. Last upload was at {last_upload.strftime('%Y-%m-%d %H:%M:%S UTC')} ({elapsed_h:.1f}h ago). Proceeding with upload.")
        return True, next_allowed, 0.0

    rem_min = remaining / 60.0
    rem_h = remaining / 3600.0
    last_str = last_upload.strftime("%Y-%m-%d %H:%M:%S UTC")
    next_str = next_allowed.strftime("%Y-%m-%d %H:%M:%S UTC")

    if remaining <= max_wait_seconds and (is_full is False or is_full is None):
        log(f"⏱️ [CadenceManager] Last upload: {last_str}. Target upload timing: {next_str}.")
        log(f"⏳ [CadenceManager] Remaining wait ({rem_min:.1f} min) is within inline window ({max_wait_seconds / 60.0:.1f} min).")
        log(f"💤 [CadenceManager] Sleeping until exact target timing ({next_str})...")
        sleep_chunk = 30.0
        time_to_wait = remaining
        while time_to_wait > 0:
            step = min(sleep_chunk, time_to_wait)
            time.sleep(step)
            time_to_wait -= step
            if time_to_wait > 5.0:
                log(f"⏳ [CadenceManager] Countdown: {time_to_wait / 60.0:.1f} min remaining until target timing ({next_str})...")
        log(f"🔔 [CadenceManager] Target upload timing reached! Proceeding with upload.")
        return True, next_allowed, 0.0

    log(f"⏸️ [CadenceManager] Strict {cadence_hours:.0f}-hour cadence window not yet reached. Last upload: {last_str}.")
    log(f"🎯 [CadenceManager] Next upload permitted at: {next_str} (in {rem_h:.2f} hours).")
    log("📌 [CadenceManager] Deferring upload to preserve the minimum gap between uploads.")
    return False, next_allowed, remaining


# ---------------------------------------------------------------------------
# Fixed daily upload slot: 8:00 PM America/New_York (DST-aware via zoneinfo).
# 20:00 EST = 01:00 UTC next day (6:30 AM IST); 20:00 EDT = 00:00 UTC next day.
# ---------------------------------------------------------------------------
UPLOAD_SLOT_TZ = "America/New_York"
UPLOAD_SLOT_HOUR = 20
UPLOAD_SLOT_MINUTE = 0
UPLOAD_SLOT_TOLERANCE_MIN = 20.0   # on-time upload window used for reporting
UPLOAD_SLOT_MAX_WAIT_MIN = 90.0    # a run this early renders, then holds for the slot
UPLOAD_SLOT_LATE_GRACE_MIN = 720.0 # a delayed run may still catch up this late (12h)
SLOT_MIN_GAP_HOURS = 20.0          # never two uploads within 20h, even in slot mode
NEXT_UPLOAD_PLAN_PATH = Path(os.environ.get("NEXT_UPLOAD_PLAN_PATH") or (TRACKER_DIR / "next_upload_plan.json"))


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "") or default)
    except ValueError:
        return default


def upload_slot_enabled() -> bool:
    return os.environ.get("UPLOAD_SLOT_DISABLED", "false").lower() != "true"


def slot_run_requested() -> bool:
    """True when this run must behave exactly like the scheduled daily-slot run.

    Set by the workflow (SLOT_RUN=true) for cron runs and for workflow_dispatch
    runs with the `slot_run` input. A slot run always uses the slot gate, the
    slot cadence, the velocity gate and history, and ignores cadence overrides.
    """
    return os.environ.get("SLOT_RUN", "false").strip().lower() == "true"


def slot_run_precheck(
    now: datetime | None = None,
    max_wait_minutes: float | None = None,
    tolerance_minutes: float | None = None,
    late_grace_minutes: float | None = None,
) -> tuple[bool, datetime, float, str]:
    """Cheap check at the start of a slot run, before rendering.

    Returns (proceed, slot_utc, seconds_until_slot, reason). A slot run proceeds when:
    - the slot is due within ``max_wait_minutes`` (render now, hold for the slot), or
    - the slot passed less than ``late_grace_minutes`` ago (GitHub delivered the cron
      late: catch up immediately instead of losing the day).

    GitHub's scheduled runs are regularly delivered hours late (observed 3-9h in this
    repo), so the catch-up branch is what keeps the daily upload alive. Everything far
    from the slot still exits in seconds so frequent cron check-ups stay cheap.
    """
    if max_wait_minutes is None:
        max_wait_minutes = _env_float("UPLOAD_SLOT_MAX_WAIT_MIN", UPLOAD_SLOT_MAX_WAIT_MIN)
    if tolerance_minutes is None:
        tolerance_minutes = _env_float("UPLOAD_SLOT_TOLERANCE_MIN", UPLOAD_SLOT_TOLERANCE_MIN)
    if late_grace_minutes is None:
        late_grace_minutes = _env_float("UPLOAD_SLOT_LATE_GRACE_MIN", UPLOAD_SLOT_LATE_GRACE_MIN)
    now_utc = now or datetime.now(timezone.utc)
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)
    slot = compute_upload_slot(
        now_utc,
        tolerance_minutes=tolerance_minutes,
        late_grace_minutes=late_grace_minutes,
    )
    local_str = slot.astimezone(ZoneInfo(UPLOAD_SLOT_TZ)).strftime("%Y-%m-%d %H:%M %Z")
    remaining = (slot - now_utc).total_seconds()
    if remaining > max_wait_minutes * 60.0:
        reason = (f"Next slot {local_str} is {remaining / 3600.0:.2f}h away "
                  f"(> {max_wait_minutes:.0f} min lead): not due yet. Quick check only; next cron will recheck.")
        return False, slot, remaining, reason
    if remaining < 0:
        reason = (f"Catch-up: slot {local_str} passed {-remaining / 60.0:.1f} min ago "
                  f"(within {late_grace_minutes / 60.0:.0f}h late grace). Proceeding now instead of losing the day.")
        return True, slot, remaining, reason
    reason = f"Slot {local_str} reachable ({remaining / 60.0:.1f} min away, window ±{tolerance_minutes:.0f} min). Proceeding."
    return True, slot, remaining, reason


def write_next_upload_plan(proceed: bool, slot_at: datetime, remaining: float, reason: str, history: dict | None = None) -> dict:
    """Write a catalogue file describing the next planned upload decision.

    Updated on every slot precheck so scheduling is driven by code/catalogue, not a long sleep.
    """
    now_utc = datetime.now(timezone.utc)
    last = get_latest_upload_time(history, is_full=False) or get_latest_upload_time(history, is_full=None)
    plan = {
        "updated_at_utc": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "proceed": bool(proceed),
        "reason": reason,
        "next_slot_utc": slot_at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "next_slot_local": slot_at.astimezone(ZoneInfo(UPLOAD_SLOT_TZ)).strftime("%Y-%m-%d %H:%M:%S %Z"),
        "seconds_until_slot": round(remaining, 1),
        "catch_up": bool(remaining < 0),
        "last_upload_utc": last.strftime("%Y-%m-%dT%H:%M:%SZ") if last else None,
        "slot_timezone": UPLOAD_SLOT_TZ,
        "slot_hour": UPLOAD_SLOT_HOUR,
        "slot_minute": UPLOAD_SLOT_MINUTE,
        "tolerance_minutes": UPLOAD_SLOT_TOLERANCE_MIN,
        "lead_minutes": UPLOAD_SLOT_MAX_WAIT_MIN,
        "late_grace_minutes": UPLOAD_SLOT_LATE_GRACE_MIN,
    }
    try:
        NEXT_UPLOAD_PLAN_PATH.parent.mkdir(parents=True, exist_ok=True)
        NEXT_UPLOAD_PLAN_PATH.write_text(json.dumps(plan, indent=2) + "\n", encoding="utf-8")
    except Exception as exc:
        log(f"⚠️ Could not write next_upload_plan.json ({exc}); continuing.")
    return plan


def compute_upload_slot(
    now: datetime | None = None,
    tz_name: str = UPLOAD_SLOT_TZ,
    hour: int = UPLOAD_SLOT_HOUR,
    minute: int = UPLOAD_SLOT_MINUTE,
    tolerance_minutes: float = UPLOAD_SLOT_TOLERANCE_MIN,
    late_grace_minutes: float | None = None,
) -> datetime:
    """Returns (in UTC) the next daily slot whose window has not yet closed.

    The slot is a local wall-clock time in tz_name, so DST shifts move it in UTC
    (20:00 New York is 00:00 UTC in summer and 01:00 UTC in winter).

    ``late_grace_minutes`` (when given) is how long *after* the slot the passed slot
    stays eligible. That lets a delayed cron run catch up on the same day's upload
    instead of skipping to the next day. It never extends the early side.
    """
    now_utc = now or datetime.now(timezone.utc)
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)
    tz = ZoneInfo(tz_name)
    local_day = now_utc.astimezone(tz).date()
    grace = tolerance_minutes if late_grace_minutes is None else late_grace_minutes
    grace_td = timedelta(minutes=grace)
    for offset in (-1, 0, 1):
        d = local_day + timedelta(days=offset)
        slot = datetime(d.year, d.month, d.day, hour, minute, tzinfo=tz).astimezone(timezone.utc)
        if now_utc <= slot + grace_td:
            return slot
    d = local_day + timedelta(days=2)
    return datetime(d.year, d.month, d.day, hour, minute, tzinfo=tz).astimezone(timezone.utc)


def slot_cadence_hours(cadence_hours: float) -> float:
    """A fixed local daily slot is 23h-25h apart in UTC (DST) and jitters ± tolerance,
    so a minimum over 23h would block the slot itself. In slot mode such a minimum
    becomes SLOT_MIN_GAP_HOURS: the daily slot passes, two uploads within 20h do not."""
    if cadence_hours > 23.0:
        return SLOT_MIN_GAP_HOURS
    return cadence_hours


def wait_for_upload_slot(
    now: datetime | None = None,
    max_wait_minutes: float | None = None,
    tolerance_minutes: float | None = None,
    late_grace_minutes: float | None = None,
    sleep_fn=time.sleep,
    tz_name: str = UPLOAD_SLOT_TZ,
    hour: int = UPLOAD_SLOT_HOUR,
    minute: int = UPLOAD_SLOT_MINUTE,
) -> tuple[bool, datetime, float]:
    """Gate that holds the upload until the daily slot.

    Returns (can_upload_now, slot_utc, seconds_waited_or_remaining):
    - inside [slot - max_wait, slot]: sleep until the slot, then proceed.
    - inside [slot, slot + late_grace]: proceed immediately (late catch-up).
    - otherwise (slot too far away, or the catch-up window already closed): defer.
    """
    if max_wait_minutes is None:
        max_wait_minutes = _env_float("UPLOAD_SLOT_MAX_WAIT_MIN", UPLOAD_SLOT_MAX_WAIT_MIN)
    if tolerance_minutes is None:
        tolerance_minutes = _env_float("UPLOAD_SLOT_TOLERANCE_MIN", UPLOAD_SLOT_TOLERANCE_MIN)
    if late_grace_minutes is None:
        late_grace_minutes = _env_float("UPLOAD_SLOT_LATE_GRACE_MIN", UPLOAD_SLOT_LATE_GRACE_MIN)
    now_utc = now or datetime.now(timezone.utc)
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)
    slot = compute_upload_slot(
        now_utc, tz_name, hour, minute, tolerance_minutes,
        late_grace_minutes=late_grace_minutes,
    )
    local_str = slot.astimezone(ZoneInfo(tz_name)).strftime("%Y-%m-%d %H:%M %Z")
    remaining = (slot - now_utc).total_seconds()

    if remaining <= 0:
        log(f"✅ [SlotGate] Late catch-up for slot {local_str} ({-remaining / 60.0:.1f} min after slot, "
            f"within {late_grace_minutes / 60.0:.0f}h grace). Proceeding.")
        return True, slot, 0.0

    if remaining > max_wait_minutes * 60.0:
        log(f"⏸️ [SlotGate] Next slot {local_str} is {remaining / 3600.0:.2f}h away (> {max_wait_minutes:.0f} min max wait). Deferring upload.")
        return False, slot, remaining

    log(f"💤 [SlotGate] Holding upload until slot {local_str} ({remaining / 60.0:.1f} min)...")
    waited = 0.0
    while waited < remaining:
        step = min(60.0, remaining - waited)
        sleep_fn(step)
        waited += step
        left = remaining - waited
        if left > 0 and int(waited) % 600 < 60:
            log(f"⏳ [SlotGate] {left / 60.0:.1f} min until slot {local_str}...")
    log(f"🔔 [SlotGate] Slot {local_str} reached. Proceeding with upload.")
    return True, slot, remaining


VIEW_THRESHOLD_PER_HOUR = 2500  # 2k-3k views/hr midpoint protection


def evaluate_view_velocity_gate(
    youtube,
    history: dict | None,
    threshold_per_hour: int = VIEW_THRESHOLD_PER_HOUR,
    early_views_threshold: int = 2000,
    early_hours_window: float = 24.0,
    allow_override: bool = False,
    now: datetime | None = None,
) -> tuple[bool, str, dict]:
    """Evaluates YouTube Data API view velocity on the channel's most recent upload.

    Protects well-performing videos (>= 2k-3k views/hr or >= 2k in first 24h)
    from being choked by too-frequent uploads.
    """
    if allow_override or (os.environ.get("ALLOW_VELOCITY_OVERRIDE", "false").lower() == "true" and not slot_run_requested()):
        return True, "Override active; velocity check bypassed", {}

    if not youtube:
        return True, "No YouTube client provided; proceeding", {}

    vid_id = None
    if history and isinstance(history, dict):
        uploaded_parts = history.get("uploaded_parts", [])
        for item in reversed(uploaded_parts):
            if isinstance(item, dict):
                candidate_id = item.get("video_id")
                if candidate_id and not str(candidate_id).startswith("dry_run"):
                    vid_id = candidate_id
                    break

    if not vid_id:
        try:
            channels_call = getattr(youtube, "channels", None)
            if callable(channels_call):
                c_res = channels_call().list(mine=True, part="contentDetails").execute()
                items = c_res.get("items", [])
                if items:
                    uploads_id = items[0]["contentDetails"]["relatedPlaylists"]["uploads"]
                    pl_call = getattr(youtube, "playlistItems", None)
                    if callable(pl_call):
                        pl_res = pl_call().list(playlistId=uploads_id, part="snippet", maxResults=1).execute()
                        pl_items = pl_res.get("items", [])
                        if pl_items:
                            vid_id = pl_items[0]["snippet"]["resourceId"]["videoId"]
        except Exception:
            pass

    if not vid_id:
        return True, "No prior video ID found in history or channel; initial upload cleared", {}

    try:
        videos_res = getattr(youtube, "videos", None)
        if callable(videos_res):
            videos_res = videos_res()
        res = videos_res.list(id=vid_id, part="statistics,snippet").execute()
        items = res.get("items", [])
        if not items:
            return True, f"Could not fetch stats for video {vid_id}; clearing upload", {}

        stats = items[0].get("statistics", {})
        snippet = items[0].get("snippet", {})
        title = snippet.get("title", f"Video {vid_id}")
        total_views = int(stats.get("viewCount", 0))
        pub_str = snippet.get("publishedAt", "")
        if not pub_str:
            return True, "No publishedAt found; clearing upload", {}

        pub_dt = parse_iso_datetime(pub_str)
        now_utc = now if now is not None else datetime.now(timezone.utc)
        elapsed_hours = max((now_utc - pub_dt).total_seconds() / 3600.0, 0.1) if pub_dt else 24.0

        # Calculate recent hourly velocity delta if a prior snapshot exists
        prev_snap = history.get("last_velocity_snapshot", {}) if isinstance(history, dict) else {}
        if prev_snap.get("video_id") == vid_id and prev_snap.get("timestamp"):
            prev_dt = parse_iso_datetime(prev_snap["timestamp"])
            prev_v = prev_snap.get("total_views", 0)
            if prev_dt:
                delta_h = max((now_utc - prev_dt).total_seconds() / 3600.0, 0.1)
                hourly_velocity = max(int((total_views - prev_v) / delta_h), 0)
            else:
                hourly_velocity = int(total_views / elapsed_hours)
        else:
            hourly_velocity = int(total_views / elapsed_hours)

        if isinstance(history, dict):
            history["last_velocity_snapshot"] = {
                "video_id": vid_id,
                "total_views": total_views,
                "timestamp": now_utc.isoformat(),
                "hourly_velocity": hourly_velocity,
            }

        # 1. Early momentum check (>= 2,000 views in first 24h)
        if elapsed_hours <= early_hours_window and total_views >= early_views_threshold:
            msg = (
                f"🚀 [VelocityGate] Early momentum detected! Active video '{title}' has reached "
                f"{total_views:,} views in {elapsed_hours:.1f}h (>= {early_views_threshold:,} in {early_hours_window:.0f}h). "
                f"Pausing upload to let early algorithmic traction perform."
            )
            log(msg)
            return False, msg, {"total_views": total_views, "velocity": hourly_velocity, "elapsed_hours": elapsed_hours}

        # 2. Viral velocity check (>= 2,500 views/hr)
        if elapsed_hours <= 48 and hourly_velocity >= threshold_per_hour:
            msg = (
                f"🔥 [VelocityGate] Active video '{title}' is performing well ({hourly_velocity:,} views/hr >= {threshold_per_hour:,}/hr)! "
                f"Pausing upload to let it perform on the algorithm before uploading another."
            )
            log(msg)
            return False, msg, {"total_views": total_views, "velocity": hourly_velocity, "elapsed_hours": elapsed_hours}

        msg = f"✅ [VelocityGate] Active video velocity ({hourly_velocity:,} views/hr, total: {total_views:,}) is below {threshold_per_hour:,}/hr threshold. Upload cleared."
        log(msg)
        return True, msg, {"total_views": total_views, "velocity": hourly_velocity, "elapsed_hours": elapsed_hours}

    except Exception as e:
        log(f"⚠️ [VelocityGate] Check failed ({e}); granting clearance as safe fallback.")
        return True, f"Check failed: {e}", {}


def check_youtube_video_status(
    youtube,
    video_id: str,
    timeout_sec: float = 12.0,
    poll_interval_sec: float = 3.0,
) -> tuple[bool, str | None, dict]:
    """Polls YouTube Data API to verify if an uploaded video is blocked or rejected.

    Returns:
        (is_blocked, rejection_reason, raw_status_dict)
    """
    if not youtube or not video_id:
        return False, None, {}

    videos_resource = getattr(youtube, "videos", None)
    if callable(videos_resource):
        videos_resource = videos_resource()

    if not videos_resource or not hasattr(videos_resource, "list"):
        return False, None, {}

    start_time = time.time()
    last_status: dict = {}

    while True:
        try:
            req = videos_resource.list(
                part="status,contentDetails,processingDetails",
                id=video_id,
            )
            resp = req.execute() if hasattr(req, "execute") else req
        except Exception as e:
            err_str = str(e).lower()
            if any(term in err_str for term in ("blocked", "copyright", "termsofservice", "rejected", "claim")):
                log(f"🛑 API indicates block on video {video_id}: {e}")
                return True, "api_error_blocked", {"error": str(e)}
            log(f"⚠️ YouTube status check query warning for {video_id}: {e}")
            break

        if not isinstance(resp, dict):
            return False, None, {}

        items = resp.get("items", [])
        if not items:
            log(f"⚠️ Video {video_id} not found in YouTube query.")
            return True, "video_not_found_post_upload", {}

        item = items[0]
        if not isinstance(item, dict):
            return False, None, {}

        status = item.get("status", {})
        content_details = item.get("contentDetails", {})
        processing_details = item.get("processingDetails", {})
        last_status = {
            "status": status,
            "contentDetails": content_details,
            "processingDetails": processing_details,
        }

        upload_status = str(status.get("uploadStatus", "")).lower()
        rejection_reason = status.get("rejectionReason")
        processing_status = str(processing_details.get("processingStatus", "")).lower()
        processing_failure = processing_details.get("processingFailureReason")

        # 1. Check explicit rejection reason or uploadStatus
        if upload_status == "rejected" or rejection_reason:
            reason = str(rejection_reason or "upload_rejected")
            log(f"🛑 Video {video_id} rejected by YouTube: reason='{reason}' (uploadStatus={upload_status})")
            return True, reason, last_status

        # 2. Check processing failure
        if processing_status in ("failed", "terminated") or processing_failure:
            reason = str(processing_failure or "processing_failed")
            log(f"🛑 Video {video_id} processing failed: reason='{reason}' (processingStatus={processing_status})")
            return True, reason, last_status

        # 3. Check region restrictions (blocked worldwide)
        region_restriction = content_details.get("regionRestriction", {})
        blocked_regions = region_restriction.get("blocked", [])
        allowed_regions = region_restriction.get("allowed")
        if blocked_regions and len(blocked_regions) > 50:
            log(f"🛑 Video {video_id} is blocked in {len(blocked_regions)} regions.")
            return True, "region_restricted_block", last_status
        if allowed_regions is not None and len(allowed_regions) == 0:
            log(f"🛑 Video {video_id} has empty allowed regions list.")
            return True, "region_restricted_empty_allowed", last_status

        elapsed = time.time() - start_time
        if upload_status in ("uploaded", "processed") and processing_status in ("succeeded", "processing"):
            if elapsed >= timeout_sec or timeout_sec <= 0:
                log(f"✅ Video {video_id} clean after check (uploadStatus={upload_status}, processingStatus={processing_status}).")
                return False, None, last_status

        if elapsed >= timeout_sec:
            break

        time.sleep(poll_interval_sec)

    return False, None, last_status


def classify_block_reason(
    rejection_reason: str | None = None,
    raw_status: dict | None = None,
    bgm_path: str | Path | None = None,
) -> str:
    """Classifies YouTube block/rejection cause into 'audio', 'clip', or 'both'.

    - 'audio': audio match, sound recording claim, or commercial non-NCS audio used.
    - 'clip': video match, visual footage claim, or audio was already verified NCS.
    - 'both': mixed or generic claim where both audio and video require remediation.
    """
    raw_status = raw_status or {}
    corpus = f"{rejection_reason or ''} {json.dumps(raw_status)}".lower()

    audio_signals = ["audio", "music", "sound", "song", "track", "melody", "phonk", "sound_recording", "audio_fingerprint", "audiomatch"]
    video_signals = ["video", "visual", "footage", "clip", "scene", "audiovisual", "videomatch", "visual_fingerprint"]

    has_audio = any(s in corpus for s in audio_signals)
    has_video = any(s in corpus for s in video_signals)

    if has_audio and not has_video:
        return "audio"
    if has_video and not has_audio:
        return "clip"

    # If already using an authentic NCS track, audio cannot be the block cause -> must be the video clip!
    bgm_lower = str(bgm_path or "").lower()
    if any(ncs_kw in bgm_lower for ncs_kw in ("ncs", "cradles", "aerohead", "punch_deck", "ethereal", "craspore", "flashbacks", "nocopyright")):
        return "clip"

    # If generic "copyright" with non-NCS audio, audio is the dominant content ID claim
    return "audio" if not has_video else "both"


def remediate_title_and_description(
    title: str,
    description: str,
    attempt: int = 1,
    is_short: bool = True,
) -> tuple[str, str]:
    """Generates an altered, highly transformative title & description on block retry."""
    hooks = [
        "Shocking Truth Revealed | Plot Breakdown",
        "Climax Scene Explained | Full Analysis",
        "The Turning Point | Story Breakdown",
        "Unbelievable Twist | Scene Analysis",
    ]
    hook = hooks[(attempt - 1) % len(hooks)]

    clean_t = title
    for tag in ("#Shorts", "#shorts", "#SHORTS"):
        clean_t = clean_t.replace(tag, "")
    clean_t = clean_t.strip(" -|:")

    from anime_copyright_filter import MultiAgentCopyrightShield
    from anime_script_engine import sanitize_title_and_description
    shield = MultiAgentCopyrightShield()
    clean_t, clean_d = shield.remediate_metadata(clean_t, description, is_short=is_short)
    clean_t = sanitize_title_and_description(clean_t)
    clean_d = sanitize_title_and_description(clean_d)

    if is_short:
        base = f"{clean_t[:40]} | {hook}"
        new_title = f"{base[:90]} #shorts"
    else:
        new_title = f"{clean_t[:50]} | {hook}"[:100]

    new_desc = (
        f"{clean_d.strip()}\n\n"
        "📌 Transformative Fair Use Notice: This video contains original educational commentary, narrative recap, "
        "and critical analysis under Section 107 of the Copyright Act 1976."
    )
    return new_title, new_desc


def remediate_blocked_video_file(
    video_path: str | Path,
    attempt: int = 1,
    block_type: str = "both",
) -> Path:
    """Applies transformative video and audio mutations to break YouTube ContentID fingerprint matches.
    - Video: Speed micro-shift (1.03x/0.98x), subtle color grade (contrast/saturation), micro-scale (1.02x).
    - Audio: Pitch/tempo micro-shift (1.03x) and slight volume attenuation.
    """
    in_path = Path(video_path)
    if not in_path.exists():
        return in_path

    out_path = in_path.parent / f"remediated_att{attempt}_{in_path.name}"

    speed_factor = 1.03 if attempt % 2 == 1 else 0.98
    pts_factor = 1.0 / speed_factor

    af_filter = f"atempo={speed_factor:.2f},volume=0.95"
    vf_filter = (
        f"setpts={pts_factor:.4f}*PTS,"
        f"eq=contrast=1.03:brightness=0.01:saturation=1.04,"
        f"scale=iw*1.02:ih*1.02,crop=iw/1.02:ih/1.02"
    )

    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(in_path),
        "-vf", vf_filter,
        "-af", af_filter,
        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "22",
        "-c:a", "aac", "-b:a", "128k",
        str(out_path),
    ]

    log(f"🎬 [UploadGuard] Re-encoding blocked video with fingerprint-breaking transform -> {out_path.name} (speed={speed_factor:.2f}x)")
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        if res.returncode == 0 and out_path.exists() and out_path.stat().st_size > 1024 * 50:
            log(f"✅ [UploadGuard] Remediated video generated successfully ({out_path.stat().st_size // 1024} KB).")
            return out_path
        else:
            log(f"⚠️ [UploadGuard] Remediated video generation unsuccessful (rc={res.returncode}), using current file.")
            return in_path
    except Exception as exc:
        log(f"⚠️ [UploadGuard] Failed to re-encode remediated video: {exc}. Using current file.")
        return in_path


MAX_FRESH_RUN_DEPTH = 1        # a run started by a fresh-run dispatch may not dispatch another
MAX_FRESH_RUNS_PER_24H = 2     # hard cap across runs, tracked in anime_history.json
_fresh_run_dispatched_this_process = False


def trigger_fresh_workflow_run(history: dict | None = None, now: datetime | None = None) -> bool:
    """Launches a fresh GitHub Actions workflow run for the next arc/episode after a permanent block.

    Capped so it can never loop: at most one dispatch per process, none from a run that was
    itself dispatched this way (FRESH_RUN_DEPTH), and at most MAX_FRESH_RUNS_PER_24H per 24h.
    """
    global _fresh_run_dispatched_this_process
    try:
        depth = int(os.environ.get("FRESH_RUN_DEPTH", "0") or 0)
    except ValueError:
        depth = 0
    if depth >= MAX_FRESH_RUN_DEPTH:
        log(f"🛑 [UploadGuard] Fresh run NOT dispatched: this run is already a fresh-run restart (depth={depth}). Waiting for the next scheduled slot.")
        return False
    if _fresh_run_dispatched_this_process:
        log("🛑 [UploadGuard] Fresh run NOT dispatched: one was already dispatched by this run.")
        return False

    now_utc = now or datetime.now(timezone.utc)
    if isinstance(history, dict):
        recent = []
        for ts in history.get("fresh_run_dispatches", []) or []:
            dt = parse_iso_datetime(ts)
            if dt and (now_utc - dt) < timedelta(hours=24):
                recent.append(dt)
        if len(recent) >= MAX_FRESH_RUNS_PER_24H:
            log(f"🛑 [UploadGuard] Fresh run NOT dispatched: {len(recent)} already dispatched in the last 24h (cap {MAX_FRESH_RUNS_PER_24H}).")
            return False

    log("🔄 [UploadGuard] Triggering fresh workflow run on next anime arc/episode...")
    try:
        cmd = [
            "gh", "workflow", "run", "bhaloo_anime_engine.yml",
            "-f", "mode=arc",
            "-f", "upload_to_youtube=true",
            "-f", "privacy=public",
            "-f", f"fresh_run_depth={depth + 1}",
        ]
        repo = os.environ.get("GITHUB_REPOSITORY")
        if repo:
            cmd.extend(["-R", repo])
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        if res.returncode == 0:
            _fresh_run_dispatched_this_process = True
            if isinstance(history, dict):
                history.setdefault("fresh_run_dispatches", []).append(now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"))
                history["fresh_run_dispatches"] = history["fresh_run_dispatches"][-10:]
                try:
                    save_history(history)
                except Exception as exc:
                    log(f"⚠️ [UploadGuard] Could not record fresh-run dispatch: {exc}")
            log("🚀 [UploadGuard] Fresh workflow run successfully dispatched on GitHub Actions!")
            return True
        else:
            log(f"⚠️ [UploadGuard] Failed to dispatch fresh run via gh: {res.stderr}")
            return False
    except Exception as exc:
        log(f"⚠️ [UploadGuard] Could not trigger fresh run: {exc}")
        return False


def upload_video_file(
    youtube,
    video_path: str | Path,
    title: str,
    description: str,
    tags: list[str],
    privacy: str = "public",
    category_id: str = "1",  # 1 = Film & Animation
    max_retries: int = 2,
    verify_timeout_sec: float = 12.0,
    media_upload_cls: Any = None,
    bgm_path: str | Path | None = None,
) -> dict:
    """Uploads video to YouTube with chunked upload, block detection, deletion & remediation retry."""
    path = Path(video_path)
    if not path.exists():
        return {"status": "error", "message": f"File not found: {path}"}
    if path.stat().st_size < 1024 * 50:
        return {"status": "error", "message": f"File is empty or corrupted ({path.stat().st_size} bytes): {path}"}

    effective_upload_cls = media_upload_cls
    if effective_upload_cls is None:
        from googleapiclient.http import MediaFileUpload
        effective_upload_cls = MediaFileUpload

    curr_video_path = path
    curr_title = title
    curr_desc = description
    curr_tags = list(tags)
    last_block_reason: str | None = None
    raw_status: dict | None = None

    for attempt in range(max_retries + 1):
        if attempt > 0:
            block_type = classify_block_reason(last_block_reason, raw_status, bgm_path)
            log(f"🔄 [UploadGuard] RETRY {attempt}/{max_retries} for {path.name} after block ({last_block_reason}, type='{block_type}'). Applying title & video remediation...")
            is_short = "#shorts" in curr_title.lower() or "#shorts" in curr_desc.lower()
            curr_title, curr_desc = remediate_title_and_description(
                title=curr_title,
                description=curr_desc,
                attempt=attempt,
                is_short=is_short,
            )
            curr_video_path = remediate_blocked_video_file(
                video_path=curr_video_path,
                attempt=attempt,
                block_type=block_type,
            )

        body = {
            "snippet": {
                "title": curr_title[:100],
                "description": curr_desc,
                "tags": [t.lstrip("#") for t in curr_tags[:20]],
                "categoryId": category_id,
            },
            "status": {
                "privacyStatus": privacy,
                "selfDeclaredMadeForKids": False,
            }
        }

        log(f"Uploading {curr_video_path.name} (Attempt {attempt + 1}/{max_retries + 1}, {privacy}) -> '{curr_title[:50]}...'")
        try:
            media = effective_upload_cls(str(curr_video_path), chunksize=-1, resumable=True, mimetype="video/mp4")
            videos_res = getattr(youtube, "videos", None)
            if callable(videos_res):
                videos_res = videos_res()
            request = videos_res.insert(part="snippet,status", body=body, media_body=media)

            response = None
            if hasattr(request, "next_chunk"):
                while response is None:
                    status, response = request.next_chunk()
                    if status and hasattr(status, "progress"):
                        log(f"Upload progress: {int(status.progress() * 100)}%")
            elif hasattr(request, "execute"):
                response = request.execute()
        except Exception as exc:
            err_msg = str(exc)
            if "uploadLimitExceeded" in err_msg:
                log(f"⚠️ YouTube 24-hour upload limit reached (uploadLimitExceeded) for {path.name}.")
                return {
                    "status": "quota_exceeded",
                    "error": "uploadLimitExceeded",
                    "message": "YouTube 24-hour channel upload limit exceeded. Resuming on next cycle.",
                    "title": curr_title,
                    "video_path": str(path),
                }
            log(f"❌ Upload failed for {path.name}: {exc}")
            last_block_reason = f"api_error: {err_msg}"
            continue

        video_id = response.get("id") if isinstance(response, dict) else None
        if not video_id:
            last_block_reason = "missing_video_id"
            continue

        is_short = "#shorts" in curr_title.lower() or "#shorts" in curr_desc.lower()
        url = f"https://youtube.com/shorts/{video_id}" if is_short else f"https://youtu.be/{video_id}"
        log(f"📤 Upload complete: {url} (id={video_id}). Verifying block status (timeout={verify_timeout_sec}s)...")

        # Verify YouTube Status for Blocks / Rejections
        is_blocked, rejection_reason, raw_status = check_youtube_video_status(
            youtube=youtube,
            video_id=video_id,
            timeout_sec=verify_timeout_sec,
        )

        if not is_blocked:
            log(f"🎉 [UploadGuard] Video {video_id} VERIFIED CLEAN! YouTube accepted the upload.")
            return {
                "status": "uploaded",
                "video_id": video_id,
                "url": url,
                "title": curr_title,
                "attempts": attempt + 1,
            }

        # Video WAS BLOCKED!
        last_block_reason = rejection_reason or "unknown_rejection"
        block_type = classify_block_reason(last_block_reason, raw_status, bgm_path)
        log(f"🛑 [UploadGuard] Detected YouTube BLOCK on video {video_id}: '{last_block_reason}' (diagnosed cause: '{block_type}'). Deleting immediately to protect channel standing...")
        delete_video(youtube, video_id)

    block_type = classify_block_reason(last_block_reason, raw_status, bgm_path)
    log(f"❌ [UploadGuard] Video remained blocked after {max_retries} remediation retries ({block_type}).")
    return {
        "status": "blocked",
        "rejection_reason": last_block_reason,
        "block_type": block_type,
        "attempts": max_retries + 1,
        "title": title,
        "video_path": str(path),
    }


def upload_episode_package(*args, slot_run: bool | None = None, **kwargs) -> dict:
    """Upload all parts and the full video for an episode (see _upload_episode_package_impl).

    slot_run=True (or SLOT_RUN=true) makes the run behave exactly like the scheduled
    daily-slot run. SLOT_RUN is exported for the duration of the call so helper gates
    (cadence/velocity env overrides) honour it too, then restored.
    """
    if slot_run is None:
        slot_run = slot_run_requested()
    prev = os.environ.get("SLOT_RUN")
    if slot_run:
        os.environ["SLOT_RUN"] = "true"
    try:
        return _upload_episode_package_impl(*args, slot_run=bool(slot_run), **kwargs)
    finally:
        if slot_run:
            if prev is None:
                os.environ.pop("SLOT_RUN", None)
            else:
                os.environ["SLOT_RUN"] = prev


def _upload_episode_package_impl(
    episode_dir: str | Path,
    live: bool = False,
    privacy: str = "public",
    upload_shorts: bool = True,
    upload_full: bool = True,
    allow_cadence_override: bool = False,
    cadence_hours: float = 24.0,
    max_shorts_per_run: int = 1,
    long_video_cadence_hours: float = 52.0,
    use_upload_slot: bool | None = None,
    now: datetime | None = None,
    slot_run: bool | None = None,
) -> dict:
    """Upload all parts and the full video for an episode with deduplication, 24h cadence & quota protection."""
    ep_dir = Path(episode_dir)
    summary_file = ep_dir / "pipeline_summary.json"
    if not summary_file.exists():
        log(f"pipeline_summary.json not found in {ep_dir}")
        return {"status": "error", "message": "manifest not found"}

    with open(summary_file, "r", encoding="utf-8") as f:
        summary = json.load(f)

    if summary.get("status") != "success":
        log(f"Refusing upload for {summary.get('episode_key')}: pipeline status was '{summary.get('status')}'")
        return {"status": "error", "message": f"Pipeline was not successful: {summary.get('status')}"}

    history = load_history()
    uploaded_parts = history.get("uploaded_parts", [])
    ep_key = summary.get("episode_key") or summary.get("arc_key") or ep_dir.name

    is_arc = bool(summary.get("is_arc") or summary.get("mode") == "arc")
    if not is_arc and upload_shorts and summary.get("parts"):
        upload_full = False

    has_multi_parts = bool(summary.get("parts")) and upload_shorts
    shorts_cadence_ok = True
    next_allowed_shorts = None
    remaining_sec_shorts = 0.0

    if live:
        # Fixed daily slot (8:00 PM America/New_York). Cadence is evaluated as of the slot
        # time, so a run that will be blocked anyway defers now instead of sleeping first.
        override_env = os.environ.get("ALLOW_CADENCE_OVERRIDE", "false").lower() == "true"
        if slot_run is None:
            slot_run = slot_run_requested()
        if slot_run:
            # Scheduled-slot semantics, identical for cron and slot_run dispatches:
            # slot gate on, no cadence/velocity override, history-based cadence.
            if allow_cadence_override or override_env or use_upload_slot is False:
                log("🗓️ [SlotGate] Slot run: ignoring cadence override / slot-disable so this run behaves exactly like the scheduled one.")
            allow_cadence_override = False
            override_env = False
            use_upload_slot = True
        if use_upload_slot is None:
            use_upload_slot = upload_slot_enabled()
        slot_mode = bool(use_upload_slot) and not allow_cadence_override and not override_env
        if slot_mode:
            now_utc = now or datetime.now(timezone.utc)
            slot_utc = compute_upload_slot(
                now_utc,
                tolerance_minutes=_env_float("UPLOAD_SLOT_TOLERANCE_MIN", UPLOAD_SLOT_TOLERANCE_MIN),
                late_grace_minutes=_env_float("UPLOAD_SLOT_LATE_GRACE_MIN", UPLOAD_SLOT_LATE_GRACE_MIN),
            )
            check_at: datetime | None = max(now_utc, slot_utc)
            short_cadence = slot_cadence_hours(cadence_hours)
            inline_wait = 0.0
            if short_cadence != cadence_hours:
                log(f"🗓️ [SlotGate] Daily slot mode: {cadence_hours:.0f}h minimum relaxed to {short_cadence:.0f}h so the fixed daily slot can run (two uploads within {short_cadence:.0f}h stay blocked).")
        else:
            check_at = now
            short_cadence = cadence_hours
            inline_wait = 1800.0

        if has_multi_parts:
            # Check Shorts cadence independently (1 short/day)
            can_short, next_short, rem_short = ensure_upload_cadence(
                history=history,
                cadence_hours=short_cadence,
                max_wait_seconds=inline_wait,
                allow_override=allow_cadence_override,
                now=check_at,
                is_full=False,
            )
            shorts_cadence_ok = can_short
            next_allowed_shorts = next_short
            remaining_sec_shorts = rem_short

            # Check Long Video cadence independently (52h for 3/week)
            long_cadence_ok = True
            if upload_full and is_arc:
                can_full, next_full, rem_full = ensure_upload_cadence(
                    history=history,
                    cadence_hours=long_video_cadence_hours,
                    max_wait_seconds=inline_wait,
                    allow_override=allow_cadence_override,
                    now=check_at,
                    is_full=True,
                )
                long_cadence_ok = can_full

            # Only abort early if NEITHER Shorts nor Long Video can upload
            if not shorts_cadence_ok and (not upload_full or not long_cadence_ok):
                next_iso = next_allowed_shorts.isoformat() if next_allowed_shorts else None
                rem_h = remaining_sec_shorts / 3600.0
                log(f"⏸️ [CadenceManager] Upload deferred: 24h Shorts cadence window not met ({rem_h:.2f}h remaining). Next allowed: {next_iso}")
                res = {
                    "status": "deferred_cadence",
                    "message": f"Upload deferred: 24h cadence window not met ({rem_h:.2f}h remaining)",
                    "next_allowed": next_iso,
                    "remaining_seconds": remaining_sec_shorts,
                }
                with open(ep_dir / "upload_result.json", "w", encoding="utf-8") as f:
                    json.dump(res, f, indent=2)
                return res
        else:
            action = summary.get("action", "normal_video" if summary.get("mode") in ("arc",) else "short")
            is_full_action = (action == "normal_video")
            eff_cadence = long_video_cadence_hours if is_full_action else short_cadence
            can_proceed, next_allowed, remaining_sec = ensure_upload_cadence(
                history=history,
                cadence_hours=eff_cadence,
                max_wait_seconds=inline_wait,
                allow_override=allow_cadence_override,
                now=check_at,
                is_full=is_full_action,
            )
            if not can_proceed:
                next_iso = next_allowed.isoformat() if next_allowed else None
                rem_h = remaining_sec / 3600.0
                log(f"⏸️ [CadenceManager] Upload deferred: cadence window not met ({rem_h:.2f}h remaining). Next allowed: {next_iso}")
                res = {
                    "status": "deferred_cadence",
                    "message": f"Upload deferred: cadence window not met ({rem_h:.2f}h remaining)",
                    "next_allowed": next_iso,
                    "remaining_seconds": remaining_sec,
                }
                with open(ep_dir / "upload_result.json", "w", encoding="utf-8") as f:
                    json.dump(res, f, indent=2)
                return res

        # Slot gate: hold the upload until 8:00 PM New York (± tolerance), or defer.
        if slot_mode:
            slot_ok, slot_at, slot_rem = wait_for_upload_slot(now=now)
            if not slot_ok:
                res = {
                    "status": "deferred_upload_slot",
                    "message": f"Outside the daily upload slot; next slot {slot_at.isoformat()} ({slot_rem / 3600.0:.2f}h away)",
                    "next_allowed": slot_at.isoformat(),
                    "remaining_seconds": slot_rem,
                }
                with open(ep_dir / "upload_result.json", "w", encoding="utf-8") as f:
                    json.dump(res, f, indent=2)
                return res

        # Velocity Gate check: protect well-performing videos (>= 2k-3k views/hr or >= 2k in first 12h)
        youtube = get_youtube_service()
        can_upload_vel, vel_msg, vel_data = evaluate_view_velocity_gate(
            youtube=youtube,
            history=history,
            allow_override=allow_cadence_override,
        )
        if not can_upload_vel:
            log(f"🛑 [VelocityGate] Upload deferred: {vel_msg}")
            res = {
                "status": "deferred_velocity_gate",
                "message": vel_msg,
                "velocity_data": vel_data,
            }
            with open(ep_dir / "upload_result.json", "w", encoding="utf-8") as f:
                json.dump(res, f, indent=2)
            return res

    has_multi_parts = bool(summary.get("parts")) and upload_shorts
    if not has_multi_parts and (summary.get("mode") in ("daily_funnel", "cinema", "arc") or "video_to_upload" in summary):
        action = summary.get("action", "normal_video" if summary.get("mode") in ("arc",) else "short")
        vid_to_upload = summary.get("video_to_upload", {})

        if not live:
            log(f"=== [PREVIEW MODE] Funnel/Cinema Action: '{action}' for {ep_key} ===")
            log(f"Title: {vid_to_upload.get('title')}")
            log(f"File:  {vid_to_upload.get('video_path')}")
            res = {
                "status": "preview",
                "mode": summary.get("mode", "daily_funnel"),
                "action": action,
                "episode_key": ep_key,
                "video": vid_to_upload,
                "url": "https://youtube.com/PREVIEW_MOCK",
            }
            with open(ep_dir / "upload_result.json", "w", encoding="utf-8") as f:
                json.dump(res, f, indent=2)
            return res

        youtube = get_youtube_service()
        if not youtube:
            log("Cannot perform live upload: YouTube credentials missing or invalid.")
            return {"status": "error", "message": "missing credentials"}

        upload_res = upload_video_file(
            youtube=youtube,
            video_path=vid_to_upload["video_path"],
            title=vid_to_upload["title"],
            description=vid_to_upload["description"],
            tags=vid_to_upload.get("hashtags", []),
            privacy=privacy,
            bgm_path=summary.get("bgm_path") or (WORKSPACE_DIR / "assets" / "bgm" / "cradles.mp3"),
        )

        # Handle YouTube Block & Style Restart
        if upload_res.get("status") == "blocked":
            block_type = upload_res.get("block_type") or "both"
            log(f"🛑 [Bhaloo Ji] Upload was blocked by YouTube and remained blocked after retrying ({upload_res.get('rejection_reason')}, diagnosed cause='{block_type}')!")

            curr_presentation = summary.get("presentation_style", "full_bleed")
            alt_presentation = "card_blur" if curr_presentation == "full_bleed" else "full_bleed"
            ncs_bgm = WORKSPACE_DIR / "assets" / "bgm" / "cradles.mp3"
            if not ncs_bgm.exists():
                ncs_bgm = WORKSPACE_DIR / "assets" / "bgm" / "aerohead_fragments_recap.mp3"

            from anime_pipeline import run_cinema_pipeline, run_pipeline, run_arc_pipeline

            if summary.get("mode") == "arc":
                log("🔄 [Bhaloo Ji] Story Arc flagged. Re-rendering Arc with copyright recovery settings...")
                re_res = run_arc_pipeline(
                    arc_key=summary.get("arc_key"),
                    bgm_path=ncs_bgm if block_type in ("audio", "both") else None,
                    dry_run=False,
                )
            elif block_type == "audio":
                log(f"🎵 [Bhaloo Ji] BGM audio flagged by Content ID. Swapping track to verified copyright-free NCS release ({ncs_bgm.name})...")
                if summary.get("mode") == "cinema":
                    re_res = run_cinema_pipeline(
                        episode_key=ep_key,
                        full_bleed=(curr_presentation == "full_bleed"),
                        bgm_path=ncs_bgm,
                        remove_copyrighted_clip=False,
                        dry_run=False,
                    )
                else:
                    re_res = run_pipeline(
                        episode_key=ep_key,
                        full_bleed=(curr_presentation == "full_bleed"),
                        bgm_path=ncs_bgm,
                        remove_copyrighted_clip=False,
                        dry_run=False,
                    )
            elif block_type == "clip":
                log(f"🎬 [Bhaloo Ji] Video footage clip flagged by Content ID. Removing copyrighted clip cut and switching style presentation to '{alt_presentation}'...")
                if summary.get("mode") == "cinema":
                    re_res = run_cinema_pipeline(
                        episode_key=ep_key,
                        full_bleed=(alt_presentation == "full_bleed"),
                        bgm_mood=summary.get("bgm_mood"),
                        remove_copyrighted_clip=True,
                        dry_run=False,
                    )
                else:
                    re_res = run_pipeline(
                        episode_key=ep_key,
                        full_bleed=(alt_presentation == "full_bleed"),
                        bgm_mood=summary.get("bgm_mood"),
                        remove_copyrighted_clip=True,
                        dry_run=False,
                    )
            else:  # "both"
                log(f"🛡️ [Bhaloo Ji] Mixed video clip and audio claims. Removing copyrighted clip cut, switching presentation to '{alt_presentation}', and swapping to NCS BGM ({ncs_bgm.name})...")
                if summary.get("mode") == "cinema":
                    re_res = run_cinema_pipeline(
                        episode_key=ep_key,
                        full_bleed=(alt_presentation == "full_bleed"),
                        bgm_path=ncs_bgm,
                        remove_copyrighted_clip=True,
                        dry_run=False,
                    )
                else:
                    re_res = run_pipeline(
                        episode_key=ep_key,
                        full_bleed=(alt_presentation == "full_bleed"),
                        bgm_path=ncs_bgm,
                        remove_copyrighted_clip=True,
                        dry_run=False,
                    )

            if re_res.get("status") == "success":
                alt_vid = re_res.get("video_to_upload", {})
                log(f"🚀 [UploadGuard] Re-attempting upload with newly styled video: {alt_vid.get('title')}...")
                upload_res = upload_video_file(
                    youtube=youtube,
                    video_path=alt_vid.get("video_path"),
                    title=alt_vid.get("title"),
                    description=alt_vid.get("description"),
                    tags=alt_vid.get("hashtags", []),
                    privacy=privacy,
                    bgm_path=ncs_bgm if block_type in ("audio", "both") else summary.get("bgm_path"),
                )

        if upload_res.get("status") == "uploaded":
            history = load_history()
            active = history.get("active_episode")
            now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            record = {
                "episode_key": ep_key,
                "arc_key": summary.get("arc_key"),
                "part": summary.get("part") or vid_to_upload.get("part"),
                "is_full_video": (action == "normal_video"),
                "video_id": upload_res.get("video_id"),
                "url": upload_res.get("url"),
                "title": vid_to_upload["title"],
                "uploaded_at": now_iso,
            }
            uploaded_parts = history.get("uploaded_parts", [])
            uploaded_parts.append(record)
            history["uploaded_parts"] = uploaded_parts

            if summary.get("mode") in ("cinema", "recapkun", "full", "arc") or vid_to_upload.get("is_cinema_short") or vid_to_upload.get("is_arc"):
                if action == "normal_video" or summary.get("mode") in ("recapkun", "full", "arc") or vid_to_upload.get("is_arc"):
                    if summary.get("mode") == "arc" or vid_to_upload.get("is_arc"):
                        log(f"🎉 Story Arc Master Video successfully uploaded: {upload_res.get('url')}!")
                        total_parts = vid_to_upload.get("total_parts", 1)
                        curr_part = vid_to_upload.get("part", 1)
                        arc_k = summary.get("arc_key") or ep_key
                        if curr_part >= total_parts:
                            completed_arcs = history.setdefault("completed_arcs", [])
                            if arc_k not in completed_arcs:
                                completed_arcs.append(arc_k)
                            from anime_catalog import get_arc
                            arc_obj = get_arc(arc_k)
                            if arc_obj:
                                c_eps = history.setdefault("completed_episodes", [])
                                for ek in arc_obj.get("episode_keys", []):
                                    if ek not in c_eps:
                                        c_eps.append(ek)
                            history["active_arc"] = None
                        else:
                            history["active_arc"] = {"arc_key": arc_k, "part": curr_part + 1, "total_parts": total_parts}
                    else:
                        log(f"🎉 RecapKun Master Long-Form Video successfully uploaded: {upload_res.get('url')}!")
                        completed = history.get("completed_episodes", [])
                        if ep_key not in completed:
                            completed.append(ep_key)
                            history["completed_episodes"] = completed
                        history["active_episode"] = None
                else:
                    log(f"🎉 Standalone 3-Minute Cinema Short successfully uploaded: {upload_res.get('url')}!")
                    completed = history.get("completed_episodes", [])
                    if ep_key not in completed:
                        completed.append(ep_key)
                        history["completed_episodes"] = completed
                    history["active_episode"] = None
            elif active and active.get("episode_key") == ep_key:
                if action == "normal_video":
                    active["normal_video_uploaded"] = True
                    active["normal_video"] = record
                    log(f"🎉 Normal Video successfully uploaded: {upload_res.get('url')}! Locked in: daily Shorts will upload next.")
                elif action == "short":
                    p_num = summary.get("part")
                    if p_num and p_num not in active.get("uploaded_shorts", []):
                        active.setdefault("uploaded_shorts", []).append(p_num)
                    log(f"✅ Short Part {p_num}/{active.get('total_parts')} uploaded: {upload_res.get('url')}!")

                    # Check completion gate: All shorts uploaded?
                    if len(active.get("uploaded_shorts", [])) >= active.get("total_parts", 3):
                        log(f"🎉 Episode {ep_key} is 100% completed! All {active.get('total_parts')} Shorts uploaded.")
                        completed = history.get("completed_episodes", [])
                        if ep_key not in completed:
                            completed.append(ep_key)
                            history["completed_episodes"] = completed
                        history["active_episode"] = None

            history["last_updated"] = now_iso
            save_history(history)
            results = {
                "status": "success",
                "mode": summary.get("mode", "daily_funnel"),
                "action": action,
                "episode_key": ep_key,
                "uploaded_record": record,
            }
        else:
            results = upload_res
            if upload_res.get("status") == "blocked":
                log("🚨 [UploadGuard] Video remained blocked after all remediation retries. Clearing active episode and restarting fresh run...")
                history = load_history()
                history.setdefault("blocked_videos", []).append({
                    "episode_key": ep_key,
                    "title": vid_to_upload.get("title"),
                    "reason": upload_res.get("rejection_reason"),
                    "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                })
                history["active_episode"] = None
                history["active_arc"] = None
                save_history(history)
                dispatched = trigger_fresh_workflow_run(history=history)
                results["fresh_run_restarted"] = dispatched

        with open(ep_dir / "upload_result.json", "w", encoding="utf-8") as f:
            json.dump(results, f, indent=2)
        return results

    results = {
        "episode_key": ep_key,
        "shorts": [],
        "full_video": None,
    }

    if not live:
        log("=== [PREVIEW MODE] Simulating YouTube Uploads (use --live for actual upload) ===")
        if upload_shorts:
            preview_shorts_count = 0
            for part in summary.get("parts", []):
                p_num = part["part"]
                already = find_uploaded_part(uploaded_parts, ep_key, p_num=p_num, is_full=False)
                if already:
                    log(f"[PREVIEW SHORT] Part {p_num} already uploaded: {already.get('url')}")
                    results["shorts"].append(already)
                elif max_shorts_per_run and preview_shorts_count >= max_shorts_per_run:
                    results["shorts"].append({
                        "part": p_num,
                        "status": "daily_limit_deferred",
                        "title": part["title"],
                    })
                else:
                    preview_shorts_count += 1
                    results["shorts"].append({
                        "part": p_num,
                        "status": "preview",
                        "title": part["title"],
                        "url": "https://youtube.com/shorts/PREVIEW_MOCK",
                    })
        if upload_full:
            full = summary.get("full_video", {})
            already_full = find_uploaded_part(uploaded_parts, ep_key, is_full=True)
            if already_full:
                log(f"[PREVIEW FULL]  Already uploaded: {already_full.get('url')}")
                results["full_video"] = already_full
            else:
                log(f"[PREVIEW FULL]  Title: {full['title']}")
                log(f"                 File: {full['video_path']}")
                results["full_video"] = {
                    "status": "preview",
                    "title": full["title"],
                    "url": "https://youtu.be/PREVIEW_MOCK",
                }
        return results

    # Live upload
    youtube = get_youtube_service()
    if not youtube:
        log("Cannot perform live upload: YouTube credentials missing or invalid.")
        return {"status": "error", "message": "missing credentials"}

    quota_hit = False

    if upload_shorts:
        shorts_uploaded_this_run = 0
        for part in summary.get("parts", []):
            p_num = part.get("part")
            if part.get("status") != "rendered":
                log(f"Skipping Part {p_num}: status is '{part.get('status')}', not 'rendered'")
                continue

            # Deduplication: check if already uploaded to YouTube
            already = find_uploaded_part(uploaded_parts, ep_key, p_num=p_num, is_full=False)
            if already:
                log(f"Part {p_num} already uploaded on YouTube: {already.get('url')} (skipping duplicate upload)")
                results["shorts"].append(already)
                continue

            if not shorts_cadence_ok:
                next_iso_s = next_allowed_shorts.isoformat() if next_allowed_shorts else None
                rem_h_s = remaining_sec_shorts / 3600.0
                log(f"⏸️ [CadenceManager] Short {p_num} deferred to maintain 1 short/day schedule ({rem_h_s:.1f}h remaining). Next allowed: {next_iso_s}")
                results["shorts"].append({
                    "part": p_num,
                    "status": "deferred_cadence",
                    "message": f"Daily Shorts cadence (1/day) requires 24h interval ({rem_h_s:.1f}h remaining)",
                    "next_allowed": next_iso_s,
                    "title": part.get("title", ""),
                })
                continue

            if quota_hit:
                log(f"Skipping Part {p_num}: deferred due to 24h upload limit.")
                results["shorts"].append({
                    "part": p_num,
                    "status": "quota_deferred",
                    "title": part["title"],
                })
                continue

            if max_shorts_per_run and shorts_uploaded_this_run >= max_shorts_per_run:
                log(f"📌 Daily Shorts limit ({max_shorts_per_run}) reached for this run. Part {p_num} queued for tomorrow.")
                results["shorts"].append({
                    "part": p_num,
                    "status": "daily_limit_deferred",
                    "title": part["title"],
                })
                continue

            shield = MultiAgentCopyrightShield()
            check_res = shield.inspect_candidate(
                video_path=part["video_path"],
                title=part["title"],
                description=part["description"],
                is_short=True,
                hashtags=part.get("hashtags", []),
            )
            if not check_res.passed:
                log(f"⚠️ [Uploader Shield] Part {p_num} initial check had warnings: {check_res.summary}. Auto-remediating metadata...")
                clean_t, clean_d = shield.remediate_metadata(part["title"], part["description"], is_short=True)
                from anime_script_engine import sanitize_title_and_description
                clean_t = sanitize_title_and_description(clean_t)
                clean_d = sanitize_title_and_description(clean_d)
                re_check = shield.inspect_candidate(
                    video_path=part["video_path"],
                    title=clean_t,
                    description=clean_d,
                    is_short=True,
                    hashtags=part.get("hashtags", []),
                )
                if re_check.passed:
                    part["title"] = clean_t
                    part["description"] = clean_d
                    log(f"✅ [Uploader Shield] Part {p_num} auto-remediation passed: '{clean_t}'")
                else:
                    log(f"🛑 [Uploader Shield] Part {p_num} REJECTED by copyright filter: {re_check.summary}")
                    log("Aborting upload for this part to protect channel standing.")
                    results["shorts"].append({"part": p_num, "status": "filter_rejected", "violations": re_check.violations})
                    continue

            short_res = upload_video_file(
                youtube=youtube,
                video_path=part["video_path"],
                title=part["title"],
                description=part["description"],
                tags=part["hashtags"],
                privacy=privacy,
            )
            if short_res.get("status") == "uploaded":
                shorts_uploaded_this_run += 1
                record = {
                    "episode_key": ep_key,
                    "part": p_num,
                    "is_full_video": False,
                    "video_id": short_res.get("video_id"),
                    "url": short_res.get("url"),
                    "title": part["title"],
                    "uploaded_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                }
                uploaded_parts.append(record)
                history["uploaded_parts"] = uploaded_parts
                save_history(history)
                results["shorts"].append(record)
            elif short_res.get("status") == "quota_exceeded":
                quota_hit = True
                results["shorts"].append(short_res)
            elif short_res.get("status") == "blocked":
                log(f"🚨 [UploadGuard] Part {p_num} was blocked by YouTube and remained blocked after retrying.")
                history = load_history()
                history.setdefault("blocked_videos", []).append({
                    "episode_key": ep_key,
                    "part": p_num,
                    "title": part["title"],
                    "reason": short_res.get("rejection_reason"),
                    "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                })
                history["active_episode"] = None
                history["active_arc"] = None
                save_history(history)
                dispatched = trigger_fresh_workflow_run(history=history)
                short_res["fresh_run_restarted"] = dispatched
                results["shorts"].append(short_res)
            else:
                results["shorts"].append(short_res)

            time.sleep(3)  # Brief pause between uploads

    if upload_full:
        full = summary.get("full_video", {})
        if full.get("status") != "rendered":
            log(f"Skipping Full Video: status is '{full.get('status')}', not 'rendered'")
            results["full_video"] = {"status": "skipped", "message": f"status is {full.get('status')}"}
        else:
            already_full = find_uploaded_part(uploaded_parts, ep_key, is_full=True)
            if already_full:
                log(f"Full Video already uploaded on YouTube: {already_full.get('url')} (skipping duplicate upload)")
                results["full_video"] = already_full
            elif quota_hit:
                log("Skipping Full Video: deferred due to 24h upload limit.")
                results["full_video"] = {
                    "status": "quota_deferred",
                    "title": full["title"],
                }
            else:
                can_proceed_full, next_allowed_full, remaining_sec_full = ensure_upload_cadence(
                    history=history,
                    cadence_hours=long_video_cadence_hours,
                    allow_override=allow_cadence_override,
                    is_full=True,
                )
                if not can_proceed_full and live:
                    next_iso_full = next_allowed_full.isoformat() if next_allowed_full else None
                    rem_h_full = remaining_sec_full / 3600.0
                    log(f"⏸️ [CadenceManager] Long Video upload deferred to maintain 3 videos/week schedule ({rem_h_full:.1f}h remaining). Next allowed: {next_iso_full}")
                    results["full_video"] = {
                        "status": "deferred_cadence",
                        "message": f"Long Video cadence (3/week) requires {long_video_cadence_hours}h interval ({rem_h_full:.1f}h remaining)",
                        "next_allowed": next_iso_full,
                        "title": full.get("title", ""),
                    }
                else:
                    shield = MultiAgentCopyrightShield()
                    check_full = shield.inspect_candidate(
                        video_path=full["video_path"],
                        title=full["title"],
                        description=full["description"],
                        is_short=False,
                        hashtags=full.get("hashtags", []),
                    )
                    full_passed = check_full.passed
                    if not full_passed:
                        log(f"⚠️ [Uploader Shield] Full Video initial check had warnings: {check_full.summary}. Auto-remediating metadata...")
                        clean_t, clean_d = shield.remediate_metadata(full["title"], full["description"], is_short=False)
                        from anime_script_engine import sanitize_title_and_description
                        clean_t = sanitize_title_and_description(clean_t)
                        clean_d = sanitize_title_and_description(clean_d)
                        re_check = shield.inspect_candidate(
                            video_path=full["video_path"],
                            title=clean_t,
                            description=clean_d,
                            is_short=False,
                            hashtags=full.get("hashtags", []),
                        )
                        if re_check.passed:
                            full["title"] = clean_t
                            full["description"] = clean_d
                            log(f"✅ [Uploader Shield] Full Video auto-remediation passed: '{clean_t}'")
                            full_passed = True
                        else:
                            log(f"🛑 [Uploader Shield] Full Video REJECTED by copyright filter: {re_check.summary}")
                            log("Aborting full video upload to protect channel standing.")
                            results["full_video"] = {"status": "filter_rejected", "violations": re_check.violations}

                    if full_passed:
                        full_res = upload_video_file(
                            youtube=youtube,
                            video_path=full["video_path"],
                            title=full["title"],
                            description=full["description"],
                            tags=full["hashtags"],
                            privacy=privacy,
                        )
                        if full_res.get("status") == "uploaded":
                            record = {
                                "episode_key": ep_key,
                                "part": None,
                                "is_full_video": True,
                                "video_id": full_res.get("video_id"),
                                "url": full_res.get("url"),
                                "title": full["title"],
                                "uploaded_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                            }
                            uploaded_parts.append(record)
                            history["uploaded_parts"] = uploaded_parts
                            save_history(history)
                            results["full_video"] = record
                        elif full_res.get("status") == "quota_exceeded":
                            quota_hit = True
                            results["full_video"] = full_res
                        elif full_res.get("status") == "blocked":
                            log("🚨 [UploadGuard] Full Video was blocked by YouTube and remained blocked after retrying.")
                            history = load_history()
                            history.setdefault("blocked_videos", []).append({
                                "episode_key": ep_key,
                                "is_full_video": True,
                                "title": full["title"],
                                "reason": full_res.get("rejection_reason"),
                                "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                            })
                            history["active_episode"] = None
                            history["active_arc"] = None
                            save_history(history)
                            dispatched = trigger_fresh_workflow_run(history=history)
                            full_res["fresh_run_restarted"] = dispatched
                            results["full_video"] = full_res
                        else:
                            results["full_video"] = full_res

    # Check overall completion state
    total_parts_expected = len(summary.get("parts", []))
    uploaded_shorts_count = sum(
        1 for s in results["shorts"] if s.get("status") == "uploaded" or s.get("video_id")
    )
    full_uploaded = bool(
        results.get("full_video")
        and (results["full_video"].get("status") == "uploaded" or results["full_video"].get("video_id"))
    )

    completed = history.get("completed_episodes", [])
    if uploaded_shorts_count == total_parts_expected and (not upload_full or full_uploaded):
        if is_arc:
            completed_arcs = history.get("completed_arcs", [])
            if ep_key not in completed_arcs:
                completed_arcs.append(ep_key)
                history["completed_arcs"] = completed_arcs
        if ep_key not in completed:
            completed.append(ep_key)
            history["completed_episodes"] = completed
        history["last_updated"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        save_history(history)
        log(f"🎉 {'Arc' if is_arc else 'Episode'} {ep_key} is 100% uploaded ({uploaded_shorts_count}/{total_parts_expected} Shorts{' + Full Video' if upload_full else ''})! Marked complete in history.")
    else:
        if ep_key in completed:
            completed.remove(ep_key)
            history["completed_episodes"] = completed
            history["last_updated"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            save_history(history)
            log(f"Episode {ep_key} is partially uploaded ({uploaded_shorts_count}/{total_parts_expected} Shorts). Kept open in history.")

    # Save upload record
    with open(ep_dir / "upload_result.json", "w", encoding="utf-8") as f:
        json.dump(results, f, indent=2)

    return results


def delete_video(youtube, video_id: str) -> bool:
    """Delete a video by ID."""
    try:
        youtube.videos().delete(id=video_id).execute()
        log(f"🗑️ Successfully deleted video {video_id} from YouTube channel.")
        return True
    except Exception as e:
        log(f"⚠️ Could not delete video {video_id} via API: {e}")
        log(f"💡 Note: If your OAuth token has upload-only scope, you can quickly delete blocked video {video_id} in YouTube Studio.")
        return False


def set_video_visibility(youtube, video_id: str, privacy: str = "private") -> bool:
    """Update privacy status of a video."""
    try:
        youtube.videos().update(
            part="status",
            body={"id": video_id, "status": {"privacyStatus": privacy}},
        ).execute()
        log(f"🔒 Successfully set visibility for {video_id} to '{privacy}'.")
        return True
    except Exception as e:
        log(f"⚠️ Failed to set visibility for {video_id}: {e}")
        return False


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Upload or manage anime videos on YouTube")
    parser.add_argument("--dir", help="Episode output directory (e.g. output/demon-slayer-s01e01)")
    parser.add_argument("--live", action="store_true", help="Perform real YouTube upload")
    parser.add_argument("--privacy", default="public", choices=["public", "unlisted", "private"])
    parser.add_argument("--no-shorts", action="store_true", help="Skip Shorts upload")
    parser.add_argument("--no-full", action="store_true", help="Skip Full Video upload")
    parser.add_argument("--delete", help="Video ID to delete from channel")
    parser.add_argument("--set-privacy", nargs=2, metavar=("VIDEO_ID", "PRIVACY"), help="Update video privacy (e.g. --set-privacy G-zNVrRr82I private)")
    parser.add_argument("--allow-cadence-override", action="store_true", help="Bypass 24-hour upload cadence interval")
    parser.add_argument("--cadence-hours", type=float, default=24.0, help="Minimum hours between uploads (default: 24.0)")
    parser.add_argument("--max-shorts", type=int, default=1, help="Max Shorts uploaded per run (default: 1)")
    parser.add_argument("--no-upload-slot", action="store_true", help="Disable the fixed 8:00 PM America/New_York daily upload slot gate")
    parser.add_argument("--slot-run", action="store_true", help="Behave exactly like the scheduled daily-slot run (forces slot gate, ignores cadence overrides). Also enabled by SLOT_RUN=true.")
    parser.add_argument("--slot-precheck", action="store_true", help="Only check whether a slot run can still land on today's slot; writes proceed=true/false to $GITHUB_OUTPUT and exits 0.")
    parser.add_argument("--long-video-cadence-hours", type=float, default=52.0, help="Minimum hours between long video uploads (default: 52.0 for 3/week)")

    args = parser.parse_args()

    if args.delete:
        yt = get_youtube_service()
        if yt:
            for vid_id in [v.strip() for v in args.delete.split(",") if v.strip()]:
                delete_video(yt, vid_id)
        sys.exit(0)

    if args.set_privacy:
        yt = get_youtube_service()
        if not yt:
            sys.exit(1)
        vid_id, priv = args.set_privacy
        ok = set_video_visibility(yt, vid_id, priv)
        sys.exit(0 if ok else 1)

    if args.slot_run:
        os.environ["SLOT_RUN"] = "true"

    if args.slot_precheck:
        proceed, slot_at, rem, reason = slot_run_precheck()
        # Catalogue: always record the next planned slot decision (no long wait model).
        try:
            history = load_history()
        except Exception:
            history = None
        plan = write_next_upload_plan(proceed, slot_at, rem, reason, history=history)
        log(("✅ " if proceed else "⏭️ ") + f"[SlotPrecheck] {reason}")
        out = os.environ.get("GITHUB_OUTPUT")
        if out:
            with open(out, "a", encoding="utf-8") as fh:
                fh.write(f"proceed={'true' if proceed else 'false'}\n")
                fh.write(f"slot_utc={slot_at.isoformat()}\n")
                fh.write(f"next_slot_local={plan.get('next_slot_local','')}\n")
        print(json.dumps({"proceed": proceed, "slot_utc": slot_at.isoformat(), "seconds_until_slot": rem, "reason": reason, "plan": plan}, indent=2))
        sys.exit(0)

    if not args.dir:
        parser.error("--dir is required when uploading")

    res = upload_episode_package(
        episode_dir=args.dir,
        live=args.live,
        privacy=args.privacy,
        upload_shorts=not args.no_shorts,
        upload_full=not args.no_full,
        allow_cadence_override=args.allow_cadence_override,
        cadence_hours=args.cadence_hours,
        max_shorts_per_run=args.max_shorts,
        long_video_cadence_hours=args.long_video_cadence_hours,
        use_upload_slot=False if args.no_upload_slot else None,
        slot_run=True if args.slot_run else None,
    )
    print(json.dumps(res, indent=2))

