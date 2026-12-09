"""Voice activity detection: is this bit of audio someone talking?

Silero VAD v5 (models/silero_vad.onnx, MIT, © Silero Team,
https://github.com/snakers4/silero-vad) on onnxruntime, which the wake word
already needs. It scores 32 ms of 16 kHz audio in well under a millisecond on
a Pi 5 and, unlike an RMS threshold, ignores fans, music and keyboard noise.

audio.record() feeds it each analysis window and asks EndOfSpeech when the
command is over: after speech has been heard, a short pause ends it; before any
speech, a longer wait gives the speaker time to start.
"""

from __future__ import annotations

import pathlib
import threading

import numpy as np

SAMPLE_RATE = 16000
CHUNK = 512    # samples per model call (32 ms)
CONTEXT = 64   # tail of the previous chunk the v5 model wants in front of each call

_MODEL_PATH = pathlib.Path(__file__).resolve().parent.parent / "models" / "silero_vad.onnx"


class SileroVAD:
    def __init__(self, path: pathlib.Path = _MODEL_PATH):
        import onnxruntime as ort
        opts = ort.SessionOptions()
        opts.inter_op_num_threads = 1
        opts.intra_op_num_threads = 1
        opts.log_severity_level = 3
        try:
            opts.add_session_config_entry("session.intra_op.allow_spinning", "0")
        except Exception:
            pass
        self._session = ort.InferenceSession(str(path), sess_options=opts, providers=["CPUExecutionProvider"])
        self._sr = np.array(SAMPLE_RATE, dtype=np.int64)
        self._lock = threading.Lock()
        self.reset()

    def reset(self) -> None:
        """Forget the previous utterance (the model is stateful)."""
        with self._lock:
            self._state = np.zeros((2, 1, 128), dtype=np.float32)
            self._context = np.zeros(CONTEXT, dtype=np.float32)
            self._pending = np.zeros(0, dtype=np.float32)

    @staticmethod
    def _to_float32(samples_16k) -> np.ndarray:
        x = np.asarray(samples_16k)
        if x.ndim > 1:
            x = x.reshape(-1)
        if x.dtype == np.float32:
            return x
        if x.dtype == np.int16:
            return x.astype(np.float32) / 32768.0
        return x.astype(np.float32)

    def feed_chunks(self, samples_16k) -> list[float]:
        """Score new 16 kHz mono audio (int16 or float in [-1, 1]) and return the
        probability of each complete 32 ms chunk in order."""
        x = self._to_float32(samples_16k)
        probs: list[float] = []
        with self._lock:
            buf = np.concatenate([self._pending, x]) if len(self._pending) else x
            n = len(buf) // CHUNK
            for i in range(n):
                chunk = buf[i * CHUNK:(i + 1) * CHUNK]
                # Without the context the model scores real speech near zero.
                x_in = np.concatenate([self._context, chunk]).reshape(1, CONTEXT + CHUNK)
                out, self._state = self._session.run(None, {"input": x_in, "state": self._state, "sr": self._sr})
                self._context = chunk[-CONTEXT:]
                probs.append(float(out[0][0]))
            self._pending = buf[n * CHUNK:]
        return probs

    def feed(self, samples_16k) -> float:
        """Score new 16 kHz mono audio (int16 or float in [-1, 1]); returns the highest
        speech probability among the complete 32 ms chunks it contained (0.0 if
        fewer than 512 new samples have accumulated)."""
        probs = self.feed_chunks(samples_16k)
        return max(probs) if probs else 0.0

    def chunk_probabilities(self, samples_16k) -> np.ndarray:
        """Score a complete 16 kHz utterance statelessly and return per-32 ms probabilities.

        Uses fresh local RNN state/context per call, so it never mutates streaming
        `feed()` state even if called on the same instance.
        """
        x = self._to_float32(samples_16k)
        if x.size == 0:
            return np.zeros(0, dtype=np.float32)
        rem = x.size % CHUNK
        if rem:
            x = np.pad(x, (0, CHUNK - rem), mode="constant")
        n = x.size // CHUNK
        probs = np.empty(n, dtype=np.float32)
        state = np.zeros((2, 1, 128), dtype=np.float32)
        context = np.zeros(CONTEXT, dtype=np.float32)
        with self._lock:
            for i in range(n):
                chunk = x[i * CHUNK:(i + 1) * CHUNK]
                x_in = np.concatenate([context, chunk]).reshape(1, CONTEXT + CHUNK)
                out, state = self._session.run(None, {"input": x_in, "state": state, "sr": self._sr})
                context = chunk[-CONTEXT:]
                probs[i] = float(out[0][0])
        return probs


class EndOfSpeech:
    """Turns per-window speech probabilities into a stop decision.

    update(prob, t) is called once per analysis window with the window's speech
    probability and the seconds elapsed since recording began. Before speech has
    been heard it stops at start_timeout (nobody spoke); after speech it stops
    once end_silence seconds have passed without speech. Pure, so it is tested in
    tests/test_vad.py.
    """

    def __init__(self, threshold: float = 0.5, start_timeout: float = 2.7, end_silence: float = 0.7):
        self.threshold = threshold
        self.start_timeout = start_timeout
        self.end_silence = end_silence
        self.started = False
        self._last_speech = 0.0

    def update(self, prob: float, t: float) -> bool:
        if prob >= self.threshold:
            self.started = True
            self._last_speech = t
        if not self.started:
            return t >= self.start_timeout
        return (t - self._last_speech) >= self.end_silence


_loaded: SileroVAD | None = None
_load_lock = threading.Lock()
_load_failed = False

# Dedicated SileroVAD instance for offline utterance speech slicing (speaker_id,
# benchmarks, enrollment). Kept completely separate from `_loaded` so speaker
# verification or background migration never contends with live audio.record().
_slicer: SileroVAD | None = None
_slicer_lock = threading.Lock()
_slicer_failed = False


def load() -> SileroVAD | None:
    """The shared detector for live audio.record(), or None if it can't be loaded."""
    global _loaded, _load_failed
    with _load_lock:
        if _loaded is None and not _load_failed:
            try:
                _loaded = SileroVAD()
                print(f"[vad] Silero VAD loaded from {_MODEL_PATH.name}.")
            except Exception as e:
                _load_failed = True
                print(f"[vad] Silero VAD unavailable ({e}) — recording ends on RMS silence instead.")
        return _loaded


def load_slicer() -> SileroVAD | None:
    """Dedicated Silero VAD instance for utterance speech extraction (never shares load())."""
    global _slicer, _slicer_failed
    with _slicer_lock:
        if _slicer is None and not _slicer_failed:
            try:
                _slicer = SileroVAD()
            except Exception as e:
                _slicer_failed = True
                print(f"[vad] Silero speech slicer unavailable ({e}) — falling back to energy mask.")
        return _slicer


def _energy_speech_mask(x: np.ndarray) -> np.ndarray:
    """Fallback per-chunk activity mask used only when Silero VAD ONNX is unavailable."""
    n = (x.size + CHUNK - 1) // CHUNK
    if n <= 0:
        return np.zeros(0, dtype=bool)
    rms = np.empty(n, dtype=np.float32)
    for i in range(n):
        seg = x[i * CHUNK : min(x.size, (i + 1) * CHUNK)]
        rms[i] = float(np.sqrt(np.mean(seg * seg))) if seg.size else 0.0
    p95 = float(np.percentile(rms, 95))
    floor = max(0.015, p95 * 0.12)
    return rms > floor


def extract_speech_pcm(
    samples_16k,
    *,
    threshold: float = 0.45,
    pad_chunks: int = 2,
) -> tuple[np.ndarray, float]:
    """Return `(voiced_pcm_float32, voiced_secs)` from 16 kHz mono audio.

    `voiced_secs` measures strictly the unpadded active speech duration (so isolated
    clicks plus padding cannot inflate duration past speaker-ID gates), while
    `voiced_pcm_float32` keeps `±pad_chunks` (default ±64 ms) around each active
    span to preserve consonant onsets/offsets for the neural speaker embedder.
    """
    x = SileroVAD._to_float32(samples_16k)
    if x.size == 0:
        return np.zeros(0, dtype=np.float32), 0.0

    slicer = load_slicer()
    if slicer is not None:
        probs = slicer.chunk_probabilities(x)
        active = probs >= float(threshold)
    else:
        active = _energy_speech_mask(x)

    n_chunks = active.size
    if n_chunks == 0 or not np.any(active):
        return np.zeros(0, dtype=np.float32), 0.0

    active_samples = min(x.size, int(np.count_nonzero(active)) * CHUNK)
    voiced_secs = active_samples / float(SAMPLE_RATE)

    if pad_chunks > 0:
        keep = active.copy()
        idxs = np.flatnonzero(active)
        for idx in idxs:
            lo = max(0, int(idx) - pad_chunks)
            hi = min(n_chunks, int(idx) + pad_chunks + 1)
            keep[lo:hi] = True
    else:
        keep = active

    spans = []
    for i in np.flatnonzero(keep):
        start = int(i) * CHUNK
        end = min(x.size, start + CHUNK)
        if end > start:
            spans.append(x[start:end])

    if not spans:
        return np.zeros(0, dtype=np.float32), 0.0
    return np.ascontiguousarray(np.concatenate(spans), dtype=np.float32), voiced_secs


def trim_silence_span(
    samples_16k,
    *,
    threshold: float = 0.45,
    pad_chunks: int = 6,
) -> tuple[np.ndarray, float]:
    """Crop ONLY leading and trailing silence, preserving all interior audio intact.

    Unlike `extract_speech_pcm` (which drops interior silent pauses for speaker
    embedding), speech-to-text needs continuous interior audio so quiet syllables
    are never cut and no mid-sentence splice clicks are introduced.
    """
    arr = np.asarray(samples_16k)
    if arr.ndim > 1:
        arr = arr.reshape(-1)
    if arr.size == 0:
        return arr, 0.0

    x = SileroVAD._to_float32(arr)
    slicer = load_slicer()
    if slicer is not None:
        probs = slicer.chunk_probabilities(x)
        active = probs >= float(threshold)
    else:
        active = _energy_speech_mask(x)

    idxs = np.flatnonzero(active)
    if idxs.size == 0:
        return arr[:0], 0.0

    voiced_secs = min(arr.size, int(idxs.size) * CHUNK) / float(SAMPLE_RATE)
    lo = max(0, int(idxs[0]) - pad_chunks) * CHUNK
    hi = min(arr.size, (int(idxs[-1]) + pad_chunks + 1) * CHUNK)
    return np.ascontiguousarray(arr[lo:hi]), voiced_secs
