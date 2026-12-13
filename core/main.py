import argparse
import contextlib
import os
import time
import signal
import sys
import threading
import traceback
import random
import re
import pathlib
import queue
import itertools
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

_background_executor = ThreadPoolExecutor(max_workers=8, thread_name_prefix="skull_bg")


def run_background_task(func, *args, **kwargs):
    """Execute a background function using the managed ThreadPoolExecutor."""
    return _background_executor.submit(func, *args, **kwargs)


from core import config
from core import db
db.init_db()
from core import audio, wake_word, transcribe, brain, tts, eyes, sfx, reminders, mood, speech_stream, watchdog, intents, announcements, vad
from core import spotify_ctrl, cast_audio, camera, quiet, display, temperature, candles, bambu_ctrl
from core import eye_watch, notices


class _AnyEvent:
    """Composite cancel/stop object implementing `.is_set()` and `.wait()` across multiple Events."""

    def __init__(self, *events: threading.Event):
        self._events = events

    def is_set(self) -> bool:
        return any(e.is_set() for e in self._events)

    def wait(self, timeout: float | None = None) -> bool:
        if self.is_set():
            return True
        if not self._events:
            return False
        if timeout is None:
            while not self.is_set():
                self._events[0].wait(0.05)
            return True
        deadline = time.monotonic() + max(0.0, float(timeout))
        while not self.is_set():
            rem = deadline - time.monotonic()
            if rem <= 0:
                return self.is_set()
            self._events[0].wait(min(rem, 0.05))
        return True


_shutdown_event = threading.Event()
_shutdown_signals = 0


def is_shutting_down() -> bool:
    return _shutdown_event.is_set()


def request_shutdown(sig=None, frame=None) -> None:
    """Signal handler: request cooperative main-thread shutdown without lock/I/O hazards.

    A second SIGINT/SIGTERM forces immediate exit if a native call is wedged.
    """
    global _shutdown_signals
    _shutdown_signals += 1
    _shutdown_event.set()
    if sig is not None and _shutdown_signals >= 2:
        os._exit(128 + int(sig))


def shutdown(sig=None, frame=None, *, exit_process: bool = False):
    """Gracefully clean up subsystems on the main thread (checkpointing SQLite WAL).

    Pass `exit_process=True` when leaving `main()` so Python does not hang at
    interpreter teardown waiting on daemon threads in PortAudio/onnxruntime or
    background executor tasks (e.g. a voice-cache rebuild or self-update restart).
    """
    _shutdown_event.set()
    farewell = config.PERSONALITY.get("shutdown_message", "Powering down.")
    print(f"\n[skull] {farewell}")
    try:
        stop_setup_repeater()
    except Exception:
        pass
    try:
        from core import web
        web.stop()
    except Exception:
        pass
    try:
        _background_executor.shutdown(wait=False)
    except Exception:
        pass
    try:
        monitor = bambu_ctrl.get_monitor()
        if monitor:
            monitor.stop()
    except Exception:
        pass
    try:
        from games import console
        game = console.current()
        if game:
            game.stop(wait=True)
    except Exception:
        pass
    for mod in (camera, temperature, eye_watch):
        stop_fn = getattr(mod, "stop", None)
        if callable(stop_fn):
            try:
                stop_fn()
            except Exception:
                pass
    try:
        from core import proximity
        if callable(getattr(proximity, "stop", None)):
            proximity.stop()
    except Exception:
        pass
    try:
        from core import speaker_id
        speaker_id.flush_continuity(timeout=2.0)
    except Exception:
        pass
    for fn in (display.cleanup, eyes.cleanup, candles.cleanup, audio.cleanup):
        try:
            fn()
        except Exception:
            pass
    try:
        db.checkpoint("TRUNCATE")
        db.close_thread_conn()
    except Exception:
        pass
    if exit_process:
        try:
            sys.stdout.flush()
            sys.stderr.flush()
        except Exception:
            pass
        os._exit(0)


if threading.current_thread() == threading.main_thread():
    signal.signal(signal.SIGINT, request_shutdown)
    signal.signal(signal.SIGTERM, request_shutdown)






# Short "stand by" lines spoken the instant Omega-7 starts a slow tool call
# (web search, news, rules lookup, Bluetooth scan) so the user gets immediate feedback.


# Spoken the instant the user's request is heard — confirms receipt before the
# (otherwise silent) thinking begins. Fires on EVERY request, not just slow tool
# calls, so even a fast reply is preceded by acknowledgement.


# Spoken when the wake word fires but no speech follows. Without this, a silent
# recording reaches Whisper, which (biased by its domain prompt) hallucinates 40k
# lore words and the brain rambles about the Mechanicum / Necromunda. Instead,
# Omega-7 simply acknowledges the silence and signals he is waiting.


_wake_wavs: list = []
_cogitation_wavs: list = []
_search_wavs: list = []
_ack_wavs: list = []
_silence_wavs: list = []
_barge_wavs: list = []

# Serialises filler speech (search announcement + cogitation) so two threads never
# open the output device at once. The final reply plays after these are done.
_speech_lock = threading.RLock()
_ack_started_at: float = 0.0
_turn_reply_started = threading.Event()
_active_ack_cancel: threading.Event | None = None


def _barge_phrases() -> list[str]:
    if config.PERSONALITY.get("eye_animation") == "dog":
        return [
            "Woof?",
            "Bark!",
            "Ready to play!",
            "I'm here!",
            "What is it, buddy?",
            "Did someone say Jax?",
        ]
    return [
        "Ah, yes?",
        "Speak.",
        "Yes?",
        "Proceed.",
        "Command me.",
        "Why must you interrupt me?",
        f"Again you interrupt {config.SKULL_NAME}?",
        "This had better be important.",
        "Insufferable. What is it?",
    ]


# ── ElevenLabs voice cache for the canned phrases ──────────────────────────────
# The prerecorded phrases (wake / cogitation / search / acknowledgement / boot) are
# spoken in the ElevenLabs voice regardless of TTS_BACKEND (which still governs the
# dynamic conversational replies). To avoid hitting the API on every boot, each
# phrase's WAV is cached to disk keyed by (voice id, model, voice settings, text):
# changing any of ELEVENLABS_VOICE_ID, ELEVENLABS_MODEL, ELEVENLABS_STABILITY or
# ELEVENLABS_SIMILARITY transparently regenerates them — the model
# belongs in the key because a new generation of it is a new performance of the same
# words, and a cache keyed only by text would keep serving the old one forever. The
# superseded files are left behind (one stale generation, the skull's own voice, which
# speaker_id is happy to use as background); "rebuild your sounds" or
# RESET_VOICE_CACHE=true clears the directory outright.
import hashlib

_persona_key = config.get_personality_key() if hasattr(config, "get_personality_key") else config.SKULL_NAME.lower().replace("-", "")
_VOICE_CACHE_DIR = pathlib.Path(f"models/phrase_cache/{_persona_key}")


def _voice_cache_path(text: str) -> pathlib.Path:
    key = f"{config.SKULL_NAME}:{config.ELEVENLABS_VOICE_ID}:{config.ELEVENLABS_MODEL}"
    # Only tuned voice settings join the key, so adding the knobs does not invalidate
    # a cache recorded before they existed — an untuned voice keeps its audio.
    if config.ELEVENLABS_STABILITY is not None or config.ELEVENLABS_SIMILARITY is not None:
        key += f":{config.ELEVENLABS_STABILITY}:{config.ELEVENLABS_SIMILARITY}"
    key = f"{key}:{text}".encode("utf-8")
    return _VOICE_CACHE_DIR / f"{hashlib.sha1(key).hexdigest()[:16]}.wav"


def _eleven_cached(text: str) -> bytes:
    """Synthesize `text` in the ElevenLabs voice, caching the WAV to disk so the API
    is hit at most once per (voice, phrase)."""
    path = _voice_cache_path(text)
    if path.exists():
        cached = path.read_bytes()
        if cached[:4] == b"RIFF" and len(cached) > 44:
            return cached
        print(f"[skull] Discarding damaged cached phrase {path.name}; re-synthesizing.")
    wav = tts.synthesize_elevenlabs(text)  # raises on failure → not cached
    try:
        config.atomic_write(path, wav)
    except Exception as e:
        print(f"[skull] Voice cache write error: {e}")
    return wav


def reset_voice_cache_if_requested() -> None:
    """If RESET_VOICE_CACHE=true, delete cached phrase audio (incl. the legacy boot
    cache) so the canned phrases are re-synthesized with the current ElevenLabs voice
    on this run."""
    if not config.RESET_VOICE_CACHE:
        return
    import shutil
    try:
        if _VOICE_CACHE_DIR.exists():
            shutil.rmtree(_VOICE_CACHE_DIR)
        legacy = pathlib.Path("models/boot_phrase.wav")
        if legacy.exists():
            legacy.unlink()
        print("[skull] RESET_VOICE_CACHE set — cleared cached phrase audio; regenerating "
              "with ElevenLabs. Set RESET_VOICE_CACHE=false to stop wiping on every boot.")
    except Exception as e:
        print(f"[skull] Voice cache reset error: {e}")


def refresh_voice_cache() -> str:
    import shutil
    try:
        if _VOICE_CACHE_DIR.exists():
            shutil.rmtree(_VOICE_CACHE_DIR)
        legacy = pathlib.Path("models/boot_phrase.wav")
        if legacy.exists():
            legacy.unlink()
        
        run_background_task(lambda: _preload_phrases(show_progress=True))
        print("[skull] Voice cache refresh triggered with display progress indicator.")
        return "Voice cache cleared and background phrase synthesis initiated. Displaying rebuild progress now."
    except Exception as e:
        print(f"[skull] Voice cache refresh error: {e}")
        return f"Failed to refresh voice cache: {e}"


def _get_active_service() -> str:
    import subprocess
    for svc in ["omega7", "omega8"]:
        try:
            res = subprocess.run(["systemctl", "is-active", "--quiet", f"{svc}.service"], capture_output=True)
            if res.returncode == 0:
                return svc
        except Exception:
            pass
    return "omega7"


def _do_update_async():
    import subprocess
    import sys
    import os
    import tempfile
    try:
        print("[skull] Starting background update task...")
        display.start_update_progress()
        display.set_update_progress(0.0, "INITIATING...")
        time.sleep(2)  # Give time for verbal confirmation audio to play

        display.set_update_progress(25.0, "GIT PULL")
        git_env = os.environ.copy()
        git_env["GIT_TERMINAL_PROMPT"] = "0"
        git_env["GIT_MERGE_AUTOEDIT"] = "no"
        
        pull_res = subprocess.run(
            ["git", "pull", "--no-edit", "--autostash"],
            capture_output=True, text=True, check=True, timeout=120, env=git_env
        )
        print(f"[update] Git Pull Output: {pull_res.stdout}")
        # Flush the new files to the SD card now. A power cut seconds after a pull
        # once left the files it had just written (and their git objects) empty.
        os.sync()

        display.set_update_progress(50.0, "INSTALLING...")
        venv_pip = pathlib.Path(sys.prefix) / "bin" / "pip"
        if venv_pip.exists():
            req_file = pathlib.Path(__file__).resolve().parent.parent / "requirements.txt"
            if req_file.exists():
                req_lines = req_file.read_text().splitlines()
                filtered = [line for line in req_lines if not line.strip().startswith("openwakeword")]
                
                with tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False) as tf:
                    tf.write("\n".join(filtered) + "\n")
                    temp_req_path = tf.name

                try:
                    res_pip = subprocess.run(
                        [str(venv_pip), "install", "--prefer-binary", "-r", temp_req_path],
                        capture_output=True, text=True, check=True, timeout=300
                    )
                    print(f"[update] Pip Install Output: {res_pip.stdout}")

                    subprocess.run(
                        [str(venv_pip), "install", "--no-deps", "openwakeword"],
                        capture_output=True, text=True, check=False, timeout=60
                    )
                finally:
                    try:
                        os.remove(temp_req_path)
                    except Exception:
                        pass

        os.sync()  # and the new packages, before the restart
        display.set_update_progress(100.0, "RESTARTING...")
        time.sleep(2)
        active_svc = _get_active_service()
        print(f"[skull] Update complete. Restarting service '{active_svc}'...")
        ctl = pathlib.Path("/usr/local/sbin/omega7-ctl")
        if ctl.exists():
            subprocess.run(["sudo", "-n", str(ctl), "restart", active_svc], check=True)
        else:
            subprocess.run(["sudo", "systemctl", "restart", active_svc], check=True)
    except subprocess.CalledProcessError as ce:
        display.stop_update_progress()
        err_msg = ce.stderr or ce.stdout or str(ce)
        print(f"[skull] Update failed during background execution: {err_msg}")
    except Exception as e:
        display.stop_update_progress()
        print(f"[skull] Update error during background execution: {e}")


def self_update() -> str:
    print("[skull] Self-update requested. Spawning background update worker...")
    run_background_task(_do_update_async)
    return "Initiating system self-update now. Pulling latest code from GitHub and updating dependencies. I will restart the machine spirit shortly."




def _game_narrate(text: str) -> None:
    """Queue a Bard's Tale narration sentence for async TTS — never blocks the game loop."""
    if not text or not text.strip():
        return

    def _do_narrate():
        try:
            with _speech_lock:
                wav = tts.synthesize(text)
                audio.play_wav_bytes(wav, output_device=config.VOICE_OUTPUT_DEVICE)
        except Exception as e:
            print(f"[bardstale] narration TTS error: {e}")

    run_background_task(_do_narrate)

_pending_system_command = None

def reboot_system() -> str:
    global _pending_system_command
    _pending_system_command = "reboot"
    print("[skull] Initiating full system reboot...")
    return "Initiating full system reboot. Power cycles will commence."


def shutdown_system() -> str:
    global _pending_system_command
    _pending_system_command = "shutdown"
    print("[skull] Initiating full system shutdown...")
    return "Initiating full system shutdown. Powering down all machine spirits."


def switch_personality(target: str) -> str:
    """Switch to the other personality (jax or omega7), persisting across reboots."""
    global _pending_system_command
    target = target.strip().lower()
    if target not in ("jax", "omega7"):
        return f"Unknown personality '{target}'. Valid options are 'jax' or 'omega7'."

    current_key = config.get_personality_key()
    if current_key == target:
        return f"I'm already {config.SKULL_NAME}! No switch needed."

    if target == "omega7":
        farewell = "Switching over to Omega-7 now! Be good while I'm gone — I'll miss you! Woof!"
    else:
        farewell = "Transferring control to the biological canine unit Jax. The Emperor protects. Farewell."

    print(f"[skull] Switching personality to '{target}' via switch-personality script...")
    _pending_system_command = f"switch_{target}"
    return farewell


def _execute_pending_system_command():
    global _pending_system_command
    if _pending_system_command:
        cmd = _pending_system_command
        _pending_system_command = None
        import subprocess
        ctl = pathlib.Path("/usr/local/sbin/omega7-ctl")
        print(f"[skull] Executing pending system command: {cmd}")
        try:
            if cmd == "reboot":
                if ctl.exists():
                    subprocess.run(["sudo", "-n", str(ctl), "reboot"], check=True)
                else:
                    subprocess.run(["sudo", "systemctl", "reboot"], check=True)
            elif cmd == "shutdown":
                if ctl.exists():
                    subprocess.run(["sudo", "-n", str(ctl), "poweroff"], check=True)
                else:
                    subprocess.run(["sudo", "systemctl", "poweroff"], check=True)
            elif cmd.startswith("switch_"):
                target = cmd.split("_", 1)[1]
                if target not in ("jax", "omega7"):
                    print(f"[skull] Refused invalid personality target: {target!r}")
                    return
                if ctl.exists():
                    subprocess.run(["sudo", "-n", str(ctl), "switch-personality", target], check=True)
                else:
                    # Update SKULL_NAME in user-owned files cleanly without running repo scripts as root.
                    config.set_env_vars({"SKULL_NAME": target}, create=True)
                    active_svc = _get_active_service()
                    subprocess.run(["sudo", "systemctl", "restart", active_svc], check=True)
        except Exception as e:
            print(f"[skull] System command error: {e}")



_speech_activation_active = False
_speech_active_lock = threading.Lock()


def set_speech_active(active: bool) -> None:
    global _speech_activation_active
    with _speech_active_lock:
        _speech_activation_active = bool(active)


# Identification needs at least 0.5 s of voiced speech (speaker_id._MIN_VOICED_SECS).
# A barged-in command rarely has it: the summons eats the front of the utterance, so
# "Servitor, stand down" reaches the recogniser as a fragment. Rather than let the
# owner become "Unknown voice" mid-conversation, reuse who was just identified.
# speaker_id keeps its own, longer window on disk; this is the second net, in memory.
SPEAKER_CARRY_SECS = 90.0
_last_identified: tuple[str, float] | None = None

# A barged-in command is recorded while the reply is still playing out, so the front
# of the capture is whatever the echo canceller could not subtract of the skull's own
# voice. Whisper copes — it has the whole utterance to work with — but the recogniser
# averages over every frame it is given, and that residue dragged a clean 2.6 s of the
# owner's voice down to an LLR of 0.69 against a 0.94 threshold. Drop the contaminated
# head before scoring, and only for scoring: transcription still sees the full audio.
# Held as a timestamp rather than a flag: an interruption does not always lead to a
# recorded command (a yes/no answer, a turn the model drives), and a flag left standing
# would trim the front off some later, innocent capture. Recording follows a barge-in
# within a few seconds, so anything older than this was a barge-in that went nowhere.
_BARGE_IN_TRIM_SECS = 0.3
_BARGE_IN_RECENT_SECS = 30.0
_barge_in_at = 0.0


def _carry_speaker_forward(
    speaker_name: str | None,
    *,
    rejected: bool = False,
    refresh: bool = True,
) -> str | None:
    """Reuse the last identified speaker when this turn was too short/ambiguous to judge.

    Respects a decisive rejection (`rejected=True`): clears `_last_identified` and
    returns None so a stranger speaking within 90s is never attributed to the
    previous speaker. Passing `refresh=False` returns an already-carried name
    without artificially extending `_last_identified`'s timestamp.
    """
    global _last_identified
    if rejected:
        _last_identified = None
        return None
    now = time.time()
    if speaker_name:
        if refresh:
            _last_identified = (speaker_name, now)
        return speaker_name
    if _last_identified is not None:
        name, when = _last_identified
        if now - when <= SPEAKER_CARRY_SECS:
            print(f"[skull] Too little speech to identify — carrying {name} forward "
                  f"({now - when:.0f}s since last positive match).")
            return name
    return None


def forget_carried_speaker(name: str) -> None:
    """Clear the in-memory carried speaker if it matches `name` (called on identity purge)."""
    global _last_identified
    if _last_identified and name and _last_identified[0].lower() == name.lower():
        _last_identified = None


def clear_carried_speaker() -> None:
    """Drop the in-memory carried speaker unconditionally (e.g. on ToF departure)."""
    global _last_identified
    _last_identified = None


def _on_tof_departure() -> None:
    """Clear both RAM and speaker_id continuity layers when the desk empties."""
    clear_carried_speaker()
    try:
        from core import speaker_id
        speaker_id.clear_continuity()
    except Exception as e:
        print(f"[skull] Could not clear speaker_id continuity on departure: {e}")


def is_speech_active() -> bool:
    with _speech_active_lock:
        return _speech_activation_active


def _speak_bambu_notification(event_type: str, text: str) -> None:
    """Announce a Bambu 3D printer event; the main loop speaks it between turns.

    A finish or a fault is also held as a notice, lit on the right eye, until it is
    acknowledged or announced to someone the rangefinder can see (core/notices.py).
    """
    print(f"[skull] Bambu notification ({event_type}): {text}")
    kind = {"finish": notices.PRINT_DONE, "error": notices.PRINT_ERROR}.get(event_type)
    then = None
    if kind:
        notices.add(kind, text)
        then = lambda: notices.delivered(kind)  # noqa: E731
    announcements.announce(text, priority=announcements.NOTICE, source=f"printer {event_type}",
                           ping="wake_ping", then=then)


def _stop_printer_repeats() -> None:
    """A printer notice was dealt with: its spoken repeats are no longer needed."""
    monitor = bambu_ctrl.get_monitor()
    if monitor is not None:
        monitor.cancel_repeater()


def _piper_cached(text: str) -> bytes:
    """Synthesize `text` with local Piper, caching the WAV to disk so non-ElevenLabs
    boots still preload canned phrases into RAM without live synth inside _speech_lock."""
    key = f"piper:{config.SKULL_NAME}:{config.PIPER_MODEL_PATH}:{text}".encode("utf-8")
    path = _VOICE_CACHE_DIR / f"piper_{hashlib.sha1(key).hexdigest()[:16]}.wav"
    if path.exists():
        cached = path.read_bytes()
        if cached[:4] == b"RIFF" and len(cached) > 44:
            return cached
    wav = tts.synthesize_piper(text)
    try:
        config.atomic_write(path, wav)
    except Exception as e:
        print(f"[skull] Piper voice cache write error: {e}")
    return wav


def _preload_phrases(show_progress: bool = False) -> None:
    global _wake_wavs, _cogitation_wavs, _search_wavs, _ack_wavs, _silence_wavs, _barge_wavs
    key = (getattr(config, "ELEVENLABS_API_KEY", "") or "").strip()
    use_eleven = bool(key)
    if not use_eleven:
        print("[skull] ElevenLabs API key not set — preloading canned phrases with local Piper TTS.")

    wake, cog, search, ack, silence, barge = [], [], [], [], [], []
    lists_and_targets = [
        (config.WAKE_PHRASES, wake),
        (config.COGITATION_PHRASES, cog),
        (config.SEARCH_PHRASES, search),
        (config.ACK_PHRASES, ack),
        (config.SILENCE_PHRASES, silence),
        (_barge_phrases(), barge),
    ]

    total_phrases = sum(len(phrases) for phrases, _ in lists_and_targets)
    done_count = 0
    used_piper_fallback = not use_eleven

    if show_progress:
        display.start_update_progress()
        display.set_update_progress(0.0, "REBUILDING 0%")

    try:
        for phrases, target_list in lists_and_targets:
            for phrase in phrases:
                wav = None
                if use_eleven:
                    try:
                        wav = _eleven_cached(phrase)
                    except Exception as e:
                        print(f"[skull] ElevenLabs phrase preloading halted ({e}) — finishing preload with local Piper TTS.")
                        use_eleven = False
                        used_piper_fallback = True
                if wav is None:
                    try:
                        wav = _piper_cached(phrase)
                    except Exception as e:
                        print(f"[skull] Piper phrase preloading failed ({e}) — leaving remaining phrases uncached.")
                        _wake_wavs = wake
                        _cogitation_wavs = cog
                        _search_wavs = search
                        _ack_wavs = ack
                        _silence_wavs = silence
                        _barge_wavs = barge
                        return
                target_list.append(wav)
                done_count += 1
                if show_progress and total_phrases > 0:
                    pct = (done_count / total_phrases) * 100.0
                    display.set_update_progress(pct, f"REBUILDING {int(pct)}%")

        # Replace atomically so the main thread always sees a complete list
        _wake_wavs = wake
        _cogitation_wavs = cog
        _search_wavs = search
        _ack_wavs = ack
        _silence_wavs = silence
        _barge_wavs = barge
        backend_label = "piper voice" if used_piper_fallback else "elevenlabs voice"
        print(f"[skull] Phrases preloaded ({done_count}/{total_phrases} {backend_label}, cached)")
        if show_progress:
            display.set_update_progress(100.0, "REBUILT")
            time.sleep(1.5)
    finally:
        if show_progress:
            display.stop_update_progress()


def _announce_search(tool_names) -> None:
    """Non-blocking spoken 'stand by' before a slow tool call. Called from brain.respond().

    Runs on a daemon thread so execute_tool() begins immediately in parallel instead
    of stalling behind 1.5-2.5 s of filler audio, cancels any pending delayed ack so
    both fillers never play back-to-back, and skips if an ack just played or the
    reply itself has already begun streaming.
    """
    if _turn_reply_started.is_set():
        return
    if _active_ack_cancel is not None:
        _active_ack_cancel.set()
    if time.monotonic() - _ack_started_at < 1.5:
        print(f"[skull] Slow tool starting ({', '.join(tool_names)}) — skipping duplicate search filler.")
        return
    print(f"[skull] Slow tool starting ({', '.join(tool_names)}) — announcing.")
    wav = random.choice(_search_wavs) if _search_wavs else None

    def _play_search() -> None:
        if _turn_reply_started.is_set():
            return
        with _speech_lock:
            if _turn_reply_started.is_set():
                return
            try:
                clip = wav if wav is not None else tts.synthesize(random.choice(config.SEARCH_PHRASES))
                if _turn_reply_started.is_set():
                    return
                audio.play_wav_bytes(clip, output_device=config.VOICE_OUTPUT_DEVICE)
            except Exception as e:
                print(f"[skull] Search announcement error: {e}")

    threading.Thread(target=_play_search, daemon=True, name="search-announce").start()


# Measured fast-path time from "Consulting the Machine God..." to the first
# streamed ElevenLabs PCM packet is ~1.0-1.5s (Claude ~0.6-0.8s + ElevenLabs
# ~0.45s), while a cached ack filler averages 2.16s and holds _speech_lock.
# Waiting 2.0s lets normal replies skip the filler completely and start talking
# right away, while genuinely slow turns (cold cache, heavy tools) still get
# verbal confirmation.
_ACK_DELAY_SECS = 2.0


def _acknowledge(cancel: threading.Event | None = None) -> None:
    """Speak a confirmation if the reply hasn't already begun within _ACK_DELAY_SECS.

    Waiting briefly lets fast replies skip the filler altogether instead of imposing
    a 1.2-2.0 s floor, and re-checking `cancel` inside `_speech_lock` guarantees an
    acknowledgement can never wedge itself between sentence 1 and sentence 2 of a
    streamed reply.
    """
    global _ack_started_at
    if cancel is not None and cancel.wait(timeout=_ACK_DELAY_SECS):
        return
    with _speech_lock:
        if cancel is not None and cancel.is_set():
            return
        try:
            wav = random.choice(_ack_wavs) if _ack_wavs else tts.synthesize(random.choice(config.ACK_PHRASES))
            if cancel is not None and cancel.is_set():
                return
            _ack_started_at = time.monotonic()
            audio.play_wav_bytes(wav, output_device=config.VOICE_OUTPUT_DEVICE)
        except Exception as e:
            print(f"[skull] Acknowledgement error: {e}")


def _acknowledge_silence(max_rms: float | None = None) -> None:
    """Speak a brief 'I'm waiting' line when the wake word fired but no speech followed.

    Replaces the old silent `continue`, and short-circuits the brain entirely so a
    silent recording can't be turned into an unprompted lore monologue.

    `max_rms` is the recording's peak level, when known. A wake followed by near-total
    silence was a false trigger on ambient noise rather than a summons, and speaking
    into an empty room is the most visible symptom of one, so those stay silent.
    """
    if max_rms is not None and max_rms < config.SILENCE_THRESHOLD * config.FALSE_WAKE_RMS_RATIO:
        print(f"[skull] Peak RMS {max_rms:.1f} far below threshold "
              f"{config.SILENCE_THRESHOLD} — treating as a false wake, staying silent.")
        return
    with _speech_lock:
        try:
            wav = random.choice(_silence_wavs) if _silence_wavs else tts.synthesize(random.choice(config.SILENCE_PHRASES))
            audio.play_wav_bytes(wav, output_device=config.VOICE_OUTPUT_DEVICE)
        except Exception as e:
            print(f"[skull] Silence acknowledgement error: {e}")


_stt_billing_warned_at = 0.0
_STT_BILLING_REPEAT_SECS = 600


def _explain_stt_failure(error: Exception) -> None:
    """Say why a command couldn't be understood instead of only beeping.

    An exhausted speech-to-text account fails every command until someone tops it up,
    so that case is named outright (at most every ten minutes; a beep in between)."""
    global _stt_billing_warned_at
    text = str(error).lower()
    billing = "insufficient_quota" in text or "credit" in text or "billing" in text
    if billing and time.monotonic() - _stt_billing_warned_at < _STT_BILLING_REPEAT_SECS:
        sfx.play("negative", config.VOICE_OUTPUT_DEVICE)
        return
    if billing:
        _stt_billing_warned_at = time.monotonic()
        line = ("I cannot understand speech right now: my speech-to-text account has run out of "
                "credits. It needs topping up.")
    else:
        line = "I couldn't make that out. My speech-to-text service didn't answer. Please try again."
    with _speech_lock:
        try:
            audio.play_wav_bytes(tts.synthesize(line), output_device=config.VOICE_OUTPUT_DEVICE)
        except Exception as e:
            print(f"[skull] Could not explain the transcription failure: {e}")
            sfx.play("negative", config.VOICE_OUTPUT_DEVICE)


def _cogitation_loop(cancel: threading.Event) -> None:
    """Play periodic thinking phrases while brain.respond() is running."""
    if cancel.wait(timeout=8.0):
        return
    indices = list(range(len(_cogitation_wavs)))
    random.shuffle(indices)
    i = 0
    while not cancel.is_set() and _cogitation_wavs:
        if getattr(config, "COGITATION_SUSPENDED", False):
            cancel.wait(timeout=0.5)
            continue
        wav = _cogitation_wavs[indices[i % len(indices)]]
        try:
            with _speech_lock:
                # The reply may have started streaming while we waited for the lock.
                if cancel.is_set():
                    break
                audio.play_wav_bytes(wav, output_device=config.VOICE_OUTPUT_DEVICE)
        except Exception:
            pass
        i += 1
        cancel.wait(timeout=12.0)


def _get_boot_phrase() -> str:
    return config.PERSONALITY.get("boot_phrase", f"{config.SKULL_NAME} online.")


def _load_or_record_boot_wav() -> bytes:
    """Boot line in the ElevenLabs voice, served from the shared voice cache."""
    phrase = _get_boot_phrase()
    try:
        return _eleven_cached(phrase)
    except Exception as e:
        print(f"[skull] ElevenLabs boot phrase unavailable ({e}), using local Piper TTS...")
        return tts.synthesize(phrase)


# One spoken sequence (a reply, an observation, a reminder) at a time: a second
# caller waits for the whole sequence to finish, as it did when _speech_lock was
# held throughout. The barge-in listener shares one wake-word model, so two
# sequences must never listen at once.
_speak_seq_lock = threading.RLock()


def _wait_for_barge_in(cancel, threshold, suppress_raw=None) -> bool:
    """Listen for barge-in, passing `suppress_raw` when supported so suppressed
    raw-mic hits keep listening instead of exiting the barge-in thread."""
    if suppress_raw is None:
        return bool(wake_word.wait_for_wake_word(cancel=cancel, threshold=threshold))
    try:
        return bool(wake_word.wait_for_wake_word(
            cancel=cancel,
            threshold=threshold,
            suppress_raw=suppress_raw,
        ))
    except TypeError:
        # Backwards-compatible fallback for test doubles without suppress_raw.
        while not cancel.is_set():
            if not wake_word.wait_for_wake_word(cancel=cancel, threshold=threshold):
                return False
            if not suppress_raw.is_set():
                return True
            print("[skull] Ignoring a wake word heard while speaking the wake word.")
        return False


def _speak_clips(clips, on_wake, suppress_barge_in=None, on_interrupt=None) -> bool:
    """Play a sequence of WAV clips while listening for the wake word so the user
    can barge in. `clips` is any iterable; it may block between items while the
    next clip is still being synthesized.

    One barge-in listener and one eye/display driver serve the whole sequence.
    _speech_lock is held only while a clip is actually playing, so speech from
    other threads (the "stand by" before a slow tool) slots into the gaps instead
    of deadlocking against a reply that is waiting for its next sentence.

    Returns True if the wake word interrupted playback — the caller should set
    skip_wake_word so the next loop records the new command immediately. When not
    interrupted, the eyes are turned off and the display returned to idle here
    (only if something was played).
    """
    # The first clip is awaited BEFORE the sequence lock is taken. A streamed reply
    # starts its player thread the moment the streamer is built and then waits for
    # the model's first sentence; holding the lock across that wait deadlocked any
    # tool that speaks from inside the same turn. "Play a holy hymn" did exactly
    # that: streaming is disabled for hymn requests, so the streamer was never fed
    # and held the lock for the whole turn, while the hymn tool waited for the lock
    # the streamer would only release once the turn ended. The main thread stopped
    # beating and the watchdog restarted the service 190s later.
    #
    # _speech_lock was already changed for this reason (see the note above); this is
    # the same hazard one lock further out.
    clip_source = iter(clips)
    try:
        first_clip = next(clip_source)
    except StopIteration:
        return False
    if first_clip is None:
        return False

    with _speak_seq_lock:
        _stop_play = threading.Event()
        _interrupted = threading.Event()
        _cancel_listener = threading.Event()

        def _interrupt_listener():
            if _wait_for_barge_in(
                _AnyEvent(_cancel_listener, _shutdown_event),
                config.WAKE_WORD_THRESHOLD_BARGE_IN,
                suppress_raw=suppress_barge_in,
            ):
                print("[skull] Interrupted — new command incoming.")
                _stop_play.set()
                _interrupted.set()
                if on_interrupt:
                    try:
                        on_interrupt()
                    except Exception:
                        pass
                if on_wake:
                    on_wake()

        def _drive_visuals(amp: float) -> None:
            eyes.set_amplitude(amp)
            display.set_amplitude(amp)

        amp_ref = [None]
        play_done = threading.Event()

        def receive_amp(fn):
            amp_ref[0] = fn

        def eye_loop():
            time.sleep(0.05)
            while not play_done.is_set():
                amp = amp_ref[0]() if amp_ref[0] else 0.0
                _drive_visuals(amp)
                time.sleep(0.025)

        int_thread = None
        eye_thread = None
        played = False
        try:
            for wav_bytes in itertools.chain((first_clip,), clip_source):
                if wav_bytes is None or _interrupted.is_set() or _shutdown_event.is_set():
                    break
                if int_thread is None:
                    # Listen from the first clip on (not while a reply is still being
                    # thought about), and keep listening through the gaps between clips.
                    int_thread = threading.Thread(target=_interrupt_listener, daemon=True)
                    int_thread.start()
                played = True
                watchdog.beat()
                with _speech_lock:
                    if _interrupted.is_set():
                        break
                    # Route to the same output the main reply path uses: cast to the
                    # Google Home when configured, otherwise the local speaker. Either
                    # way the eyes/display track amplitude and stop_event provides barge-in.
                    if cast_audio.is_configured():
                        cast_audio.play(wav_bytes, amplitude_fn_setter=lambda fn: _drive_visuals(fn()),
                                        stop_event=_stop_play)
                        continue
                    if eye_thread is None:
                        eye_thread = threading.Thread(target=eye_loop, daemon=True)
                        eye_thread.start()
                    try:
                        audio.play_wav_bytes(
                            wav_bytes,
                            amplitude_cb=receive_amp,
                            stop_event=_AnyEvent(_stop_play, _shutdown_event),
                            output_device=config.VOICE_OUTPUT_DEVICE,
                        )
                    finally:
                        amp_ref[0] = None
        finally:
            play_done.set()
            if eye_thread is not None:
                eye_thread.join(timeout=1.0)

        # Retire the listener BEFORE reading _interrupted. Checking first left a
        # window where a wake word landing just after playback ended would print
        # "Interrupted", light the eyes via on_wake() and then be dropped here —
        # the caller saw False, never set skip_wake_word, and the summons was lost.
        # wait_for_wake_word polls cancel every 0.1s, so the join settles at once.
        if int_thread is not None:
            _cancel_listener.set()
            int_thread.join(timeout=1.0)
        if _interrupted.is_set():
            global _barge_in_at
            _barge_in_at = time.time()
            # on_wake() has already flashed the eyes for the next command.
            return True
        if played:
            eyes.off()
            display.idle()
        return False


def _speak_interruptible(wav_bytes: bytes, on_wake, suppress_barge_in=None) -> bool:
    """Play one clip with barge-in; see _speak_clips."""
    return _speak_clips([wav_bytes], on_wake, suppress_barge_in=suppress_barge_in)


def _speak_pcm_stream(pcm_chunks, on_wake, suppress_barge_in=None, on_first_chunk=None, on_interrupt=None) -> bool:
    """Play a live stream of `(sample_rate, pcm_int16_bytes)` chunks through one persistent
    OutputStream with barge-in and synchronized eye/display amplitude tracking.

    Awaits the first chunk BEFORE taking `_speak_seq_lock` (exact same deadlock-free
    discipline as `_speak_clips` so a reply that never streams never blocks a speaking tool).
    """
    chunk_source = iter(pcm_chunks)
    first_chunk = None
    for item in chunk_source:
        if item is None:
            return False
        if item[1]:
            first_chunk = item
            break
    if first_chunk is None:
        return False

    if on_first_chunk is not None:
        try:
            on_first_chunk()
        except Exception as e:
            print(f"[skull] on_first_chunk callback error: {e}")

    with _speak_seq_lock:
        _stop_play = threading.Event()
        _interrupted = threading.Event()
        _cancel_listener = threading.Event()

        def _interrupt_listener():
            if _wait_for_barge_in(
                _AnyEvent(_cancel_listener, _shutdown_event),
                config.WAKE_WORD_THRESHOLD_BARGE_IN,
                suppress_raw=suppress_barge_in,
            ):
                print("[skull] Interrupted — new command incoming.")
                _stop_play.set()
                _interrupted.set()
                if on_interrupt:
                    try:
                        on_interrupt()
                    except Exception:
                        pass
                if on_wake:
                    on_wake()

        def _drive_visuals(amp: float) -> None:
            eyes.set_amplitude(amp)
            display.set_amplitude(amp)

        amp_ref = [None]
        play_done = threading.Event()

        def receive_amp(fn):
            amp_ref[0] = fn

        def eye_loop():
            time.sleep(0.05)
            while not play_done.is_set():
                amp = amp_ref[0]() if amp_ref[0] else 0.0
                _drive_visuals(amp)
                time.sleep(0.025)

        def _bounded_chunks():
            yield first_chunk
            for item in chunk_source:
                if item is None or _interrupted.is_set() or _shutdown_event.is_set():
                    return
                if item[1]:
                    yield item

        int_thread = threading.Thread(target=_interrupt_listener, daemon=True)
        int_thread.start()
        eye_thread = threading.Thread(target=eye_loop, daemon=True)
        eye_thread.start()
        played = False
        try:
            with _speech_lock:
                if not _interrupted.is_set() and not _shutdown_event.is_set():
                    watchdog.beat()
                    played = bool(
                        audio.play_pcm_stream(
                            _bounded_chunks(),
                            amplitude_cb=receive_amp,
                            stop_event=_AnyEvent(_stop_play, _shutdown_event),
                            output_device=config.VOICE_OUTPUT_DEVICE,
                        )
                    )
        finally:
            amp_ref[0] = None
            play_done.set()
            eye_thread.join(timeout=1.0)

        _cancel_listener.set()
        int_thread.join(timeout=1.0)
        if _interrupted.is_set():
            global _barge_in_at
            _barge_in_at = time.time()
            return True
        if played:
            eyes.off()
            display.idle()
        return False


_SEG_END = object()
_GUARD_MARK = object()
_WAKE_GUARD_TAIL_SECS = 2.5


class _ReplyStreamer:
    """Speaks a reply live while the model is still writing it.

    feed() takes text deltas on the model's thread and cuts them into speakable
    clauses/sentences (SentenceCutter with low-latency first-chunk splitting).
    On local speaker playback, a synth thread streams PCM chunks via
    `tts.synthesize_stream()` straight into a single persistent OutputStream
    (`_speak_pcm_stream`) so audio begins on the first arriving PCM packet with
    zero inter-sentence PortAudio open/close gaps. When casting to Google Home,
    falls back cleanly to whole-sentence WAV clips via `_speak_clips`.

    Before a mid-turn tool executes, `pause_for_tools()` drains the active speech
    segment so `_audio_play_lock`, `_speech_lock`, and `_speak_seq_lock` are
    completely released before tools that speak or play SFX (`register_face`,
    `register_voice`, `play_ambient_hymn`, `sfx.play`) run.
    """

    def __init__(self, on_wake, on_first_clip=None):
        self._on_wake = on_wake
        self._on_first_clip = on_first_clip
        self._cutter = speech_stream.SentenceCutter(
            min_chars=25, first_min_chars=12, first_clause_chars=45
        )
        self._use_pcm_stream = not cast_audio.is_configured()
        self._sentences: queue.Queue = queue.Queue()
        self._clips: queue.Queue = queue.Queue()
        self._pcm_chunks: queue.Queue = queue.Queue(maxsize=64)
        self._stop_synth = threading.Event()
        self.interrupted_event = threading.Event()
        self._done = threading.Event()
        self._seg_lock = threading.Lock()
        self._seg_seq = 0
        self._seg_events: dict[int, threading.Event] = {}
        self._has_unflushed = False
        self._ended = False
        self._abort = False
        self.interrupted = False  # the wake word cut playback short
        self.spoke = False        # at least one chunk/clip was played
        # Scoped to sentences that actually say the wake word (+ a short tail);
        # mutes raw-mic self-triggers while keeping echo_cancel.source live.
        self._wake_guard = threading.Event()
        self._guard_lock = threading.Lock()
        self._guard_seq = 0
        threading.Thread(target=self._synth_loop, daemon=True).start()
        threading.Thread(target=self._play_loop, daemon=True).start()

    def _set_wake_guard(self, active: bool) -> None:
        with self._guard_lock:
            if active:
                self._guard_seq += 1
                self._wake_guard.set()
                return
            seq = self._guard_seq

        def _clear_if_current():
            with self._guard_lock:
                if self._guard_seq == seq:
                    self._wake_guard.clear()

        if _WAKE_GUARD_TAIL_SECS <= 0:
            _clear_if_current()
        else:
            t = threading.Timer(_WAKE_GUARD_TAIL_SECS, _clear_if_current)
            t.daemon = True
            t.start()

    def feed(self, delta: str) -> None:
        """Called by brain.respond() with each text delta from the model."""
        if not delta:
            return
        with self._seg_lock:
            self._has_unflushed = True
            sentences = self._cutter.feed(delta)
        for sentence in sentences:
            self._sentences.put(sentence)

    def _on_barge_interrupt(self) -> None:
        """Called the instant barge-in fires, before wake_ping finishes, so
        llm.run_conversation() and TTS synthesis abort immediately."""
        self.interrupted = True
        self.interrupted_event.set()
        self._stop_synth.set()
        self._release_all_segs()

    def flush_text(self) -> None:
        """Non-blocking flush of buffered pre-tool text before a non-audio tool runs.

        Lets the final pre-tool sentence play immediately while the tool executes
        in parallel, and prevents Round 1 + Round 2 text from concatenating without
        whitespace across tool boundaries.
        """
        with self._seg_lock:
            if not self._has_unflushed or self._ended or self._abort or self.interrupted or self._done.is_set():
                return
            tail = self._cutter.flush()
            self._cutter._emitted_any = False
            self._has_unflushed = False
        for sentence in tail:
            self._sentences.put(sentence)

    def pause_for_tools(self, timeout: float = 30.0) -> None:
        """Flush any text streamed before a tool call and wait until audio locks are released."""
        with self._seg_lock:
            if not self._has_unflushed or self._ended or self._abort or self.interrupted or self._done.is_set():
                return
            tail = self._cutter.flush()
            self._cutter._emitted_any = False
            self._has_unflushed = False
            self._seg_seq += 1
            seg_id = self._seg_seq
            ev = threading.Event()
            self._seg_events[seg_id] = ev
        for sentence in tail:
            self._sentences.put(sentence)
        self._sentences.put((_SEG_END, seg_id))
        deadline = time.monotonic() + max(0.1, float(timeout))
        while not ev.wait(timeout=0.1):
            watchdog.beat()
            if self._done.is_set() or self._abort or self.interrupted or time.monotonic() >= deadline:
                break

    def _release_seg(self, seg_id: int) -> None:
        with self._seg_lock:
            ev = self._seg_events.pop(seg_id, None)
        if ev is not None:
            ev.set()

    def _release_all_segs(self) -> None:
        with self._seg_lock:
            events = list(self._seg_events.values())
            self._seg_events.clear()
        for ev in events:
            ev.set()

    def end_of_text(self) -> None:
        """The model has finished: speak what remains, then wrap up. Idempotent."""
        with self._seg_lock:
            if self._ended:
                return
            self._ended = True
            self._has_unflushed = False
            tail = self._cutter.flush()
        for sentence in tail:
            self._sentences.put(sentence)
        self._sentences.put(None)

    def cancel(self) -> None:
        """Drop anything not yet synthesized (the turn failed)."""
        self._abort = True
        self._stop_synth.set()
        self._release_all_segs()
        self.end_of_text()

    def wait(self, timeout: float = 600.0) -> bool:
        """Block until playback has finished (or was interrupted); returns interrupted."""
        self._done.wait(timeout)
        return self.interrupted

    def _put_pcm(self, item) -> bool:
        while not (self._abort or self.interrupted or self._stop_synth.is_set()):
            try:
                self._pcm_chunks.put(item, timeout=0.1)
                return True
            except queue.Full:
                continue
        return False

    def _put_pcm_sentinel(self, sentinel) -> None:
        while not self._done.is_set():
            try:
                self._pcm_chunks.put(sentinel, timeout=0.1)
                return
            except queue.Full:
                if self._abort or self.interrupted or self._stop_synth.is_set():
                    # Aborting: drop oldest unread items to make room so the reader
                    # always receives the terminal sentinel instead of hanging forever.
                    try:
                        self._pcm_chunks.get_nowait()
                    except queue.Empty:
                        pass
                # Normal operation: never drop audio or _SEG_END; wait for the reader to drain.

    def _synth_loop(self) -> None:
        try:
            while True:
                item = self._sentences.get()
                if item is None:
                    break
                if isinstance(item, tuple) and len(item) == 2 and item[0] is _SEG_END:
                    if self._use_pcm_stream:
                        self._put_pcm_sentinel(item)
                    else:
                        self._clips.put(item)
                    continue
                sentence = item
                if self._abort or self.interrupted or self._stop_synth.is_set() or not tts.has_speech(sentence):
                    continue
                has_wake = wake_word.text_contains_wake_word(sentence)
                if has_wake:
                    print("[skull] Sentence says the wake word; muting raw-mic barge-in briefly (AEC remains active).")
                    if self._use_pcm_stream:
                        self._put_pcm((_GUARD_MARK, True))
                    else:
                        self._clips.put((_GUARD_MARK, True))
                if self._use_pcm_stream:
                    try:
                        with contextlib.closing(tts.synthesize_stream(sentence)) as gen:
                            for chunk in gen:
                                if self._abort or self.interrupted or self._stop_synth.is_set():
                                    break
                                if chunk and chunk[1]:
                                    if not self._put_pcm(chunk):
                                        break
                    except Exception as e:
                        print(f"[skull] TTS stream error on sentence: {e}")
                    finally:
                        if has_wake and not (self._abort or self.interrupted or self._stop_synth.is_set()):
                            self._put_pcm((_GUARD_MARK, False))
                else:
                    try:
                        self._clips.put(tts.synthesize(sentence))
                    except Exception as e:
                        print(f"[skull] TTS error on streamed sentence: {e}")
                    finally:
                        if has_wake and not (self._abort or self.interrupted or self._stop_synth.is_set()):
                            self._clips.put((_GUARD_MARK, False))
        finally:
            if self._use_pcm_stream:
                self._put_pcm_sentinel(None)
            else:
                self._clips.put(None)

    def _mark_first_spoken(self) -> None:
        if not self.spoke:
            self.spoke = True
            eyes.on()
            if self._on_first_clip:
                self._on_first_clip()

    def _play_loop(self) -> None:
        try:
            eof = [False]
            while not eof[0] and not self.interrupted and not self._abort:
                ended_seg: list[int | None] = [None]
                seg_closed = threading.Event()
                if self._use_pcm_stream:
                    def _pcm_seg_iter(closed=seg_closed, seg_out=ended_seg):
                        while not closed.is_set():
                            try:
                                item = self._pcm_chunks.get(timeout=0.1)
                            except queue.Empty:
                                continue
                            if item is None:
                                eof[0] = True
                                return
                            if isinstance(item, tuple) and len(item) == 2 and item[0] is _GUARD_MARK:
                                self._set_wake_guard(bool(item[1]))
                                continue
                            if isinstance(item, tuple) and len(item) == 2 and item[0] is _SEG_END:
                                seg_out[0] = item[1]
                                return
                            yield item

                    try:
                        interrupted = _speak_pcm_stream(
                            _pcm_seg_iter(),
                            self._on_wake,
                            suppress_barge_in=self._wake_guard,
                            on_first_chunk=self._mark_first_spoken,
                            on_interrupt=self._on_barge_interrupt,
                        )
                    finally:
                        seg_closed.set()
                else:
                    def _clip_seg_iter(closed=seg_closed, seg_out=ended_seg):
                        while not closed.is_set():
                            try:
                                item = self._clips.get(timeout=0.1)
                            except queue.Empty:
                                continue
                            if item is None:
                                eof[0] = True
                                return
                            if isinstance(item, tuple) and len(item) == 2 and item[0] is _GUARD_MARK:
                                self._set_wake_guard(bool(item[1]))
                                continue
                            if isinstance(item, tuple) and len(item) == 2 and item[0] is _SEG_END:
                                seg_out[0] = item[1]
                                return
                            self._mark_first_spoken()
                            yield item

                    try:
                        interrupted = _speak_clips(
                            _clip_seg_iter(),
                            self._on_wake,
                            suppress_barge_in=self._wake_guard,
                            on_interrupt=self._on_barge_interrupt,
                        )
                    finally:
                        seg_closed.set()
                if ended_seg[0] is not None:
                    self._release_seg(ended_seg[0])
                if interrupted:
                    self.interrupted = True
                    break
                # Only continue to a subsequent segment when the current segment
                # cleanly drained on _SEG_END; any early exit ends the streamer so
                # two readers can never compete for the same queue.
                if ended_seg[0] is None:
                    break
        except Exception as e:
            print(f"[skull] Streamed playback error: {e}")
        finally:
            self._stop_synth.set()
            self._wake_guard.clear()
            self._release_all_segs()
            self._done.set()


def _spotify_poller_loop():
    """Keep the eye's music indicator in sync with Spotify. Each check is a web API
    call, so poll quickly only while music is playing: 5 s when playing, 30 s when
    not, 5 min during sleep hours with nothing playing (was every 4 s, all night)."""
    while not _shutdown_event.is_set():
        playing = False
        try:
            if spotify_ctrl.is_configured():
                playing = spotify_ctrl.is_playing()
                display.set_music_playing(playing)
        except Exception as e:
            print(f"[main] Spotify status check failed: {e}")
        if playing:
            _shutdown_event.wait(5.0)
        elif quiet.is_in_sleep_hours():
            _shutdown_event.wait(300.0)
        else:
            _shutdown_event.wait(30.0)


# Destructive / privileged actions (update, reboot, shutdown, personality switch,
# printer/cast/honorific changes, identity purge, and biometric overwrite/owner enrollment)
# require reading aloud a 4-digit physical-presence code shown on the eye screen — keeping
# the eye code as root of trust so a replay attack or guest voice cannot run them.
_MAINT_LABELS = {
    "update": "a system update",
    "reboot": "a full reboot",
    "shutdown": "a full shutdown",
    "purge": "an identity purge",
    "overwrite_voice": "overwriting the voice profile",
    "overwrite_face": "overwriting the face profile",
    "switch_personality": "switching personality",
    "set_honorific": "changing the owner honorific",
    "set_cast_target": "changing the cast target",
    "connect_bambu_printer": "pairing the 3D printer",
}
_EYE_CODE_ACTIONS = frozenset({
    "purge", "overwrite_voice", "overwrite_face",
    "update", "reboot", "shutdown",
    "switch_personality", "set_honorific", "set_cast_target", "connect_bambu_printer",
})
_MAINT_CONFIRM_SECS = 30.0
_EYE_CODE_CONFIRM_SECS = 60.0


def _arm_eye_code_if_needed(action: str) -> None:
    """Display a fresh 4-digit confirmation code on the physical eye for biometric actions."""
    if action not in _EYE_CODE_ACTIONS:
        return
    try:
        from core import web
        display.show_access_code(
            web.issue_confirm_code(),
            _EYE_CODE_CONFIRM_SECS,
            header="CONFIRM ACTION",
            footer="READ CODE ALOUD",
        )
    except Exception as e:
        print(f"[skull] Eye confirmation code display error: {e}")


def _maintenance_prompt(action: str, arg: str | None = None) -> str:
    label = _MAINT_LABELS[action]
    if action == "purge":
        if config.PERSONALITY.get("eye_animation") == "dog":
            return (f"Do you really want me to forget {arg} completely, face, voice and memories? "
                    "Read the four digit code on my eye screen to confirm, or say cancel!")
        return (f"Confirm the purge of all visage, vox and memory records for {arg}? "
                "This cannot be undone. Speak the four digit code shown on my ocular to proceed, or say cancel.")
    if action == "overwrite_voice":
        if config.PERSONALITY.get("eye_animation") == "dog":
            return (f"I already have a voice saved for {arg}! "
                    "Read the four digit code on my eye screen to replace it, or say cancel.")
        return (f"A vox profile for {arg} already exists in the archives. "
                "Speak the four digit code shown on my ocular to overwrite it, or say cancel.")
    if action == "overwrite_face":
        if config.PERSONALITY.get("eye_animation") == "dog":
            return (f"I already remember {arg}'s face! "
                    "Read the four digit code on my eye screen to replace it, or say cancel.")
        return (f"A visage profile for {arg} already exists in the archives. "
                "Speak the four digit code shown on my ocular to overwrite it, or say cancel.")
    if action in _EYE_CODE_ACTIONS:
        if config.PERSONALITY.get("eye_animation") == "dog":
            return f"Do you really want {label}? Read the four digit code on my eye screen to confirm, or say cancel!"
        return f"Master, confirm {label}. Speak the four digit code shown on my ocular to proceed, or say cancel."
    if config.PERSONALITY.get("eye_animation") == "dog":
        return f"Do you really want {label}? Say yes if you're sure!"
    return f"Master, confirm {label} of this unit? Speak yes to proceed."


def _run_voice_enrollment(name: str, on_wake) -> str:
    from core import speaker_id
    eyes.on()
    intro = (
        f"Okay, let's learn {name}'s voice! Answer {speaker_id.VOICE_ENROLLMENT_PROMPT_COUNT} quick questions in full sentences."
        if _is_dog()
        else f"Voice imprint protocol for {name}. Answer {speaker_id.VOICE_ENROLLMENT_PROMPT_COUNT} inquiries in full sentences."
    )
    _speak_interruptible(tts.synthesize(intro), on_wake)
    result = speaker_id.register_voice(name)
    print(f"[skull] {result}")
    done_line = (
        f"All done! I'll recognize {name}'s voice now!" if _is_dog()
        else f"Voice imprint for {name} is sealed in the archives."
    ) if "complete" in result.lower() else (
        "Hmm, I didn't get enough clear audio. Let's try again in a bit!" if _is_dog()
        else "The voice imprint rite has failed. Existing archives remain intact."
    )
    _speak_interruptible(tts.synthesize(done_line), on_wake)
    return result


def _run_web_biometrics_enroll(kind: str, name: str, *, token: int | None = None) -> None:
    """Execute a Web Remote queued face/voice enrollment exclusively on the main loop.

    Uses blocking TTS playback (never opening a barge-in mic stream) and runs
    outside any brain turn, reminder, or announcement so audio/camera never collide.
    """
    from core import speaker_id, web

    def _say_blocking(text: str) -> None:
        if not text:
            return
        try:
            audio.play_wav_bytes(tts.synthesize(text), output_device=config.VOICE_OUTPUT_DEVICE)
        except Exception as e:
            print(f"[skull] Enrollment TTS error: {e}")

    result = ""
    ok = False
    try:
        watchdog.beat()
        set_speech_active(True)
        spotify_ctrl.duck()
        eyes.on()
        if kind == "voice":
            intro = (
                f"Okay, let's learn {name}'s voice! Answer {speaker_id.VOICE_ENROLLMENT_PROMPT_COUNT} quick questions in full sentences."
                if _is_dog()
                else f"Voice imprint protocol for {name}. Answer {speaker_id.VOICE_ENROLLMENT_PROMPT_COUNT} inquiries in full sentences."
            )
            _say_blocking(intro)
            result = speaker_id.register_voice(name)
            low = (result or "").lower()
            ok = "registration complete" in low and "failed" not in low
            done_line = (
                f"All done! I'll recognize {name}'s voice now!" if _is_dog()
                else f"Voice imprint for {name} is sealed in the archives."
            ) if ok else (
                "Hmm, I didn't get enough clear audio. Let's try again in a bit!" if _is_dog()
                else "The voice imprint rite has failed. Existing archives remain intact."
            )
            _say_blocking(done_line)
        else:
            intro = (
                f"Let's learn {name}'s face! Look at my camera and follow my cues."
                if _is_dog()
                else f"Visage calibration initiated for {name}. Stand before my ocular sensor."
            )
            _say_blocking(intro)
            result = camera.register_face(name)
            low = (result or "").lower()
            ok = "registered successfully" in low and "failed" not in low
            done_line = (
                f"Got it! I'll recognize {name}'s face now!" if _is_dog()
                else f"Visage calibration for {name} is sealed in the archives."
            ) if ok else (
                "I couldn't get enough clear photos. Let's try again with better light!" if _is_dog()
                else "Visage calibration failed. Existing archives remain intact."
            )
            _say_blocking(done_line)

        print(f"[skull] Web {kind} enrollment ({name}): {result}")
        if ok:
            try:
                db.upsert_identity(name)
            except Exception:
                pass
    except Exception as e:
        result = f"{kind.capitalize()} enrollment error: {e}"
        ok = False
        print(f"[skull] Web {kind} enrollment error: {e}")
    finally:
        eyes.off()
        set_speech_active(False)
        spotify_ctrl.restore()
        web.finish_biometrics_enroll_job(ok, result, token=token)
        watchdog.beat()


def _cleanup_expired_maintenance(
    pending: tuple[str, str | None, float] | None,
    *,
    now: float | None = None,
) -> tuple[str, str | None, float] | None:
    """Expire an unanswered maintenance/eye-code confirmation prompt cleanly.

    Returns `pending` unchanged if still active, or `None` after clearing eye
    LEDs, confirmation code, and display state once `now > expires_at`.
    """
    if pending is None:
        return None
    t = time.time() if now is None else float(now)
    action, arg, expires_at = pending
    if t <= float(expires_at):
        return pending
    safe_arg = "<redacted>" if action == "connect_bambu_printer" else arg
    print(f"[skull] Pending {action}{f' ({safe_arg})' if safe_arg else ''} confirmation expired without reply.")
    try:
        eyes.set_confirming(None)
    except Exception:
        pass
    if action in _EYE_CODE_ACTIONS:
        try:
            from core import web
            web.clear_confirm_code()
        except Exception:
            pass
    try:
        display.idle()
    except Exception:
        pass
    return None


def _should_defer_unprompted_speech(
    pending: tuple[str, str | None, float] | None,
    *,
    skip_wake_word: bool,
    now: float | None = None,
) -> bool:
    """True only when an active confirmation prompt is immediately listening for its reply.

    Never defers unprompted speech while idle in `wait_for_wake_word()` (`skip_wake_word=False`)
    so announcements can never livelock against `_idle_and_reminder_watcher`.
    """
    if not pending or not skip_wake_word:
        return False
    t = time.time() if now is None else float(now)
    return t <= float(pending[2])


def _run_maintenance(action: str, arg: str | None, on_wake) -> None:
    """Announce and carry out a confirmed update, reboot, shutdown, purge, or profile overwrite."""
    if action == "purge":
        from core import web
        result = web.run_under_bio_op("purge", lambda: brain._execute_purge_identity(arg))
        print(f"[skull] {result}")
        try:
            eyes.on()
            _speak_interruptible(tts.synthesize(result), on_wake)
        except Exception:
            pass
        return
    if action == "overwrite_voice":
        try:
            _run_voice_enrollment(arg or config.owner_name() or "Master", on_wake)
        except Exception as e:
            print(f"[skull] Confirmed voice overwrite error: {e}")
        return
    if action == "overwrite_face":
        try:
            result = camera.register_face(arg or config.owner_name() or "Master")
            print(f"[skull] {result}")
            eyes.on()
            _speak_interruptible(tts.synthesize(result), on_wake)
        except Exception as e:
            print(f"[skull] Confirmed face overwrite error: {e}")
        return
    if action == "switch_personality":
        farewell = switch_personality(arg or "")
        try:
            eyes.on()
            _speak_interruptible(tts.synthesize(farewell), on_wake)
        except Exception:
            pass
        _execute_pending_system_command()
        return
    if action == "set_honorific":
        result = config.set_honorific(arg or "")
        print(f"[skull] {result}")
        try:
            eyes.on()
            _speak_interruptible(tts.synthesize(result), on_wake)
        except Exception:
            pass
        return
    if action == "set_cast_target":
        import json as _json
        try:
            payload = _json.loads(arg or "{}")
            result = brain._apply_cast_target(str(payload.get("device_name", "")), bool(payload.get("enabled", False)))
        except Exception as e:
            result = f"Failed to update cast target: {e}"
        print(f"[skull] {result}")
        try:
            eyes.on()
            _speak_interruptible(tts.synthesize(result), on_wake)
        except Exception:
            pass
        return
    if action == "connect_bambu_printer":
        import json as _json
        try:
            payload = _json.loads(arg or "{}")
            result = brain._apply_bambu_printer_config(
                str(payload.get("ip", "")),
                str(payload.get("serial", "")),
                str(payload.get("access_code", "")),
            )
        except Exception as e:
            result = f"Failed to pair 3D printer: {e}"
        print(f"[skull] {result}")
        try:
            eyes.on()
            _speak_interruptible(tts.synthesize(result), on_wake)
        except Exception:
            pass
        return
    key, default = {
        "update": ("update_message", "Initiating system update."),
        "reboot": ("reboot_message", "Initiating system reboot."),
        "shutdown": ("shutdown_message", "Initiating system shutdown."),
    }[action]
    try:
        eyes.on()
        _speak_interruptible(tts.synthesize(config.PERSONALITY.get(key, default)), on_wake)
    except Exception:
        pass
    if action == "update":
        self_update()
    elif action == "reboot":
        reboot_system()
    else:
        shutdown_system()
    _execute_pending_system_command()


# Update/reboot/shutdown/purge/profile-overwrite requested by Claude's tools.
# Nothing runs until confirmed: the main loop picks the request up after the reply.
_maintenance_requested: tuple[str, str | None] | None = None


def request_maintenance(action: str, arg: str | None = None) -> str:
    """Tool callback for self_update / reboot / shutdown / purge_identity / profile overwrites."""
    global _maintenance_requested
    _maintenance_requested = (action, arg)
    how = "the 4-digit eye code" if action in _EYE_CODE_ACTIONS else "spoken confirmation"
    safe_arg = "<redacted>" if action == "connect_bambu_printer" else arg
    print(f"[skull] Claude requested {action}{f' of {safe_arg}' if safe_arg else ''} — awaiting {how}.")
    return (f"{_MAINT_LABELS[action].capitalize()} has NOT been started. It requires {how}, "
            "which the system will prompt for immediately after your reply. Reply with one "
            "short sentence at most, and do not say that it has happened.")


def _take_maintenance_request() -> tuple[str, str | None] | None:
    global _maintenance_requested
    request, _maintenance_requested = _maintenance_requested, None
    return request


def _split_for_pipelining(text: str, min_first: int = 25, min_total: int = 90) -> tuple[str, str]:
    """Split a reply into (first sentence, rest) via SentenceCutter so abbreviations,
    decimals, and bracketed tags are never split mid-token."""
    clean = (text or "").strip()
    if len(clean) < min_total:
        return clean, ""
    cutter = speech_stream.SentenceCutter(min_chars=min_first)
    parts = cutter.feed(clean) + cutter.flush()
    if len(parts) < 2:
        return clean, ""
    first = parts[0]
    rest = " ".join(parts[1:]).strip()
    return (first, rest) if rest else (clean, "")


# ── Personality switch requests ──────────────────────────────────────────────────
# Only explicit requests count ("switch to Jax", "change into Omega 7", "become the
# dog"), and the target must be exactly a personality's id, name or alias. Matching
# any sentence that merely contained "change" plus a name swallowed commands like
# "Omega 7, change the song" and switched on "what will become of my dog".
_SWITCH_LEADING = re.compile(r"^(?:(?:hey|ok|okay|please|omega[\s-]*(?:7|seven)|servitor|jax)\s+)*")
_SWITCH_RE = re.compile(
    r"(?:(?:switch|change|swap|turn)\s+(?:yourself\s+|your\s+personality\s+|personality\s+)?(?:back\s+)?"
    r"(?:to|into)|become)\s+(?:the\s+)?(?P<target>.+?)(?:\s+(?:personality|mode|please|now|again))*"
)
_SWITCHABLE = ("omega7", "jax")  # the personalities switch_personality() accepts


def _personality_switch_target(text: str) -> str | None:
    t = " ".join(re.sub(r"[^a-z0-9\s-]", " ", (text or "").lower()).split())
    t = _SWITCH_LEADING.sub("", t)
    m = _SWITCH_RE.fullmatch(t)
    if not m:
        return None
    target = m.group("target").replace("-", " ").strip()
    try:
        import json
        p_path = pathlib.Path(__file__).parent.parent / "personalities" / "personalities.json"
        valid = json.loads(p_path.read_text()).get("personalities", {})
    except Exception:
        valid = {}
    for p_id in _SWITCHABLE:
        info = valid.get(p_id, {})
        names = {p_id, str(info.get("name", p_id)).lower(), *[a.lower() for a in info.get("aliases", [])]}
        if target in {n.replace("-", " ") for n in names}:
            return p_id
    return None


def _briefing_offer_text() -> str:
    if config.PERSONALITY.get("eye_animation") == "dog":
        return (
            "Good morning, buddy! I've been sniffing around and I've got the weather and the latest updates. "
            "Are you ready for your morning briefing? Woof!"
        )
    return (
        "Master. This unit has compiled your morning cogitations — "
        "weather data, hive dispatches, and machine-spirit telemetry. "
        "Are you ready to receive your daily briefing?"
    )


_last_morning_greeting_date: str | None = None
_MORNING_GREETING_KV = "morning_greeting_date"  # persisted so a restart doesn't re-greet
_morning_greeting_lock = threading.Lock()
_startup_complete: bool = False
# Set by the proximity watcher after a morning greeting; the main loop picks it up
# and asks whether the master wants the daily briefing.
_morning_briefing_offer_pending = threading.Event()


def _morning_greeting_watcher() -> None:
    """Background loop for all-day ToF presence/departure tracking and daily arrival greeting.

    Runs continuously after startup:
      1. Feeds live VL53L1X readings into `identity.update_tof(cm)` ALL DAY (even
         during sleep hours and after today's greeting has fired) so sustained
         physical departure clears voice and face continuity.
      2. Outside sleep hours, if today's greeting has not yet fired, wakes the
         camera only on a ToF arrival edge (or first presence check of the day),
         auto-learns static empty furniture via `identity.note_empty_scene(cm)` so
         empty chairs never wake the camera repeatedly, and delivers a time-of-day
         greeting plus daily briefing handoff once a face is seen.
    """
    global _last_morning_greeting_date, _startup_complete
    threshold = float(config.MORNING_GREETING_DISTANCE_CM)
    print(f"[morning] Proximity presence & arrival greeting watcher active (<= {threshold:.0f} cm)")
    closest_cm: float | None = None
    last_report = time.time()
    checked_current_presence = False
    last_day_str: str | None = None
    next_camera_check_at = 0.0
    blank_backoff_secs = 60.0
    while not _shutdown_event.is_set():
        if _shutdown_event.wait(0.5):
            break
        try:
            if not _startup_complete:
                continue

            from datetime import datetime
            from core import identity, proximity, quiet

            # 1. Always update ToF arrival/departure state (all day, including after greeting).
            if proximity.available():
                cm = proximity.get_latest_distance_cm()
                tof_event = identity.update_tof(cm)
            else:
                cm = None
                tof_event = None

            now = datetime.now()
            today_str = now.strftime("%Y-%m-%d")
            if today_str != last_day_str:
                last_day_str = today_str
                checked_current_presence = False
            if tof_event in ("arrived", "departed"):
                checked_current_presence = False

            if quiet.is_in_sleep_hours():
                continue

            from core import web as _web
            if getattr(config, "COGITATION_SUSPENDED", False) or _web.is_biometrics_busy():
                continue

            with _morning_greeting_lock:
                if _last_morning_greeting_date is None:
                    _last_morning_greeting_date = db.kv_get(_MORNING_GREETING_KV, None)
                if _last_morning_greeting_date == today_str:
                    continue

            if cm is not None and cm > 0 and (closest_cm is None or cm < closest_cm):
                closest_cm = cm
            if time.time() - last_report >= 1800:
                closest = f"{closest_cm:.0f} cm" if closest_cm is not None else "no readings"
                print(f"[morning] Still waiting for arrival target — closest in last 30 min: {closest} (threshold {threshold:.0f} cm)")
                closest_cm = None
                last_report = time.time()

            if cm is None or cm <= 0 or cm > threshold:
                continue

            mono_now = time.monotonic()
            should_check = (tof_event == "arrived") or (
                identity.is_present() and not checked_current_presence
            )
            if not should_check or mono_now < next_camera_check_at:
                continue

            checked_current_presence = True

            from core import camera, brain, web
            frame, matches, face_found = camera.capture_and_identify_all()
            detected_name, extra_names = camera._format_accepted_names(matches)

            if frame is None or camera.is_frame_blank(frame):
                # Camera unavailable OR dark/covered frame: never learn an empty-scene
                # baseline from a frame we could not inspect. Back off 60s -> 300s.
                next_camera_check_at = mono_now + blank_backoff_secs
                blank_backoff_secs = min(blank_backoff_secs * 2.0, 300.0)
                checked_current_presence = False
                continue

            blank_backoff_secs = 60.0

            if not face_found:
                # Rangefinder saw static furniture (desk/chair/monitor); record empty-scene
                # baseline so static chairs stop waking the camera until an arrival delta occurs.
                changed = identity.note_empty_scene(cm)
                next_camera_check_at = mono_now + 10.0
                if changed:
                    print(f"[morning] Target at {cm:.0f} cm had no face — learned empty-scene baseline {cm:.0f} cm.")
                else:
                    print(f"[morning] Target at {cm:.0f} cm had no face — suppressing re-checks until departure/arrival.")
                continue

            identity.note_person_present(cm)
            if detected_name:
                if not extra_names and len(matches) == 1 and matches[0].accepted:
                    identity.record_face_seen(detected_name)
            else:
                from core import face_rec
                if not face_rec.has_profiles():
                    # Uncalibrated unit (zero face profiles enrolled): default to the configured
                    # owner from owner.json (never a hardcoded name) so the owner is not greeted
                    # as an intruder before running visage calibration.
                    detected_name = config.owner_name()
                    print(f"[morning] No face profiles enrolled yet — defaulting greeting to owner '{detected_name}'.")
                else:
                    print("[morning] Face detected but did not match any enrolled profile — greeting as visitor.")

            print(f"[morning] Arrival target identified as '{detected_name}' at {cm:.1f} cm (<= {threshold:.0f} cm) — delivering greeting...")

            greeting_text = brain.generate_morning_greeting(detected_name, hour=now.hour)
            print(f"[morning] Arrival greeting ({detected_name}): {greeting_text}")

            # Mark today's arrival greeting as delivered (persisted across restarts).
            with _morning_greeting_lock:
                _last_morning_greeting_date = today_str
            try:
                db.kv_set(_MORNING_GREETING_KV, today_str)
            except Exception as e:
                print(f"[morning] Could not persist greeting date: {e}")

            brain.record_assistant_turn(greeting_text)
            web.log_vox(config.SKULL_NAME, greeting_text)

            # The main loop speaks it (never over a reply; bypasses silent mode) and
            # then offers the briefing in the same turn.
            def _offer_briefing():
                if brain.is_daily_briefing_due():
                    _morning_briefing_offer_pending.set()

            announcements.announce(greeting_text, priority=announcements.NOTICE, source="morning",
                                   bypass_silent=True, then=_offer_briefing)

        except Exception as e:
            print(f"[morning] Error in morning greeting watcher: {e}")
            time.sleep(10.0)


_setup_repeater_stop = threading.Event()


def stop_setup_repeater() -> None:
    """Signal the setup announcement repeater to stop."""
    _setup_repeater_stop.set()


def _play_setup_announcement() -> None:
    try:
        eyes.on()
        display.on()
        from core import wifi_provisioner
        ap_ip = wifi_provisioner.get_status().get("ip") or "10.42.0.1"
        display.show_setup_screen(wifi_provisioner.SETUP_SSID,
                                  wifi_provisioner.hotspot_password() or "(starting)",
                                  f"https://{ap_ip}:8080")

        cached_setup_wav = pathlib.Path("models/phrase_cache/setup_announcement.wav")
        if cached_setup_wav.exists():
            print("[skull] Playing pre-cached ElevenLabs setup vocal announcement from disk...")
            setup_bytes = cached_setup_wav.read_bytes()
        else:
            setup_announcement = (
                "Greetings. I am an unconfigured Servo Skull unit. "
                "Please connect your mobile device or cogitator to my Wi-Fi access point, "
                "Omega-7-Setup, using the password shown on my eye, to begin initialization."
            )
            print("[skull] Speaking setup vocal announcement via Piper local TTS...")
            setup_bytes = tts.synthesize_piper(setup_announcement)
        audio.play_wav_bytes(setup_bytes, output_device=config.VOICE_OUTPUT_DEVICE)
    except Exception as e:
        print(f"[skull] Setup vocal announcement error: {e}")


def _start_setup_announcement_repeater(interval_sec: float = 120.0) -> None:
    """Repeat the setup announcement phrase every 2 minutes until a client connects to the Wi-Fi AP or web portal."""
    def _loop():
        from core import wifi_provisioner, web
        print(f"[skull] Launching setup announcement repeater loop (every {interval_sec}s)...")
        _play_setup_announcement()

        elapsed = 0.0
        while not _setup_repeater_stop.is_set():
            if _setup_repeater_stop.wait(timeout=1.0):
                break
            
            # Stop repeating once user connects to the AP or opens web page
            if (hasattr(wifi_provisioner, "has_ap_client") and wifi_provisioner.has_ap_client()) or \
               (hasattr(web, "has_web_client_connected") and web.has_web_client_connected()) or \
               config.is_configured():
                print("[skull] User connected to Wi-Fi AP / Web portal — stopping setup announcement repeater.")
                break

            elapsed += 1.0
            if elapsed >= interval_sec:
                elapsed = 0.0
                print("[skull] 2-minute setup repeater timer elapsed — repeating setup announcement...")
                _play_setup_announcement()

    threading.Thread(target=_loop, daemon=True).start()


# ── Local intents (handled without the model) ────────────────────────────────
# Matching lives in core/intents.py (pure, unit-tested). The handlers below do
# the work and speak; each returns True when the turn is finished, or False to
# let the request go on to the model (a voice switch, an unclear briefing answer,
# a confirmation that turned out to be a new request).

@dataclass
class _Turn:
    """One transcribed utterance and the loop state a handler may change."""
    user_text: str
    text: str                   # lower-cased transcript
    speaker_name: str | None
    on_wake: object
    skip_wake_word: bool = False
    skip_ack: bool = False
    woke_on_barge: bool = False
    briefing_awaiting: bool = False
    pending_maintenance: tuple | None = None   # (action, arg, expires_at)
    from_web: bool = False


def _wake_word_guard(text: str):
    """An Event, already set if speaking `text` would say the wake word aloud."""
    guard = threading.Event()
    if wake_word.text_contains_wake_word(text):
        guard.set()
        print("[skull] This line contains the wake word; barge-in is off while it plays.")
    return guard


def _spotify_failure_line(res) -> str:
    """What to say when a play request did not play anything.

    The result used to be a string and the kinds were told apart with startswith,
    so a track whose title began with "error" read as a failure.
    """
    if res.kind == "no-device":
        return (f"This unit cannot locate the requested Spotify device "
                f"'{res.detail}'. Ensure the device is active and online.")
    if res.kind == "not-found":
        return "The requested composition could not be found in the Spotify archives."
    return "The Spotify cogitator has reported a malfunction."


def _is_dog() -> bool:
    return config.PERSONALITY.get("eye_animation") == "dog"


def _say(turn: _Turn, text: str, *, before_play=None) -> bool:
    """Speak a line with barge-in; an interruption skips the next wake-word wait.

    If `before_play` is provided, it runs after TTS synthesis and before playback
    so callers (such as dice rolls) can overlap synthesis with a visual animation.
    """
    try:
        wav = tts.synthesize(text)
        if before_play is not None:
            before_play()
        eyes.on()
        if _speak_interruptible(wav, turn.on_wake,
                                suppress_barge_in=_wake_word_guard(text)):
            turn.skip_wake_word = True
            turn.woke_on_barge = True
            return True
    except Exception as e:
        print(f"[skull] Speech error: {e}")
        eyes.off()
    return False


def _h_maintenance_reply(intent, turn: _Turn) -> bool:
    action, arg, expires = turn.pending_maintenance
    turn.pending_maintenance = None
    answer = intent.args["answer"]
    if action in _EYE_CODE_ACTIONS:
        from core import web
        if time.time() > expires:
            web.clear_confirm_code()
            display.idle()
            print(f"[skull] Biometric action '{action}' confirmation expired — treating utterance as new request.")
            return False
        if answer == "no":
            web.clear_confirm_code()
            display.idle()
            print(f"[skull] Biometric action '{action}' cancelled by user.")
            _say(turn, "Understood. Standing down.")
            return True
        if web.verify_confirm_code(turn.user_text):
            display.idle()
            print(f"[skull] Biometric action '{action}' confirmed via eye code.")
            _run_maintenance(action, arg, turn.on_wake)
            return True
        remaining = web.confirm_code_remaining_tries()
        if remaining > 0:
            turn.pending_maintenance = (action, arg, expires)
            turn.skip_wake_word = True
            turn.skip_ack = True
            print(f"[skull] Biometric code mismatch ({remaining} attempt(s) left).")
            _say(turn, "That code did not match. Read the four digits on my eye again, or say cancel.")
            return True
        web.clear_confirm_code()
        display.idle()
        print(f"[skull] Biometric action '{action}' failed max confirmation tries — cancelled.")
        _say(turn, "Too many incorrect codes. Standing down.")
        return True
    if answer == "yes" and time.time() <= expires:
        print(f"[skull] Maintenance '{action}' confirmed.")
        _run_maintenance(action, arg, turn.on_wake)
        return True
    print(f"[skull] Maintenance '{action}' not confirmed — cancelled.")
    if answer == "no":
        _say(turn, "Understood. Standing down.")
        return True
    return False  # a new request: handle it normally


def _h_briefing(intent, turn: _Turn) -> bool:
    from core import web
    turn.briefing_awaiting = False
    answer = intent.args["answer"]
    if answer == "yes":
        print("[skull] Morning briefing requested. Generating...")
        try:
            briefing_text = brain.generate_daily_briefing()
            brain.mark_daily_briefing_done()
            brain.record_assistant_turn(briefing_text)
            web.log_vox(config.SKULL_NAME, briefing_text)
            print(f"[skull] Daily Briefing: {briefing_text}")
            _say(turn, briefing_text)
        except Exception as e:
            print(f"[skull] Briefing delivery failed: {e}")
        finally:
            display.stop_noosphere_scan()
            display.stop_auspex_scan()
        return True
    if answer == "no":
        print("[skull] User declined morning briefing. Archiving.")
        ack = "Okay, no problem! We can catch up later." if _is_dog() else "Understood, master. Cogitations archived. Speak freely."
        web.log_vox(config.SKULL_NAME, ack)
        _say(turn, ack)
        return True
    print("[skull] Briefing response unclear — falling through to brain.")
    return False


def _h_screensaver(intent, turn: _Turn) -> bool:
    display.trigger_idle_animation(300.0, intent.args["name"])
    return True


def _h_eye_style(intent, turn: _Turn) -> bool:
    a = intent.args
    if a["action"] == "list":
        titles = [display.eye_style_title(n) for n in display.get_eye_styles()]
        current = display.get_eye_style()
        reply = f"My ocular patterns are: {', '.join(titles)}."
        if current:
            reply += f" The {display.eye_style_title(current)} is engaged."
    else:
        name = display.cycle_eye_style(a["step"]) if a["action"] == "cycle" else (
            a["name"] if display.set_eye_style(a["name"]) else None)
        reply = (f"Ocular reconfigured. {display.eye_style_title(name)} engaged." if name
                 else "That ocular pattern is unknown to this unit.")
    _say(turn, reply)
    return True


def _h_doom(intent, turn: _Turn) -> bool:
    from games import console
    from games.doom import agent as doom

    action = intent.args["action"]
    if action == "stop":
        reply = "Doom terminated. Returning to vigil." if console.stop(doom) else "Doom is already offline."
    elif action in ("mute", "unmute"):
        doom.set_narration(action == "unmute")
        reply = "Commentary suspended." if action == "mute" else "Commentary resumed."
    elif doom.is_running():
        reply = "I am already on Phobos. Watch my eye."
    else:
        problem = console.start(doom, narrate=intent.args["narrate"])
        reply = problem or "Entering the Hangar on Phobos. Watch my eye, my lord."
    print(f"[skull] Doom -> {reply}")
    _say(turn, reply)
    return True


def _h_bards_tale(intent, turn: _Turn) -> bool:
    from games import console
    from games.bardstale import agent as bt
    if intent.args["action"] == "start":
        if bt.is_running():
            reply = "I am already in Skara Brae. Watch my eye."
        else:
            new_game = intent.args["new"] or not bt.can_resume()
            problem = console.start(bt, _game_narrate, new_game=new_game)
            if problem:
                print(f"[skull] Bard's Tale cannot start: {problem}")
                reply = f"I cannot enter Skara Brae. {problem}"
            else:
                reply = ("A new party gathers at the Adventurers' Guild. Beginning the tale."
                         if new_game else "Resuming the tale where my party left off.")
    else:
        console.stop(bt)
        reply = "Game suspended. My progress is committed to the data-vaults."
    print(f"[skull] Bard's Tale -> {reply}")
    _say(turn, reply)
    return True


def _h_conversation_reset(intent, turn: _Turn) -> bool:
    # Wipes the short-term history by voice, so a poisoned/anchored conversation
    # can be recovered without SSH. Deliberately NOT an LLM tool: the whole point
    # is to recover when the model itself is misbehaving.
    print("[skull] Conversation reset requested — clearing short-term history.")
    brain.reset()
    _say(turn, "Alright, I've cleared my head! What do you want to talk about now? Woof!" if _is_dog()
         else "As you command, master. This unit's short-term cogitation is purged — the slate is clean. Speak anew.")
    return True


def _h_spotify_control(intent, turn: _Turn) -> bool:
    if not spotify_ctrl.is_configured():
        print("[skull] Spotify not configured — leaving the request to the model.")
        return False
    action = intent.args["action"]
    if action == "stop":
        spotify_ctrl.pause()
        _say(turn, "Music off!" if _is_dog() else "Silencing the music.")
    elif action == "resume":
        spotify_ctrl.resume()
        _say(turn, "Music on!" if _is_dog() else "Resuming the music.")
    else:
        spotify_ctrl.skip()
        _say(turn, "Next one!" if _is_dog() else "Skipping.")
    return True


def _h_spotify_volume(intent, turn: _Turn) -> bool:
    if not spotify_ctrl.is_configured():
        return False
    if "level" in intent.args:
        spotify_ctrl.set_volume(intent.args["level"])
        _say(turn, f"Setting volume to {intent.args['level']} percent.")
    else:
        spotify_ctrl.adjust_volume(intent.args["change"])
        _say(turn, "Turning the volume up." if intent.args["change"] > 0 else "Lowering the volume.")
    return True


def _turn_role(turn: _Turn) -> str:
    """Resolve the speaker's trust role for local intent & tool gating."""
    if turn.from_web:
        return "owner"
    if config.is_owner_name(turn.speaker_name):
        return "owner"
    if turn.speaker_name:
        try:
            row = db.get_identity(turn.speaker_name)
            if row and row.get("role"):
                return str(row["role"])
        except Exception:
            pass
        return "guest"
    return "unknown"


def _has_any_owner_biometric() -> bool:
    """True if any enrolled voice or face profile belongs to an owner.

    Fails closed (returns True) on unexpected errors so a transient failure
    never opens the first-run bootstrap path.
    """
    try:
        from core import speaker_id
        for name in speaker_id.enrolled_names():
            if config.is_owner_name(name):
                return True
            row = db.get_identity(name)
            if row and row.get("role") == "owner":
                return True
    except ImportError:
        pass
    except Exception:
        return True
    try:
        from core import face_rec
        for name in face_rec.enrolled_names():
            if config.is_owner_name(name):
                return True
            row = db.get_identity(name)
            if row and row.get("role") == "owner":
                return True
    except ImportError:
        pass
    except Exception:
        return True
    return False


def _is_owner_turn(
    turn: _Turn,
    *,
    allow_recent_face: bool = False,
    allow_uninitialized: bool = False,
) -> bool:
    """True if this turn is authorized as the owner.

    `allow_recent_face` accepts a recent (<30s) owner face match (so a hoarse
    owner standing in front of the camera can still pull up the web access code).
    `allow_uninitialized` permits bootstrapping on a fresh unit before any owner
    voice or face profile has been enrolled.
    """
    if _turn_role(turn) == "owner":
        return True
    if allow_recent_face:
        try:
            from core import identity
            snap = identity.snapshot()
            fname = snap.get("last_face")
            age = snap.get("face_age_secs")
            if isinstance(fname, str) and fname and age is not None and float(age) <= 30.0:
                if config.is_owner_name(fname):
                    return True
                row = db.get_identity(fname)
                if row and row.get("role") == "owner":
                    return True
        except Exception:
            pass
    if allow_uninitialized and not _has_any_owner_biometric():
        return True
    return False


def _deny_non_owner(turn: _Turn, what: str = "perform that action") -> bool:
    print(f"[skull] Refused owner-only local action ({what}) from speaker={turn.speaker_name!r} (role={_turn_role(turn)}).")
    _say(turn, f"Access denied. Only the recognized owner may {what}.")
    return True


def _h_dice(intent, turn: _Turn) -> bool:
    a = intent.args
    role = _turn_role(turn)
    with brain.defer_dice_settle() as settle:
        if a["game"] == "necromunda":
            result = brain._execute_tool(
                "roll_necromunda_dice",
                {"count": a["count"], "dice_type": a["dice_type"]},
                role=role, from_web=turn.from_web)
        elif a.get("sides") == 6 and "necromunda" in brain.get_current_game().lower():
            # While Necromunda is the active game, a plain D6 is Necromunda's D6:
            # rolled by its own roller and shown on its own dice. Asking for "three
            # D6" mid-game should not quietly fall through to a generic roller.
            result = brain._execute_tool(
                "roll_necromunda_dice",
                {"count": a["count"], "dice_type": "d6", "target": a["target"]},
                role=role, from_web=turn.from_web)
        else:
            result = brain._execute_tool(
                "roll_standard_dice",
                {"count": a["count"], "sides": a["sides"], "target": a["target"]},
                role=role, from_web=turn.from_web)
        _say(turn, result, before_play=settle.wait_remaining)
    return True


def _h_personality_switch(intent, turn: _Turn) -> bool:
    if not _is_owner_turn(turn):
        return _deny_non_owner(turn, "switch personality")
    target = str(intent.args["target"]).strip().lower()
    if turn.from_web:
        _say(turn, switch_personality(target))
        _execute_pending_system_command()
        return True
    turn.pending_maintenance = ("switch_personality", target, time.time() + _EYE_CODE_CONFIRM_SECS)
    _arm_eye_code_if_needed("switch_personality")
    _say(turn, _maintenance_prompt("switch_personality", target))
    turn.skip_wake_word = True
    turn.skip_ack = True
    return True


def _h_display_rotation(intent, turn: _Turn) -> bool:
    result = config.set_display_rotation(intent.args["degrees"], relative=not intent.args["absolute"])
    print(f"[skull] {result}")
    _say(turn, result)
    return True


def _h_voice_wait(intent, turn: _Turn) -> bool:
    result = config.set_silence_duration(intent.args["seconds"])
    print(f"[skull] {result}")
    _say(turn, result)
    return True


def _h_wake_sensitivity(intent, turn: _Turn) -> bool:
    result = config.adjust_wake_word_sensitivity(
        direction=intent.args.get("direction"),
        threshold=intent.args.get("threshold"),
        level=intent.args.get("level"),
    )
    print(f"[skull] {result}")
    _say(turn, result)
    return True


def _h_mic_sensitivity(intent, turn: _Turn) -> bool:
    result = config.adjust_mic_sensitivity(
        direction=intent.args.get("direction"),
        threshold=intent.args.get("threshold"),
        level=intent.args.get("level"),
    )
    print(f"[skull] {result}")
    _say(turn, result)
    return True


def _h_volume(intent, turn: _Turn) -> bool:
    if intent.args.get("query"):
        result = audio.describe_volume()
    else:
        result = audio.set_system_volume(intent.args["level"])
    print(f"[skull] {result}")
    _say(turn, result)
    return True


def _h_quiet_mode(intent, turn: _Turn) -> bool:
    enabled = intent.args["enabled"]
    result = brain._execute_tool(
        "set_quiet_mode", {"enabled": enabled}, role=_turn_role(turn), from_web=turn.from_web
    )
    if enabled and quiet.is_silent():
        from games.doom import agent as doom
        doom.set_narration(False)
    print(f"[skull] {result}")
    # Speak the acknowledgement before falling silent, not after.
    _say(turn, result)
    return True


def _h_voice_output(intent, turn: _Turn) -> bool:
    if not _is_owner_turn(turn):
        return _deny_non_owner(turn, "change voice output")
    if "cast" in intent.args:
        enabled = bool(intent.args["cast"])
        if turn.from_web:
            result = brain._apply_cast_target(config.GOOGLE_HOME_DEVICE, enabled)
            print(f"[skull] {result}")
            _say(turn, result)
            return True
        import json as _json
        payload = _json.dumps({"device_name": config.GOOGLE_HOME_DEVICE, "enabled": enabled})
        turn.pending_maintenance = ("set_cast_target", payload, time.time() + _EYE_CODE_CONFIRM_SECS)
        _arm_eye_code_if_needed("set_cast_target")
        _say(turn, _maintenance_prompt("set_cast_target"))
        turn.skip_wake_word = True
        turn.skip_ack = True
        return True
    result = audio.set_voice_target(intent.args["target"])
    print(f"[skull] {result}")
    _say(turn, result)
    return True


def _h_sleep_schedule(intent, turn: _Turn) -> bool:
    if not _is_owner_turn(turn):
        return _deny_non_owner(turn, "change the sleep schedule")
    a = intent.args
    role = _turn_role(turn)
    if a.get("enabled") is False and "start_hour" not in a:
        result = brain._execute_tool("set_sleep_schedule", {"enabled": False}, role=role, from_web=turn.from_web)
    else:
        result = brain._execute_tool("set_sleep_schedule", {
            "start_hour": a["start_hour"], "end_hour": a["end_hour"], "enabled": True},
            role=role, from_web=turn.from_web)
    print(f"[skull] {result}")
    _say(turn, result)
    return True


def _h_active_game(intent, turn: _Turn) -> bool:
    result = brain._execute_tool(
        "set_active_game", {"game": intent.args["game"]}, role=_turn_role(turn), from_web=turn.from_web
    )
    print(f"[skull] {result}")
    _say(turn, result)
    return True


def _maybe_drift_mood() -> str | None:
    """Let Omega-7's mood (and matching eye style) drift during waking hours,
    including while manual silent mode is suppressing unprompted chatter."""
    if quiet.is_in_sleep_hours():
        return None
    new_mood = mood.drift()
    if new_mood:
        print(f"[skull] Mood drifted → {new_mood}")
        display.set_mood(new_mood)
    return new_mood


def _h_shift_mood(intent, turn: _Turn) -> bool:
    result = brain._execute_tool(
        "shift_mood", {"mood": intent.args["mood"]}, role=_turn_role(turn), from_web=turn.from_web
    )
    print(f"[skull] {result}")
    _say(turn, result)
    return True


_ART_PROJECTED_RE = re.compile(r"artwork: '(?P<title>.+)' on the eye display")


def _h_show_picture(intent, turn: _Turn) -> bool:
    subject = intent.args["subject"]
    print(f"[skull] Picture requested: '{subject}'.")
    result = brain._execute_display_art(subject)
    print(f"[skull] {result}")
    m = _ART_PROJECTED_RE.search(result)
    if m:
        # The title is the only thing known about the picture: the model cannot see
        # what was fetched, so anything more would be invention.
        _say(turn, f"Upon the eye: {m.group('title')}.")
    else:
        _say(turn, "This unit could not retrieve that image, Master.")
    return True


def _h_honorific(intent, turn: _Turn) -> bool:
    if not _is_owner_turn(turn):
        return _deny_non_owner(turn, "change the owner honorific")
    honorific = " ".join(str(intent.args.get("name", "") or "").replace("\x00", "").split())[:40]
    if not honorific:
        _say(turn, "Please specify a valid honorific.")
        return True
    if turn.from_web:
        result = config.set_honorific(honorific)
        print(f"[skull] {result}")
        _say(turn, result)
        return True
    turn.pending_maintenance = ("set_honorific", honorific, time.time() + _EYE_CODE_CONFIRM_SECS)
    _arm_eye_code_if_needed("set_honorific")
    _say(turn, _maintenance_prompt("set_honorific", honorific))
    turn.skip_wake_word = True
    turn.skip_ack = True
    return True


def _h_response_length(intent, turn: _Turn) -> bool:
    from core import verbosity
    result = verbosity.set_mode(intent.args["mode"])
    print(f"[skull] {result}")
    _say(turn, result)
    return True


def _h_maintenance_command(intent, turn: _Turn) -> bool:
    action = intent.args["action"]
    if not _is_owner_turn(turn):
        return _deny_non_owner(turn, "initiate system maintenance")
    if turn.from_web:
        _run_maintenance(action, None, turn.on_wake)
        return True
    print(f"[skull] Local {action} intent detected — awaiting eye-code confirmation.")
    ttl = _EYE_CODE_CONFIRM_SECS if action in _EYE_CODE_ACTIONS else _MAINT_CONFIRM_SECS
    turn.pending_maintenance = (action, None, time.time() + ttl)
    _arm_eye_code_if_needed(action)
    _say(turn, _maintenance_prompt(action))
    turn.skip_wake_word = True  # listen straight away for the 4-digit eye code
    turn.skip_ack = True
    return True


def _h_voice_registration(intent, turn: _Turn) -> bool:
    # Owner-only (including authenticated web remote). Any enrollment targeting an
    # owner name, an existing profile in EITHER modality, or a non-guest DB identity
    # requires reading aloud the physical 4-digit eye-screen code.
    if not _is_owner_turn(turn, allow_recent_face=True, allow_uninitialized=True):
        return _deny_non_owner(turn, "enroll a voice profile")
    raw_name = intent.args["name"] or config.owner_name()
    if not raw_name:
        _say(
            turn,
            "Tell me who I'm learning! Say 'register my voice as' followed by your name."
            if _is_dog()
            else "State the identity to imprint. Say 'register my voice as' followed by the name.",
        )
        return True
    name = config.canonical_identity_name(raw_name)
    if not name:
        _say(turn, "Invalid name for voice registration.")
        return True
    print(f"[skull] Voice registration requested for '{name}' (from_web={turn.from_web}).")
    try:
        if brain._enrollment_requires_eye_code(name) and not turn.from_web:
            turn.pending_maintenance = ("overwrite_voice", name, time.time() + _EYE_CODE_CONFIRM_SECS)
            _arm_eye_code_if_needed("overwrite_voice")
            _say(turn, _maintenance_prompt("overwrite_voice", name))
            turn.skip_wake_word = True
            turn.skip_ack = True
            return True
        _run_voice_enrollment(name, turn.on_wake)
    except Exception as e:
        print(f"[skull] Voice registration error: {e}")
    return True


def _h_web_access_code(intent, turn: _Turn) -> bool:
    # Shown on the eye, never spoken aloud or logged. Gated to recognized owner
    # (by voice OR recent face within 30s, or before any owner biometric is enrolled)
    # so a guest in the room cannot summon an owner web session.
    if not _is_owner_turn(turn, allow_recent_face=True, allow_uninitialized=True):
        return _deny_non_owner(turn, "request the web access code")
    from core import web
    try:
        display.show_access_code(web.issue_access_code(), 60.0)
        _say(turn, "The code is on my eye screen! Quick, copy it down!" if _is_dog()
             else "The access code is displayed on my ocular, Master.")
    except Exception as e:
        print(f"[skull] Access code display error: {e}")
    return True


def _h_voice_cache_refresh(intent, turn: _Turn) -> bool:
    refresh_voice_cache()
    _say(turn, config.PERSONALITY.get("refresh_voice_message", "Purging voice cache."))
    return True


def _h_tts_switch(intent, turn: _Turn) -> bool:
    # Falls through: the model acknowledges the switch in character, in the new voice.
    config.TTS_BACKEND = intent.args["backend"]
    print(f"[skull] TTS → {config.TTS_BACKEND} (user request)")
    threading.Thread(target=_preload_phrases, daemon=True).start()
    return False


def _h_idle_observation(intent, turn: _Turn) -> bool:
    try:
        utterance = brain.idle_utterance()
        if utterance:
            print(f"[skull] Idle: {utterance}")
            _say(turn, utterance)
    except Exception as e:
        print(f"[skull] Idle utterance error: {e}")
        eyes.off()
    return True


def _h_time_date(intent, turn: _Turn) -> bool:
    from datetime import datetime as _dt
    now = _dt.now()
    hour12 = now.hour % 12 or 12
    ampm = "AM" if now.hour < 12 else "PM"
    t_str = f"{hour12}:{now.minute:02d} {ampm}"
    d_str = f"{now.strftime('%A')}, {now.strftime('%B')} {now.day}, {now.year}"
    kind = intent.args.get("kind", "time")
    if kind == "time":
        reply = f"It's {t_str}!" if _is_dog() else f"Chronometer reads {t_str}."
    elif kind == "date":
        reply = f"Today is {d_str}!" if _is_dog() else f"Current Terran date: {d_str}."
    else:
        reply = f"It's {t_str} on {d_str}!" if _is_dog() else f"Chronometer reads {t_str}, {d_str}."
    print(f"[skull] Local time_date -> {reply}")
    _say(turn, reply)
    return True


def _h_dismiss_alerts(intent, turn: _Turn) -> bool:
    is_owner = _is_owner_turn(turn)
    if "printer" in turn.text and not is_owner:
        return _deny_non_owner(turn, "cancel printer alerts")
    if is_owner:
        result = brain._execute_tool(
            "acknowledge_reminders", {}, role=_turn_role(turn), from_web=turn.from_web
        )
        _stop_printer_repeats()
    else:
        # Non-owners may silence ringing timers/reminders without clearing owner printer notices.
        count = reminders.acknowledge_all()
        result = f"Silenced {count} repeating alert(s)." if count else "No repeating alerts were active."
    print(f"[skull] Local dismiss_alerts -> {result}")
    if _is_dog():
        reply = "All alerts cleared! Good to go!"
    else:
        reply = result if result else "Alerts and notices acknowledged."
    _say(turn, reply)
    return True


def _h_candles(intent, turn: _Turn) -> bool:
    role = _turn_role(turn)
    if role not in ("owner", "household") and not turn.from_web:
        print(f"[skull] Refused candle toggle from speaker={turn.speaker_name!r} (role={role}).")
        _say(turn, "Access denied. Only recognized household members or the owner may control the votive candles.")
        return True
    enabled = bool(intent.args.get("enabled", True))
    if enabled:
        candles.on()
        reply = "Candles are on!" if _is_dog() else "Votive candles illuminated."
    else:
        candles.off()
        reply = "Candles are off!" if _is_dog() else "Votive candles extinguished."
    print(f"[skull] Local candles -> {reply}")
    _say(turn, reply)
    return True


def _h_distance(intent, turn: _Turn) -> bool:
    from core import proximity
    summary = proximity.get_distance_summary()
    print(f"[skull] Local distance -> {summary}")
    _say(turn, summary)
    return True


def _h_printer_status(intent, turn: _Turn) -> bool:
    monitor = bambu_ctrl.get_monitor()
    if not monitor or not monitor.is_configured():
        reply = "The 3D printer isn't configured yet." if _is_dog() else "No fabricator is configured on this unit."
    else:
        report = bambu_ctrl.get_status_report()
        if report is None:
            reply = "The 3D printer looks offline right now." if _is_dog() else "Fabricator telemetry is offline."
        else:
            state = str(report.get("gcode_state", "UNKNOWN")).upper()
            pct = int(round(float(report.get("percent", 0) or 0)))
            rem = int(round(float(report.get("remaining_minutes", 0) or 0)))
            hms = report.get("hms") or []
            if state in ("RUNNING", "PREPARE"):
                time_part = f", about {rem} minutes remaining" if rem > 0 else ""
                reply = (
                    f"The print is {pct} percent done{time_part}!"
                    if _is_dog()
                    else f"Fabricator active: {pct} percent complete{time_part}."
                )
            elif state == "FINISH":
                reply = "The print is finished!" if _is_dog() else "Fabricator reports the print is complete."
            elif state == "PAUSE":
                reply = f"The print is paused at {pct} percent." if _is_dog() else f"Fabricator paused at {pct} percent."
            else:
                reply = f"The printer is {state.lower()}." if _is_dog() else f"Fabricator state: {state.lower()}."
            if hms:
                reply += f" Warning: {len(hms)} fault code(s) active."
    print(f"[skull] Local printer_status -> {reply}")
    _say(turn, reply)
    return True


def _h_quick_timer(intent, turn: _Turn) -> bool:
    delay = int(intent.args["delay_seconds"])
    msg = str(intent.args.get("message") or "Your timer is up.")
    result = brain._execute_tool(
        "set_reminder",
        {"message": msg, "delay_seconds": delay},
        role=_turn_role(turn),
        from_web=turn.from_web,
    )
    print(f"[skull] Local quick_timer -> {result}")
    if not isinstance(result, str) or not result.startswith("Reminder set"):
        _say(turn, result or "Unable to set that timer.")
        return True
    if delay < 60:
        span = f"{delay} second{'s' if delay != 1 else ''}"
    elif delay % 3600 == 0:
        hrs = delay // 3600
        span = f"{hrs} hour{'s' if hrs != 1 else ''}"
    elif delay % 60 == 0:
        mins = delay // 60
        span = f"{mins} minute{'s' if mins != 1 else ''}"
    else:
        mins, secs = divmod(delay, 60)
        span = f"{mins} minutes and {secs} seconds"
    reply = f"Timer set for {span}!" if _is_dog() else f"Chronometer armed for {span}."
    _say(turn, reply)
    return True


def _match_personality_switch(text: str, ctx) -> intents.Intent | None:
    target = _personality_switch_target(text)
    return intents.Intent("personality_switch", {"target": target}) if target else None


# In order: answers to the skull's own questions first, then commands.
_LOCAL_INTENTS = (
    (intents.maintenance_reply, _h_maintenance_reply),
    (intents.briefing, _h_briefing),
    (intents.screensaver, _h_screensaver),
    (intents.eye_style, _h_eye_style),
    (intents.doom, _h_doom),
    (intents.bards_tale, _h_bards_tale),
    (intents.conversation_reset, _h_conversation_reset),
    (intents.spotify_control, _h_spotify_control),
    (intents.spotify_volume, _h_spotify_volume),
    (intents.dice, _h_dice),
    (_match_personality_switch, _h_personality_switch),
    (intents.display_rotation, _h_display_rotation),
    (intents.voice_wait, _h_voice_wait),
    (intents.wake_sensitivity, _h_wake_sensitivity),
    (intents.mic_sensitivity, _h_mic_sensitivity),
    (intents.volume, _h_volume),
    (intents.quiet_mode, _h_quiet_mode),
    (intents.voice_output, _h_voice_output),
    (intents.sleep_schedule, _h_sleep_schedule),
    (intents.active_game, _h_active_game),
    (intents.shift_mood, _h_shift_mood),
    (intents.show_picture, _h_show_picture),
    (intents.honorific, _h_honorific),
    (intents.response_length, _h_response_length),
    (intents.maintenance_command, _h_maintenance_command),
    (intents.voice_registration, _h_voice_registration),
    (intents.web_access_code, _h_web_access_code),
    (intents.voice_cache_refresh, _h_voice_cache_refresh),
    (intents.tts_switch, _h_tts_switch),
    (intents.dismiss_alerts, _h_dismiss_alerts),
    (intents.candles_control, _h_candles),
    (intents.time_date, _h_time_date),
    (intents.distance, _h_distance),
    (intents.printer_status, _h_printer_status),
    (intents.quick_timer, _h_quick_timer),
    (intents.idle_observation, _h_idle_observation),
)


# Local shortcuts that require an identified owner (matching brain._OWNER_ONLY_TOOLS).
# (_h_web_access_code and _h_voice_registration perform their own owner check with
# recent-face / fresh-unit bootstrap fallback.)
_OWNER_ONLY_LOCAL_HANDLERS = frozenset({
    _h_conversation_reset,
    _h_personality_switch,
    _h_display_rotation,
    _h_voice_wait,
    _h_wake_sensitivity,
    _h_mic_sensitivity,
    _h_voice_output,
    _h_sleep_schedule,
    _h_honorific,
    _h_maintenance_command,
    _h_voice_cache_refresh,
    _h_tts_switch,
})


def _run_local_intents(turn: _Turn) -> bool:
    """Run the local intent table; True if the turn was finished without the model."""
    from games import console
    from games.doom import agent as doom
    playing = console.current()
    ctx = intents.Context(
        screensavers=tuple(display.get_screensaver_names()),
        game_running=playing is not None and playing is not doom,
        doom_running=playing is doom,
        awaiting_briefing=turn.briefing_awaiting,
        pending_maintenance=turn.pending_maintenance is not None,
        eye_styles=display.eye_style_phrases(),
    )
    from core import home_assistant
    household_audio = home_assistant.targets_household_audio(turn.text)
    for matcher, handler in _LOCAL_INTENTS:
        if household_audio and matcher in (intents.spotify_control, intents.spotify_volume, intents.volume):
            continue
        intent = matcher(turn.text, ctx)
        if intent is None:
            continue
        print(f"[skull] Local intent: {intent.kind}" + (f" {intent.args}" if intent.args else ""))
        if handler in _OWNER_ONLY_LOCAL_HANDLERS and not _is_owner_turn(turn):
            return _deny_non_owner(turn, "change system settings")
        if handler(intent, turn):
            return True
    return False



# ── Unprompted speech ────────────────────────────────────────────────────────

def _deliver(ann: announcements.Announcement, on_wake) -> bool:
    """Speak one queued announcement. Returns True if the wake word interrupted it,
    in which case the ducking and speech-active state are left as on_wake() set them
    for the command that is about to be recorded."""
    if ann.still_valid and not ann.still_valid():
        return False
    if quiet.is_silent() and not ann.bypass_silent:
        print(f"[skull] Silent mode — dropping {ann.source} announcement.")
        # Worth knowing about later (the printer holds its own notice): lit on the
        # right eye, and read back when the owner acknowledges.
        if ann.priority <= announcements.NOTICE and ann.text and not ann.source.startswith(("printer", "held")):
            notices.add_missed(ann.text)
        return False
    if ann.skip_if_music and spotify_ctrl.is_playing():
        print(f"[skull] Music playing — dropping {ann.source} announcement.")
        return False
    print(f"[skull] {ann.source}: {ann.text if ann.text else '(audio)'}")
    interrupted = False
    try:
        set_speech_active(True)
        if ann.duck_music:
            spotify_ctrl.duck()
        if ann.wav is not None:
            wav = ann.wav
        elif ann.source == "doom":
            # These lines recur across games. Reuse the same voice cache as boot phrases.
            wav = tts.synthesize(ann.text, elevenlabs_fn=_eleven_cached)
        else:
            wav = tts.synthesize(ann.text)
        if ann.still_valid and not ann.still_valid():
            return False
        if ann.ping:
            sfx.play_blocking(ann.ping, config.VOICE_OUTPUT_DEVICE)
        eyes.on()
        display.on()
        interrupted = _speak_interruptible(wav, on_wake)
    except Exception as e:
        print(f"[skull] {ann.source} announcement error: {e}")
        eyes.off()
        display.idle()
    finally:
        if not interrupted:
            set_speech_active(False)
            if ann.duck_music:
                spotify_ctrl.restore()
        if ann.then is not None:
            try:
                ann.then()
            except Exception as e:
                print(f"[skull] {ann.source} follow-up error: {e}")
    return interrupted



def _preload_runtime_models() -> None:
    """Warm up Silero VAD, neural speaker ID ONNX session, and (when active) local Piper TTS
    at boot so the very first voice turn pays zero cold-start model load penalty without
    pinning Piper ONNX weights in RAM on a 2 GiB Pi when ElevenLabs is active."""
    if config.VAD_ENABLED:
        try:
            vad.load()
            vad.load_slicer()
        except Exception as e:
            print(f"[skull] Boot VAD preload skipped: {e}")
    try:
        from core import speaker_id
        speaker_id.load_model()
        speaker_id._get_session(allow_download=False)
    except Exception as e:
        print(f"[skull] Boot speaker_id preload skipped: {e}")
    use_eleven = (
        config.TTS_BACKEND.lower() == "elevenlabs"
        and bool((getattr(config, "ELEVENLABS_API_KEY", "") or "").strip())
    )
    if not use_eleven:
        try:
            tts.preload_piper()
        except Exception as e:
            print(f"[skull] Boot Piper preload skipped: {e}")


def main():
    audio.wait_for_sound_server()
    brain.register_reload_cb(refresh_voice_cache)
    # Voice turns require physical 4-digit eye-code confirmation; authenticated
    # web remote turns (from_web=True) execute directly since remote users cannot read the eye.
    brain.register_update_cb(lambda from_web=False: self_update() if from_web else request_maintenance("update"))
    brain.register_reboot_cb(lambda from_web=False: reboot_system() if from_web else request_maintenance("reboot"))
    brain.register_shutdown_cb(lambda from_web=False: shutdown_system() if from_web else request_maintenance("shutdown"))
    brain.register_purge_identity_cb(lambda name: request_maintenance("purge", name))
    brain.register_overwrite_face_cb(lambda name: request_maintenance("overwrite_face", name))
    brain.register_overwrite_voice_cb(lambda name: request_maintenance("overwrite_voice", name))
    brain.register_forget_carried_speaker_cb(forget_carried_speaker)
    brain.register_switch_personality_cb(switch_personality)
    brain.register_confirm_action_cb(request_maintenance)
    from core import identity
    identity.register_departure_cb(_on_tof_departure)

    # Restore the last volume asked for (50% the first time)
    try:
        _boot_volume = audio.saved_volume(50)
        audio.set_system_volume(f"{_boot_volume}%")
        print(f"[skull] Boot volume initialized to {_boot_volume}%")
    except Exception as e:
        print(f"[skull] Failed to set boot volume: {e}")

    eyes.setup(config.EYE_LED_PIN, config.EYE_LED_COUNT, config.EYE_LED_ORDER)
    candles.setup(config.CANDLE_PIN)
    candles.on()  # ambient — flicker for as long as the skull is powered
    display.setup()
    display.set_mood(mood.get())
    display.start_omnissiah_glyph(4.0)
    from core import proximity
    proximity.start()
    camera.start()
    temperature.start()
    temperature.start_power_monitor()
    bambu_ctrl.init(_speak_bambu_notification)
    bambu_ctrl.get_monitor().start()
    notices.on_clear(notices.PRINT_DONE, _stop_printer_repeats)
    notices.on_clear(notices.PRINT_ERROR, _stop_printer_repeats)
    eye_watch.start()
    threading.Thread(target=_spotify_poller_loop, daemon=True).start()
    from core import ambient_music
    # A remembered Bluetooth speaker is reconnected without being asked; this is a
    # no-op unless BLUETOOTH_BACKEND=dbus and one has been chosen before.
    try:
        from core import bluetooth_ctrl
        bluetooth_ctrl.start_background()
    except Exception as e:
        print(f"[skull] Bluetooth manager did not start: {e}")
    ambient_music.register_main_hooks(_speak_interruptible, is_speech_active)
    ambient_music.start()
    from core import web

    web.set_biometrics_runner_active(True)
    web.register_purge_request_cb(lambda name: request_maintenance("purge", name))
    web.register_setup_complete_cb(stop_setup_repeater)
    web.start()
    watchdog.start()
    print(f"[skull] {config.SKULL_NAME} online.")
    audio.optimize_mic_levels()
    try:
        import sounddevice as sd
        devices = sd.query_devices()
        mic_label = f"device {config.MIC_DEVICE_INDEX}" if config.MIC_DEVICE_INDEX is not None and config.MIC_DEVICE_INDEX >= 0 else "system default"
        out_label = f"device {config.VOICE_OUTPUT_DEVICE}" if config.VOICE_OUTPUT_DEVICE is not None else "system default"
        print(f"[skull] Mic: {mic_label}  |  Output: {out_label}")
        print(f"[skull] Available devices:\n{devices}")
    except Exception:
        pass

    # Honour RESET_VOICE_CACHE before anything reads the cache, so the boot phrase
    # and preloaded phrases regenerate with the current ElevenLabs voice this run.
    reset_voice_cache_if_requested()

    # Pre-synthesize phrases and warm up ONNX/TTS runtime models in background
    # while the boot phrase is being generated.
    threading.Thread(target=_preload_phrases, daemon=True, name="preload-phrases").start()
    threading.Thread(target=_preload_runtime_models, daemon=True, name="preload-models").start()

    sfx.play("skull_boot", config.VOICE_OUTPUT_DEVICE)
    display.start_omnissiah_glyph(4.0)

    # ── First-Boot / Unconfigured Appliance Check ──────────────────────────────

    from core import wifi_provisioner

    def _on_wifi(status: dict) -> bool:
        return bool(status.get("connected")) and not status.get("is_ap")

    wifi_status = wifi_provisioner.get_status(force=True)
    if config.is_configured() and not _on_wifi(wifi_status):
        # A configured unit without Wi-Fi: drop any leftover hotspot and give
        # NetworkManager a minute to reconnect (slow router, brief outage) before
        # falling back to setup mode.
        if wifi_status.get("is_ap"):
            wifi_provisioner.stop_hotspot()
        print("[skull] Configured but not on Wi-Fi — waiting for the network to come up...")
        deadline = time.time() + 60.0
        while time.time() < deadline and not _on_wifi(wifi_status) and not _shutdown_event.is_set():
            watchdog.beat()
            if _shutdown_event.wait(2.0):
                break
            wifi_status = wifi_provisioner.get_status(force=True)

    if (not config.is_configured() or not _on_wifi(wifi_status)) and not _shutdown_event.is_set():
        print("[skull] Appliance is unconfigured or has no Wi-Fi — raising setup hotspot AP...")
        wifi_provisioner.start_hotspot()
        _start_setup_announcement_repeater(120.0)
        print("[skull] Remaining in setup mode loop awaiting user provisioning...")
        # Stay here until the unit is configured AND on a real network. Previously a
        # configured unit left this loop at once and ran with the hotspot still up,
        # so it had no internet until someone intervened by hand.
        while (not config.is_configured() or not _on_wifi(wifi_status)) and not _shutdown_event.is_set():
            watchdog.beat()
            if _shutdown_event.wait(1.0):
                break
            wifi_status = wifi_provisioner.get_status(force=True)
        stop_setup_repeater()
        wifi_provisioner.stop_hotspot()
        if not _shutdown_event.is_set():
            print("[skull] Setup completed and network connected — proceeding to active operating mode.")
    
    try:
        boot_wav = _load_or_record_boot_wav()
        eyes.on()
        display.on()
        display.start_omnissiah_glyph(6.0)
        audio.play_wav_bytes(boot_wav, output_device=config.VOICE_OUTPUT_DEVICE)
    except Exception as e:
        print(f"[skull] Boot phrase error: {e}")
        time.sleep(0.5)
    finally:
        eyes.off()
        display.idle()
        global _startup_complete
        _startup_complete = True
        threading.Thread(target=_morning_greeting_watcher, daemon=True).start()




    skip_wake_word = False
    skip_ack = False
    woke_on_barge = False
    _IDLE_MIN, _IDLE_MAX = 5 * 60, 10 * 60  # seconds

    is_answering_question = False

    # Morning briefing state — reset each calendar day at the top of the loop.
    # _briefing_offered:          True once we've asked "ready for briefing?" today
    # _briefing_awaiting_response: True while we're listening for the yes/no reply.
    _briefing_offered = False
    _briefing_awaiting_response = False
    _briefing_day = time.strftime("%Y-%m-%d")
    # (action, expires_at) while waiting for a spoken yes/no on update/reboot/shutdown.
    _pending_maintenance = None

    try:
      while not _shutdown_event.is_set():
        watchdog.beat()
        try:
            # Back at idle — undo any music ducking asynchronously (never when jumping
            # straight into a barge-in or auto-listen follow-up where music stays ducked).
            if not skip_wake_word:
                run_background_task(spotify_ctrl.restore)

            if time.strftime("%Y-%m-%d") != _briefing_day:
                _briefing_day = time.strftime("%Y-%m-%d")
                _briefing_offered = False
                _briefing_awaiting_response = False

            if not skip_wake_word:
                set_speech_active(False)

            # Immediate feedback the moment the wake word fires: flash the eyes right
            # away, dip music asynchronously, and play the wake ping without HTTP lag.
            def on_wake():
                set_speech_active(True)
                eyes.wake()
                run_background_task(spotify_ctrl.duck)
                sfx.play_blocking("wake_ping", config.VOICE_OUTPUT_DEVICE)

            ambient_music.register_on_wake_cb(on_wake)

            # Expire any unanswered maintenance / eye-code prompt right away so its
            # eye indicator, confirmation code, and announcement gate never stick.
            _pending_maintenance = _cleanup_expired_maintenance(_pending_maintenance)

            # ── 00. Web Remote biometric enrollment & eye-code purge requests ────
            # Handled BEFORE reminders, announcements, briefing offers, and wake-word
            # listening so guided enrollment / eye-code prompts never collide with
            # unprompted speech or barge-in mic capture.
            from core import web
            if not skip_wake_word and not _pending_maintenance:
                _bio_job = web.pop_biometrics_enroll_job()
                if _bio_job is not None:
                    _bio_tok, _bio_kind, _bio_name = _bio_job
                    _run_web_biometrics_enroll(_bio_kind, _bio_name, token=_bio_tok)
                    continue

            _oob_maint = _take_maintenance_request()
            if _oob_maint is not None:
                _req_action, _req_arg = _oob_maint
                _ttl = _EYE_CODE_CONFIRM_SECS if _req_action in _EYE_CODE_ACTIONS else _MAINT_CONFIRM_SECS
                _pending_maintenance = (_req_action, _req_arg, time.time() + _ttl)
                eyes.set_confirming(_pending_maintenance[2])
                _arm_eye_code_if_needed(_req_action)
                try:
                    set_speech_active(True)
                    eyes.on()
                    if _speak_interruptible(tts.synthesize(_maintenance_prompt(_req_action, _req_arg)), on_wake):
                        woke_on_barge = True
                except Exception:
                    set_speech_active(False)
                skip_wake_word = True
                skip_ack = True

            # ── 0. Unprompted speech ─────────────────────────────────────────────
            # Warnings, reminders, printer events, hymn snippets and camera
            # observations all arrive through the announcements queue (from their own
            # threads) and are spoken here, in priority order, never during a turn.
            _defer_unprompted = _should_defer_unprompted_speech(
                _pending_maintenance, skip_wake_word=skip_wake_word
            )
            if not _defer_unprompted:
                for _rem in reminders.get_due():
                    reminders.announce_due(_rem)
                _queued = announcements.drain()
                for _i, _ann in enumerate(_queued):
                    if _deliver(_ann, on_wake):
                        # The wake word cut in: stop announcing and listen. The rest go
                        # back on the queue rather than being spoken over the command.
                        skip_wake_word = True
                        woke_on_barge = True
                        announcements.requeue(_queued[_i + 1:])
                        break

            # ── 0a2. Offer the briefing after a proximity morning greeting ──────────
            if not _defer_unprompted and _morning_briefing_offer_pending.is_set():
                _morning_briefing_offer_pending.clear()
                if brain.is_daily_briefing_due() and not _briefing_offered:
                    _briefing_offered = True
                    _briefing_awaiting_response = True
                    print("[skull] Morning greeting delivered. Offering morning briefing.")
                    try:
                        set_speech_active(True)
                        offer_text = _briefing_offer_text()
                        brain.record_assistant_turn(offer_text)
                        offer_wav = tts.synthesize(offer_text)
                        eyes.on()
                        if _speak_interruptible(offer_wav, on_wake):
                            woke_on_barge = True
                        skip_wake_word = True  # listen immediately for yes/no
                        skip_ack = True  # suppress the normal wake ack for this response
                    except Exception as e:
                        print(f"[skull] Briefing offer failed: {e}")
                        _briefing_awaiting_response = False
                        set_speech_active(False)
                    continue

            # Check for web command
            web_item = web.get_queued_command()
            web_wake = web.pop_wake_request()

            run_brain = False
            from_web = False
            speaker_rejected = False
            _id_refresh = True
            _turn_wake_wav = None
            if web_item:
                wake_word.clear_last_wake_audio()
                if len(web_item) == 3:
                    user_text, speaker_name, from_web = web_item
                else:
                    user_text, speaker_name = web_item
                    from_web = True
                if not speaker_name:
                    speaker_name = config.owner_name() or "Owner"
                run_brain = True
                skip_ack = True
                play_ack_sound = False
                is_answering_question = False
                print(f"[skull] Processing web input for {speaker_name}...")
            elif web_wake:
                skip_wake_word = True

            # ── 1. Wait for wake word (skip after a barge-in interruption) ────────
            if not run_brain:
                if skip_wake_word:
                    skip_wake_word = False
                    already_woke = woke_on_barge
                    woke_on_barge = False
                    wake_word.clear_last_wake_audio()
                    if not already_woke:
                        on_wake()
                    if skip_ack:
                        is_answering_question = True
                        skip_ack = False
                        _barge_wav = None
                        play_ack_sound = False
                    else:
                        is_answering_question = False
                        # Use pre-cached barge-in phrases only — never block barge-in on live TTS.
                        _barge_wav = random.choice(_barge_wavs) if _barge_wavs else None
                        play_ack_sound = True
                else:
                    is_answering_question = False
                    play_ack_sound = True
                    _idle_cancel = threading.Event()
                    _idle_fired = threading.Event()

                    def _idle_and_reminder_watcher():
                        # Ends the wake-word wait when it's time for an idle remark, when a
                        # reminder comes due, or when anything else is queued to be said.
                        delay = random.uniform(_IDLE_MIN, _IDLE_MAX)
                        t_end = time.time() + delay
                        while not _idle_cancel.is_set() and not _shutdown_event.is_set():
                            now = time.time()
                            if now >= t_end:
                                _idle_fired.set()
                                _idle_cancel.set()
                                return
                            for _rem in reminders.get_due():
                                reminders.announce_due(_rem)
                            if announcements.pending():
                                _idle_cancel.set()
                                return
                            _idle_cancel.wait(timeout=min(2.0, max(0.1, t_end - now)))

                    run_background_task(_idle_and_reminder_watcher)

                    # Web commands and announcements from other threads end the wait too.
                    web.register_cancel_event(_idle_cancel)
                    announcements.register_wakeup(_idle_cancel)

                    detected = wake_word.wait_for_wake_word(
                        on_detected=on_wake,
                        cancel=_AnyEvent(_idle_cancel, _shutdown_event),
                    )
                    _idle_cancel.set()  # stop background threads if wake word fired first

                    web.register_cancel_event(None)
                    announcements.register_wakeup(None)

                    if _shutdown_event.is_set():
                        break

                    # Check if a web command came in during the wait
                    web_item = web.get_queued_command()
                    if not detected and web_item:
                        if len(web_item) == 3:
                            user_text, speaker_name, from_web = web_item
                        else:
                            user_text, speaker_name = web_item
                            from_web = True
                        if not speaker_name:
                            speaker_name = config.owner_name() or "Owner"
                        run_brain = True
                        skip_ack = True
                        play_ack_sound = False
                        is_answering_question = False
                    elif not detected and web.pop_wake_request():
                        skip_wake_word = True
                        continue
                    elif not detected and announcements.pending():
                        continue  # spoken at the top of the loop

                    elif not detected and _idle_fired.is_set():
                        _maybe_drift_mood()
                        if quiet.is_silent():
                            print("[skull] Idle timeout — silent mode active, holding tongue.")
                            continue  # back to listening; no unprompted observation
                        print("[skull] Idle timeout — generating ambient utterance...")
                        try:
                            utterance = brain.idle_utterance()
                        except Exception as e:
                            print(f"[skull] Idle utterance error: {e}")
                            utterance = None
                        if utterance and _deliver(announcements.Announcement(
                                priority=announcements.OBSERVATION, text=utterance, source="idle"), on_wake):
                            skip_wake_word = True
                            woke_on_barge = True
                        continue  # back to listening without going through record/transcribe

                    elif not detected and _morning_briefing_offer_pending.is_set():
                        continue  # briefing offer queued — spoken at the top of the loop

                    elif not detected:
                        # No wake word and no other reason to act (a listener error or a
                        # queued background task): go back to the top — never fall through
                        # to recording, which made the skull say "Yes?" unprompted.
                        continue

                    if not run_brain:
                        _barge_wav = None
                        speaker_name = None
                        _turn_wake_wav = wake_word.pop_last_wake_audio()

            if not run_brain:
                # ── 2. Play wake ack, then record ────────────────────────────────────────
                # The transcription session connects in the background now, while the
                # wake phrase plays, so it is open by the time recording starts; the
                # recording is streamed into it and the batch call is the fallback.
                _stt_stream = transcribe.StreamingTranscriber() if transcribe.streaming_available() else None
                if _stt_stream is not None:
                    _stt_stream.start()

                # Wake phrase plays first (blocking) so the mic doesn't pick up the skull's
                # own speaker output. Recording starts after playback finishes.
                _played_ack = False
                if play_ack_sound:
                    if _barge_wav is not None:
                        try:
                            audio.play_wav_bytes(_barge_wav, output_device=config.VOICE_OUTPUT_DEVICE)
                            _played_ack = True
                        except Exception:
                            pass
                    elif _wake_wavs:
                        try:
                            audio.play_wav_bytes(
                                random.choice(_wake_wavs),
                                output_device=config.VOICE_OUTPUT_DEVICE,
                            )
                            _played_ack = True
                        except Exception:
                            pass

                _rec_pcm: list = [None]
                _rec_exc: list = [None]
                _rec_done = threading.Event()

                # Answering an open question or 4-digit eye-code prompt allows longer pauses
                # within the reply (1.5s); quick yes/no confirmations keep the snappy default.
                _is_yesno_followup = bool(
                    _briefing_awaiting_response
                    or (_pending_maintenance is not None and _pending_maintenance[0] not in _EYE_CODE_ACTIONS)
                )
                rec_secs = 30 if is_answering_question else config.RECORD_SECONDS
                silence_dur = 4.5 if is_answering_question else config.SILENCE_DURATION
                end_silence = (
                    max(config.VAD_END_SILENCE, 1.5)
                    if (is_answering_question and not _is_yesno_followup)
                    else config.VAD_END_SILENCE
                )
                _vad = vad.load() if config.VAD_ENABLED else None

                def _do_record():
                    try:
                        print(f"[skull] Recording settings: max_secs={rec_secs}, start_wait={silence_dur}, "
                              f"end_silence={end_silence if _vad else 'rms'}, stream_stt={'on' if _stt_stream else 'off'}")
                        _rec_pcm[0] = audio.record(
                            seconds=rec_secs,
                            device_index=config.MIC_DEVICE_INDEX,
                            silence_threshold=config.SILENCE_THRESHOLD,
                            silence_duration=silence_dur,
                            vad=_vad, vad_threshold=config.VAD_THRESHOLD, vad_end_silence=end_silence,
                            on_audio=_stt_stream.feed if _stt_stream is not None else None,
                        )
                    except Exception as e:
                        _rec_exc[0] = e
                    finally:
                        _rec_done.set()

                threading.Thread(target=_do_record, daemon=True).start()
                print("[skull] Recording... (speak now)")
                if not _rec_done.wait(timeout=rec_secs + 15.0):
                    # record() enforces its own hard deadline and closes its stream
                    # from its own thread; sd.stop() here never touched that stream and
                    # cross-thread PortAudio calls are what used to crash (double free).
                    # Just abandon the (daemon) recorder thread and go back to listening.
                    print("[skull] Recording hung — abandoning this recording")
                    if _stt_stream is not None:
                        _stt_stream.abort()
                    set_speech_active(False)
                    eyes.off()
                    continue

                if _rec_exc[0] is not None:
                    if _stt_stream is not None:
                        _stt_stream.abort()
                    err_str = str(_rec_exc[0])
                    # PaErrorCode -9985 = paDeviceUnavailable — audio device not ready yet
                    # (e.g. PipeWire startup race on boot). Back off silently rather than
                    # playing the "negative" sound and immediately retrying, which creates
                    # an audible loop every ~3 seconds until the device settles.
                    if "-9985" in err_str or "unavailable" in err_str.lower():
                        print(f"[skull] Audio device unavailable, backing off 5s...")
                        import time as _time
                        _time.sleep(5.0)
                    else:
                        print(f"[skull] Audio record error: {_rec_exc[0]}")
                        sfx.play("negative", config.VOICE_OUTPUT_DEVICE)
                    eyes.off()
                    continue

                pcm, pcm_rate = _rec_pcm[0]
                max_rms = audio.max_window_rms(pcm, pcm_rate) if pcm else 0.0
                _has_speech = bool(pcm) and max_rms >= config.SILENCE_THRESHOLD
                if (
                    not _has_speech
                    and pcm
                    and config.VAD_ENABLED
                    and max_rms >= config.SILENCE_THRESHOLD * config.FALSE_WAKE_RMS_RATIO
                ):
                    try:
                        import numpy as _np
                        _pcm16k_bytes, _ = audio.to_speech_rate(pcm, pcm_rate)
                        _, _vad_secs = vad.extract_speech_pcm(
                            _np.frombuffer(_pcm16k_bytes, dtype=_np.int16),
                            threshold=config.VAD_THRESHOLD,
                        )
                        if _vad_secs >= 0.45:
                            _has_speech = True
                            print(
                                f"[skull] Quiet speech rescued by Silero VAD "
                                f"({_vad_secs:.2f}s, peak RMS {max_rms:.1f})"
                            )
                    except Exception as e:
                        print(f"[skull] Quiet-speech VAD check error: {e}")
                if not _has_speech:
                    print(f"[skull] No speech detected (peak RMS {max_rms:.1f} < threshold {config.SILENCE_THRESHOLD}) — acknowledging silence.")
                    if _stt_stream is not None:
                        _stt_stream.abort()
                    eyes.off()
                    _acknowledge_silence(max_rms)
                    continue

                eyes.off()

                # ── 3. Transcribe ──────────────────────────────────────────────────────
                wav = audio.pcm_to_wav_bytes(pcm, pcm_rate)
                if config.AUDIO_DEBUG:
                    dbg_path = config.data_path("skull_debug.wav")
                    config.atomic_write(dbg_path, wav, mode=0o600)
                    print(f"[skull] DEBUG: saved recording to {dbg_path} (mode 0600)")

                # Speaker ID (local, full-rate audio) runs alongside the Whisper upload,
                # which only needs 16 kHz audio (3x smaller than the mic's native rate).
                _spk_result = [None]
                _spk_wav = wav
                global _barge_in_at
                if time.time() - _barge_in_at < _BARGE_IN_RECENT_SECS:
                    _barge_in_at = 0.0
                    _turn_wake_wav = None
                    # Only trim leading echo residue on the no-ack path where recording
                    # started immediately after interrupted playback; when an ack phrase
                    # already played blocking to completion, playback was already silent.
                    if not _played_ack:
                        _trimmed = audio.drop_leading(pcm, pcm_rate, _BARGE_IN_TRIM_SECS)
                        if len(_trimmed) < len(pcm):
                            _spk_wav = audio.pcm_to_wav_bytes(_trimmed, pcm_rate)
                            print(f"[skull] Barged-in command (no ack): scoring the voice without its "
                                  f"first {_BARGE_IN_TRIM_SECS:.1f}s of echo residue.")

                def _identify_speaker():
                    try:
                        from core import speaker_id
                        _spk_result[0] = speaker_id.identify_speaker_result(
                            _spk_wav, wake_wav=_turn_wake_wav
                        )
                    except Exception as e:
                        print(f"[skull] Speaker identification error: {e}")

                _spk_thread = threading.Thread(target=_identify_speaker, daemon=True)
                _spk_thread.start()

                print("[skull] Transcribing...")
                try:
                    user_text = None
                    if _stt_stream is not None:
                        _t0 = time.monotonic()
                        user_text = _stt_stream.finish(timeout=4.0)
                        if not user_text:
                            # None: streaming failed. "": it heard nothing (or only the prompt
                            # words) in a recording the VAD/RMS gate said had speech — the
                            # batch call gets a second opinion before we say "I hear nothing".
                            print("[skull] Streamed transcript unavailable or empty — using the batch call.")
                            user_text = None
                        else:
                            print(f"[skull] Streamed transcript ready {time.monotonic() - _t0:.2f}s after end of speech.")
                    if user_text is None:
                        _stt_wav = audio.pcm_to_wav_bytes(*audio.to_speech_rate(pcm, pcm_rate))
                        user_text = transcribe.transcribe(_stt_wav)
                    _spk_thread.join(timeout=10.0)
                    _res = _spk_result[0]
                    if _res is not None:
                        from core import identity as _identity, proximity as _proximity
                        _tof_cm = _proximity.get_latest_distance_cm() if _proximity.available() else None
                        speaker_name, _id_reason = _identity.apply_voice_result(_res, tof_cm=_tof_cm)
                        speaker_rejected = (_res.status == "reject")
                        _id_refresh = _id_reason in ("voice_accept", "voice_face_confirmed")
                        if _id_reason == "voice_face_confirmed":
                            print(f"[skull] Confirmed borderline voice '{speaker_name}' via recent face match.")
                    else:
                        speaker_name = None
                        speaker_rejected = False
                        _id_refresh = True
                except Exception as e:
                    print(f"[skull] STT error: {e}")
                    _explain_stt_failure(e)
                    continue

                if not user_text:
                    print("[skull] No speech detected — acknowledging silence.")
                    _acknowledge_silence()
                    continue

            if not from_web:
                speaker_name = _carry_speaker_forward(speaker_name, rejected=speaker_rejected, refresh=_id_refresh)
            spk_label = speaker_name if speaker_name else "User"
            print(f"[skull] Heard ({spk_label}): {user_text}")

            _t = user_text.lower()

            # ── 3a. Local intents (handled without the model) ─────────────────────
            turn = _Turn(user_text=user_text, text=_t, speaker_name=speaker_name, on_wake=on_wake,
                         briefing_awaiting=_briefing_awaiting_response,
                         pending_maintenance=_pending_maintenance,
                         from_web=from_web)
            handled = _run_local_intents(turn)
            _briefing_awaiting_response = turn.briefing_awaiting
            _pending_maintenance = turn.pending_maintenance
            eyes.set_confirming(_pending_maintenance[2] if _pending_maintenance else None)
            skip_wake_word = skip_wake_word or turn.skip_wake_word
            skip_ack = skip_ack or turn.skip_ack
            woke_on_barge = woke_on_barge or turn.woke_on_barge
            if handled:
                continue

            # ── 4. Generate response ───────────────────────────────────────────────
            # Delayed, cancellable acknowledgement (skipped for hymn requests and fast
            # replies whose first sentence arrives within _ACK_DELAY_SECS).
            _HYMN_TRIGGERS = ("hymn", "hymnos", "sacred music", "sacred chant", "play a hymn", "play hymn", "sing a hymn")
            _is_hymn_req = any(tr in user_text.lower() for tr in _HYMN_TRIGGERS)

            global _active_ack_cancel
            _turn_reply_started.clear()
            _cancel_ack = threading.Event()
            _active_ack_cancel = _cancel_ack
            _cancel_cog = threading.Event()
            if _is_hymn_req:
                _cancel_ack.set()
                _cancel_cog.set()  # suppress cogitation thinking phrases for hymn requests
            else:
                # On its own thread: the model starts working immediately, and if the
                # first sentence finishes within _ACK_DELAY_SECS we skip the filler.
                threading.Thread(target=_acknowledge, args=(_cancel_ack,), daemon=True).start()

            print("[skull] Consulting the Machine God...")
            display.think()  # spin the cog while the brain cogitates
            eyes.think()     # and ping-pong the eyes
            cog_thread = threading.Thread(target=_cogitation_loop, args=(_cancel_cog,), daemon=True)
            cog_thread.start()

            def _on_first_clip() -> None:
                _turn_reply_started.set()
                _cancel_ack.set()
                _cancel_cog.set()

            # The reply is spoken sentence by sentence as the model streams it; the
            # first clip cancels any pending acknowledgement, search filler, and cogitation.
            _streamer = _ReplyStreamer(on_wake, on_first_clip=_on_first_clip)
            _brain_failed = False
            try:
                reply, spotify_cmds = brain.respond(
                    user_text,
                    speaker_name=speaker_name,
                    on_tool_use=_announce_search,
                    on_text=None if _is_hymn_req else _streamer.feed,
                    on_before_tools=None if _is_hymn_req else _streamer.pause_for_tools,
                    on_flush_text=None if _is_hymn_req else _streamer.flush_text,
                    cancel_event=None if _is_hymn_req else _streamer.interrupted_event,
                    from_web=from_web,
                )
            except Exception as e:
                print(f"[skull] Brain error: {e}")
                _brain_failed = True
                _streamer.cancel()
            finally:
                _streamer.end_of_text()
                _turn_reply_started.set()
                _cancel_ack.set()
                _active_ack_cancel = None
                _cancel_cog.set()
                cog_thread.join()

            if _brain_failed:
                _streamer.wait()
                display.idle()
                # Say something rather than going silent, so a failed turn is obvious.
                if config.PERSONALITY.get("eye_animation") == "dog":
                    _err_line = "Oops, my thoughts got all tangled! Can you ask me again?"
                else:
                    _err_line = "My cogitators falter, Master. The noosphere does not answer. Ask again."
                try:
                    eyes.on()
                    if _speak_interruptible(tts.synthesize(_err_line), on_wake):
                        skip_wake_word = True
                        woke_on_barge = True
                except Exception:
                    eyes.off()
                continue

            print(f"[skull] {config.SKULL_NAME}: {reply}")

            # ── 4b. Execute commands ───────────────────────────────────────────────
            # Runs while the tail of a streamed reply may still be playing. A Spotify
            # failure replaces the reply below; if the reply was already spoken, the
            # error line is spoken on its own afterwards.
            _spotify_err_text = None
            if not spotify_cmds:
                print("[skull] No Spotify command parsed from reply.")
            for cmd in spotify_cmds:
                print(f"[skull] Spotify command: {cmd}")
                try:
                    if spotify_ctrl.is_configured():
                        if cmd[0] == "play":
                            device_name = cmd[2] if len(cmd) > 2 else config.SPOTIFY_DEVICE_NAME
                            res = spotify_ctrl.search_and_play(cmd[1], device_name=device_name)
                            print(f"[skull] Spotify: {res.label or res.kind}"
                                  f"{' — ' + res.detail if res.detail else ''}")
                            if not res.ok:
                                err_text = _spotify_failure_line(res)
                                reply = err_text
                                _spotify_err_text = err_text
                        elif cmd[0] == "pause":
                            spotify_ctrl.pause()
                        elif cmd[0] == "resume":
                            spotify_ctrl.resume()
                        elif cmd[0] == "skip":
                            spotify_ctrl.skip()
                        elif cmd[0] == "transfer":
                            device_name = cmd[1]
                            result = spotify_ctrl.transfer(device_name)
                            print(f"[spotify] Transfer result: {result}")
                    else:
                        print("[skull] Spotify command ignored — SPOTIFY_CLIENT_ID/SECRET not set in .env")
                except Exception as e:
                    print(f"[skull] Command error: {e}")

            # Let a streamed reply finish playing before deciding what else to say.
            interrupted = _streamer.wait()

            # If play_idle_animation was called, suppress speaking response
            if "play_idle_animation" in brain.last_turn_tools():
                print("[skull] Suppressing verbal response for play_idle_animation command")
                display.idle()
                display.stop_noosphere_scan()
                display.stop_auspex_scan()
                continue
            # If switch_personality was called, suppress the LLM's hallucinated response and replace it with the farewell message.
            if _pending_system_command and _pending_system_command.startswith("switch_"):
                target = _pending_system_command.split("_")[1]
                if target == "omega7":
                    reply = "Switching over to Omega-7 now! Be good while I'm gone — I'll miss you! Woof!"
                else:
                    reply = "Transferring control to the biological canine unit Jax. The Emperor protects. Farewell."
                print(f"[skull] Overriding LLM reply with switch farewell: {reply}")

            # ── 5/6. Speak ─────────────────────────────────────────────────────────
            try:
                if _streamer.spoke:
                    # Already spoken sentence by sentence as the model streamed it.
                    # Only a Spotify failure found afterwards still needs a voice.
                    if _spotify_err_text and not interrupted:
                        eyes.on()
                        interrupted = _speak_interruptible(tts.synthesize(_spotify_err_text), on_wake)
                else:
                    # Nothing was streamed (hymn request, a reply-replacing tool, or a
                    # reply that only exists in post-processing): synthesize the whole
                    # reply now. Pipelined: the first sentence is spoken while the rest
                    # is synthesized in the background.
                    tts_text = reply
                    _first_text, _rest_text = _split_for_pipelining(tts_text)
                    _rest_wav = [None]
                    _rest_ready = threading.Event()
                    if _rest_text:
                        def _synth_rest():
                            try:
                                _rest_wav[0] = tts.synthesize(_rest_text)
                            except Exception as e:
                                print(f"[skull] TTS error on reply remainder: {e}")
                            finally:
                                _rest_ready.set()

                        threading.Thread(target=_synth_rest, daemon=True).start()
                    try:
                        # synthesize() already falls back from ElevenLabs to local Piper on
                        # quota exhaustion; reaching this except means Piper failed too, so
                        # drop to the OS system voice as a last resort.
                        speech_wav = tts.synthesize(_first_text)
                    except Exception as e:
                        print(f"[skull] TTS error: {e} — using system TTS.")
                        try:
                            tts.synthesize_fallback(tts_text)
                        except Exception as fe:
                            print(f"[skull] System TTS error: {fe}")
                        display.idle()  # stop the thinking spin; no amplitude path ran
                        continue

                    interrupted = _speak_interruptible(speech_wav, on_wake)
                    if _rest_text and not interrupted:
                        _rest_ready.wait(timeout=30.0)
                        if _rest_wav[0]:
                            eyes.on()
                            interrupted = _speak_interruptible(_rest_wav[0], on_wake)
                clean_reply = re.sub(r"\[.*?\]", "", reply).strip()
                ends_with_question = clean_reply.endswith("?")
                has_question = config.AUTO_LISTEN_ON_QUESTION and ends_with_question
                if interrupted or has_question:
                    # Wake word already heard or question asked; go straight to recording next iteration.
                    skip_wake_word = True
                    if interrupted:
                        woke_on_barge = True
                    elif has_question:
                        print("[skull] Question detected in reply — auto-listening enabled.")
                        skip_ack = True
            finally:
                display.stop_noosphere_scan()
                display.stop_auspex_scan()

            # ── 7. Morning briefing offer (once per day, after first interaction) ───────
            # Only fires when the first turn of the day completes cleanly at idle
            # (not mid-question, not mid-barge-in, and not during active auto-listen).
            if brain.is_daily_briefing_due() and not _briefing_offered and not quiet.is_in_sleep_hours():
                if not skip_wake_word and not interrupted and not has_question:
                    _briefing_offered = True
                    _briefing_awaiting_response = True
                    print("[skull] First interaction of the day complete. Offering morning briefing.")
                    try:
                        set_speech_active(True)
                        offer_text = _briefing_offer_text()
                        brain.record_assistant_turn(offer_text)
                        offer_wav = tts.synthesize(offer_text)
                        eyes.on()
                        interrupted = _speak_interruptible(offer_wav, on_wake)
                        if interrupted:
                            woke_on_barge = True
                        skip_wake_word = True  # listen immediately for yes/no
                        skip_ack = True  # suppress the normal wake ack for this response
                    except Exception as e:
                        print(f"[skull] Briefing offer failed: {e}")
                        _briefing_awaiting_response = False
                        set_speech_active(False)

            # ── 7b. Ask to confirm an update/reboot/shutdown/purge/overwrite that Claude requested ─
            _requested = _take_maintenance_request()
            if _requested:
                _req_action, _req_arg = _requested
                _ttl = _EYE_CODE_CONFIRM_SECS if _req_action in _EYE_CODE_ACTIONS else _MAINT_CONFIRM_SECS
                _pending_maintenance = (_req_action, _req_arg, time.time() + _ttl)
                eyes.set_confirming(_pending_maintenance[2])
                _arm_eye_code_if_needed(_req_action)
                try:
                    set_speech_active(True)
                    eyes.on()
                    if _speak_interruptible(tts.synthesize(_maintenance_prompt(_req_action, _req_arg)), on_wake):
                        woke_on_barge = True
                except Exception:
                    set_speech_active(False)
                skip_wake_word = True  # listen straight away for the yes/no or 4-digit eye code
                skip_ack = True

            # ── 8. Execute pending system commands (reboot/shutdown/switch) ───────────
            _execute_pending_system_command()
        except Exception as e:
            # One bad turn must never take the whole service down: log it, reset
            # the conversational state and go back to listening.
            print(f"[skull] Unexpected error in main loop: {type(e).__name__}: {e}")
            traceback.print_exc()
            skip_wake_word = False
            skip_ack = False
            woke_on_barge = False
            _briefing_awaiting_response = False
            _pending_maintenance = None
            try:
                set_speech_active(False)
                eyes.set_confirming(None)
                eyes.off()
                display.stop_noosphere_scan()
                display.stop_auspex_scan()
                display.idle()
            except Exception:
                pass
            _shutdown_event.wait(1.0)
    finally:
        shutdown(exit_process=True)

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Omega-7 Servo Skull")
    parser.add_argument("--premium-voice", action="store_true",
                        help="Use ElevenLabs TTS for this session (overrides .env TTS_BACKEND)")
    args = parser.parse_args()
    if args.premium_voice:
        config.TTS_BACKEND = "elevenlabs"
        print("[skull] Premium voice enabled for this session.")
    main()
