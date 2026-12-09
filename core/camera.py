"""
Proximity-triggered and on-demand vision with IMX708 optical controls (Phase 2).

Trigger source, chosen automatically at startup:
  * VL53L1X time-of-flight sensor (proximity.py) when present — fires on genuine
    physical approach and works in the dark.
  * Frame-difference motion detection otherwise — the fallback used by non-Pi
    dev hosts and any Pi without the sensor wired.

On Raspberry Pi with Camera Module 3 (IMX708):
  * Configures full-FoV 2x2 binned sensor mode (2304x1296 -> 1280x720 RGB888)
    avoiding libcamera's 1.5x-cropped 1536x864 mode for ~2x horizontal / ~1.5x
    vertical field of view at ~17.5 px/deg portrait pixel density.
  * Bounds motion smear via FrameDurationLimits + AeExposureMode=Short without
    disabling auto-exposure.
  * Replaces blind warmup discards with AeState=Converged polling (capped at
    CAMERA_AE_WARMUP_SECS).
  * Uses targeted AfMode=Auto + AfSpeed=Fast + AfWindows mapped through
    CAMERA_ROTATION onto the detected face rather than continuous AF hunting.
  * Keeps full 1280x720 for YuNet + alignCrop(), downscaling upright JPEGs to
    CAMERA_VISION_MAX_DIM (640 px) for Claude Vision and Web Remote streaming.
  * Runs spaced best-of-N capture for multi-face recognition and guided
    multi-pose stage-then-swap enrollment.

On non-Pi hosts: falls back to cv2.VideoCapture.
"""

from __future__ import annotations

import atexit
import os
import pathlib
import shutil
import sys
import tempfile
import threading
import time
from typing import Any

from core import announcements, config, proximity, watchdog

_last_observation_time: float = 0.0
_call_times: list[float] = []  # timestamps of recent vision calls (rolling hour)

_read_frame_fn = None
_camera_lock = threading.Lock()

# The latest camera frame is kept in memory only (the web remote runs in this
# process), never written to the SD card.
_latest_camera_jpeg: bytes | None = None
_latest_camera_time: float = 0.0
_camera_active_until: float = 0.0
_camera_active_lock = threading.Lock()


def _beat_watchdog_if_main() -> None:
    if threading.current_thread() is threading.main_thread():
        watchdog.beat()


def publish_camera_frame(jpeg_bytes: bytes, active_sec: float = 15.0) -> None:
    global _latest_camera_jpeg, _latest_camera_time, _camera_active_until
    with _camera_active_lock:
        _latest_camera_jpeg = jpeg_bytes
        _latest_camera_time = time.time()
        _camera_active_until = max(_camera_active_until, _latest_camera_time + active_sec)


def is_camera_active() -> bool:
    """True while a capture is in progress or a frame was taken in the last minute."""
    with _camera_active_lock:
        now = time.time()
        return now < _camera_active_until or (_latest_camera_jpeg is not None and now - _latest_camera_time < 60.0)


def get_camera_frame_bytes() -> bytes | None:
    with _camera_active_lock:
        return _latest_camera_jpeg


def _is_blank(gray) -> bool:
    """True if the frame is too dark or too uniform to be worth describing.

    Guards against sending covered-lens, unlit-room, or garbage frames to
    Claude. `gray` is a single-channel uint8 image.
    """
    import numpy as np
    mean = float(np.mean(gray))
    std = float(np.std(gray))
    # Dark frame, or near-flat frame (no detail) -> treat as blank.
    return mean < config.CAMERA_MIN_BRIGHTNESS or std < 8.0


_rate_lock = threading.Lock()


def _rate_limited() -> bool:
    """True if we've already hit the per-hour vision-call ceiling.

    A backstop independent of the trigger/cooldown so a noisy sensor can't run
    away with the API budget. Prunes timestamps older than one hour.
    """
    now = time.time()
    cutoff = now - 3600.0
    with _rate_lock:
        _call_times[:] = [t for t in _call_times if t >= cutoff]
        if len(_call_times) >= config.CAMERA_MAX_PER_HOUR:
            return True
        _call_times.append(now)
    return False


def _format_accepted_names(matches) -> tuple[str | None, list[str]]:
    """Order distinct accepted FaceMatch names with owner first, returning `(primary, extras)`."""
    seen_low: set[str] = set()
    ordered: list[str] = []
    # Prioritize owner as primary, then highest score descending.
    accepted = sorted(
        (m for m in (matches or []) if getattr(m, "accepted", False) and m.name),
        key=lambda m: (not config.is_owner_name(m.name), -float(getattr(m, "score", 0.0))),
    )
    for m in accepted:
        low = m.name.lower()
        if low not in seen_low:
            seen_low.add(low)
            ordered.append(m.name)
    if not ordered:
        return None, []
    return ordered[0], ordered[1:]


def _get_vision_prompt(
    detected_name: str | None = None,
    *,
    extra_names: list[str] | None = None,
) -> tuple[str, str]:
    is_owner = config.is_owner_name(detected_name)
    extras = [n for n in (extra_names or []) if n and n != detected_name]
    if config.get_personality_key() == "jax":
        sys_prompt = (
            config.SYSTEM_PROMPT
            + "\n\nCRITICAL PERSONALITY OVERRIDE: You are Jax, a warm, joyful, loyal Golden Retriever. "
            "Describe what you see in front of you in 1-2 happy, enthusiastic sentences as a dog companion. "
            "NEVER use Sci-Fi or Tech-Priest jargon such as 'optical array', 'vestments', 'physiognomy', 'this unit', 'cogitators', 'auspex', 'telemetry', or 'servant of the Omnissiah'."
        )
        if detected_name and is_owner:
            if extras:
                prefix = f"[Recognized your owner and best friend '{detected_name}', along with your friend(s): {', '.join(extras)}] "
            else:
                prefix = f"[Recognized your owner and best friend '{detected_name}'] "
        elif detected_name:
            if extras:
                prefix = f"[Recognized your friends: {', '.join([detected_name] + extras)}] "
            else:
                prefix = f"[Recognized your friend '{detected_name}'] "
        else:
            prefix = ""
        user_prompt = prefix + "Describe who or what you see in 1 or 2 joyful, eager sentences as Jax. Be specific about what they are wearing or doing. No stage directions or asterisks."
    else:
        sys_prompt = config.SYSTEM_PROMPT
        if detected_name and is_owner:
            if extras:
                prefix = f"[Biometric Auspex: Identified visage of master '{detected_name}' alongside registered visitor(s): {', '.join(extras)}] "
            else:
                prefix = f"[Biometric Auspex: Identified visage of master '{detected_name}'] "
        elif detected_name:
            if extras:
                prefix = f"[Biometric Auspex: Identified registered visitors: {', '.join([detected_name] + extras)}] "
            else:
                prefix = f"[Biometric Auspex: Identified registered visitor '{detected_name}'] "
        else:
            prefix = ""
        user_prompt = prefix + f"You have captured visual telemetry. Describe in one or two sentences what or who you observe, staying in character as {config.SKULL_NAME}. No stage directions, no asterisks."
    return sys_prompt, user_prompt


def _ask_vision(
    jpeg_bytes: bytes,
    detected_name: str | None = None,
    *,
    extra_names: list[str] | None = None,
) -> str:
    from core import llm
    sys_prompt, user_prompt = _get_vision_prompt(detected_name, extra_names=extra_names)
    fast_model = getattr(config, "CLAUDE_FAST_MODEL", None) or None
    return llm.vision(sys_prompt, jpeg_bytes, user_prompt, max_tokens=150, model=fast_model)


def _run_observation(jpeg_bytes: bytes) -> None:
    # Deprecated fallback since observations now run face_rec in main thread
    from core import display as _display
    _display.set_targeting(True)
    try:
        text = _ask_vision(jpeg_bytes)
        print(f"[camera] {text}")
        announcements.announce(text, priority=announcements.OBSERVATION, source="camera")
    except Exception as e:
        print(f"[camera] Vision error: {e}")
    finally:
        _display.set_targeting(False)


def _apply_90_rotation(frame):
    """Apply lossless 90/180/270 degree orientation rotation only (no affine warp)."""
    if frame is None:
        return None
    import cv2
    rot = config.CAMERA_ROTATION % 360
    if rot == 90:
        frame = cv2.rotate(frame, cv2.ROTATE_90_CLOCKWISE)
    elif rot == 180:
        frame = cv2.rotate(frame, cv2.ROTATE_180)
    elif rot == 270:
        frame = cv2.rotate(frame, cv2.ROTATE_90_COUNTERCLOCKWISE)
    return frame


def _apply_fine_rotation(frame):
    """Apply CAMERA_FINE_ROTATION for human-viewable display/vision JPEGs only.

    Face detection (YuNet) and 5-point alignment (alignCrop) run BEFORE this warp
    so recognition never suffers double-interpolation blur or clipped corners.
    """
    if frame is None:
        return None
    fine_rot = getattr(config, "CAMERA_FINE_ROTATION", 0.0)
    if abs(fine_rot) > 0.01:
        import cv2
        h, w = frame.shape[:2]
        center = (w // 2, h // 2)
        M = cv2.getRotationMatrix2D(center, fine_rot, 1.0)
        frame = cv2.warpAffine(frame, M, (w, h), flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_CONSTANT, borderValue=(0, 0, 0))
    return frame


def _apply_rotation(frame):
    """Apply both 90-degree orientation and fine tilt rotation."""
    return _apply_fine_rotation(_apply_90_rotation(frame))


def _downscale_for_vision(frame, max_dim: int | None = None):
    """Downscale `frame` so its longest edge is <= `max_dim` (preserving aspect ratio)."""
    if frame is None:
        return None
    limit = int(max_dim if max_dim is not None else getattr(config, "CAMERA_VISION_MAX_DIM", 640))
    if limit <= 0:
        return frame
    h, w = frame.shape[:2]
    longest = max(h, w)
    if longest <= limit:
        return frame
    import cv2
    scale = limit / float(longest)
    new_w = max(1, int(round(w * scale)))
    new_h = max(1, int(round(h * scale)))
    return cv2.resize(frame, (new_w, new_h), interpolation=cv2.INTER_AREA)


def _encode_display_jpeg(frame, *, quality: int = 75, max_dim: int | None = None) -> bytes | None:
    """Downscale first (4x cheaper warp), apply fine tilt, and JPEG-encode for Vision / Web."""
    if frame is None:
        return None
    import cv2
    sized = _downscale_for_vision(frame, max_dim=max_dim)
    upright = _apply_fine_rotation(sized)
    ok, buf = cv2.imencode(".jpg", upright, [cv2.IMWRITE_JPEG_QUALITY, int(quality)])
    return buf.tobytes() if ok else None


def _rotated_bbox_to_sensor_window(
    bbox: tuple[int, int, int, int],
    rotated_shape: tuple[int, ...],
    rotation_deg: int,
    scaler_crop: tuple[int, int, int, int],
    *,
    margin_ratio: float = 0.20,
) -> tuple[int, int, int, int] | None:
    """Map a face `(x, y, bw, bh)` from the 90°-rotated frame back to sensor `AfWindows` coords.

    Inverse of `_apply_90_rotation`:
      - rot == 0:   src = dst
      - rot == 90:  dst = ROTATE_90_CLOCKWISE       -> sx = dy,         sy = W_r - 1 - dx
      - rot == 180: dst = ROTATE_180                -> sx = W_r - 1-dx, sy = H_r - 1 - dy
      - rot == 270: dst = ROTATE_90_COUNTERCLOCKWISE -> sx = H_r - 1-dy, sy = dx
    """
    if not bbox or len(bbox) < 4 or not rotated_shape or len(rotated_shape) < 2:
        return None
    h_r, w_r = int(rotated_shape[0]), int(rotated_shape[1])
    if h_r <= 0 or w_r <= 0:
        return None
    cx, cy, cw, ch = (int(v) for v in scaler_crop)
    if cw <= 0 or ch <= 0:
        return None

    x, y, bw, bh = (float(v) for v in bbox[:4])
    if bw <= 0 or bh <= 0:
        return None
    x1 = max(0.0, min(float(w_r), x))
    y1 = max(0.0, min(float(h_r), y))
    x2 = max(x1 + 1.0, min(float(w_r), x + bw))
    y2 = max(y1 + 1.0, min(float(h_r), y + bh))

    rot = int(rotation_deg) % 360
    if rot == 90:
        w_s, h_s = float(h_r), float(w_r)
        sx1, sx2 = y1, y2
        sy1, sy2 = float(w_r) - x2, float(w_r) - x1
    elif rot == 180:
        w_s, h_s = float(w_r), float(h_r)
        sx1, sx2 = float(w_r) - x2, float(w_r) - x1
        sy1, sy2 = float(h_r) - y2, float(h_r) - y1
    elif rot == 270:
        w_s, h_s = float(h_r), float(w_r)
        sx1, sx2 = float(h_r) - y2, float(h_r) - y1
        sy1, sy2 = x1, x2
    else:
        w_s, h_s = float(w_r), float(h_r)
        sx1, sx2 = x1, x2
        sy1, sy2 = y1, y2

    # Expand slightly around the face so PDAF/contrast AF covers both eyes and brow cleanly.
    pad_x = (sx2 - sx1) * margin_ratio
    pad_y = (sy2 - sy1) * margin_ratio
    nx1 = max(0.0, (sx1 - pad_x) / w_s)
    nx2 = min(1.0, (sx2 + pad_x) / w_s)
    ny1 = max(0.0, (sy1 - pad_y) / h_s)
    ny2 = min(1.0, (sy2 + pad_y) / h_s)

    wx = cx + int(round(nx1 * cw))
    wy = cy + int(round(ny1 * ch))
    ww = max(min(64, cw), int(round((nx2 - nx1) * cw)))
    wh = max(min(64, ch), int(round((ny2 - ny1) * ch)))

    # Clamp strictly inside scaler_crop
    wx = max(cx, min(cx + cw - ww, wx))
    wy = max(cy, min(cy + ch - wh, wy))
    return (wx, wy, ww, wh)


def _select_full_fov_sensor_mode(picam2, target_w: int, target_h: int) -> tuple[int, int] | None:
    """Pick the smallest full-FoV sensor mode >= `(target_w, target_h)` to avoid 1.5x IMX708 crop."""
    try:
        pa = picam2.camera_properties.get("PixelArraySize")
        modes = getattr(picam2, "sensor_modes", None) or []
        if not pa or not modes:
            return None
        pa_w, pa_h = int(pa[0]), int(pa[1])
        full_fov = []
        for m in modes:
            sz = m.get("size")
            crop = m.get("crop_limits")
            if not sz or len(sz) < 2 or not crop or len(crop) < 4:
                continue
            mw, mh = int(sz[0]), int(sz[1])
            cw, ch = int(crop[2]), int(crop[3])
            if mw >= target_w and mh >= target_h and cw >= 0.95 * pa_w and ch >= 0.95 * pa_h:
                full_fov.append((mw * mh, (mw, mh)))
        if not full_fov:
            return None
        full_fov.sort(key=lambda item: item[0])
        return full_fov[0][1]
    except Exception:
        return None


_CAMERA_IDLE_STOP_SECS = 30.0  # stop the sensor after this long without a capture
_CAMERA_WARMUP_MAX_FRAMES = 45  # safety cap so CAMERA_AE_WARMUP_SECS governs warmup
_AF_TIMEOUT_SECS = 2.5          # hard timeout on non-blocking autofocus_cycle()
_SPACED_CAPTURE_COUNT = 3
_SPACED_CAPTURE_GAP_SECS = 0.18

_focus_face_fn = None
_reset_focus_fn = None


def _open_backend():
    """Set up a frame source and return (read, close).

    read() -> a BGR uint8 frame (numpy array) or None on failure.
    close() releases the device.

    Prefers picamera2 (Pi Camera Module 3 / IMX708); falls back to
    cv2.VideoCapture on non-Pi dev hosts. Returns None if no camera can be opened.
    """
    global _focus_face_fn, _reset_focus_fn
    sys_dist = "/usr/lib/python3/dist-packages"
    if os.path.exists(sys_dist) and sys_dist not in sys.path:
        sys.path.append(sys_dist)

    try:
        from picamera2 import Picamera2
    except ImportError:
        _focus_face_fn = None
        _reset_focus_fn = None
        return _open_cv2_backend()

    try:
        from libcamera import controls as libcam_controls
    except Exception:
        libcam_controls = None

    cap_w = int(getattr(config, "CAMERA_CAPTURE_WIDTH", 1280))
    cap_h = int(getattr(config, "CAMERA_CAPTURE_HEIGHT", 720))

    picam2 = None
    try:
        picam2 = Picamera2()
        avail = getattr(picam2, "camera_controls", {}) or {}
        pa = picam2.camera_properties.get("PixelArraySize", (4608, 2592))
        default_crop = (0, 0, int(pa[0]), int(pa[1]))

        ctrl: dict[str, Any] = {}
        max_fd = max(16666, int(getattr(config, "CAMERA_MAX_FRAME_DURATION_US", 40000)))
        if "FrameDurationLimits" in avail:
            ctrl["FrameDurationLimits"] = (16666, max_fd)
        if libcam_controls is not None:
            if "AeExposureMode" in avail and hasattr(libcam_controls, "AeExposureModeEnum"):
                ctrl["AeExposureMode"] = libcam_controls.AeExposureModeEnum.Short
            if "AfMode" in avail and hasattr(libcam_controls, "AfModeEnum"):
                ctrl["AfMode"] = libcam_controls.AfModeEnum.Auto
            if "AfSpeed" in avail and hasattr(libcam_controls, "AfSpeedEnum"):
                ctrl["AfSpeed"] = libcam_controls.AfSpeedEnum.Fast

        sensor_size = _select_full_fov_sensor_mode(picam2, cap_w, cap_h)
        cfg_kwargs: dict[str, Any] = {
            "main": {"size": (cap_w, cap_h), "format": "RGB888"},
        }
        if sensor_size is not None:
            cfg_kwargs["sensor"] = {"output_size": sensor_size}
        if ctrl:
            cfg_kwargs["controls"] = ctrl

        try:
            picam2.configure(picam2.create_preview_configuration(**cfg_kwargs))
        except Exception as cfg_err:
            print(f"[camera] Full picamera2 config rejected ({cfg_err}) — retrying plain main-only config.")
            sensor_size = None
            picam2.configure(picam2.create_preview_configuration(main={"size": (cap_w, cap_h), "format": "RGB888"}))
        picam2.start()
        print(
            f"[camera] Frame source: picamera2 / IMX708 {cap_w}x{cap_h} RGB888"
            f"{f' (full-FoV sensor {sensor_size[0]}x{sensor_size[1]})' if sensor_size else ''}"
        )
    except Exception as e:
        print(f"[camera] picamera2 initialization failed: {e} — falling back to cv2")
        if picam2 is not None:
            try:
                picam2.close()
            except Exception:
                pass
        _focus_face_fn = None
        _reset_focus_fn = None
        return _open_cv2_backend()

    # Keep the Picamera2 object (re-acquiring the camera is what corrupts libcamera's
    # state), but stop the sensor/ISP when idle: frames are only needed occasionally,
    # and streaming 24/7 kept the sensor, ISP and 3A threads busy for nothing.
    cam: dict[str, Any] = {
        "running": True,
        "last_use": time.monotonic(),
        "closed": False,
        "scaler_crop": default_crop,
        "last_af": 0.0,
        "needs_warmup": True,
    }
    cam_lock = threading.Lock()
    closed_evt = threading.Event()

    ae_converged_val = None
    if libcam_controls is not None and hasattr(libcam_controls, "AeStateEnum"):
        ae_converged_val = int(libcam_controls.AeStateEnum.Converged)

    def _warmup_ae_locked() -> None:
        """Poll frames until libcamera AE converges (AeState=Converged) or warmup cap hits."""
        warmup_secs = max(0.1, float(getattr(config, "CAMERA_AE_WARMUP_SECS", 1.0)))
        deadline = time.monotonic() + warmup_secs
        frames_seen = 0
        while frames_seen < _CAMERA_WARMUP_MAX_FRAMES:
            req = picam2.capture_request()
            try:
                md = req.get_metadata() or {}
            finally:
                req.release()
            frames_seen += 1
            sc = md.get("ScalerCrop")
            if sc and len(sc) >= 4:
                cam["scaler_crop"] = tuple(int(v) for v in sc[:4])
            ae_state = md.get("AeState")
            ae_locked = md.get("AeLocked")
            converged = (
                (ae_converged_val is not None and ae_state == ae_converged_val)
                or (ae_state is None and ae_locked is True)
            )
            if converged or time.monotonic() >= deadline:
                break
        cam["needs_warmup"] = False

    def _idle_stopper():
        while not closed_evt.wait(5.0):
            with cam_lock:
                if cam["closed"]:
                    return
                if cam["running"] and time.monotonic() - cam["last_use"] > _CAMERA_IDLE_STOP_SECS:
                    try:
                        picam2.stop()
                        cam["running"] = False
                        cam["needs_warmup"] = True
                        print("[camera] Idle — sensor stopped until the next capture.")
                    except Exception as e:
                        print(f"[camera] Could not stop idle sensor: {e}")

    threading.Thread(target=_idle_stopper, daemon=True, name="camera-idle").start()

    def read():
        with cam_lock:
            if cam["closed"]:
                return None
            try:
                if not cam["running"]:
                    picam2.start()
                    cam["running"] = True
                    cam["needs_warmup"] = True
                if cam["needs_warmup"]:
                    _warmup_ae_locked()
                req = picam2.capture_request()
                try:
                    arr = req.make_array("main")
                    md = req.get_metadata() or {}
                finally:
                    req.release()
                sc = md.get("ScalerCrop")
                if sc and len(sc) >= 4:
                    cam["scaler_crop"] = tuple(int(v) for v in sc[:4])
                cam["last_use"] = time.monotonic()
                if arr is None:
                    return None
                return _apply_90_rotation(arr)
            except Exception as e:
                print(f"[camera] Read error: {e}")
                return None

    def focus_face(
        bbox: tuple[int, int, int, int],
        rotated_shape: tuple[int, ...],
        *,
        force: bool = False,
        blurry: bool = False,
    ) -> bool:
        if libcam_controls is None or "AfMode" not in avail or "AfWindows" not in avail:
            return False
        with cam_lock:
            if cam["closed"]:
                return False
            cooldown = float(getattr(config, "CAMERA_AF_COOLDOWN_SECS", 30.0))
            eff_cooldown = min(cooldown, 5.0) if blurry else cooldown
            if not force and cam["last_af"] > 0.0 and (time.monotonic() - cam["last_af"]) < eff_cooldown:
                return False
            try:
                if not cam["running"]:
                    picam2.start()
                    cam["running"] = True
                    _warmup_ae_locked()
                win = _rotated_bbox_to_sensor_window(
                    bbox, rotated_shape, config.CAMERA_ROTATION, cam["scaler_crop"]
                )
                if win is None:
                    return False
                af_ctrl: dict[str, Any] = {
                    "AfMode": libcam_controls.AfModeEnum.Auto,
                    "AfWindows": [win],
                }
                if "AfMetering" in avail and hasattr(libcam_controls, "AfMeteringEnum"):
                    af_ctrl["AfMetering"] = libcam_controls.AfMeteringEnum.Windows
                if "AfSpeed" in avail and hasattr(libcam_controls, "AfSpeedEnum"):
                    af_ctrl["AfSpeed"] = libcam_controls.AfSpeedEnum.Fast
                picam2.set_controls(af_ctrl)
                t0 = time.monotonic()
                if hasattr(picam2, "wait"):
                    try:
                        job = picam2.autofocus_cycle(wait=False)
                        ok = bool(picam2.wait(job, timeout=_AF_TIMEOUT_SECS))
                    except TypeError:
                        ok = bool(picam2.autofocus_cycle())
                    except TimeoutError:
                        print(f"[camera] Face AF timed out after {_AF_TIMEOUT_SECS:.1f}s")
                        ok = False
                else:
                    ok = bool(picam2.autofocus_cycle())
                dt_ms = (time.monotonic() - t0) * 1000.0
                cam["last_af"] = time.monotonic()
                cam["last_use"] = cam["last_af"]
                lens = None
                try:
                    lens = (picam2.capture_metadata() or {}).get("LensPosition")
                except Exception:
                    pass
                lens_s = f" lens={float(lens):.2f}" if lens is not None else ""
                print(f"[camera] Face AF cycle: ok={ok} ({dt_ms:.0f}ms{lens_s}, win={win})")
                return ok
            except Exception as e:
                print(f"[camera] Face AF error: {e}")
                return False

    def reset_focus_to_scene() -> None:
        """Reset lens from close-up face focus back to ~1 m hyperfocal default on scene captures."""
        if libcam_controls is None or "AfMode" not in avail or "LensPosition" not in avail:
            return
        with cam_lock:
            if cam["closed"] or not cam["running"] or cam["last_af"] == 0.0:
                return
            try:
                picam2.set_controls({
                    "AfMode": libcam_controls.AfModeEnum.Manual,
                    "LensPosition": 1.0,
                })
                cam["last_af"] = 0.0
            except Exception:
                pass

    def close():
        cam["closed"] = True
        closed_evt.set()
        with cam_lock:
            try:
                picam2.stop()
            except Exception:
                pass
            try:
                picam2.close()
            except Exception:
                pass

    _focus_face_fn = focus_face
    _reset_focus_fn = reset_focus_to_scene
    return read, close


def _open_cv2_backend():
    import cv2
    cap = cv2.VideoCapture(config.CAMERA_DEVICE_INDEX)
    if not cap.isOpened():
        print(f"[camera] Could not open device {config.CAMERA_DEVICE_INDEX} — vision disabled")
        return None
    cap_w = int(getattr(config, "CAMERA_CAPTURE_WIDTH", 1280))
    cap_h = int(getattr(config, "CAMERA_CAPTURE_HEIGHT", 720))
    try:
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, cap_w)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, cap_h)
    except Exception:
        pass
    print(f"[camera] Frame source: cv2 / device {config.CAMERA_DEVICE_INDEX}")

    def read():
        ret, frame = cap.read()
        if not ret or frame is None:
            return None
        return _apply_90_rotation(frame)

    def close():
        try:
            cap.release()
        except Exception:
            pass

    return read, close


def focus_on_face(
    bbox: tuple[int, int, int, int],
    rotated_shape: tuple[int, ...],
    *,
    force: bool = False,
    blurry: bool = False,
) -> bool:
    """Trigger face-targeted AF on the active camera backend if supported (no-op on cv2)."""
    fn = _focus_face_fn
    if fn is None:
        return False
    with _camera_lock:
        return bool(fn(bbox, rotated_shape, force=force, blurry=blurry))


def reset_focus_to_scene() -> None:
    """Reset lens back to ~1 m hyperfocal default after a prior close-up face focus."""
    fn = _reset_focus_fn
    if fn is None:
        return
    with _camera_lock:
        fn()


def _capture_spaced_frames(
    read,
    *,
    count: int = _SPACED_CAPTURE_COUNT,
    spacing_secs: float = _SPACED_CAPTURE_GAP_SECS,
    retry_empty: bool = False,
    allow_face_af: bool = True,
) -> tuple[list[Any], dict[int, list[Any]], bool]:
    """Capture 1 to `count` spaced frames for best-of-N face recognition.

    Returns `(frames, prefetched_faces, all_blank)`.
    - Exits immediately on a blank/dark frame (0 extra delay).
    - When a face is found, runs targeted AF once if blurry or cooldown elapsed,
      then captures remaining frames spaced ~180 ms apart (never a tight burst).
    - When no face is found and `retry_empty=False`, returns `[frame1]` at once
      so general scene vision ("what do you see?") pays zero extra delay.
    """
    import cv2
    from core import face_rec

    with _camera_lock:
        first = read()
    if first is None:
        return [], {}, False

    gray0 = cv2.cvtColor(first, cv2.COLOR_BGR2GRAY)
    if _is_blank(gray0):
        return [first], {}, True

    frames = [first]
    faces0 = face_rec.detect_faces(first, score_threshold=0.6)
    prefetched: dict[int, list[Any]] = {0: faces0}

    if not faces0:
        if retry_empty and count > 1:
            time.sleep(spacing_secs)
            with _camera_lock:
                second = read()
            if second is not None and not _is_blank(cv2.cvtColor(second, cv2.COLOR_BGR2GRAY)):
                faces1 = face_rec.detect_faces(second, score_threshold=0.6)
                frames.append(second)
                prefetched[1] = faces1
                if faces1 and count >= 3:
                    if allow_face_af:
                        bbox1 = face_rec._bbox_from_row(second, faces1[0])
                        _, m1 = face_rec.assess_face_quality(second, faces1[0], min_iod=0.0, min_sharpness=0.0)
                        focus_on_face(bbox1, second.shape, blurry=(m1.get("sharpness", 0.0) < 18.0))
                    time.sleep(spacing_secs)
                    with _camera_lock:
                        third = read()
                    if third is not None and not _is_blank(cv2.cvtColor(third, cv2.COLOR_BGR2GRAY)):
                        frames.append(third)
        if not any(prefetched.values()):
            reset_focus_to_scene()
        return frames, prefetched, False

    if allow_face_af:
        bbox0 = face_rec._bbox_from_row(first, faces0[0])
        _, m0 = face_rec.assess_face_quality(first, faces0[0], min_iod=0.0, min_sharpness=0.0)
        focus_on_face(bbox0, first.shape, blurry=(m0.get("sharpness", 0.0) < 18.0))

    for _ in range(max(0, count - 1)):
        time.sleep(spacing_secs)
        with _camera_lock:
            nxt = read()
        if nxt is None:
            continue
        if _is_blank(cv2.cvtColor(nxt, cv2.COLOR_BGR2GRAY)):
            continue
        frames.append(nxt)

    return frames, prefetched, False


def _capture_and_observe(read, reason: str) -> None:
    """Grab spaced frames, pick sharpest for face ID, and describe the scene.

    Cooldown is the caller's responsibility (set before this runs) so even a
    blank/rate-limited trigger still resets it and we don't hammer the sensor.
    """
    from core import face_rec

    frames, prefetched, is_blank = _capture_spaced_frames(read, retry_empty=False, allow_face_af=True)
    if not frames:
        return
    if is_blank:
        print(f"[camera] {reason} but frame is blank/dark — skipping vision")
        return
    if _rate_limited():
        print("[camera] Per-hour vision-call limit reached — skipping")
        return

    chosen_frame, matches, _face_found = face_rec.recognize_best_of_frames(frames, prefetched_faces=prefetched)
    if chosen_frame is None:
        chosen_frame = frames[0]
    detected_name, extra_names = _format_accepted_names(matches)
    if detected_name and not extra_names and len(matches) == 1 and matches[0].accepted:
        try:
            from core import identity
            identity.record_face_seen(detected_name)
        except Exception:
            pass

    print(f"[camera] {reason} — querying vision (biometrics: {detected_name}{f' +{extra_names}' if extra_names else ''})")
    jpeg = _encode_display_jpeg(chosen_frame, quality=75)
    if jpeg is None:
        return
    publish_camera_frame(jpeg, 5.0)

    from core import display as _display
    _display.set_targeting(True)
    try:
        text = _ask_vision(jpeg, detected_name, extra_names=extra_names)
        print(f"[camera] {text}")
        announcements.announce(text, priority=announcements.OBSERVATION, source="camera")
    except Exception as e:
        print(f"[camera] Vision error: {e}")
    finally:
        _display.set_targeting(False)


def _proximity_trigger_loop(read) -> None:
    """Fire vision whenever a target comes within PROXIMITY_THRESHOLD_CM."""
    global _last_observation_time
    print("[camera] Proximity-triggered vision active (VL53L1X)")
    while proximity.available():
        time.sleep(config.PROXIMITY_POLL_INTERVAL)
        cm = proximity.read_cm()
        if cm is None:
            continue
        now = time.time()
        if (cm <= config.PROXIMITY_THRESHOLD_CM
                and now - _last_observation_time >= config.CAMERA_COOLDOWN):
            _last_observation_time = now
            _capture_and_observe(read, f"Proximity {cm:.0f}cm")


def _motion_trigger_loop(read) -> None:
    """Fallback: fire vision on frame-difference motion above the threshold."""
    global _last_observation_time
    import cv2
    import numpy as np

    print("[camera] Motion-triggered vision active (frame differencing)")
    with _camera_lock:
        frame = read()
    if frame is None:
        return
    # Downscale to <=640 px so CAMERA_MOTION_THRESHOLD stays calibrated across 720p/480p.
    small = _downscale_for_vision(frame, max_dim=640)
    prev_gray = cv2.GaussianBlur(cv2.cvtColor(small, cv2.COLOR_BGR2GRAY), (21, 21), 0)

    while True:
        time.sleep(0.1)
        with _camera_lock:
            frame = read()
        if frame is None:
            continue

        small = _downscale_for_vision(frame, max_dim=640)
        gray = cv2.GaussianBlur(cv2.cvtColor(small, cv2.COLOR_BGR2GRAY), (21, 21), 0)
        if gray.shape != prev_gray.shape:
            prev_gray = gray
            continue
        diff = cv2.absdiff(prev_gray, gray)
        _, thresh = cv2.threshold(diff, 25, 255, cv2.THRESH_BINARY)
        motion_score = int(np.sum(thresh) // 255)
        prev_gray = gray

        now = time.time()
        if (motion_score >= config.CAMERA_MOTION_THRESHOLD
                and now - _last_observation_time >= config.CAMERA_COOLDOWN):
            _last_observation_time = now
            _capture_and_observe(read, f"Motion (score={motion_score})")


def _vision_loop() -> None:
    global _read_frame_fn
    backend = get_camera_backend()
    if backend is None:
        return
    read, _ = backend
    _read_frame_fn = read
    try:
        use_proximity = proximity.start()
        if use_proximity:
            _proximity_trigger_loop(read)
            if not proximity.available():
                print("[camera] Proximity sensor failed. Falling back to motion detection.")
                use_proximity = False

        if not use_proximity:
            _motion_trigger_loop(read)
    finally:
        _read_frame_fn = None


def start() -> None:
    """Start background vision triggering. No-op (disabled per user request;
    camera now runs strictly on-demand when queried)."""
    pass


_backend_lock = threading.Lock()
_shared_backend: tuple[Any, Any] | None = None


def get_camera_backend() -> tuple[Any, Any] | None:
    """Return a shared, persistent camera backend (read_fn, close_fn).

    Keeps the Picamera2 / OpenCV device initialized to avoid repeated libcamera
    state machine corruption (Running -> acquire error) and file descriptor leaks.
    """
    global _shared_backend
    with _backend_lock:
        if _shared_backend is None:
            _shared_backend = _open_backend()
        return _shared_backend


def release_camera_backend() -> None:
    """Close and release the shared camera device on process exit."""
    global _shared_backend, _focus_face_fn, _reset_focus_fn
    with _backend_lock:
        _focus_face_fn = None
        _reset_focus_fn = None
        if _shared_backend is not None:
            _, close_fn = _shared_backend
            try:
                close_fn()
            except Exception:
                pass
            _shared_backend = None


atexit.register(release_camera_backend)


def capture_still() -> tuple[bytes | None, str]:
    """Grab one fresh frame and publish it, without asking the vision model.

    This is what the web remote's snapshot button runs: the point is to see
    through the optic now, not to spend a vision call describing it. Returns
    (jpeg_bytes, reason) — the bytes are None when the reason explains why.
    """
    if not config.CAMERA_ENABLED:
        return None, "The camera interface is disabled in configuration."

    backend = get_camera_backend()
    if backend is None:
        return None, "No camera backend could be initialized."
    read, _ = backend

    import cv2
    from core import display as _display

    # The eye shows a targeting sweep while the sensor wakes and settles, so
    # anyone in the room can see the skull is looking.
    _display.set_targeting(True)
    try:
        with _camera_lock:
            frame = read()
        if frame is None:
            return None, "The optic returned no frame."
        if _is_blank(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)):
            print("[camera] Snapshot frame appears blank/dark (low ambient light or covered lens).")
        data = _encode_display_jpeg(frame, quality=85)
        if data is None:
            return None, "The frame could not be encoded."
        publish_camera_frame(data, 5.0)
        return data, "ok"
    except Exception as e:
        print(f"[camera] Snapshot failed: {e}")
        return None, f"Snapshot failed: {e}"
    finally:
        _display.set_targeting(False)


def capture_on_demand() -> str:
    """Capture spaced frame(s), identify all visible registered faces, and describe the scene."""
    if not config.CAMERA_ENABLED:
        return "Camera interface is disabled in configuration."

    backend = get_camera_backend()
    if backend is None:
        return "No camera backend could be initialized."
    read, _ = backend

    from core import display as _display
    from core import face_rec

    _display.set_targeting(True)
    try:
        frames, prefetched, is_blank = _capture_spaced_frames(read, retry_empty=False, allow_face_af=True)
        if not frames:
            return "Failed to capture frame from camera."
        if is_blank:
            return "The optic sees only darkness or an obstructed lens."

        chosen_frame, matches, _face_found = face_rec.recognize_best_of_frames(frames, prefetched_faces=prefetched)
        if chosen_frame is None:
            chosen_frame = frames[0]
        detected_name, extra_names = _format_accepted_names(matches)
        if detected_name and not extra_names and len(matches) == 1 and matches[0].accepted:
            try:
                from core import identity
                identity.record_face_seen(detected_name)
            except Exception:
                pass

        jpeg = _encode_display_jpeg(chosen_frame, quality=75)
        if jpeg is None:
            return "Failed to encode captured frame."
        publish_camera_frame(jpeg, 5.0)
        desc = _ask_vision(jpeg, detected_name, extra_names=extra_names)
        return desc
    except Exception as e:
        return f"Failed to capture or describe image: {e}"
    finally:
        _display.set_targeting(False)


def _enrollment_stage_prompts() -> list[tuple[str, int, str]]:
    """Return `(stage_name, target_frames, spoken_cue)` for guided multi-pose enrollment."""
    if config.get_personality_key() == "jax":
        return [
            ("center", 4, "Look right at my camera!"),
            ("turn", 3, "Now turn your head slightly to the left, then slightly to the right!"),
            ("natural", 3, "Last few—give me a natural look, or adjust glasses if you wear them!"),
        ]
    return [
        ("center", 4, "Fix thy gaze squarely upon my ocular lens."),
        ("turn", 3, "Turn thy visage slightly to the left, then slightly to the right."),
        ("natural", 3, "Final impressions—hold a natural angle, or adjust eyewear if worn."),
    ]


def _speak_enrollment_cue(text: str) -> None:
    """Speak a short guided pose cue during live face enrollment (no-op under pytest)."""
    if not text:
        return
    if "pytest" in sys.modules or os.getenv("PYTEST_CURRENT_TEST"):
        return
    try:
        from core import audio, tts
        wav = tts.synthesize(text)
        audio.play_wav_bytes(wav, output_device=config.VOICE_OUTPUT_DEVICE)
    except Exception as e:
        print(f"[camera] Enrollment cue TTS error: {e}")


def register_face(name: str) -> str:
    """Guided multi-pose quality-gated raw facial capture into staging dir, atomic swap & train.

    Saves full-resolution 90-degree-rotated (un-warped) sensor frames across frontal,
    slight yaw, and natural poses so single-pass alignCrop() and future embedders can
    re-embed without re-enrollment. Keeps existing profile intact on capture OR train failure.
    """
    name = config.canonical_identity_name(name)
    if not name:
        return "Invalid name for visage calibration: letters, digits, spaces, hyphens and apostrophes only."
    if not config.CAMERA_ENABLED:
        return "Camera interface is disabled in configuration."

    backend = get_camera_backend()
    if backend is None:
        return "No camera backend could be initialized for visage calibration."
    read, _ = backend

    import cv2
    from core import display as _display
    from core import face_rec, sfx

    face_rec.FACES_DIR.mkdir(parents=True, exist_ok=True)
    target_dir = face_rec.FACES_DIR / name
    staging_dir: pathlib.Path | None = pathlib.Path(
        tempfile.mkdtemp(prefix=f".staging_{name}_", dir=str(face_rec.FACES_DIR))
    )
    backup_dir: pathlib.Path | None = None
    swapped = False

    print(f"[camera] Guided multi-pose visage calibration started for: {name}")
    captured_count = 0
    pose_counts: dict[str, int] = {"center": 0, "left": 0, "right": 0}
    rejected_reasons: list[str] = []
    af_triggered = False

    config.COGITATION_SUSPENDED = True
    _display.set_targeting(True)
    try:
        stages = _enrollment_stage_prompts()
        for stage_name, stage_goal, cue in stages:
            _speak_enrollment_cue(cue)
            stage_got = 0
            turn_soft_skips = 0
            # Give each stage generous attempts (goal + 4) while bounding total duration.
            max_attempts = stage_goal + 4
            for _ in range(max_attempts):
                if stage_got >= stage_goal or captured_count >= 10:
                    break
                _beat_watchdog_if_main()
                time.sleep(0.45)
                with _camera_lock:
                    frame = read()
                if frame is None:
                    continue

                jpeg = _encode_display_jpeg(frame, quality=75)
                if jpeg is not None:
                    publish_camera_frame(jpeg, 5.0)

                gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
                if _is_blank(gray):
                    rejected_reasons.append("blank_dark")
                    continue

                faces = face_rec.detect_faces(frame, score_threshold=0.6)
                if not faces:
                    rejected_reasons.append("no_face")
                    continue

                # Focus once on the subject's face at the beginning of enrollment.
                if not af_triggered:
                    af_triggered = True
                    bbox0 = face_rec._bbox_from_row(frame, faces[0])
                    if focus_on_face(bbox0, frame.shape, force=True):
                        with _camera_lock:
                            refocused = read()
                        if refocused is not None:
                            ref_faces = face_rec.detect_faces(refocused, score_threshold=0.6)
                            if ref_faces:
                                frame = refocused
                                faces = ref_faces

                short_edge = min(frame.shape[0], frame.shape[1])
                base_min_iod = float(getattr(config, "FACE_ENROLL_MIN_IOD", 32.0))
                min_iod = max(18.0, base_min_iod * short_edge / 720.0)
                ok, metrics = face_rec.assess_face_quality(frame, faces[0], min_iod=min_iod, min_sharpness=15.0)
                if not ok:
                    rejected_reasons.append(metrics.get("reason", "low_quality"))
                    print(f"[camera] Visage frame rejected: {metrics}")
                    continue

                pose = metrics.get("pose_bucket")
                # During the turn stage, gently nudge toward left/right variety if pose metadata
                # is available, falling back after 3 skips so stationary subjects still succeed.
                if stage_name == "turn" and pose == "center" and turn_soft_skips < 3:
                    turn_soft_skips += 1
                    continue

                pose_tag = pose if pose in pose_counts else "center"
                pose_counts[pose_tag] = pose_counts.get(pose_tag, 0) + 1
                face_path = staging_dir / f"raw_{captured_count}_{pose_tag}_{int(time.time())}.jpg"
                cv2.imwrite(str(face_path), frame, [cv2.IMWRITE_JPEG_QUALITY, 95])
                captured_count += 1
                stage_got += 1
                sfx.play("servo_whir")

        if captured_count < 5:
            shutil.rmtree(staging_dir, ignore_errors=True)
            staging_dir = None
            hint = f" (issues: {', '.join(sorted(set(rejected_reasons)))})" if rejected_reasons else ""
            return (
                f"Visage calibration failed. Only captured {captured_count}/5 required quality facial frames{hint}. "
                "Existing profile was preserved. Please ensure adequate lighting and face my ocular sensor."
            )

        # Atomic directory swap with rollback safety — keep backup until face_rec.train() succeeds.
        if target_dir.exists():
            backup_dir = face_rec.FACES_DIR / f".backup_{name}_{int(time.time())}"
            target_dir.rename(backup_dir)
        staging_dir.rename(target_dir)
        staging_dir = None
        swapped = True

        train_msg = face_rec.train()
        low_msg = (train_msg or "").lower()
        # Verify trained gallery actually includes `name` (without fragile substring matching
        # that would falsely match short names like "Ed" inside "trained").
        missing_in_summary = (
            low_msg.startswith("successfully trained")
            and f"[{name.lower()}:" not in low_msg
            and f", {name.lower()}:" not in low_msg
        )
        if low_msg.startswith(("training failed", "failed")) or "cleared" in low_msg or missing_in_summary:
            try:
                if target_dir.exists():
                    shutil.rmtree(target_dir, ignore_errors=True)
                if backup_dir and backup_dir.exists() and not target_dir.exists():
                    backup_dir.rename(target_dir)
            except Exception as rb_err:
                print(f"[camera] Rollback error after failed face training: {rb_err}")
            swapped = False
            try:
                face_rec.train()
            except Exception:
                pass
            return (
                f"Visage registration failed after capturing {captured_count} frames for {name}: "
                f"{train_msg} Existing profile was preserved."
            )

        swapped = False
        if backup_dir and backup_dir.exists():
            shutil.rmtree(backup_dir, ignore_errors=True)
        try:
            from core import db
            db.upsert_identity(name)
        except Exception:
            pass

        poses_str = ", ".join(f"{k}:{v}" for k, v in pose_counts.items() if v)
        return (
            f"Visage registered successfully for {name}. Captured {captured_count} quality facial frames"
            f"{f' ({poses_str})' if poses_str else ''}. {train_msg}"
        )
    except Exception as e:
        if swapped:
            try:
                if target_dir.exists():
                    shutil.rmtree(target_dir, ignore_errors=True)
                if backup_dir and backup_dir.exists() and not target_dir.exists():
                    backup_dir.rename(target_dir)
            except Exception:
                pass
        elif backup_dir and backup_dir.exists() and not target_dir.exists():
            try:
                backup_dir.rename(target_dir)
            except Exception:
                pass
        if staging_dir is not None:
            shutil.rmtree(staging_dir, ignore_errors=True)
        return f"Visage registration failed due to error: {e}"
    finally:
        config.COGITATION_SUSPENDED = False
        _display.set_targeting(False)


def is_frame_blank(frame: Any) -> bool:
    """True when BGR `frame` is None, empty, or too dark/uniform to inspect for faces."""
    if frame is None or getattr(frame, "size", 0) == 0:
        return True
    try:
        import cv2
        gray = frame if getattr(frame, "ndim", 0) == 2 else cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        return _is_blank(gray)
    except Exception:
        return False


def capture_and_identify_all() -> tuple[Any, list[Any], bool]:
    """Capture spaced frame(s) and return `(best_frame, matches, face_found)` for all visible faces."""
    if not config.CAMERA_ENABLED:
        return None, [], False

    backend = get_camera_backend()
    if backend is None:
        return None, [], False
    read, _ = backend

    try:
        from core import face_rec

        frames, prefetched, is_blank = _capture_spaced_frames(read, retry_empty=True, allow_face_af=True)
        if not frames:
            return None, [], False
        if is_blank:
            return frames[0], [], False

        chosen_frame, matches, face_found = face_rec.recognize_best_of_frames(frames, prefetched_faces=prefetched)
        if chosen_frame is None:
            chosen_frame = frames[0]

        # Publish upright downscaled frame for web streaming
        try:
            jpeg = _encode_display_jpeg(chosen_frame, quality=75)
            if jpeg is not None:
                publish_camera_frame(jpeg, 5.0)
        except Exception:
            pass

        return chosen_frame, matches, face_found
    except Exception as e:
        print(f"[camera] capture_and_identify_all error: {e}")
        return None, [], False


def capture_and_identify() -> tuple[Any, str | None, bool]:
    """Capture spaced frame(s) and run biometric face recognition.

    Returns `(frame, detected_name, face_found)` where:
      - `detected_name` is the best accepted profile name (prioritizing owner) or None
      - `face_found` is True if any human face was detected in the frame
    """
    frame, matches, face_found = capture_and_identify_all()
    detected_name, _extras = _format_accepted_names(matches)
    return frame, detected_name, face_found
