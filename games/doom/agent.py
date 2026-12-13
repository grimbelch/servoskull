"""One on-demand, headless ViZDoom session. Only its worker touches the engine."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import threading
import time

from core import announcements, config, quiet
from . import eye
from .bot import Pilot, Player, TIC_RATE, TICS
from .narrator import Narrator
from .routes import ROUTES

_session: Session | None = None


def _engine(wad, level):
    import vizdoom as vz

    data = config.data_path("doom")
    data.mkdir(parents=True, exist_ok=True)
    game = vz.DoomGame()
    game.set_doom_game_path(str(wad))
    game.set_doom_config_path(str(data / "doom.ini"))
    game.add_game_args(f'-savedir "{data}" -nosound -nomusic +disableautosave 1')
    game.set_doom_map(f"e1m{level}")
    game.set_doom_skill(1)
    game.set_window_visible(False)
    game.set_sound_enabled(False)
    game.set_render_hud(False)
    game.set_render_messages(False)
    game.set_screen_resolution(vz.ScreenResolution.RES_320X240)
    game.set_screen_format(vz.ScreenFormat.RGB24)
    game.set_labels_buffer_enabled(True)
    game.set_objects_info_enabled(True)
    game.set_available_buttons([
        vz.Button.MOVE_FORWARD_BACKWARD_DELTA, vz.Button.MOVE_LEFT_RIGHT_DELTA,
        vz.Button.TURN_LEFT_RIGHT_DELTA, vz.Button.ATTACK, vz.Button.JUMP, vz.Button.USE,
    ])
    game.set_available_game_variables([getattr(vz.GameVariable, k.upper()) for k in Player._fields])
    game.set_episode_start_time(14)
    return game


class Session(threading.Thread):
    def __init__(self, wad, narrate):
        super().__init__(name="doom-player", daemon=True)
        self.wad = wad
        self.cancel = threading.Event()
        self.narrate = narrate
        self.voice_epoch = 0
        self.voice = Narrator(config.DOOM_NARRATE_SECS)
        self.started = time.monotonic()
        self.voice.next_at = self.started + 6  # let the spoken launch acknowledgement finish
        self.frame = (0, eye.render(1, message="Doom"))
        self.status = {"level": 1, "map": ROUTES[1][0], "phase": "starting"}

    def _speak(self, text):
        # Commentary belongs to this requested game, like audiobook playback.
        # Manual idle-chatter mute stays untouched. Never speak during sleep hours.
        expires = time.monotonic() + 12
        epoch = self.voice_epoch

        def relevant():
            if (self is not _session or self.cancel.is_set() or not self.narrate
                    or self.voice_epoch != epoch or time.monotonic() >= expires):
                return False
            try:
                return not quiet.is_in_sleep_hours()
            except Exception as exc:
                print(f"[doom] Cannot check quiet hours, skipping comment: {exc}")
                return False

        if relevant():
            announcements.announce(text, source="doom", priority=announcements.OBSERVATION,
                                   skip_if_music=True, duck_music=False, bypass_silent=True,
                                   still_valid=relevant)

    def _play_map(self, level):
        pilot = Pilot(level)
        title = ROUTES[level][0]
        self.voice_epoch += 1
        self.status = {"level": level, "map": title, "phase": "loading"}
        print(f"[doom] Entering E1M{level} {title}.")
        game = _engine(self.wad, level)
        try:
            game.init()
            last = None
            keys = set()
            deadline = time.monotonic()
            limit = config.DOOM_MAX_MINUTES * 60
            tic = 0
            while not self.cancel.is_set():
                now = time.monotonic()
                if limit > 0 and now - self.started >= limit:
                    return "time limit"
                if game.is_episode_finished():
                    return "fallen" if game.is_player_dead() else "complete"
                state = game.get_state()
                player = Player(*map(float, state.game_variables))
                action = pilot.action(player, state.labels, tic, state.objects)
                stalled = (tic - pilot.last_progress) / TIC_RATE
                if pilot.blocked(tic):
                    print(f"[doom] No progress towards waypoint {pilot.index}.")
                    return "blocked"
                self.status = dict(level=level, map=title, phase="playing", health=int(player.health),
                                   armor=int(player.armor), kills=int(player.killcount), enemy=pilot.enemy)
                self.frame = (self.frame[0] + 1, eye.render(level, state.screen_buffer, player))
                remaining = {o.name for o in state.objects if o.category == "Key"}
                if last and self.narrate:
                    line = self.voice.react(now, last, player, keys - remaining, pilot.enemy, stalled)
                    if line:
                        self._speak(line)
                last, keys = player, remaining
                game.make_action(action, TICS)
                tic += TICS
                deadline = max(deadline + TICS / TIC_RATE, time.monotonic())
                self.cancel.wait(deadline - time.monotonic())
            return "stopped"
        finally:
            game.close()

    def run(self):
        try:
            for level in sorted(ROUTES):
                for attempt in range(2):
                    if self.cancel.is_set():
                        return
                    result = self._play_map(level)
                    if self.cancel.is_set():
                        return
                    retry = result in ("fallen", "blocked") and attempt == 0
                    print(f"[doom] E1M{level} {result}. {self.status.get('kills', 0)} kills.")
                    self.status = {**self.status, "phase": result}
                    caption = "Retrying" if retry else result
                    self.frame = (self.frame[0] + 1, eye.render(level, message=caption))
                    if self.cancel.wait(2.0):
                        return
                    if result == "complete":
                        break
                    if not retry:
                        return
        except Exception as exc:
            print(f"[doom] Game failed ({type(exc).__name__}): {exc}")
            self.status = {**self.status, "phase": "error"}
            self.frame = (self.frame[0] + 1, eye.render(self.status["level"], message="Doom offline"))
            self.cancel.wait(3.0)
        finally:
            self.cancel.set()
            print("[doom] Session ended.")


def start(narrate=True) -> str:
    global _session
    if is_running():
        return "Doom is already running."
    wad = Path(config.DOOM_WAD).expanduser()
    if not wad.is_file():
        return "The Doom shareware game data is missing."
    if not importlib.util.find_spec("vizdoom"):
        return "The ViZDoom engine is missing."
    _session = Session(wad, narrate)
    _session.start()
    return ""


def stop(wait=False):
    session = _session
    if session:
        session.cancel.set()
        if wait:
            session.join(timeout=5)


def is_running():
    return _session is not None and _session.is_alive()


def set_narration(enabled):
    session = _session
    if session:
        session.narrate = enabled
        if not enabled:
            session.voice_epoch += 1


def eye_frame():
    return _session.frame


def get_status():
    session = _session
    return {"game": "doom", "running": is_running(), "narrating": bool(session and session.narrate),
            **(session.status if session else {})}


def summary():
    status = get_status()
    if not status["running"]:
        return ""
    return (f"You are playing Doom on your eye, E1M{status['level']} {status['map']}. "
            f"Live game state: {status}.")
