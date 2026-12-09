from __future__ import annotations
import collections
import contextlib
import io
import time
import wave
import threading

import os
import re
import subprocess
import numpy as np
import sounddevice as sd
import scipy.io.wavfile as wavfile

from core import watchdog

CHANNELS = 1
_SAMPLE_WIDTH = 2  # bytes per sample for int16


def _native_input_rate(device_index: int) -> int:
    try:
        if device_index >= 0:
            info = sd.query_devices(device_index)
        else:
            info = sd.query_devices(kind="input")
        return int(info["default_samplerate"])
    except Exception:
        return 44100


def wait_for_sound_server(timeout: float = 20.0) -> None:
    """Make sure PortAudio sees PipeWire before the first stream opens.

    omega7 is a system unit and PipeWire a user one, so at boot the skull can
    start a few seconds before PipeWire does, and its unit cannot order itself
    after it. PortAudio lists devices once, when it initialises: started too
    early it finds only the raw card (hw:N,0, 44.1/48 kHz only), so 16 kHz speech
    fails to open, sink routing is bypassed and the card is held exclusively for
    the whole run. Wait for PipeWire's socket, then re-list if it was missed."""
    import sys
    if not sys.platform.startswith("linux"):
        return
    runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    socket_path = os.path.join(runtime, "pipewire-0")
    deadline = time.monotonic() + timeout
    while not os.path.exists(socket_path):
        if time.monotonic() >= deadline:
            print(f"[audio] PipeWire socket {socket_path} not found after {timeout:.0f}s; using ALSA devices as found")
            return
        time.sleep(0.25)

    def _has_pipewire() -> bool:
        try:
            return any(d["name"] in ("pipewire", "pulse", "default") for d in sd.query_devices())
        except Exception:
            return False

    while not _has_pipewire():
        try:
            sd._terminate()
            sd._initialize()
        except Exception as e:
            print(f"[audio] PortAudio re-initialise failed: {e}")
            return
        if _has_pipewire():
            print("[audio] PipeWire came up after PortAudio; device list refreshed.")
            return
        if time.monotonic() >= deadline:
            print("[audio] PortAudio still sees no PipeWire device; using ALSA devices as found")
            return
        time.sleep(0.5)


def _volume_sink() -> str:
    """The sink whose volume actually changes how loud the skull is.

    With PipeWire echo cancellation the default sink is echo_cancel.sink, a filter
    node with no channel volumes: volume set on it is silently ignored. The loudness
    lives on the sound card the filter plays into, so that is the one to set."""
    try:
        default = subprocess.run(["pactl", "get-default-sink"], capture_output=True, text=True,
                                 timeout=3).stdout.strip()
        if default.startswith("echo_cancel") or default.startswith("effect_input.echo_cancel"):
            sinks = subprocess.run(["pactl", "list", "short", "sinks"], capture_output=True, text=True,
                                   timeout=3).stdout
            for line in sinks.splitlines():
                parts = line.split("\t")
                if len(parts) > 1 and parts[1].startswith("alsa_output."):
                    return parts[1]
    except Exception as e:
        print(f"[audio] Could not find the sound card behind echo cancellation: {e}")
    return "@DEFAULT_SINK@"


def _sink_percent(sink: str) -> int | None:
    out = subprocess.run(["pactl", "get-sink-volume", sink], capture_output=True, text=True, timeout=3).stdout
    m = re.search(r"(\d+)%", out)
    return int(m.group(1)) if m else None


def _remember_volume(level: float) -> None:
    """Keep the last spoken volume so a restart comes back at it."""
    try:
        from core import config
        config.atomic_write(config.data_path("volume.json"), f'{{"level": {round(level)}}}')
    except Exception as e:
        print(f"[audio] Could not remember the volume: {e}")


def saved_volume(default: int = 50) -> int:
    """The last volume set by voice or the web remote (0-100), else the default."""
    try:
        import json
        from core import config
        return int(json.loads(config.data_path("volume.json").read_text())["level"])
    except Exception:
        return default


def get_system_volume() -> int | None:
    """The current output volume on the spoken 0-100 scale, read from the hardware.

    None when it cannot be read. Asked what its volume was, the skull could only
    answer "this unit has no sensor that reads its volume back to it" and quote the
    last value it had set, which is wrong the moment anything else changes it.

    The conversion set_system_volume applies is undone here: a spoken level L is
    sent to the sink as 100*sqrt(L/100), so a sink sitting at 50% is the spoken 25.
    Reading the same sink the setter writes to matters as much — the default sink is
    the echo-cancel filter, whose volume is ignored.
    """
    import shutil, sys
    try:
        if sys.platform == "darwin":
            out = subprocess.run(["osascript", "-e", "output volume of (get volume settings)"],
                                 capture_output=True, text=True, timeout=3).stdout.strip()
            return int(out) if out.isdigit() else None
        if shutil.which("pactl"):
            pct = _sink_percent(_volume_sink())
            return None if pct is None else round((pct / 100.0) ** 2 * 100)
        if shutil.which("wpctl"):
            out = subprocess.run(["wpctl", "get-volume", "@DEFAULT_AUDIO_SINK@"],
                                 capture_output=True, text=True, timeout=3).stdout
            m = re.search(r"([0-9]*\.?[0-9]+)", out)
            return round(float(m.group(1)) * 100) if m else None
        if shutil.which("amixer"):
            out = subprocess.run(["amixer", "sget", "Master"],
                                 capture_output=True, text=True, timeout=3).stdout
            m = re.search(r"\[(\d+)%\]", out)
            return int(m.group(1)) if m else None
    except Exception as e:
        print(f"[audio] Could not read the volume: {e}")
    return None


def describe_volume() -> str:
    """A spoken line stating the current volume, or saying plainly that it is unread."""
    level = get_system_volume()
    if level is not None:
        return f"Volume is at {level} percent."
    return (f"This unit cannot read the sound card back. The last volume it set was "
            f"{saved_volume()} percent.")


# Naming a sink by string only works through the ALSA plugin that is actually
# installed. This unit has libasound_module_pcm_pipewire.so and no pulse plugin, so
# PULSE_SINK is read by nothing: measured, a stream asked for the sound card with
# PULSE_SINK set still went to the default sink, while PIPEWIRE_NODE put it on the
# card. Until a Bluetooth speaker became the default this was invisible, because the
# default was already the sink we wanted -- so the skull's voice followed the music
# onto the speaker and the voice pin had never done anything at all.
#
# Both are set: PIPEWIRE_NODE for this stack, PULSE_SINK for a PulseAudio one.
_SINK_ENV_VARS = ("PIPEWIRE_NODE", "PULSE_SINK")
_sink_env_lock = threading.Lock()


def _target_sink(sink: str | None) -> None:
    """Point the next playback stream at `sink`, or at the default when None."""
    for name in _SINK_ENV_VARS:
        if sink:
            os.environ[name] = sink
        else:
            os.environ.pop(name, None)


@contextlib.contextmanager
def _scoped_sink(sink: str | None):
    """Apply PipeWire/PulseAudio sink routing ONLY while opening a stream, then restore.

    PortAudio/PipeWire reads PIPEWIRE_NODE / PULSE_SINK when the stream opens; leaving
    them mutated in process-wide os.environ can misroute concurrent InputStreams.
    """
    with _sink_env_lock:
        saved = {name: os.environ.get(name) for name in _SINK_ENV_VARS}
        _target_sink(sink)
        try:
            yield
        finally:
            for name, prev in saved.items():
                if prev is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = prev


def set_system_volume(level: str) -> str:
    """Set or adjust output volume across macOS (osascript) and Linux (wpctl/pactl/amixer)."""
    import shutil, sys, re
    level_str = str(level).strip()
    if not re.fullmatch(r"[+-]?\d{1,3}%?", level_str):
        return f"Invalid volume level: {level!r}. Use '+15', '-15', or an absolute number like '80'."
    try:
        if sys.platform == "darwin":
            if level_str.startswith("+"):
                script = f"set volume output volume (output volume of (get volume settings) + {level_str[1:]})"
            elif level_str.startswith("-"):
                script = f"set volume output volume (output volume of (get volume settings) - {level_str[1:]})"
            else:
                script = f"set volume output volume {level_str.rstrip('%')}"
            subprocess.run(["osascript", "-e", script], capture_output=True, check=True)
        elif shutil.which("pactl"):
            # Spoken levels follow loudness: PipeWire's percent is a cubic scale (50% is
            # -18 dB, far quieter than "half"), so a spoken level L is sent as
            # 100*sqrt(L/100): 50 -> -9 dB (about half as loud), 25 -> -18 dB.
            sink = _volume_sink()
            amount = float(level_str.lstrip("+-").rstrip("%"))
            if level_str.startswith(("+", "-")):
                now = _sink_percent(sink)
                spoken = (now / 100.0) ** 2 * 100 if now is not None else 50.0
                target = spoken + (amount if level_str.startswith("+") else -amount)
            else:
                target = amount
            target = max(0.0, min(100.0, target))
            pct = round(100 * (target / 100.0) ** 0.5)
            subprocess.run(["pactl", "set-sink-volume", sink, f"{pct}%"], capture_output=True, check=True)
            _remember_volume(target)
        else:
            if level_str.startswith("+") or level_str.startswith("-"):
                val = float(level_str.lstrip("+").rstrip("%")) / 100.0
                sign = "+" if level_str.startswith("+") else "-"
                step_str = f"{val:.2f}{sign}"
                if shutil.which("wpctl"):
                    subprocess.run(["wpctl", "set-volume", "@DEFAULT_AUDIO_SINK@", step_str], capture_output=True, check=True)
                elif shutil.which("pactl"):
                    pct = f"{level_str}%" if not level_str.endswith("%") else level_str
                    subprocess.run(["pactl", "set-sink-volume", "@DEFAULT_SINK@", pct], capture_output=True, check=True)
                elif shutil.which("amixer"):
                    pct = f"{level_str}%" if not level_str.endswith("%") else level_str
                    subprocess.run(["amixer", "sset", "Master", pct], capture_output=True, check=True)
            else:
                val = float(level_str.rstrip("%")) / 100.0
                if shutil.which("wpctl"):
                    subprocess.run(["wpctl", "set-volume", "@DEFAULT_AUDIO_SINK@", f"{val:.2f}"], capture_output=True, check=True)
                elif shutil.which("pactl"):
                    pct = f"{int(val*100)}%"
                    subprocess.run(["pactl", "set-sink-volume", "@DEFAULT_SINK@", pct], capture_output=True, check=True)
                elif shutil.which("amixer"):
                    pct = f"{int(val*100)}%"
                    subprocess.run(["amixer", "sset", "Master", pct], capture_output=True, check=True)
        print(f"[audio] Volume set to {level_str}")
        return f"Volume set to {level_str}."
    except Exception as e:
        print(f"[audio] Volume set error: {e}")
        return f"Volume adjustment failed: {e}"


def optimize_mic_levels() -> None:
    """Set the microphone up the same way on every start: AGC off, the USB codec's
    analog capture gain at its maximum, and config.MIC_SOFT_GAIN applied as
    PipeWire's source volume so every consumer (wake word, recording, speaker ID,
    both transcribers) gets the boosted signal.

    AGC dynamically raises the noise floor in silence and compresses human voice,
    severely degrading wake-word and silence-detection accuracy.
    """
    try:
        import shutil
        from core import config
        if shutil.which("amixer"):
            subprocess.run(["amixer", "-q", "sset", "Auto Gain Control", "off"], capture_output=True)
            for card in range(4):
                subprocess.run(["amixer", "-q", "-c", str(card), "sset", "Auto Gain Control", "off"], capture_output=True)
                subprocess.run(["amixer", "-q", "-c", str(card), "sset", "Mic", "100%"], capture_output=True)
        if shutil.which("wpctl"):
            gain = max(0.1, float(config.MIC_SOFT_GAIN))
            subprocess.run(["wpctl", "set-volume", "-l", f"{gain:.2f}", "@DEFAULT_AUDIO_SOURCE@", f"{gain:.2f}"],
                           capture_output=True)
            print(f"[audio] Mic: analog gain at maximum, PipeWire source volume {gain:.2f} (cubic scale)")
    except Exception as e:
        print(f"[audio] Could not set mic levels: {e}")


def record(seconds: float, device_index: int = -1, silence_threshold: int = 180, silence_duration: float = 1.5,
           *, vad=None, vad_threshold: float = 0.5, vad_end_silence: float = 0.7, on_audio=None) -> tuple:
    """Record audio via a single InputStream, stopping early when the speaker stops.

    Returns (pcm_bytes, sample_rate) at the device's native rate.

    With `vad` (a core.vad.SileroVAD) the recording ends vad_end_silence seconds
    after the last speech, or after the lead-in plus silence_duration if nobody
    spoke at all. Without it, silence_duration seconds below the RMS
    silence_threshold end it. on_audio(pcm_bytes, rate), if given, receives each
    new slice of audio as it is captured (used to stream it to speech-to-text).

    Uses ONE explicitly-managed InputStream, started once and closed exactly once
    from this thread. The previous sd.rec()/sd.stop() approach let the silence
    monitor and the timeout-recovery path BOTH call sd.stop() on the shared global
    stream, racing PortAudio's (non-thread-safe) Pa_CloseStream and aborting the
    process with "double free" / a futex error. Here the audio callback only
    appends samples — it issues no PortAudio control calls — and stop/close happen
    once, in finally.
    """
    native = _native_input_rate(device_index)
    dev = device_index if device_index >= 0 else None
    max_frames = int(native * seconds)

    ANALYSIS_SECS = 0.25
    analysis_frames = int(native * ANALYSIS_SECS)
    lead_in_secs = 1.5
    silence_chunks_needed = max(1, round(silence_duration / ANALYSIS_SECS))

    end_of_speech = None
    if vad is not None:
        from core.vad import EndOfSpeech
        vad.reset()
        end_of_speech = EndOfSpeech(threshold=vad_threshold, start_timeout=lead_in_secs + silence_duration,
                                    end_silence=vad_end_silence)

    print(f"[audio] recording: device={dev}, rate={native}Hz, end-of-speech={'vad' if vad else 'rms'}")

    chunks: list = []
    chunks_lock = threading.Lock()
    data_ready = threading.Event()
    captured = [0]

    def _cb(indata, frames, time_info, status):
        with chunks_lock:
            chunks.append(indata.copy())
            captured[0] += frames
        data_ready.set()

    def _collected() -> np.ndarray:
        with chunks_lock:
            if not chunks:
                return np.zeros(0, dtype=np.int16)
            return np.concatenate(chunks)[:, 0]

    consumed = [0]  # chunks already handed to the VAD / on_audio

    def _new_samples() -> np.ndarray:
        """Samples captured since the last call (only the new chunks are joined)."""
        with chunks_lock:
            fresh = chunks[consumed[0]:]
            consumed[0] = len(chunks)
        if not fresh:
            return np.zeros(0, dtype=np.int16)
        return np.concatenate(fresh)[:, 0]

    def _tail(n: int) -> np.ndarray:
        """The last n samples, joining only the newest chunks (re-joining the whole
        recording every 0.25 s was quadratic: ~170 MB copied over a 30 s answer)."""
        with chunks_lock:
            picked, have = [], 0
            for c in reversed(chunks):
                picked.append(c)
                have += len(c)
                if have >= n:
                    break
        if have < n:
            return np.zeros(0, dtype=np.int16)
        return np.concatenate(picked[::-1])[-n:, 0]

    with _scoped_sink(None):
        stream = sd.InputStream(samplerate=native, channels=1, dtype="int16",
                                device=dev, callback=_cb)
    t_start = time.monotonic()
    hard_deadline = t_start + seconds + 5.0  # wall-clock safety net; never hangs
    silent_chunks = 0
    vad_chunks_seen = 0
    vad_chunk_secs = 512.0 / 16000.0  # 32 ms per Silero VAD chunk
    # Batch ~96 ms (3 Silero chunks) before resampling/streaming so resample_pcm
    # edge transients stay rare (~10/s instead of ~47/s) while keeping EOS lag < 100 ms.
    min_vad_frames = max(1, int(round(native * (3 * vad_chunk_secs))))
    vad_pending: list[np.ndarray] = []
    vad_pending_frames = 0
    stream.start()
    try:
        while True:
            if end_of_speech is not None:
                data_ready.wait(timeout=0.064)
                data_ready.clear()
            else:
                time.sleep(ANALYSIS_SECS)
            watchdog.beat()
            now = time.monotonic()
            if captured[0] >= max_frames:
                break
            if now >= hard_deadline:
                print("[audio] Recording timed out — stopping")
                break
            new = _new_samples()
            if end_of_speech is not None:
                if not len(new):
                    continue
                vad_pending.append(new)
                vad_pending_frames += len(new)
                if vad_pending_frames < min_vad_frames:
                    continue
                batch = np.concatenate(vad_pending) if len(vad_pending) > 1 else vad_pending[0]
                vad_pending.clear()
                vad_pending_frames = 0
                if on_audio is not None:
                    try:
                        on_audio(batch.tobytes(), native)
                    except Exception as e:
                        print(f"[audio] on_audio error: {e}")
                from core import config as _cfg
                pcm16 = np.frombuffer(resample_pcm(batch.tobytes(), native, 16000)[0], dtype=np.int16)
                if hasattr(vad, "feed_chunks"):
                    probs = vad.feed_chunks(pcm16)
                else:
                    probs = [vad.feed(pcm16)]
                stopped = False
                for prob in probs:
                    vad_chunks_seen += 1
                    chunk_t = vad_chunks_seen * vad_chunk_secs
                    if _cfg.AUDIO_DEBUG:
                        print(f"[audio] vad={prob:.2f} t={chunk_t:.2f}s")
                    if end_of_speech.update(prob, chunk_t):
                        print("[audio] end of speech" if end_of_speech.started else "[audio] no speech heard — stopping")
                        stopped = True
                        break
                if stopped:
                    break
                continue
            if on_audio is not None and len(new):
                try:
                    on_audio(new.tobytes(), native)
                except Exception as e:
                    print(f"[audio] on_audio error: {e}")
            if now - t_start < lead_in_secs:
                continue
            window = _tail(analysis_frames)
            if len(window) < analysis_frames:
                continue
            rms = float(np.sqrt(np.mean(window.astype(np.float32) ** 2)))
            from core import config as _cfg
            if _cfg.AUDIO_DEBUG:
                print(f"[audio] rms={rms:.1f} (threshold={silence_threshold})")
            if rms < silence_threshold:
                silent_chunks += 1
                if silent_chunks >= silence_chunks_needed:
                    break
            else:
                silent_chunks = 0
    finally:
        # Stop and close exactly once, from this thread only.
        try:
            stream.stop()
        finally:
            stream.close()
        # Flush any buffered VAD audio slice (or samples captured right before stop)
        # to on_audio so StreamingTranscriber never loses the tail of the utterance.
        if on_audio is not None:
            tail_new = _new_samples()
            if len(tail_new):
                vad_pending.append(tail_new)
            if vad_pending:
                leftover = np.concatenate(vad_pending) if len(vad_pending) > 1 else vad_pending[0]
                vad_pending.clear()
                if len(leftover):
                    try:
                        on_audio(leftover.tobytes(), native)
                    except Exception as e:
                        print(f"[audio] on_audio flush error: {e}")

    data = _collected()
    frames = min(len(data), max_frames)
    total_secs = frames / native if native else 0.0
    peak_pct = 100.0 * float(np.abs(data[:frames]).max()) / 32768.0 if frames else 0.0
    print(f"[audio] done: {frames} frames ({total_secs:.1f}s), peak {peak_pct:.0f}% of full scale")

    pcm_arr = data[:frames].copy()
    if not pcm_arr.any():
        return b"", native
    return pcm_arr.tobytes(), native


def max_window_rms(pcm: bytes, sample_rate: int, window_secs: float = 0.25) -> float:
    """Peak RMS across non-overlapping windows — a proxy for whether speech occurred.

    A recording where the wake word fired but nothing was said is just ambient floor:
    no window ever rises above it. Real speech pushes at least one window well past the
    silence threshold. Lets the caller tell 'nothing was said' apart from 'said something',
    rather than trusting Whisper, which (biased by its domain prompt) hallucinates 40k
    lore words on silence.
    """
    if not pcm:
        return 0.0
    data = np.frombuffer(pcm, dtype=np.int16).astype(np.float32)
    win = max(1, int(sample_rate * window_secs))
    peak = 0.0
    for start in range(0, len(data), win):
        seg = data[start:start + win]
        if seg.size == 0:
            continue
        rms = float(np.sqrt(np.mean(seg ** 2)))
        if rms > peak:
            peak = rms
    return peak


SPEECH_RATE = 16000  # Whisper works at 16 kHz; anything higher is wasted upload


def resample_pcm(pcm: bytes, sample_rate: int, target_rate: int) -> tuple[bytes, int]:
    """Resample mono int16 PCM to target_rate; returns (pcm, target_rate)."""
    if sample_rate == target_rate or not pcm:
        return pcm, sample_rate
    from math import gcd
    from scipy.signal import resample_poly
    g = gcd(target_rate, sample_rate)
    samples = np.frombuffer(pcm, dtype=np.int16).astype(np.float32)
    out = resample_poly(samples, target_rate // g, sample_rate // g)
    return np.clip(out, -32768, 32767).astype(np.int16).tobytes(), target_rate


def to_speech_rate(pcm: bytes, sample_rate: int) -> tuple[bytes, int]:
    """Resample mono int16 PCM to 16 kHz for speech-to-text (a 3x smaller upload at 48 kHz)."""
    return resample_pcm(pcm, sample_rate, SPEECH_RATE)


def drop_leading(pcm: bytes, sample_rate: int, secs: float) -> bytes:
    """Return `pcm` without its first `secs` of audio (unchanged if that is all of it)."""
    head = int(max(0.0, secs) * sample_rate) * CHANNELS * _SAMPLE_WIDTH
    return pcm[head:] if len(pcm) > head else pcm


def pcm_to_wav_bytes(pcm: bytes, sample_rate: int) -> bytes:
    """Wrap raw PCM in a WAV container at the given sample rate."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(CHANNELS)
        wf.setsampwidth(_SAMPLE_WIDTH)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm)
    return buf.getvalue()


_audio_play_lock = threading.Lock()
_output_rate_cache: dict[object, tuple[float, int]] = {}
_OUTPUT_RATE_TTL = 30.0
_MAX_STREAM_WEB_BYTES = 16 * 1024 * 1024  # cap accumulated web replay buffer per reply
_STREAM_PREBUFFER_SECS = 0.10             # tiny initial prebuffer (~100 ms) to absorb jitter
_STREAM_PREBUFFER_WAIT = 0.15             # max wait before starting stream with whatever arrived


def _get_output_hw_rate(dev: int | None) -> int:
    """Cached hardware output default sample rate (avoids querying PortAudio on every clip)."""
    now = time.monotonic()
    cached = _output_rate_cache.get(dev)
    if cached is not None and (now - cached[0]) < _OUTPUT_RATE_TTL:
        return cached[1]
    try:
        if dev is not None:
            info = sd.query_devices(dev, "output")
        else:
            info = sd.query_devices(kind="output")
        rate = int(info.get("default_samplerate", 44100))
    except Exception:
        rate = 44100
    _output_rate_cache[dev] = (now, rate)
    return rate


def _system_play_wav_fallback(wav_bytes: bytes, target_sink: str | None = None) -> None:
    import shutil, sys, tempfile
    try:
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tf:
            tf.write(wav_bytes)
            tmp_path = tf.name
        try:
            with _scoped_sink(target_sink):
                if sys.platform == "darwin":
                    subprocess.run(["afplay", tmp_path], check=False)
                elif shutil.which("paplay"):
                    subprocess.run(["paplay", tmp_path], check=False)
                elif shutil.which("aplay"):
                    subprocess.run(["aplay", "-q", tmp_path], check=False)
        finally:
            try:
                os.unlink(tmp_path)
            except Exception:
                pass
    except Exception as fb_err:
        print(f"[audio] System playback fallback error: {fb_err}")


def play_wav_bytes(
    wav_bytes: bytes,
    amplitude_cb=None,
    stop_event: threading.Event = None,
    output_device: int = None,
) -> None:
    """Play WAV audio with automatic sample rate resampling and system fallback.

    Serialised against every other caller. The lock has to span the whole
    playback, not just the web publish: replies, sfx pings, ambient music and
    setup announcements all play from different threads, and two of them at once
    is audible double-speak. Barge-in is unaffected — stop_event ends the clip
    that holds the lock, so the wake ping follows it instead of overlapping it.

    amplitude_cb: called once with a callable that returns the current RMS amplitude.
    stop_event: if set mid-playback, audio stops immediately (barge-in interruption).
    """
    with _audio_play_lock:
        _play_wav_bytes_locked(wav_bytes, amplitude_cb, stop_event, output_device)


def _play_wav_bytes_locked(
    wav_bytes: bytes,
    amplitude_cb=None,
    stop_event: threading.Event = None,
    output_device: int = None,
) -> None:
    """Body of play_wav_bytes. The caller must hold _audio_play_lock."""
    try:
        from core import web
        web.publish_web_audio(wav_bytes)
    except Exception:
        pass

    buf = io.BytesIO(wav_bytes)
    rate, data = wavfile.read(buf)

    if data.dtype != np.float32:
        data = data.astype(np.float32) / np.iinfo(data.dtype).max

    if data.ndim > 1:
        data = data.mean(axis=1)

    sd_kwargs = {"channels": 1}
    target_sink: str | None = None
    if output_device is not None:
        if isinstance(output_device, str):
            target_sink = output_device
        elif isinstance(output_device, int) and output_device >= 0:
            sd_kwargs["device"] = output_device

    target_hw_rate = _get_output_hw_rate(sd_kwargs.get("device"))

    for attempt in range(3):
        curr_rate = rate
        curr_data = data
        if attempt > 0 and (curr_rate != target_hw_rate or attempt == 2):
            # Resample to hardware default rate if initial rate failed or on retry
            try:
                num_samples = int(len(curr_data) * target_hw_rate / curr_rate)
                curr_data = np.interp(
                    np.linspace(0, len(curr_data), num_samples, endpoint=False),
                    np.arange(len(curr_data)),
                    curr_data
                ).astype(np.float32)
                curr_rate = target_hw_rate
            except Exception:
                pass

        chunk_size = max(1, curr_rate // 20)  # 50ms chunks
        pos = 0
        _current_amp = [0.0]
        _lock = threading.Lock()

        def amp_fn():
            with _lock:
                return _current_amp[0]

        if amplitude_cb is not None and attempt == 0:
            amplitude_cb(amp_fn)

        def callback(outdata, frames, time_info, status):
            nonlocal pos
            if stop_event and stop_event.is_set():
                outdata.fill(0)
                raise sd.CallbackStop()
            chunk = curr_data[pos : pos + frames]
            if len(chunk) == 0:
                outdata.fill(0)
                raise sd.CallbackStop()
            if len(chunk) < frames:
                outdata[: len(chunk), 0] = chunk
                outdata[len(chunk) :] = 0
                raise sd.CallbackStop()
            outdata[:, 0] = chunk
            pos += frames
            rms = float(np.sqrt(np.mean(chunk ** 2)))
            with _lock:
                _current_amp[0] = rms

        try:
            stream_kwargs = dict(sd_kwargs)
            stream_kwargs["samplerate"] = curr_rate
            stream_kwargs["callback"] = callback
            stream_kwargs["blocksize"] = chunk_size

            duration = len(curr_data) / curr_rate + 5.0
            deadline = time.monotonic() + duration

            with _scoped_sink(target_sink):
                stream = sd.OutputStream(**stream_kwargs)
            with stream:
                while time.monotonic() < deadline:
                    if not stream.active:
                        break
                    watchdog.beat()
                    if stop_event is not None:
                        if stop_event.wait(0.05):
                            break
                    else:
                        time.sleep(0.05)
            return
        except Exception as e:
            if attempt == 2:
                print(f"[audio] sd.OutputStream final attempt failed ({e}) — trying system player fallback")
            else:
                print(f"[audio] sd.OutputStream attempt {attempt+1} failed ({e}) — retrying with resampled audio...")
                # Skip backoff sleep when immediately falling back from an unsupported rate to HW rate.
                if not (attempt == 0 and rate != target_hw_rate):
                    time.sleep(0.2)

    # Fallback to system player if sounddevice OutputStream completely fails
    _system_play_wav_fallback(wav_bytes, target_sink=target_sink)


def play_pcm_stream(
    chunk_iter,
    *,
    amplitude_cb=None,
    stop_event: threading.Event | None = None,
    output_device=None,
    publish_web: bool = True,
) -> bool:
    """Stream live `(sample_rate, pcm_int16_bytes)` chunks through ONE persistent OutputStream.

    Audio begins playing as soon as the first PCM chunk arrives — eliminating both
    whole-sentence synthesis waits and per-sentence PortAudio open/close overhead.
    If a later chunk arrives at a different sample rate (e.g. ElevenLabs 16 kHz falling
    back to Piper 22050 Hz mid-reply), it is resampled smoothly into the open stream.
    Returns True if at least one chunk was played.
    """
    it = iter(chunk_iter)
    first = None
    for item in it:
        if stop_event and stop_event.is_set():
            return False
        if item and item[1]:
            first = item
            break
    if first is None:
        return False

    with _audio_play_lock:
        return _play_pcm_stream_locked(
            first,
            it,
            amplitude_cb=amplitude_cb,
            stop_event=stop_event,
            output_device=output_device,
            publish_web=publish_web,
        )


def _play_pcm_stream_locked(
    first: tuple[int, bytes],
    rest_iter,
    *,
    amplitude_cb=None,
    stop_event: threading.Event | None = None,
    output_device=None,
    publish_web: bool = True,
) -> bool:
    first_rate, first_pcm = int(first[0]), bytes(first[1])
    sd_kwargs: dict = {"channels": 1}
    target_sink: str | None = None
    if output_device is not None:
        if isinstance(output_device, str):
            target_sink = output_device
        elif isinstance(output_device, int) and output_device >= 0:
            sd_kwargs["device"] = output_device

    target_hw_rate = _get_output_hw_rate(sd_kwargs.get("device"))

    buf_lock = threading.Lock()
    buf_deque: collections.deque[np.ndarray] = collections.deque()
    buf_offset = [0]
    buffered_samples = [0]
    producer_done = threading.Event()
    playback_done = threading.Event()
    prebuf_ready = threading.Event()
    _current_amp = [0.0]
    last_audio_at = [time.monotonic()]
    web_pcm_parts: list[bytes] = []
    web_pcm_bytes = [0]
    stream_rate = first_rate

    def _enqueue_pcm(sr: int, pcm: bytes) -> None:
        if not pcm:
            return
        if len(pcm) & 1:
            pcm = pcm[:-1]
        if not pcm:
            return
        if sr != stream_rate:
            pcm, _ = resample_pcm(pcm, sr, stream_rate)
        arr = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
        if arr.size == 0:
            return
        if publish_web and web_pcm_bytes[0] < _MAX_STREAM_WEB_BYTES:
            web_pcm_parts.append(pcm)
            web_pcm_bytes[0] += len(pcm)
        target_prebuf = int(stream_rate * _STREAM_PREBUFFER_SECS)
        with buf_lock:
            buf_deque.append(arr)
            buffered_samples[0] += arr.size
            last_audio_at[0] = time.monotonic()
            if buffered_samples[0] >= target_prebuf:
                prebuf_ready.set()

    def amp_fn():
        with buf_lock:
            return _current_amp[0]

    def callback(outdata, frames, time_info, status):
        if stop_event and stop_event.is_set():
            outdata.fill(0)
            with buf_lock:
                _current_amp[0] = 0.0
            playback_done.set()
            raise sd.CallbackStop()

        filled = 0
        with buf_lock:
            while filled < frames and buf_deque:
                head = buf_deque[0]
                off = buf_offset[0]
                avail = head.size - off
                take = min(frames - filled, avail)
                outdata[filled : filled + take, 0] = head[off : off + take]
                filled += take
                buffered_samples[0] = max(0, buffered_samples[0] - take)
                if off + take >= head.size:
                    buf_deque.popleft()
                    buf_offset[0] = 0
                else:
                    buf_offset[0] = off + take
            finished = (filled == 0 and not buf_deque and producer_done.is_set())
            if filled < frames:
                outdata[filled:, 0] = 0.0
            if filled > 0:
                _current_amp[0] = float(np.sqrt(np.mean(outdata[:filled, 0] ** 2)))
                last_audio_at[0] = time.monotonic()
            else:
                _current_amp[0] = 0.0
        if finished:
            playback_done.set()
            raise sd.CallbackStop()

    # Open the single OutputStream, falling back from chunk rate -> hardware default rate.
    stream = None
    open_err = None
    candidate_rates = [first_rate]
    if target_hw_rate != first_rate:
        candidate_rates.append(target_hw_rate)
    for try_rate in candidate_rates:
        try:
            stream_rate = try_rate
            stream_kwargs = dict(sd_kwargs)
            stream_kwargs["samplerate"] = stream_rate
            stream_kwargs["callback"] = callback
            stream_kwargs["blocksize"] = max(1, stream_rate // 20)
            with _scoped_sink(target_sink):
                stream = sd.OutputStream(**stream_kwargs)
            break
        except Exception as e:
            open_err = e
            stream = None

    if stream is None:
        print(f"[audio] play_pcm_stream OutputStream failed ({open_err}) — falling back to system player")
        stream_rate = first_rate
        fb_parts: list[bytes] = []
        fb_bytes = 0

        def _collect_fb(sr: int, pcm: bytes) -> None:
            nonlocal fb_bytes
            if not pcm:
                return
            if len(pcm) & 1:
                pcm = pcm[:-1]
            if not pcm:
                return
            if sr != stream_rate:
                pcm, _ = resample_pcm(pcm, sr, stream_rate)
            if fb_bytes < _MAX_STREAM_WEB_BYTES:
                fb_parts.append(pcm)
                fb_bytes += len(pcm)

        _collect_fb(first_rate, first_pcm)
        for item in rest_iter:
            if stop_event and stop_event.is_set():
                break
            if item and item[1]:
                _collect_fb(int(item[0]), bytes(item[1]))
        all_pcm = b"".join(fb_parts)
        if all_pcm:
            wav_bytes = pcm_to_wav_bytes(all_pcm, stream_rate)
            if publish_web:
                try:
                    from core import web
                    web.publish_web_audio(wav_bytes)
                except Exception:
                    pass
            _system_play_wav_fallback(wav_bytes, target_sink=target_sink)
            return True
        return False

    # Seed the first chunk, start the producer, and allow up to 150 ms to accumulate
    # ~100 ms of audio so a slow network does not stutter on the opening word.
    _enqueue_pcm(first_rate, first_pcm)
    if amplitude_cb is not None:
        amplitude_cb(amp_fn)

    def _producer():
        try:
            for item in rest_iter:
                if stop_event and stop_event.is_set():
                    break
                if item and item[1]:
                    _enqueue_pcm(int(item[0]), bytes(item[1]))
        except Exception as e:
            print(f"[audio] play_pcm_stream producer error: {e}")
        finally:
            producer_done.set()
            prebuf_ready.set()

    prod_thread = threading.Thread(target=_producer, daemon=True, name="audio-pcm-prod")
    prod_thread.start()
    prebuf_ready.wait(timeout=_STREAM_PREBUFFER_WAIT)

    try:
        with stream:
            last_beat_audio_at = 0.0
            while not playback_done.is_set() and stream.active:
                with buf_lock:
                    recent_audio = last_audio_at[0]
                    has_queued = bool(buf_deque)
                # Beat watchdog ONLY while audio frames are actually progressing
                # (never mask a deadlocked/stalled upstream producer from systemd).
                if recent_audio > last_beat_audio_at or has_queued:
                    watchdog.beat()
                    last_beat_audio_at = recent_audio
                if stop_event is not None:
                    if stop_event.wait(0.05):
                        break
                else:
                    playback_done.wait(0.05)
    finally:
        # On barge-in/shutdown, release _audio_play_lock immediately so the wake ping
        # plays without waiting for an upstream producer blocked on queue.get().
        if not (stop_event and stop_event.is_set()):
            prod_thread.join(timeout=1.0)
        if publish_web and web_pcm_parts:
            try:
                from core import web
                web.publish_web_audio(pcm_to_wav_bytes(b"".join(web_pcm_parts), stream_rate))
            except Exception:
                pass
    return True


def _is_echo_cancel_sink(name_lower: str) -> bool:
    """PipeWire's echo-cancel sink ('echo_cancel.sink', or 'effect_input.echo_cancel' on newer PipeWire)."""
    return "echo_cancel" in name_lower or "echo-cancel" in name_lower


def get_pulseaudio_sinks() -> dict[str, str]:
    """Returns a dict mapping sink type ('internal' or 'bluetooth') to PulseAudio sink name.

    'internal' is the echo-cancel sink when PipeWire's AEC is loaded (see
    pipewire-echo-cancel.conf): playing the skull's voice there is what feeds the AEC
    its reference signal, so the mic can cancel it and the skull can't wake itself.
    The raw USB/ALSA sink (also returned as 'raw_internal') bypasses the AEC, so it is
    only used as 'internal' when echo-cancel isn't present.
    """
    sinks = {}
    try:
        out = subprocess.run(["pactl", "list", "short", "sinks"], capture_output=True, text=True, timeout=5).stdout
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 2:
                name = parts[1]
                name_lower = name.lower()
                if _is_echo_cancel_sink(name_lower):
                    sinks["echo_cancel"] = name
                elif "bluez" in name_lower or "bt" in name_lower:
                    sinks["bluetooth"] = name
                elif "usb" in name_lower or "alsa" in name_lower:
                    sinks["raw_internal"] = name
    except Exception as e:
        print(f"[audio] Error listing PulseAudio sinks: {e}")
    internal = sinks.get("echo_cancel") or sinks.get("raw_internal")
    if internal:
        sinks["internal"] = internal
    return sinks


def get_internal_speaker_sink() -> str | int | None:
    """Find Omega-7's internal hardware speaker sink or card index."""
    sinks = get_pulseaudio_sinks()
    if "internal" in sinks:
        return sinks["internal"]
    return find_local_hardware_output_device()


def find_local_hardware_output_device() -> int | None:
    """Locate the hardware card index for Omega-7's internal/USB speaker."""
    try:
        import sounddevice as sd
        devices = sd.query_devices()
        for idx, d in enumerate(devices):
            if d["max_output_channels"] > 0:
                name_lower = d["name"].lower()
                if any(hw in name_lower for hw in ("usb", "hw:", "bcm2835", "headphone", "analog")) and "default" not in name_lower and "pipewire" not in name_lower:
                    return idx
        for idx, d in enumerate(devices):
            if d["max_output_channels"] > 0 and "default" not in d["name"].lower() and "pipewire" not in d["name"].lower():
                return idx
    except Exception as e:
        print(f"[audio] Error finding local hardware output device: {e}")
    return None


def set_voice_target(target: str) -> str:
    """Switch TTS vocal output between internal speaker and Bluetooth speaker."""
    from core import config
    t_lower = target.lower().strip()
    sinks = get_pulseaudio_sinks()
    if any(k in t_lower for k in ("bluetooth", "bt", "external", "remote", "other")):
        bt_sink = sinks.get("bluetooth")
        if not bt_sink:
            # It used to set the pin to None -- the system default -- and report
            # "Voice output switched to the Bluetooth speaker" with nothing
            # connected, which is a claim about the world rather than a change to it.
            print("[audio] No Bluetooth sink present; voice output left where it was.")
            return ("No Bluetooth speaker is connected, so this unit's voice stays "
                    "on its own output. Connect one first.")
        config.VOICE_OUTPUT_DEVICE = bt_sink
        print(f"[audio] Voice output target → Bluetooth ({bt_sink})")
        return "Voice output switched to the Bluetooth speaker."
    else:
        int_sink = get_internal_speaker_sink()
        config.VOICE_OUTPUT_DEVICE = int_sink
        print(f"[audio] Voice output target → Internal speaker ({int_sink})")
        return f"Voice output returned to {config.SKULL_NAME}'s internal speaker."


def cleanup() -> None:
    pass
