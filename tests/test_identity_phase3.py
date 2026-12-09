"""Phase 3 tests: unified identity state machine, calibrated ToF empty-scene monitor,
SQLite identities registry, dynamic brain roles/time-of-day greetings, speaker/face
manual sample helpers, and authenticated Web Remote Biometrics HTTP endpoints.
"""

from __future__ import annotations

import http.client
import json
import threading
import time
import wave
import io
import numpy as np
import pytest


def _make_wav_bytes(duration_secs: float = 2.0, rate: int = 16000) -> bytes:
    n = int(duration_secs * rate)
    t = np.linspace(0.0, duration_secs, n, endpoint=False)
    pcm = (np.sin(2.0 * np.pi * 220.0 * t) * 10000.0).astype(np.int16)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(pcm.tobytes())
    return buf.getvalue()


@pytest.fixture
def isolated_db(tmp_path, monkeypatch):
    from core import db, identity

    db_path = tmp_path / "state.db"
    monkeypatch.setattr(db, "_DB_PATH", db_path)
    if hasattr(db._local, "conn"):
        try:
            db._local.conn.close()
        except Exception:
            pass
        delattr(db._local, "conn")
    db.init_db()
    identity.reset_for_tests(clear_callbacks=True)
    yield db
    identity.reset_for_tests(clear_callbacks=True)
    if hasattr(db._local, "conn"):
        try:
            db._local.conn.close()
        except Exception:
            pass
        delattr(db._local, "conn")


# ── 1. ToFEmptySceneMonitor ──────────────────────────────────────────────────

def test_tof_static_chair_learning_arrival_and_sustained_departure():
    from core.identity import ToFEmptySceneMonitor

    mon = ToFEmptySceneMonitor(
        max_range_cm=300.0,
        arrival_delta_cm=15.0,
        baseline_tolerance_cm=12.0,
        departure_confirm_secs=20.0,
    )

    # First uncalibrated reading of a static chair at 62 cm fires arrived once.
    assert mon.update(62.0, 100.0) == "arrived"
    assert mon.present is True

    # Camera sees no face -> learns static empty-scene baseline at 62 cm.
    assert mon.note_empty_scene(62.0, 100.5) is True
    assert mon.baseline_cm == 62.0
    assert mon.present is False

    # Subsequent static chair jitter (60-64 cm) never wakes the camera again.
    for t, cm in [(101.0, 61.5), (105.0, 63.0), (110.0, 60.0), (120.0, 62.2)]:
        assert mon.update(cm, t) is None
        assert mon.present is False

    # Person sits down at 44 cm (< 62 - 15 = 47) -> arrival edge!
    assert mon.update(44.0, 200.0) == "arrived"
    assert mon.present is True

    # Brief 5 s lean-back to 62 cm must NOT clear presence.
    assert mon.update(62.0, 210.0) is None
    assert mon.update(62.0, 215.0) is None
    assert mon.present is True
    assert mon.update(46.0, 216.0) is None  # leaned back in -> resets departure timer

    # Sustained departure (>= 20 s at baseline or out-of-range) clears presence.
    assert mon.update(62.0, 300.0) is None
    assert mon.update(62.0, 319.5) is None
    assert mon.present is True
    assert mon.update(62.0, 320.0) == "departed"
    assert mon.present is False


def test_tof_auto_relax_and_explicit_calibration_protection():
    from core.identity import ToFEmptySceneMonitor

    mon = ToFEmptySceneMonitor(arrival_delta_cm=15.0, departure_confirm_secs=20.0)

    # Auto-learned pushed-in chair at 40 cm relaxes when chair is moved back to 68 cm.
    assert mon.note_empty_scene(40.0) is True
    assert mon.baseline_cm == 40.0
    assert mon.update(68.0, 10.0) is None
    assert mon.update(68.0, 29.0) is None
    assert mon.baseline_cm == 40.0
    assert mon.update(68.0, 30.0) is None
    assert mon.baseline_cm == 68.0

    # Explicit calibration rejects blocked readings (< 25 cm).
    ok, msg = mon.calibrate_empty_scene(18.0)
    assert not ok
    assert "clear" in msg.lower()

    # Explicit calibration at 180 cm is protected from transient no-face camera checks.
    ok, _ = mon.calibrate_empty_scene(180.0)
    assert ok and mon.baseline_cm == 180.0 and mon.calibrated_explicitly is True
    assert mon.update(60.0, 50.0) == "arrived"
    assert mon.note_empty_scene(60.0) is False
    assert mon.baseline_cm == 180.0  # preserved!


def test_tof_note_person_present_ignores_out_of_range_couch_speaker():
    from core.identity import ToFEmptySceneMonitor

    mon = ToFEmptySceneMonitor(max_range_cm=300.0, departure_confirm_secs=20.0)
    # Speaking from across the room (ToF=None) does NOT arm desk departure clearing.
    assert mon.note_person_present(None) is False
    assert mon.present is False
    assert mon.update(None, 10.0) is None
    assert mon.update(None, 40.0) is None  # no spurious departure

    # Ultra-close obstacle (< 20 cm, e.g. coffee mug) keeps present=True without
    # resetting present to False so the watcher doesn't wake the camera every 10s.
    assert mon.update(15.0, 50.0) == "arrived"
    assert mon.note_empty_scene(15.0) is False
    assert mon.present is True
    assert mon.update(15.0, 60.0) is None  # no repeated arrived edge!


def test_voice_accept_at_baseline_neither_false_departs_nor_wipes_baseline(isolated_db):
    from core import identity
    from core.speaker_id import SpeakerResult

    departures = []
    identity.register_departure_cb(lambda: departures.append("departed"))

    # Case A: explicit baseline 150 cm, user speaks from couch while ToF reads 150 cm.
    ok, _, _ = identity.calibrate_empty_scene(150.0)
    assert ok
    who, reason = identity.apply_voice_result(
        SpeakerResult("accept", "Sean", 0.78, 2.5, "neural_accept"),
        now=100.0,
        tof_cm=150.0,
    )
    assert who == "Sean" and reason == "voice_accept"
    assert identity.is_present() is False
    assert identity.update_tof(150.0, now=101.0) is None
    assert identity.update_tof(150.0, now=125.0) is None  # NO false departure!
    assert departures == []
    assert identity.snapshot(now=126.0)["active_speaker"] == "Sean"

    # Case B: auto baseline 80 cm, user speaks from couch while ToF reads 80 cm.
    identity.reset_for_tests(clear_callbacks=True)
    assert identity.note_empty_scene(80.0) is True
    who, reason = identity.apply_voice_result(
        SpeakerResult("accept", "Sean", 0.78, 2.5, "neural_accept"),
        now=200.0,
        tof_cm=80.0,
    )
    assert who == "Sean"
    snap = identity.snapshot(now=201.0)
    assert snap["tof_baseline_cm"] == 80.0  # baseline NOT wiped!
    assert snap["tof_present"] is False
    # Later real desk arrival at 50 cm and departure at 80 cm works cleanly.
    assert identity.update_tof(50.0, now=210.0) == "arrived"
    assert identity.update_tof(80.0, now=220.0) is None
    assert identity.update_tof(80.0, now=240.0) == "departed"


def test_identity_disk_carry_preserves_original_timestamp():
    from core.identity import IdentityState

    st = IdentityState(continuity_secs=600.0)
    # Restored disk carry from 500 s ago must expire 100 s later, not 600 s later.
    who, reason = st.on_voice_verdict("abstain", "Sean", carried=True, carried_at=1000.0, now=1500.0)
    assert who == "Sean" and reason == "voice_carried_disk"
    assert st.speaker_at == 1000.0
    who2, reason2 = st.on_voice_verdict("abstain", None, now=1605.0)
    assert who2 is None and reason2 == "abstain_unknown"


# ── 2. Unified IdentityState & Coordinator ───────────────────────────────────

def test_identity_state_voice_priority_and_safe_cross_modal_confirmation():
    from core.identity import IdentityState

    st = IdentityState(continuity_secs=600.0, face_confirm_window_secs=45.0)

    # Face seen alone NEVER sets active_speaker.
    st.on_face_seen("Sean", now=100.0)
    assert st.active_speaker is None
    assert st.last_face == "Sean"

    # Abstain with NO lean_name (e.g. too_short / short_low_score) is NOT confirmed by face.
    who, reason = st.on_voice_verdict("abstain", None, lean_name=None, now=105.0)
    assert who is None and reason == "abstain_unknown"

    # Abstain with NON-matching lean_name is NEVER hijacked by last_face.
    who, reason = st.on_voice_verdict("abstain", None, lean_name="Ally", now=106.0)
    assert who is None and reason == "abstain_unknown"

    # Abstain with MATCHING lean_name within 45 s IS confirmed.
    who, reason = st.on_voice_verdict("abstain", None, lean_name="Sean", now=110.0)
    assert who == "Sean" and reason == "voice_face_confirmed"

    # Decisive voice reject immediately clears active_speaker even with fresh matching face.
    who, reason = st.on_voice_verdict("reject", None, now=115.0)
    assert who is None and reason == "voice_reject"
    assert st.active_speaker is None

    # Stale face (> 45 s) cannot confirm a borderline lean.
    who, reason = st.on_voice_verdict("abstain", None, lean_name="Sean", now=160.0)
    assert who is None and reason == "abstain_unknown"

    # Accept sets continuity, abstain carries without refreshing expiry, then expires.
    who, reason = st.on_voice_verdict("accept", "Sean", now=200.0)
    assert who == "Sean" and reason == "voice_accept"
    who, reason = st.on_voice_verdict("abstain", None, now=700.0)
    assert who == "Sean" and reason == "voice_carried"
    assert st.speaker_at == 200.0  # NOT extended
    who, reason = st.on_voice_verdict("abstain", None, now=805.0)
    assert who is None and reason == "abstain_unknown"


def test_identity_coordinator_tof_departure_fires_callbacks_and_persists_baseline(isolated_db):
    from core import identity
    from core.speaker_id import SpeakerResult

    cleared_calls = []
    identity.register_departure_cb(lambda: cleared_calls.append("departed"))

    ok, _, base = identity.calibrate_empty_scene(150.0)
    assert ok and base == 150.0
    assert isolated_db.kv_get("tof_empty_baseline_cm") == {"baseline_cm": 150.0, "explicit": True}

    # Person arrives at 60 cm, voice accepted, face seen.
    assert identity.update_tof(60.0, now=1000.0) == "arrived"
    who, reason = identity.apply_voice_result(
        SpeakerResult("accept", "Sean", 0.72, 2.5, "neural_accept"),
        now=1001.0,
        tof_cm=60.0,
    )
    assert who == "Sean" and reason == "voice_accept"
    identity.record_face_seen("Sean", now=1001.0)
    snap = identity.snapshot(now=1002.0)
    assert snap["active_speaker"] == "Sean"
    assert snap["last_face"] == "Sean"
    assert snap["tof_present"] is True

    # Sustained departure for 20 s clears continuity and fires departure callbacks.
    assert identity.update_tof(150.0, now=1010.0) is None
    assert identity.update_tof(150.0, now=1030.0) == "departed"
    assert cleared_calls == ["departed"]
    snap2 = identity.snapshot(now=1031.0)
    assert snap2["active_speaker"] is None
    assert snap2["last_face"] is None
    assert snap2["tof_present"] is False


# ── 3. SQLite Identities Table & Brain Integration ───────────────────────────

def test_db_identities_crud_validation_and_ordering(isolated_db, monkeypatch):
    from core import config

    monkeypatch.setattr(config, "_OWNER_PROFILE", {"name": "Devon Mercer", "honorific": "Master"})

    # Rejects invalid / reserved names and invalid roles.
    with pytest.raises(ValueError):
        isolated_db.upsert_identity("../etc/passwd")
    with pytest.raises(ValueError):
        isolated_db.upsert_identity("Unknown")
    with pytest.raises(ValueError):
        isolated_db.upsert_identity("Ally", role="emperor")

    # Upserts with sanitized honorific (strips control chars/newlines/brackets, caps at 40).
    r_guest = isolated_db.upsert_identity("Zara", role="guest", honorific="Lady\n[INJECT]  " + "X" * 50)
    assert r_guest["role"] == "guest"
    assert "\n" not in r_guest["honorific"]
    assert "[" not in r_guest["honorific"]
    assert len(r_guest["honorific"]) <= 40

    r_house = isolated_db.upsert_identity("Ally", role="household", honorific="Lady")
    assert r_house["role"] == "household" and r_house["honorific"] == "Lady"

    # Owner defaults to 'owner' automatically when role=None.
    r_owner = isolated_db.upsert_identity("Devon", honorific="Archmagos")
    assert r_owner["role"] == "owner" and r_owner["honorific"] == "Archmagos"

    # Updating honorific=None preserves existing honorific.
    r_house2 = isolated_db.upsert_identity("ally")
    assert r_house2["role"] == "household" and r_house2["honorific"] == "Lady"

    # Ordering: owner -> household -> guest.
    rows = isolated_db.list_identities()
    assert [r["display_name"] for r in rows] == ["Devon", "Ally", "Zara"]

    assert isolated_db.delete_identity("zara") is True
    assert isolated_db.get_identity("Zara") is None
    assert isolated_db.delete_identity("zara") is False


def test_brain_dynamic_roles_time_of_day_greeting_and_purge(isolated_db, monkeypatch):
    from core import brain, config, identity, memory

    monkeypatch.setattr(config, "_OWNER_PROFILE", {"name": "Devon Mercer", "honorific": "Master"})
    monkeypatch.setattr(config, "SKULL_NAME", "Omega-7")

    isolated_db.upsert_identity("Ally", role="household", honorific="Lady")
    isolated_db.upsert_identity("Bram", role="guest", honorific="Dr.")

    # Time-of-day greetings respect hour and household/guest honorifics.
    g_morn = brain.generate_morning_greeting("Ally", hour=8)
    g_aft = brain.generate_morning_greeting("Ally", hour=14)
    g_eve = brain.generate_morning_greeting("Bram", hour=20)
    g_vis = brain.generate_morning_greeting(None, hour=19)
    assert "Lady Ally" in g_morn and ("Good morning" in g_morn or "Morning" in g_morn)
    assert "Lady Ally" in g_aft and ("Good afternoon" in g_aft or "Afternoon" in g_aft)
    assert "Dr. Bram" in g_eve and ("Good evening" in g_eve or "Evening" in g_eve)
    assert "Good evening" in g_vis

    # _respond_impl injects household role & honorific into system_suffix.
    captured = {}

    def _fake_run_conv(**kwargs):
        captured["system_suffix"] = kwargs.get("system_suffix", "")
        return "Acknowledged, Lady Ally."

    monkeypatch.setattr(brain._llm, "run_conversation", _fake_run_conv)
    monkeypatch.setattr(memory, "store_in_background", lambda *a, **kw: None)

    spoken, _ = brain._respond_impl("What is the weather?", speaker_name="Ally")
    assert "Ally" in spoken
    assert "registered household member" in captured["system_suffix"]
    assert "Lady Ally" in captured["system_suffix"]

    # _execute_purge_identity wipes SQLite identities row and unified identity state.
    identity.record_face_seen("Bram", now=100.0)
    msg = brain._execute_purge_identity("Bram")
    assert "identity registry record" in msg
    assert isolated_db.get_identity("Bram") is None
    assert identity.snapshot(now=101.0)["last_face"] is None


# ── 4. speaker_id lean_name, clear_continuity & add_voice_sample ─────────────

def test_speaker_id_lean_name_continuity_and_add_sample(tmp_path, monkeypatch):
    from core import config, speaker_id

    voices_dir = tmp_path / "voices"
    monkeypatch.setattr(speaker_id, "VOICES_DIR", voices_dir)
    monkeypatch.setattr(speaker_id, "MODEL_PATH", voices_dir / "speaker_embeddings.npz")
    monkeypatch.setattr(speaker_id, "_LAST_SPEAKER_PATH", tmp_path / "last_speaker.json")
    monkeypatch.setattr(speaker_id, "_last_confident", None)
    monkeypatch.setattr(speaker_id, "_last_confident_loaded", True)
    monkeypatch.setattr(speaker_id, "_loaded_model_name", speaker_id.active_model_name())
    monkeypatch.setattr(speaker_id, "_loaded_model_sig", None)
    monkeypatch.setattr(config, "SPEAKER_COSINE_THRESHOLD", 0.45)
    monkeypatch.setattr(config, "SPEAKER_AMBIGUITY_BAND", 0.10)
    monkeypatch.setattr(config, "SPEAKER_ID_MARGIN", 0.06)

    v_sean = np.array([1.0, 0.0, 0.0], dtype=np.float32)
    v_ally = np.array([0.0, 1.0, 0.0], dtype=np.float32)
    monkeypatch.setattr(speaker_id, "_speaker_models", {"Sean": [v_sean], "Ally": [v_ally]})

    # Borderline with clean margin -> lean_name='Sean'.
    # cos(probe, Sean) = 0.40, cos(probe, Ally) = 0.0 -> margin 0.40 >= 0.06
    probe_border = np.array([0.40, 0.0, np.sqrt(1.0 - 0.16)], dtype=np.float32)
    monkeypatch.setattr(speaker_id, "_extract_voiced_pcm", lambda _b: (np.zeros(32000, dtype=np.float32), 2.0))
    monkeypatch.setattr(speaker_id, "_embed_pcm", lambda _p, **_kw: probe_border)
    res_border = speaker_id.identify_speaker_result(b"fakewav", update_continuity=False)
    assert res_border.status == "abstain" and res_border.reason == "borderline"
    assert res_border.lean_name == "Sean"

    # Borderline tie (margin < 0.06) -> lean_name must be None!
    probe_tie = np.array([0.40, 0.38, np.sqrt(1.0 - 0.40**2 - 0.38**2)], dtype=np.float32)
    monkeypatch.setattr(speaker_id, "_embed_pcm", lambda _p, **_kw: probe_tie)
    res_tie = speaker_id.identify_speaker_result(b"fakewav", update_continuity=False)
    assert res_tie.status == "abstain" and res_tie.reason == "borderline"
    assert res_tie.lean_name is None

    # clear_continuity removes memory + disk continuity cleanly.
    speaker_id._remember_confident("Sean")
    assert speaker_id._last_confident is not None
    assert (tmp_path / "last_speaker.json").exists()
    speaker_id.clear_continuity()
    assert speaker_id._last_confident is None
    assert not (tmp_path / "last_speaker.json").exists()

    # add_voice_sample rejects < 1.0s voiced speech.
    monkeypatch.setattr(speaker_id, "_extract_voiced_pcm", lambda _b: (np.zeros(8000, dtype=np.float32), 0.6))
    ok, msg = speaker_id.add_voice_sample("Sean", _make_wav_bytes(1.0))
    assert not ok and "1.0s" in msg

    # add_voice_sample rolls back saved WAV if training fails.
    monkeypatch.setattr(speaker_id, "_extract_voiced_pcm", lambda _b: (np.zeros(32000, dtype=np.float32), 2.0))
    monkeypatch.setattr(speaker_id, "train_speaker_model", lambda: "Training failed: disk full")
    ok, msg = speaker_id.add_voice_sample("NewGuest", _make_wav_bytes(2.0))
    assert not ok and "failed" in msg.lower()
    assert not (voices_dir / "NewGuest").exists()


# ── 5. face_rec add_face_sample quality & multi-face guard ───────────────────

def test_face_rec_add_face_sample_guards_and_rollback(tmp_path, monkeypatch):
    pytest.importorskip("cv2")
    from core import face_rec

    faces_dir = tmp_path / "faces"
    monkeypatch.setattr(face_rec, "FACES_DIR", faces_dir)
    monkeypatch.setattr(face_rec, "MODEL_PATH", faces_dir / "face_model.pkl")
    monkeypatch.setattr(face_rec, "_embeddings_db", {})

    frame = np.full((720, 1280, 3), 128, dtype=np.uint8)

    # Rejects 0 faces.
    monkeypatch.setattr(face_rec, "detect_faces", lambda _f, score_threshold=0.6: [])
    ok, msg = face_rec.add_face_sample("Sean", frame)
    assert not ok and "no face" in msg.lower()

    # Rejects >1 faces (multi-person frame cannot poison one person's profile).
    monkeypatch.setattr(face_rec, "detect_faces", lambda _f, score_threshold=0.6: [np.ones(15), np.ones(15)])
    ok, msg = face_rec.add_face_sample("Sean", frame)
    assert not ok and "multiple faces" in msg.lower()

    # Rejects low quality.
    monkeypatch.setattr(face_rec, "detect_faces", lambda _f, score_threshold=0.6: [np.ones(15)])
    monkeypatch.setattr(face_rec, "assess_face_quality", lambda _f, _r, **_kw: (False, {"reason": "too_blurry"}))
    ok, msg = face_rec.add_face_sample("Sean", frame)
    assert not ok and "too_blurry" in msg

    # Rolls back saved image if train() fails.
    monkeypatch.setattr(face_rec, "assess_face_quality", lambda _f, _r, **_kw: (True, {"reason": "ok", "pose_bucket": "center", "iod": 60.0}))
    monkeypatch.setattr(face_rec, "train", lambda: "Training failed: boom")
    ok, msg = face_rec.add_face_sample("NewGuest", frame)
    assert not ok and "failed" in msg.lower()
    assert not (faces_dir / "NewGuest").exists()


# ── 6. Authenticated Web Remote Biometrics HTTP API ──────────────────────────

@pytest.fixture
def web_server(isolated_db, tmp_path, monkeypatch):
    from core import config, web

    monkeypatch.setattr(config, "is_configured", lambda: True)
    monkeypatch.setattr(config, "USER_DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "_OWNER_PROFILE", {"name": "Devon Mercer", "honorific": "Master"})
    monkeypatch.setattr(web, "_sessions", {})
    web._bio_reset_for_tests()

    token = web._new_session()
    server = web.ThreadingHTTPServer(("127.0.0.1", 0), web.WebRequestHandler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    yield port, token
    server.shutdown()
    server.server_close()
    web._bio_reset_for_tests()


def _http_req(port: int, method: str, path: str, *, token: str | None = None, body=None, content_type: str = "application/json"):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    headers = {"Host": f"127.0.0.1:{port}"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if isinstance(body, (dict, list)):
        payload = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = content_type
    elif isinstance(body, (bytes, bytearray)):
        payload = bytes(body)
        headers["Content-Type"] = content_type
    else:
        payload = b""
    conn.request(method, path, body=payload, headers=headers)
    resp = conn.getresponse()
    raw = resp.read()
    status = resp.status
    conn.close()
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except Exception:
        parsed = raw.decode("utf-8", errors="replace")
    return status, parsed


def test_web_biometrics_auth_guard_and_profiles_api(web_server, monkeypatch):
    port, token = web_server
    from core import speaker_id

    monkeypatch.setattr(speaker_id, "profile_stats", lambda: {"Devon": {"samples": 8, "templates": 24}})

    # Unauthenticated API calls are blocked (401).
    st, _ = _http_req(port, "GET", "/api/biometrics")
    assert st == 401
    st, _ = _http_req(port, "POST", "/api/biometrics/profile", body={"name": "Ally", "role": "household"})
    assert st == 401

    # Authenticated SPA route serves #view-biometrics HTML.
    st, html = _http_req(port, "GET", "/biometrics", token=token)
    assert st == 200 and 'id="view-biometrics"' in html

    # Upsert profile & verify merged GET /api/biometrics response.
    st, body = _http_req(
        port, "POST", "/api/biometrics/profile",
        token=token,
        body={"name": "Ally", "role": "household", "honorific": "Lady"},
    )
    assert st == 200 and body["ok"] is True and body["profile"]["role"] == "household"

    # Reserved / bad names rejected with 400; primary owner cannot be demoted from 'owner'.
    st, body = _http_req(port, "POST", "/api/biometrics/profile", token=token, body={"name": "Unknown", "role": "guest"})
    assert st == 400 and body["ok"] is False
    st, body = _http_req(port, "POST", "/api/biometrics/profile", token=token, body={"name": "Devon", "role": "guest"})
    assert st == 400 and "primary owner" in body["error"].lower()

    st, body = _http_req(port, "GET", "/api/biometrics", token=token)
    assert st == 200 and body["ok"] is True
    by_name = {p["name"]: p for p in body["profiles"]}
    assert "Devon Mercer" not in by_name  # no duplicate owner row alongside "Devon"
    assert by_name["Devon"]["voice_samples"] == 8
    assert by_name["Devon"]["voice_templates"] == 24
    assert by_name["Devon"]["is_primary_owner"] is True
    assert by_name["Ally"]["role"] == "household" and by_name["Ally"]["honorific"] == "Lady"


def test_web_biometrics_test_voice_staged_add_sample_single_consume(web_server, monkeypatch):
    port, token = web_server
    from core import speaker_id

    seen_flags = []

    def _fake_id(wav_bytes, *, update_continuity=True, wake_wav=None):
        seen_flags.append(update_continuity)
        return speaker_id.SpeakerResult("accept", "Sean", 0.78, 2.2, "neural_accept")

    added = []
    monkeypatch.setattr(speaker_id, "identify_speaker_result", _fake_id)
    monkeypatch.setattr(speaker_id, "add_voice_sample", lambda name, wb: (added.append((name, len(wb))) or True, "Added ok"))

    wav = _make_wav_bytes(2.0)
    st, body = _http_req(port, "POST", "/api/biometrics/test_voice", token=token, body=wav, content_type="audio/wav")
    assert st == 200 and body["ok"] is True
    assert seen_flags == [False]  # strictly read-only!
    assert body["can_add_sample"] is True and body["sample_id"]

    sample_id = body["sample_id"]
    # Invalid name fails BEFORE consuming sample_id.
    st, err = _http_req(
        port, "POST", "/api/biometrics/add_sample",
        token=token,
        body={"kind": "voice", "name": "Unknown", "sample_id": sample_id},
    )
    assert st == 400

    # Valid commit consumes sample_id once.
    st, ok_body = _http_req(
        port, "POST", "/api/biometrics/add_sample",
        token=token,
        body={"kind": "voice", "name": "Sean", "sample_id": sample_id},
    )
    assert st == 200 and ok_body["ok"] is True
    assert len(added) == 1 and added[0][0] == "Sean"

    # Replaying the same sample_id is rejected (single-consume).
    st, replay = _http_req(
        port, "POST", "/api/biometrics/add_sample",
        token=token,
        body={"kind": "voice", "name": "Sean", "sample_id": sample_id},
    )
    assert st == 400 and "expired" in replay["error"].lower()

    # Fresh unit (no_models yet) still measures voiced speech so it can stage its first clip.
    monkeypatch.setattr(
        speaker_id,
        "identify_speaker_result",
        lambda _wb, **_kw: speaker_id.SpeakerResult("abstain", None, None, 0.0, "no_models"),
    )
    monkeypatch.setattr(speaker_id, "_extract_voiced_pcm", lambda _wb: (np.zeros(32000, dtype=np.float32), 2.1))
    st_fresh, fresh_body = _http_req(port, "POST", "/api/biometrics/test_voice", token=token, body=wav, content_type="audio/wav")
    assert st_fresh == 200 and fresh_body["can_add_sample"] is True and fresh_body["voiced_secs"] == pytest.approx(2.1, abs=0.05)


def test_web_biometrics_bidirectional_mutex_and_main_runner_handoff(web_server, monkeypatch):
    port, token = web_server
    from core import speaker_id, web

    # 1. Holding add_sample blocks concurrent enroll, purge, and second add_sample with 409.
    add_started = threading.Event()
    add_release = threading.Event()

    monkeypatch.setattr(
        speaker_id,
        "identify_speaker_result",
        lambda _wb, **_kw: speaker_id.SpeakerResult("accept", "Sean", 0.8, 2.0, "neural_accept"),
    )

    def _slow_add(name, _wb):
        add_started.set()
        add_release.wait(timeout=3.0)
        return True, "Added ok"

    monkeypatch.setattr(speaker_id, "add_voice_sample", _slow_add)
    st, body = _http_req(port, "POST", "/api/biometrics/test_voice", token=token, body=_make_wav_bytes(2.0), content_type="audio/wav")
    assert st == 200
    sample_id = body["sample_id"]

    add_result = []
    t_add = threading.Thread(
        target=lambda: add_result.append(
            _http_req(port, "POST", "/api/biometrics/add_sample", token=token, body={"kind": "voice", "name": "Sean", "sample_id": sample_id})
        ),
        daemon=True,
    )
    t_add.start()
    assert add_started.wait(timeout=2.0)

    # While add_sample runs, enroll, purge, and add_sample all get 409.
    st_e, _ = _http_req(port, "POST", "/api/biometrics/enroll", token=token, body={"kind": "voice", "name": "Ally"})
    assert st_e == 409
    st_p, _ = _http_req(port, "POST", "/api/biometrics/purge", token=token, body={"name": "Sean"})
    assert st_p == 409
    st_a2, _ = _http_req(port, "POST", "/api/biometrics/add_sample", token=token, body={"kind": "voice", "name": "Sean", "sample_id": "other"})
    assert st_a2 == 409

    add_release.set()
    t_add.join(timeout=3.0)
    assert add_result and add_result[0][0] == 200

    # 2. When main-loop runner is active, enroll queues job & wakes cancel event instead of spawning thread.
    cancel_evt = threading.Event()
    web.register_cancel_event(cancel_evt)
    web.set_biometrics_runner_active(True)
    try:
        st_q, q_body = _http_req(port, "POST", "/api/biometrics/enroll", token=token, body={"kind": "face", "name": "Ally"})
        assert st_q == 202 and q_body["started"] is True
        assert cancel_evt.is_set()
        job = web.pop_biometrics_enroll_job()
        assert job is not None and job[1:] == ("face", "Ally")
        job_tok = job[0]
        # test_face is blocked with 409 while enrollment holds mutex.
        st_tf, _ = _http_req(port, "POST", "/api/biometrics/test_face", token=token)
        assert st_tf == 409
        # run_under_bio_op NEVER falls through unlocked when the mutex stays held.
        ran_unlocked = []
        busy_msg = web.run_under_bio_op("purge", lambda: ran_unlocked.append(True), wait_secs=0.05)
        assert ran_unlocked == [] and "busy" in busy_msg.lower()
        # A stale token finish cannot release the active enrollment's lock.
        web.finish_biometrics_enroll_job(False, "stale", token=job_tok + 999)
        assert web.is_biometrics_busy() is True
        web.finish_biometrics_enroll_job(True, "Visage registered successfully for Ally.", token=job_tok)
        st_g, g_body = _http_req(port, "GET", "/api/biometrics", token=token)
        assert st_g == 200 and g_body["busy"] is False and g_body["enrollment"]["last_ok"] is True

        # 3. Enroll returns 409 while an eye-code confirmation is armed.
        web.issue_confirm_code()
        try:
            st_c, c_body = _http_req(port, "POST", "/api/biometrics/enroll", token=token, body={"kind": "face", "name": "Ally"})
            assert st_c == 409 and "confirmation" in c_body["error"].lower()
        finally:
            web.clear_confirm_code()
    finally:
        web.register_cancel_event(None)
        web.set_biometrics_runner_active(False)


def test_pending_maintenance_expiry_and_unprompted_speech_gate(monkeypatch):
    from core import display, eyes, main, web

    eye_calls = []
    disp_calls = []
    monkeypatch.setattr(eyes, "set_confirming", lambda v: eye_calls.append(v))
    monkeypatch.setattr(display, "idle", lambda: disp_calls.append("idle"))

    web.issue_confirm_code()
    assert web.has_active_confirm_code() is True
    pending = ("purge", "Ally", 1000.0)

    # Active & immediately listening -> defers announcements.
    assert main._should_defer_unprompted_speech(pending, skip_wake_word=True, now=990.0) is True
    # Active but back in wake-word wait (unanswered silence) -> MUST NOT defer (prevents spin).
    assert main._should_defer_unprompted_speech(pending, skip_wake_word=False, now=990.0) is False
    # Expired -> never defers even with skip_wake_word=True.
    assert main._should_defer_unprompted_speech(pending, skip_wake_word=True, now=1001.0) is False

    # Cleanup before expiry leaves prompt intact.
    assert main._cleanup_expired_maintenance(pending, now=995.0) == pending
    assert web.has_active_confirm_code() is True

    # Cleanup after expiry clears prompt, eye indicator, confirm code, and display.
    assert main._cleanup_expired_maintenance(pending, now=1001.0) is None
    assert web.has_active_confirm_code() is False
    assert eye_calls == [None]
    assert disp_calls == ["idle"]


def test_web_biometrics_test_face_enroll_purge_and_calibrate_tof(web_server, monkeypatch):
    port, token = web_server
    from core import camera, proximity, speaker_id, web

    # 1. Test Face returns raw scores & sample_id for single non-blank face, and blocks blank frames.
    class _FakeMatch:
        name = "Sean"
        accepted = True
        score = 0.6123
        runner_up_name = "Ally"
        runner_up_score = 0.2100
        margin = 0.4023
        det_score = 0.94
        reason = "match"
        embedder = "sface"

    bright_frame = np.full((120, 160, 3), 120, dtype=np.uint8)
    bright_frame[::2, ::2] = 170
    monkeypatch.setattr(camera, "capture_and_identify_all", lambda: (bright_frame, [_FakeMatch()], True))
    monkeypatch.setattr(camera, "_encode_display_jpeg", lambda _f, quality=72: b"\xff\xd8\xff\xd9")

    st, body = _http_req(port, "POST", "/api/biometrics/test_face", token=token)
    assert st == 200 and body["ok"] is True
    assert body["face_found"] is True and body["blank_frame"] is False
    assert body["can_add_sample"] is True and body["sample_id"]
    assert body["matches"][0]["score"] == pytest.approx(0.6123, abs=1e-4)
    assert body["preview_jpeg_b64"]

    dark_frame = np.zeros((120, 160, 3), dtype=np.uint8)
    assert camera.is_frame_blank(dark_frame) is True
    assert camera.is_frame_blank(bright_frame) is False
    monkeypatch.setattr(camera, "capture_and_identify_all", lambda: (dark_frame, [], False))
    st_dark, dark_body = _http_req(port, "POST", "/api/biometrics/test_face", token=token)
    assert st_dark == 200 and dark_body["blank_frame"] is True and dark_body["can_add_sample"] is False

    # 2. Single-flight background enroll blocks concurrent enroll, test_face & purge with 409.
    gate = threading.Event()
    started = threading.Event()

    def _slow_register(name):
        started.set()
        gate.wait(timeout=3.0)
        return f"Voice registration complete for {name} (6 samples)."

    monkeypatch.setattr(speaker_id, "register_voice", _slow_register)
    st, e1 = _http_req(port, "POST", "/api/biometrics/enroll", token=token, body={"kind": "voice", "name": "Ally"})
    assert st == 202 and e1["started"] is True
    assert started.wait(timeout=2.0)

    st_dup, _ = _http_req(port, "POST", "/api/biometrics/enroll", token=token, body={"kind": "voice", "name": "Bram"})
    assert st_dup == 409
    st_purge_busy, _ = _http_req(port, "POST", "/api/biometrics/purge", token=token, body={"name": "Ally"})
    assert st_purge_busy == 409

    gate.set()
    for _ in range(40):
        st_get, st_body = _http_req(port, "GET", "/api/biometrics", token=token)
        if not st_body["enrollment"]["running"]:
            break
        time.sleep(0.05)
    assert st_body["enrollment"]["running"] is False
    assert st_body["enrollment"]["last_ok"] is True

    # 3. Purge ALWAYS requires physical eye-code confirmation: 503 when unhooked, 202 when hooked.
    st_p_unhooked, _ = _http_req(port, "POST", "/api/biometrics/purge", token=token, body={"name": "Ally"})
    assert st_p_unhooked == 503

    purge_requests = []
    cancel_evt = threading.Event()
    web.register_cancel_event(cancel_evt)
    web.register_purge_request_cb(lambda n: (purge_requests.append(n) or "awaiting code"))
    try:
        st_p, p_body = _http_req(port, "POST", "/api/biometrics/purge", token=token, body={"name": "Ally"})
        assert st_p == 202 and p_body["ok"] is True and p_body["confirmation_required"] is True
        assert purge_requests == ["Ally"]
        assert cancel_evt.is_set()
    finally:
        web.register_cancel_event(None)
        web.register_purge_request_cb(None)

    # 4. Calibrate ToF: unavailable -> 503, too close -> 400, valid -> 200, reset -> 200.
    monkeypatch.setattr(proximity, "available", lambda: False)
    st_unavail, _ = _http_req(port, "POST", "/api/biometrics/calibrate_tof", token=token)
    assert st_unavail == 503

    monkeypatch.setattr(proximity, "available", lambda: True)
    monkeypatch.setattr(proximity, "read_cm_average", lambda samples=5: 15.0)
    st_close, _ = _http_req(port, "POST", "/api/biometrics/calibrate_tof", token=token)
    assert st_close == 400

    monkeypatch.setattr(proximity, "read_cm_average", lambda samples=5: 82.4)
    st_cal, cal_body = _http_req(port, "POST", "/api/biometrics/calibrate_tof", token=token)
    assert st_cal == 200 and cal_body["baseline_cm"] == pytest.approx(82.4, abs=0.1)

    st_rst, rst_body = _http_req(port, "POST", "/api/biometrics/calibrate_tof", token=token, body={"reset": True})
    assert st_rst == 200 and rst_body["baseline_cm"] is None
