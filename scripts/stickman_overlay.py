#!/usr/bin/env python3
"""
Round-face stickman overlay (the Master Animated Shorts sailor: big round
white head, yellow sou'wester + coat, noodle limbs) doing random silly
actions in a transparent looping frame sequence for ffmpeg overlay.

Frames are drawn with Pillow at 2x and downscaled. The loop is short on
purpose: ffmpeg stream-loops it over any video length, so a 60-minute
master costs the same frames as a 30-second Short.
"""

import math
import random
from pathlib import Path

from PIL import Image, ImageDraw

WIDTH, HEIGHT = 480, 560
SS = 2  # supersampling factor while drawing
FPS = 12
LOOP_SECONDS = 36
SEGMENT_SECONDS = 3.0

OUTLINE = (22, 12, 14, 255)  # kit line colour #160C0E
HEAD_FILL = (252, 249, 244, 255)  # kit head #FCF9F4
HAT_FILL = (240, 184, 42, 255)  # sailor sou'wester #F0B82A (chars.ts)
HAT_DARK = (205, 145, 20, 255)
COAT_FILL = (233, 181, 44, 255)  # sailor oilskin coat #E9B52C
COAT_DARK = (205, 155, 32, 255)
TROUSERS_FILL = (46, 52, 64, 255)  # sailor trousers #2E3440
MUSTACHE_FILL = (106, 65, 40, 255)  # sailor beard #6A4128
MOUTH_FILL = (122, 59, 18, 255)
TONGUE_FILL = (240, 120, 140, 255)
BLUSH_FILL = (250, 150, 150, 110)
SWEAT_FILL = (110, 190, 250, 255)
TEETH_FILL = (245, 242, 235, 255)

# Kit-locked expressions: name -> (eyes, mouth, brow, headRot_deg, look, headDY)
# Values from the Master Animated Shorts face kit + cast MOODs (brow: -1 raised
# .. +1 angry/down; look: -1 left .. +1 right gaze shift).
EXPRESSIONS = {
    # original silly set, now on kit values
    "grin": ("arc", "grin", -0.3, -8, 0.0, -3),
    "laugh": ("shut", "laugh", -0.3, -13, 0.0, -5),
    "shock": ("ring", "o", -0.7, -17, -0.6, -6),
    "wink": ("wink", "smirk", 0.1, -9, 0.0, -9),
    "dizzy": ("x", "squiggle", 0.4, 0, 0.0, 0),
    "smug": ("half", "smirk", 0.25, -9, 0.45, -2),
    "dot": ("dot", "line", 0.05, 7, 0.0, 2),
    "tongue": ("dot", "tongue", -0.4, -6, 0.3, -2),
    # face-kit expressions
    "proud": ("half", "grin", -0.25, 13, 0.25, -4),
    "devious": ("half", "teeth", 0.55, -7, 0.1, 5),
    "greedy": ("dot", "grin", 0.35, -14, -0.7, 7),
    "gloating": ("arc", "laugh", -0.2, -16, 0.0, -6),
    "worried": ("dot", "line", -0.45, 8, -0.85, 4),
    "alarm": ("ring", "o", -0.4, -6, -0.8, -4),
    "gulp": ("dot", "squiggle", -0.55, 7, -0.8, 6),
    "rage": ("half", "teeth", 0.65, -13, 0.0, 3),
    "brave": ("half", "line", 0.4, -11, 0.3, -5),
    "inlove": ("arc", "grin", 0.0, 15, 0.6, -3),
    "defeated": ("half", "line", -0.55, 15, -0.5, 8),
    "tender": ("arc", "smirk", -0.15, 11, -0.5, 3),
    "beaming": ("dot", "grin", -0.35, -8, 0.35, -3),
    "bellylaugh": ("shut", "laugh", -0.3, -13, 0.0, -5),
    "suspicion": ("dot", "line", 0.15, -2, 0.85, 4),
    "scowl": ("half", "squiggle", 0.6, 9, 0.3, 5),
    "outrage": ("ring", "o", -0.6, -15, 0.6, -6),
    "sparkle": ("sparkle", "grin", -0.2, 9, 0.6, -6),
    # cast MOODs
    "deadpan": ("half", "line", 0.05, 7, 0.0, 2),
    "intent": ("half", "line", 0.5, 3, 0.6, 3),
    "puzzled": ("dot", "squiggle", -0.45, 11, 0.0, 4),
    "bored": ("shut", "line", -0.1, 9, 0.0, 3),
}
ACTIONS = ["bounce", "wave", "spin", "fall", "laugh", "dance", "shock", "dab", "peekaboo", "moonwalk"]


def _pose(action: str, lt: float) -> dict:
    """Pose params for `action` at local time lt (0..SEGMENT_SECONDS)."""
    u = lt / SEGMENT_SECONDS
    p = dict(bob=0.0, lean=0.0, armL=12.0, armR=12.0, bendL=18.0, bendR=18.0,
             head_tilt=0.0, head_dy=0.0, leg="stand", leg_phase=0.0,
             spin=0.0, fall_shift=0, sweat=False, shades=False, expr=None)
    if action == "bounce":
        p["bob"] = -abs(math.sin(lt * math.pi * 2)) * 34
        p["armL"], p["armR"] = 130 + 40 * math.sin(lt * 12), 130 - 40 * math.sin(lt * 12)
        p["expr"] = "grin"
    elif action == "wave":
        p["armR"] = 150
        p["bendR"] = 28 + 22 * math.sin(lt * 11)
        p["head_tilt"] = 8
        p["expr"] = "wink"
    elif action == "spin":
        p["spin"] = math.cos(lt * math.pi * 3)  # 1.5 turns per segment
        p["armL"] = p["armR"] = 95
        p["bob"] = -abs(math.sin(lt * math.pi * 3)) * 16
        p["expr"] = "dizzy" if u > 0.8 else "grin"
    elif action == "fall":
        # kit acting rule: slow wind-up, fast hit, hold (smoothstep easing)
        def _ease(x):
            x = max(0.0, min(1.0, x))
            return x * x * (3 - 2 * x)
        if u < 0.25:
            p["lean"] = 82 * _ease(u / 0.25)
        elif u < 0.8:
            p["lean"] = 82
        else:
            p["lean"] = 82 * (1 - _ease((u - 0.8) / 0.2))
        if p["lean"] > 40:
            p["fall_shift"] = 235
        p["armL"], p["armR"] = 150, 165
        p["expr"] = "dizzy" if p["lean"] > 40 else "shock"
        p["sweat"] = p["lean"] > 40
    elif action == "laugh":
        p["bob"] = -abs(math.sin(lt * 18)) * 5
        p["head_tilt"], p["head_dy"] = 0, -8  # tilt comes from the kit expression
        p["armL"] = p["armR"] = 55
        p["bendL"] = p["bendR"] = 85
        p["expr"] = "laugh"
    elif action == "dance":
        step = math.sin(lt * 9)
        p["bob"] = -abs(math.sin(lt * 9)) * 20
        p["lean"] = 9 * step
        p["armL"] = 150 if step > 0 else 35
        p["armR"] = 35 if step > 0 else 150
        p["leg"], p["leg_phase"] = "step", lt * 9
        p["head_tilt"] = 10 * step
        p["expr"] = "laugh"
    elif action == "shock":
        p["bob"] = 2 * math.sin(lt * 40)
        p["armL"] = p["armR"] = 55
        p["bendL"] = p["bendR"] = 70
        p["sweat"] = True
        p["expr"] = "shock"
    elif action == "dab":
        p["lean"] = 12
        p["armR"], p["bendR"] = 135, 80
        p["armL"] = 140
        p["head_tilt"], p["head_dy"] = 16, 14
        p["expr"] = "smug"
    elif action == "peekaboo":
        sink = 300 * (0.5 - 0.5 * math.cos(u * math.pi * 2))  # down-up-down
        p["bob"] = sink
        p["armL"] = p["armR"] = 145
        p["expr"] = "grin" if sink < 120 else "shock"
    elif action == "moonwalk":
        p["lean"] = -10
        p["bob"] = -6 + 4 * math.sin(lt * 7)
        p["armL"] = 25 + 35 * math.sin(lt * 7)
        p["armR"] = 25 - 35 * math.sin(lt * 7)
        p["leg"], p["leg_phase"] = "walk", lt * 7
        p["shades"] = True
        p["expr"] = "smug"
    return p


def _rot(x, y, cx, cy, deg):
    a = math.radians(deg)
    dx, dy = x - cx, y - cy
    return (cx + dx * math.cos(a) - dy * math.sin(a), cy + dx * math.sin(a) + dy * math.cos(a))


class _Draw:
    """Pillow draw wrapper working in base coords, scaled by SS."""

    def __init__(self, img):
        self.d = ImageDraw.Draw(img, "RGBA")
        self.img = img

    def P(self, pts):
        return [(x * SS, y * SS) for x, y in pts]

    def line(self, pts, fill=OUTLINE, width=7):
        self.d.line(self.P(pts), fill=fill, width=width * SS, joint="curve")

    def poly(self, pts, fill, outline=OUTLINE, width=7):
        self.d.polygon(self.P(pts), fill=fill)
        self.d.line(self.P(pts) + [self.P(pts)[0]], fill=outline, width=width * SS, joint="curve")

    def ellipse(self, box, fill=None, outline=OUTLINE, width=7):
        b = [v * SS for v in box]
        self.d.ellipse(b, fill=fill, outline=outline, width=width * SS if outline else 1)

    def rrect(self, box, radius, fill=None, outline=OUTLINE, width=7):
        b = [v * SS for v in box]
        self.d.rounded_rectangle(b, radius=radius * SS, fill=fill,
                                 outline=outline, width=width * SS if outline else 1)

    def arc(self, box, start, end, fill=OUTLINE, width=7):
        self.d.arc([v * SS for v in box], start, end, fill=fill, width=width * SS)


def _arm(d: _Draw, shoulder, angle_deg, bend_deg, side):
    """side=+1 viewer-right arm, -1 viewer-left. Angle 0=hanging down, measured
    outward; bend folds the forearm further around (toward up/inward)."""
    upper = math.radians(angle_deg * 0.65)
    elbow = (shoulder[0] + side * math.sin(upper) * 78, shoulder[1] + math.cos(upper) * 78)
    fore = math.radians(angle_deg + bend_deg)
    hand = (elbow[0] + side * math.sin(fore) * 72, elbow[1] + math.cos(fore) * 72)
    d.line([shoulder, elbow, hand], width=7)
    d.ellipse([elbow[0] - 7, elbow[1] - 7, elbow[0] + 7, elbow[1] + 7], fill=OUTLINE, outline=None)
    d.ellipse([hand[0] - 15, hand[1] - 15, hand[0] + 15, hand[1] + 15], fill=OUTLINE, outline=None)
    return hand


def _face(d: _Draw, expr_tup, tilt=0.0, shades=False, head_dy=0.0):
    eyes, mouth, brow = expr_tup[0], expr_tup[1], expr_tup[2]
    expr_rot = expr_tup[3] if len(expr_tup) > 3 else 0.0
    look = expr_tup[4] if len(expr_tup) > 4 else 0.0
    expr_dy = expr_tup[5] if len(expr_tup) > 5 else 0.0
    tilt = tilt + expr_rot
    look_dx = look * 16
    cx, cy = 240, 188 + head_dy + expr_dy
    eye_y = cy + 4

    def rp(x, y):
        return _rot(x, y, cx, cy, tilt)

    # brows
    for sx in (-45, 45):
        x0, y0 = rp(cx + sx - 26, eye_y - 34 + brow * 8)
        x1, y1 = rp(cx + sx + 26, eye_y - 34 - brow * 8)
        d.line([(x0, y0), (x1, y1)], width=8)

    def eye(ex, kind):
        if kind == "dot":
            d.ellipse([ex - 11, eye_y - 11, ex + 11, eye_y + 11], fill=OUTLINE, outline=None)
        elif kind == "half":
            d.d.pieslice([ex * SS - 20 * SS, (eye_y - 4) * SS, ex * SS + 20 * SS, (eye_y + 22) * SS],
                         0, 180, fill=OUTLINE)
            a, b = rp(ex - 22, eye_y - 6), rp(ex + 22, eye_y - 6)
            d.line([a, b], width=7)
        elif kind == "arc":
            d.d.arc([(ex - 20) * SS, (eye_y - 16) * SS, (ex + 20) * SS, (eye_y + 14) * SS],
                    180, 360, fill=OUTLINE, width=7 * SS)
        elif kind == "shut":
            d.d.arc([(ex - 20) * SS, (eye_y - 14) * SS, (ex + 20) * SS, (eye_y + 16) * SS],
                    0, 180, fill=OUTLINE, width=7 * SS)
        elif kind == "ring":
            d.ellipse([ex - 17, eye_y - 17, ex + 17, eye_y + 17], fill=None, width=6)
            d.ellipse([ex - 5, eye_y - 5, ex + 5, eye_y + 5], fill=OUTLINE, outline=None)
        elif kind == "x":
            for dx, dy in ((-13, -13), (13, 13)):
                a, b = rp(ex + dx, eye_y + dy), rp(ex - dx, eye_y - dy)
                d.line([a, b], width=7)
        elif kind == "wink":
            a1, a2 = rp(ex - 18, eye_y), rp(ex + 18, eye_y)
            d.line([a1, a2], width=7)
        elif kind == "sparkle":
            star = [(ex, eye_y - 20), (ex + 6, eye_y - 6), (ex + 20, eye_y), (ex + 6, eye_y + 6),
                    (ex, eye_y + 20), (ex - 6, eye_y + 6), (ex - 20, eye_y), (ex - 6, eye_y - 6)]
            d.poly([rp(x, y) for x, y in star], fill=OUTLINE, outline=None)

    if shades:
        d.rrect([cx - 88, eye_y - 24, cx + 88, eye_y + 22], 12, fill=(15, 15, 18, 255), outline=None)
        d.line([(cx - 70, eye_y + 12), (cx - 38, eye_y - 16)], fill=(255, 255, 255, 220), width=6)
        d.line([(cx + 30, eye_y + 12), (cx + 58, eye_y - 16)], fill=(255, 255, 255, 220), width=6)
    else:
        left_kind = "wink" if eyes == "wink" else eyes
        right_kind = "arc" if eyes == "wink" else eyes
        eye(cx - 45 + look_dx, left_kind)
        eye(cx + 45 + look_dx, right_kind)

    # blush for happy faces
    if mouth in ("grin", "laugh", "tongue"):
        for sx in (-72, 72):
            d.ellipse([cx + sx - 16, cy + 34, cx + sx + 16, cy + 52], fill=BLUSH_FILL, outline=None)

    # sailor's big brown mustache (kit chars.ts: beard #6A4128, style 'stache')
    my = cy + 52
    for sgn in (-1, 1):
        pts = [rp(cx + sgn * 40, my - 18), rp(cx + sgn * 6, my - 26),
               rp(cx, my - 12), rp(cx + sgn * 30, my - 8)]
        d.poly(pts, fill=MUSTACHE_FILL, outline=OUTLINE, width=3)
    if mouth == "teeth":
        d.rrect([cx - 34, my - 14, cx + 34, my + 16], 8, fill=TEETH_FILL, width=5)
        for tx in (-18, -6, 6, 18):
            a, b = rp(cx + tx, my - 12), rp(cx + tx, my + 14)
            d.line([a, b], width=4)
    elif mouth == "grin":
        d.d.pieslice([(cx - 40) * SS, (my - 22) * SS, (cx + 40) * SS, (my + 26) * SS], 0, 180, fill=MOUTH_FILL)
        d.d.arc([(cx - 40) * SS, (my - 22) * SS, (cx + 40) * SS, (my + 26) * SS], 0, 180, fill=OUTLINE, width=6 * SS)
        d.ellipse([cx - 20, my + 8, cx + 20, my + 24], fill=TONGUE_FILL, outline=None)
    elif mouth == "laugh":
        d.ellipse([cx - 36, my - 10, cx + 36, my + 38], fill=MOUTH_FILL, width=6)
        d.ellipse([cx - 22, my + 14, cx + 22, my + 36], fill=TONGUE_FILL, outline=None)
    elif mouth == "o":
        d.ellipse([cx - 14, my - 14, cx + 14, my + 16], fill=MOUTH_FILL, width=6)
    elif mouth == "smirk":
        pts = [rp(cx - 30, my + 4), rp(cx, my + 10), rp(cx + 34, my - 4)]
        d.line(pts, width=7)
    elif mouth == "line":
        a, b = rp(cx - 28, my + 6), rp(cx + 28, my + 6)
        d.line([a, b], width=7)
    elif mouth == "squiggle":
        pts = [rp(cx - 32 + i * 8, my + 6 + (5 if i % 2 else -5)) for i in range(9)]
        d.line(pts, width=6)
    elif mouth == "tongue":
        d.d.pieslice([(cx - 36) * SS, (my - 20) * SS, (cx + 36) * SS, (my + 22) * SS], 0, 180, fill=MOUTH_FILL)
        d.rrect([cx - 13, my + 10, cx + 13, my + 42], 10, fill=TONGUE_FILL, width=5)


def _draw_character(pose: dict, expr_name: str) -> Image.Image:
    img = Image.new("RGBA", (WIDTH * SS, HEIGHT * SS), (0, 0, 0, 0))
    d = _Draw(img)
    bob = 0  # vertical bob/peek offset is applied to the whole layer in render_frame()
    cx = 240

    # legs (behind coat)
    hipL, hipR = (208, 438 + bob * 0.3), (272, 438 + bob * 0.3)
    if pose["leg"] == "walk":
        ph = pose["leg_phase"]
        footL = (198 + 26 * math.sin(ph), 532 + bob - abs(math.sin(ph)) * 8)
        footR = (282 - 26 * math.sin(ph), 532 + bob - abs(math.cos(ph)) * 8)
    elif pose["leg"] == "step":
        ph = pose["leg_phase"]
        footL = (196, 532 + bob - (26 if math.sin(ph) > 0 else 0))
        footR = (284, 532 + bob - (26 if math.sin(ph) <= 0 else 0))
    else:
        footL, footR = (198, 532 + bob), (282, 532 + bob)
    kneeL = ((hipL[0] + footL[0]) / 2 + 6, (hipL[1] + footL[1]) / 2)
    kneeR = ((hipR[0] + footR[0]) / 2 - 6, (hipR[1] + footR[1]) / 2)
    # navy wool trousers (kit #2E3440) with a dark centre seam
    for hip, knee, foot in ((hipL, kneeL, footL), (hipR, kneeR, footR)):
        d.line([hip, knee, foot], fill=TROUSERS_FILL, width=13)
        d.line([hip, knee, foot], fill=OUTLINE, width=4)
    for fx, fy in (footL, footR):
        d.ellipse([fx - 20, fy - 9, fx + 20, fy + 10], fill=OUTLINE, outline=None)

    # viewer-left arm behind coat
    _arm(d, (cx - 62, 318 + bob * 0.5), pose["armL"], pose["bendL"], side=-1)

    # coat: barrel body (wide at hips, kit bodyShape 'barrel')
    _coat_y0, _coat_y1 = 292 + bob * 0.5, 438 + bob * 0.3
    d.poly([(cx - 64, _coat_y0), (cx + 64, _coat_y0), (cx + 76, _coat_y1), (cx - 76, _coat_y1)], fill=COAT_FILL)
    d.rrect([cx - 13, 322 + bob * 0.5, cx + 13, 412 + bob * 0.4], 8, fill=COAT_DARK, width=5)
    for by in (348, 388):
        d.ellipse([cx - 7, by + bob * 0.5 - 7, cx + 7, by + bob * 0.5 + 7], fill=OUTLINE, outline=None)
    d.rrect([cx + 30, 388 + bob * 0.4, cx + 62, 424 + bob * 0.4], 6, fill=None, width=4)

    # viewer-right arm in front
    _arm(d, (cx + 62, 318 + bob * 0.5), pose["armR"], pose["bendR"], side=+1)

    # head
    hy = bob * 0.6 + pose["head_dy"]
    tilt = pose["head_tilt"]
    # squircle head (kit HEADS.squircle rx 1.0 ry 0.94)
    d.ellipse([cx - 110, 84 + hy, cx + 110, 292 + hy], fill=HEAD_FILL, width=8)

    # sou'wester hat: dome, droopy side flaps, brim, chin straps
    d.d.pieslice([(cx - 98) * SS, (20 + hy) * SS, (cx + 98) * SS, (210 + hy) * SS],
                 180, 360, fill=HAT_FILL, outline=OUTLINE, width=7 * SS)
    for off in (-46, 0, 46):
        d.line([(cx + off, 48 + hy), (cx + off * 1.2, 112 + hy)], fill=(190, 120, 0, 255), width=4)
    d.ellipse([cx - 62, 42 + hy, cx - 18, 86 + hy], fill=(255, 214, 90, 170), outline=None)
    flapL = [_rot(x, y + hy, cx, 188 + hy, tilt) for x, y in [(cx - 152, 112), (cx - 96, 122), (cx - 108, 205), (cx - 160, 178)]]
    flapR = [_rot(x, y + hy, cx, 188 + hy, tilt) for x, y in [(cx + 152, 112), (cx + 96, 122), (cx + 108, 205), (cx + 160, 178)]]
    d.poly(flapL, fill=HAT_DARK)
    d.poly(flapR, fill=HAT_DARK)
    brim = [_rot(x, y + hy, cx, 188 + hy, tilt) for x, y in [(cx - 150, 100), (cx + 150, 100), (cx + 134, 138), (cx - 134, 138)]]
    d.poly(brim, fill=HAT_FILL)
    for sgn in (-1, 1):
        strap = [_rot(cx + sgn * 96, 128 + hy, cx, 188 + hy, tilt),
                 _rot(cx + sgn * 86, 205 + hy, cx, 188 + hy, tilt),
                 _rot(cx + sgn * 54, 270 + hy, cx, 188 + hy, tilt)]
        d.line(strap, fill=HAT_DARK, width=6)

    _face(d, EXPRESSIONS[expr_name], tilt=tilt, shades=pose["shades"], head_dy=hy)

    if pose["sweat"]:
        sx, sy = cx + 112, 120 + hy
        d.poly([(sx, sy - 22), (sx + 13, sy + 2), (sx, sy + 14), (sx - 13, sy + 2)], fill=SWEAT_FILL, outline=OUTLINE, width=4)
    return img


def render_frame(t: float, segments: list) -> Image.Image:
    seg_idx = int(t // SEGMENT_SECONDS) % len(segments)
    action, expr_name = segments[seg_idx]
    lt = t - int(t // SEGMENT_SECONDS) * SEGMENT_SECONDS
    pose = _pose(action, lt)
    if pose["expr"]:
        expr_name = pose["expr"]
    layer = _draw_character(pose, expr_name)

    if pose["fall_shift"]:
        # rotate on a wider canvas so the fallen body is not clipped mid-turn
        wide = Image.new("RGBA", ((WIDTH + 400) * SS, HEIGHT * SS), (0, 0, 0, 0))
        wide.paste(layer, (pose["fall_shift"] * SS, 0))
        wide = wide.rotate(pose["lean"], resample=Image.BICUBIC,
                           center=((240 + pose["fall_shift"]) * SS, 540 * SS))
        layer = wide.crop((0, 0, WIDTH * SS, HEIGHT * SS))
    elif pose["lean"]:
        layer = layer.rotate(pose["lean"], resample=Image.BICUBIC,
                             center=(240 * SS, 540 * SS))
    if pose["spin"]:
        sx = max(0.07, abs(pose["spin"]))
        nw = max(4, int(WIDTH * SS * sx))
        resized = layer.resize((nw, HEIGHT * SS), Image.LANCZOS)
        canvas = Image.new("RGBA", layer.size, (0, 0, 0, 0))
        canvas.paste(resized, ((WIDTH * SS - nw) // 2, 0), resized)
        layer = canvas
    if pose["bob"]:
        canvas = Image.new("RGBA", layer.size, (0, 0, 0, 0))
        canvas.paste(layer, (0, int(pose["bob"] * SS)))
        layer = canvas
    return layer.resize((WIDTH, HEIGHT), Image.LANCZOS)


def _segment_plan(seed: int, n_segments: int) -> list:
    """Shuffled deck of all actions (reshuffled when exhausted) so every
    silly move appears in each loop with no early repeats."""
    rng = random.Random(seed)
    expr_pool = list(EXPRESSIONS.keys())
    plan, deck = [], []
    while len(plan) < n_segments:
        if not deck:
            deck = ACTIONS[:]
            rng.shuffle(deck)
        plan.append((deck.pop(), rng.choice(expr_pool)))
    # first segment always opens with a friendly bounce
    plan[0] = ("bounce", "grin")
    return plan


def generate_stickman_frames(out_dir, seed: int = 7, fps: int = FPS,
                              loop_seconds: int = LOOP_SECONDS) -> Path:
    """Draw the loop; returns the ffmpeg image2 pattern path."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    n_frames = int(fps * loop_seconds)
    n_segments = math.ceil(loop_seconds / SEGMENT_SECONDS)
    segments = _segment_plan(seed, n_segments)
    for i in range(n_frames):
        frame = render_frame(i / fps, segments)
        frame.save(out / f"frame_{i:04d}.png")
    return out / "frame_%04d.png"
