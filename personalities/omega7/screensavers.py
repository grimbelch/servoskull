"""omega7/screensavers.py – Cogitator Visual Emulation (Screensaver Animations).

Registry and dispatch for Omega-7's screensavers on the GC9A01 circular HUD.
The screensavers themselves live in two packages, each module exposing NAME and
render(bezel, mask, now):
  classic/ – green-phosphor cogitator screensavers (arcade, instruments,
             terminals, Mechanicus displays) sharing the phosphor CRT layer
  lore/    – larger simulation-driven Warhammer 40k scenes
"""

from collections.abc import Iterator, Mapping
from PIL import Image

from .classic import RENDERERS as _CLASSIC_RENDERERS
from .lore import RENDERERS as _LORE_RENDERERS


class _ChainedLazyRenderers(Mapping):
    """Combined classic + lore lazy registry; preserves display order without eager imports."""

    def __init__(self, *sources: Mapping):
        self._sources = sources
        seen: set[str] = set()
        order: list[str] = []
        for src in sources:
            for name in src:
                if name not in seen:
                    seen.add(name)
                    order.append(name)
        self._order = tuple(order)
        self._known = frozenset(order)

    def get(self, key: str, default=None):
        for src in self._sources:
            if key in src:
                fn = src.get(key)
                if fn is not None:
                    return fn
        return default

    def __getitem__(self, key: str):
        fn = self.get(key)
        if fn is None:
            raise KeyError(key)
        return fn

    def __contains__(self, key: object) -> bool:
        return key in self._known

    def __iter__(self) -> Iterator[str]:
        return iter(self._order)

    def __len__(self) -> int:
        return len(self._order)


# Rotation order: classic screensavers first, then lore. Submodules are imported
# lazily on first render so startup stays lean on 2 GiB Raspberry Pi units.
_RENDERERS: Mapping = _ChainedLazyRenderers(_CLASSIC_RENDERERS, _LORE_RENDERERS)

# Master list of all available screensaver animations
SCREENSAVER_ANIMS = list(_RENDERERS)

_FALLBACK = "canticle_rain"
_reported_failures: set[str] = set()


def get_screensaver_names() -> list[str]:
    """Return authoritative list of screensaver animation names."""
    return list(SCREENSAVER_ANIMS)


def _report_once(anim_name: str, message: str) -> None:
    if anim_name not in _reported_failures:
        _reported_failures.add(anim_name)
        print(f"[screensavers] {message}")


def _render_fallback(bezel, mask, now: float) -> Image.Image:
    handler = _RENDERERS.get(_FALLBACK)
    if handler is not None:
        try:
            return handler(bezel, mask, now)
        except Exception as e:
            _report_once(_FALLBACK, f"Fallback '{_FALLBACK}' failed ({type(e).__name__}: {e}), showing blank frame.")
    return Image.new("RGB", (240, 240), (0, 0, 0))


def render_screensaver_frame(anim_name: str, bezel, mask, now: float) -> Image.Image:
    """Render a single frame for the requested screensaver animation name ($O(1)$ dispatch).

    Unknown or failing screensavers fall back to canticle rain; each failure is
    logged once so a broken screensaver doesn't silently disappear.
    """
    handler = _RENDERERS.get(anim_name)
    if handler is None:
        _report_once(anim_name, f"Unknown screensaver '{anim_name}', showing {_FALLBACK}.")
        return _render_fallback(bezel, mask, now)
    try:
        return handler(bezel, mask, now)
    except Exception as e:
        _report_once(anim_name, f"'{anim_name}' failed ({type(e).__name__}: {e}), showing {_FALLBACK}.")
        return _render_fallback(bezel, mask, now)
