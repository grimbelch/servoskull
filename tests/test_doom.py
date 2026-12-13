"""Exercise the player without a WAD, ViZDoom, network, speaker or SPI panel."""

from types import SimpleNamespace

import numpy as np
import pytest

from core import announcements, config, display, quiet
from games import console
from games.doom import agent, eye
from games.doom.bot import Pilot, Player, TIC_RATE
from games.doom.narrator import Narrator


MARINE = Player(1056, -3616, 90, 0, 0, 100, 0, 0, 0, 0, 50, 2)


def test_game_is_never_part_of_idle_rotation():
    from personalities.omega7 import screensavers
    assert "doom" not in screensavers.get_screensaver_names()


def test_missing_install_never_claims_the_eye(monkeypatch, tmp_path):
    monkeypatch.setattr(console, "_agent", None)
    monkeypatch.setattr(config, "DOOM_WAD", str(tmp_path / "absent.wad"))
    assert "missing" in console.start(agent)
    assert console.current() is None


def test_console_excludes_a_second_player_and_releases_after_exit(monkeypatch):
    monkeypatch.setattr(console, "_agent", None)
    running = [True]
    fake = SimpleNamespace(start=lambda: "", is_running=lambda: running[0],
                           stop=lambda: running.clear())
    monkeypatch.setattr(display, "game_changed", lambda: None)
    assert not console.start(fake)
    assert display.get_state()["showing_game"]
    assert console.start(agent)
    assert not console.stop(agent)
    assert console.current() is fake
    running[0] = False
    assert not display.get_state()["showing_game"]


def test_pilot_reacts_to_the_live_view_and_pulses_use():
    pilot = Pilot(1)
    front = SimpleNamespace(object_category="Monster", object_name="DoomImp",
                            object_position_x=1056, object_position_y=-3500)
    assert pilot.action(MARINE, [], 0)[0] > 0
    assert pilot.action(MARINE, [front], 2)[3] == 1
    front.object_position_x += 90
    moving = pilot.action(MARINE, [front], 4)
    assert moving[2] > 0 and moving[3] == 0
    assert pilot.action(MARINE, [], 12)[-1] == 1
    assert pilot.action(MARINE, [], 14)[-1] == 0
    pilot.action(MARINE._replace(position_y=-3232), [], 16)
    assert pilot.index == 1


def test_round_eye_keeps_the_centre_of_the_view():
    screen = np.zeros((240, 320, 3), dtype=np.uint8)
    screen[120, 160] = (10, 20, 30)
    frame = eye.render(1, screen, MARINE)
    assert frame.mode == "RGB" and frame.size == (240, 240)
    assert frame.getpixel((120, 120)) == (10, 20, 30)


def test_pilot_times_out_on_a_blockage_but_allows_the_timed_door():
    assert Pilot(1).blocked(13 * TIC_RATE)
    assert not Pilot(6).blocked(30 * TIC_RATE)
    assert Pilot(6).blocked(36 * TIC_RATE)


def test_finale_loops_only_while_bosses_are_alive():
    pilot = Pilot(8)
    pilot.route = [(0, 0, "arena"), (100, 0, "arena"), (100, 100)]
    boss = SimpleNamespace(name="BaronOfHell", position_x=50, position_y=50)
    left = MARINE._replace(position_x=0, position_y=0)
    right = left._replace(position_x=100)
    pilot.action(left, [], 0, [boss])
    pilot.action(right, [], 20, [boss])
    assert pilot.index == 0
    pilot.last_progress = 121 * TIC_RATE
    assert pilot.blocked(pilot.last_progress)
    pilot.action(left, [], 40)
    pilot.action(right, [], 60)
    assert pilot.index == 2 and not pilot.blocked(60)


def test_reactions_are_event_based_and_rate_limited():
    narrator = Narrator(22)
    hurt = MARINE._replace(health=20)
    assert not narrator.react(0, MARINE, MARINE, set(), "", 0)
    assert "20" in narrator.react(1, MARINE, hurt, set(), "", 0)
    assert not narrator.react(20, hurt, MARINE, set(), "", 0)
    assert "red key" in narrator.react(24, MARINE, MARINE, {"RedCard"}, "", 0)
    assert not Narrator(0).react(10, MARINE, hurt, set(), "", 0)


def test_narration_cannot_outlive_its_session(monkeypatch, tmp_path):
    session = agent.Session(tmp_path, True)
    monkeypatch.setattr(agent, "_session", session)
    monkeypatch.setattr(quiet, "is_in_sleep_hours", lambda: False)
    monkeypatch.setattr(announcements, "_heap", [])
    session._speak("The red key is mine.")
    line, = announcements.drain()
    assert line.skip_if_music and line.still_valid()
    agent.set_narration(False)
    assert not line.still_valid()
    agent.set_narration(True)
    assert not line.still_valid()
    session._speak("The blue key is mine.")
    line, = announcements.drain()
    assert line.still_valid()
    monkeypatch.setattr(quiet, "is_in_sleep_hours", lambda: True)
    assert not line.still_valid()
    session._speak("Quiet hours.")
    assert not announcements.pending()
    monkeypatch.setattr(quiet, "is_in_sleep_hours", lambda: False)
    agent.stop()
    assert not line.still_valid()


def test_map_engine_closed_on_failure(monkeypatch, tmp_path):
    closed = []

    def disconnected():
        raise RuntimeError("lost engine")

    fake = SimpleNamespace(init=lambda: None, is_episode_finished=lambda: False,
                           get_state=disconnected, close=lambda: closed.append(True))
    monkeypatch.setattr(agent, "_engine", lambda *args: fake)
    with pytest.raises(RuntimeError, match="lost engine"):
        agent.Session(tmp_path, False)._play_map(1)
    assert closed == [True]


def test_play_and_stop_voice_dispatch(monkeypatch):
    main = pytest.importorskip("core.main")
    monkeypatch.setattr(console, "_agent", None)
    running = []
    monkeypatch.setattr(agent, "start", lambda narrate: running.append(narrate) or "")
    monkeypatch.setattr(agent, "is_running", lambda: bool(running))
    monkeypatch.setattr(agent, "stop", running.clear)
    monkeypatch.setattr(display, "game_changed", lambda: None)
    monkeypatch.setattr(main, "_say", lambda *args: False)
    for text, expected in [("play doom", [True]), ("stop playing", []),
                           ("play doom quietly", [False]), ("stop doom", [])]:
        assert main._run_local_intents(main._Turn(text, text, None, None))
        assert running == expected


def test_repeated_comment_uses_configured_voice_cache(monkeypatch, tmp_path):
    main = pytest.importorskip("core.main")
    monkeypatch.setattr(main, "_VOICE_CACHE_DIR", tmp_path)
    monkeypatch.setattr(config, "TTS_BACKEND", "elevenlabs")
    monkeypatch.setattr(main.tts, "_elevenlabs_exhausted", False)
    monkeypatch.setattr(main.tts, "_elevenlabs_retry_at", 0)
    monkeypatch.setattr(main, "set_speech_active", lambda active: None)
    monkeypatch.setattr(main.eyes, "on", lambda: None)
    monkeypatch.setattr(display, "on", lambda: None)
    monkeypatch.setattr(quiet, "is_silent", lambda: True)
    api_calls, heard = [], []
    wav = b"RIFF" + bytes(48)
    monkeypatch.setattr(main.tts, "synthesize_elevenlabs", lambda text: api_calls.append(text) or wav)
    monkeypatch.setattr(main, "_speak_interruptible", lambda clip, cb: heard.append(clip) or False)
    line = announcements.Announcement(40, text="A secret!", source="doom",
                                      bypass_silent=True, duck_music=False)
    main._deliver(line, None)
    main._deliver(line, None)
    assert heard == [wav, wav] and api_calls == ["A secret!"]


def test_stale_comment_discarded_even_during_synthesis(monkeypatch):
    main = pytest.importorskip("core.main")
    monkeypatch.setattr(quiet, "is_silent", lambda: False)
    monkeypatch.setattr(main, "set_speech_active", lambda active: None)
    monkeypatch.setattr(main.tts, "synthesize", lambda text: b"RIFF")
    monkeypatch.setattr(main, "_speak_interruptible", lambda *args: pytest.fail("stale audio"))
    valid = iter((True, False))
    line = announcements.Announcement(40, text="late", duck_music=False, still_valid=lambda: next(valid))
    assert main._deliver(line, None) is False
