"""
Speaker identification module.

Currently backed by MFCC + GMM-UBM (Phase 0b hardened: thread-safe, 3-state
accept/reject/abstain verdicts, atomic persistence, clean last-profile purge,
non-destructive stage-then-swap enrollment, and background migration). Phase 1
replaces the GMM-UBM core with neural ONNX speaker embeddings behind the same
SpeakerResult API.
"""

from __future__ import annotations

from dataclasses import dataclass
import io
import json
import os
import pathlib
import pickle
import shutil
import tempfile
import threading
import time
import numpy as np
from scipy.fftpack import dct
import scipy.io.wavfile as wavfile
from sklearn.mixture import GaussianMixture

from core import config

BACKEND_NAME = "gmm_ubm"

# Directory setup
VOICES_DIR = pathlib.Path(config.data_path("voices"))
MODEL_PATH = VOICES_DIR / "speaker_model.pkl"

# Bump whenever extract_mfcc's output changes: a model trained on other features is
# meaningless, so load_model() retrains from the stored recordings instead.
#   1 (unversioned): native-rate framing, frames cropped to 512 samples at 48 kHz
#   2: resampled to 16 kHz, stride-trick framing, continuous mel filters
#   3: + background model (UBM) and a calibrated likelihood-ratio threshold
FEATURE_VERSION = 3
FEATURE_RATE = 16000  # 25 ms = 400 samples, fits the 512-point FFT

REPO_DIR = pathlib.Path(__file__).resolve().parent.parent

# Thread safety across main turn thread, background migration, and web audio thread.
_model_lock = threading.RLock()
_train_lock = threading.Lock()
_retrain_in_progress = False

# Active GMM profiles, plus the universal background model (UBM) they are scored
# against.
_speaker_models: dict[str, GaussianMixture] = {}
_ubm: GaussianMixture | None = None
_llr_threshold = 0.0
_retrain_attempted = False

# Decision tuning. LLRs are per-frame averages of log p(speaker) - log p(background).
_MIN_SPEECH_FRAMES = 50        # 0.5 s of voiced frames needed to judge at all
_SHORT_SPEECH_FRAMES = 70      # under this, a rejection is too noisy to act on
_AMBIGUITY_BAND = 0.25         # below threshold but within this band = "not sure"
_CONTINUITY_SECS = 600.0       # a confident ID carries over unsure turns for 10 minutes
_CHANNEL_MISMATCH_MARGIN = 0.40
_MIN_LLR_THRESHOLD = 0.35      # never relax so far that the model accepts anything
_last_confident: tuple[str, float] | None = None

_LAST_SPEAKER_PATH = pathlib.Path(config.data_path("last_speaker.json"))
_last_confident_loaded = False

_fbank_cache: dict[tuple, np.ndarray] = {}


@dataclass(frozen=True)
class SpeakerResult:
    """Three-state speaker verification verdict.

    status:
      - "accept": confident match to `name`
      - "reject": decisive non-match (must NOT be overwritten by carry-forward)
      - "abstain": too short, noisy, borderline, or no models loaded (`name` may
        reflect a carried-over speaker when `update_continuity=True`)
    """

    status: str
    name: str | None
    score: float | None
    voiced_secs: float
    reason: str
    carried: bool = False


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


def _remember_confident(name: str) -> None:
    """Record a positive identification, in memory and on disk."""
    global _last_confident
    with _model_lock:
        _last_confident = (name, time.time())
        try:
            config.atomic_write(
                _LAST_SPEAKER_PATH,
                json.dumps({"name": name, "at": _last_confident[1]}),
            )
        except Exception as e:
            print(f"[speaker_id] Could not save the last speaker: {e}")


def _forget_confident() -> None:
    """Drop the carried-over speaker; a different voice is on the mic."""
    global _last_confident
    with _model_lock:
        _last_confident = None
        try:
            _LAST_SPEAKER_PATH.unlink(missing_ok=True)
        except Exception:
            pass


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


def _has_voice_samples() -> bool:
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


def _atomic_save_model(payload: dict) -> None:
    MODEL_PATH.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".speaker_model_", suffix=".pkl.tmp", dir=str(MODEL_PATH.parent))
    tmp_path = pathlib.Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as f:
            pickle.dump(payload, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, MODEL_PATH)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except Exception:
            pass
        raise


def load_model(allow_background_retrain: bool = True) -> bool:
    """Load the trained GMM models from disk. Returns True on success.

    A stale or unreadable model triggers a background retrain from stored WAVs
    rather than blocking module import / service boot.
    """
    global _speaker_models, _ubm, _llr_threshold, _retrain_attempted
    with _model_lock:
        if not MODEL_PATH.exists():
            _speaker_models = {}
            _ubm = None
            _llr_threshold = 0.0
            return False
        try:
            with MODEL_PATH.open("rb") as f:
                saved = pickle.load(f)
        except Exception as e:
            print(f"[speaker_id] Failed to load speaker model: {e}")
            _speaker_models = {}
            _ubm = None
            _llr_threshold = 0.0
            if allow_background_retrain and not _retrain_attempted and _has_voice_samples():
                _retrain_attempted = True
                _trigger_background_retrain("corrupt model file")
            return False

        version = saved.get("feature_version") if isinstance(saved, dict) else None
        if version == FEATURE_VERSION and isinstance(saved.get("models"), dict):
            _speaker_models = saved["models"]
            _ubm = saved.get("ubm")
            _llr_threshold = float(saved.get("llr_threshold", 0.0))
            print(
                f"[speaker_id] Loaded {len(_speaker_models)} voice profile(s): "
                f"{list(_speaker_models.keys())} (LLR threshold {_llr_threshold:.2f})"
            )
            return bool(_speaker_models)

        _speaker_models = {}
        _ubm = None
        _llr_threshold = 0.0
        if allow_background_retrain and not _retrain_attempted and _has_voice_samples():
            _retrain_attempted = True
            _trigger_background_retrain(f"feature version {version or 1} -> {FEATURE_VERSION}")
        return False


def _mel_filterbank(nfilt: int, nfft: int, samplerate: int) -> np.ndarray:
    """Triangular mel filters evaluated at each FFT bin's centre frequency."""
    max_freq = min(samplerate / 2.0, 8000.0)
    mel_points = np.linspace(0.0, 2595 * np.log10(1 + max_freq / 700.0), nfilt + 2)
    hz_points = 700 * (10 ** (mel_points / 2595.0) - 1)
    bin_hz = np.fft.rfftfreq(nfft, 1.0 / samplerate)
    lower, centre, upper = hz_points[:-2, None], hz_points[1:-1, None], hz_points[2:, None]
    rising = (bin_hz - lower) / (centre - lower)
    falling = (upper - bin_hz) / (upper - centre)
    return np.maximum(0.0, np.minimum(rising, falling))


def extract_mfcc(signal: np.ndarray, samplerate: int, num_cepstrals: int = 13, return_energy: bool = False):
    """Compute MFCC features from a raw 1D audio signal (and optionally per-frame dB energy)."""
    if samplerate != FEATURE_RATE:
        from math import gcd
        from scipy.signal import resample_poly
        g = gcd(FEATURE_RATE, int(samplerate))
        signal = resample_poly(signal, FEATURE_RATE // g, int(samplerate) // g)
        samplerate = FEATURE_RATE
    signal = np.asarray(signal, dtype=np.float32)
    if signal.size == 0:
        empty = np.zeros((0, num_cepstrals))
        return (empty, np.zeros(0)) if return_energy else empty

    pre_emphasis = 0.97
    emphasized_signal = np.append(signal[0], signal[1:] - pre_emphasis * signal[:-1])

    frame_size = 0.025
    frame_stride = 0.01
    frame_length = int(round(frame_size * samplerate))
    frame_step = int(round(frame_stride * samplerate))
    signal_length = len(emphasized_signal)

    if signal_length <= frame_length:
        num_frames = 1
    else:
        num_frames = int(np.ceil(float(np.abs(signal_length - frame_length)) / frame_step))

    pad_signal_length = num_frames * frame_step + frame_length
    z = np.zeros((pad_signal_length - signal_length), dtype=np.float32)
    pad_signal = np.append(emphasized_signal, z)

    frames = np.lib.stride_tricks.sliding_window_view(pad_signal, frame_length)[::frame_step][:num_frames]
    frames = frames * np.hamming(frame_length).astype(np.float32)

    NFFT = 512
    mag_frames = np.absolute(np.fft.rfft(frames, NFFT))
    pow_frames = (1.0 / NFFT) * (mag_frames ** 2)

    nfilt = 40
    key = (nfilt, NFFT, samplerate)
    with _model_lock:
        fbank = _fbank_cache.get(key)
        if fbank is None:
            fbank = _fbank_cache[key] = _mel_filterbank(nfilt, NFFT, samplerate)

    filter_banks = np.dot(pow_frames, fbank.T)
    filter_banks = np.where(filter_banks == 0, np.finfo(float).eps, filter_banks)
    filter_banks = 20 * np.log10(filter_banks)

    mfcc = dct(filter_banks, type=2, axis=1, norm="ortho")[:, 1 : (num_cepstrals + 1)]
    mfcc -= (np.mean(mfcc, axis=0) + 1e-8)

    if return_energy:
        energy_db = 10 * np.log10(np.maximum(pow_frames.sum(axis=1), np.finfo(float).eps))
        return mfcc, energy_db
    return mfcc


def _voiced(mfcc: np.ndarray, energy_db: np.ndarray) -> np.ndarray:
    """Keep frames loud enough to be speech."""
    if len(energy_db) == 0:
        return mfcc
    floor = max(np.percentile(energy_db, 95) - 25.0, np.percentile(energy_db, 20) + 6.0)
    return mfcc[energy_db > floor]


def _read_signal(src) -> tuple[np.ndarray, int]:
    sr, data = wavfile.read(io.BytesIO(src) if isinstance(src, (bytes, bytearray)) else str(src))
    if len(data.shape) > 1:
        data = data[:, 0]
    if data.dtype == np.int16:
        data = data.astype(np.float32) / 32768.0
    return np.asarray(data, dtype=np.float32), sr


def _voiced_features(src) -> np.ndarray:
    signal, sr = _read_signal(src)
    mfcc, energy = extract_mfcc(signal, sr, return_energy=True)
    return _voiced(mfcc, energy)


def _fit_gmm(features: np.ndarray, max_components: int = 16) -> GaussianMixture:
    n_components = min(max_components, max(2, len(features) // 50))
    gmm = GaussianMixture(n_components=n_components, covariance_type="diag", max_iter=200, random_state=42)
    gmm.fit(features)
    return gmm


def _map_adapt(ubm: GaussianMixture, features: np.ndarray, relevance: float = 16.0) -> GaussianMixture:
    """Speaker model by MAP-adapting the background model's means."""
    import copy
    resp = ubm.predict_proba(features)
    n_k = resp.sum(axis=0) + 1e-10
    e_k = (resp.T @ features) / n_k[:, None]
    alpha = (n_k / (n_k + relevance))[:, None]
    adapted = copy.deepcopy(ubm)
    adapted.means_ = alpha * e_k + (1.0 - alpha) * ubm.means_
    return adapted


def _background_files() -> list[pathlib.Path]:
    import random
    rng = random.Random(42)
    corpus = sorted((REPO_DIR / "voice_training" / "wavs").glob("*.wav"))
    phrases = sorted((REPO_DIR / "models" / "phrase_cache").glob("*/*.wav"))
    effects = sorted((REPO_DIR / "sounds" / "SystemSounds").glob("*.wav")) + sorted(
        (REPO_DIR / "personalities").glob("*/sounds/*.wav")
    )
    return rng.sample(corpus, min(120, len(corpus))) + rng.sample(phrases, min(60, len(phrases))) + effects


def train_speaker_model() -> str:
    """Train a GMM per canonical speaker directory in VOICES_DIR.

    Serialized by `_train_lock` so a boot-time background retrain cannot race a
    purge or fresh enrollment and resurrect deleted profiles. If 0 speakers
    remain, clears RAM caches, deletes speaker_model.pkl, and forgets carry-over.
    """
    with _train_lock:
        return _train_speaker_model_locked()


def _train_speaker_model_locked() -> str:
    global _speaker_models, _ubm, _llr_threshold
    if not VOICES_DIR.exists():
        VOICES_DIR.mkdir(parents=True, exist_ok=True)
    _recover_interrupted_swap(VOICES_DIR)

    per_speaker: dict[str, list[np.ndarray]] = {}
    canonical_by_low: dict[str, str] = {}

    for entry in sorted(VOICES_DIR.iterdir(), key=lambda p: p.name.lower()):
        if not entry.is_dir() or entry.name.startswith(".") or entry.name == "debug_faces":
            continue
        canonical = config.canonical_identity_name(entry.name, search_dirs=[VOICES_DIR]) or entry.name
        canonical = canonical_by_low.setdefault(canonical.lower(), canonical)
        feats = per_speaker.setdefault(canonical, [])
        for wav_path in sorted(entry.glob("*.wav")):
            try:
                f = _voiced_features(wav_path)
                if len(f) > 0:
                    feats.append(f)
            except Exception as e:
                print(f"[speaker_id] Error reading {wav_path.name}: {e}")

    per_speaker = {k: v for k, v in per_speaker.items() if v}

    if not per_speaker:
        with _model_lock:
            _speaker_models = {}
            _ubm = None
            _llr_threshold = 0.0
            try:
                MODEL_PATH.unlink(missing_ok=True)
            except Exception as e:
                print(f"[speaker_id] Could not remove empty speaker model: {e}")
            _forget_confident()
        return "No speaker voice samples remain. Biometric voice store cleared."

    bg = []
    for path in _background_files():
        try:
            f = _voiced_features(path)
            if len(f) >= 20:
                bg.append(f)
        except Exception:
            continue
    ubm, held_out = None, []
    if len(bg) >= 10:
        ubm = _fit_gmm(np.vstack(bg[0::2]), max_components=32)
        held_out = bg[1::2]

    def _speaker_model(feats: list[np.ndarray]) -> GaussianMixture:
        x = np.vstack(feats)
        return _map_adapt(ubm, x) if ubm is not None else _fit_gmm(x)

    models: dict[str, GaussianMixture] = {}
    for name, feats in per_speaker.items():
        try:
            models[name] = _speaker_model(feats)
            print(f"[speaker_id] Trained voice model for {name} on {sum(len(f) for f in feats)} voiced frames.")
        except Exception as e:
            print(f"[speaker_id] Failed to train voice model for {name}: {e}")

    threshold, calib = 0.0, {}
    if ubm is not None and models:
        genuine = []
        for name, feats in per_speaker.items():
            for i in range(len(feats)):
                rest = [f for j, f in enumerate(feats) if j != i]
                if not rest or len(feats[i]) < 20:
                    continue
                try:
                    g = _speaker_model(rest)
                    genuine.append(g.score(feats[i]) - ubm.score(feats[i]))
                except Exception:
                    continue
        impostor = [
            max(m.score(f) for m in models.values()) - ubm.score(f)
            for f in held_out
            if len(f) >= _MIN_SPEECH_FRAMES
        ]
        if impostor:
            worst_impostor = float(max(impostor))
            if genuine and min(genuine) > worst_impostor:
                threshold = (min(genuine) + worst_impostor) / 2
            else:
                threshold = worst_impostor + 0.1
            threshold = max(_MIN_LLR_THRESHOLD, threshold - _CHANNEL_MISMATCH_MARGIN)
        calib = {
            "genuine": [round(float(g), 3) for g in genuine],
            "impostor_max": round(float(max(impostor)), 3) if impostor else None,
            "impostor_count": len(impostor),
            "mismatch_margin": _CHANNEL_MISMATCH_MARGIN,
        }
        print(
            f"[speaker_id] Calibration: genuine LLRs {calib['genuine']}, worst impostor "
            f"{calib['impostor_max']} over {len(impostor)} clips, "
            f"mismatch margin {_CHANNEL_MISMATCH_MARGIN:.2f} -> threshold {threshold:.2f}"
        )
        if genuine and min(genuine) < threshold:
            print(
                "[speaker_id] Some enrollment clips score below the threshold — re-register with "
                "longer answers for more reliable recognition."
            )
    else:
        print("[speaker_id] Not enough background audio for a background model — using raw scores.")

    try:
        _atomic_save_model(
            {
                "feature_version": FEATURE_VERSION,
                "models": models,
                "ubm": ubm,
                "llr_threshold": threshold,
                "calibration": calib,
            }
        )
        with _model_lock:
            _speaker_models, _ubm, _llr_threshold = models, ubm, threshold
        return f"Successfully trained voice biometrics with profiles: {list(models.keys())}"
    except Exception as e:
        return f"Failed to save voice model: {e}"


def identify_speaker_result(wav_bytes: bytes, *, update_continuity: bool = True) -> SpeakerResult:
    """Identify the speaker of `wav_bytes` and return a structured 3-state SpeakerResult.

    Pass `update_continuity=False` for benchmarks or remote/web audio uploads so
    they never mutate the local microphone's continuity state.
    """
    with _model_lock:
        has_models = bool(_speaker_models)
    if not has_models and not load_model():
        return SpeakerResult("abstain", None, None, 0.0, "no_models")

    with _model_lock:
        if update_continuity and not _last_confident_loaded:
            _load_last_confident()
        models_snap = dict(_speaker_models)
        ubm_snap = _ubm
        thr_snap = float(_llr_threshold)

    def _abstain(reason: str, score: float | None, secs: float) -> SpeakerResult:
        if update_continuity:
            with _model_lock:
                lc = _last_confident
            if lc and time.time() - lc[1] < _CONTINUITY_SECS:
                print(f"[speaker_id] {reason} ({secs:.2f}s) — keeping recent speaker '{lc[0]}'")
                return SpeakerResult("abstain", lc[0], score, secs, reason, carried=True)
        print(f"[speaker_id] {reason} ({secs:.2f}s) — abstain (unknown)")
        return SpeakerResult("abstain", None, score, secs, reason, carried=False)

    try:
        voiced = _voiced_features(wav_bytes)
        secs = len(voiced) / 100.0
        if len(voiced) < _MIN_SPEECH_FRAMES:
            return _abstain("too_short", None, secs)

        short = len(voiced) < _SHORT_SPEECH_FRAMES

        if ubm_snap is None:
            name, score = max(((n, float(g.score(voiced))) for n, g in models_snap.items()), key=lambda t: t[1])
            if score < config.SPEAKER_ID_THRESHOLD:
                if short:
                    return _abstain("short_below_raw_threshold", score, secs)
                if update_continuity:
                    _forget_confident()
                print(f"[speaker_id] Rejected speaker (raw score {score:.2f} < {config.SPEAKER_ID_THRESHOLD:.2f}, {secs:.2f}s)")
                return SpeakerResult("reject", None, score, secs, "raw_reject")
            if update_continuity:
                _remember_confident(name)
            print(f"[speaker_id] Accepted '{name}' (raw score {score:.2f}, {secs:.2f}s)")
            return SpeakerResult("accept", name, score, secs, "raw_accept")

        background = float(ubm_snap.score(voiced))
        name, llr = max(
            ((n, float(g.score(voiced)) - background) for n, g in models_snap.items()),
            key=lambda t: t[1],
        )
        print(
            f"[speaker_id] Score: best='{name}' llr={llr:.3f} thr={thr_snap:.3f} "
            f"voiced={secs:.2f}s{' [short]' if short else ''}"
        )
        if llr >= thr_snap:
            if update_continuity:
                _remember_confident(name)
            print(f"[speaker_id] Accepted speaker: {name} (llr={llr:.3f})")
            return SpeakerResult("accept", name, llr, secs, "llr_accept")
        if llr >= thr_snap - _AMBIGUITY_BAND:
            return _abstain("borderline", llr, secs)
        if short:
            return _abstain("short_low_score", llr, secs)

        if update_continuity:
            _forget_confident()
        print(f"[speaker_id] Rejected speaker: best='{name}' llr={llr:.3f} < {thr_snap - _AMBIGUITY_BAND:.3f} ({secs:.2f}s)")
        return SpeakerResult("reject", None, llr, secs, "llr_reject")
    except Exception as e:
        print(f"[speaker_id] Speaker identification error: {e}")
        return SpeakerResult("abstain", None, None, 0.0, f"error:{type(e).__name__}")


def identify_speaker(wav_bytes: bytes, *, update_continuity: bool = True) -> str | None:
    """Backward-compatible wrapper returning identified (or carried) name, or None."""
    return identify_speaker_result(wav_bytes, update_continuity=update_continuity).name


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
    """Record six voice samples into a staging dir, validate speech, swap atomically & train."""
    from core import audio, sfx, tts, vad

    name = config.canonical_identity_name(name)
    if not name:
        return "Invalid name for voice registration: letters, digits, spaces, hyphens and apostrophes only."

    config.COGITATION_SUSPENDED = True
    staging_dir: pathlib.Path | None = None
    usable_samples = 0

    try:
        VOICES_DIR.mkdir(parents=True, exist_ok=True)
        target_dir = VOICES_DIR / name
        staging_dir = pathlib.Path(tempfile.mkdtemp(prefix=f".staging_{name}_", dir=str(VOICES_DIR)))
        print(f"[speaker_id] Starting voice registration for {name}")
        questions = _enrollment_questions()
        _vad = vad.load() if config.VAD_ENABLED else None

        for i, q in enumerate(questions):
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
                wav_bytes = audio.pcm_to_wav_bytes(pcm, rate)
                voiced = _voiced_features(wav_bytes) if pcm else np.zeros((0, 13))
                secs = len(voiced) / 100.0
                if len(voiced) >= _MIN_SPEECH_FRAMES:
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

        # Atomic directory swap with rollback safety
        backup_dir = None
        if target_dir.exists():
            backup_dir = VOICES_DIR / f".backup_{name}_{int(time.time())}"
            target_dir.rename(backup_dir)
        try:
            staging_dir.rename(target_dir)
        except Exception:
            if backup_dir and backup_dir.exists() and not target_dir.exists():
                backup_dir.rename(target_dir)
            raise
        if backup_dir and backup_dir.exists():
            shutil.rmtree(backup_dir, ignore_errors=True)

        sfx.play_blocking("wake_ping", config.VOICE_OUTPUT_DEVICE)
        train_result = train_speaker_model()
        return f"Voice registration complete for {name} ({usable_samples} samples). {train_result}"
    except Exception as e:
        if staging_dir is not None:
            shutil.rmtree(staging_dir, ignore_errors=True)
        return f"Voice registration failed: {e}"
    finally:
        config.COGITATION_SUSPENDED = False


# Load cached model on import (never blocks boot with synchronous retraining)
load_model(allow_background_retrain=True)
