"""Unit & integration tests for Phase 2 IMX708 optics, AF, best-of-N, and multi-pose face ID.

Covers:
  - Exact inverse coordinate transform `_rotated_bbox_to_sensor_window` across all 4 rotations (0/90/180/270)
  - Full-FoV sensor mode selection (`2304x1296` over cropped `1536x864` on IMX708)
  - Vision/Web JPEG downscaling (`<= 640 px`) while keeping full 1280x720 for YuNet + alignCrop
  - Roll-invariant landmark yaw asymmetry, pose bucketing, and extreme-pose rejection
  - Recognition min-IOD gating and multi-face return + multi-person vision prompts
  - Best-of-N spaced frame selection (sharpest-first with runner-up blink fallback, no duplicate YuNet)
  - Picamera2 backend wiring: full-FoV 1280x720 controls, AeState=Converged warmup with zero request
    leaks, face-targeted Fast AF window + cooldown
  - Spaced capture fast-exit on blank/non-face scenes vs 3-frame spaced capture on faces
  - Guided multi-pose `register_face()` with pose variety, initial AF lock, and rollback on train failure
"""

from __future__ import annotations

import sys
import types

import numpy as np
import pytest


def _make_face_row(
    cx: float = 200.0,
    cy: float = 200.0,
    iod: float = 40.0,
    yaw_shift: float = 0.0,
    score: float = 0.92,
    roll_deg: float = 0.0,
) -> np.ndarray:
    """Build a synthetic 15-element YuNet row rotated by `roll_deg` around `(cx, cy)`."""
    re = np.array([-iod / 2.0, 0.0], dtype=np.float32)
    le = np.array([iod / 2.0, 0.0], dtype=np.float32)
    nose = np.array([yaw_shift * iod, iod * 0.45], dtype=np.float32)
    rm = np.array([-iod * 0.35, iod * 0.90], dtype=np.float32)
    lm = np.array([iod * 0.35, iod * 0.90], dtype=np.float32)

    rad = np.deg2rad(roll_deg)
    c, s = float(np.cos(rad)), float(np.sin(rad))
    R = np.array([[c, -s], [s, c]], dtype=np.float32)
    center = np.array([cx, cy], dtype=np.float32)
    pts = [center + R @ p for p in (re, le, nose, rm, lm)]

    bw = iod * 2.2
    bh = iod * 2.6
    return np.array(
        [
            cx - bw / 2.0, cy - bh / 2.0, bw, bh,
            pts[0][0], pts[0][1],
            pts[1][0], pts[1][1],
            pts[2][0], pts[2][1],
            pts[3][0], pts[3][1],
            pts[4][0], pts[4][1],
            score,
        ],
        dtype=np.float32,
    )


@pytest.mark.parametrize("rot", [0, 90, 180, 270])
def test_rotated_bbox_to_sensor_window_exact_inverse_all_4_rotations(rot, monkeypatch):
    cv2 = pytest.importorskip("cv2")
    from core import camera, config

    # Paint a known off-center rectangle in raw 1280x720 sensor space
    raw_h, raw_w = 720, 1280
    sx, sy, sw, sh = 180, 90, 240, 180
    raw = np.zeros((raw_h, raw_w, 3), dtype=np.uint8)
    raw[sy : sy + sh, sx : sx + sw] = 255

    monkeypatch.setattr(config, "CAMERA_ROTATION", rot)
    rotated = camera._apply_90_rotation(raw)

    ys, xs = np.nonzero(rotated[:, :, 0] > 0)
    rx, ry = int(xs.min()), int(ys.min())
    rw, rh = int(xs.max() - rx + 1), int(ys.max() - ry + 1)

    scaler_crop = (0, 0, 4608, 2592)
    win = camera._rotated_bbox_to_sensor_window(
        (rx, ry, rw, rh), rotated.shape, rot, scaler_crop, margin_ratio=0.0
    )
    assert win is not None
    exp_x = int(round(sx * 4608 / raw_w))
    exp_y = int(round(sy * 2592 / raw_h))
    exp_w = int(round(sw * 4608 / raw_w))
    exp_h = int(round(sh * 2592 / raw_h))
    assert abs(win[0] - exp_x) <= 4
    assert abs(win[1] - exp_y) <= 4
    assert abs(win[2] - exp_w) <= 8
    assert abs(win[3] - exp_h) <= 8
    assert cv2 is not None


def test_select_full_fov_sensor_mode_avoids_cropped_imx708_mode():
    from core import camera

    fake_cam = types.SimpleNamespace(
        camera_properties={"PixelArraySize": (4608, 2592)},
        sensor_modes=[
            {"size": (1536, 864), "fps": 120.1, "crop_limits": (768, 432, 3072, 1728)},
            {"size": (2304, 1296), "fps": 56.0, "crop_limits": (0, 0, 4608, 2592)},
            {"size": (4608, 2592), "fps": 14.3, "crop_limits": (0, 0, 4608, 2592)},
        ],
    )
    assert camera._select_full_fov_sensor_mode(fake_cam, 1280, 720) == (2304, 1296)


def test_downscale_and_encode_display_jpeg_bounds_vision_size(monkeypatch):
    cv2 = pytest.importorskip("cv2")
    from core import camera, config

    monkeypatch.setattr(config, "CAMERA_FINE_ROTATION", 0.0)
    monkeypatch.setattr(config, "CAMERA_VISION_MAX_DIM", 640)

    portrait_720p = np.full((1280, 720, 3), 120, dtype=np.uint8)
    jpeg = camera._encode_display_jpeg(portrait_720p, quality=80)
    assert jpeg is not None
    decoded = cv2.imdecode(np.frombuffer(jpeg, dtype=np.uint8), cv2.IMREAD_COLOR)
    assert decoded.shape[:2] == (640, 360)

    small = np.full((480, 320, 3), 120, dtype=np.uint8)
    jpeg_small = camera._encode_display_jpeg(small, quality=80)
    decoded_small = cv2.imdecode(np.frombuffer(jpeg_small, dtype=np.uint8), cv2.IMREAD_COLOR)
    assert decoded_small.shape[:2] == (480, 320)


def test_yaw_ratio_roll_invariance_and_extreme_pose_rejection(monkeypatch):
    pytest.importorskip("cv2")
    from core import face_rec

    for yaw_shift, expected_bucket in ((0.0, "center"), (-0.22, "left"), (0.24, "right")):
        row_0 = _make_face_row(yaw_shift=yaw_shift, roll_deg=0.0)
        row_24 = _make_face_row(yaw_shift=yaw_shift, roll_deg=24.0)
        y0 = face_rec.estimate_yaw_ratio(row_0)
        y24 = face_rec.estimate_yaw_ratio(row_24)
        assert y0 == pytest.approx(yaw_shift, abs=1e-3)
        assert y24 == pytest.approx(y0, abs=1e-3)
        assert face_rec.pose_bucket(y24) == expected_bucket

    # Extreme profile (>0.55 yaw) rejected by assess_face_quality even when sharp & bright
    sharp_crop = np.full((112, 112, 3), 120, dtype=np.uint8)
    sharp_crop[::2, ::2] = 200
    monkeypatch.setattr(face_rec, "align_face", lambda _img, _r: sharp_crop)
    ok, metrics = face_rec.assess_face_quality(
        np.zeros((720, 1280, 3), dtype=np.uint8),
        _make_face_row(iod=48.0, yaw_shift=0.68),
        min_iod=20.0,
        min_sharpness=10.0,
    )
    assert ok is False
    assert metrics["reason"] == "extreme_pose"


def test_recognize_all_min_iod_gate_multi_face_and_vision_prompt(monkeypatch):
    pytest.importorskip("cv2")
    from core import camera, config, face_rec

    v_devon = np.array([1.0, 0.0, 0.0], dtype=np.float32)
    v_northri = np.array([0.0, 1.0, 0.0], dtype=np.float32)
    monkeypatch.setattr(config, "_OWNER_PROFILE", {"name": "Devon Mercer"})
    monkeypatch.setattr(config, "FACE_COSINE_THRESHOLD", 0.363)
    monkeypatch.setattr(config, "FACE_ID_MARGIN", 0.06)
    monkeypatch.setattr(config, "FACE_RECOG_MIN_IOD", 18.0)
    monkeypatch.setattr(face_rec, "_embeddings_db", {"Devon": [v_devon], "Northri": [v_northri]})
    monkeypatch.setattr(face_rec, "_loaded_embedder", "sface")
    monkeypatch.setattr(face_rec, "active_embedder_name", lambda: "sface")

    r_devon = _make_face_row(cx=200, cy=200, iod=44.0)
    r_northri = _make_face_row(cx=500, cy=200, iod=38.0)
    r_tiny = _make_face_row(cx=650, cy=100, iod=10.0)
    monkeypatch.setattr(face_rec, "detect_faces", lambda _f, score_threshold=0.6: [r_devon, r_northri, r_tiny])

    # Tag aligned crops by x-coordinate so fake embedder maps each face cleanly
    def _fake_align(_img, row):
        val = 10 if row[0] < 300 else 20
        return np.full((112, 112, 3), val, dtype=np.uint8)

    embed_calls = [0]

    def _fake_embed(crop):
        embed_calls[0] += 1
        return (v_devon if int(crop[0, 0, 0]) == 10 else v_northri), "sface"

    monkeypatch.setattr(face_rec, "align_face", _fake_align)
    monkeypatch.setattr(face_rec, "_get_embedding", _fake_embed)

    matches, found = face_rec.recognize_all(np.zeros((1280, 720, 3), dtype=np.uint8))
    assert found is True
    assert len(matches) == 3
    assert embed_calls[0] == 2  # tiny 10px IOD face skipped embedder completely
    assert matches[0].accepted and matches[0].name == "Devon"
    assert matches[1].accepted and matches[1].name == "Northri"
    assert not matches[2].accepted and matches[2].reason.startswith("face_too_small")

    primary, extras = camera._format_accepted_names(matches)
    assert primary == "Devon" and extras == ["Northri"]
    _, prompt = camera._get_vision_prompt(primary, extra_names=extras)
    assert "master 'Devon'" in prompt and "Northri" in prompt


def test_recognize_best_of_frames_picks_sharpest_and_falls_back_on_blink(monkeypatch):
    pytest.importorskip("cv2")
    from core import face_rec

    f_blur = np.full((100, 100, 3), 10, dtype=np.uint8)
    f_sharp = np.full((100, 100, 3), 20, dtype=np.uint8)
    f_alt = np.full((100, 100, 3), 30, dtype=np.uint8)

    row = _make_face_row(iod=40.0)
    monkeypatch.setattr(face_rec, "detect_faces", lambda _f, score_threshold=0.6: [row])

    q_by_tag = {10: 5.0, 20: 180.0, 30: 110.0}
    monkeypatch.setattr(
        face_rec,
        "assess_face_quality",
        lambda frame, _r, **_kw: (True, {"quality_score": q_by_tag[int(frame[0, 0, 0])]}),
    )

    # Case A: sharpest frame matches -> only 1 _recognize_faces call (blurry frame never embedded)
    seen_tags: list[int] = []

    def _rec_a(frame, _faces):
        tag = int(frame[0, 0, 0])
        seen_tags.append(tag)
        m = face_rec.FaceMatch("Sean", 0.72, None, None, None, (0, 0, 40, 40), 0.9, True, "match", "sface")
        return [m], True

    monkeypatch.setattr(face_rec, "_recognize_faces", _rec_a)
    chosen, matches, found = face_rec.recognize_best_of_frames([f_blur, f_sharp, f_alt])
    assert found is True and chosen is f_sharp and matches[0].name == "Sean"
    assert seen_tags == [20]

    # Case B: sharpest frame misses (blink), runner-up frame (f_alt) matches
    seen_tags.clear()

    def _rec_b(frame, _faces):
        tag = int(frame[0, 0, 0])
        seen_tags.append(tag)
        if tag == 20:
            return [face_rec.FaceMatch(None, 0.25, None, None, None, (0, 0, 40, 40), 0.9, False, "below", "sface")], True
        return [face_rec.FaceMatch("Sean", 0.68, None, None, None, (0, 0, 40, 40), 0.9, True, "match", "sface")], True

    monkeypatch.setattr(face_rec, "_recognize_faces", _rec_b)
    chosen2, matches2, found2 = face_rec.recognize_best_of_frames([f_blur, f_sharp, f_alt])
    assert found2 is True and chosen2 is f_alt and matches2[0].accepted and matches2[0].name == "Sean"
    assert seen_tags == [20, 30]


def test_picamera2_ae_convergence_warmup_full_fov_and_face_af_cooldown(monkeypatch):
    pytest.importorskip("cv2")
    from core import camera, config

    monkeypatch.setattr(config, "CAMERA_CAPTURE_WIDTH", 1280)
    monkeypatch.setattr(config, "CAMERA_CAPTURE_HEIGHT", 720)
    monkeypatch.setattr(config, "CAMERA_ROTATION", 270)
    monkeypatch.setattr(config, "CAMERA_AF_COOLDOWN_SECS", 30.0)
    monkeypatch.setattr(config, "CAMERA_AE_WARMUP_SECS", 1.0)

    state = {
        "cfg_kwargs": None,
        "set_controls": [],
        "af_cycles": 0,
        "req_created": 0,
        "req_released": 0,
        "ae_seq": [1, 1, 2, 2, 2],  # converges on frame 3
    }

    class _FakeReq:
        def __init__(self, ae_val):
            self._ae = ae_val
            state["req_created"] += 1
        def make_array(self, _name):
            return np.full((720, 1280, 3), 120, dtype=np.uint8)
        def get_metadata(self):
            return {"AeState": self._ae, "ScalerCrop": (0, 0, 4608, 2592), "LensPosition": 1.8}
        def release(self):
            state["req_released"] += 1

    class _FakePicam2:
        camera_properties = {"PixelArraySize": (4608, 2592)}
        sensor_modes = [
            {"size": (1536, 864), "crop_limits": (768, 432, 3072, 1728)},
            {"size": (2304, 1296), "crop_limits": (0, 0, 4608, 2592)},
        ]
        camera_controls = {
            "FrameDurationLimits": (1, 2, 3),
            "AeExposureMode": (0, 3, 0),
            "AfMode": (0, 2, 0),
            "AfMetering": (0, 1, 0),
            "AfWindows": (0, 1, 0),
            "AfSpeed": (0, 1, 0),
        }
        def create_preview_configuration(self, **kw):
            state["cfg_kwargs"] = kw
            return kw
        def configure(self, _cfg):
            pass
        def start(self):
            pass
        def stop(self):
            pass
        def close(self):
            pass
        def capture_request(self):
            ae = state["ae_seq"].pop(0) if state["ae_seq"] else 2
            return _FakeReq(ae)
        def set_controls(self, c):
            state["set_controls"].append(c)
        def autofocus_cycle(self):
            state["af_cycles"] += 1
            return True
        def capture_metadata(self):
            return {"LensPosition": 2.1}

    fake_controls = types.SimpleNamespace(
        AeStateEnum=types.SimpleNamespace(Idle=0, Searching=1, Converged=2),
        AeExposureModeEnum=types.SimpleNamespace(Normal=0, Short=1),
        AfModeEnum=types.SimpleNamespace(Manual=0, Auto=1, Continuous=2),
        AfMeteringEnum=types.SimpleNamespace(Auto=0, Windows=1),
        AfSpeedEnum=types.SimpleNamespace(Normal=0, Fast=1),
    )
    fake_libcam = types.ModuleType("libcamera")
    fake_libcam.controls = fake_controls
    fake_picam_mod = types.ModuleType("picamera2")
    fake_picam_mod.Picamera2 = _FakePicam2

    monkeypatch.setitem(sys.modules, "libcamera", fake_libcam)
    monkeypatch.setitem(sys.modules, "picamera2", fake_picam_mod)
    monkeypatch.setattr(camera, "_focus_face_fn", None)

    read, close = camera._open_backend()
    try:
        # Verify full-FoV 2304x1296 mode and proper libcamera controls
        assert state["cfg_kwargs"]["main"]["size"] == (1280, 720)
        assert state["cfg_kwargs"]["sensor"]["output_size"] == (2304, 1296)
        assert state["cfg_kwargs"]["controls"]["AfMode"] == 1
        assert state["cfg_kwargs"]["controls"]["AfSpeed"] == 1
        assert state["cfg_kwargs"]["controls"]["AeExposureMode"] == 1

        frame = read()
        assert frame is not None and frame.shape == (1280, 720, 3)  # rotated 270°
        # 3 warmup requests (stopped as soon as AeState==2) + 1 capture request, all released!
        assert state["req_created"] == 4
        assert state["req_released"] == 4

        # First focus_on_face succeeds, immediate second call obeys cooldown, force=True runs again
        assert camera.focus_on_face((100, 100, 150, 180), frame.shape, force=False) is True
        assert state["af_cycles"] == 1
        assert camera.focus_on_face((100, 100, 150, 180), frame.shape, force=False) is False
        assert state["af_cycles"] == 1
        assert camera.focus_on_face((100, 100, 150, 180), frame.shape, force=True) is True
        assert state["af_cycles"] == 2
        expected_win = camera._rotated_bbox_to_sensor_window((100, 100, 150, 180), frame.shape, 270, (0, 0, 4608, 2592))
        assert state["set_controls"][-1]["AfWindows"] == [expected_win]
    finally:
        close()
        camera._focus_face_fn = None
        camera._reset_focus_fn = None


def test_spaced_capture_fast_exit_vs_face_burst(monkeypatch):
    pytest.importorskip("cv2")
    from core import camera, face_rec

    bright = np.full((1280, 720, 3), 120, dtype=np.uint8)
    bright[::2, ::2] = 170
    dark = np.zeros((1280, 720, 3), dtype=np.uint8)

    sleeps: list[float] = []
    monkeypatch.setattr(camera.time, "sleep", sleeps.append)
    af_calls: list[tuple] = []
    monkeypatch.setattr(camera, "focus_on_face", lambda b, s, **kw: af_calls.append((b, kw)) or True)

    # 1. Dark/blank frame exits immediately (1 read, 0 sleeps)
    reads = [0]
    def _read_dark():
        reads[0] += 1
        return dark.copy()
    frames, _, is_blank = camera._capture_spaced_frames(_read_dark, retry_empty=True)
    assert is_blank is True and len(frames) == 1 and reads[0] == 1 and sleeps == []

    # 2. Non-face scene with retry_empty=False exits immediately (1 read, 0 sleeps)
    reads[0] = 0
    monkeypatch.setattr(face_rec, "detect_faces", lambda _f, score_threshold=0.6: [])
    def _read_bright():
        reads[0] += 1
        return bright.copy()
    frames, _, is_blank = camera._capture_spaced_frames(_read_bright, retry_empty=False)
    assert is_blank is False and len(frames) == 1 and reads[0] == 1 and sleeps == []

    # 3. Face detected -> triggers AF once and reads 3 frames spaced by 0.18s
    reads[0] = 0
    row = _make_face_row(iod=40.0)
    monkeypatch.setattr(face_rec, "detect_faces", lambda _f, score_threshold=0.6: [row])
    monkeypatch.setattr(face_rec, "assess_face_quality", lambda _f, _r, **_kw: (True, {"sharpness": 60.0}))
    frames, prefetched, is_blank = camera._capture_spaced_frames(_read_bright, count=3, spacing_secs=0.18)
    assert is_blank is False and len(frames) == 3 and reads[0] == 3
    assert len(sleeps) == 2 and all(s == pytest.approx(0.18) for s in sleeps)
    assert len(af_calls) == 1 and 0 in prefetched


def test_register_face_multipose_and_train_failure_rollback(tmp_path, monkeypatch):
    pytest.importorskip("cv2")
    from core import camera, config, face_rec, sfx

    faces_dir = tmp_path / "faces"
    sean_dir = faces_dir / "Sean"
    sean_dir.mkdir(parents=True)
    orig_photo = sean_dir / "keep_me.jpg"
    orig_photo.write_bytes(b"original-sean-photo")

    bright = np.full((1280, 720, 3), 120, dtype=np.uint8)
    bright[::2, ::2] = 170

    monkeypatch.setattr(config, "CAMERA_ENABLED", True)
    monkeypatch.setattr(face_rec, "FACES_DIR", faces_dir)
    monkeypatch.setattr(camera.time, "sleep", lambda _s: None)
    monkeypatch.setattr(sfx, "play", lambda *a, **kw: None)
    monkeypatch.setattr(camera, "get_camera_backend", lambda: (lambda: bright.copy(), lambda: None))

    # Feed a mix of poses: 4 center, 1 center (skipped in turn stage), then left, right, left, then 3 center
    pose_seq = ["center"] * 5 + ["left", "right", "left"] + ["center"] * 4
    idx = [0]
    row = _make_face_row(iod=45.0)
    monkeypatch.setattr(face_rec, "detect_faces", lambda _f, score_threshold=0.6: [row])

    def _fake_quality(_f, _r, **_kw):
        p = pose_seq[idx[0]] if idx[0] < len(pose_seq) else "center"
        idx[0] += 1
        return True, {"reason": "ok", "pose_bucket": p, "iod": 45.0, "sharpness": 80.0}

    monkeypatch.setattr(face_rec, "assess_face_quality", _fake_quality)
    af_forced = [0]
    monkeypatch.setattr(camera, "focus_on_face", lambda *_a, force=False, **_kw: af_forced.__setitem__(0, af_forced[0] + int(force)) or False)

    # 1. Failed train rolls back Sean's original directory intact
    train_calls = [0]
    def _fail_train():
        train_calls[0] += 1
        return "Training failed: disk full"
    monkeypatch.setattr(face_rec, "train", _fail_train)
    msg_fail = camera.register_face("Sean")
    assert "failed" in msg_fail.lower() and "preserved" in msg_fail.lower()
    assert orig_photo.exists() and orig_photo.read_bytes() == b"original-sean-photo"
    assert af_forced[0] == 1
    assert not list(faces_dir.glob(".staging_*"))
    assert not list(faces_dir.glob(".backup_*"))

    # 2. Failed train for a brand-new profile "Jamie" leaves zero orphan directory
    idx[0] = 0
    msg_new_fail = camera.register_face("Jamie")
    assert "failed" in msg_new_fail.lower()
    assert not (faces_dir / "Jamie").exists()

    # 3. Successful multi-pose enrollment saves 10 frames spanning center + left + right
    idx[0] = 0
    monkeypatch.setattr(face_rec, "train", lambda: "Successfully trained biometric database (sface) with 1 profile(s) [Sean:10].")
    msg_ok = camera.register_face("Sean")
    assert "registered successfully" in msg_ok.lower()
    saved = sorted(p.name for p in sean_dir.glob("raw_*.jpg"))
    assert len(saved) == 10
    assert any("_left_" in n for n in saved) and any("_right_" in n for n in saved) and any("_center_" in n for n in saved)
