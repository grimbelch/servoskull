"""Sarcophagus Awakening - first-person optic of a Venerable Dreadnought.

Five-act awakening from centuries of stasis:
  1. Stasis      - dendritic frost crusts the glass over dim amber amniotic
                   fluid while a sluggish 16 BPM heartbeat ticks on phosphor.
  2. Awakening   - a Techmarine wake-rite ignites thermal rim coils; the frost
                   melts along its crystalline heightfield into rolling drops
                   as amniotic fluid drains across a sloshing meniscus wave.
  3. Shutter     - six heavy armored iris blades grind open mechanically and
                   optical focus snaps sharp onto a burning warzone.
  4. Combat      - rhythmic seismic footfalls rock a ruined Gothic warzone;
                   hostile silhouettes are locked and purged with assault-cannon
                   tracers, brass shell casings and heavy-flamer bursts
                   ("EVEN IN DEATH - I STILL SERVE").
  5. Slumber     - shutters grind shut, amniotic fluid refills and frost creeps
                   back over the glass before the next Chapter's Ancient wakes.
"""

from __future__ import annotations

import math
import random

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

from ._common import CX, CY, H, W, Session, font, lerp_color, scale

NAME = "dreadnought_wake"

_rng = random.Random()
_session = Session()

# Chapter profiles: (chapter, ancient_name, trim_col, weapon_r, weapon_l)
_ANCIENTS = [
    ("ULTRAMARINES",   "ANCIENT AGEMMAN",   (90, 165, 255),  "ASSAULT CANNON", "HEAVY FLAMER"),
    ("BLOOD ANGELS",   "ANCIENT MORIAR",    (245, 76, 66),   "ASSAULT CANNON", "HEAVY FLAMER"),
    ("DARK ANGELS",    "ANCIENT TELEMNUS",  (78, 225, 130),  "TWIN LASCANNON", "STORM BOLTER"),
    ("SPACE WOLVES",   "BJORN FELL-HANDED", (148, 200, 238), "ASSAULT CANNON", "HEAVY FLAMER"),
    ("IMPERIAL FISTS", "ANCIENT VORN",      (250, 202, 62),  "TWIN LASCANNON", "HEAVY FLAMER"),
    ("SALAMANDERS",    "VENERABLE BRAYARTH",(78, 235, 108),  "MULTI-MELTA",    "HEAVY FLAMER"),
    ("BLACK TEMPLARS", "ANCIENT TANKRED",   (232, 232, 240), "ASSAULT CANNON", "HEAVY FLAMER"),
]

_BATTLE_CRIES = [
    "EVEN IN DEATH - I STILL SERVE",
    "THE ANCIENT WALKS",
    "PURGE THE UNCLEAN",
    "FOR THE EMPEROR",
    "NONE SHALL STAND",
]

GREEN = (78, 242, 128)
GREEN_HI = (182, 255, 206)
GREEN_MID = (42, 178, 92)
GREEN_DIM = (34, 118, 62)
AMBER = (255, 186, 52)
RED = (255, 64, 48)
ICE_HI = (214, 244, 255)
ICE_LO = (82, 152, 196)

# Act timeline boundaries (seconds, total cycle = 108 s)
T_WAKE = 15.0
T_SHUTTER = 33.0
T_COMBAT = 40.0
T_SLUMBER = 88.0
T_CYCLE = 108.0

# ------------------------------------------------------------------ cached text
_TXT: dict = {}
_LEN: dict = {}


def _dyn(text: str) -> bool:
    return any(c.isdigit() for c in text)


def _tlen(text: str, size: int) -> float:
    k = (text, size)
    w = _LEN.get(k)
    if w is None:
        if _dyn(text) and len(text) > 1:
            return sum(_tlen(c, size) for c in text)
        if len(_LEN) > 500:
            _LEN.clear()
        w = _LEN[k] = font(size).getlength(text)
    return w


def _txt(d: ImageDraw.ImageDraw, x: float, y: float, text: str, fill, size: int = 9, shadow: bool = True) -> None:
    k = (text, size)
    m = _TXT.get(k)
    if m is None and len(text) > 1 and _dyn(text):
        for c in text:
            _txt(d, x, y, c, fill, size, shadow=shadow)
            x += _tlen(c, size)
        return
    if m is None:
        if len(_TXT) > 500:
            _TXT.clear()
        f = font(size)
        b = f.getbbox(text)
        m = Image.new("L", (max(1, int(b[2]) + 2), max(1, int(b[3]) + 2)), 0)
        ImageDraw.Draw(m).text((0, 0), text, fill=255, font=f)
        _TXT[k] = m
    ix, iy = int(round(x)), int(round(y))
    if shadow:
        d.bitmap((ix + 1, iy + 1), m, fill=(4, 8, 10))
    d.bitmap((ix, iy), m, fill=fill)


def _txtc(d: ImageDraw.ImageDraw, y: float, text: str, fill, size: int = 9, shadow: bool = True) -> None:
    _txt(d, CX - _tlen(text, size) * 0.5, y, text, fill, size, shadow=shadow)


# --------------------------------------------------------------- static maps
_YY, _XX = np.mgrid[0:H, 0:W].astype(np.float32)
_DX = _XX - CX + 0.5
_DY = _YY - CY + 0.5
_RR = np.hypot(_DX, _DY)
_ANG = np.arctan2(_DY, _DX)
_RN = _RR / 120.0
_SCAN = np.where((np.arange(H) % 2) == 0, 1.0, 0.88).astype(np.float32)[:, None, None]
_VIGN = np.clip(1.06 - 0.36 * _RN ** 2.4, 0.42, 1.0).astype(np.float32)[..., None]
_SCAN_VIGN = (_SCAN * _VIGN).astype(np.float32)
_COIL_RGB = (
    np.exp(-((_RR - 109.0) / 5.5) ** 2).astype(np.float32)[..., None]
    * np.array([255.0, 108.0, 24.0], dtype=np.float32)[None, None, :]
)

# Pre-rendered closed armored iris shutter backdrop (under frost & amniotic fluid)
def _make_closed_shutter_bg() -> np.ndarray:
    im = Image.new("RGB", (W, H), (8, 12, 14))
    d = ImageDraw.Draw(im)
    for i in range(6):
        a0 = i * (math.pi / 3.0)
        a1 = a0 + math.pi / 3.0 + 0.18
        p0 = (CX, CY)
        p1 = (CX + math.cos(a0 + 0.36) * 68.0, CY + math.sin(a0 + 0.36) * 68.0)
        p2 = (CX + math.cos(a1) * 145.0, CY + math.sin(a1) * 145.0)
        p3 = (CX + math.cos(a0 - 0.10) * 145.0, CY + math.sin(a0 - 0.10) * 145.0)
        shade = 24 + (i % 2) * 8
        d.polygon([p0, p1, p2, p3], fill=(shade, shade + 2, shade + 5), outline=(68, 74, 80))
        mid = ((p0[0] + p1[0]) * 0.5, (p0[1] + p1[1]) * 0.5)
        d.ellipse([mid[0] - 2, mid[1] - 2, mid[0] + 2, mid[1] + 2], fill=(88, 86, 78))
    d.ellipse([CX - 18, CY - 18, CX + 18, CY + 18], fill=(20, 22, 26), outline=(145, 115, 58), width=2)
    d.ellipse([CX - 6, CY - 6, CX + 6, CY + 6], outline=AMBER)
    return np.asarray(im, dtype=np.float32)


_CHAMBER_BG = _make_closed_shutter_bg()

# Precompute wave X coordinates (1D!) so amniotic meniscus costs ~0.05 ms per frame
_X_ROW = np.arange(W, dtype=np.float32)
_LIQ_BASE = np.array([86.0, 68.0, 24.0], dtype=np.float32)
_LIQ_DEEP = np.array([-36.0, -18.0, 12.0], dtype=np.float32)
_MEN_COL = np.array([235.0, 196.0, 102.0], dtype=np.float32)
_WET_COL = np.array([155.0, 222.0, 255.0], dtype=np.float32)


def _build_frost_maps() -> tuple[np.ndarray, np.ndarray]:
    """Precompute dendritic ice heightfield and static RGB crystal texture once."""
    g = np.random.default_rng(40407)
    n1 = np.asarray(Image.fromarray((g.uniform(0, 255, (14, 14))).astype(np.uint8), "L").resize((W, H), Image.BICUBIC), np.float32) / 255.0
    n2 = np.asarray(Image.fromarray((g.uniform(0, 255, (38, 38))).astype(np.uint8), "L").resize((W, H), Image.BICUBIC), np.float32) / 255.0
    n3 = np.asarray(Image.fromarray((g.uniform(0, 255, (92, 92))).astype(np.uint8), "L").resize((W, H), Image.BICUBIC), np.float32) / 255.0

    ang_w = _ANG + (n1 - 0.5) * 0.55
    needles = (
        0.48 * np.abs(np.cos(ang_w * 9.0 + _RN * 5.0))
        + 0.32 * np.abs(np.cos(ang_w * 21.0 - _RN * 9.0))
        + 0.20 * np.abs(np.cos(ang_w * 37.0 + n2 * 4.0))
    ) ** 1.65

    frost = np.clip(
        0.26 + 0.58 * (_RN ** 1.15) + 0.34 * needles * (0.35 + 0.65 * _RN) + 0.22 * (n2 - 0.5) + 0.14 * (n3 - 0.5),
        0.0, 1.35,
    ).astype(np.float32)
    sparkle = np.clip((needles * 0.72 + n3 * 0.58 - 0.44) * 2.2, 0.0, 1.0).astype(np.float32)
    ice_rgb = (
        np.array(ICE_LO, dtype=np.float32)[None, None, :] * (1.0 - sparkle[..., None])
        + np.array(ICE_HI, dtype=np.float32)[None, None, :] * sparkle[..., None]
    ).astype(np.float32)
    return frost, ice_rgb


_FROST_MAP, _ICE_RGB = _build_frost_maps()


def _build_battlefield_bg(seed: int) -> np.ndarray:
    """Build an atmospheric ruined Gothic 40k battlefield backdrop (280x280 for stride pan)."""
    BW, BH = 280, 280
    g = random.Random(seed)
    yy = np.arange(BH, dtype=np.float32)[:, None] / BH
    xx = np.arange(BW, dtype=np.float32)[None, :] / BW

    horizon_y = 0.54
    above = yy < horizon_y
    u_sky = np.clip(yy / horizon_y, 0.0, 1.0)
    # Smoldering battle-haze with glowing ash clouds near the horizon
    smoke = 0.5 + 0.5 * np.sin(xx * 9.5 + yy * 4.0 + g.uniform(0, 6)) * np.cos(xx * 5.2 - yy * 7.0)
    sky_r = 14.0 + (148.0 + 34.0 * smoke) * (u_sky ** 2.0)
    sky_g = 10.0 + (54.0 + 18.0 * smoke) * (u_sky ** 2.5)
    sky_b = 14.0 + (18.0 + 6.0 * smoke) * (u_sky ** 2.2)

    u_gnd = np.clip((yy - horizon_y) / (1.0 - horizon_y), 0.0, 1.0)
    # Perspective mud/ash ridges fading into distant fire-glow
    ridge = 0.5 + 0.5 * np.sin(yy * 58.0 + np.sin(xx * 14.0) * 1.4)
    gnd_r = 46.0 * (1.0 - 0.68 * u_gnd) + 8.0 + 9.0 * ridge * (1.0 - u_gnd * 0.5)
    gnd_g = 26.0 * (1.0 - 0.68 * u_gnd) + 6.0 + 5.0 * ridge * (1.0 - u_gnd * 0.5)
    gnd_b = 20.0 * (1.0 - 0.68 * u_gnd) + 6.0 + 3.0 * ridge * (1.0 - u_gnd * 0.5)

    sky = np.empty((BH, BW, 3), dtype=np.float32)
    sky[..., 0] = np.where(above, sky_r, gnd_r)
    sky[..., 1] = np.where(above, sky_g, gnd_g)
    sky[..., 2] = np.where(above, sky_b, gnd_b)

    img = Image.fromarray(np.clip(sky, 0, 255).astype(np.uint8), "RGB")
    d = ImageDraw.Draw(img)
    hy = int(BH * horizon_y)

    # Distant smoke plumes billowing upward from ruined cathedral bastions
    for _ in range(7):
        sx = g.randint(15, BW - 15)
        for k in range(8):
            r = 8 + k * 5
            px = sx + k * g.randint(2, 6)
            py = hy - 14 - k * 11
            d.ellipse([px - r, py - r * 0.7, px + r, py + r * 0.7], fill=(22 + k, 14 + k // 2, 14 + k // 2))

    # Jagged Gothic cathedral ruins, shattered buttresses & spires on the skyline
    x = -6
    while x < BW + 8:
        w = g.randint(16, 36)
        h = g.randint(18, 68)
        col = (20, 13, 14)
        rim = (112, 46, 22)
        # Broken stepped wall silhouette
        top_l = hy - h + g.randint(-6, 6)
        top_r = hy - h + g.randint(-6, 6)
        pts = [(x, hy + 2), (x, top_l)]
        if g.random() < 0.65:
            # Shattered cathedral gable / pointed spire
            peak_h = g.randint(14, 34)
            pts.append((x + w * 0.32, top_l - peak_h * 0.45))
            pts.append((x + w * 0.50, min(top_l, top_r) - peak_h))
            pts.append((x + w * 0.72, top_r - peak_h * 0.35))
        else:
            # Jagged blasted battlement
            pts.append((x + w * 0.35, top_l + g.randint(4, 14)))
            pts.append((x + w * 0.65, top_r - g.randint(2, 10)))
        pts += [(x + w, top_r), (x + w, hy + 2)]
        d.polygon(pts, fill=col)
        # Faint fiery backlight along upper broken edges
        d.line(pts[1:-1], fill=rim, width=1)

        # Occasional glowing pointed Gothic lancet ruins (not uniform squares)
        if h > 30 and g.random() < 0.55:
            lx = x + w * 0.5
            ly = hy - h * 0.52
            d.polygon([(lx - 2.5, ly + 8), (lx - 2.5, ly - 1), (lx, ly - 6), (lx + 2.5, ly - 1), (lx + 2.5, ly + 8)],
                      fill=(178, 72, 24))
        x += w - g.randint(3, 8)

    # Foreground scorched trenches, jagged barbed-wire posts & blast rubble
    for row_y, alpha_c in ((hy + 12, (32, 20, 16)), (hy + 32, (24, 15, 13)), (hy + 58, (16, 11, 10))):
        pts_r = [(0, row_y)]
        for rx in range(14, BW + 14, 18):
            pts_r.append((rx, row_y + g.randint(-4, 5)))
        d.line(pts_r, fill=(58, 34, 22), width=1)
        d.line([(p[0], p[1] + 2) for p in pts_r], fill=alpha_c, width=3)

    return np.asarray(img, dtype=np.float32)


# ----------------------------------------------------------------------- state
_S: dict = {}


def _new_cycle(t: float) -> None:
    anc = _rng.choice(_ANCIENTS)
    if _S and anc[0] == _S.get("chapter"):
        anc = _rng.choice(_ANCIENTS)

    bubbles = [[_rng.uniform(30, 210), _rng.uniform(30, 220), _rng.uniform(1.5, 4.5), _rng.uniform(8, 22)]
               for _ in range(24)]
    drops = [[_rng.uniform(38, 202), _rng.uniform(28, 115), _rng.uniform(1.8, 3.4), _rng.uniform(14, 34), _rng.uniform(0.2, 0.7)]
             for _ in range(11)]
    embers = [[_rng.uniform(0, 240), _rng.uniform(20, 230), _rng.uniform(-18, -4), _rng.uniform(-22, -6), _rng.uniform(0, 6.28)]
              for _ in range(34)]

    _S.clear()
    _S.update(
        t0=t,
        last_t=t,
        chapter=anc[0],
        ancient=anc[1],
        trim=anc[2],
        w_right=anc[3],
        w_left=anc[4],
        century=_rng.choice(["II", "III", "IV", "VI", "VIII", "IX"]),
        bg=_build_battlefield_bg(_rng.randrange(1 << 28)),
        bubbles=bubbles,
        drops=drops,
        embers=embers,
        ekg=[0.0] * 64,
        ekg_acc=0.0,
        hb_phase=0.0,
        bpm=16.0,
        stride_phase=0.0,
        steps=0,
        aim_x=float(CX),
        aim_y=124.0,
        targets=[],
        next_tgt=T_COMBAT + 1.0,
        tracers=[],
        casings=[],
        flames=[],
        sparks=[],
        gun_cd=0.0,
        flame_until=0.0,
        next_flame=T_COMBAT + 9.0,
        armor=100,
        hit_glitch=0.0,
        next_incoming=T_COMBAT + 8.0,
        cry=_BATTLE_CRIES[0],
        cry_t=T_COMBAT + 1.0,
    )


def _reset() -> None:
    _S.clear()
    _new_cycle(0.0)


def _pqrst(u: float) -> float:
    if 0.08 < u < 0.16:
        return 0.22 * math.sin((u - 0.08) / 0.08 * math.pi)
    if 0.20 < u < 0.23:
        return -0.25
    if 0.23 <= u < 0.27:
        return 1.0 * math.sin((u - 0.23) / 0.04 * math.pi)
    if 0.27 <= u < 0.30:
        return -0.35
    if 0.38 < u < 0.50:
        return 0.32 * math.sin((u - 0.38) / 0.12 * math.pi)
    return 0.0


def _update(t: float, dt: float) -> None:
    S = _S
    lt = t - S["t0"]
    if lt >= T_CYCLE:
        _new_cycle(t)
        return

    if lt < T_WAKE:
        bpm = 16.0
    elif lt < T_SHUTTER:
        u = (lt - T_WAKE) / (T_SHUTTER - T_WAKE)
        bpm = 16.0 + 72.0 * u
    elif lt < T_SLUMBER:
        bpm = 88.0 + 10.0 * math.sin(lt * 0.7)
    else:
        u = min(1.0, (lt - T_SLUMBER) / (T_CYCLE - T_SLUMBER))
        bpm = 88.0 - 72.0 * u
    S["bpm"] = bpm

    S["hb_phase"] = (S["hb_phase"] + dt * (bpm / 60.0)) % 1.0
    S["ekg_acc"] += dt
    if S["ekg_acc"] >= 0.04:
        S["ekg_acc"] = 0.0
        S["ekg"] = S["ekg"][1:] + [_pqrst(S["hb_phase"])]

    for b in S["bubbles"]:
        b[1] -= b[3] * dt
        b[0] += math.sin(t * 2.1 + b[2]) * 4.0 * dt
        if b[1] < 16.0:
            b[1] = 228.0
            b[0] = _rng.uniform(34, 206)

    if T_WAKE + 2.0 < lt < T_SHUTTER + 1.0:
        u_melt = (lt - T_WAKE) / (T_SHUTTER - T_WAKE)
        for dr in S["drops"]:
            if u_melt > dr[4]:
                dr[1] += dr[3] * dt
                dr[0] += math.sin(dr[1] * 0.08) * 3.5 * dt
                if dr[1] > 232.0:
                    dr[1] = _rng.uniform(22, 65)
                    dr[0] = _rng.uniform(44, 196)

    if T_SHUTTER < lt < T_SLUMBER:
        if lt >= T_COMBAT:
            old = S["stride_phase"]
            S["stride_phase"] += dt * 3.1
            if int(old / math.pi) != int(S["stride_phase"] / math.pi):
                S["steps"] += 1

        for em in S["embers"]:
            em[0] += (em[2] + 6.0 * math.sin(t * 1.6 + em[4])) * dt
            em[1] += em[3] * dt
            if em[0] < 0 or em[1] < 0:
                em[0] = _rng.uniform(60, 250)
                em[1] = _rng.uniform(140, 240)

        alive = [tg for tg in S["targets"] if tg[6]]
        if lt >= S["next_tgt"] and len(alive) < 3:
            S["next_tgt"] = lt + _rng.uniform(2.8, 5.2)
            tx = _rng.uniform(56.0, 184.0)
            ty = _rng.uniform(118.0, 146.0)
            kind = _rng.choice(["ORK", "HERETIC", "WALKER"])
            hp = 4 if kind == "WALKER" else 2
            S["targets"].append([tx, ty, hp, hp, kind, -9.0, True])
            alive = [tg for tg in S["targets"] if tg[6]]

        tgt = alive[0] if alive else None
        if tgt is not None:
            S["aim_x"] += (tgt[0] - S["aim_x"]) * min(1.0, dt * 4.8)
            S["aim_y"] += (tgt[1] - S["aim_y"]) * min(1.0, dt * 4.8)
        else:
            S["aim_x"] += (CX + 26.0 * math.sin(lt * 0.6) - S["aim_x"]) * min(1.0, dt * 2.0)
            S["aim_y"] += (128.0 - S["aim_y"]) * min(1.0, dt * 2.0)

        S["gun_cd"] -= dt
        if lt >= T_COMBAT and tgt is not None and S["gun_cd"] <= 0.0 and math.hypot(tgt[0] - S["aim_x"], tgt[1] - S["aim_y"]) < 14.0:
            is_las = "LAS" in S["w_right"] or "MELTA" in S["w_right"]
            S["gun_cd"] = 0.52 if is_las else 0.11
            hx = tgt[0] + _rng.uniform(-5, 5)
            hy = tgt[1] + _rng.uniform(-5, 5)
            col = (255, 85, 65) if is_las else (255, 228, 120)
            S["tracers"].append([188.0, 206.0, hx, hy, 0.0, col])
            if not is_las and len(S["casings"]) < 32:
                S["casings"].append([172.0, 194.0, _rng.uniform(28, 62), _rng.uniform(-68, -28), _rng.uniform(0, 6.28), 0.0])
            for _ in range(5):
                if len(S["sparks"]) < 80:
                    S["sparks"].append([hx, hy, _rng.uniform(-55, 55), _rng.uniform(-65, 25), 0.0])
            tgt[5] = lt
            tgt[2] -= 1
            if tgt[2] <= 0:
                tgt[6] = False
                for _ in range(16):
                    if len(S["sparks"]) < 90:
                        S["sparks"].append([tgt[0], tgt[1], _rng.uniform(-85, 85), _rng.uniform(-95, 35), 0.0])

        if lt >= S["next_flame"] and lt < T_SLUMBER - 6.0:
            S["flame_until"] = lt + 2.5
            S["next_flame"] = lt + _rng.uniform(11.0, 17.0)
            S["cry"] = _rng.choice(_BATTLE_CRIES)
            S["cry_t"] = lt
        if lt < S["flame_until"]:
            for _ in range(4):
                if len(S["flames"]) < 85:
                    S["flames"].append([
                        46.0 + _rng.uniform(-4, 4), 204.0,
                        _rng.uniform(44, 94), _rng.uniform(-98, -48),
                        0.0, _rng.uniform(4.5, 9.5),
                    ])

        if lt >= S["next_incoming"]:
            S["next_incoming"] = lt + _rng.uniform(8.0, 15.0)
            S["hit_glitch"] = 0.42
            S["armor"] = max(72, S["armor"] - _rng.randint(1, 4))
            ix, iy = _rng.uniform(60, 180), _rng.uniform(60, 175)
            for _ in range(14):
                if len(S["sparks"]) < 90:
                    S["sparks"].append([ix, iy, _rng.uniform(-95, 95), _rng.uniform(-95, 95), 0.0])

        S["hit_glitch"] = max(0.0, S["hit_glitch"] - dt)
        S["targets"] = [tg for tg in S["targets"] if tg[6] or lt - tg[5] < 0.4]
        S["tracers"] = [[a, b, c, e, age + dt, col] for a, b, c, e, age, col in S["tracers"] if age + dt < 0.16]
        keep_cas = []
        for ca in S["casings"]:
            ca[5] += dt
            if ca[5] < 0.85:
                ca[0] += ca[2] * dt
                ca[1] += ca[3] * dt
                ca[3] += 180.0 * dt
                ca[4] += 11.0 * dt
                keep_cas.append(ca)
        S["casings"] = keep_cas

        keep_fl = []
        for fl in S["flames"]:
            fl[4] += dt
            if fl[4] < 0.68:
                fl[0] += fl[2] * dt
                fl[1] += fl[3] * dt
                fl[3] -= 18.0 * dt
                fl[5] += dt * 16.0
                keep_fl.append(fl)
        S["flames"] = keep_fl

        keep_sp = []
        for sp in S["sparks"]:
            sp[4] += dt
            if sp[4] < 0.52:
                sp[0] += sp[2] * dt
                sp[1] += sp[3] * dt
                sp[3] += 120.0 * dt
                keep_sp.append(sp)
        S["sparks"] = keep_sp


# ------------------------------------------------------------------- drawing

def _draw_iris_shutters(d: ImageDraw.ImageDraw, open_u: float, trim: tuple[int, int, int]) -> None:
    """Six heavy interlocking armored steel shutter blades grinding radially open."""
    if open_u >= 0.995:
        return
    ap_r = 124.0 * (open_u ** 1.25)
    twist = open_u * 0.52
    for i in range(6):
        a0 = twist + i * (math.pi / 3.0)
        a1 = a0 + math.pi / 3.0 + 0.18
        p0 = (CX + math.cos(a0) * ap_r, CY + math.sin(a0) * ap_r)
        p1 = (CX + math.cos(a0 + 0.36) * (ap_r + 68.0), CY + math.sin(a0 + 0.36) * (ap_r + 68.0))
        p2 = (CX + math.cos(a1) * 145.0, CY + math.sin(a1) * 145.0)
        p3 = (CX + math.cos(a0 - 0.10) * 145.0, CY + math.sin(a0 - 0.10) * 145.0)
        shade = 26 + (i % 2) * 8
        d.polygon([p0, p1, p2, p3], fill=(shade, shade + 2, shade + 4), outline=(74, 78, 84))
        mid = ((p0[0] + p1[0]) * 0.5, (p0[1] + p1[1]) * 0.5)
        d.ellipse([mid[0] - 2, mid[1] - 2, mid[0] + 2, mid[1] + 2], fill=(95, 92, 84))

    if open_u < 0.18:
        k = 1.0 - open_u / 0.18
        r = 18.0 + open_u * 30.0
        d.ellipse([CX - r, CY - r, CX + r, CY + r], fill=(22, 24, 28), outline=scale(trim, k), width=2)
        d.ellipse([CX - 6, CY - 6, CX + 6, CY + 6], outline=scale(AMBER, k))


def _draw_hostile(d: ImageDraw.ImageDraw, tg: list, bob_x: float, bob_y: float, lt: float) -> None:
    tx, ty, _, _, kind, hit_t, _ = tg
    x, y = tx + bob_x, ty + bob_y
    flash = (lt - hit_t) < 0.14
    col = (255, 248, 205) if flash else (255, 96, 56)
    body = (120, 36, 24) if flash else (18, 12, 12)

    if kind == "WALKER":
        d.rectangle([x - 10, y - 16, x + 10, y + 2], fill=body, outline=col)
        d.line([(x - 6, y + 2), (x - 9, y + 12)], fill=col, width=2)
        d.line([(x + 6, y + 2), (x + 9, y + 12)], fill=col, width=2)
        d.line([(x - 10, y - 8), (x - 16, y - 2)], fill=col, width=2)
        d.line([(x + 10, y - 8), (x + 17, y - 10)], fill=col, width=2)
    else:
        d.ellipse([x - 4, y - 14, x + 4, y - 7], fill=body, outline=col)
        d.polygon([(x - 7, y - 7), (x + 7, y - 7), (x + 5, y + 5), (x - 5, y + 5)], fill=body, outline=col)
        d.line([(x - 3, y + 5), (x - 5, y + 12)], fill=col, width=2)
        d.line([(x + 3, y + 5), (x + 5, y + 12)], fill=col, width=2)


def _draw_combat_scene(d: ImageDraw.ImageDraw, S: dict, lt: float, t: float, bob_x: float, bob_y: float) -> None:
    """Draw battlefield entities, foreground Dreadnought weapon mounts and combat fire."""
    for tg in S["targets"]:
        _draw_hostile(d, tg, bob_x * 0.4, bob_y * 0.5, lt)

    for ex, ey, _, _, ph in S["embers"]:
        k = 0.5 + 0.5 * math.sin(t * 5.0 + ph)
        d.rectangle([ex, ey, ex + 1, ey + 1], fill=(int(255 * k), int(125 * k), int(30 * k)))

    # Left Heavy Flamer billowing promethium fire
    for fx, fy, _, _, age, rad in S["flames"]:
        u = age / 0.68
        col = lerp_color((255, 245, 190), (225, 64, 16), min(1.0, u * 1.35))
        if u > 0.65:
            col = lerp_color(col, (60, 24, 18), (u - 0.65) / 0.35)
        d.ellipse([fx - rad, fy - rad, fx + rad, fy + rad], fill=col)

    # Right arm tracers + muzzle bloom
    muzzle = False
    for x0_, y0_, x1_, y1_, age, col in S["tracers"]:
        k = 1.0 - age / 0.16
        d.line([(x0_, y0_), (x1_, y1_)], fill=scale(col, k), width=3 if age < 0.06 else 1)
        d.line([(x0_, y0_), (x1_, y1_)], fill=scale((255, 252, 230), k), width=1)
        if age < 0.06:
            muzzle = True
    if muzzle:
        d.ellipse([164, 182, 218, 232], fill=(255, 188, 68))
        d.ellipse([176, 192, 206, 222], fill=(255, 248, 220))

    # Foreground lower-corner Dreadnought weapon muzzles bobbing with stride
    dy_w = bob_y * 0.55
    # Left heavy flamer nozzle + pilot light
    d.polygon([(18, 236 + dy_w), (44, 196 + dy_w), (58, 206 + dy_w), (42, 240 + dy_w)],
              fill=(24, 24, 28), outline=(72, 68, 60))
    pilot = 0.7 + 0.3 * math.sin(t * 16.0)
    d.ellipse([48, 196 + dy_w, 56, 204 + dy_w], fill=(int(255 * pilot), int(150 * pilot), 30))
    # Right assault cannon / twin lascannon barrel housing
    d.polygon([(222, 236 + dy_w), (196, 196 + dy_w), (182, 206 + dy_w), (198, 240 + dy_w)],
              fill=(24, 24, 28), outline=(78, 76, 70))
    if muzzle:
        d.line([(186, 202 + dy_w), (194, 198 + dy_w)], fill=(255, 230, 140), width=2)

    # Ejected spinning brass shell casings
    for cx_, cy_, _, _, rot, age in S["casings"]:
        k = 1.0 - age / 0.85
        dx_, dy_ = math.cos(rot) * 3.5, math.sin(rot) * 3.5
        d.line([(cx_ - dx_, cy_ - dy_), (cx_ + dx_, cy_ + dy_)], fill=scale((250, 200, 75), k), width=2)

    # Impact & ricochet sparks
    for sx, sy, vx, vy, age in S["sparks"]:
        k = 1.0 - age / 0.52
        d.line([(sx, sy), (sx - vx * 0.035, sy - vy * 0.035)], fill=scale((255, 225, 130), k))


def _draw_combat_hud(d: ImageDraw.ImageDraw, S: dict, lt: float, t: float) -> None:
    """Combat phosphor HUD overlay floating cleanly on the optical glass."""
    ax, ay = S["aim_x"], S["aim_y"]
    locked = any(tg[6] and math.hypot(tg[0] - ax, tg[1] - ay) < 16 for tg in S["targets"])
    rc = RED if locked else AMBER
    r = 12
    d.ellipse([ax - r, ay - r, ax + r, ay + r], outline=rc, width=1)
    for sxn, syn in ((1, 0), (-1, 0), (0, 1), (0, -1)):
        d.line([(ax + sxn * 7, ay + syn * 7), (ax + sxn * 17, ay + syn * 17)], fill=rc)
    d.point((ax, ay), fill=GREEN_HI)

    d.arc([CX - 104, CY - 104, CX + 104, CY + 104], 150, 210, fill=GREEN_DIM, width=2)
    d.arc([CX - 104, CY - 104, CX + 104, CY + 104], -30, 30, fill=GREEN_DIM, width=2)
    arm_u = S["armor"] / 100.0
    d.arc([CX - 104, CY - 104, CX + 104, CY + 104], 210 - 60 * arm_u, 210,
          fill=GREEN if arm_u > 0.85 else AMBER, width=3)

    _txtc(d, 22, S["ancient"], S["trim"], 9)
    _txtc(d, 34, S["chapter"], GREEN_MID, 8)
    _txt(d, 26, 174, "ARM %d%%" % S["armor"], GREEN if S["armor"] > 80 else AMBER, 8)
    lf = (S["steps"] % 2) == 0
    d.rectangle([182, 174, 190, 180], fill=GREEN_HI if lf else None, outline=GREEN_DIM)
    d.rectangle([194, 174, 202, 180], fill=GREEN_HI if not lf else None, outline=GREEN_DIM)

    if lt - S["cry_t"] < 5.0:
        _txtc(d, 196, S["cry"], AMBER if int(t * 4) % 2 == 0 or (lt - S["cry_t"]) > 1.0 else GREEN_HI, 9)
    else:
        _txtc(d, 196, S["w_right"] + " // ONLINE", GREEN_MID if lt > T_COMBAT else GREEN_DIM, 8)


def render(bezel, mask, now: float) -> Image.Image:
    if _session.fresh(now) or not _S:
        _reset()
    t = _session.t(now)
    dt = min(0.1, max(0.0, t - _S.get("last_t", t)))
    _S["last_t"] = t
    _update(t, dt)
    S = _S
    lt = t - S["t0"]

    # Act parameters
    if lt < T_WAKE:
        frost_melt = 0.02
        fluid_y = 6.0
        shutter_open = 0.0
        coil_heat = 0.0
        focus = 0.0
    elif lt < T_SHUTTER:
        u = (lt - T_WAKE) / (T_SHUTTER - T_WAKE)
        coil_heat = math.sin(min(1.0, u / 0.85) * math.pi)
        frost_melt = min(1.42, (u ** 1.15) * 1.48)
        du = max(0.0, min(1.0, (u - 0.20) / 0.75))
        fluid_y = 6.0 + 244.0 * (du * du * (3.0 - 2.0 * du))
        shutter_open = 0.0
        focus = 0.0
    elif lt < T_COMBAT:
        u = (lt - T_SHUTTER) / (T_COMBAT - T_SHUTTER)
        coil_heat = max(0.0, 0.35 * (1.0 - u))
        frost_melt = 1.5
        fluid_y = 252.0
        shutter_open = min(1.0, (u / 0.65) ** 1.15)
        focus = max(0.0, min(1.0, (u - 0.25) / 0.72))
    elif lt < T_SLUMBER:
        coil_heat = 0.0
        frost_melt = 1.5
        fluid_y = 252.0
        shutter_open = 1.0
        focus = 1.0
    else:
        u = min(1.0, (lt - T_SLUMBER) / (T_CYCLE - T_SLUMBER))
        coil_heat = 0.0
        shutter_open = max(0.0, 1.0 - min(1.0, u / 0.26))
        focus = shutter_open
        ru = max(0.0, min(1.0, (u - 0.22) / 0.50))
        fluid_y = 250.0 - 244.0 * (ru * ru * (3.0 - 2.0 * ru))
        fu = max(0.0, min(1.0, (u - 0.42) / 0.58))
        frost_melt = 1.42 * (1.0 - fu) + 0.02

    # --- Step 1: Build base numpy frame (either battlefield backdrop or recessed chamber)
    bob_y = -abs(math.sin(S["stride_phase"])) * 6.5 if lt >= T_COMBAT else 0.0
    bob_x = math.sin(S["stride_phase"]) * 4.5 if lt >= T_COMBAT else 0.0
    if shutter_open > 0.01:
        pan_x = 18.0 + 14.0 * math.sin((lt - T_SHUTTER) * 0.22) + bob_x
        pan_y = 18.0 + bob_y
        if S["hit_glitch"] > 0.0:
            pan_x += _rng.uniform(-4.0, 4.0) * S["hit_glitch"]
            pan_y += _rng.uniform(-4.0, 4.0) * S["hit_glitch"]
        x0 = int(max(0, min(39, round(pan_x))))
        y0 = int(max(0, min(39, round(pan_y))))
        frame = S["bg"][y0:y0 + H, x0:x0 + W].copy()

        art_glow = max(0.0, math.sin(t * 1.9) * math.sin(t * 4.3)) ** 3
        if art_glow > 0.05:
            frame[50:155, :, 0] += art_glow * 55.0
            frame[50:155, :, 1] += art_glow * 24.0
        if focus < 0.75:
            flare = (1.0 - focus / 0.75) ** 1.5 * 135.0
            frame += np.array([flare, flare * 0.80, flare * 0.42], dtype=np.float32)
        if S["hit_glitch"] > 0.08:
            row0 = _rng.randint(40, 170)
            frame[row0:row0 + 10] = np.roll(frame[row0:row0 + 10], _rng.randint(-12, 12), axis=1)
            frame[row0:row0 + 10, :, 0] += 70.0
        if focus < 0.94:
            im_b = Image.fromarray(np.clip(frame, 0, 255).astype(np.uint8), "RGB")
            im_b = im_b.resize((72, 72), Image.BOX).filter(ImageFilter.GaussianBlur(1.4 * (1.0 - focus))).resize((W, H), Image.BILINEAR)
            frame = np.asarray(im_b, dtype=np.float32)
    else:
        frame = _CHAMBER_BG.copy()

    # --- Step 2: Vectorized liquid meniscus, thermal coils, dendritic frost & CRT scanlines
    # (Done once in NumPy BEFORE converting to PIL so we never round-trip twice!)
    if fluid_y < 246.0:
        # 1D sloshing wave profile broadcast across rows
        surf_row = (
            fluid_y
            + 6.0 * math.sin(t * 2.4) * np.sin((_X_ROW - CX) * 0.032 + t * 1.9)
            + 2.4 * np.cos(_X_ROW * 0.06 - t * 3.1)
        )[None, :]
        dy_surf = _YY - surf_row
        sub = dy_surf >= 0.0
        depth_u = np.clip(dy_surf * (1.0 / 160.0), 0.0, 1.0)
        alpha = np.where(sub, 0.72, 0.0)[..., None]
        frame = frame * (1.0 - alpha) + (_LIQ_BASE[None, None, :] + _LIQ_DEEP[None, None, :] * depth_u[..., None]) * alpha
        if fluid_y > 10.0:
            men = np.exp(-((dy_surf * 0.45) ** 2))
            frame += men[..., None] * _MEN_COL[None, None, :]

    if coil_heat > 0.01:
        pulse = 0.84 + 0.16 * math.sin(t * 14.0)
        frame += _COIL_RGB * (coil_heat * pulse)

    if frost_melt < 1.38:
        diff = _FROST_MAP - frost_melt
        cov = np.clip(diff * 4.2, 0.0, 1.0)[..., None]
        frame = frame * (1.0 - cov * 0.78) + _ICE_RGB * (cov * 0.84)
        if frost_melt > 0.05:
            wet = np.exp(-(((diff - 0.06) * 16.5) ** 2))[..., None]
            frame += wet * (_WET_COL * 0.55)

    np.multiply(frame, _SCAN_VIGN, out=frame)
    img = Image.fromarray(np.clip(frame, 0, 255).astype(np.uint8), "RGB")
    d = ImageDraw.Draw(img)

    # --- Step 3: PIL vector layers (combat entities -> shutters -> bubbles/drops -> HUD)
    if shutter_open > 0.05:
        _draw_combat_scene(d, S, lt, t, bob_x, bob_y)

    if 0.01 < shutter_open < 0.995:
        _draw_iris_shutters(d, shutter_open, S["trim"])

    if fluid_y < 236.0:
        for bx, by, br, _ in S["bubbles"]:
            if by > fluid_y + 4.0 and (bx - CX) ** 2 + (by - CY) ** 2 < 108 ** 2:
                d.ellipse([bx - br, by - br, bx + br, by + br], outline=(210, 184, 102))
                d.point((bx - br * 0.35, by - br * 0.35), fill=(255, 242, 195))

    if T_WAKE + 2.0 < lt < T_SHUTTER + 1.0:
        u_melt = (lt - T_WAKE) / (T_SHUTTER - T_WAKE)
        for dx_, dy_, dr, _, thresh in S["drops"]:
            if u_melt > thresh and (dx_ - CX) ** 2 + (dy_ - CY) ** 2 < 106 ** 2:
                d.line([(dx_, dy_ - 12), (dx_, dy_ - dr)], fill=(95, 148, 174), width=1)
                d.ellipse([dx_ - dr, dy_ - dr, dx_ + dr, dy_ + dr], fill=(125, 190, 222), outline=(220, 248, 255))
                d.point((dx_ - 1, dy_ - 1), fill=(255, 255, 255))

    # Optical glass HUD floats cleanly ON TOP of shutters/frost
    if shutter_open >= 0.72:
        _draw_combat_hud(d, S, lt, t)
    else:
        ekg = S["ekg"]
        e_pts = [(56 + i * 2.0, 166.0 - ekg[i] * 14.0) for i in range(len(ekg))]
        ec = AMBER if (T_WAKE <= lt < T_SHUTTER) else GREEN
        # Shadow pass on EKG so it reads cleanly over sparkling white frost
        d.line([(p[0] + 1, p[1] + 1) for p in e_pts], fill=(4, 10, 12), width=2)
        d.line(e_pts, fill=ec, width=1)
        d.ellipse([e_pts[-1][0] - 1.5, e_pts[-1][1] - 1.5, e_pts[-1][0] + 1.5, e_pts[-1][1] + 1.5], fill=GREEN_HI)

        _txtc(d, 26, S["ancient"], GREEN_HI if lt >= T_WAKE else GREEN, 10)
        _txtc(d, 40, S["chapter"], S["trim"], 8)
        _txtc(d, 184, "HEARTBEAT %d BPM" % int(S["bpm"]), ec, 9)

        if lt < T_WAKE:
            _txtc(d, 198, "STASIS: CENTURY " + S["century"], GREEN, 9)
        elif lt < T_WAKE + 6.0:
            col = AMBER if int(t * 6) % 2 == 0 else RED
            _txtc(d, 198, "WAKE-RITE // WAR CALLS", col, 9)
        elif lt < T_SHUTTER:
            _txtc(d, 198, "DEFROST & DRAIN // MIU SYNC", AMBER, 9)
        elif lt < T_COMBAT:
            _txtc(d, 198, "UNSEALING OCULAR SHUTTER", GREEN_HI, 9)
        else:
            _txtc(d, 198, "RE-ENTERING STASIS", GREEN, 9)

    return img
