"""Classic cogitator screensavers, upgraded with a shared phosphor CRT look.

Each submodule exposes NAME and render(bezel, mask, now). RENDERERS is a lazy
mapping from name -> render function in display order: importing this package
does NOT eagerly import all 28 animation submodules at boot, saving RAM and
startup time on 2 GiB Raspberry Pi units.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
import importlib
import threading

_MODULES = (
    "pong", "asteroids", "battlezone", "game_of_life", "radar", "oscilloscope", "spectrum_bars",
    "canticle_rain", "data_stream", "glitch", "cogitator_terminal", "hud_status", "linguis_technis",
    "lexmechanic_ledger",
    "warp_core", "double_helix", "orbitals", "neural_net", "hex_grid", "noosphere_tether",
    "astronomican_pulse",
    "exterminatus_targeting", "bio_magos_sequencer", "golden_throne_ekg", "titan_manifold",
    "fabricator_matrix", "archeotech_vault", "magos_biologis",
)

_MISSING = object()


class _LazyRendererMap(Mapping):
    """On-demand screensaver module loader exposing the dict-like Mapping interface."""

    def __init__(self, package: str, names: tuple[str, ...]):
        self._package = package
        self._names = names
        self._name_set = frozenset(names)
        self._cache: dict[str, object] = {}
        self._lock = threading.Lock()

    def _load(self, name: str):
        with self._lock:
            cached = self._cache.get(name)
            if cached is not None:
                return None if cached is _MISSING else cached
        try:
            mod = importlib.import_module(f"{self._package}.{name}")
            fn = mod.render
        except Exception as e:  # one broken screensaver must not take down the rest
            print(f"[screensavers] Skipping classic screensaver {name}: {e}")
            with self._lock:
                self._cache[name] = _MISSING
            return None
        with self._lock:
            self._cache[name] = fn
        return fn

    def get(self, key: str, default=None):
        if key not in self._name_set:
            return default
        fn = self._load(key)
        return default if fn is None else fn

    def __getitem__(self, key: str):
        if key not in self._name_set:
            raise KeyError(key)
        fn = self._load(key)
        if fn is None:
            raise KeyError(key)
        return fn

    def __contains__(self, key: object) -> bool:
        return key in self._name_set

    def __iter__(self) -> Iterator[str]:
        return iter(self._names)

    def __len__(self) -> int:
        return len(self._names)


RENDERERS: Mapping = _LazyRendererMap(__name__, _MODULES)
