"""
Proximity-triggered vision: notices someone nearby, captures a frame, and asks
Claude Vision to describe what it sees in Omega-7 persona.

Trigger source, chosen automatically at startup:
  * VL53L1X time-of-flight sensor (proximity.py) when present — fires on genuine
    physical approach and works in the dark.
  * Frame-difference motion detection otherwise — the fallback used by non-Pi
    dev hosts and any Pi without the sensor wired.

Runs in a background thread; observations are queued for the main loop.
Activate by setting CAMERA_ENABLED=true in .env (and PROXIMITY_ENABLED=true to
use the ToF sensor).

On Raspberry Pi with Camera Module 3: uses picamera2 (pre-installed on Pi OS).
On non-Pi hosts: falls back to cv2.VideoCapture.
"""

from __future__ import annotations
import pathlib
import threading
import time

from core import announcements, config, proximity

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


def _get_vision_prompt(detected_name: str | None = None) -> tuple[str, str]:
    is_owner = config.is_owner_name(detected_name)
    if config.get_personality_key() == "jax":
        sys_prompt = (
            config.SYSTEM_PROMPT
            + "\n\nCRITICAL PERSONALITY OVERRIDE: You are Jax, a warm, joyful, loyal Golden Retriever. "
            "Describe what you see in front of you in 1-2 happy, enthusiastic sentences as a dog companion. "
            "NEVER use Sci-Fi or Tech-Priest jargon such as 'optical array', 'vestments', 'physiognomy', 'this unit', 'cogitators', 'auspex', 'telemetry', or 'servant of the Omnissiah'."
        )
        if detected_name and is_owner:
            prefix = f"[Recognized your owner and best friend '{detected_name}'] "
        elif detected_name:
            prefix = f"[Recognized your friend '{detected_name}'] "
        else:
            prefix = ""
        user_prompt = prefix + "Describe who or what you see in 1 or 2 joyful, eager sentences as Jax. Be specific about what they are wearing or doing. No stage directions or asterisks."
    else:
        sys_prompt = config.SYSTEM_PROMPT
        if detected_name and is_owner:
            prefix = f"[Biometric Auspex: Identified visage of master '{detected_name}'] "
        elif detected_name:
            prefix = f"[Biometric Auspex: Identified registered visitor '{detected_name}'] "
        else:
            prefix = ""
        user_prompt = prefix + f"You have captured visual telemetry. Describe in one or two sentences what or who you observe, staying in character as {config.SKULL_NAME}. No stage directions, no asterisks."
    return sys_prompt, user_prompt


def _ask_vision(jpeg_bytes: bytes, detected_name: str | None = None) -> str:
    from core import llm
    sys_prompt, user_prompt = _get_vision_prompt(detected_name)
    return llm.vision(sys_prompt, jpeg_bytes, user_prompt, max_tokens=150)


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


_CAMERA_IDLE_STOP_SECS = 30.0  # stop the sensor after this long without a capture
_CAMERA_WARMUP_FRAMES = 6      # frames discarded after restarting, for auto-exposure


def _open_backend():
    """Set up a frame source and return (read, close).

    read() -> a BGR uint8 frame (numpy array) or None on failure.
    close() releases the device.

    Prefers picamera2 (Pi Camera Module 3 / IMX708); falls back to
    cv2.VideoCapture on non-Pi dev hosts. Returns None if no camera can be opened.
    """
    import sys, os
    sys_dist = "/usr/lib/python3/dist-packages"
    if os.path.exists(sys_dist) and sys_dist not in sys.path:
        sys.path.append(sys_dist)

    try:
        from picamera2 import Picamera2
    except ImportError:
        return _open_cv2_backend()

    import cv2
    try:
        picam2 = Picamera2()
        picam2.configure(
            picam2.create_preview_configuration(main={"size": (640, 480), "format": "RGB888"})
        )
        picam2.start()
        print("[camera] Frame source: picamera2 / IMX708 (RGB888)")
    except Exception as e:
        print(f"[camera] picamera2 initialization failed: {e} — falling back to cv2")
        return _open_cv2_backend()

    # Keep the Picamera2 object (re-acquiring the camera is what corrupts libcamera's
    # state), but stop the sensor/ISP when idle: frames are only needed occasionally,
    # and streaming 24/7 kept the sensor, ISP and 3A threads busy for nothing.
    cam = {"running": True, "last_use": time.monotonic(), "closed": False}
    cam_lock = threading.Lock()

    def _idle_stopper():
        while not cam["closed"]:
            time.sleep(5.0)
            with cam_lock:
                if cam["running"] and time.monotonic() - cam["last_use"] > _CAMERA_IDLE_STOP_SECS:
                    try:
                        picam2.stop()
                        cam["running"] = False
                        print("[camera] Idle — sensor stopped until the next capture.")
                    except Exception as e:
                        print(f"[camera] Could not stop idle sensor: {e}")

    threading.Thread(target=_idle_stopper, daemon=True, name="camera-idle").start()

    def read():
        with cam_lock:
            try:
                if not cam["running"]:
                    picam2.start()
                    cam["running"] = True
                    # Let auto-exposure / white balance settle before using a frame.
                    for _ in range(_CAMERA_WARMUP_FRAMES):
                        picam2.capture_array()
                arr = picam2.capture_array()
                cam["last_use"] = time.monotonic()
                if arr is None:
                    return None
                return _apply_90_rotation(arr)
            except Exception as e:
                print(f"[camera] Read error: {e}")
                return None

    def close():
        cam["closed"] = True
        with cam_lock:
            try:
                picam2.stop()
            except Exception:
                pass
            try:
                picam2.close()
            except Exception:
                pass

    return read, close



def _open_cv2_backend():
    import cv2
    cap = cv2.VideoCapture(config.CAMERA_DEVICE_INDEX)
    if not cap.isOpened():
        print(f"[camera] Could not open device {config.CAMERA_DEVICE_INDEX} — vision disabled")
        return None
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




def _capture_and_observe(read, reason: str) -> None:
    """Grab a clean frame and, unless it's blank or we're rate-limited, describe it.

    Cooldown is the caller's responsibility (set before this runs) so even a
    blank/rate-limited trigger still resets it and we don't hammer the sensor.
    """
    import cv2
    with _camera_lock:
        frame = read()
    if frame is None:
        return
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    if _is_blank(gray):
        print(f"[camera] {reason} but frame is blank/dark — skipping vision")
        return
    if _rate_limited():
        print("[camera] Per-hour vision-call limit reached — skipping")
        return

    # Check biometrics
    from core import face_rec
    detected_name = face_rec.recognize(frame)

    print(f"[camera] {reason} — querying vision (biometrics: {detected_name})")
    display_frame = _apply_fine_rotation(frame)
    _, buf = cv2.imencode(".jpg", display_frame, [cv2.IMWRITE_JPEG_QUALITY, 75])
    publish_camera_frame(buf.tobytes(), 5.0)
    
    # Run vision
    from core import display as _display
    _display.set_targeting(True)
    try:
        text = _ask_vision(buf.tobytes(), detected_name)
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
    prev_gray = cv2.GaussianBlur(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), (21, 21), 0)

    while True:
        time.sleep(0.1)
        with _camera_lock:
            frame = read()
        if frame is None:
            continue

        gray = cv2.GaussianBlur(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), (21, 21), 0)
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
_shared_backend: tuple[any, any] | None = None


def get_camera_backend() -> tuple[any, any] | None:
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
    global _shared_backend
    with _backend_lock:
        if _shared_backend is not None:
            _, close_fn = _shared_backend
            try:
                close_fn()
            except Exception:
                pass
            _shared_backend = None


import atexit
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
        display_frame = _apply_fine_rotation(frame)
        ok, buf = cv2.imencode(".jpg", display_frame, [cv2.IMWRITE_JPEG_QUALITY, 85])
        if not ok:
            return None, "The frame could not be encoded."
        data = buf.tobytes()
        publish_camera_frame(data, 5.0)
        return data, "ok"
    except Exception as e:
        print(f"[camera] Snapshot failed: {e}")
        return None, f"Snapshot failed: {e}"
    finally:
        _display.set_targeting(False)


def capture_on_demand() -> str:
    """Capture a single frame using the active camera backend and describe it."""
    if not config.CAMERA_ENABLED:
        return "Camera interface is disabled in configuration."
    
    backend = get_camera_backend()
    if backend is None:
        return "No camera backend could be initialized."
    read, _ = backend

    import cv2
    from core import display as _display
    from core import face_rec
    _display.set_targeting(True)
    try:
        with _camera_lock:
            frame = read()
        if frame is None:
            return "Failed to capture frame from camera."

        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        if _is_blank(gray):
            return "The optic sees only darkness or an obstructed lens."

        detected_name = face_rec.recognize(frame)
        display_frame = _apply_fine_rotation(frame)
        _, buf = cv2.imencode(".jpg", display_frame, [cv2.IMWRITE_JPEG_QUALITY, 75])
        publish_camera_frame(buf.tobytes(), 5.0)
        desc = _ask_vision(buf.tobytes(), detected_name)
        return desc
    except Exception as e:
        return f"Failed to capture or describe image: {e}"
    finally:
        _display.set_targeting(False)


def register_face(name: str) -> str:
    """Capture quality-gated raw facial frames into a staging dir, then atomically swap & train.

    Saves full-resolution 90-degree-rotated (un-warped) sensor frames rather than
    pre-cropped 112x112 boxes so future detector/embedder upgrades can re-align
    and re-embed without forcing re-enrollment. Never deletes an existing profile
    until the new capture succeeds.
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
    import shutil
    import tempfile
    from core import display as _display
    from core import sfx
    from core import face_rec

    face_rec.FACES_DIR.mkdir(parents=True, exist_ok=True)
    target_dir = face_rec.FACES_DIR / name
    staging_dir = pathlib.Path(tempfile.mkdtemp(prefix=f".staging_{name}_", dir=str(face_rec.FACES_DIR)))

    print(f"[camera] Visage calibration started for: {name}")
    captured_count = 0
    rejected_reasons: list[str] = []

    _display.set_targeting(True)
    try:
        # Attempt up to 14 frames (~6s), stopping once 10 good frames are collected.
        for _ in range(14):
            if captured_count >= 10:
                break
            time.sleep(0.45)
            with _camera_lock:
                frame = read()
            if frame is None:
                continue

            display_frame = _apply_fine_rotation(frame)
            _, buf = cv2.imencode(".jpg", display_frame, [cv2.IMWRITE_JPEG_QUALITY, 75])
            publish_camera_frame(buf.tobytes(), 5.0)

            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            if _is_blank(gray):
                rejected_reasons.append("blank_dark")
                continue

            faces = face_rec.detect_faces(frame, score_threshold=0.6)
            if not faces:
                rejected_reasons.append("no_face")
                continue

            ok, metrics = face_rec.assess_face_quality(frame, faces[0], min_iod=20.0, min_sharpness=15.0)
            if not ok:
                rejected_reasons.append(metrics.get("reason", "low_quality"))
                print(f"[camera] Visage frame rejected: {metrics}")
                continue

            # Save full-res un-warped sensor frame for clean single-pass alignCrop() & future upgrades
            face_path = staging_dir / f"raw_{captured_count}_{int(time.time())}.jpg"
            cv2.imwrite(str(face_path), frame, [cv2.IMWRITE_JPEG_QUALITY, 95])
            captured_count += 1
            sfx.play("servo_whir")

        if captured_count < 5:
            shutil.rmtree(staging_dir, ignore_errors=True)
            hint = f" (issues: {', '.join(sorted(set(rejected_reasons)))})" if rejected_reasons else ""
            return (
                f"Visage calibration failed. Only captured {captured_count}/5 required quality facial frames{hint}. "
                "Existing profile was preserved. Please ensure adequate lighting and face my ocular sensor."
            )

        # Atomic-style directory swap with rollback safety
        backup_dir = None
        if target_dir.exists():
            backup_dir = face_rec.FACES_DIR / f".backup_{name}_{int(time.time())}"
            target_dir.rename(backup_dir)
        try:
            staging_dir.rename(target_dir)
        except Exception:
            if backup_dir and backup_dir.exists() and not target_dir.exists():
                backup_dir.rename(target_dir)
            raise
        if backup_dir and backup_dir.exists():
            shutil.rmtree(backup_dir, ignore_errors=True)

        train_msg = face_rec.train()
        return f"Visage registered successfully for {name}. Captured {captured_count} quality facial frames. {train_msg}"
    except Exception as e:
        shutil.rmtree(staging_dir, ignore_errors=True)
        return f"Visage registration failed due to error: {e}"
    finally:
        _display.set_targeting(False)


def capture_and_identify() -> tuple[any, str | None, bool]:
    """Capture a single camera frame and run biometric face recognition.

    Returns (frame, detected_name, face_found) where:
      - detected_name is the matched profile name or None
      - face_found is True if any human face was detected in the frame
    """
    if not config.CAMERA_ENABLED:
        return None, None, False

    backend = get_camera_backend()
    if backend is None:
        return None, None, False
    read, _ = backend

    frame = None
    try:
        with _camera_lock:
            frame = read()

        if frame is None:
            return None, None, False

        import cv2
        from core import face_rec

        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        if _is_blank(gray):
            return frame, None, False

        match, face_found = face_rec.recognize_detailed(frame)
        detected_name = match.name if (match and match.accepted) else None

        # Publish upright frame for web streaming
        try:
            display_frame = _apply_fine_rotation(frame)
            _, buf = cv2.imencode(".jpg", display_frame, [cv2.IMWRITE_JPEG_QUALITY, 75])
            publish_camera_frame(buf.tobytes(), 5.0)
        except Exception:
            pass

        return frame, detected_name, face_found
    except Exception as e:
        print(f"[camera] capture_and_identify error: {e}")
        return None, None, False


