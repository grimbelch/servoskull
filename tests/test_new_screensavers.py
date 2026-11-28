"""Tests for the new Omega-7 lore screensavers.

Verifies registration, 240x240 RGB output across every act/zone, non-blank
animated frames, clean Session reset handling, and ASCII-only on-screen text.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from personalities.omega7 import screensavers

NEW_SCREENSAVERS = ("cathedral_rose", "underhive_descent", "dreadnought_wake")


@pytest.mark.parametrize("name", NEW_SCREENSAVERS)
def test_new_screensaver_is_registered(name):
    assert name in screensavers.get_screensaver_names()
    assert name in screensavers._RENDERERS


@pytest.mark.parametrize(
    "name,timestamps",
    [
        ("cathedral_rose", (0.5, 12.0, 28.0, 52.0, 96.0)),
        ("underhive_descent", (0.5, 18.0, 42.0, 72.0, 95.0)),
        ("dreadnought_wake", (2.0, 22.0, 36.0, 55.0, 98.0)),
    ],
)
def test_renders_animated_rgb_frames_across_full_cycle(name, timestamps):
    frames = []
    t_base = 5000.0
    # Step smoothly at 10 Hz up to each checkpoint so stateful arcs advance properly.
    t_cur = 0.0
    for target in timestamps:
        while t_cur < target:
            t_cur = min(target, t_cur + 0.1)
            img = screensavers.render_screensaver_frame(name, None, None, t_base + t_cur)
        assert img.size == (240, 240)
        assert img.mode == "RGB"
        arr = np.asarray(img, dtype=np.uint8)
        assert arr.mean() > 2.0, f"{name} at t={target}s rendered nearly black"
        frames.append(arr)

    # Confirm frames genuinely evolve over the showing.
    diffs = [float(np.abs(frames[i].astype(np.int16) - frames[i + 1].astype(np.int16)).mean())
             for i in range(len(frames) - 1)]
    assert max(diffs) > 3.0, f"{name} frames did not visibly animate: {diffs}"


@pytest.mark.parametrize("name", NEW_SCREENSAVERS)
def test_session_gap_resets_cleanly(name):
    f1 = screensavers.render_screensaver_frame(name, None, None, 100.0)
    f2 = screensavers.render_screensaver_frame(name, None, None, 100.033)
    # Gap > 2s triggers Session.fresh(now) reset
    f3 = screensavers.render_screensaver_frame(name, None, None, 200.0)
    for f in (f1, f2, f3):
        assert f.size == (240, 240) and f.mode == "RGB"


@pytest.mark.parametrize("name", NEW_SCREENSAVERS)
def test_source_uses_ascii_only(name):
    # Pillow's default font lacks em-dashes, degree signs and middle dots.
    path = Path("personalities/omega7/lore") / f"{name}.py"
    src = path.read_text(encoding="utf-8")
    non_ascii = [(i + 1, ch) for i, line in enumerate(src.splitlines()) for ch in line if ord(ch) > 127]
    assert non_ascii == [], f"{name}.py contains non-ASCII characters: {non_ascii[:5]}"
