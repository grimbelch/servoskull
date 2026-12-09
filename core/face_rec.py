"""
Biometric face detection, 5-point alignment, and recognition module.

Uses OpenCV YuNet (face_detection_yunet_2023mar.onnx, Apache-2.0) uniformly for
face detection and 5-point landmarks, followed by single-pass 4-DoF similarity
alignment onto the canonical 112x112 ArcFace template.

Supports a pluggable embedder via config.FACE_EMBEDDER:
  - "sface" (default, Apache-2.0): bundled OpenCV SFace (128-D)
  - "edgeface_s" / "onnx": optional personal/non-commercial 112x112 RGB ArcFace
    ONNX model executed on the shared onnxruntime CPU provider.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
import pathlib
import tempfile
import threading
import time
import numpy as np
import cv2
import requests

from core import config

# Keep OpenCV from spinning all 4 Cortex-A76 cores and starving the eye display / wake word.
try:
    if hasattr(cv2, "setNumThreads"):
        cv2.setNumThreads(2)
except Exception:
    pass

_REPO_DIR = pathlib.Path(__file__).resolve().parent.parent

# Directories & model assets
FACES_DIR = pathlib.Path(config.data_path("faces"))
MODEL_PATH = FACES_DIR / "face_embeddings.npz"
_LEGACY_PKL_PATH = FACES_DIR / "face_model.pkl"
MODEL_DIR = pathlib.Path(config.data_path("models"))

_BUNDLED_SFACE_PATH = _REPO_DIR / "models" / "face_recognition_sface_2021dec.onnx"
SFACE_MODEL_PATH = _BUNDLED_SFACE_PATH if _BUNDLED_SFACE_PATH.exists() else (MODEL_DIR / "face_recognition_sface_2021dec.onnx")
# Pinned immutable commit in opencv/opencv_zoo + exact SHA-256 verification.
SFACE_MODEL_URL = "https://github.com/opencv/opencv_zoo/raw/ba91a3b91d00d76e86540d4013f944bd6b514e39/models/face_recognition_sface/face_recognition_sface_2021dec.onnx"
_SFACE_SHA256 = "0ba9fbfa01b5270c96627c4ef784da859931e02f04419c829e83484087c34e79"
_SFACE_MAX_BYTES = 50 * 1024 * 1024

_YUNET_MODEL_PATH = _REPO_DIR / "face_detection_yunet_2023mar.onnx"

# Bump whenever alignment or embedding format changes so stale pickles trigger re-embedding.
MODEL_VERSION = 2

# Canonical 5-point ArcFace reference landmarks for 112x112 alignment:
# [right_eye, left_eye, nose_tip, right_mouth, left_mouth] (image coordinates, matching YuNet).
_ARCFACE_DST_112 = np.array(
    [
        [38.2946, 51.6963],
        [73.5318, 51.5014],
        [56.0252, 71.7366],
        [41.5493, 92.3655],
        [70.7299, 92.2041],
    ],
    dtype=np.float32,
)

# Thread-safe model & gallery state (OpenCV dnn.Net.forward is NOT thread-safe).
_yunet = None
_yunet_lock = threading.Lock()

_sface_recognizer = None
_onnx_embedder = None
_onnx_embedder_path: str | None = None
_onnx_fallback_warned = False
_recognizer_lock = threading.Lock()

_embeddings_db: dict[str, list[np.ndarray]] = {}
_loaded_embedder: str | None = None
_db_lock = threading.RLock()
_train_lock = threading.Lock()
_retrain_in_progress = False
_retrain_attempted = False
_failed_model_sig: tuple[int, int, str] | None = None

FACE_COSINE_THRESHOLD = float(getattr(config, "FACE_COSINE_THRESHOLD", 0.363))
FACE_ID_MARGIN = float(getattr(config, "FACE_ID_MARGIN", 0.06))


@dataclass(frozen=True)
class FaceMatch:
    name: str | None
    score: float
    runner_up_name: str | None
    runner_up_score: float | None
    margin: float | None
    bbox: tuple[int, int, int, int]
    det_score: float
    accepted: bool
    reason: str
    embedder: str


def _resolve_sface_path() -> pathlib.Path:
    """Prefer the bundled repo SFace ONNX; fall back to USER_DATA_DIR/models."""
    if _BUNDLED_SFACE_PATH.exists():
        return _BUNDLED_SFACE_PATH
    if SFACE_MODEL_PATH.exists():
        return SFACE_MODEL_PATH
    return MODEL_DIR / "face_recognition_sface_2021dec.onnx"


def _resolve_custom_onnx_path(embedder_key: str) -> pathlib.Path | None:
    explicit = getattr(config, "FACE_EMBEDDER_MODEL_PATH", "").strip()
    if explicit:
        p = pathlib.Path(explicit).expanduser()
        return p if p.exists() else None
    if embedder_key == "edgeface_s":
        for candidate in (
            _REPO_DIR / "models" / "edgeface_s_gamma_05.onnx",
            MODEL_DIR / "edgeface_s_gamma_05.onnx",
            _REPO_DIR / "models" / "edgeface_s.onnx",
            MODEL_DIR / "edgeface_s.onnx",
        ):
            if candidate.exists():
                return candidate
    return None


def active_embedder_name() -> str:
    """Return the active embedder backend key ('sface' or configured ONNX model)."""
    requested = (getattr(config, "FACE_EMBEDDER", "sface") or "sface").strip().lower()
    if requested in ("", "sface"):
        return "sface"
    path = _resolve_custom_onnx_path(requested)
    if path is not None:
        return requested
    return "sface"


def ensure_model_exists() -> pathlib.Path:
    """Return a readable SFace ONNX path, downloading atomically with SHA-256 & size cap only if missing."""
    target = _resolve_sface_path()
    if target.exists():
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    print(f"[face_rec] Downloading SFace face recognition model from {SFACE_MODEL_URL}...")
    fd, tmp_name = tempfile.mkstemp(prefix=".sface_", suffix=".onnx.tmp", dir=str(target.parent))
    tmp_path = pathlib.Path(tmp_name)
    try:
        os.close(fd)
        response = requests.get(SFACE_MODEL_URL, stream=True, timeout=30)
        response.raise_for_status()
        hasher = hashlib.sha256()
        total = 0
        with tmp_path.open("wb") as f:
            for chunk in response.iter_content(chunk_size=65536):
                if not chunk:
                    continue
                total += len(chunk)
                if total > _SFACE_MAX_BYTES:
                    raise ValueError(f"SFace model download exceeded {_SFACE_MAX_BYTES} byte safety cap")
                hasher.update(chunk)
                f.write(chunk)
            f.flush()
            os.fsync(f.fileno())
        digest = hasher.hexdigest().lower()
        if digest != _SFACE_SHA256:
            raise ValueError(f"SFace SHA-256 mismatch: expected {_SFACE_SHA256}, got {digest}")
        os.replace(tmp_path, target)
        print(f"[face_rec] SFace model downloaded & verified to {target}.")
        return target
    except Exception as e:
        print(f"[face_rec] Failed to download SFace model: {e}")
        try:
            tmp_path.unlink(missing_ok=True)
        except Exception:
            pass
        raise


def _get_sface_recognizer():
    """Lazily load and cache the OpenCV SFace FaceRecognizerSF. Caller holds _recognizer_lock."""
    global _sface_recognizer
    if _sface_recognizer is None:
        model_path = ensure_model_exists()
        _sface_recognizer = cv2.FaceRecognizerSF.create(str(model_path), "")
    return _sface_recognizer


def _get_onnx_embedder(model_path: pathlib.Path):
    """Lazily load an optional 112x112 ArcFace ONNX embedder on shared onnxruntime.

    Caller holds _recognizer_lock.
    """
    global _onnx_embedder, _onnx_embedder_path
    resolved = str(model_path.resolve())
    if _onnx_embedder is not None and _onnx_embedder_path == resolved:
        return _onnx_embedder
    import onnxruntime as ort

    opts = ort.SessionOptions()
    opts.intra_op_num_threads = 2
    opts.inter_op_num_threads = 1
    opts.add_session_config_entry("session.intra_op.allow_spinning", "0")
    opts.log_severity_level = 3
    _onnx_embedder = ort.InferenceSession(resolved, sess_options=opts, providers=["CPUExecutionProvider"])
    _onnx_embedder_path = resolved
    print(f"[face_rec] Loaded ONNX face embedder from {model_path.name}.")
    return _onnx_embedder


def _get_yunet(score_threshold: float):
    """Lazily load YuNet and apply score_threshold on every call. Caller holds _yunet_lock."""
    global _yunet
    if _yunet is None:
        if not _YUNET_MODEL_PATH.exists():
            raise FileNotFoundError(f"YuNet model missing at {_YUNET_MODEL_PATH}")
        _yunet = cv2.FaceDetectorYN.create(str(_YUNET_MODEL_PATH), "", (320, 320), float(score_threshold))
    if hasattr(_yunet, "setScoreThreshold"):
        _yunet.setScoreThreshold(float(score_threshold))
    return _yunet


def detect_faces(img, score_threshold: float = 0.6) -> list[np.ndarray]:
    """Detect all faces in BGR `img` using YuNet, sorted largest-area first.

    Each returned row is the 15-float YuNet detection vector:
      [x, y, w, h, right_eye_x, right_eye_y, left_eye_x, left_eye_y,
       nose_x, nose_y, right_mouth_x, right_mouth_y, left_mouth_x, left_mouth_y, score].
    """
    if img is None or getattr(img, "size", 0) == 0:
        return []
    h, w = img.shape[:2]
    if h < 16 or w < 16:
        return []
    try:
        with _yunet_lock:
            det = _get_yunet(score_threshold)
            det.setInputSize((w, h))
            _, faces = det.detect(img)
        if faces is None or len(faces) == 0:
            return []
        rows = [np.asarray(row, dtype=np.float32) for row in faces if float(row[2]) > 0 and float(row[3]) > 0]
        rows.sort(key=lambda r: float(r[2] * r[3]), reverse=True)
        return rows
    except Exception as e:
        print(f"[face_rec] YuNet face detection error: {e}")
        return []


def face_present(img, score_threshold: float = 0.6) -> bool:
    """True if YuNet detects any face in `img` above `score_threshold`."""
    return len(detect_faces(img, score_threshold=score_threshold)) > 0


def _bbox_from_row(img, face_row: np.ndarray) -> tuple[int, int, int, int]:
    h, w = img.shape[:2]
    x = max(0, min(w - 1, int(round(float(face_row[0])))))
    y = max(0, min(h - 1, int(round(float(face_row[1])))))
    bw = max(1, min(w - x, int(round(float(face_row[2])))))
    bh = max(1, min(h - y, int(round(float(face_row[3])))))
    return (x, y, bw, bh)


def detect_face(img, score_threshold: float = 0.6) -> tuple[np.ndarray, tuple[int, int, int, int]] | None:
    """Detect the largest face in BGR `img` using YuNet.

    Backward-compatible signature returning `(img, (x, y, w, h))` or None.
    """
    faces = detect_faces(img, score_threshold=score_threshold)
    if not faces:
        return None
    return img, _bbox_from_row(img, faces[0])


def align_face(img, face_row: np.ndarray) -> np.ndarray | None:
    """Single-pass 4-DoF similarity warp to canonical 112x112 BGR ArcFace template."""
    if img is None or face_row is None:
        return None
    row = np.asarray(face_row, dtype=np.float32).ravel()
    if row.size < 14:
        return None
    requested = active_embedder_name()
    try:
        if requested == "sface":
            with _recognizer_lock:
                rec = _get_sface_recognizer()
                return rec.alignCrop(img, row)
        # Pure OpenCV 4-DoF Umeyama similarity transform — avoids loading 37 MB SFace
        # weights when an alternative ONNX embedder is active.
        src = row[4:14].reshape(5, 2)
        M, _ = cv2.estimateAffinePartial2D(src, _ARCFACE_DST_112, method=cv2.LMEDS)
        if M is None:
            return None
        return cv2.warpAffine(img, M, (112, 112), flags=cv2.INTER_LINEAR, borderValue=(0, 0, 0))
    except Exception as e:
        print(f"[face_rec] Face alignment error: {e}")
        return None


def estimate_yaw_ratio(face_row: np.ndarray) -> float:
    """Estimate signed horizontal head yaw from YuNet 5-point landmarks, invariant to roll.

    Projects `(nose - eye_midpoint)` onto the unit vector from right eye to left eye
    and divides by inter-ocular distance. ~0.0 is frontal; negative/positive indicate
    left/right head turn; >0.55 is an extreme near-profile angle.
    """
    row = np.asarray(face_row, dtype=np.float32).ravel()
    if row.size < 10:
        return 0.0
    right_eye = row[4:6]
    left_eye = row[6:8]
    nose = row[8:10]
    eye_vec = left_eye - right_eye
    iod = float(np.linalg.norm(eye_vec))
    if iod <= 1e-6:
        return 0.0
    unit_eye = eye_vec / iod
    eye_mid = 0.5 * (right_eye + left_eye)
    return float(np.dot(nose - eye_mid, unit_eye) / iod)


def pose_bucket(yaw_ratio: float) -> str:
    """Categorize signed yaw ratio into 'left', 'center', or 'right' for multi-pose enrollment."""
    if yaw_ratio <= -0.10:
        return "left"
    if yaw_ratio >= 0.10:
        return "right"
    return "center"


def assess_face_quality(
    img,
    face_row: np.ndarray,
    *,
    min_iod: float = 18.0,
    min_sharpness: float = 20.0,
    min_brightness: float = 25.0,
    max_brightness: float = 240.0,
    max_abs_yaw: float = 0.55,
) -> tuple[bool, dict]:
    """Heuristic quality & pose gate (IOD, YuNet score, sharpness, brightness, yaw asymmetry)."""
    row = np.asarray(face_row, dtype=np.float32).ravel()
    iod = float(np.hypot(row[6] - row[4], row[7] - row[5])) if row.size >= 8 else 0.0
    det_score = float(row[14]) if row.size >= 15 else 0.0
    yaw_ratio = estimate_yaw_ratio(row)
    bucket = pose_bucket(yaw_ratio)
    aligned = align_face(img, row)
    if aligned is None:
        return False, {
            "reason": "align_failed",
            "iod": round(iod, 1),
            "det_score": round(det_score, 3),
            "yaw_ratio": round(yaw_ratio, 3),
            "pose_bucket": bucket,
            "quality_score": 0.0,
        }
    gray = cv2.cvtColor(aligned, cv2.COLOR_BGR2GRAY)
    sharpness = float(cv2.Laplacian(gray, cv2.CV_64F).var())
    brightness = float(np.mean(gray))
    quality_score = float(
        min(sharpness, 250.0)
        * max(0.1, det_score)
        * min(max(iod, 1.0) / 32.0, 2.0)
        * max(0.2, 1.0 - min(0.8, abs(yaw_ratio)))
    )

    reason = "ok"
    if iod < min_iod:
        reason = "face_too_small"
    elif sharpness < min_sharpness:
        reason = "too_blurry"
    elif brightness < min_brightness:
        reason = "too_dark"
    elif brightness > max_brightness:
        reason = "overexposed"
    elif abs(yaw_ratio) > max_abs_yaw:
        reason = "extreme_pose"

    metrics = {
        "reason": reason,
        "iod": round(iod, 1),
        "sharpness": round(sharpness, 1),
        "brightness": round(brightness, 1),
        "det_score": round(det_score, 3),
        "yaw_ratio": round(yaw_ratio, 3),
        "pose_bucket": bucket,
        "quality_score": round(quality_score, 2),
    }
    return reason == "ok", metrics


def _l2_normalize(vec: np.ndarray) -> np.ndarray | None:
    arr = np.asarray(vec, dtype=np.float32).ravel()
    norm = float(np.linalg.norm(arr))
    if norm <= 0.0 or not np.isfinite(norm):
        return None
    return (arr / norm).astype(np.float32)


def _get_embedding(aligned_bgr_112: np.ndarray) -> tuple[np.ndarray | None, str]:
    """Extract an L2-normalized face embedding from an aligned 112x112 BGR crop."""
    global _onnx_fallback_warned
    if aligned_bgr_112 is None or getattr(aligned_bgr_112, "size", 0) == 0:
        return None, "sface"
    crop = aligned_bgr_112
    if crop.shape[0] != 112 or crop.shape[1] != 112:
        crop = cv2.resize(crop, (112, 112))

    requested = (getattr(config, "FACE_EMBEDDER", "sface") or "sface").strip().lower()
    if requested not in ("", "sface"):
        model_path = _resolve_custom_onnx_path(requested)
        if model_path is not None:
            try:
                rgb = cv2.cvtColor(crop, cv2.COLOR_BGR2RGB).astype(np.float32)
                inp = ((rgb / 255.0) - 0.5) / 0.5
                blob = np.transpose(inp, (2, 0, 1))[None, ...]  # (1, 3, 112, 112)
                with _recognizer_lock:
                    sess = _get_onnx_embedder(model_path)
                    input_name = sess.get_inputs()[0].name
                    raw = sess.run(None, {input_name: blob})[0][0]
                return _l2_normalize(raw), requested
            except Exception as e:
                if not _onnx_fallback_warned:
                    _onnx_fallback_warned = True
                    print(f"[face_rec] Custom embedder '{requested}' failed ({e}); falling back to SFace.")
        elif not _onnx_fallback_warned:
            _onnx_fallback_warned = True
            print(f"[face_rec] Configured FACE_EMBEDDER='{requested}' model file not found; falling back to SFace.")

    try:
        with _recognizer_lock:
            rec = _get_sface_recognizer()
            raw = rec.feature(crop)[0]
        return _l2_normalize(raw), "sface"
    except Exception as e:
        print(f"[face_rec] Failed to extract SFace embedding: {e}")
        return None, "sface"


def _atomic_save_model(payload: dict) -> None:
    """Persist face embeddings as an atomic, pickle-free 0o600 `.npz` archive."""
    MODEL_PATH.parent.mkdir(parents=True, exist_ok=True)
    arrays: dict[str, np.ndarray] = {}
    profiles_meta: list[dict] = []
    for idx, (name, vecs) in enumerate(sorted((payload.get("profiles") or {}).items())):
        mat = np.stack([np.asarray(v, dtype=np.float32).ravel() for v in vecs], axis=0)
        key = f"face_{idx}"
        arrays[key] = mat
        profiles_meta.append({"name": name, "key": key, "count": int(mat.shape[0]), "dim": int(mat.shape[1])})
    meta = {
        "model_version": int(payload.get("model_version", MODEL_VERSION)),
        "embedder": str(payload.get("embedder", active_embedder_name())),
        "profiles": profiles_meta,
    }
    arrays["__meta__"] = np.frombuffer(json.dumps(meta).encode("utf-8"), dtype=np.uint8)

    fd, tmp_name = tempfile.mkstemp(prefix=".face_model_", suffix=".npz.tmp", dir=str(MODEL_PATH.parent))
    tmp_path = pathlib.Path(tmp_name)
    try:
        try:
            os.fchmod(fd, 0o600)
        except (AttributeError, OSError):
            pass
        with os.fdopen(fd, "wb") as f:
            np.savez(f, **arrays)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, MODEL_PATH)
        # Clean up any legacy pickle archive once migrated to pickle-free .npz.
        legacy = MODEL_PATH.parent / "face_model.pkl"
        if legacy != MODEL_PATH and legacy.exists():
            try:
                legacy.unlink(missing_ok=True)
            except OSError:
                pass
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except Exception:
            pass
        raise


def _read_gallery_archive(path: pathlib.Path) -> tuple[dict, dict[str, list[np.ndarray]]]:
    """Read `(meta, profiles)` from a pickle-free `.npz` archive (allow_pickle=False)."""
    with np.load(path, allow_pickle=False) as archive:
        if "__meta__" not in archive:
            raise ValueError("missing __meta__ entry in face embeddings archive")
        meta = json.loads(archive["__meta__"].tobytes().decode("utf-8"))
        loaded: dict[str, list[np.ndarray]] = {}
        for entry in meta.get("profiles") or []:
            name = str(entry.get("name") or "").strip()
            key = str(entry.get("key") or "")
            if not name or key not in archive:
                continue
            mat = np.asarray(archive[key], dtype=np.float32)
            if mat.ndim == 1:
                mat = mat[np.newaxis, :]
            if mat.ndim != 2 or mat.shape[0] == 0:
                continue
            clean = [v for v in (_l2_normalize(row) for row in mat) if v is not None]
            if clean:
                loaded[name] = clean
    return meta, loaded


def _has_enrollment_images() -> bool:
    if not FACES_DIR.exists():
        return False
    for entry in FACES_DIR.iterdir():
        if not entry.is_dir() or entry.name.startswith(".") or entry.name == "Negative":
            continue
        for f in entry.iterdir():
            if f.suffix.lower() in (".jpg", ".jpeg", ".png"):
                return True
    return False


def _trigger_background_retrain(reason: str) -> None:
    global _retrain_in_progress
    with _db_lock:
        if _retrain_in_progress:
            return
        _retrain_in_progress = True

    def _worker():
        global _retrain_in_progress
        try:
            print(f"[face_rec] Background retrain started ({reason}).")
            msg = train()
            print(f"[face_rec] Background retrain finished: {msg}")
        except Exception as e:
            print(f"[face_rec] Background retrain error: {e}")
        finally:
            with _db_lock:
                _retrain_in_progress = False

    threading.Thread(target=_worker, daemon=True, name="face-retrain").start()


def load_model(allow_background_retrain: bool = True) -> bool:
    """Load trained face embeddings from pickle-free `.npz` on disk. Returns True on success.

    Never executes pickle deserialization. If `.npz` is missing (including when upgrading
    from a legacy `face_model.pkl`), stale, or corrupt, kicks off a background retrain
    from raw enrollment photos rather than blocking startup/import.
    """
    global _embeddings_db, _loaded_embedder, _retrain_attempted, _failed_model_sig
    with _db_lock:
        if not MODEL_PATH.exists():
            _embeddings_db = {}
            _loaded_embedder = None
            _failed_model_sig = None
            if allow_background_retrain and not _retrain_attempted and _has_enrollment_images():
                _retrain_attempted = True
                _trigger_background_retrain("migrating/initializing pickle-free face embeddings")
            return False
        want_embedder = active_embedder_name()
        try:
            st = MODEL_PATH.stat()
            sig = (st.st_mtime_ns, st.st_size, want_embedder)
        except OSError:
            sig = None
        if sig is not None and sig == _failed_model_sig:
            return False
        try:
            meta, loaded = _read_gallery_archive(MODEL_PATH)
        except Exception as e:
            print(f"[face_rec] Failed to load model ({e}).")
            _embeddings_db = {}
            _loaded_embedder = None
            _failed_model_sig = sig
            if allow_background_retrain and not _retrain_attempted and _has_enrollment_images():
                _retrain_attempted = True
                _trigger_background_retrain("corrupt or legacy model file")
            return False

        if (
            isinstance(meta, dict)
            and meta.get("model_version") == MODEL_VERSION
            and meta.get("embedder") == want_embedder
        ):
            _embeddings_db = loaded
            _loaded_embedder = want_embedder
            _failed_model_sig = None
            print(
                f"[face_rec] Loaded biometric database ({want_embedder}) with "
                f"{len(_embeddings_db)} profile(s): {list(_embeddings_db.keys())}"
            )
            return bool(_embeddings_db)

        # Legacy unversioned archive or switched embedder backend.
        _embeddings_db = {}
        _loaded_embedder = None
        _failed_model_sig = sig
        if allow_background_retrain and not _retrain_attempted and _has_enrollment_images():
            _retrain_attempted = True
            _trigger_background_retrain(
                f"model version/embedder mismatch (want v{MODEL_VERSION}/{want_embedder})"
            )
        return False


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
                    print(f"[face_rec] Recovered interrupted backup for '{orig_name}'.")
                except Exception as e:
                    print(f"[face_rec] Could not recover backup {entry.name}: {e}")
    except OSError:
        pass


def _disk_profile_names() -> list[str]:
    _recover_interrupted_swap(FACES_DIR)
    if not FACES_DIR.exists():
        return []
    names: list[str] = []
    for entry in sorted(FACES_DIR.iterdir(), key=lambda p: p.name.lower()):
        if not entry.is_dir() or entry.name.startswith(".") or entry.name == "Negative":
            continue
        if any(f.suffix.lower() in (".jpg", ".jpeg", ".png") for f in entry.iterdir() if f.is_file()):
            names.append(entry.name)
    return names


def has_profiles() -> bool:
    with _db_lock:
        if _embeddings_db:
            return True
    if MODEL_PATH.exists() and load_model(allow_background_retrain=False):
        return True
    return bool(_disk_profile_names())


def enrolled_names() -> list[str]:
    """Return enrolled face profile names (from loaded model, disk pickle, or FACES_DIR)."""
    names_by_low: dict[str, str] = {}
    with _db_lock:
        for n in _embeddings_db.keys():
            names_by_low.setdefault(n.lower(), n)
    if not names_by_low and MODEL_PATH.exists():
        if load_model(allow_background_retrain=False):
            with _db_lock:
                for n in _embeddings_db.keys():
                    names_by_low.setdefault(n.lower(), n)
    for n in _disk_profile_names():
        names_by_low.setdefault(n.lower(), n)
    return sorted(names_by_low.values())


def has_profile(name: str) -> bool:
    low = (name or "").strip().lower()
    if not low:
        return False
    return any(n.lower() == low for n in enrolled_names())


def profile_stats() -> dict[str, dict[str, int]]:
    """Return `{name: {'samples': image_count, 'templates': template_count}}` for all face profiles."""
    if not getattr(config, "COGITATION_SUSPENDED", False):
        _recover_interrupted_swap(FACES_DIR)
    stats: dict[str, dict[str, int]] = {}
    low_to_name: dict[str, str] = {}

    with _db_lock:
        if not _embeddings_db and MODEL_PATH.exists():
            load_model(allow_background_retrain=False)
        for name, vecs in _embeddings_db.items():
            low = name.lower()
            low_to_name[low] = name
            stats[name] = {"samples": 0, "templates": len(vecs)}

    if FACES_DIR.exists():
        for entry in sorted(FACES_DIR.iterdir(), key=lambda p: p.name.lower()):
            if not entry.is_dir() or entry.name.startswith(".") or entry.name == "Negative":
                continue
            img_count = sum(
                1 for f in entry.iterdir()
                if f.is_file() and f.suffix.lower() in (".jpg", ".jpeg", ".png")
            )
            if img_count <= 0:
                continue
            name = low_to_name.setdefault(entry.name.lower(), entry.name)
            entry_stats = stats.setdefault(name, {"samples": 0, "templates": 0})
            entry_stats["samples"] += img_count
    return stats


def add_face_sample(name: str, frame_bgr: np.ndarray) -> tuple[bool, str]:
    """Append one owner-confirmed raw un-warped BGR frame to `name`'s face profile and retrain.

    Requires exactly one detectable face passing enrollment quality gates so a
    multi-person or blurry frame can never poison a profile, and rolls back the
    saved image if retraining fails.
    """
    canonical = config.canonical_identity_name(name)
    if not canonical:
        return False, "Invalid name: letters, digits, spaces, hyphens and apostrophes only."
    if frame_bgr is None or getattr(frame_bgr, "size", 0) == 0:
        return False, "Face frame is empty."

    faces = detect_faces(frame_bgr, score_threshold=0.6)
    if not faces:
        return False, "No face detected in captured frame."
    if len(faces) > 1:
        return False, f"Multiple faces ({len(faces)}) detected — please frame only {canonical} before saving."

    short_edge = min(frame_bgr.shape[0], frame_bgr.shape[1])
    base_min_iod = float(getattr(config, "FACE_ENROLL_MIN_IOD", 32.0))
    min_iod = max(18.0, base_min_iod * short_edge / 720.0)
    ok, metrics = assess_face_quality(frame_bgr, faces[0], min_iod=min_iod, min_sharpness=15.0)
    if not ok:
        return False, f"Face frame failed quality check ({metrics.get('reason', 'low_quality')})."

    FACES_DIR.mkdir(parents=True, exist_ok=True)
    target_dir = FACES_DIR / canonical
    created_dir = not target_dir.exists()
    target_dir.mkdir(parents=True, exist_ok=True)
    pose_tag = metrics.get("pose_bucket") or "center"
    img_path = target_dir / f"manual_{pose_tag}_{int(time.time() * 1000)}.jpg"
    try:
        if not cv2.imwrite(str(img_path), frame_bgr, [cv2.IMWRITE_JPEG_QUALITY, 95]):
            return False, "Could not encode face sample image."
        train_res = train()
        low = (train_res or "").lower()
        if low.startswith(("training failed", "failed")) or "cleared" in low or not has_profile(canonical):
            img_path.unlink(missing_ok=True)
            if created_dir:
                try:
                    target_dir.rmdir()
                except OSError:
                    pass
            return False, f"Could not add face sample: {train_res}"
        return True, f"Added face sample ({pose_tag}, IOD {metrics.get('iod')}px) for {canonical}. {train_res}"
    except Exception as e:
        img_path.unlink(missing_ok=True)
        if created_dir:
            try:
                target_dir.rmdir()
            except OSError:
                pass
        return False, f"Error adding face sample: {e}"


def train() -> str:
    """Extract 5-point aligned embeddings from all profile directories in FACES_DIR.

    Serialized by `_train_lock` so a boot-time background retrain cannot race a
    purge or fresh enrollment and resurrect deleted profiles. If 0 profiles remain,
    clears both RAM cache and face_model.pkl.
    """
    global _embeddings_db, _loaded_embedder, _failed_model_sig
    with _train_lock:
        if not FACES_DIR.exists():
            FACES_DIR.mkdir(parents=True, exist_ok=True)
        _recover_interrupted_swap(FACES_DIR)

        db: dict[str, list[np.ndarray]] = {}
        canonical_by_low: dict[str, str] = {}
        target_embedder: str | None = None
        target_dim: int | None = None
        skipped_unaligned = 0

        for entry in sorted(FACES_DIR.iterdir(), key=lambda p: p.name.lower()):
            if not entry.is_dir() or entry.name.startswith(".") or entry.name == "Negative":
                continue

            canonical = config.canonical_identity_name(entry.name, search_dirs=[FACES_DIR]) or entry.name
            low = canonical.lower()
            canonical = canonical_by_low.setdefault(low, canonical)

            embeddings = db.setdefault(canonical, [])
            for img_path in sorted(entry.iterdir()):
                if img_path.suffix.lower() not in (".jpg", ".jpeg", ".png"):
                    continue
                img = cv2.imread(str(img_path))
                if img is None:
                    continue

                h, w = img.shape[:2]
                faces = detect_faces(img, score_threshold=0.5)
                if faces:
                    aligned = align_face(img, faces[0])
                elif h == 112 and w == 112:
                    # Backward compatibility for legacy pre-cropped 112x112 enrollment images.
                    aligned = img
                else:
                    skipped_unaligned += 1
                    print(f"[face_rec] Skipping {entry.name}/{img_path.name}: no face detected by YuNet.")
                    continue

                if aligned is None:
                    skipped_unaligned += 1
                    continue

                emb, used_embedder = _get_embedding(aligned)
                if emb is None:
                    continue
                # Never mix embeddings of incompatible embedders/dimensions in one gallery.
                if target_embedder is None:
                    target_embedder = used_embedder
                    target_dim = emb.size
                elif used_embedder != target_embedder or emb.size != target_dim:
                    print(
                        f"[face_rec] Skipping {entry.name}/{img_path.name}: incompatible embedding "
                        f"({used_embedder}/{emb.size}d != {target_embedder}/{target_dim}d)."
                    )
                    skipped_unaligned += 1
                    continue
                embeddings.append(emb)

        # Drop empty profiles
        db = {k: v for k, v in db.items() if v}

        if not db:
            with _db_lock:
                _embeddings_db = {}
                _loaded_embedder = None
                _failed_model_sig = None
                try:
                    MODEL_PATH.unlink(missing_ok=True)
                    legacy = MODEL_PATH.parent / "face_model.pkl"
                    if legacy != MODEL_PATH:
                        legacy.unlink(missing_ok=True)
                except Exception as e:
                    print(f"[face_rec] Could not remove empty face model: {e}")
            return "No face images found in the database. Biometric face store cleared."

        final_embedder = target_embedder or active_embedder_name()
        payload = {
            "model_version": MODEL_VERSION,
            "embedder": final_embedder,
            "profiles": db,
        }
        try:
            _atomic_save_model(payload)
            with _db_lock:
                _embeddings_db = db
                _loaded_embedder = final_embedder
                _failed_model_sig = None
            counts = ", ".join(f"{k}:{len(v)}" for k, v in db.items())
            extra = f" (skipped {skipped_unaligned} frame(s) with no detectable face)" if skipped_unaligned else ""
            return f"Successfully trained biometric database ({final_embedder}) with {len(db)} profile(s) [{counts}]{extra}."
        except Exception as e:
            return f"Training failed: {e}"


def _cosine(a, b) -> float:
    a = np.asarray(a, dtype=np.float32).ravel()
    b = np.asarray(b, dtype=np.float32).ravel()
    if a.shape != b.shape or a.size == 0:
        return -1.0
    denom = float(np.linalg.norm(a) * np.linalg.norm(b))
    return float(np.dot(a, b) / denom) if denom > 0 else -1.0


def _score_profile(vectors: list[np.ndarray], probe: np.ndarray) -> float:
    """Outlier-resistant gallery match score: mean of top-2 cosines when >=3 templates exist."""
    sims = sorted((_cosine(v, probe) for v in vectors), reverse=True)
    if not sims:
        return -1.0
    if len(sims) >= 3:
        return float((sims[0] + sims[1]) / 2.0)
    return float(sims[0])


def _match_embedding(
    embedding: np.ndarray,
    db_snapshot: dict[str, list[np.ndarray]],
    bbox: tuple[int, int, int, int],
    det_score: float,
    embedder: str,
) -> FaceMatch:
    threshold = float(getattr(config, "FACE_COSINE_THRESHOLD", FACE_COSINE_THRESHOLD))
    margin_req = float(getattr(config, "FACE_ID_MARGIN", FACE_ID_MARGIN))

    ranked = sorted(
        ((name, _score_profile(vecs, embedding)) for name, vecs in db_snapshot.items() if name != "Unknown"),
        key=lambda t: t[1],
        reverse=True,
    )
    if not ranked:
        return FaceMatch(None, -1.0, None, None, None, bbox, det_score, False, "no_profiles", embedder)

    best_name, best_score = ranked[0]
    runner_name = ranked[1][0] if len(ranked) > 1 else None
    runner_score = ranked[1][1] if len(ranked) > 1 else None
    margin = (best_score - runner_score) if runner_score is not None else None

    if best_score < threshold:
        return FaceMatch(
            None, best_score, runner_name, runner_score, margin, bbox, det_score,
            False, f"below_threshold({best_name}:{best_score:.3f}<{threshold:.3f})", embedder
        )
    if margin is not None and margin < margin_req:
        return FaceMatch(
            None, best_score, runner_name, runner_score, margin, bbox, det_score,
            False, f"low_margin({best_name}:{best_score:.3f} vs {runner_name}:{runner_score:.3f})", embedder
        )
    return FaceMatch(
        best_name, best_score, runner_name, runner_score, margin, bbox, det_score,
        True, "match", embedder
    )


def _recognize_faces(
    frame,
    faces: list[np.ndarray],
) -> tuple[list[FaceMatch], bool]:
    """Match a pre-detected list of YuNet face rows in `frame` against the gallery."""
    if not faces:
        return [], False

    want_embedder = "sface" if _onnx_fallback_warned else active_embedder_name()
    with _db_lock:
        db_snapshot = {k: list(v) for k, v in _embeddings_db.items()}
        embedder_stale = _loaded_embedder is not None and _loaded_embedder != want_embedder
    if (not db_snapshot or embedder_stale) and MODEL_PATH.exists():
        if load_model():
            with _db_lock:
                db_snapshot = {k: list(v) for k, v in _embeddings_db.items()}
        elif embedder_stale:
            db_snapshot = {}

    min_iod = float(getattr(config, "FACE_RECOG_MIN_IOD", 18.0))
    if not db_snapshot:
        matches = []
        for f in faces:
            iod = float(np.hypot(f[6] - f[4], f[7] - f[5])) if len(f) >= 8 else 0.0
            reason = f"face_too_small(iod={iod:.1f}<{min_iod:.0f})" if (min_iod > 0 and iod < min_iod) else "no_profiles"
            matches.append(
                FaceMatch(None, -1.0, None, None, None, _bbox_from_row(frame, f), float(f[14]), False, reason, want_embedder)
            )
        has_real_face = any(not m.reason.startswith("face_too_small") for m in matches)
        return matches, has_real_face

    results: list[FaceMatch] = []
    for row in faces:
        bbox = _bbox_from_row(frame, row)
        det_score = float(row[14]) if len(row) >= 15 else 0.0
        iod = float(np.hypot(row[6] - row[4], row[7] - row[5])) if len(row) >= 8 else 0.0
        if min_iod > 0 and iod < min_iod:
            results.append(
                FaceMatch(
                    None, -1.0, None, None, None, bbox, det_score, False,
                    f"face_too_small(iod={iod:.1f}<{min_iod:.0f})", want_embedder,
                )
            )
            continue
        aligned = align_face(frame, row)
        if aligned is None:
            results.append(FaceMatch(None, -1.0, None, None, None, bbox, det_score, False, "align_failed", want_embedder))
            continue
        emb, used_emb = _get_embedding(aligned)
        if emb is None:
            results.append(FaceMatch(None, -1.0, None, None, None, bbox, det_score, False, "embed_failed", used_emb))
            continue
        m = _match_embedding(emb, db_snapshot, bbox, det_score, used_emb)
        if m.accepted:
            margin_str = f", margin={m.margin:.3f} vs {m.runner_up_name}" if m.margin is not None else ""
            print(f"[face_rec] Match: {m.name} (score={m.score:.3f}{margin_str}, det={m.det_score:.2f}, {m.embedder})")
        else:
            print(f"[face_rec] No match: {m.reason} (det={m.det_score:.2f}, {m.embedder})")
        results.append(m)
    # Exclude tiny distant background faces (e.g. posters/TV) from triggering visitor greetings.
    has_real_face = any(not m.reason.startswith("face_too_small") for m in results)
    return results, has_real_face


def recognize_all(frame, score_threshold: float = 0.6) -> tuple[list[FaceMatch], bool]:
    """Detect and match all visible faces in BGR `frame`.

    Returns `(matches, face_found)` using a single YuNet pass.
    """
    faces = detect_faces(frame, score_threshold=score_threshold)
    return _recognize_faces(frame, faces)


def recognize_best_of_frames(
    frames: list[np.ndarray],
    *,
    score_threshold: float = 0.6,
    prefetched_faces: dict[int, list[np.ndarray]] | None = None,
) -> tuple[np.ndarray | None, list[FaceMatch], bool]:
    """Select the sharpest/best-posed face frame from spaced captures and match all visible faces.

    Avoids redundant embedder passes on blurry frames by ranking frames via fast
    quality scoring first; if the sharpest frame yields no accepted match, tries
    the runner-up sharp frame once to survive blinks or brief motion blur.
    """
    valid = [(idx, f) for idx, f in enumerate(frames) if f is not None and getattr(f, "size", 0) > 0]
    if not valid:
        return None, [], False

    candidates: list[tuple[float, int, np.ndarray, list[np.ndarray]]] = []
    for idx, frame in valid:
        if prefetched_faces is not None and idx in prefetched_faces:
            faces = prefetched_faces[idx]
        else:
            faces = detect_faces(frame, score_threshold=score_threshold)
        if not faces:
            continue
        # Rank by largest face's composite quality (sharpness x det_score x iod x frontalness).
        _, metrics = assess_face_quality(frame, faces[0], min_iod=0.0, min_sharpness=0.0)
        q = float(metrics.get("quality_score", 0.0))
        candidates.append((q, idx, frame, faces))

    if not candidates:
        return valid[0][1], [], False

    candidates.sort(key=lambda item: item[0], reverse=True)
    _best_q, _best_idx, best_frame, best_faces = candidates[0]
    best_matches, best_found = _recognize_faces(best_frame, best_faces)
    if any(m.accepted for m in best_matches) or len(candidates) == 1:
        return best_frame, best_matches, best_found

    # Runner-up fallback if the sharpest frame missed (e.g. mid-blink or transient motion).
    _alt_q, _alt_idx, alt_frame, alt_faces = candidates[1]
    alt_matches, alt_found = _recognize_faces(alt_frame, alt_faces)
    if any(m.accepted for m in alt_matches):
        return alt_frame, alt_matches, alt_found
    return best_frame, best_matches, (best_found or alt_found)


def recognize_detailed(frame, score_threshold: float = 0.6) -> tuple[FaceMatch | None, bool]:
    """Detect faces and return the best accepted match (or largest face's result) plus face_found."""
    matches, face_found = recognize_all(frame, score_threshold=score_threshold)
    if not matches:
        return None, face_found
    accepted = [m for m in matches if m.accepted]
    if accepted:
        best = max(accepted, key=lambda m: m.score)
        return best, True
    return matches[0], True


def recognize(frame) -> str | None:
    """Analyze a frame and return the highest-confidence recognized profile name, or None."""
    try:
        match, _ = recognize_detailed(frame)
        return match.name if (match and match.accepted) else None
    except Exception as e:
        print(f"[face_rec] Recognition error: {e}")
        return None


# Load cached model on module import (never blocks startup with synchronous retraining;
# skip background retrain under pytest so test imports never touch live user data).
import sys as _sys  # noqa: E402
_ALLOW_IMPORT_RETRAIN = (
    "pytest" not in _sys.modules
    and not os.getenv("PYTEST_CURRENT_TEST")
    and os.getenv("OMEGA7_NO_IMPORT_RETRAIN", "").strip() != "1"
)
load_model(allow_background_retrain=_ALLOW_IMPORT_RETRAIN)
