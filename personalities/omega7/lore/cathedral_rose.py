"""Rose Window of the Omnissiah - a backlit Gothic cathedral window in the eye.

A circular 12-petal stained-glass rose window with Omega-7's Mechanicus
cog-skull inlaid as the central leaded medallion.  Dynamic storm clouds drift
behind the jewel-toned glass while sanctuary candlelight warms the lower
stonework, diagonal golden sunbeams and dust motes stream through the tracery,
and distant flak bursts, orbital lances and warp-lightning flash behind the
panes.  Periodically a brass sanctuary censer swings across the foreground
trailing soft backlit plumes of incense mist.
"""

from __future__ import annotations

import math
import random

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

from .. import emblem
from ._common import CX, CY, H, W, Session, font

NAME = "cathedral_rose"

_rng = random.Random()
_session = Session()

SR = 120  # half-resolution lighting, god-rays & incense mist buffer

# Liturgical stained-glass palettes:
#   (name, primary_lancet, secondary_lancet, jewel_oculus, inner_arcade, center_halo, motto_col)
_PALETTES = [
    (
        "SANCTUM IMPERIALIS",
        (220, 34, 46),     # imperial ruby
        (242, 170, 34),    # liturgical gold
        (36, 118, 232),    # cathedral cobalt
        (44, 212, 118),    # mechanicus emerald
        (160, 28, 28),     # central ruby backing
        (252, 214, 132),
    ),
    (
        "FORGE CATHEDRAL",
        (232, 54, 26),     # martian vermilion
        (248, 186, 40),    # molten brass
        (40, 220, 118),    # phosphor emerald
        (218, 112, 28),    # forge amber
        (145, 42, 22),     # deep martian backing
        (255, 208, 112),
    ),
    (
        "VIGILUS NOCTIS",
        (44, 110, 238),    # midnight sapphire
        (216, 38, 60),     # martyr crimson
        (246, 186, 48),    # saintly gold
        (134, 62, 220),    # reliquary amethyst
        (82, 30, 128),     # deep violet backing
        (238, 212, 158),
    ),
]

_MOTTOS = [
    "LUX  IMPERATORIS",
    "GLORIA  OMNISSIAH",
    "IN  TENEBRIS  LUMEN",
    "SANCTUS  MECHANICUS",
    "FIDES  ET  FERRUM",
    "VIGILATE  IN  LUCEM",
]

# ------------------------------------------------------------------ cached text
_TXT: dict = {}


def _tsprite(text: str, size: int):
    key = (text, size)
    m = _TXT.get(key)
    if m is None:
        if len(_TXT) > 200:
            _TXT.clear()
        f = font(size)
        box = f.getbbox(text)
        im = Image.new("L", (max(1, int(box[2]) + 2), max(1, int(box[3]) + 2)), 0)
        ImageDraw.Draw(im).text((0, 0), text, fill=255, font=f)
        m = _TXT[key] = (im, f.getlength(text))
    return m


def _txtc(img: Image.Image, y: float, text: str, col: tuple[int, int, int], size: int = 9) -> None:
    m, w = _tsprite(text, size)
    x = int(round(CX - w * 0.5))
    iy = int(round(y))
    img.paste((0, 0, 0), (x + 1, iy + 1), m)
    img.paste((0, 0, 0), (x - 1, iy), m)
    img.paste(col, (x, iy), m)


# --------------------------------------------------------------- static geometry
_hy, _hx = np.mgrid[0:SR, 0:SR].astype(np.float32)
_HX = (_hx + 0.5) * (W / SR) - CX
_HY = (_hy + 0.5) * (H / SR) - CY
_HR = np.sqrt(_HX * _HX + _HY * _HY)
_HTH = np.arctan2(_HY, _HX)
# Precomputed 12-spoke angular shaft pattern for radial volumetric god-rays
_RAY_SPOKES = (0.5 + 0.5 * np.cos(_HTH * 12.0)) ** 2.4 * np.clip(1.0 - _HR / 118.0, 0.0, 1.0)


def _make_cloud_field(seed: int) -> np.ndarray:
    g = random.Random(seed)
    u = np.arange(128, dtype=np.float32)[None, :] / 128.0
    v = np.arange(128, dtype=np.float32)[:, None] / 128.0
    acc = np.zeros((128, 128), np.float32)
    for fx, fy, amp in ((1, 1, 0.55), (2, -1, 0.42), (3, 2, 0.28), (-2, 3, 0.22), (5, -2, 0.14), (4, 5, 0.10)):
        ph = g.uniform(0.0, 2.0 * math.pi)
        acc += amp * np.sin(2.0 * math.pi * (fx * u + fy * v) + ph).astype(np.float32)
    acc = (acc - acc.min()) / max(1e-6, float(acc.max() - acc.min()))
    return acc


_CLOUD_A = _make_cloud_field(40001)
_CLOUD_B = _make_cloud_field(40009)
_U_BASE = ((_hx + 0.5) / SR * 128.0).astype(np.float32)
_V_BASE = ((_hy + 0.5) / SR * 128.0).astype(np.float32)

# Warm flickering sanctuary candlelight rising from the bottom mullions
_CANDLE_FIELD = (
    np.exp(-((_HX * 0.85) ** 2 + (_HY - 102.0) ** 2) / (2.0 * 52.0 ** 2))
    + 0.48 * np.exp(-((_HX * 0.52) ** 2 + (_HY - 114.0) ** 2) / (2.0 * 32.0 ** 2))
).astype(np.float32)

_fy, _fx = np.mgrid[0:H, 0:W].astype(np.float32)
_FR = np.hypot(_fx - CX + 0.5, _fy - CY + 0.5)
_OUTER_VIGN = np.clip(1.06 - 0.34 * (_FR / 118.0) ** 2.6, 0.42, 1.0).astype(np.float32)[..., None]

# Reusable frame work buffer to minimize per-frame allocations
_WORK = np.empty((H, W, 3), dtype=np.float32)


def _make_glass_mottle() -> np.ndarray:
    g = np.random.default_rng(7717)
    n1 = Image.fromarray((g.uniform(0, 255, (18, 18))).astype(np.uint8), "L").resize((W, H), Image.BICUBIC)
    n2 = Image.fromarray((g.uniform(0, 255, (48, 48))).astype(np.uint8), "L").resize((W, H), Image.BICUBIC)
    m = 0.65 * (np.asarray(n1, np.float32) / 255.0) + 0.35 * (np.asarray(n2, np.float32) / 255.0)
    return (0.74 + 0.50 * m).astype(np.float32)


_GLASS_MOTTLE = _make_glass_mottle()


def _polar_pt(c: float, r: float, ang: float) -> tuple[float, float]:
    return (c + r * math.cos(ang), c + r * math.sin(ang))


def _lancet_poly(c: float, r0: float, r1: float, a_mid: float, half_w: float) -> list[tuple[float, float]]:
    r_shoulder = r0 + (r1 - r0) * 0.62
    return [
        _polar_pt(c, r0, a_mid - half_w * 0.72),
        _polar_pt(c, r0 + (r1 - r0) * 0.25, a_mid - half_w * 0.92),
        _polar_pt(c, r_shoulder, a_mid - half_w * 0.98),
        _polar_pt(c, r0 + (r1 - r0) * 0.84, a_mid - half_w * 0.56),
        _polar_pt(c, r1, a_mid),
        _polar_pt(c, r0 + (r1 - r0) * 0.84, a_mid + half_w * 0.56),
        _polar_pt(c, r_shoulder, a_mid + half_w * 0.98),
        _polar_pt(c, r0 + (r1 - r0) * 0.25, a_mid + half_w * 0.92),
        _polar_pt(c, r0, a_mid + half_w * 0.72),
    ]


def _build_window_layers(pal_idx: int):
    """Build 2x supersampled rose-window stained-glass and stonework layers."""
    _, c_pri, c_sec, c_jewel, c_inner, c_center, _ = _PALETTES[pal_idx]
    S = 2
    SZ = W * S
    C = CX * S

    glass_im = Image.new("RGB", (SZ, SZ), (0, 0, 0))
    dg = ImageDraw.Draw(glass_im)
    stone_im = Image.new("RGB", (SZ, SZ), (0, 0, 0))
    ds = ImageDraw.Draw(stone_im)
    gmask_im = Image.new("L", (SZ, SZ), 0)
    dm = ImageDraw.Draw(gmask_im)

    # Outer dark cathedral basalt bezel & sculpted molding
    ds.ellipse([C - 118 * S, C - 118 * S, C + 118 * S, C + 118 * S], fill=(26, 28, 32))
    ds.ellipse([C - 112 * S, C - 112 * S, C + 112 * S, C + 112 * S], fill=(14, 15, 18), outline=(56, 54, 48), width=3)
    ds.ellipse([C - 103 * S, C - 103 * S, C + 103 * S, C + 103 * S], fill=(8, 9, 12), outline=(44, 42, 38), width=3)

    n_petals = 12
    step = 2.0 * math.pi / n_petals
    for i in range(n_petals):
        a = -math.pi * 0.5 + i * step
        col = c_pri if (i % 2 == 0) else c_sec
        col_tip = tuple(min(255, int(c * 1.18 + 20)) for c in col)
        col_low = tuple(int(c * 0.78) for c in col)

        poly = _lancet_poly(C, 56 * S, 100 * S, a, step * 0.37)
        dg.polygon(poly, fill=col)
        dm.polygon(poly, fill=255)

        tip_poly = _lancet_poly(C, 77 * S, 99 * S, a, step * 0.25)
        dg.polygon(tip_poly, fill=col_tip)

        inner_poly = _lancet_poly(C, 45 * S, 57 * S, a, step * 0.34)
        dg.polygon(inner_poly, fill=c_inner if (i % 2 == 0) else col_low)
        dm.polygon(inner_poly, fill=255)

        for r_ring in (67 * S, 80 * S):
            p_l = _polar_pt(C, r_ring, a - step * 0.35)
            p_m = _polar_pt(C, r_ring + 5 * S, a)
            p_r = _polar_pt(C, r_ring, a + step * 0.35)
            dg.line([p_l, p_m, p_r], fill=(12, 12, 16), width=2)
            dm.line([p_l, p_m, p_r], fill=70, width=2)
        dg.line([_polar_pt(C, 57 * S, a), _polar_pt(C, 80 * S, a)], fill=(12, 12, 16), width=2)
        dm.line([_polar_pt(C, 57 * S, a), _polar_pt(C, 80 * S, a)], fill=70, width=2)

        ds.line(poly + [poly[0]], fill=(54, 52, 46), width=4)
        ds.line(poly + [poly[0]], fill=(20, 20, 22), width=2)
        ds.line(inner_poly + [inner_poly[0]], fill=(50, 48, 44), width=3)

        # Outer spandrel jewel oculus with trefoil cusps
        a_mid = a + step * 0.5
        jx, jy = _polar_pt(C, 91.5 * S, a_mid)
        jr = 7.2 * S
        jcol = c_jewel if (i % 2 == 0) else c_sec
        dg.ellipse([jx - jr, jy - jr, jx + jr, jy + jr], fill=jcol)
        dm.ellipse([jx - jr, jy - jr, jx + jr, jy + jr], fill=255)
        ds.ellipse([jx - jr, jy - jr, jx + jr, jy + jr], outline=(62, 58, 50), width=3)
        for k in range(3):
            ca = a_mid + k * (2.0 * math.pi / 3.0)
            cx_, cy_ = jx + math.cos(ca) * (jr * 0.45), jy + math.sin(ca) * (jr * 0.45)
            ds.ellipse([cx_ - 2.3 * S, cy_ - 2.3 * S, cx_ + 2.3 * S, cy_ + 2.3 * S], outline=(24, 22, 24), width=2)

        ds.line([_polar_pt(C, 44 * S, a_mid), _polar_pt(C, 83 * S, a_mid)], fill=(48, 46, 42), width=4)
        ds.line([_polar_pt(C, 44 * S, a_mid), _polar_pt(C, 83 * S, a_mid)], fill=(18, 18, 20), width=2)

        rx, ry = _polar_pt(C, 108 * S, a)
        ds.ellipse([rx - 2.5 * S, ry - 2.5 * S, rx + 2.5 * S, ry + 2.5 * S], fill=(82, 72, 54), outline=(20, 18, 16))

    for r_col, w_col in ((103 * S, 5), (56 * S, 4), (44 * S, 6)):
        ds.ellipse([C - r_col, C - r_col, C + r_col, C + r_col], outline=(68, 62, 52), width=w_col)
        ds.ellipse([C - r_col, C - r_col, C + r_col, C + r_col], outline=(20, 20, 22), width=max(2, w_col - 3))

    # Central stained-glass backing behind the Cog-Skull medallion
    dg.ellipse([C - 42 * S, C - 42 * S, C + 42 * S, C + 42 * S], fill=c_center)
    dm.ellipse([C - 42 * S, C - 42 * S, C + 42 * S, C + 42 * S], fill=235)
    for i in range(12):
        ang = i * step
        dg.line([_polar_pt(C, 18 * S, ang), _polar_pt(C, 42 * S, ang)], fill=(20, 12, 14), width=2)

    glass_240 = np.asarray(glass_im.resize((W, H), Image.LANCZOS), dtype=np.float32)
    stone_240 = np.asarray(stone_im.resize((W, H), Image.LANCZOS), dtype=np.float32)
    gmask_240 = np.asarray(gmask_im.resize((W, H), Image.LANCZOS), dtype=np.float32) / 255.0

    edge_soft = np.asarray(
        gmask_im.resize((W, H), Image.LANCZOS).filter(ImageFilter.GaussianBlur(1.5)), dtype=np.float32
    ) / 255.0
    glass_240 *= (_GLASS_MOTTLE * (0.60 + 0.50 * edge_soft))[..., None]
    glass_240 *= gmask_240[..., None]

    stone_alpha = np.clip(1.0 - gmask_240 * 1.15, 0.0, 1.0)
    stone_240 *= stone_alpha[..., None]

    # Inlay Omega-7's real Mechanicus cog-skull bitmap into the central oculus
    emb_size = 80
    emb_lum = np.asarray(emblem.luminance(emb_size), dtype=np.float32) / 255.0
    emb_full = np.zeros((H, W), dtype=np.float32)
    x0 = CX - emb_size // 2
    y0 = CY - emb_size // 2
    emb_full[y0:y0 + emb_size, x0:x0 + emb_size] = emb_lum

    # Deepen the shadow behind the cog-skull so the gilded bone/iron relief pops crisply
    emb_halo = np.asarray(
        Image.fromarray((emb_full * 255).astype(np.uint8), "L").filter(ImageFilter.GaussianBlur(1.6)),
        dtype=np.float32,
    ) / 255.0
    glass_240 *= (1.0 - 0.74 * emb_halo)[..., None]

    # Pre-multiply vignette into static layers to save a full-res multiply every frame
    glass_240 *= _OUTER_VIGN
    stone_240 *= _OUTER_VIGN
    emb_full *= _OUTER_VIGN[..., 0]

    gmask_half = np.asarray(gmask_im.resize((SR, SR), Image.BOX), dtype=np.float32) / 255.0
    eye_xy = emblem.eye_centre(CX, CY, emb_size)
    eye_r = emblem.EYE_R * emb_size
    return glass_240, stone_240, emb_full, gmask_half, eye_xy, eye_r


_WINDOW_CACHE: dict[int, tuple] = {}


def _get_window(pal_idx: int):
    w = _WINDOW_CACHE.get(pal_idx)
    if w is None:
        w = _WINDOW_CACHE[pal_idx] = _build_window_layers(pal_idx)
    return w


# ----------------------------------------------------------------------- state
_S: dict = {}


def _new_cycle(t: float) -> None:
    pal_idx = _rng.randrange(len(_PALETTES))
    if _S and pal_idx == _S.get("pal"):
        pal_idx = (pal_idx + 1) % len(_PALETTES)

    n_dust = 44
    dust = np.zeros((n_dust, 5), dtype=np.float32)
    ang = np.array([_rng.uniform(0, 2 * math.pi) for _ in range(n_dust)], np.float32)
    rad = np.array([math.sqrt(_rng.random()) * 102.0 for _ in range(n_dust)], np.float32)
    dust[:, 0] = CX + np.cos(ang) * rad
    dust[:, 1] = CY + np.sin(ang) * rad
    dust[:, 2] = np.array([_rng.uniform(-2.6, 2.6) for _ in range(n_dust)], np.float32)
    dust[:, 3] = np.array([_rng.uniform(-4.8, -1.2) for _ in range(n_dust)], np.float32)
    dust[:, 4] = np.array([_rng.uniform(0.0, 6.28) for _ in range(n_dust)], np.float32)

    _S.clear()
    _S.update(
        t0=t,
        last_t=t,
        cycle_len=_rng.uniform(92.0, 112.0),
        pal=pal_idx,
        motto=_rng.choice(_MOTTOS),
        beam_ang0=_rng.uniform(0.0, 2.0 * math.pi),
        beam_dir=_rng.choice([-1.0, 1.0]),
        flashes=[],
        next_flak=t + _rng.uniform(2.5, 5.5),
        next_lightning=t + _rng.uniform(12.0, 22.0),
        next_lance=t + _rng.uniform(24.0, 40.0),
        lance=None,
        censer_t0=t + _rng.uniform(8.0, 15.0),
        censer_dur=13.5,
        censer_side=_rng.choice([-1.0, 1.0]),
        incense=[],  # [hx, hy, vx, vy, age, max_age, rad] in centered world coords (-120..120)
        dust=dust,
        bell_t=-99.0,
        next_bell=t + _rng.uniform(16.0, 26.0),
    )


def _reset() -> None:
    _S.clear()
    _new_cycle(0.0)


def _censer_pos(ct: float, dur: float, side: float) -> tuple[float, float]:
    u = ct / dur
    env = math.sin(math.pi * min(1.0, max(0.0, u))) ** 0.65
    ang = side * 0.62 * env * math.cos(ct * 1.75)
    pivot_x, pivot_y = CX, -28.0
    rope_len = 202.0 - 16.0 * env
    return pivot_x + math.sin(ang) * rope_len, pivot_y + math.cos(ang) * rope_len


def _update(t: float, dt: float) -> None:
    S = _S
    if t - S["t0"] >= S["cycle_len"]:
        _new_cycle(t)
        S = _S

    if t >= S["next_flak"]:
        S["next_flak"] = t + _rng.uniform(2.8, 7.2)
        for _ in range(_rng.randint(1, 3)):
            a = _rng.uniform(0.0, 2.0 * math.pi)
            r = _rng.uniform(34.0, 96.0)
            col = _rng.choice([
                (1.90, 1.25, 0.50),   # amber flak burst
                (1.95, 0.55, 0.35),   # crimson ordnance
                (1.75, 1.65, 1.20),   # bright white-gold flash
            ])
            S["flashes"].append([
                math.cos(a) * r, math.sin(a) * r,
                _rng.uniform(36.0, 62.0),
                -_rng.uniform(0.0, 0.42),
                _rng.uniform(0.55, 1.15),
                col,
                _rng.uniform(1.0, 1.65),
            ])

    if t >= S["next_lightning"]:
        S["next_lightning"] = t + _rng.uniform(14.0, 25.0)
        x0 = _rng.uniform(-65.0, 65.0)
        y0 = _rng.uniform(-85.0, -20.0)
        col = _rng.choice([(1.45, 1.05, 2.10), (1.55, 1.65, 2.15)])
        S["flashes"].append([x0, y0, 118.0, 0.0, 0.22, col, 1.85])
        S["flashes"].append([x0 + _rng.uniform(-18, 18), y0 + 14.0, 136.0, -0.17, 0.36, col, 2.20])

    if t >= S["next_lance"]:
        S["lance"] = (_rng.uniform(-50.0, 50.0), t, _rng.uniform(2.6, 3.8))
        S["next_lance"] = t + _rng.uniform(28.0, 46.0)
    if S["lance"] is not None and t - S["lance"][1] > S["lance"][2]:
        S["lance"] = None

    if t >= S["next_bell"]:
        S["bell_t"] = t
        S["next_bell"] = t + _rng.uniform(18.0, 28.0)

    keep_f = []
    for f in S["flashes"]:
        f[3] += dt
        if f[3] < f[4]:
            keep_f.append(f)
    S["flashes"] = keep_f

    # Swinging sanctuary censer spawns soft volumetric incense mist puffs
    ct = t - S["censer_t0"]
    if 0.0 <= ct <= S["censer_dur"]:
        if _rng.random() < min(1.0, dt * 8.5):
            cx_c, cy_c = _censer_pos(ct, S["censer_dur"], S["censer_side"])
            if len(S["incense"]) < 18:
                S["incense"].append([
                    cx_c - CX + _rng.uniform(-4.0, 4.0),
                    cy_c - CY - 8.0,
                    _rng.uniform(-5.0, 5.0),
                    _rng.uniform(-24.0, -14.0),
                    0.0,
                    _rng.uniform(2.6, 4.0),
                    _rng.uniform(9.0, 14.0),
                ])
    elif ct > S["censer_dur"]:
        S["censer_t0"] = t + _rng.uniform(14.0, 24.0)
        S["censer_side"] = -S["censer_side"]

    keep_inc = []
    for p in S["incense"]:
        p[4] += dt
        if p[4] < p[5]:
            p[0] += (p[2] + 6.0 * math.sin(t * 1.2 + p[4] * 1.9)) * dt
            p[1] += p[3] * dt
            p[6] += dt * 6.5
            keep_inc.append(p)
    S["incense"] = keep_inc

    dust = S["dust"]
    dust[:, 0] += (dust[:, 2] + 2.0 * np.sin(t * 0.7 + dust[:, 4])) * dt
    dust[:, 1] += dust[:, 3] * dt
    bell_age = t - S["bell_t"]
    if 0.0 <= bell_age < 0.8:
        dust[:, 1] += math.sin(bell_age * 24.0) * 8.0 * (1.0 - bell_age / 0.8) * dt
    out = (dust[:, 0] - CX) ** 2 + (dust[:, 1] - CY) ** 2 > 106.0 ** 2
    if out.any():
        k = int(out.sum())
        a = np.array([_rng.uniform(0.15 * math.pi, 0.85 * math.pi) for _ in range(k)], np.float32)
        dust[out, 0] = CX + np.cos(a) * 98.0
        dust[out, 1] = CY + np.sin(a) * 98.0


# ------------------------------------------------------------------- rendering

def _compute_lighting_and_haze(t: float, gmask_half: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Compute half-res exterior backlight RGB and additive foreground haze (god-rays + incense)."""
    S = _S
    u1 = (_U_BASE + t * 5.2).astype(np.int32) & 127
    v1 = (_V_BASE + t * 1.4).astype(np.int32) & 127
    u2 = (_U_BASE - t * 3.1 + 40.0).astype(np.int32) & 127
    v2 = (_V_BASE + t * 2.7 + 19.0).astype(np.int32) & 127
    clouds = 0.62 * _CLOUD_A[v1, u1] + 0.38 * _CLOUD_B[v2, u2]

    # Deeper cathedral shadow floor so sunbeams, candlelight and war flashes blaze dramatically
    base_i = 0.19 + 0.56 * (clouds ** 1.45)
    light = np.empty((SR, SR, 3), dtype=np.float32)
    light[..., 0] = base_i * 1.06
    light[..., 1] = base_i * 0.94
    light[..., 2] = base_i * 0.90

    # Sweeping diagonal sunbeam / searchlight shaft across the stained glass
    beam_a = S["beam_ang0"] + S["beam_dir"] * t * 0.13
    proj = _HX * math.cos(beam_a) + _HY * math.sin(beam_a)
    sweep_pos = 64.0 * math.sin(t * 0.21)
    beam = np.exp(-((proj - sweep_pos) / 30.0) ** 2) * (0.48 + 0.52 * clouds)
    light[..., 0] += beam * 0.92
    light[..., 1] += beam * 0.72
    light[..., 2] += beam * 0.38

    # Flickering sanctuary candlelight rising across lower mullions
    flick = 0.78 + 0.12 * math.sin(t * 7.1) + 0.07 * math.sin(t * 13.7) + _rng.uniform(-0.04, 0.04)
    c_glow = _CANDLE_FIELD * (0.85 * flick)
    light[..., 0] += c_glow * 1.25
    light[..., 1] += c_glow * 0.64
    light[..., 2] += c_glow * 0.15

    # Bell-toll golden harmonic wave radiating outward
    bell_age = t - S["bell_t"]
    if 0.0 <= bell_age < 2.2:
        ring_r = bell_age * 72.0
        wave = np.exp(-((_HR - ring_r) / 14.0) ** 2) * (1.0 - bell_age / 2.2) * 0.85
        light[..., 0] += wave * 1.20
        light[..., 1] += wave * 0.95
        light[..., 2] += wave * 0.45

    # Orbital lance strike descending behind the glass
    if S["lance"] is not None:
        lx, lt0, ldur = S["lance"]
        u = (t - lt0) / ldur
        env = min(1.0, u / 0.12) * max(0.0, 1.0 - max(0.0, u - 0.35) / 0.65)
        shaft = np.exp(-((_HX - lx) / (9.0 + 16.0 * (1.0 - env))) ** 2) * env
        light[..., 0] += shaft * 1.75
        light[..., 1] += shaft * 1.50
        light[..., 2] += shaft * 0.95

    # Flak bursts & warp-storm sheet lightning
    for fx, fy, frad, age, dur, col, inten in S["flashes"]:
        if age < 0.0:
            continue
        u = age / dur
        env = (1.0 - u) ** 1.8 * inten
        g = np.exp(-((_HX - fx) ** 2 + (_HY - fy) ** 2) / (2.0 * (frad * 0.50) ** 2)) * env
        light[..., 0] += g * col[0]
        light[..., 1] += g * col[1]
        light[..., 2] += g * col[2]

    # Volumetric god-rays + soft backlit cathedral incense haze (in 120x120!)
    ray_strength = (0.14 + 0.34 * beam) * _RAY_SPOKES
    haze = light * (gmask_half * 0.24 + ray_strength)[..., None]

    # Soft translucent backlit incense puffs rising from the swinging censer
    if S["incense"]:
        mist = np.zeros((SR, SR), dtype=np.float32)
        for ix, iy, _, _, age, max_age, rad in S["incense"]:
            u = age / max_age
            a = math.sin(math.pi * u) * 0.42
            if a > 0.02:
                inv_2s2 = 1.0 / (2.0 * rad * rad)
                mist += a * np.exp(-((_HX - ix) ** 2 + (_HY - iy) ** 2) * inv_2s2)
        mist = np.minimum(mist, 0.85)
        # Warm backlit sanctuary ivory-gold haze catching the exterior light
        haze[..., 0] += mist * (0.48 + 0.55 * light[..., 0])
        haze[..., 1] += mist * (0.44 + 0.50 * light[..., 1])
        haze[..., 2] += mist * (0.34 + 0.38 * light[..., 2])

    return light, haze


def _upsample_2x(arr_half: np.ndarray) -> np.ndarray:
    """Fast 120x120x3 -> 240x240x3 bilinear upscale via Pillow."""
    u8 = np.clip(arr_half * 90.0, 0, 255).astype(np.uint8)
    return np.asarray(Image.fromarray(u8, "RGB").resize((W, H), Image.BILINEAR), dtype=np.float32) * (1.0 / 90.0)


def render(bezel, mask, now: float) -> Image.Image:
    if _session.fresh(now) or not _S:
        _reset()
    t = _session.t(now)
    dt = min(0.1, max(0.0, t - _S.get("last_t", t)))
    _S["last_t"] = t
    _update(t, dt)
    S = _S

    glass_rgb, stone_rgb, emb_lum, gmask_half, eye_xy, eye_r = _get_window(S["pal"])
    pal = _PALETTES[S["pal"]]

    light_h, haze_h = _compute_lighting_and_haze(t, gmask_half)

    # Upscale lighting smoothly to 240x240 and blur haze gently at 60x60 for soft bloom
    light_240 = _upsample_2x(light_h)
    haze_u8 = np.clip(haze_h * 82.0, 0, 255).astype(np.uint8)
    bloom_60 = Image.fromarray(haze_u8, "RGB").resize((60, 60), Image.BOX).filter(ImageFilter.GaussianBlur(1.5))
    haze_240 = np.asarray(bloom_60.resize((W, H), Image.BILINEAR), dtype=np.float32)

    # Composite in reusable float32 work buffer
    work = _WORK
    np.multiply(glass_rgb, light_240, out=work)
    work += stone_rgb * (0.28 + 0.62 * light_240)
    work += haze_240 * 0.72

    # Inlaid Mechanicus Cog-Skull medallion relief catching gilded sanctuary glow
    center_boost = float(light_h[SR // 2, SR // 2].mean())
    emb_gain = 0.44 + 0.56 * min(1.5, center_boost)
    work[..., 0] += emb_lum * (238.0 * emb_gain)
    work[..., 1] += emb_lum * (198.0 * emb_gain)
    work[..., 2] += emb_lum * (116.0 * emb_gain)

    lt = t - S["t0"]
    fade = min(1.0, lt / 1.2, (S["cycle_len"] - lt) / 1.4)
    if fade < 1.0:
        np.multiply(work, max(0.0, fade), out=work)

    img = Image.fromarray(np.clip(work, 0, 255).astype(np.uint8), "RGB")
    d = ImageDraw.Draw(img)

    # Glowing crimson bionic optic inside the cog-skull medallion
    ex, ey = eye_xy
    epulse = 0.72 + 0.28 * math.sin(t * 2.6)
    er = max(2.2, eye_r * 0.88)
    d.ellipse([ex - er * 1.45, ey - er * 1.45, ex + er * 1.45, ey + er * 1.45],
              fill=(int(150 * epulse), int(14 * epulse), int(10 * epulse)))
    d.ellipse([ex - er * 0.85, ey - er * 0.85, ex + er * 0.85, ey + er * 0.85],
              fill=(int(255 * epulse), int(56 * epulse), int(36 * epulse)))
    d.ellipse([ex - 1.5, ey - 1.5, ex + 1.5, ey + 1.5], fill=(255, 225, 185))

    # Floating backlit cathedral dust motes
    dust = S["dust"]
    for i in range(len(dust)):
        dx, dy, _, _, ph = dust[i]
        tw = 0.45 + 0.55 * math.sin(t * 2.2 + ph)
        if tw < 0.25:
            continue
        col = (int(255 * tw), int(222 * tw), int(148 * tw))
        if i % 5 == 0:
            d.rectangle([dx - 1, dy - 1, dx, dy], fill=col)
        else:
            d.point((dx, dy), fill=col)

    # Swinging Gothic brass sanctuary censer silhouette
    ct = t - S["censer_t0"]
    if 0.0 <= ct <= S["censer_dur"]:
        cx_c, cy_c = _censer_pos(ct, S["censer_dur"], S["censer_side"])
        d.line([(CX - 3, -10), (cx_c - 4, cy_c - 10)], fill=(18, 16, 14), width=2)
        d.line([(CX + 3, -10), (cx_c + 4, cy_c - 10)], fill=(46, 38, 26), width=1)
        body = [
            (cx_c, cy_c - 14),
            (cx_c + 8, cy_c - 4),
            (cx_c + 10, cy_c + 3),
            (cx_c + 6, cy_c + 11),
            (cx_c, cy_c + 15),
            (cx_c - 6, cy_c + 11),
            (cx_c - 10, cy_c + 3),
            (cx_c - 8, cy_c - 4),
        ]
        d.polygon(body, fill=(12, 10, 10), outline=(96, 76, 42))
        coal = 0.72 + 0.28 * math.sin(t * 9.5)
        for ox in (-4, 0, 4):
            d.line([(cx_c + ox, cy_c - 3), (cx_c + ox, cy_c + 5)],
                   fill=(int(255 * coal), int(130 * coal), int(28 * coal)), width=2)

    # Subtle liturgical inscription glowing gently after a cathedral bell-toll
    bell_age = t - S["bell_t"]
    if 0.0 <= bell_age < 5.5:
        k = min(1.0, bell_age / 0.7, (5.5 - bell_age) / 1.4)
        mc = tuple(int(c * k * 0.92) for c in pal[6])
        _txtc(img, 205, S["motto"], mc, 9)

    return img
