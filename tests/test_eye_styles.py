"""Omega-7's eye styles and the display's style switching (run: python -m pytest tests)."""

import pytest
from PIL import Image

from personalities.omega7 import display as omega_display
from personalities.omega7 import eyes


@pytest.mark.parametrize("name", list(eyes.STYLES))
def test_every_style_renders_through_blinks_gaze_and_speech(name):
    mod = eyes.STYLES[name]
    bezel = mod.render_bezel()
    mask = Image.new("L", (240, 240), 255)
    for amp, angle, blink, lx, ly in ((0.15, 0, 0, 0, 0), (0.9, 120, 0, -18, 12), (0.3, 0, 0.5, 9, -6), (0.2, 0, 1.0, 0, 0)):
        img = mod.render_frame(bezel, mask, amp, angle, blink, lx, ly, (255, 40, 30))
        assert img.size == (240, 240) and img.mode == "RGB"
    assert 20 <= mod.APERTURE_R <= 110


def test_every_mood_has_its_own_eye():
    from core import mood
    assert set(omega_display.MOOD_EYES) == set(mood.MOODS)
    assert len(set(omega_display.MOOD_EYES.values())) == len(mood.MOODS)


def test_spoken_names_never_collide():
    owners = {}
    for name in eyes.STYLES:
        for phrase in eyes.spoken_names(name):
            assert owners.setdefault(phrase, name) == name, f"'{phrase}' names both {owners[phrase]} and {name}"


@pytest.fixture
def display(monkeypatch, tmp_path):
    from core import config, display
    monkeypatch.setattr(config, "data_path", lambda n: tmp_path / n)
    monkeypatch.setattr(display, "_display_module", omega_display)
    monkeypatch.setattr(display, "_eye_shuffles", False)
    monkeypatch.setattr(display, "_skip_return_shuffle", False)
    monkeypatch.setattr(display, "_panel_asleep", False)
    monkeypatch.setattr(display, "_mood_name", "DUTIFUL")
    yield display
    omega_display.set_eye_style(eyes.DEFAULT)


def test_shuffle_picks_the_mood_eye_a_third_of_the_time_and_never_repeats():
    import random
    from core.display import pick_eye_style
    styles = list(eyes.STYLES)
    rng = random.Random(1)
    picks = [pick_eye_style(styles, "suspicious", "auspex", rng) for _ in range(6000)]
    assert 0.30 < picks.count("suspicious") / len(picks) < 0.37
    assert "auspex" not in picks                       # the eye already showing is never redrawn
    others = set(styles) - {"suspicious", "auspex"}
    assert set(picks) == others | {"suspicious"}       # every other design turns up
    assert pick_eye_style(["cog"], None, "cog", rng) == "cog"
    # already wearing the mood's eye: the shuffle still changes it
    assert all(pick_eye_style(styles, "suspicious", "suspicious", rng) != "suspicious" for _ in range(200))


def test_shuffle_switches_to_matching_mood_eye_and_is_remembered(display):
    assert display.set_eye_style("shuffle")
    assert display.get_eye_style() == "shuffle"
    for mood_name in ("SUSPICIOUS", "FERVENT", "MELANCHOLIC", "VIGILANT", "CONTEMPLATIVE", "DUTIFUL") * 2:
        display.set_mood(mood_name)
        assert display.get_eye_style_shown() == mood_name.lower()
        assert display._skip_return_shuffle is True

    display._skip_return_shuffle = False
    before = display.get_eye_style_shown()
    display.set_mood("DUTIFUL")                          # same mood again: no redraw
    assert display.get_eye_style_shown() == before
    assert display._skip_return_shuffle is False

    display._eye_shuffles = False                        # as after a restart
    display._restore_eye_style()
    assert display.get_eye_style() == "shuffle"


def test_mood_switch_respects_sleeping_panel(display, monkeypatch):
    pokes = []
    monkeypatch.setattr(display, "_poke", lambda activity=True: pokes.append(activity))
    display.set_eye_style("shuffle")
    pokes.clear()

    display._panel_asleep = True
    display.set_mood("FERVENT")
    assert display.get_eye_style_shown() == "fervent"
    assert pokes == []                                   # never wake a dark sleeping panel

    display._panel_asleep = False
    display.set_mood("VIGILANT")
    assert display.get_eye_style_shown() == "vigilant"
    assert len(pokes) == 1                               # awake panel surfaces the new mood eye


def test_mood_drift_uses_hourly_jitter_and_recovers_legacy_monotonic(monkeypatch):
    from core import mood

    now = [1_760_000_000.0]
    store = {"mood": "CONTEMPLATIVE", "set_at": 102.7}   # legacy time.monotonic() persisted across reboot
    monkeypatch.setattr(mood, "_get_state", lambda: dict(store))
    monkeypatch.setattr(mood, "_save_state", lambda s: store.update(s))
    monkeypatch.setattr(mood.time, "time", lambda: now[0])

    # Legacy monotonic timestamp recovers immediately and schedules next drift within 1h ± 30%
    shifted = mood.drift()
    assert shifted is not None and shifted != "CONTEMPLATIVE"
    assert store["set_at"] == now[0]
    delay = store["next_drift_at"] - now[0]
    assert 3600.0 * 0.70 <= delay <= 3600.0 * 1.30

    # Must NOT drift before 42 minutes (0.70 * 1h)
    now[0] += 3600.0 * 0.69
    assert mood.drift() is None

    # Guaranteed to drift once past 78 minutes (1.30 * 1h)
    now[0] = store["set_at"] + 3600.0 * 1.31
    shifted2 = mood.drift()
    assert shifted2 is not None and shifted2 != shifted

    # Future-skewed clock gets clamped instead of stalling indefinitely
    store["set_at"] = now[0] + 99_999.0
    store["next_drift_at"] = now[0] + 199_999.0
    assert mood.drift() is None
    assert now[0] + 3600.0 * 0.70 <= store["next_drift_at"] <= now[0] + 3600.0 * 1.30


def test_idle_mood_drift_runs_in_silent_mode_but_not_sleep_hours(monkeypatch):
    from core import main

    calls = []
    monkeypatch.setattr(main.mood, "drift", lambda: "FERVENT")
    monkeypatch.setattr(main.display, "set_mood", lambda m: calls.append(m))

    # Manual silent mode (waking hours): mood drifts and eye updates
    monkeypatch.setattr(main.quiet, "is_in_sleep_hours", lambda: False)
    assert main._maybe_drift_mood() == "FERVENT"
    assert calls == ["FERVENT"]

    # Sleep hours: mood stays quiet overnight
    calls.clear()
    monkeypatch.setattr(main.quiet, "is_in_sleep_hours", lambda: True)
    assert main._maybe_drift_mood() is None
    assert calls == []


def test_a_chosen_style_stays_put(display):
    assert display.set_eye_style("auspex")
    display.set_mood("FERVENT")
    display._shuffle_eye("back from screensaver")
    assert display.get_eye_style() == display.get_eye_style_shown() == "auspex"


def test_unknown_style_is_refused_and_cycle_wraps(display):
    assert not display.set_eye_style("no_such_eye")
    styles = display.get_eye_styles()
    assert styles[-1] == "shuffle"
    display.set_eye_style(styles[-2])
    assert display.cycle_eye_style(1) == "shuffle"
    display.set_eye_style(styles[0])
    assert display.cycle_eye_style(-1) == "shuffle"


def test_next_eye_while_shuffling_draws_a_new_design_and_keeps_shuffling(display):
    display.set_eye_style("shuffle")
    for _ in range(10):
        before = display.get_eye_style_shown()
        shown = display.cycle_eye_style(1)
        assert shown == display.get_eye_style_shown() != before
        assert display.get_eye_style() == "shuffle"
