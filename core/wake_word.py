from __future__ import annotations
import contextlib
import io
import os
import queue
import shutil
import subprocess
import threading
import time
import wave
from collections import deque
import pathlib
import re
from math import gcd

import numpy as np
import sounddevice as sd
from scipy.signal import resample_poly
from openwakeword.model import Model
from core import config, watchdog

TARGET_RATE = 16000
CHUNK = 1280  # 80 ms at 16 kHz — minimum required by openwakeword
# Keep the last ~2 s of 16 kHz audio so a detection can be written out as a clip.
# False triggers are only fixable by retraining the model on the room noise that
# causes them, and that needs the actual audio, not just the score in the log.
_CAPTURE_CHUNKS = 25

# Backwards-compatible module attribute for tests that monkeypatch wake_word.WAKE_WORD_MODEL.
_INITIAL_WAKE_WORD_MODEL = config.WAKE_WORD_MODEL
WAKE_WORD_MODEL = _INITIAL_WAKE_WORD_MODEL


def _wake_word_model() -> str:
    """Resolve the active wake-word model dynamically from config while respecting
    direct test monkeypatches of wake_word.WAKE_WORD_MODEL."""
    if WAKE_WORD_MODEL != _INITIAL_WAKE_WORD_MODEL:
        return str(WAKE_WORD_MODEL)
    return str(getattr(config, "WAKE_WORD_MODEL", WAKE_WORD_MODEL))


def _mic_device_index() -> int:
    return int(getattr(config, "MIC_DEVICE_INDEX", -1))

# Build the openWakeWord model ONCE and reuse it. Constructing a Model spins up
# onnxruntime inference sessions in native code; doing that on every call (this
# function runs once per loop and again as the barge-in listener) churns those
# sessions and segfaults / "free(): invalid pointer" the interpreter. Access is
# sequential in practice, but the lock guards the lazy init against a rare race.
_model = None
_model_path: str | None = None
_model_lock = threading.Lock()
# Serializes ONNX Runtime predict()/reset() on the shared openWakeWord Model so a
# winding-down barge-in listener and a starting idle listener never invoke it concurrently.
_oww_infer_lock = threading.Lock()

# Companion openWakeWord Model for dual-source barge-in (echo-cancelled stream
# alongside raw mic). Separate instance because openWakeWord holds stateful
# rolling mel/embedding buffers per audio stream. Lazy-loaded only when needed.
_aec_model = None
_aec_model_path: str | None = None
_aec_model_lock = threading.Lock()
_oww_aec_infer_lock = threading.Lock()

_aec_source_lock = threading.Lock()
_aec_source_cache: tuple[float, str | None] | None = None
_AEC_SOURCE_RETRY_SECS = 60.0


# Final ~1.04 s (13 x 80 ms chunks) of the most recent clean idle wake trigger,
# offered once to speaker_id as short-command assist (single-consume and TTL-bounded
# so barge-ins, follow-up turns, or web wakes never reuse stale audio).
_WAKE_ASSIST_CHUNKS = 13
_WAKE_ASSIST_TTL_SECS = 15.0
_wake_audio_lock = threading.Lock()
_last_wake_audio: tuple[float, bytes] | None = None


def _pcm_int16_to_wav(samples: np.ndarray, sample_rate: int = TARGET_RATE) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(int(sample_rate))
        wf.writeframes(np.asarray(samples, dtype=np.int16).tobytes())
    return buf.getvalue()


def _store_wake_audio(chunks) -> None:
    global _last_wake_audio
    try:
        items = list(chunks)
        if not items:
            return
        tail = items[-_WAKE_ASSIST_CHUNKS:]
        clip = np.concatenate(tail).astype(np.int16, copy=False)
        wav_bytes = _pcm_int16_to_wav(clip, TARGET_RATE)
        with _wake_audio_lock:
            _last_wake_audio = (time.monotonic(), wav_bytes)
    except Exception as e:
        print(f"[ww] could not stage wake assist audio: {e}")


def clear_last_wake_audio() -> None:
    """Discard any staged idle wake-tail audio (e.g. on barge-in or web wake)."""
    global _last_wake_audio
    with _wake_audio_lock:
        _last_wake_audio = None


def pop_last_wake_audio(max_age_secs: float = _WAKE_ASSIST_TTL_SECS) -> bytes | None:
    """Return and consume the staged ~1 s wake tail from the most recent clean idle wake.

    Strictly single-consume and TTL-bounded so stale or cross-turn audio is never reused.
    """
    global _last_wake_audio
    with _wake_audio_lock:
        entry = _last_wake_audio
        _last_wake_audio = None
    if entry is None:
        return None
    captured_at, wav_bytes = entry
    if max_age_secs > 0 and (time.monotonic() - captured_at) > max_age_secs:
        return None
    return wav_bytes


def _get_model() -> Model:
    global _model, _model_path
    raw_model = _wake_word_model()
    m_path = os.path.abspath(raw_model) if os.path.exists(raw_model) else raw_model
    with _model_lock:
        if _model is None or _model_path != m_path:
            _model = Model(wakeword_models=[m_path], inference_framework="onnx")
            _model_path = m_path
    return _model


def _get_barge_aec_model() -> Model:
    global _aec_model, _aec_model_path
    raw_model = _wake_word_model()
    m_path = os.path.abspath(raw_model) if os.path.exists(raw_model) else raw_model
    with _aec_model_lock:
        if _aec_model is None or _aec_model_path != m_path:
            _aec_model = Model(wakeword_models=[m_path], inference_framework="onnx")
            _aec_model_path = m_path
    return _aec_model


def _find_echo_cancel_source() -> str | None:
    """Return the active PipeWire/PulseAudio echo-cancel source name, or None."""
    global _aec_source_cache
    now = time.monotonic()
    with _aec_source_lock:
        if _aec_source_cache is not None:
            cached_at, cached_name = _aec_source_cache
            if cached_name is not None or (now - cached_at) < _AEC_SOURCE_RETRY_SECS:
                return cached_name
    found: str | None = None
    if shutil.which("pactl"):
        try:
            out = subprocess.run(
                ["pactl", "list", "short", "sources"],
                capture_output=True, text=True, timeout=2,
            ).stdout
            for line in out.splitlines():
                parts = line.split()
                if len(parts) >= 2:
                    name = parts[1]
                    low = name.lower()
                    if ("echo_cancel" in low or "echo-cancel" in low) and not low.endswith(".monitor"):
                        found = name
                        break
        except Exception:
            found = None
    with _aec_source_lock:
        _aec_source_cache = (now, found)
    return found


def _barge_in_aec_source(primary_name: str) -> str | None:
    """Echo-cancelled companion source for dual-source barge-in, if distinct from primary."""
    aec_src = _find_echo_cancel_source()
    if aec_src and aec_src != primary_name:
        return aec_src
    return None


def _native_rate(device_index: int) -> int:
    try:
        info = sd.query_devices(device_index if device_index >= 0 else None, kind="input")
        return int(info["default_samplerate"])
    except Exception:
        return 48000


def _to_target(audio: np.ndarray, native: int) -> np.ndarray:
    if native == TARGET_RATE:
        return audio
    g = gcd(TARGET_RATE, native)
    # float32 conversion + clip before int16 cast avoids zeroing and loud wraparound
    resampled = resample_poly(audio.astype(np.float32), TARGET_RATE // g, native // g)
    return np.clip(np.rint(resampled), -32768, 32767).astype(np.int16)


_ww_consecutive_failures = 0
_DEVICE_UNAVAILABLE_ERR = -9985  # PaErrorCode: paDeviceUnavailable

# A healthy stream delivers a chunk every 80 ms. If none arrives for this long
# (PipeWire restarted, USB mic dropped: PortAudio often just stops calling back
# without raising), the stream is treated as dead and reopened. The watchdog is
# only fed when audio actually arrives, so a mic that stays dead stops the
# pings and systemd restarts the service.
MIC_STALL_SECS = 3.0


class MicStalled(RuntimeError):
    """The input stream stopped delivering audio."""


# ── Where the listener gets its audio ─────────────────────────────────────────
# Two sources, one scoring loop. The idle listener takes the system default, which
# is the echo-cancelled mic; the barge-in listener takes the raw mic by name,
# because the canceller's residual suppressor crushes a human talking over the
# skull (see config.BARGE_IN_SOURCE). Both hand the loop 80 ms of int16 at
# TARGET_RATE, so everything downstream is unchanged.


class _DefaultCapture:
    """The system default input, via PortAudio, resampled to TARGET_RATE."""

    name = "default"

    def __init__(self):
        self._dev_idx = _mic_device_index()
        self._native = _native_rate(self._dev_idx)
        self._q: queue.Queue = queue.Queue()
        self._stream = None
        self.rate_label = f"{self._native}Hz"

    def __enter__(self):
        def _cb(indata, frames, time_info, status):
            self._q.put(indata.copy())

        native_chunk = int(CHUNK * self._native / TARGET_RATE)
        dev = self._dev_idx if self._dev_idx >= 0 else None
        self._stream = sd.InputStream(samplerate=self._native, channels=1, dtype="int16",
                                      blocksize=native_chunk, device=dev, callback=_cb)
        self._stream.__enter__()
        return self

    def __exit__(self, *exc):
        if self._stream is not None:
            return self._stream.__exit__(*exc)
        return False

    def alive(self) -> bool:
        return self._stream is not None and self._stream.active

    def read(self, timeout: float):
        """80 ms at TARGET_RATE, or None if none arrived within `timeout`."""
        try:
            raw = self._q.get(timeout=timeout)
        except queue.Empty:
            return None
        return _to_target(raw.flatten(), self._native)


class _NamedSourceCapture:
    """A PipeWire/PulseAudio source by name, read straight from `parec`.

    parec is used rather than a PortAudio device because PortAudio only exposes
    "pipewire" and "default" here — the individual sources are not reachable
    through it — and because setting PULSE_SOURCE to pick one would be a global
    mutation in a threaded process.
    """

    def __init__(self, source: str, gain: float = 1.0):
        self.name = source
        self.gain = max(0.0, float(gain))
        self._proc = None
        self._q: queue.Queue = queue.Queue(maxsize=64)
        self._reader = None
        self._stop = threading.Event()
        self.rate_label = f"{TARGET_RATE}Hz raw, gain {self.gain:g}x"

    def __enter__(self):
        # Request low-latency 80ms buffering from PipeWire/PulseAudio; without
        # --latency-msec parec defaults to a 2.0s buffer, leaving barge-in
        # completely deaf for the first 2 seconds and bursty thereafter.
        self._proc = subprocess.Popen(
            ["parec", f"--device={self.name}", "--channels=1",
             f"--rate={TARGET_RATE}", "--format=s16le",
             "--latency-msec=80", "--process-time-msec=40"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )
        want = CHUNK * 2  # int16

        def _pump():
            while not self._stop.is_set():
                buf = self._proc.stdout.read(want)
                if not buf or len(buf) < want:
                    break
                try:
                    self._q.put_nowait(buf)
                except queue.Full:
                    # The scorer is behind; drop the oldest audio, not the newest.
                    try:
                        self._q.get_nowait()
                    except queue.Empty:
                        pass
                    try:
                        self._q.put_nowait(buf)
                    except queue.Full:
                        pass
        self._reader = threading.Thread(target=_pump, daemon=True)
        self._reader.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()
        if self._proc is not None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=2)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
            try:
                if self._proc.stdout:
                    self._proc.stdout.close()
            except Exception:
                pass
        if self._reader is not None and self._reader.is_alive():
            self._reader.join(timeout=1.0)
        return False

    def alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def read(self, timeout: float):
        try:
            buf = self._q.get(timeout=timeout) if timeout and timeout > 0 else self._q.get_nowait()
        except queue.Empty:
            return None
        samples = np.frombuffer(buf, dtype=np.int16)
        if self.gain and self.gain != 1.0:
            samples = np.clip(samples.astype(np.float32) * self.gain,
                              -32768, 32767).astype(np.int16)
        return samples


def _capture_for(threshold) -> object:
    """The idle listener takes the default source; barge-in takes the raw one."""
    from core import config as _c
    source = (getattr(_c, "BARGE_IN_SOURCE", "") or "").strip()
    if threshold is not None and source:
        return _NamedSourceCapture(source, getattr(_c, "BARGE_IN_SOURCE_GAIN", 1.0))
    return _DefaultCapture()


def wake_term() -> str:
    """The word the model listens for, from its filename: servitor.onnx -> servitor."""
    return pathlib.Path(_wake_word_model()).stem.replace("_", " ").lower()


def text_contains_wake_word(text: str) -> bool:
    """True if speaking `text` aloud would say the wake word back at the mic.

    The barge-in listener hears the raw mic, so the canceller is not there to stop
    the skull rousing itself. The persona is told never to say the word, and the
    model scores its voice at 0.02, but this is cheap and certain: we always know
    what it is about to say.
    """
    term = wake_term()
    if not term or not text:
        return False
    # Servo_Skull.onnx -> "servo skull", which is said the same written as
    # "servo-skull" or "servoskull".
    pattern = r"[\s-]*".join(re.escape(w) for w in term.split())
    return re.search(rf"\b{pattern}", text.lower()) is not None


def wait_for_wake_word(on_detected=None, cancel=None, threshold=None, suppress_raw=None) -> bool:
    """Block until the wake word is detected or cancel is set.

    threshold overrides config.WAKE_WORD_THRESHOLD for this listener; the barge-in
    listener passes a lower one so the skull can be cut off mid-sentence.

    When barge-in uses a raw mic source (BARGE_IN_SOURCE) and a PipeWire
    echo-cancelled source is also present, both streams are scored in parallel:
    the echo-cancelled stream cancels continuous streaming TTS bleed (-32 dB) so
    the wake word fires at normal conversational volume, while the raw stream
    covers loud close-up speech if WebRTC AEC attenuates double-talk.

    suppress_raw: optional threading.Event set while the skull itself is speaking
    a sentence containing the wake word. Suppresses raw-mic hits without stopping
    the listener loop, while keeping the echo-cancelled stream active.

    Returns True if wake word was detected, False if cancelled.
    """
    global _ww_consecutive_failures

    oww = _get_model()
    with _oww_infer_lock:
        oww.reset()  # clear prediction buffer from any previous session before reuse
    _recent: deque = deque(maxlen=_CAPTURE_CHUNKS)

    mode = "idle" if threshold is None else "barge-in"
    shown = float(getattr(config, "WAKE_WORD_THRESHOLD", 0.65)) if threshold is None else threshold
    capture = _capture_for(threshold)

    aec_src = _barge_in_aec_source(capture.name) if (mode == "barge-in" and isinstance(capture, _NamedSourceCapture)) else None
    aec_capture = _NamedSourceCapture(aec_src, gain=1.0) if aec_src else None
    aec_oww = None
    _recent_aec: deque = deque(maxlen=_CAPTURE_CHUNKS)
    if aec_capture is not None:
        try:
            aec_oww = _get_barge_aec_model()
            with _oww_aec_infer_lock:
                aec_oww.reset()
        except Exception as e:
            print(f"[wake_word] Companion AEC wake model unavailable ({e}); using primary source only.")
            aec_capture = None
            aec_oww = None

    src_desc = f"{capture.name} + {aec_src}" if aec_capture is not None else capture.name
    print(f"[skull] Listening for wake word ({_wake_word_model()}) at {capture.rate_label} "
          f"[{mode}, threshold {shown:.2f}, {src_desc}]...")

    def _score_chunk(model, infer_lock, recent_buf, chunk, tag: str) -> bool:
        recent_buf.append(chunk)
        rms = float(np.sqrt(np.mean(chunk.astype(np.float32) ** 2)))
        with infer_lock:
            predictions = model.predict(chunk)
        score = max(predictions.values()) if predictions else 0.0
        from core import config as _cfg
        # re-read per chunk so a live config edit takes effect without a restart
        thr = float(getattr(_cfg, "WAKE_WORD_THRESHOLD", 0.65)) if threshold is None else threshold
        if _cfg.AUDIO_DEBUG and (rms > 50 or score > 0.1):
            print(f"[ww] ({tag}) rms={rms:.0f} score={score:.3f} (need >={thr:.2f})")
        if score >= thr:
            if tag == "barge-in" and suppress_raw is not None and suppress_raw.is_set():
                print(f"[skull] Ignoring raw-mic wake hit (score={score:.3f}) while speaking the wake word.")
                with infer_lock:
                    model.reset()
                return False
            print(f"[skull] Wake word detected! (score={score:.3f} >= {thr:.2f}, {tag})")
            if mode == "idle":
                _store_wake_audio(recent_buf)
            else:
                clear_last_wake_audio()
            if getattr(_cfg, "WAKE_CAPTURE", False):
                _save_trigger_clip(recent_buf, score, tag, fired=True)

            with _oww_infer_lock:
                oww.reset()
            if aec_oww is not None:
                with _oww_aec_infer_lock:
                    aec_oww.reset()
            if on_detected:
                on_detected()
            return True
        if getattr(_cfg, "WAKE_CAPTURE", False) and score >= getattr(_cfg, "WAKE_CAPTURE_FLOOR", 0.25):
            # A near miss. Choosing a barge-in threshold means knowing what
            # the summons that did NOT fire scored, and those leave no other
            # trace — the log only ever records successes. Capture only:
            # a miss is a miss, and must never stand in for a detection.
            print(f"[ww] near miss: score={score:.3f} < {thr:.2f} ({tag})")
            _save_trigger_clip(recent_buf, score, tag, fired=False)
        return False

    try:
        with contextlib.ExitStack() as stack:
            stack.enter_context(capture)
            active_aec = None
            if aec_capture is not None and aec_oww is not None:
                try:
                    stack.enter_context(aec_capture)
                    active_aec = aec_capture
                except Exception as e:
                    print(f"[wake_word] Companion AEC capture failed ({e}); continuing with primary source.")
                    active_aec = None

            _ww_consecutive_failures = 0  # source opened successfully — reset counter
            last_audio = time.monotonic()
            read_timeout = 0.05 if active_aec is not None else 0.1
            while True:
                if cancel and cancel.is_set():
                    return False
                audio = capture.read(read_timeout)
                if audio is not None:
                    last_audio = time.monotonic()
                    watchdog.beat()  # audio is arriving: the mic stream is alive
                    if _score_chunk(oww, _oww_infer_lock, _recent, audio, mode):
                        return True
                elif active_aec is None:
                    silent_for = time.monotonic() - last_audio
                    if silent_for > MIC_STALL_SECS or not capture.alive():
                        raise MicStalled(f"no audio from the microphone for {silent_for:.1f}s")
                    continue

                if active_aec is not None:
                    drained_aec = False
                    while True:
                        if cancel and cancel.is_set():
                            return False
                        aec_audio = active_aec.read(0.0)
                        if aec_audio is None:
                            break
                        drained_aec = True
                        watchdog.beat()
                        if _score_chunk(aec_oww, _oww_aec_infer_lock, _recent_aec, aec_audio, "barge-in-aec"):
                            return True
                    if not drained_aec and not active_aec.alive():
                        print("[wake_word] Companion AEC capture ended; continuing with primary source.")
                        active_aec = None
                    if audio is None:
                        silent_for = time.monotonic() - last_audio
                        if silent_for > MIC_STALL_SECS or not capture.alive():
                            raise MicStalled(f"no audio from the microphone for {silent_for:.1f}s")

    except Exception as e:
        _ww_consecutive_failures += 1
        # Back off exponentially (capped at 30s) when the device is unavailable,
        # e.g. during the PipeWire startup race on boot. This prevents the tight
        # failure loop that causes a sound to play every ~3 seconds.
        backoff = min(5.0 * _ww_consecutive_failures, 30.0)
        print(f"[wake_word] Audio capture error: {e} (retry in {backoff:.0f}s, attempt {_ww_consecutive_failures})")
        time.sleep(backoff)
        return False

def _save_trigger_clip(chunks, score: float, mode: str = "idle", fired: bool = True) -> None:
    """Write the audio that just fired the model to a wav for later retraining.

    Clips land in WAKE_CAPTURE_DIR named by score and timestamp. Sort the real
    summons from the false ones by ear, then feed the false ones back to
    openWakeWord as hard negatives — that is the only thing that actually
    separates them, since true and false scores overlap almost completely.
    """
    import time
    import scipy.io.wavfile as _wf
    from core import config as _c
    try:
        if not chunks:
            return
        out_dir = pathlib.Path(_c.WAKE_CAPTURE_DIR).expanduser()
        out_dir.mkdir(parents=True, exist_ok=True)
        clip = np.concatenate(list(chunks))
        kind = "fired" if fired else "miss"
        path = out_dir / f"wake_{time.strftime('%Y%m%d-%H%M%S')}_{mode}_{kind}_score{score:.3f}.wav"
        _wf.write(str(path), TARGET_RATE, clip.astype(np.int16))
        print(f"[ww] saved trigger clip: {path}")
    except Exception as e:
        print(f"[ww] could not save trigger clip: {e}")
