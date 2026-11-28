"""Underhive Sump Plunge - a servo-skull dives down Hive Primus (Necromunda).

Staring straight down a miles-deep circular ventilation shaft of Hive Primus,
concentric iron bulkhead ribs, vertical promethium pipes, steel catwalks and
giant spinning exhaust turbines rush upward past the round rim in 3D
perspective.  An auspex altimeter descends from The Spire (+12,000m) through
Hive City (smog, sweeping Enforcer searchlights), into The Underhive (broken
gantries, sparking conduits, live House Escher vs Goliath tracer firefights),
all the way to the luminescent emerald Sump (-2,800m) before suspensors fire
full-burn to ascend again.
"""

from __future__ import annotations

import math
import random

import numpy as np
from PIL import Image, ImageDraw

from ..classic._phosphor import AMBER, GREEN, GREEN_DIM, GREEN_FAINT, GREEN_HI, GREEN_MID, RED, Phosphor
from ._common import CX, CY, H, W, Session, font, lerp_color, scale

NAME = "underhive_descent"

_rng = random.Random()
_session = Session()
_ph = Phosphor(decay=0.44, bloom=0.48, flicker=0.02)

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


def _txt(d: ImageDraw.ImageDraw, x: float, y: float, text: str, fill, size: int = 9) -> None:
    k = (text, size)
    m = _TXT.get(k)
    if m is None and len(text) > 1 and _dyn(text):
        for c in text:
            _txt(d, x, y, c, fill, size)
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
    d.bitmap((ix + 1, iy + 1), m, fill=(0, 8, 4))
    d.bitmap((ix - 1, iy), m, fill=(0, 8, 4))
    d.bitmap((ix, iy), m, fill=fill)


def _txtc(d: ImageDraw.ImageDraw, y: float, text: str, fill, size: int = 9) -> None:
    _txt(d, CX - _tlen(text, size) * 0.5, y, text, fill, size)


# --------------------------------------------------------------- shaft geometry
# Normalized shaft units: wall radius = 1.0, camera FOV = 114 px.
# At z = 0.85, screen radius is ~134 px (past the circular bezel); at z = 11.8, ~9.7 px.
N_SIDES = 12
N_RINGS = 16
Z_SPACING = 0.72
Z_NEAR = 0.82
Z_FAR = Z_NEAR + N_RINGS * Z_SPACING
SHAFT_R = 1.0
FOV = 114.0

_RING_ANGS = np.linspace(0.0, 2.0 * math.pi, N_SIDES, endpoint=False, dtype=np.float32) + math.pi / N_SIDES
_RING_X = np.cos(_RING_ANGS) * SHAFT_R
_RING_Y = np.sin(_RING_ANGS) * SHAFT_R

# 8 vertical promethium conduit pipes running into the abyss along the shaft walls
_PIPE_IDX = np.array([0, 1, 3, 4, 6, 7, 9, 10], dtype=np.int32)

# Radial background abyss glow & thruster wash LUTs (240x240)
_yy, _xx = np.mgrid[0:H, 0:W].astype(np.float32)
_RR = np.hypot(_xx - CX, _yy - CY)
_ABYSS_GLOW = np.exp(-(_RR / 48.0) ** 2).astype(np.float32)
_RIM_GLOW = np.clip((_RR - 88.0) / 32.0, 0.0, 1.0).astype(np.float32) ** 2

_SHAFTS = [
    "HIVE PRIMUS // VENT 14",
    "DUST WALL // CHASM 07",
    "SPIRE CORE // SHAFT IX",
    "HAB-ZONE 4 // DROP 22",
    "PALATINE // CONDUIT 03",
]

_GANG_ALERTS = [
    "ESCHER VS GOLIATH",
    "LAS-FIRE ON GANTRY",
    "VAN SAAR SIGNAL JAM",
    "CAWDOR FLAME SPIKE",
    "ORLOCK AMBUSH BELOW",
]

# Zones: (name, top_alt, bot_alt, ring_col, abyss_col, signal_bars, rad_base)
_ZONES = [
    ("THE SPIRE",     12000.0,  5800.0, (125, 245, 155), (20, 68, 36),   4, 0.06),
    ("HIVE CITY",      5800.0,     0.0, (75, 232, 115),  (88, 56, 14),   3, 0.42),
    ("THE UNDERHIVE",     0.0, -2150.0, (60, 218, 100),  (105, 34, 12),  2, 2.80),
    ("THE SUMP",      -2150.0, -2850.0, (52, 255, 136),  (24, 155, 72),  1, 9.40),
]

_S: dict = {}


def _zone_info(alt: float):
    for i, z in enumerate(_ZONES):
        if alt >= z[2] or i == len(_ZONES) - 1:
            return i, z
    return 0, _ZONES[0]


def _make_ring(z: float, alt: float) -> dict:
    """Create one procedural structural ring matching the current Hive depth."""
    zi, _ = _zone_info(alt)
    r = _rng.random()
    if zi == 0:  # The Spire: gothic vaulted arch struts & golden lift cages
        kind = "arch" if r < 0.55 else ("lift" if r < 0.85 else "plain")
    elif zi == 1:  # Hive City: spinning exhaust turbines, catwalks, Enforcer searchlights
        kind = "turbine" if r < 0.24 else ("catwalk" if r < 0.62 else "searchlight")
    elif zi == 2:  # The Underhive: live gang firefights, broken catwalks, sparking conduits
        kind = "firefight" if r < 0.38 else ("broken_walk" if r < 0.72 else "spark_conduit")
    else:  # The Sump: heavy corroded sump extraction pipes & grates
        kind = "pump" if r < 0.58 else "broken_walk"

    return {
        "z": z,
        "kind": kind,
        "rot": _rng.uniform(0.0, 2.0 * math.pi),
        "spin": _rng.choice([-1.0, 1.0]) * _rng.uniform(0.75, 1.45),
        "side": _rng.choice([-1.0, 1.0]),
        "beam_a": _rng.uniform(0.0, 2.0 * math.pi),
        "beam_spd": _rng.choice([-1.0, 1.0]) * _rng.uniform(0.75, 1.45),
        "shot_cd": _rng.uniform(0.04, 0.25),
        "shots": [],   # [x0, y0, x1, y1, col, age] in normalized shaft units
        "zone": zi,
    }


def _new_plunge(t: float) -> None:
    _ph.reset()
    rings = [_make_ring(Z_NEAR + i * Z_SPACING, 12000.0 - i * 240.0) for i in range(N_RINGS)]
    n_p = 75
    p_ang = np.array([_rng.uniform(0, 2 * math.pi) for _ in range(n_p)], np.float32)
    p_rad = np.array([_rng.uniform(0.18, 0.94) for _ in range(n_p)], np.float32)
    p_z = np.array([_rng.uniform(Z_NEAR, Z_FAR) for _ in range(n_p)], np.float32)

    _S.clear()
    _S.update(
        t0=t,
        last_t=t,
        shaft=_rng.choice(_SHAFTS),
        alt=12000.0,
        phase="descend",   # descend | hover_sump | ascend
        phase_t=t,
        speed=2.15,        # shaft units / sec
        rings=rings,
        p_x=np.cos(p_ang) * p_rad,
        p_y=np.sin(p_ang) * p_rad,
        p_z=p_z,
        sparks=[],         # [sx, sy, vx, vy, age, col]
        alert=("SPIRE VENT ACCESS", GREEN_HI, t),
        last_alert_t=t,
        last_zone=0,
        jolt=0.0,
    )


def _reset() -> None:
    _S.clear()
    _new_plunge(0.0)


def _set_alert(text: str, col, t: float) -> None:
    _S["alert"] = (text, col, t)
    _S["last_alert_t"] = t


def _update(t: float, dt: float) -> None:
    S = _S
    ph = S["phase"]
    S["jolt"] = max(0.0, S["jolt"] - dt * 3.0)

    if ph == "descend":
        target_spd = 2.15 if S["alt"] > 0 else (1.85 if S["alt"] > -2150 else 1.05)
        S["speed"] += (target_spd - S["speed"]) * min(1.0, dt * 2.5)
        S["alt"] -= S["speed"] * 102.0 * dt
        if S["alt"] <= -2820.0:
            S["alt"] = -2820.0
            S["phase"] = "hover_sump"
            S["phase_t"] = t
            _set_alert("SUMP FLOOR // TOXIC CRIT", RED, t)
    elif ph == "hover_sump":
        S["speed"] += (0.0 - S["speed"]) * min(1.0, dt * 3.5)
        if t - S["phase_t"] > 7.0:
            S["phase"] = "ascend"
            S["phase_t"] = t
            S["jolt"] = 1.0
            _set_alert("SUSPENSOR OVERDRIVE // ASCEND", AMBER, t)
    else:
        S["speed"] += (-4.8 - S["speed"]) * min(1.0, dt * 2.2)
        S["alt"] -= S["speed"] * 190.0 * dt
        if S["alt"] >= 12000.0:
            _new_plunge(t)
            return

    zi, _ = _zone_info(S["alt"])
    if zi != S["last_zone"] and ph == "descend":
        S["last_zone"] = zi
        if zi == 1:
            _set_alert("ENTERING HIVE CITY SMOG", AMBER, t)
        elif zi == 2:
            _set_alert("UNDERHIVE // NOOSPHERE WEAK", AMBER, t)
        elif zi == 3:
            _set_alert("SUMP LEVEL // RAD WARNING", RED, t)

    dz = S["speed"] * dt

    # Advance 3D rings along Z
    for r in S["rings"]:
        r["z"] -= dz
        if r["kind"] == "turbine":
            r["rot"] += r["spin"] * dt
        r["beam_a"] += r["beam_spd"] * dt

        # Underhive gang firefight tracers across catwalks
        if r["kind"] == "firefight" and 1.0 < r["z"] < 8.5:
            r["shot_cd"] -= dt
            if r["shot_cd"] <= 0.0:
                r["shot_cd"] = _rng.uniform(0.06, 0.22)
                a = r["rot"]
                ca, sa = math.cos(a), math.sin(a)
                nx_, ny_ = -sa, ca
                off = r["side"] * 0.30
                sgn = _rng.choice([-1.0, 1.0])
                p0x = ca * (sgn * 0.78) + nx_ * (off + _rng.uniform(-0.06, 0.06))
                p0y = sa * (sgn * 0.78) + ny_ * (off + _rng.uniform(-0.06, 0.06))
                p1x = ca * (-sgn * _rng.uniform(0.35, 0.80)) + nx_ * (off + _rng.uniform(-0.10, 0.10))
                p1y = sa * (-sgn * _rng.uniform(0.35, 0.80)) + ny_ * (off + _rng.uniform(-0.10, 0.10))
                col = (255, 72, 110) if sgn > 0 else (255, 205, 65)
                r["shots"].append([p0x, p0y, p1x, p1y, col, 0.0])
                if t - S["last_alert_t"] > 5.5 and r["z"] < 5.5 and ph == "descend":
                    _set_alert(_rng.choice(_GANG_ALERTS), AMBER, t)
        r["shots"] = [[x0, y0, x1, y1, col, age + dt] for x0, y0, x1, y1, col, age in r["shots"] if age + dt < 0.24]

        # Sparking broken conduits emit crackling blue-white sparks as they pass
        if r["kind"] == "spark_conduit" and 1.1 < r["z"] < 4.8 and _rng.random() < dt * 16.0:
            ang = r["rot"]
            sc = FOV / r["z"]
            sx = CX + math.cos(ang) * 0.70 * sc
            sy = CY + math.sin(ang) * 0.70 * sc
            if 10 < sx < 230 and 10 < sy < 230 and len(S["sparks"]) < 60:
                S["sparks"].append([sx, sy, _rng.uniform(-52, 52), _rng.uniform(-42, 42), 0.0, (175, 248, 255)])

    # Recycle passed rings seamlessly
    if dz >= 0:
        max_z = max(r["z"] for r in S["rings"])
        for i, r in enumerate(S["rings"]):
            if r["z"] < Z_NEAR:
                max_z += Z_SPACING
                S["rings"][i] = _make_ring(max_z, S["alt"] - max_z * 110.0)
    else:
        min_z = min(r["z"] for r in S["rings"])
        for i, r in enumerate(S["rings"]):
            if r["z"] > Z_FAR:
                min_z = max(Z_NEAR, min_z - Z_SPACING)
                S["rings"][i] = _make_ring(min_z, S["alt"] + 320.0)

    # Atmospheric mist / smog particles rushing past
    S["p_z"] -= dz * 1.45
    wrap_lo = S["p_z"] < Z_NEAR
    if wrap_lo.any():
        S["p_z"][wrap_lo] += (Z_FAR - Z_NEAR)
    wrap_hi = S["p_z"] > Z_FAR
    if wrap_hi.any():
        S["p_z"][wrap_hi] -= (Z_FAR - Z_NEAR)

    keep_sp = []
    for sp in S["sparks"]:
        sp[4] += dt
        if sp[4] < 0.46:
            sp[0] += sp[2] * dt
            sp[1] += sp[3] * dt
            sp[2] *= 1.0 - 2.5 * dt
            sp[3] *= 1.0 - 2.5 * dt
            keep_sp.append(sp)
    S["sparks"] = keep_sp


# ------------------------------------------------------------------- rendering

def _proj_pt(x: float, y: float, z: float, ox: float, oy: float) -> tuple[float, float]:
    f = FOV / max(0.35, z)
    return (CX + (x - ox) * f, CY + (y - oy) * f)


def render(bezel, mask, now: float) -> Image.Image:
    if _session.fresh(now) or not _S:
        _reset()
    t = _session.t(now)
    dt = min(0.1, max(0.0, t - _S.get("last_t", t)))
    _S["last_t"] = t
    _update(t, dt)
    S = _S

    zi, zinfo = _zone_info(S["alt"])
    ring_base_col = zinfo[3]
    abyss_col = zinfo[4]

    # Subtle organic suspensor camera sway in normalized shaft units
    jx = _rng.uniform(-0.025, 0.025) * S["jolt"]
    jy = _rng.uniform(-0.025, 0.025) * S["jolt"]
    ox = 0.11 * math.sin(t * 0.47) + 0.04 * math.sin(t * 1.13) + jx
    oy = 0.09 * math.cos(t * 0.39) + 0.03 * math.sin(t * 0.91) + jy
    vx_c = CX - ox * (FOV / Z_FAR)
    vy_c = CY - oy * (FOV / Z_FAR)

    # Abyssal atmospheric glow centered in the shaft depths
    sump_k = max(0.0, min(1.0, (-S["alt"] - 1100.0) / 1750.0))
    glow_rgb = lerp_color(abyss_col, (34, 225, 110), sump_k * 0.78)
    arr = _ABYSS_GLOW[..., None] * np.array(glow_rgb, dtype=np.float32)[None, None, :]
    if S["phase"] == "ascend":
        flick = 0.75 + 0.25 * math.sin(t * 28.0)
        arr += _RIM_GLOW[..., None] * np.array([175.0 * flick, 90.0 * flick, 18.0 * flick], dtype=np.float32)[None, None, :]
    img = Image.fromarray(np.clip(arr, 0, 255).astype(np.uint8), "RGB")
    d = ImageDraw.Draw(img)

    # Sump surface toxic sonar/bubble ripples glowing right at the bottom of the abyss
    if sump_k > 0.12:
        for k in range(5):
            rr = 6.0 + ((t * 16.0 + k * 13.0) % 62.0)
            fade = (1.0 - rr / 68.0) * sump_k
            c_rip = scale((105, 255, 155), fade * 0.90)
            d.ellipse([vx_c - rr, vy_c - rr, vx_c + rr, vy_c + rr], outline=c_rip, width=1)

    # Continuous vertical promethium conduit pipes stretching from foreground into the abyss
    f_near = FOV / Z_NEAR
    f_far = FOV / Z_FAR
    for pid in _PIPE_IDX:
        px = float(_RING_X[pid])
        py = float(_RING_Y[pid])
        p0 = (CX + (px - ox) * f_far, CY + (py - oy) * f_far)
        p1 = (CX + (px - ox) * f_near, CY + (py - oy) * f_near)
        d.line([p0, p1], fill=scale(ring_base_col, 0.30), width=1)

    # Draw rings back-to-front (deepest fogged rings first, foreground bulkheads last)
    rings_sorted = sorted(S["rings"], key=lambda r: r["z"], reverse=True)
    for r in rings_sorted:
        z = r["z"]
        if z < Z_NEAR * 0.85 or z > Z_FAR + 0.4:
            continue
        f = FOV / z
        depth = max(0.0, min(1.0, 1.0 - (z - Z_NEAR) / (Z_FAR - Z_NEAR)))
        bright = 0.16 + 0.84 * (depth ** 1.45)
        col = scale(ring_base_col, bright)
        col_dim = scale(ring_base_col, bright * 0.46)

        xs = CX + (_RING_X - ox) * f
        ys = CY + (_RING_Y - oy) * f
        pts = [(float(xs[i]), float(ys[i])) for i in range(N_SIDES)]
        w_ring = 2 if depth > 0.56 else 1
        d.polygon(pts, outline=col, width=w_ring)

        # Inner structural flange ring on mid/foreground bulkheads
        if depth > 0.38:
            f_in = f * 0.91
            pts_in = [(float(CX + (_RING_X[i] - ox) * f_in), float(CY + (_RING_Y[i] - oy) * f_in)) for i in range(N_SIDES)]
            d.polygon(pts_in, outline=col_dim, width=1)

        kind = r["kind"]
        rot = r["rot"]
        ca, sa = math.cos(rot), math.sin(rot)

        if kind == "arch":
            # Spire vaulted gothic ribs jutting gracefully inward
            for k in range(0, N_SIDES, 3):
                p_in = _proj_pt(_RING_X[k] * 0.72, _RING_Y[k] * 0.72, z, ox, oy)
                d.line([pts[k], p_in], fill=scale(GREEN_HI, bright * 0.85), width=w_ring)
                d.line([pts[(k + 1) % N_SIDES], p_in], fill=col_dim, width=1)

        elif kind == "lift":
            # Side-mounted gilded Spire grav-lift cage glowing amber-gold
            lx = math.cos(rot) * 0.78
            ly = math.sin(rot) * 0.78
            cx_l, cy_l = _proj_pt(lx, ly, z, ox, oy)
            sz = max(2.0, 0.10 * f)
            d.rectangle([cx_l - sz, cy_l - sz, cx_l + sz, cy_l + sz],
                        fill=scale((75, 54, 14), bright), outline=scale(AMBER, bright))

        elif kind == "turbine":
            # Colossal 4-blade Hive City exhaust fan spinning across the entire shaft
            hub = _proj_pt(0.0, 0.0, z, ox, oy)
            hr = max(2.0, 0.12 * f)
            blade_col = scale((175, 225, 145), bright * 0.88)
            for b in range(4):
                ba = rot + b * (math.pi * 0.5)
                b1 = _proj_pt(math.cos(ba - 0.15) * 0.96, math.sin(ba - 0.15) * 0.96, z, ox, oy)
                b2 = _proj_pt(math.cos(ba + 0.15) * 0.96, math.sin(ba + 0.15) * 0.96, z, ox, oy)
                d.polygon([hub, b1, b2], fill=scale((18, 38, 22), bright), outline=blade_col)
            d.ellipse([hub[0] - hr, hub[1] - hr, hub[0] + hr, hub[1] + hr],
                      fill=scale((32, 48, 28), bright), outline=scale(AMBER, bright))

        elif kind == "searchlight":
            # Enforcer spotlight sweeping a hazy cone across the shaft
            ba = r["beam_a"]
            src = _proj_pt(math.cos(ba) * 0.94, math.sin(ba) * 0.94, z, ox, oy)
            tgt1 = _proj_pt(math.cos(ba + math.pi - 0.30) * 0.94, math.sin(ba + math.pi - 0.30) * 0.94, z, ox, oy)
            tgt2 = _proj_pt(math.cos(ba + math.pi + 0.30) * 0.94, math.sin(ba + math.pi + 0.30) * 0.94, z, ox, oy)
            d.polygon([src, tgt1, tgt2], fill=scale((44, 92, 64), bright * 0.68))
            d.line([src, tgt1], fill=scale(GREEN_HI, bright * 0.45))
            d.line([src, tgt2], fill=scale(GREEN_HI, bright * 0.45))
            d.ellipse([src[0] - 2.5, src[1] - 2.5, src[0] + 2.5, src[1] + 2.5], fill=scale(AMBER, bright))

        elif kind in ("catwalk", "firefight"):
            # Steel industrial gantry bridge spanning the chasm
            off = r["side"] * 0.30
            nx_, ny_ = -sa, ca
            hw = 0.08
            p_a1 = _proj_pt(-ca * 0.96 + nx_ * (off - hw), -sa * 0.96 + ny_ * (off - hw), z, ox, oy)
            p_a2 = _proj_pt(ca * 0.96 + nx_ * (off - hw), sa * 0.96 + ny_ * (off - hw), z, ox, oy)
            p_b2 = _proj_pt(ca * 0.96 + nx_ * (off + hw), sa * 0.96 + ny_ * (off + hw), z, ox, oy)
            p_b1 = _proj_pt(-ca * 0.96 + nx_ * (off + hw), -sa * 0.96 + ny_ * (off + hw), z, ox, oy)
            d.polygon([p_a1, p_a2, p_b2, p_b1], fill=scale((14, 34, 18), bright), outline=col)
            if int(t * 4 + rot * 3) % 2 == 0 and depth > 0.28:
                mid = ((p_a1[0] + p_a2[0]) * 0.5, (p_a1[1] + p_a2[1]) * 0.5)
                d.ellipse([mid[0] - 2, mid[1] - 2, mid[0] + 2, mid[1] + 2], fill=scale(AMBER, bright))
            if kind == "firefight":
                for x0, y0, x1, y1, scol, age in r["shots"]:
                    k = max(0.0, 1.0 - age / 0.24)
                    sp0 = _proj_pt(x0, y0, z, ox, oy)
                    sp1 = _proj_pt(x1, y1, z, ox, oy)
                    d.line([sp0, sp1], fill=scale(scol, k * bright), width=2 if depth > 0.45 else 1)
                    if age < 0.09:
                        d.ellipse([sp0[0] - 3, sp0[1] - 3, sp0[0] + 3, sp0[1] + 3], fill=scale((255, 250, 220), bright))

        elif kind == "broken_walk":
            # Half-collapsed Underhive girder jaggedly jutting into the void
            p_b1 = _proj_pt(ca * 0.96 - sa * 0.09, sa * 0.96 + ca * 0.09, z, ox, oy)
            p_b2 = _proj_pt(ca * 0.96 + sa * 0.09, sa * 0.96 - ca * 0.09, z, ox, oy)
            p_t1 = _proj_pt(ca * 0.18 - sa * 0.08, sa * 0.18 + ca * 0.08, z, ox, oy)
            p_t2 = _proj_pt(ca * 0.32 + sa * 0.07, sa * 0.32 - ca * 0.07, z, ox, oy)
            d.polygon([p_b1, p_t1, p_t2, p_b2], fill=scale((22, 34, 18), bright), outline=scale(AMBER, bright * 0.9))

        elif kind == "spark_conduit":
            p0 = _proj_pt(ca * 0.96, sa * 0.96, z, ox, oy)
            p1 = _proj_pt(ca * 0.68, sa * 0.68, z, ox, oy)
            d.line([p0, p1], fill=scale(AMBER, bright), width=2)
            if int(t * 15 + rot * 10) % 3 == 0:
                d.ellipse([p1[0] - 3, p1[1] - 3, p1[0] + 3, p1[1] + 3], fill=(195, 255, 255))

        elif kind == "pump":
            for sgn in (-0.36, 0.36):
                p0 = _proj_pt(-ca * 0.92 - sa * sgn, -sa * 0.92 + ca * sgn, z, ox, oy)
                p1 = _proj_pt(ca * 0.92 - sa * sgn, sa * 0.92 + ca * sgn, z, ox, oy)
                d.line([p0, p1], fill=scale((85, 245, 130), bright * 0.85), width=3 if depth > 0.48 else 1)

    # Smog / mist streaks rushing radially past the servo-skull lens
    pf = FOV / np.maximum(0.35, S["p_z"])
    pxs = CX + (S["p_x"] - ox) * pf
    pys = CY + (S["p_y"] - oy) * pf
    pf_prev = FOV / np.maximum(0.35, S["p_z"] + abs(S["speed"]) * 0.12 + 0.14)
    pxs2 = CX + (S["p_x"] - ox) * pf_prev
    pys2 = CY + (S["p_y"] - oy) * pf_prev
    pb = np.clip(1.0 - S["p_z"] / Z_FAR, 0.15, 1.0)
    pcol_base = (120, 255, 155) if zi == 3 else ((235, 185, 95) if zi == 1 else GREEN)
    for i in range(len(pxs)):
        x1, y1, x2, y2 = float(pxs[i]), float(pys[i]), float(pxs2[i]), float(pys2[i])
        if 4 < x1 < 236 and 4 < y1 < 236:
            d.line([(x2, y2), (x1, y1)], fill=scale(pcol_base, float(pb[i]) * 0.72))

    # Sparking conduit particles
    for sx, sy, vx, vy, age, scol in S["sparks"]:
        k = 1.0 - age / 0.46
        d.line([(sx, sy), (sx - vx * 0.03, sy - vy * 0.03)], fill=scale(scol, k))

    # ---------------- Circular Perimeter Auspex HUD
    d.arc([CX - 13, CY - 13, CX + 13, CY + 13], 20, 70, fill=GREEN_DIM)
    d.arc([CX - 13, CY - 13, CX + 13, CY + 13], 110, 160, fill=GREEN_DIM)
    d.arc([CX - 13, CY - 13, CX + 13, CY + 13], 200, 250, fill=GREEN_DIM)
    d.arc([CX - 13, CY - 13, CX + 13, CY + 13], 290, 340, fill=GREEN_DIM)
    d.point((CX, CY), fill=GREEN_MID)

    # Left curved depth altimeter scale (148..212 deg)
    alt_u = max(0.0, min(1.0, (12000.0 - S["alt"]) / 14850.0))
    d.arc([CX - 106, CY - 106, CX + 106, CY + 106], 148, 212, fill=GREEN_FAINT, width=3)
    d.arc([CX - 106, CY - 106, CX + 106, CY + 106], 212 - 64 * alt_u, 212,
          fill=RED if zi == 3 else (AMBER if zi == 2 else GREEN), width=3)
    for k in range(7):
        a = math.radians(148 + k * (64.0 / 6.0))
        d.line([(CX + math.cos(a) * 100, CY + math.sin(a) * 100),
                (CX + math.cos(a) * 103, CY + math.sin(a) * 103)], fill=GREEN_DIM)

    # Right curved radiation / hazard arc (-32..+32 deg)
    rad_val = zinfo[6] + 0.15 * math.sin(t * 3.7)
    rad_u = max(0.06, min(1.0, rad_val / 10.0))
    d.arc([CX - 106, CY - 106, CX + 106, CY + 106], -32, 32, fill=GREEN_FAINT, width=3)
    d.arc([CX - 106, CY - 106, CX + 106, CY + 106], 32 - 64 * rad_u, 32,
          fill=RED if rad_u > 0.6 else (AMBER if rad_u > 0.25 else GREEN), width=3)

    # Header (top safe chord)
    _txtc(d, 22, zinfo[0], RED if zi == 3 else (AMBER if zi == 2 else GREEN_HI), 10)
    _txtc(d, 34, S["shaft"], GREEN_DIM, 8)

    # Side numeric readouts
    alt_str = "%+dM" % int(S["alt"])
    _txt(d, 20, 114, alt_str, GREEN_HI if S["alt"] >= 0 else AMBER, 9)
    _txt(d, 20, 125, "ALT", GREEN_DIM, 8)

    rad_str = "%.1fSV" % max(0.0, rad_val)
    _txt(d, 184, 114, rad_str, RED if rad_val > 5.0 else (AMBER if rad_val > 1.5 else GREEN), 9)
    sig = zinfo[5]
    for b in range(4):
        bx = 192 + b * 6
        bh = 3 + b * 2
        lit = b < sig and not (sig == 1 and int(t * 5) % 2 == 0)
        sc = (RED if sig == 1 else GREEN) if lit else GREEN_FAINT
        d.rectangle([bx, 134 - bh, bx + 4, 134], fill=sc)

    # Bottom status banner
    al_txt, al_col, al_t = S["alert"]
    if t - al_t < 4.0:
        if (t - al_t) > 0.6 or int(t * 10) % 2 == 0:
            _txtc(d, 198, al_txt, al_col, 9)
    else:
        spd_lbl = "ASCENT BURN" if S["phase"] == "ascend" else ("HOVER SUMP" if S["phase"] == "hover_sump" else "DESCENT NOMINAL")
        _txtc(d, 198, spd_lbl, AMBER if S["phase"] == "ascend" else GREEN_MID, 9)
    _txtc(d, 210, "NECROMUNDA // HIVE PRIMUS", GREEN_DIM, 8)

    return _ph.compose(img)
