"""
Unified biometric identity state machine & calibrated ToF presence monitor (Phase 3).

Coordinates three live signals without blurring trust boundaries:
  1. Voice (`speaker_id.SpeakerResult`): primary source of `active_speaker`.
     - `accept` sets `active_speaker` and refreshes continuity.
     - `reject` clears `active_speaker` immediately (never overridden by face or carry).
     - `abstain` carries a recent `active_speaker` within `continuity_secs` without
       extending its expiry, OR confirms a weak voice `lean_name` ONLY when a fresh
       matching `last_face` was seen within `face_confirm_window_secs`.
  2. Face (`face_rec`): records `last_face` and timestamp ONLY. Never sets or
     overwrites `active_speaker` directly so a stranger talking behind the owner
     can never inherit the owner's voice identity.
  3. VL53L1X Time-of-Flight (`ToFEmptySceneMonitor`): distinguishes a seated user
     from static empty desk/chair furniture via a calibrated empty-scene baseline,
     emits `"arrived"` edges for the daily greeting watcher, and requires sustained
     absence (`TOF_DEPARTURE_SECS`, default 20 s) before emitting `"departed"` and
     clearing voice/face continuity.
"""

from __future__ import annotations

from dataclasses import dataclass
import threading
import time
from typing import Any, Callable

from core import config

_TOF_BASELINE_KV = "tof_empty_baseline_cm"


@dataclass
class ToFEmptySceneMonitor:
    """Pure state machine for desk-scale VL53L1X arrival & sustained departure detection."""

    baseline_cm: float | None = None
    calibrated_explicitly: bool = False
    present: bool = False
    max_range_cm: float = 300.0
    arrival_delta_cm: float = 15.0
    baseline_tolerance_cm: float = 12.0
    departure_confirm_secs: float = 20.0
    _departure_started_at: float | None = None
    _relax_started_at: float | None = None

    def _stay_delta(self) -> float:
        return min(float(self.baseline_tolerance_cm), float(self.arrival_delta_cm) * 0.7)

    def _is_valid_in_range(self, cm: float | None) -> bool:
        return cm is not None and 0.0 < float(cm) <= float(self.max_range_cm)

    def _is_occupied(self, cm: float | None, *, currently_present: bool) -> bool:
        if not self._is_valid_in_range(cm):
            return False
        val = float(cm)  # type: ignore[arg-type]
        if self.baseline_cm is None:
            return True
        delta = self._stay_delta() if currently_present else float(self.arrival_delta_cm)
        return val < (float(self.baseline_cm) - delta)

    def update(self, cm: float | None, now: float) -> str | None:
        """Process one ToF reading at monotonic/epoch timestamp `now`.

        Returns `"arrived"` on False->True transition, `"departed"` on sustained
        True->False transition (>= `departure_confirm_secs`), or `None`.
        """
        now_f = float(now)
        if not self.present:
            if self._is_occupied(cm, currently_present=False):
                self.present = True
                self._departure_started_at = None
                self._relax_started_at = None
                return "arrived"

            # If an auto-learned (non-explicit) obstacle baseline is removed and the
            # empty room stays steadily farther for `departure_confirm_secs`, relax it
            # upward so a temporarily pushed-in chair never blinds future arrivals.
            if self.baseline_cm is not None and not self.calibrated_explicitly:
                farther = (not self._is_valid_in_range(cm)) or (
                    float(cm) > float(self.baseline_cm) + float(self.arrival_delta_cm)  # type: ignore[arg-type]
                )
                if farther:
                    if self._relax_started_at is None:
                        self._relax_started_at = now_f
                    elif (now_f - self._relax_started_at) >= float(self.departure_confirm_secs):
                        self.baseline_cm = round(float(cm), 1) if self._is_valid_in_range(cm) else None
                        self._relax_started_at = None
                else:
                    self._relax_started_at = None
            return None

        # Currently present: check if target remains occupied or is departing.
        self._relax_started_at = None
        if self._is_occupied(cm, currently_present=True):
            self._departure_started_at = None
            return None

        if self._departure_started_at is None:
            self._departure_started_at = now_f
            return None
        if (now_f - self._departure_started_at) >= float(self.departure_confirm_secs):
            self.present = False
            self._departure_started_at = None
            return "departed"
        return None

    def note_empty_scene(self, cm: float | None, now: float | None = None) -> bool:
        """Record that a camera check at distance `cm` saw no human face.

        Auto-learns `baseline_cm` to silence static empty chairs unless an explicit
        owner calibration is already stored. For ultra-close obstacles (< 20 cm,
        e.g. a mug directly in front of the sensor), leaves `present` unchanged
        (typically `True` from the preceding arrival) without overwriting
        `baseline_cm` so the watcher does not wake the camera in a tight loop.
        Returns True if `baseline_cm` changed.
        """
        if self.calibrated_explicitly:
            return False
        if cm is not None and 20.0 <= float(cm) <= float(self.max_range_cm):
            new_base = round(float(cm), 1)
            changed = self.baseline_cm != new_base
            self.baseline_cm = new_base
            self.present = False
            self._departure_started_at = None
            self._relax_started_at = None
            return changed
        if cm is not None and 0.0 < float(cm) < 20.0:
            # Close static obstruction: keep present=True so caller's
            # checked_current_presence suppresses repeated camera wakes until moved.
            self._departure_started_at = None
            return False
        self.present = False
        self._departure_started_at = None
        return False

    def note_person_present(
        self,
        cm: float | None,
        now: float | None = None,
        *,
        allow_clear_baseline: bool = True,
    ) -> bool:
        """Record a confirmed person while ToF reads `cm`.

        Only marks `present=True` when `cm` is within desk range so someone talking
        from across the room is not immediately cleared by an empty desk ToF.
        When `allow_clear_baseline=True` (camera-confirmed face), clears a
        conflicting auto-learned baseline if the person is at/beyond it.
        Voice evidence must pass `allow_clear_baseline=False` and only call this
        when `_is_occupied(cm, currently_present=False)` is True.
        Returns True if `baseline_cm` changed.
        """
        if not self._is_valid_in_range(cm):
            return False
        val = float(cm)  # type: ignore[arg-type]
        self.present = True
        self._departure_started_at = None
        self._relax_started_at = None
        if (
            allow_clear_baseline
            and self.baseline_cm is not None
            and not self.calibrated_explicitly
            and val >= float(self.baseline_cm) - self._stay_delta()
        ):
            self.baseline_cm = None
            return True
        return False

    def reset_calibration(self) -> tuple[bool, str]:
        """Clear explicit empty-scene calibration and return to automatic learning."""
        self.baseline_cm = None
        self.calibrated_explicitly = False
        self.present = False
        self._departure_started_at = None
        self._relax_started_at = None
        return True, "Reset empty-scene rangefinder baseline to automatic learning."

    def calibrate_empty_scene(self, cm: float | None) -> tuple[bool, str]:
        """Explicitly calibrate the empty-scene baseline from an owner-triggered measurement."""
        if cm is not None and 0.0 < float(cm) < 25.0:
            return (
                False,
                f"Target is only {float(cm):.1f} cm away — clear the area in front of the sensor before calibrating.",
            )
        self.calibrated_explicitly = True
        self.present = False
        self._departure_started_at = None
        self._relax_started_at = None
        if not self._is_valid_in_range(cm):
            self.baseline_cm = None
            return True, "Calibrated empty scene as open space (no static target in range)."
        self.baseline_cm = round(float(cm), 1)  # type: ignore[arg-type]
        return True, f"Calibrated empty scene baseline at {self.baseline_cm:.1f} cm."


@dataclass
class IdentityState:
    """Pure 3-state identity continuity tracker with safe cross-modal confirmation."""

    active_speaker: str | None = None
    speaker_at: float = 0.0
    speaker_source: str = ""
    last_face: str | None = None
    face_at: float = 0.0
    continuity_secs: float = 600.0
    face_confirm_window_secs: float = 45.0

    def on_voice_verdict(
        self,
        status: str,
        name: str | None,
        *,
        score: float | None = None,
        lean_name: str | None = None,
        carried: bool = False,
        carried_at: float | None = None,
        now: float | None = None,
    ) -> tuple[str | None, str]:
        """Apply a 3-state voice verdict and return `(resolved_speaker, resolution_reason)`."""
        t = time.time() if now is None else float(now)

        if status == "accept" and name:
            self.active_speaker = name
            self.speaker_at = t
            self.speaker_source = "voice"
            return name, "voice_accept"

        if status == "reject":
            self.active_speaker = None
            self.speaker_at = 0.0
            self.speaker_source = ""
            return None, "voice_reject"

        # status == "abstain":
        # 1. Cross-modal confirmation ONLY when voice cleanly leans toward one speaker
        #    and the camera recently matched that exact same person.
        if (
            lean_name
            and self.last_face
            and self.last_face.lower() == lean_name.lower()
            and (t - self.face_at) <= float(self.face_confirm_window_secs)
        ):
            self.active_speaker = self.last_face
            self.speaker_at = t
            self.speaker_source = "voice_face_confirmed"
            return self.active_speaker, "voice_face_confirmed"

        # 2. Voice continuity carry-forward (without refreshing expiry on abstains).
        if self.active_speaker and (t - self.speaker_at) < float(self.continuity_secs):
            return self.active_speaker, "voice_carried"

        # 3. Restore disk-carried continuity from speaker_id across a process restart,
        #    preserving its original timestamp so restarts never extend the window.
        if carried and name:
            orig_at = float(carried_at) if carried_at is not None else t
            if (t - orig_at) < float(self.continuity_secs):
                self.active_speaker = name
                self.speaker_at = orig_at
                self.speaker_source = "voice_carried"
                return name, "voice_carried_disk"

        self.active_speaker = None
        self.speaker_at = 0.0
        self.speaker_source = ""
        return None, "abstain_unknown"

    def on_face_seen(self, name: str | None, *, now: float | None = None) -> None:
        """Record a recognized face. NEVER mutates `active_speaker` directly."""
        if not name:
            return
        self.last_face = name
        self.face_at = time.time() if now is None else float(now)

    def on_tof_departure(self, now: float | None = None) -> bool:
        """Clear active speaker and face memory after sustained physical departure."""
        had_any = bool(self.active_speaker or self.last_face)
        self.active_speaker = None
        self.speaker_at = 0.0
        self.speaker_source = ""
        self.last_face = None
        self.face_at = 0.0
        return had_any

    def forget(self, name: str) -> bool:
        """Drop state referring to `name` (case-insensitive) on identity purge."""
        low = (name or "").strip().lower()
        if not low:
            return False
        cleared = False
        if self.active_speaker and self.active_speaker.lower() == low:
            self.active_speaker = None
            self.speaker_at = 0.0
            self.speaker_source = ""
            cleared = True
        if self.last_face and self.last_face.lower() == low:
            self.last_face = None
            self.face_at = 0.0
            cleared = True
        return cleared

    def snapshot(self, now: float | None = None) -> dict[str, Any]:
        """Return a JSON-serializable view of current active identity state."""
        t = time.time() if now is None else float(now)
        active = None
        speaker_age = None
        source = ""
        if self.active_speaker and (t - self.speaker_at) < float(self.continuity_secs):
            active = self.active_speaker
            speaker_age = round(max(0.0, t - self.speaker_at), 1)
            source = self.speaker_source

        fresh_face = None
        face_age = None
        if self.last_face and (t - self.face_at) <= float(self.face_confirm_window_secs):
            fresh_face = self.last_face
            face_age = round(max(0.0, t - self.face_at), 1)

        return {
            "active_speaker": active,
            "speaker_age_secs": speaker_age,
            "speaker_source": source,
            "last_face": fresh_face,
            "face_age_secs": face_age,
        }


# ── Thread-safe module coordinator ──────────────────────────────────────────

_lock = threading.RLock()
_state = IdentityState()
_tof = ToFEmptySceneMonitor(
    max_range_cm=float(getattr(config, "MORNING_GREETING_DISTANCE_CM", 300.0)),
    arrival_delta_cm=float(getattr(config, "TOF_ARRIVAL_DELTA_CM", 15.0)),
    departure_confirm_secs=float(getattr(config, "TOF_DEPARTURE_SECS", 20.0)),
)
_baseline_loaded = False
_departure_callbacks: list[Callable[[], None]] = []


def _sync_tof_config_locked() -> None:
    _tof.max_range_cm = float(getattr(config, "MORNING_GREETING_DISTANCE_CM", 300.0))
    _tof.arrival_delta_cm = float(getattr(config, "TOF_ARRIVAL_DELTA_CM", 15.0))
    _tof.departure_confirm_secs = float(getattr(config, "TOF_DEPARTURE_SECS", 20.0))


def _ensure_baseline_loaded_locked() -> None:
    global _baseline_loaded
    if _baseline_loaded:
        return
    _baseline_loaded = True
    try:
        from core import db
        saved = db.kv_get(_TOF_BASELINE_KV, None)
        if isinstance(saved, dict):
            raw_cm = saved.get("baseline_cm")
            _tof.baseline_cm = float(raw_cm) if raw_cm is not None else None
            _tof.calibrated_explicitly = bool(saved.get("explicit", False))
        elif isinstance(saved, (int, float)) and float(saved) > 0:
            _tof.baseline_cm = float(saved)
            _tof.calibrated_explicitly = False
    except Exception as e:
        print(f"[identity] Could not load persisted ToF baseline: {e}")


def _persist_baseline_locked() -> None:
    try:
        from core import db
        db.kv_set(
            _TOF_BASELINE_KV,
            {
                "baseline_cm": _tof.baseline_cm,
                "explicit": _tof.calibrated_explicitly,
            },
        )
    except Exception as e:
        print(f"[identity] Could not persist ToF baseline: {e}")


def register_departure_cb(cb: Callable[[], None]) -> None:
    """Register a callback invoked when sustained ToF departure clears continuity."""
    with _lock:
        if cb not in _departure_callbacks:
            _departure_callbacks.append(cb)


def apply_voice_result(
    res: Any,
    *,
    now: float | None = None,
    tof_cm: float | None = None,
) -> tuple[str | None, str]:
    """Feed a `speaker_id.SpeakerResult` into unified state; return `(name, reason)`."""
    t = time.time() if now is None else float(now)
    with _lock:
        _sync_tof_config_locked()
        _ensure_baseline_loaded_locked()
        if res is None:
            return _state.on_voice_verdict("abstain", None, now=t)
        resolved, reason = _state.on_voice_verdict(
            getattr(res, "status", "abstain"),
            getattr(res, "name", None),
            score=getattr(res, "score", None),
            lean_name=getattr(res, "lean_name", None),
            carried=bool(getattr(res, "carried", False)),
            carried_at=getattr(res, "carried_at", None),
            now=t,
        )
        # Voice says nothing about physical distance: only mark desk presence when ToF
        # independently shows an occupied desk (closer than empty-scene baseline), and
        # never clear an empty-scene baseline solely on voice evidence.
        if (
            resolved
            and reason in ("voice_accept", "voice_face_confirmed")
            and tof_cm is not None
            and _tof._is_occupied(tof_cm, currently_present=False)
        ):
            _tof.note_person_present(tof_cm, now=t, allow_clear_baseline=False)
        return resolved, reason


def record_face_seen(name: str | None, *, now: float | None = None) -> None:
    """Record a biometrically matched face (never call with uncalibrated fallback guesses)."""
    if not name:
        return
    with _lock:
        _state.on_face_seen(name, now=now)


def update_tof(cm: float | None, *, now: float | None = None) -> str | None:
    """Update the ToF monitor with the latest reading; fires departure callbacks on `'departed'`."""
    t = time.monotonic() if now is None else float(now)
    callbacks: list[Callable[[], None]] = []
    event: str | None = None
    with _lock:
        _sync_tof_config_locked()
        _ensure_baseline_loaded_locked()
        prev_base = (_tof.baseline_cm, _tof.calibrated_explicitly)
        event = _tof.update(cm, t)
        if (_tof.baseline_cm, _tof.calibrated_explicitly) != prev_base:
            _persist_baseline_locked()
        if event == "departed":
            cleared = _state.on_tof_departure()
            callbacks = list(_departure_callbacks)
            if cleared:
                print("[identity] Sustained ToF departure — cleared active speaker/face continuity.")
    for cb in callbacks:
        try:
            cb()
        except Exception as e:
            print(f"[identity] Departure callback error: {e}")
    return event


def note_empty_scene(cm: float | None, *, now: float | None = None) -> bool:
    """Notify the ToF monitor that a camera check at `cm` saw no face."""
    with _lock:
        _sync_tof_config_locked()
        _ensure_baseline_loaded_locked()
        changed = _tof.note_empty_scene(cm, now=now)
        if changed:
            _persist_baseline_locked()
        return changed


def note_person_present(cm: float | None, *, now: float | None = None) -> bool:
    """Notify the ToF monitor that a real person was confirmed at `cm`."""
    with _lock:
        _sync_tof_config_locked()
        _ensure_baseline_loaded_locked()
        changed = _tof.note_person_present(cm, now=now)
        if changed:
            _persist_baseline_locked()
        return changed


def calibrate_empty_scene(cm: float | None) -> tuple[bool, str, float | None]:
    """Explicitly calibrate the empty-scene ToF baseline and persist it."""
    with _lock:
        _sync_tof_config_locked()
        _ensure_baseline_loaded_locked()
        ok, msg = _tof.calibrate_empty_scene(cm)
        if ok:
            _persist_baseline_locked()
        return ok, msg, _tof.baseline_cm


def reset_tof_calibration() -> tuple[bool, str]:
    """Clear explicit empty-scene calibration back to automatic learning."""
    with _lock:
        _sync_tof_config_locked()
        _ensure_baseline_loaded_locked()
        ok, msg = _tof.reset_calibration()
        if ok:
            _persist_baseline_locked()
        return ok, msg


def is_present() -> bool:
    with _lock:
        _ensure_baseline_loaded_locked()
        return _tof.present


def forget_identity(name: str) -> bool:
    with _lock:
        return _state.forget(name)


def snapshot(*, now: float | None = None) -> dict[str, Any]:
    """Return combined identity & ToF presence state for telemetry / Web Remote."""
    with _lock:
        _sync_tof_config_locked()
        _ensure_baseline_loaded_locked()
        snap = _state.snapshot(now=now)
        snap["tof_present"] = bool(_tof.present)
        snap["tof_baseline_cm"] = _tof.baseline_cm
        snap["tof_calibrated_explicitly"] = bool(_tof.calibrated_explicitly)
        return snap


def reset_for_tests(*, clear_callbacks: bool = False) -> None:
    """Reset module-level state cleanly for unit tests."""
    global _state, _tof, _baseline_loaded
    with _lock:
        _state = IdentityState()
        _tof = ToFEmptySceneMonitor(
            max_range_cm=float(getattr(config, "MORNING_GREETING_DISTANCE_CM", 300.0)),
            arrival_delta_cm=float(getattr(config, "TOF_ARRIVAL_DELTA_CM", 15.0)),
            departure_confirm_secs=float(getattr(config, "TOF_DEPARTURE_SECS", 20.0)),
        )
        _baseline_loaded = True
        if clear_callbacks:
            _departure_callbacks.clear()
