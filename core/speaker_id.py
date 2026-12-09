"""
Neural speaker identification module (Phase 1).

Backed by Apache-2.0 neural speaker embedding ONNX models (default: WeSpeaker
ResNet34-LM 256-D; optional fast toggle: 3D-Speaker CAM++ 512-D) running on the
shared `onnxruntime` engine with `kaldi-native-fbank` 80-mel features verified to
1.000000 cosine parity against `sherpa-onnx`, Silero VAD utterance speech slicing,
multi-template galleries stored atomically as pickle-free `.npz` archives tied to
a content fingerprint of the ONNX weights, bounded <=3.5 s windowed inference
with ORT CPU arena disabled for flat Pi 5 RAM, Top-1 vs Top-2 margin gating,
3-state accept/reject/abstain verdicts, and speaker-agreement-gated wake-phrase
assist for short commands.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import io
import json
from math import gcd
import os
import pathlib
import shutil
import sys
import tempfile
import threading
import time
import urllib.request
from typing import Any

import numpy as np
import scipy.io.wavfile as wavfile
from scipy.signal import resample_poly

from core import config, vad, watchdog

BACKEND_NAME = "neural_onnx"

# Directory setup
VOICES_DIR = pathlib.Path(config.data_path("voices"))
MODEL_PATH = VOICES_DIR / "speaker_embeddings.npz"

# Bump whenever the feature extractor or embedding gallery layout changes:
#   1-3: legacy MFCC / GMM-UBM pickle (`speaker_model.pkl`, retired in Phase 1)
#   4:   80-mel Kaldi fbank (povey, high_freq=-400, snip_edges=False, CMN) +
#        Silero VAD speech slicing + fingerprinted neural ONNX `.npz` gallery
FEATURE_VERSION = 4
FEATURE_RATE = 16000

REPO_DIR = pathlib.Path(__file__).resolve().parent.parent

_SHERPA_RELEASE_BASE = (
    "https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models"
)
_MODEL_SPECS: dict[str, dict[str, Any]] = {
    "resnet34": {
        "filename": "wespeaker_en_voxceleb_resnet34_LM.onnx",
        "url": f"{_SHERPA_RELEASE_BASE}/wespeaker_en_voxceleb_resnet34_LM.onnx",
        "sha256": "ce2c5db3fb2c438f1d58de35577c951bc27ea0d41ef74968de4a480a1a59e39b",
        "default_normalize_samples": False,  # model metadata sets normalize_samples='0'
    },
    "campplus": {
        "filename": "3dspeaker_speech_campplus_sv_en_voxceleb_16k.onnx",
        "url": f"{_SHERPA_RELEASE_BASE}/3dspeaker_speech_campplus_sv_en_voxceleb_16k.onnx",
        "sha256": "98daf9bcf1c8abf3db374fec4c27a5eda7c58705bb3f180d057b085a72a88bb5",
        "default_normalize_samples": True,   # model metadata sets normalize_samples='1'
    },
}

# Thread safety across main turn thread, background migration, and web audio thread.
_model_lock = threading.RLock()
_train_lock = threading.Lock()
_session_lock = threading.Lock()
_download_lock = threading.Lock()
_infer_lock = threading.Lock()
_retrain_in_progress = False

# Active multi-template gallery: speaker name -> list of L2-normalized float32 embeddings.
_speaker_models: dict[str, list[np.ndarray]] = {}
_loaded_model_name: str | None = None
_loaded_model_sig: str | None = None
_retrain_attempted_for: str | None = None
_failed_model_sig: tuple[int, int, str] | None = None

# Cached ONNX Runtime session (single active speaker model to keep Pi 5 RAM minimal).
_ort_session = None
_ort_input_name: str = ""
_ort_output_name: str = ""
_ort_normalize_samples: bool = False
_ort_model_name: str | None = None
_ort_model_sig: str | None = None
_custom_fallback_warned = False
_model_load_warned = False

# Download resilience: back off failed fetches for 10 min and prevent concurrent retries.
_DOWNLOAD_BACKOFF_SECS = 600.0
_download_failed_at: dict[str, float] = {}
_download_in_progress: set[str] = set()

# Duration & decision tuning (calibrated on Pi 5 real recordings + wake clips).
# Real short commands and wake summons carry ~0.55-0.75 s of unpadded Silero VAD
# speech. 0.5-1.5 s is a confirm-only band (may accept, never decisively rejects);
# >= 1.5 s enables decisive rejection and continuity eviction.
_MIN_VOICED_SECS = 0.5            # under 0.5 s voiced speech -> abstain ("too_short")
_DEPENDABLE_VOICED_SECS = 1.5     # 0.5-1.5 s may confirm, never decisively reject
_MIN_WAKE_ASSIST_SECS = 0.45      # minimum voiced speech in wake tail to assist
_MIN_CMD_AGREEMENT_SECS = 0.35    # minimum command speech to verify same-speaker fusion
_WAKE_AGREEMENT_THRESHOLD = 0.40  # minimum cosine(wake_emb, cmd_emb) to fuse audio
_WAKE_ONLY_BONUS = 0.05           # stricter margin required when cmd has <0.35 s speech
_CONTINUITY_SECS = 600.0          # a confident ID carries over unsure turns for 10 minutes

# Multi-template enrollment & bounded runtime inference windows (hard-caps ORT
# activation RAM even on 30 s answers or 10 MB web audio uploads).
_TEMPLATE_WINDOW_SECS = 3.5
_TEMPLATE_HOP_SECS = 2.0
_TEMPLATE_MIN_TAIL_SECS = 1.5
_MAX_TEMPLATES_PER_SPEAKER = 24
_MAX_EMBED_WINDOWS = 3            # max 3 x 3.5 s windows per runtime utterance
_MAX_VAD_SECS = 60.0              # cap Silero VAD scan on oversized web uploads
_content_sig_cache: dict[str, tuple[int, int, str]] = {}


def _beat_watchdog_if_main() -> None:
    """Feed systemd watchdog ONLY from the main thread so background threads never mask hangs."""
    if threading.current_thread() is threading.main_thread():
        watchdog.beat()

_last_confident: tuple[str, float] | None = None
_LAST_SPEAKER_PATH = pathlib.Path(config.data_path("last_speaker.json"))
_last_confident_loaded = False
_persist_lock = threading.Lock()
_persist_gen_lock = threading.Lock()
_persist_gen = 0
_persist_thread: threading.Thread | None = None


@dataclass(frozen=True)
class SpeakerResult:
    """Three-state speaker verification verdict.

    status:
      - "accept": confident match to `name`
      - "reject": decisive non-match (must NOT be overwritten by carry-forward)
      - "abstain": too short, noisy, borderline, low margin, model mismatch, or
        no models loaded (`name` may reflect a carried-over speaker when
        `update_continuity=True`)
    """

    status: str
    name: str | None
    score: float | None
    voiced_secs: float
    reason: str
    carried: bool = False
    lean_name: str | None = None
    carried_at: float | None = None


def active_model_name() -> str:
    """Return the active speaker model key ('resnet34', 'campplus', or 'onnx:<stem>')."""
    global _custom_fallback_warned
    choice = (getattr(config, "SPEAKER_MODEL", "resnet34") or "resnet34").strip().lower()
    if choice in _MODEL_SPECS:
        return choice
    if choice == "onnx":
        raw_path = (getattr(config, "SPEAKER_MODEL_PATH", "") or "").strip()
        if raw_path:
            p = pathlib.Path(raw_path).expanduser()
            if p.is_file():
                return f"onnx:{p.stem}"
        if not _custom_fallback_warned:
            _custom_fallback_warned = True
            print(
                "[speaker_id] SPEAKER_MODEL=onnx requested, but SPEAKER_MODEL_PATH "
                f"{raw_path!r} was not found — falling back to 'resnet34'."
            )
        return "resnet34"
    return "resnet34"


def _file_content_sig(path: pathlib.Path) -> str | None:
    """Fast cached content fingerprint (`<name>:<size>:<sha256_head_tail>`) for ONNX weights."""
    try:
        st = path.stat()
        size = int(st.st_size)
        mtime_ns = int(st.st_mtime_ns)
        key = str(path)
        cached = _content_sig_cache.get(key)
        if cached is not None and cached[0] == mtime_ns and cached[1] == size:
            return cached[2]
        h = hashlib.sha256()
        h.update(str(size).encode("ascii"))
        with path.open("rb") as f:
            h.update(f.read(65536))
            if size > 65536:
                f.seek(max(0, size - 65536))
                h.update(f.read(65536))
        sig = f"{path.name}:{size}:{h.hexdigest()[:16]}"
        _content_sig_cache[key] = (mtime_ns, size, sig)
        return sig
    except OSError:
        return None


def _download_model_atomically(
    url: str,
    dest: pathlib.Path,
    *,
    expected_sha256: str | None = None,
) -> pathlib.Path | None:
    """Download an ONNX speaker model to `dest` via temp file + integrity check + os.replace.

    Immediately wraps `fd` with `os.fdopen` before opening the network request so
    no file descriptor can leak on DNS/timeout/HTTP errors, verifies `Content-Length`
    and pinned SHA-256 so truncated downloads are rejected, and feeds the watchdog
    only if running on the main thread.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.name}.", suffix=".tmp", dir=str(dest.parent))
    tmp_path = pathlib.Path(tmp_name)
    try:
        hasher = hashlib.sha256()
        expected_len: int | None = None
        received = 0
        with os.fdopen(fd, "wb") as out:
            print(f"[speaker_id] Downloading neural speaker model {dest.name} ...")
            req = urllib.request.Request(url, headers={"User-Agent": "Omega7-ServoSkull/1.0"})
            with urllib.request.urlopen(req, timeout=30) as resp:
                cl = resp.headers.get("Content-Length") if getattr(resp, "headers", None) else None
                if cl and str(cl).strip().isdigit():
                    expected_len = int(str(cl).strip())
                while True:
                    _beat_watchdog_if_main()
                    chunk = resp.read(256 * 1024)
                    if not chunk:
                        break
                    out.write(chunk)
                    hasher.update(chunk)
                    received += len(chunk)
            out.flush()
            os.fsync(out.fileno())
        if expected_len is not None and received != expected_len:
            raise ValueError(f"Truncated download ({received} of {expected_len} bytes)")
        if received < 1_000_000:
            raise ValueError(f"Downloaded file unexpectedly small ({received} bytes)")
        if expected_sha256 and hasher.hexdigest().lower() != expected_sha256.lower():
            raise ValueError(f"SHA-256 mismatch (got {hasher.hexdigest()[:16]}, want {expected_sha256[:16]})")
        os.replace(tmp_path, dest)
        try:
            dir_fd = os.open(dest.parent, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass
        print(f"[speaker_id] Downloaded {dest.name} ({received / (1024 * 1024):.1f} MiB).")
        return dest
    except Exception as e:
        print(f"[speaker_id] Failed to download {dest.name}: {e}")
        try:
            tmp_path.unlink(missing_ok=True)
        except Exception:
            pass
        return None


def _resolve_model_path(model_name: str, *, allow_download: bool = True) -> pathlib.Path | None:
    """Locate the ONNX file for `model_name`, downloading atomically with backoff if allowed.

    `SPEAKER_MODEL_PATH` is honoured ONLY when `SPEAKER_MODEL=onnx`, preventing
    built-in model labels (`resnet34`, `campplus`) from being bound to mismatched weights.
    """
    if model_name.startswith("onnx:"):
        raw_path = (getattr(config, "SPEAKER_MODEL_PATH", "") or "").strip()
        p = pathlib.Path(raw_path).expanduser() if raw_path else None
        return p if (p is not None and p.is_file()) else None

    spec = _MODEL_SPECS.get(model_name) or _MODEL_SPECS["resnet34"]
    filename = spec["filename"]

    repo_candidate = REPO_DIR / "models" / filename
    if repo_candidate.is_file():
        return repo_candidate

    data_candidate = config.data_path("models") / filename
    if data_candidate.is_file():
        return data_candidate

    if not allow_download:
        return None

    with _download_lock:
        now = time.monotonic()
        last_fail = _download_failed_at.get(model_name)
        if last_fail is not None and (now - last_fail) < _DOWNLOAD_BACKOFF_SECS:
            return None
        if model_name in _download_in_progress:
            return None
        _download_in_progress.add(model_name)

    try:
        fetched = _download_model_atomically(
            spec["url"],
            data_candidate,
            expected_sha256=spec.get("sha256"),
        )
    finally:
        with _download_lock:
            _download_in_progress.discard(model_name)

    with _download_lock:
        if fetched is None:
            _download_failed_at[model_name] = time.monotonic()
        else:
            _download_failed_at.pop(model_name, None)
    return fetched


def _trigger_background_model_fetch(model_name: str) -> None:
    """Fetch a missing built-in ONNX model in the background without blocking live turns."""
    if model_name.startswith("onnx:") or model_name not in _MODEL_SPECS:
        return
    with _download_lock:
        now = time.monotonic()
        last_fail = _download_failed_at.get(model_name)
        if last_fail is not None and (now - last_fail) < _DOWNLOAD_BACKOFF_SECS:
            return
        if model_name in _download_in_progress:
            return

    def _worker():
        try:
            fetched = _resolve_model_path(model_name, allow_download=True)
            if fetched is not None:
                with _model_lock:
                    needs_gallery = not _speaker_models or _loaded_model_name != model_name
                if needs_gallery and _has_voice_samples():
                    load_model(allow_background_retrain=True)
        except Exception as e:
            print(f"[speaker_id] Background model fetch error ({model_name}): {e}")

    threading.Thread(target=_worker, daemon=True, name="speaker-model-fetch").start()


def _get_session(
    model_name: str | None = None,
    *,
    allow_download: bool = True,
) -> tuple[Any, str, str, bool, str, str | None] | None:
    """Return cached `(session, input_name, output_name, normalize_samples, model_name, model_sig)`."""
    global _ort_session, _ort_input_name, _ort_output_name
    global _ort_normalize_samples, _ort_model_name, _ort_model_sig, _model_load_warned

    want = model_name or active_model_name()
    # Resolve (and optionally download) OUTSIDE `_session_lock` so non-blocking
    # live turns (`allow_download=False`) never stall behind a network fetch.
    path = _resolve_model_path(want, allow_download=allow_download)
    with _session_lock:
        if path is None:
            if not _model_load_warned:
                _model_load_warned = True
                print(f"[speaker_id] Neural speaker model '{want}' is unavailable.")
            return None

        sig = _file_content_sig(path)
        if _ort_session is not None and _ort_model_name == want and _ort_model_sig == sig:
            return (
                _ort_session,
                _ort_input_name,
                _ort_output_name,
                _ort_normalize_samples,
                _ort_model_name,
                _ort_model_sig,
            )

        try:
            import onnxruntime as ort

            opts = ort.SessionOptions()
            opts.intra_op_num_threads = 2
            opts.inter_op_num_threads = 1
            opts.enable_cpu_mem_arena = False  # return scratchpad pages to OS on 2 GiB Pi 5
            opts.log_severity_level = 3
            try:
                opts.add_session_config_entry("session.intra_op.allow_spinning", "0")
            except Exception:
                pass

            # Release any previous session before loading a new model to stay under 2 GiB RAM.
            _ort_session = None
            sess = ort.InferenceSession(str(path), sess_options=opts, providers=["CPUExecutionProvider"])
            meta = sess.get_modelmeta().custom_metadata_map or {}
            spec = _MODEL_SPECS.get(want, {})
            if "normalize_samples" in meta:
                norm_samples = str(meta["normalize_samples"]).strip() == "1"
            else:
                norm_samples = bool(spec.get("default_normalize_samples", True))

            in_name = sess.get_inputs()[0].name
            out_name = sess.get_outputs()[0].name
            _ort_session = sess
            _ort_input_name = in_name
            _ort_output_name = out_name
            _ort_normalize_samples = norm_samples
            _ort_model_name = want
            _ort_model_sig = sig
            _model_load_warned = False
            print(
                f"[speaker_id] Loaded neural speaker model '{want}' from {path.name} "
                f"(normalize_samples={int(norm_samples)})."
            )
            return sess, in_name, out_name, norm_samples, want, sig
        except Exception as e:
            if not _model_load_warned:
                _model_load_warned = True
                print(f"[speaker_id] Failed to load neural speaker model '{want}': {e}")
            # Only remove an auto-downloaded file in USER_DATA_DIR/models if its SHA-256
            # fails verification (a verified file failing to load indicates an ORT/OOM
            # error, not corruption — avoid a delete/re-download loop).
            try:
                cache_dir = config.data_path("models").resolve()
                expected_sha = (_MODEL_SPECS.get(want) or {}).get("sha256")
                if path.resolve().parent == cache_dir and not want.startswith("onnx:"):
                    corrupt = False
                    if expected_sha:
                        h = hashlib.sha256()
                        with path.open("rb") as fh:
                            for blk in iter(lambda: fh.read(256 * 1024), b""):
                                h.update(blk)
                        corrupt = h.hexdigest().lower() != expected_sha.lower()
                    if corrupt:
                        path.unlink(missing_ok=True)
                        print(f"[speaker_id] Removed corrupted cached weights {path.name}.")
                    with _download_lock:
                        _download_failed_at[want] = time.monotonic()
            except Exception:
                pass
            return None


def _l2_normalize(vec: np.ndarray) -> np.ndarray | None:
    v = np.asarray(vec, dtype=np.float32).ravel()
    if v.size == 0 or not np.all(np.isfinite(v)):
        return None
    norm = float(np.linalg.norm(v))
    if norm <= 1e-8:
        return None
    return (v / norm).astype(np.float32, copy=False)


def _extract_fbank(pcm_16k_f32: np.ndarray, *, normalize_samples: bool) -> np.ndarray:
    """Compute 80-dim Kaldi log-mel filterbanks matching sherpa-onnx to 1.000000 cosine parity."""
    import kaldi_native_fbank as knf

    wave_in = np.asarray(pcm_16k_f32, dtype=np.float32).ravel()
    if wave_in.size == 0:
        return np.zeros((0, 80), dtype=np.float32)

    if not normalize_samples:
        wave_in = wave_in * 32768.0
    wave_in = np.ascontiguousarray(wave_in, dtype=np.float32)

    opts = knf.FbankOptions()
    opts.frame_opts.samp_freq = float(FEATURE_RATE)
    opts.frame_opts.frame_length_ms = 25.0
    opts.frame_opts.frame_shift_ms = 10.0
    opts.frame_opts.dither = 0.0
    opts.frame_opts.window_type = "povey"
    opts.frame_opts.snip_edges = False
    opts.frame_opts.preemph_coeff = 0.97
    opts.frame_opts.remove_dc_offset = True
    opts.mel_opts.num_bins = 80
    opts.mel_opts.low_freq = 20.0
    opts.mel_opts.high_freq = -400.0
    opts.use_energy = False
    opts.use_power = True

    fbank = knf.OnlineFbank(opts)
    fbank.accept_waveform(float(FEATURE_RATE), wave_in)
    fbank.input_finished()
    n_frames = fbank.num_frames_ready
    if n_frames <= 0:
        return np.zeros((0, 80), dtype=np.float32)
    feats = np.stack([fbank.get_frame(i) for i in range(n_frames)], axis=0).astype(np.float32)
    # Utterance-level global-mean CMN (required by WeSpeaker & 3D-Speaker models).
    feats -= feats.mean(axis=0, keepdims=True)
    return feats


def _embed_single_window(
    window_16k_f32: np.ndarray,
    session_info: tuple[Any, str, str, bool, str, str | None],
) -> np.ndarray | None:
    sess, in_name, out_name, norm_samples, _resolved, _sig = session_info
    feats = _extract_fbank(window_16k_f32, normalize_samples=norm_samples)
    if feats.shape[0] < 10:
        return None
    with _infer_lock:
        out = sess.run([out_name], {in_name: feats[np.newaxis, :, :]})[0]
    return _l2_normalize(out)


def _embed_pcm(
    pcm_16k_f32: np.ndarray,
    *,
    model_name: str | None = None,
    allow_download: bool = True,
    session_info: tuple[Any, str, str, bool, str, str | None] | None = None,
) -> np.ndarray | None:
    """Compute an L2-normalized speaker embedding with strictly bounded <=3.5 s windows.

    Clips longer than `_TEMPLATE_WINDOW_SECS` (e.g. 30 s answers or multi-minute
    web audio uploads) are split into at most `_MAX_EMBED_WINDOWS` evenly spaced
    3.5 s windows, embedded individually, and averaged so activation RAM stays
    flat on the 2 GiB Pi 5.
    """
    info = session_info if session_info is not None else _get_session(model_name, allow_download=allow_download)
    if info is None:
        return None

    arr = np.asarray(pcm_16k_f32, dtype=np.float32).ravel()
    if arr.size == 0:
        return None

    win_samples = int(round(_TEMPLATE_WINDOW_SECS * FEATURE_RATE))
    if arr.size <= win_samples:
        return _embed_single_window(arr, info)

    n_windows = min(_MAX_EMBED_WINDOWS, max(2, int(np.ceil(arr.size / float(win_samples)))))
    starts = np.linspace(0, arr.size - win_samples, n_windows, dtype=int)
    vecs = []
    for start in starts:
        s = int(start)
        v = _embed_single_window(arr[s : s + win_samples], info)
        if v is not None:
            vecs.append(v)
    if not vecs:
        return None
    if len(vecs) == 1:
        return vecs[0]
    return _l2_normalize(np.mean(vecs, axis=0))


def _read_pcm_16k(src) -> np.ndarray:
    """Read mono float32 [-1, 1] PCM resampled to 16 kHz from WAV bytes or a file path."""
    if isinstance(src, (bytes, bytearray)):
        if len(src) <= 44:
            return np.zeros(0, dtype=np.float32)
        sr, data = wavfile.read(io.BytesIO(src))
    else:
        p = pathlib.Path(src)
        if not p.is_file() or p.stat().st_size <= 44:
            return np.zeros(0, dtype=np.float32)
        sr, data = wavfile.read(str(p))

    if data.ndim > 1:
        data = data[:, 0]
    if data.size == 0:
        return np.zeros(0, dtype=np.float32)

    if data.dtype == np.int16:
        sig = data.astype(np.float32) / 32768.0
    elif data.dtype == np.int32:
        sig = data.astype(np.float32) / 2147483648.0
    elif data.dtype == np.uint8:
        sig = (data.astype(np.float32) - 128.0) / 128.0
    else:
        sig = np.clip(np.asarray(data, dtype=np.float32), -1.0, 1.0)

    sr = int(sr)
    if sr <= 0:
        return np.zeros(0, dtype=np.float32)
    if sr != FEATURE_RATE:
        g = gcd(FEATURE_RATE, sr)
        sig = resample_poly(sig, FEATURE_RATE // g, sr // g).astype(np.float32, copy=False)
    return np.ascontiguousarray(sig, dtype=np.float32)


def _extract_voiced_pcm(src, *, max_secs: float = _MAX_VAD_SECS) -> tuple[np.ndarray, float]:
    """Read WAV `src`, resample to 16 kHz (capped at `max_secs`), and slice speech via Silero VAD."""
    sig_16k = _read_pcm_16k(src)
    if sig_16k.size == 0:
        return np.zeros(0, dtype=np.float32), 0.0
    if max_secs > 0:
        max_samples = int(round(max_secs * FEATURE_RATE))
        if sig_16k.size > max_samples:
            sig_16k = sig_16k[:max_samples]
    return vad.extract_speech_pcm(sig_16k, threshold=0.45, pad_chunks=2)


def _segment_voiced_windows(pcm_16k_f32: np.ndarray) -> list[np.ndarray]:
    """Split a long voiced recording into 3.5 s enrollment windows matched to command lengths."""
    n = pcm_16k_f32.size
    min_samples = int(round(_MIN_VOICED_SECS * FEATURE_RATE))
    if n < min_samples:
        return []
    win = int(round(_TEMPLATE_WINDOW_SECS * FEATURE_RATE))
    hop = int(round(_TEMPLATE_HOP_SECS * FEATURE_RATE))
    min_tail = int(round(_TEMPLATE_MIN_TAIL_SECS * FEATURE_RATE))

    if n <= win:
        return [pcm_16k_f32]

    windows: list[np.ndarray] = []
    start = 0
    while start + win <= n:
        windows.append(pcm_16k_f32[start : start + win])
        start += hop
    # Capture uncovered trailing speech if at least _TEMPLATE_MIN_TAIL_SECS remains.
    last_end = (start - hop) + win if windows else 0
    if n - last_end >= min_tail:
        windows.append(pcm_16k_f32[max(0, n - win) : n])
    return windows


def _score_profile(templates: list[np.ndarray], emb: np.ndarray) -> float:
    """Outlier-resistant cosine similarity: top-2 mean when >=3 templates exist, else max."""
    if not templates or emb is None:
        return -1.0
    sims = [
        float(np.dot(t, emb))
        for t in templates
        if t.shape == emb.shape
    ]
    if not sims:
        return -1.0
    sims.sort(reverse=True)
    if len(sims) >= 3:
        return 0.5 * (sims[0] + sims[1])
    return sims[0]


def _score_embedding(
    emb: np.ndarray,
    models_snap: dict[str, list[np.ndarray]],
) -> tuple[str | None, float, float | None, bool]:
    """Score `emb` against all enrolled speakers.

    Returns `(best_name, best_score, margin, comparable)` where `comparable` is
    False if no gallery template shared `emb.shape` (e.g. weights swapped without
    retraining), so callers abstain and trigger a rebuild instead of rejecting.
    """
    scored = []
    for name, templates in models_snap.items():
        if not templates:
            continue
        compat = [t for t in templates if t.shape == emb.shape]
        if compat:
            scored.append((name, _score_profile(compat, emb)))
    if not scored:
        return None, -1.0, None, False
    scored.sort(key=lambda item: item[1], reverse=True)
    best_name, best_score = scored[0]
    margin = (best_score - scored[1][1]) if len(scored) >= 2 else None
    return best_name, best_score, margin, True


def _load_last_confident() -> None:
    """Restore the carried-over speaker from disk, once per process."""
    global _last_confident, _last_confident_loaded
    with _model_lock:
        _last_confident_loaded = True
        try:
            if not _LAST_SPEAKER_PATH.exists():
                return
            saved = json.loads(_LAST_SPEAKER_PATH.read_text())
            name, when = str(saved["name"]), float(saved["at"])
        except Exception as e:
            print(f"[speaker_id] Could not read the last speaker: {e}")
            return
        if not name or name not in _speaker_models:
            return  # the profile was purged or renamed since
        age = time.time() - when
        if age >= _CONTINUITY_SECS:
            return
        _last_confident = (name, when)
        print(f"[speaker_id] Carrying '{name}' over from before the restart ({age:.0f}s ago).")


def _write_last_confident(path: pathlib.Path, name: str, ts: float, gen: int) -> None:
    with _persist_lock:
        with _persist_gen_lock:
            if gen != _persist_gen:
                return
        try:
            config.atomic_write(path, json.dumps({"name": name, "at": ts}))
        except Exception as e:
            print(f"[speaker_id] Could not save the last speaker: {e}")


def flush_continuity(timeout: float = 2.0) -> None:
    """Wait briefly for any in-flight background continuity disk write to finish."""
    t = _persist_thread
    if t is not None and t.is_alive():
        t.join(timeout=timeout)


def _remember_confident(name: str, *, background: bool = False) -> None:
    """Record a positive identification, in memory and on disk.

    Live turns pass `background=True` so SD-card fsync never blocks turn latency;
    direct/test callers remain synchronous. A monotonic generation guard under a
    fast lock (never blocked by SD fsync) ensures a subsequent `_forget_confident()`
    can never be overwritten by a stale write.
    """
    global _last_confident, _persist_gen, _persist_thread
    ts = time.time()
    path = _LAST_SPEAKER_PATH
    with _model_lock:
        _last_confident = (name, ts)
        with _persist_gen_lock:
            _persist_gen += 1
            gen = _persist_gen
    if background:
        t = threading.Thread(
            target=_write_last_confident,
            args=(path, name, ts, gen),
            daemon=True,
            name="speaker-continuity",
        )
        _persist_thread = t
        t.start()
    else:
        _write_last_confident(path, name, ts, gen)


def _forget_confident() -> None:
    """Drop the carried-over speaker; a different voice is on the mic."""
    global _last_confident, _persist_gen
    path = _LAST_SPEAKER_PATH
    with _model_lock:
        _last_confident = None
        with _persist_gen_lock:
            _persist_gen += 1
            gen = _persist_gen
    with _persist_lock:
        with _persist_gen_lock:
            if gen != _persist_gen:
                return
        try:
            path.unlink(missing_ok=True)
        except Exception:
            pass


def clear_continuity() -> None:
    """Publicly clear carried-over voice continuity (e.g. on sustained ToF departure)."""
    _forget_confident()


def forget_speaker(name: str) -> None:
    """Drop the carried-over identification if it names `name` (case-insensitive)."""
    with _model_lock:
        stored = None
        if _last_confident:
            stored = _last_confident[0]
        else:
            try:
                if _LAST_SPEAKER_PATH.exists():
                    stored = str(json.loads(_LAST_SPEAKER_PATH.read_text())["name"])
            except Exception:
                return
        if stored and name and stored.lower() == name.lower():
            _forget_confident()


def _recover_interrupted_swap(root: pathlib.Path) -> None:
    """Restore `.backup_<name>_*` if power dropped between rename-out and rename-in."""
    if not root.exists():
        return
    try:
        for entry in sorted(root.iterdir()):
            if not entry.is_dir() or not entry.name.startswith(".backup_"):
                continue
            rest = entry.name[len(".backup_"):]
            if "_" not in rest:
                continue
            orig_name = rest.rsplit("_", 1)[0]
            if not orig_name:
                continue
            target = root / orig_name
            if not target.exists():
                try:
                    entry.rename(target)
                    print(f"[speaker_id] Recovered interrupted backup for '{orig_name}'.")
                except Exception as e:
                    print(f"[speaker_id] Could not recover backup {entry.name}: {e}")
    except OSError:
        pass


def enrolled_names() -> list[str]:
    _recover_interrupted_swap(VOICES_DIR)
    names_by_low: dict[str, str] = {}
    with _model_lock:
        for n in _speaker_models.keys():
            names_by_low.setdefault(n.lower(), n)
    if not names_by_low and MODEL_PATH.exists() and load_model(allow_background_retrain=False):
        with _model_lock:
            for n in _speaker_models.keys():
                names_by_low.setdefault(n.lower(), n)
    if VOICES_DIR.exists():
        for d in sorted(VOICES_DIR.iterdir(), key=lambda p: p.name.lower()):
            if d.is_dir() and not d.name.startswith(".") and d.name != "debug_faces" and any(d.glob("*.wav")):
                names_by_low.setdefault(d.name.lower(), d.name)
    return sorted(names_by_low.values())


def has_profile(name: str) -> bool:
    low = (name or "").strip().lower()
    if not low:
        return False
    return any(n.lower() == low for n in enrolled_names())


def profile_stats() -> dict[str, dict[str, int]]:
    """Return `{name: {'samples': wav_count, 'templates': template_count}}` for all voice profiles."""
    if not getattr(config, "COGITATION_SUSPENDED", False):
        _recover_interrupted_swap(VOICES_DIR)
    stats: dict[str, dict[str, int]] = {}
    low_to_name: dict[str, str] = {}

    with _model_lock:
        if not _speaker_models and MODEL_PATH.exists():
            load_model(allow_background_retrain=False)
        for name, vecs in _speaker_models.items():
            low = name.lower()
            low_to_name[low] = name
            stats[name] = {"samples": 0, "templates": len(vecs)}

    if VOICES_DIR.exists():
        for d in sorted(VOICES_DIR.iterdir(), key=lambda p: p.name.lower()):
            if not d.is_dir() or d.name.startswith(".") or d.name == "debug_faces":
                continue
            wav_count = sum(1 for f in d.iterdir() if f.is_file() and f.suffix.lower() == ".wav")
            if wav_count <= 0:
                continue
            name = low_to_name.setdefault(d.name.lower(), d.name)
            entry = stats.setdefault(name, {"samples": 0, "templates": 0})
            entry["samples"] += wav_count
    return stats


def add_voice_sample(name: str, wav_bytes: bytes) -> tuple[bool, str]:
    """Append one owner-confirmed WAV sample to `name`'s voice profile and retrain.

    Rejects clips with < 1.0 s of Silero-VAD voiced speech and rolls back the
    new file if retraining fails so the existing gallery is never degraded.
    """
    canonical = config.canonical_identity_name(name)
    if not canonical:
        return False, "Invalid name: letters, digits, spaces, hyphens and apostrophes only."
    if not wav_bytes or len(wav_bytes) < 100:
        return False, "Audio sample is empty or too short."

    try:
        _, secs = _extract_voiced_pcm(wav_bytes)
    except Exception as e:
        return False, f"Could not decode audio sample: {e}"
    if secs < 1.0:
        return False, f"Audio sample had only {secs:.2f}s of voiced speech (need >= 1.0s)."

    VOICES_DIR.mkdir(parents=True, exist_ok=True)
    target_dir = VOICES_DIR / canonical
    created_dir = not target_dir.exists()
    target_dir.mkdir(parents=True, exist_ok=True)
    sample_path = target_dir / f"manual_{int(time.time() * 1000)}.wav"
    try:
        sample_path.write_bytes(wav_bytes)
        train_res = train_speaker_model()
        low = (train_res or "").lower()
        if low.startswith(("failed", "training failed")) or not has_profile(canonical):
            sample_path.unlink(missing_ok=True)
            if created_dir:
                try:
                    target_dir.rmdir()
                except OSError:
                    pass
            return False, f"Could not add voice sample: {train_res}"
        return True, f"Added voice sample ({secs:.1f}s voiced) for {canonical}. {train_res}"
    except Exception as e:
        sample_path.unlink(missing_ok=True)
        if created_dir:
            try:
                target_dir.rmdir()
            except OSError:
                pass
        return False, f"Error adding voice sample: {e}"


def _has_voice_samples() -> bool:
    _recover_interrupted_swap(VOICES_DIR)
    if not VOICES_DIR.exists():
        return False
    for entry in VOICES_DIR.iterdir():
        if not entry.is_dir() or entry.name.startswith(".") or entry.name == "debug_faces":
            continue
        if any(entry.glob("*.wav")):
            return True
    return False


def _trigger_background_retrain(reason: str) -> None:
    global _retrain_in_progress
    with _model_lock:
        if _retrain_in_progress:
            return
        _retrain_in_progress = True

    def _worker():
        global _retrain_in_progress
        try:
            print(f"[speaker_id] Background retrain started ({reason}).")
            print(f"[speaker_id] {train_speaker_model()}")
        except Exception as e:
            print(f"[speaker_id] Background retrain error: {e}")
        finally:
            with _model_lock:
                _retrain_in_progress = False

    threading.Thread(target=_worker, daemon=True, name="speaker-retrain").start()


def _atomic_save_model(
    model_name: str,
    profiles: dict[str, list[np.ndarray]],
    *,
    model_sig: str | None = None,
    meta_extra: dict | None = None,
) -> None:
    """Persist speaker templates as a single atomic, pickle-free `.npz` archive."""
    MODEL_PATH.parent.mkdir(parents=True, exist_ok=True)
    arrays: dict[str, np.ndarray] = {}
    speakers_meta = []
    emb_dim: int | None = None
    for idx, (name, vecs) in enumerate(sorted(profiles.items())):
        mat = np.stack([np.asarray(v, dtype=np.float32).ravel() for v in vecs], axis=0)
        key = f"spk_{idx}"
        arrays[key] = mat
        if emb_dim is None:
            emb_dim = int(mat.shape[1])
        speakers_meta.append({
            "name": name,
            "key": key,
            "count": int(mat.shape[0]),
            "dim": int(mat.shape[1]),
        })

    meta: dict[str, Any] = {
        "feature_version": FEATURE_VERSION,
        "backend": BACKEND_NAME,
        "model_name": model_name,
        "model_sig": model_sig,
        "embedding_dim": emb_dim,
        "speakers": speakers_meta,
    }
    if meta_extra:
        meta.update(meta_extra)
    arrays["__meta__"] = np.frombuffer(json.dumps(meta).encode("utf-8"), dtype=np.uint8)

    fd, tmp_name = tempfile.mkstemp(prefix=".speaker_embeddings_", suffix=".npz.tmp", dir=str(MODEL_PATH.parent))
    tmp_path = pathlib.Path(tmp_name)
    try:
        # Pass the open binary file handle directly so numpy does not append ".npz".
        with os.fdopen(fd, "wb") as f:
            np.savez(f, **arrays)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, MODEL_PATH)
        try:
            dir_fd = os.open(MODEL_PATH.parent, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except Exception:
            pass
        raise


def _read_gallery_archive(path: pathlib.Path) -> tuple[dict[str, Any], dict[str, list[np.ndarray]]]:
    """Read raw `(meta, profiles)` from a pickle-free `.npz` archive."""
    with np.load(path, allow_pickle=False) as archive:
        if "__meta__" not in archive:
            raise ValueError("missing __meta__ entry")
        meta = json.loads(archive["__meta__"].tobytes().decode("utf-8"))
        loaded: dict[str, list[np.ndarray]] = {}
        expected_dim: int | None = meta.get("embedding_dim")
        for entry in meta.get("speakers") or []:
            name = str(entry.get("name") or "").strip()
            key = str(entry.get("key") or "")
            if not name or key not in archive:
                continue
            mat = np.asarray(archive[key], dtype=np.float32)
            if mat.ndim == 1:
                mat = mat[np.newaxis, :]
            if mat.ndim != 2 or mat.shape[0] == 0:
                continue
            clean = []
            for row in mat:
                vec = _l2_normalize(row)
                if vec is None:
                    continue
                if expected_dim is None:
                    expected_dim = vec.size
                if vec.size == expected_dim:
                    clean.append(vec)
            if clean:
                loaded[name] = clean
    return meta, loaded


def _clear_gallery_locked(legacy_pkl: pathlib.Path) -> None:
    global _speaker_models, _loaded_model_name, _loaded_model_sig, _failed_model_sig
    with _model_lock:
        _speaker_models = {}
        _loaded_model_name = None
        _loaded_model_sig = None
        _failed_model_sig = None
        for stale in (MODEL_PATH, legacy_pkl):
            try:
                stale.unlink(missing_ok=True)
            except Exception as e:
                print(f"[speaker_id] Could not remove {stale.name}: {e}")
        _forget_confident()


def _prune_existing_gallery(remaining_lows: set[str], legacy_pkl: pathlib.Path) -> int:
    """When retraining cannot embed (e.g. offline), still remove purged speakers from RAM & disk."""
    global _speaker_models, _loaded_model_name, _loaded_model_sig, _failed_model_sig
    with _model_lock:
        existing = {k: list(v) for k, v in _speaker_models.items()}
        saved_model = _loaded_model_name or active_model_name()
        saved_sig = _loaded_model_sig

    if not existing and MODEL_PATH.exists():
        try:
            meta, disk_profiles = _read_gallery_archive(MODEL_PATH)
            existing = disk_profiles
            saved_model = str(meta.get("model_name") or saved_model)
            saved_sig = meta.get("model_sig")
        except Exception:
            existing = {}

    if not existing:
        return 0

    pruned = {k: v for k, v in existing.items() if k.lower() in remaining_lows}
    removed = [k for k in existing.keys() if k.lower() not in remaining_lows]
    if not removed:
        return 0

    for name in removed:
        forget_speaker(name)

    if not pruned:
        _clear_gallery_locked(legacy_pkl)
    else:
        try:
            _atomic_save_model(saved_model, pruned, model_sig=saved_sig)
        except Exception as e:
            print(f"[speaker_id] Could not persist pruned voice gallery ({e}) — removing stale archive.")
            try:
                MODEL_PATH.unlink(missing_ok=True)
            except Exception:
                pass
        with _model_lock:
            _speaker_models = pruned
            _loaded_model_name = saved_model
            _loaded_model_sig = saved_sig
            _failed_model_sig = None
    return len(removed)


def load_model(allow_background_retrain: bool = True) -> bool:
    """Load the neural speaker template gallery from disk. Returns True on success.

    A missing (first-boot migration from v3 pickle), stale, model-mismatched,
    fingerprint-mismatched, or unreadable archive triggers a non-blocking
    background rebuild from stored WAVs.
    """
    global _speaker_models, _loaded_model_name, _loaded_model_sig
    global _retrain_attempted_for, _failed_model_sig

    with _model_lock:
        want_model = active_model_name()
        cur_path = _resolve_model_path(want_model, allow_download=False)
        cur_sig = _file_content_sig(cur_path) if cur_path is not None else None
        retrain_key = f"{want_model}|{cur_sig or ''}"

        if not MODEL_PATH.exists():
            _speaker_models = {}
            _loaded_model_name = None
            _loaded_model_sig = None
            _failed_model_sig = None
            if allow_background_retrain and _retrain_attempted_for != retrain_key and _has_voice_samples():
                _retrain_attempted_for = retrain_key
                _trigger_background_retrain(f"initial neural gallery build ({want_model})")
            return False

        try:
            st = MODEL_PATH.stat()
            file_sig = (st.st_mtime_ns, st.st_size, retrain_key)
        except OSError:
            file_sig = None
        if file_sig is not None and file_sig == _failed_model_sig:
            return False

        try:
            meta, loaded = _read_gallery_archive(MODEL_PATH)
        except Exception as e:
            print(f"[speaker_id] Failed to load speaker model: {e}")
            _speaker_models = {}
            _loaded_model_name = None
            _loaded_model_sig = None
            _failed_model_sig = file_sig
            if allow_background_retrain and _retrain_attempted_for != retrain_key and _has_voice_samples():
                _retrain_attempted_for = retrain_key
                _trigger_background_retrain("corrupt model file")
            return False

        version = meta.get("feature_version")
        saved_model = meta.get("model_name")
        saved_sig = meta.get("model_sig")
        sig_mismatch = bool(cur_sig and saved_sig and saved_sig != cur_sig)
        if version != FEATURE_VERSION or saved_model != want_model or sig_mismatch:
            _speaker_models = {}
            _loaded_model_name = None
            _loaded_model_sig = None
            _failed_model_sig = file_sig
            if allow_background_retrain and _retrain_attempted_for != retrain_key and _has_voice_samples():
                _retrain_attempted_for = retrain_key
                _trigger_background_retrain(
                    f"model mismatch (v{version}/{saved_model} -> v{FEATURE_VERSION}/{want_model})"
                )
            return False

        _speaker_models = loaded
        _loaded_model_name = want_model if loaded else None
        _loaded_model_sig = saved_sig if loaded else None
        _failed_model_sig = None
        if loaded:
            counts = ", ".join(f"{k}:{len(v)}" for k, v in loaded.items())
            print(
                f"[speaker_id] Loaded neural voice gallery ({want_model}) with "
                f"{len(loaded)} profile(s) [{counts}] "
                f"(cos thr {float(config.SPEAKER_COSINE_THRESHOLD):.2f})."
            )
            return True
        return False


def train_speaker_model() -> str:
    """Embed all enrolled WAVs in VOICES_DIR into a multi-template neural `.npz` gallery.

    Serialized by `_train_lock` so a boot-time background migration cannot race a
    purge or fresh enrollment and resurrect deleted profiles. If 0 speakers remain,
    clears RAM caches, deletes `.npz` (and any legacy `.pkl`), and forgets carry-over.
    """
    with _train_lock:
        return _train_speaker_model_locked()


def _train_speaker_model_locked() -> str:
    global _speaker_models, _loaded_model_name, _loaded_model_sig, _failed_model_sig
    if not VOICES_DIR.exists():
        VOICES_DIR.mkdir(parents=True, exist_ok=True)
    _recover_interrupted_swap(VOICES_DIR)

    legacy_pkl = VOICES_DIR / "speaker_model.pkl"
    model_name = active_model_name()

    # Step 1: Discover all speakers with WAV files on disk first (needs no ONNX model).
    wav_files_by_speaker: dict[str, list[pathlib.Path]] = {}
    canonical_by_low: dict[str, str] = {}
    for entry in sorted(VOICES_DIR.iterdir(), key=lambda p: p.name.lower()):
        if not entry.is_dir() or entry.name.startswith(".") or entry.name == "debug_faces":
            continue
        wavs = sorted(entry.glob("*.wav"))
        if not wavs:
            continue
        canonical = config.canonical_identity_name(entry.name, search_dirs=[VOICES_DIR]) or entry.name
        canonical = canonical_by_low.setdefault(canonical.lower(), canonical)
        wav_files_by_speaker.setdefault(canonical, []).extend(wavs)

    if not wav_files_by_speaker:
        _clear_gallery_locked(legacy_pkl)
        return "No speaker voice samples remain. Biometric voice store cleared."

    remaining_lows = {k.lower() for k in wav_files_by_speaker.keys()}

    # Step 2: Resolve ONNX session ONCE up front (prevents per-window retry storms).
    session_info = _get_session(model_name, allow_download=True)
    if session_info is None:
        pruned_n = _prune_existing_gallery(remaining_lows, legacy_pkl)
        extra = f" (pruned {pruned_n} deleted profile(s))" if pruned_n else ""
        return f"Training failed: neural speaker model '{model_name}' unavailable{extra}."

    model_sig = session_info[5]
    per_speaker_wavs: dict[str, list[list[np.ndarray]]] = {}

    for canonical, wavs in wav_files_by_speaker.items():
        wav_groups = per_speaker_wavs.setdefault(canonical, [])
        for wav_path in wavs:
            _beat_watchdog_if_main()
            try:
                voiced_pcm, secs = _extract_voiced_pcm(wav_path)
                if secs < _MIN_VOICED_SECS:
                    print(f"[speaker_id] Skipping {canonical}/{wav_path.name}: too little voiced speech ({secs:.2f}s).")
                    continue
                embs = []
                for win in _segment_voiced_windows(voiced_pcm):
                    emb = _embed_pcm(win, model_name=model_name, allow_download=False, session_info=session_info)
                    if emb is not None:
                        embs.append(emb)
                if embs:
                    wav_groups.append(embs)
            except Exception as e:
                print(f"[speaker_id] Error reading {wav_path.name}: {e}")

    per_speaker_wavs = {k: v for k, v in per_speaker_wavs.items() if v}

    if not per_speaker_wavs:
        # WAV files exist on disk, but every one failed to slice/embed — do not
        # silently treat I/O or model failures as a full purge; still prune any
        # genuinely deleted speakers from the cached gallery.
        pruned_n = _prune_existing_gallery(remaining_lows, legacy_pkl)
        extra = f" (pruned {pruned_n} deleted profile(s))" if pruned_n else ""
        return f"Training failed: no usable speech embeddings produced for '{model_name}'{extra}."

    profiles: dict[str, list[np.ndarray]] = {}
    loo_scores: list[float] = []
    for name, wav_groups in per_speaker_wavs.items():
        all_embs = [e for grp in wav_groups for e in grp]
        if len(all_embs) > _MAX_TEMPLATES_PER_SPEAKER:
            idxs = np.linspace(0, len(all_embs) - 1, _MAX_TEMPLATES_PER_SPEAKER, dtype=int)
            picked = [all_embs[int(i)] for i in idxs]
        else:
            picked = all_embs
        profiles[name] = picked
        print(
            f"[speaker_id] Enrolled '{name}' ({model_name}): "
            f"{len(picked)} template(s) from {len(wav_groups)} recording(s)."
        )
        if len(wav_groups) >= 2:
            for i, held in enumerate(wav_groups):
                rest = [e for j, grp in enumerate(wav_groups) if j != i for e in grp]
                if not rest:
                    continue
                for probe in held:
                    loo_scores.append(_score_profile(rest, probe))

    diag: dict[str, Any] = {}
    if loo_scores:
        diag["loo_min"] = round(float(min(loo_scores)), 4)
        diag["loo_median"] = round(float(np.median(loo_scores)), 4)
        diag["loo_count"] = len(loo_scores)
        print(
            f"[speaker_id] LOO genuine cosine ({model_name}): "
            f"min={diag['loo_min']:.3f} med={diag['loo_median']:.3f} "
            f"(n={diag['loo_count']}, thr={float(config.SPEAKER_COSINE_THRESHOLD):.2f})."
        )

    try:
        _atomic_save_model(
            model_name,
            profiles,
            model_sig=model_sig,
            meta_extra={"diagnostics": diag} if diag else None,
        )
        try:
            legacy_pkl.unlink(missing_ok=True)
        except Exception:
            pass
        with _model_lock:
            _speaker_models = profiles
            _loaded_model_name = model_name
            _loaded_model_sig = model_sig
            _failed_model_sig = None
        return f"Successfully trained neural voice biometrics ({model_name}) with profiles: {list(profiles.keys())}"
    except Exception as e:
        # Even if writing the archive fails (e.g. full/read-only SD card), never leave
        # a purged speaker alive in RAM or in a stale archive on disk.
        try:
            MODEL_PATH.unlink(missing_ok=True)
        except Exception:
            pass
        with _model_lock:
            _speaker_models = profiles
            _loaded_model_name = model_name
            _loaded_model_sig = model_sig
            _failed_model_sig = None
        return f"Training failed: could not save voice model: {e}"


def identify_speaker_result(
    wav_bytes: bytes,
    *,
    update_continuity: bool = True,
    wake_wav: bytes | None = None,
) -> SpeakerResult:
    """Identify the speaker of `wav_bytes` and return a structured 3-state SpeakerResult.

    Pass `update_continuity=False` for benchmarks or remote/web audio uploads so
    they never mutate the local microphone's continuity state.
    Pass `wake_wav` ONLY from a clean idle wake trigger (never barge-in or web);
    wake audio is embedded separately, requires speaker agreement
    (`cos(wake, cmd) >= 0.40`), never merges low-scoring guest commands, and
    never overrides a decisive command reject.
    """
    want_model = active_model_name()
    with _model_lock:
        has_models = bool(_speaker_models)
        model_stale = _loaded_model_name is not None and _loaded_model_name != want_model
    if (not has_models or model_stale) and not load_model():
        # Recover after an earlier failed boot/migration download once backoff expires.
        if _resolve_model_path(want_model, allow_download=False) is None and _has_voice_samples():
            _trigger_background_model_fetch(want_model)
        return SpeakerResult("abstain", None, None, 0.0, "no_models")

    with _model_lock:
        if update_continuity and not _last_confident_loaded:
            _load_last_confident()
        models_snap = {k: list(v) for k, v in _speaker_models.items()}
        loaded_sig = _loaded_model_sig

    if not models_snap:
        return SpeakerResult("abstain", None, None, 0.0, "no_models")

    thr = float(getattr(config, "SPEAKER_COSINE_THRESHOLD", 0.45))
    band = float(getattr(config, "SPEAKER_AMBIGUITY_BAND", 0.10))
    min_margin = float(getattr(config, "SPEAKER_ID_MARGIN", 0.06))

    def _abstain(
        reason: str,
        score: float | None,
        secs: float,
        *,
        lean_name: str | None = None,
    ) -> SpeakerResult:
        if update_continuity:
            with _model_lock:
                lc = _last_confident
            if lc and time.time() - lc[1] < _CONTINUITY_SECS:
                print(f"[speaker_id] {reason} ({secs:.2f}s) — keeping recent speaker '{lc[0]}'")
                return SpeakerResult(
                    "abstain", lc[0], score, secs, reason,
                    carried=True, lean_name=lean_name, carried_at=lc[1],
                )
        print(f"[speaker_id] {reason} ({secs:.2f}s) — abstain (unknown)")
        return SpeakerResult("abstain", None, score, secs, reason, carried=False, lean_name=lean_name)

    def _handle_model_mismatch(secs: float) -> SpeakerResult:
        global _retrain_attempted_for
        cur_path = _resolve_model_path(want_model, allow_download=False)
        cur_sig = _file_content_sig(cur_path) if cur_path is not None else None
        retrain_key = f"{want_model}|{cur_sig or ''}|dim"
        with _model_lock:
            if _retrain_attempted_for != retrain_key and _has_voice_samples():
                _retrain_attempted_for = retrain_key
                _trigger_background_retrain(f"embedding dimension mismatch ({want_model})")
        return _abstain("model_mismatch", None, secs)

    try:
        # Detect a runtime weights swap even when the new model has the same embedding dim.
        if loaded_sig:
            cur_path = _resolve_model_path(want_model, allow_download=False)
            cur_sig = _file_content_sig(cur_path) if cur_path is not None else None
            if cur_sig and cur_sig != loaded_sig:
                return _handle_model_mismatch(0.0)

        cmd_pcm, cmd_secs = _extract_voiced_pcm(wav_bytes)
        cmd_emb: np.ndarray | None = None
        best_name: str | None = None
        best_score: float | None = None
        margin: float | None = None

        if cmd_secs >= _MIN_VOICED_SECS:
            cmd_emb = _embed_pcm(cmd_pcm, model_name=want_model, allow_download=False)
            if cmd_emb is None:
                if _resolve_model_path(want_model, allow_download=False) is None:
                    _trigger_background_model_fetch(want_model)
                return _abstain("model_unavailable", None, cmd_secs)
            best_name, best_score, margin, comparable = _score_embedding(cmd_emb, models_snap)
            if not comparable:
                return _handle_model_mismatch(cmd_secs)

            short = cmd_secs < _DEPENDABLE_VOICED_SECS
            margin_str = f" margin={margin:.3f}" if margin is not None else ""
            print(
                f"[speaker_id] Score: best='{best_name}' cos={best_score:.3f} "
                f"thr={thr:.3f}{margin_str} voiced={cmd_secs:.2f}s{' [short]' if short else ''}"
            )
            if best_name is not None and best_score >= thr and (margin is None or margin >= min_margin):
                if update_continuity:
                    _remember_confident(best_name, background=True)
                print(f"[speaker_id] Accepted speaker: {best_name} (cos={best_score:.3f})")
                return SpeakerResult("accept", best_name, best_score, cmd_secs, "neural_accept")
            if not short and best_score < thr - band:
                # Decisive non-match on >=1.5 s of command speech: never let wake audio override it.
                if update_continuity:
                    _forget_confident()
                print(
                    f"[speaker_id] Rejected speaker: best='{best_name}' "
                    f"cos={best_score:.3f} < {thr - band:.3f} ({cmd_secs:.2f}s)"
                )
                return SpeakerResult("reject", None, best_score, cmd_secs, "neural_reject")

        # Safe wake-phrase assist for too-short, borderline, or low-margin commands.
        # Never runs for a low-scoring command (< thr - band) so a guest's short
        # command after an owner's wake word cannot be boosted into an owner accept.
        allow_wake_fusion = (
            cmd_secs < _MIN_VOICED_SECS
            or (best_score is not None and best_score >= thr - band)
        )
        if wake_wav and allow_wake_fusion:
            wake_pcm, wake_secs = _extract_voiced_pcm(wake_wav)
            if wake_secs >= _MIN_WAKE_ASSIST_SECS:
                wake_emb = _embed_pcm(wake_pcm, model_name=want_model, allow_download=False)
                if wake_emb is not None:
                    if cmd_secs >= _MIN_CMD_AGREEMENT_SECS:
                        if cmd_emb is None:
                            cmd_emb = _embed_pcm(cmd_pcm, model_name=want_model, allow_download=False)
                        if cmd_emb is not None and cmd_emb.shape == wake_emb.shape:
                            agree = float(np.dot(wake_emb, cmd_emb))
                            if agree >= _WAKE_AGREEMENT_THRESHOLD:
                                combined_pcm = np.concatenate([wake_pcm, cmd_pcm])
                                combined_secs = wake_secs + cmd_secs
                                combined_emb = _embed_pcm(combined_pcm, model_name=want_model, allow_download=False)
                                if combined_emb is not None:
                                    c_name, c_score, c_margin, c_comp = _score_embedding(combined_emb, models_snap)
                                    if not c_comp:
                                        return _handle_model_mismatch(combined_secs)
                                    same_winner = (best_name is None) or (c_name == best_name)
                                    if (
                                        c_name is not None
                                        and same_winner
                                        and c_score >= thr
                                        and (c_margin is None or c_margin >= min_margin)
                                    ):
                                        if update_continuity:
                                            _remember_confident(c_name, background=True)
                                        print(
                                            f"[speaker_id] Accepted speaker via wake assist: {c_name} "
                                            f"(cos={c_score:.3f}, agree={agree:.3f}, voiced={combined_secs:.2f}s)"
                                        )
                                        return SpeakerResult(
                                            "accept",
                                            c_name,
                                            c_score,
                                            combined_secs,
                                            "neural_accept_wake_fused",
                                        )
                            else:
                                print(
                                    f"[speaker_id] Wake assist skipped: speaker mismatch "
                                    f"(agree={agree:.3f} < {_WAKE_AGREEMENT_THRESHOLD:.2f})"
                                )
                    elif wake_secs >= _MIN_VOICED_SECS:
                        # Ultra-short single-word command (<0.35 s): allow wake tail alone only
                        # when the wake utterance itself exceeds a stricter threshold, and do NOT
                        # refresh long-term continuity solely from the wake word.
                        w_name, w_score, w_margin, w_comp = _score_embedding(wake_emb, models_snap)
                        if not w_comp:
                            return _handle_model_mismatch(wake_secs)
                        if (
                            w_name is not None
                            and w_score >= thr + _WAKE_ONLY_BONUS
                            and (w_margin is None or w_margin >= min_margin)
                        ):
                            print(
                                f"[speaker_id] Accepted speaker from wake tail: {w_name} "
                                f"(cos={w_score:.3f}, wake={wake_secs:.2f}s, cmd={cmd_secs:.2f}s)"
                            )
                            return SpeakerResult(
                                "accept",
                                w_name,
                                w_score,
                                wake_secs,
                                "neural_accept_wake_only",
                            )

        if cmd_secs < _MIN_VOICED_SECS:
            return _abstain("too_short", None, cmd_secs)
        if best_score is not None and best_score >= thr and margin is not None and margin < min_margin:
            return _abstain("low_margin", best_score, cmd_secs)
        if best_score is not None and best_score >= thr - band:
            clean_lean = best_name if (best_name is not None and (margin is None or margin >= min_margin)) else None
            return _abstain("borderline", best_score, cmd_secs, lean_name=clean_lean)
        return _abstain("short_low_score", best_score, cmd_secs)
    except Exception as e:
        print(f"[speaker_id] Speaker identification error: {e}")
        return SpeakerResult("abstain", None, None, 0.0, f"error:{type(e).__name__}")


def identify_speaker(
    wav_bytes: bytes,
    *,
    update_continuity: bool = True,
    wake_wav: bytes | None = None,
) -> str | None:
    """Backward-compatible wrapper returning identified (or carried) name, or None."""
    return identify_speaker_result(
        wav_bytes,
        update_continuity=update_continuity,
        wake_wav=wake_wav,
    ).name


def _enrollment_questions() -> list[str]:
    if config.get_personality_key() == "jax":
        return [
            "First question! Tell me your name and what you like to do for fun.",
            "Second question! Tell me about your favorite place to relax or hang out.",
            "Third question! What did you do today from when you woke up?",
            "Fourth question! Tell me about your favorite food, game, or hobby.",
            "Fifth question! Who else hangs out around here that I should know about?",
            "Last question! Just chat with me naturally for a few seconds about anything you like!",
        ]
    return [
        "First inquiry for the archives of Mars: state thy name and thy primary function or profession in this sector.",
        "Second inquiry: which machine spirit or device in thy possession requires the most frequent maintenance?",
        "Third inquiry: describe the place where thou dwellest, and what lies beyond its windows.",
        "Fourth inquiry: recount what thou didst this day, from the moment thou awoke.",
        "Fifth inquiry: name the campaigns, hobbies, or projects that have most occupied thy cogitations of late.",
        "Final inquiry: speak freely for a few seconds on any matter thou wishest the archives to remember.",
    ]


VOICE_ENROLLMENT_PROMPT_COUNT = 6


def register_voice(name: str) -> str:
    """Record six voice samples into a staging dir, validate speech via VAD, swap atomically & train."""
    from core import audio, sfx, tts

    name = config.canonical_identity_name(name)
    if not name:
        return "Invalid name for voice registration: letters, digits, spaces, hyphens and apostrophes only."

    config.COGITATION_SUSPENDED = True
    staging_dir: pathlib.Path | None = None
    target_dir: pathlib.Path | None = None
    backup_dir: pathlib.Path | None = None
    swapped = False
    usable_samples = 0

    try:
        VOICES_DIR.mkdir(parents=True, exist_ok=True)
        target_dir = VOICES_DIR / name
        staging_dir = pathlib.Path(tempfile.mkdtemp(prefix=f".staging_{name}_", dir=str(VOICES_DIR)))
        print(f"[speaker_id] Starting voice registration for {name}")
        questions = _enrollment_questions()
        _vad = vad.load() if config.VAD_ENABLED else None

        for i, q in enumerate(questions):
            _beat_watchdog_if_main()
            try:
                prompt_wav = tts.synthesize(q)
                audio.play_wav_bytes(prompt_wav, output_device=config.VOICE_OUTPUT_DEVICE)
            except Exception as e:
                print(f"[speaker_id] TTS prompt error: {e}")

            time.sleep(0.3)
            # Play blocking so the wake chime never bleeds into the enrollment recording.
            sfx.play_blocking("wake_ping", config.VOICE_OUTPUT_DEVICE)
            time.sleep(0.15)

            try:
                pcm, rate = audio.record(
                    12.0,
                    device_index=config.MIC_DEVICE_INDEX,
                    silence_threshold=config.SILENCE_THRESHOLD,
                    silence_duration=2.0,
                    vad=_vad,
                    vad_threshold=config.VAD_THRESHOLD,
                    vad_end_silence=max(config.VAD_END_SILENCE, 1.5),
                )
                wav_bytes = audio.pcm_to_wav_bytes(pcm, rate) if pcm else b""
                _, secs = _extract_voiced_pcm(wav_bytes) if wav_bytes else (np.zeros(0, dtype=np.float32), 0.0)
                if secs >= _MIN_VOICED_SECS:
                    wav_path = staging_dir / f"sample_{i}_{int(time.time())}.wav"
                    wav_path.write_bytes(wav_bytes)
                    usable_samples += 1
                    print(f"[speaker_id] Saved sample {i + 1}/{len(questions)} ({secs:.1f}s voiced)")
                else:
                    print(f"[speaker_id] Sample {i + 1}/{len(questions)} had too little speech ({secs:.1f}s) — skipping.")
            except Exception as e:
                shutil.rmtree(staging_dir, ignore_errors=True)
                return f"Voice registration failed during recording of sample {i + 1}: {e}. Existing profile was preserved."

            time.sleep(0.6)

        if usable_samples < 3:
            shutil.rmtree(staging_dir, ignore_errors=True)
            return (
                f"Voice registration failed: only {usable_samples}/{len(questions)} samples contained enough speech. "
                "Existing profile was preserved."
            )

        # Atomic directory swap with rollback safety — keep backup until training succeeds
        # so a failed enrollment/re-enrollment leaves existing archives genuinely intact.
        if target_dir.exists():
            backup_dir = VOICES_DIR / f".backup_{name}_{int(time.time())}"
            target_dir.rename(backup_dir)
        staging_dir.rename(target_dir)
        staging_dir = None
        swapped = True

        sfx.play_blocking("wake_ping", config.VOICE_OUTPUT_DEVICE)
        train_result = train_speaker_model()
        if train_result.lower().startswith(("failed", "training failed")):
            try:
                if target_dir.exists():
                    shutil.rmtree(target_dir, ignore_errors=True)
                if backup_dir and backup_dir.exists() and not target_dir.exists():
                    backup_dir.rename(target_dir)
            except Exception as rb_err:
                print(f"[speaker_id] Rollback error after failed voice training: {rb_err}")
            swapped = False
            # Resync RAM cache to the speakers actually on disk after rollback.
            disk_lows = {
                d.name.lower()
                for d in VOICES_DIR.iterdir()
                if d.is_dir() and not d.name.startswith(".") and any(d.glob("*.wav"))
            }
            _prune_existing_gallery(disk_lows, VOICES_DIR / "speaker_model.pkl")
            return (
                f"Voice registration failed after capturing {usable_samples} samples for {name}: "
                f"{train_result} Existing profile was preserved."
            )
        swapped = False
        if backup_dir and backup_dir.exists():
            shutil.rmtree(backup_dir, ignore_errors=True)
        try:
            from core import db
            db.upsert_identity(name)
        except Exception:
            pass
        return f"Voice registration complete for {name} ({usable_samples} samples). {train_result}"
    except Exception as e:
        if swapped and target_dir is not None:
            try:
                if target_dir.exists():
                    shutil.rmtree(target_dir, ignore_errors=True)
                if backup_dir and backup_dir.exists() and not target_dir.exists():
                    backup_dir.rename(target_dir)
            except Exception:
                pass
        elif backup_dir and backup_dir.exists() and target_dir is not None and not target_dir.exists():
            try:
                backup_dir.rename(target_dir)
            except Exception:
                pass
        if staging_dir is not None:
            shutil.rmtree(staging_dir, ignore_errors=True)
        return f"Voice registration failed: {e}"
    finally:
        config.COGITATION_SUSPENDED = False


# Load cached gallery on import (never blocks boot with synchronous embedding/download;
# skip background retrain under pytest so test imports never touch live user data).
_ALLOW_IMPORT_RETRAIN = (
    "pytest" not in sys.modules
    and not os.getenv("PYTEST_CURRENT_TEST")
    and os.getenv("OMEGA7_NO_IMPORT_RETRAIN", "").strip() != "1"
)
load_model(allow_background_retrain=_ALLOW_IMPORT_RETRAIN)
