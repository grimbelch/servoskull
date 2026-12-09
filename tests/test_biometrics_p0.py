"""Regression & unit tests for Phase 0b biometric fixes (run on the Pi: python -m pytest tests).

Covers:
  - Canonical identity naming, owner first-name/alias matching, and live honorific
    propagation all the way into brain.respond() (B2)
  - Face recognition: bundled SFace resolution, pluggable FACE_EMBEDDER toggle,
    Top-1/Top-2 margin, outlier-resistant top-2 scoring, disk-backed has_profile,
    dimension-mismatch safety, no-face skip in train(), last-profile purge clearing
    face_model.pkl, non-destructive register_face() failure & successful swap
  - Speaker ID: 3-state accept/reject/abstain verdicts, read-only web audio
    scoring (no local continuity mutation), last-profile purge clearing
    speaker_model.pkl, Jax-safe enrollment prompts, interrupted-backup recovery
  - Main carry-forward respecting decisive rejections + end-to-end
    _execute_purge_identity clearing main._last_identified via callback & __main__ (B1)
  - Physical eye-screen 4-digit confirmation codes: digits, tens/teens words,
    retries up to CONFIRM_CODE_MAX_TRIES, expired fallthrough, tool overwrite gating
  - Per-speaker memory isolation (guests/unknowns cannot replace owner facts)
  - Word-boundary memory purge & paired user+assistant history scrub preserving
    strict role alternation (B3)
  - Wake-word resampling int16 clip guard & real factory_reset
"""

from __future__ import annotations

import io
import json
import sys
import threading
import time
import types
import wave

import numpy as np
import pytest


def _make_sine_wav(freq: float = 220.0, secs: float = 1.5, sr: int = 16000, amp: float = 0.4) -> bytes:
    # Include 0.35s quiet lead/tail so legacy energy-percentile _voiced() sees a real noise floor
    pad = np.zeros(int(sr * 0.35), dtype=np.float32)
    t = np.linspace(0.0, secs, int(sr * secs), endpoint=False, dtype=np.float32)
    tone = amp * np.sin(2.0 * np.pi * freq * t)
    sig = (np.concatenate([pad, tone, pad]) * 32767.0).astype(np.int16)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(sig.tobytes())
    return buf.getvalue()


# ── 1. Canonical names, owner matching & live honorific into brain.respond() ──

def test_canonical_identity_name_and_owner_matching(tmp_path, monkeypatch):
    from core import config

    faces = tmp_path / "faces"
    voices = tmp_path / "voices"
    (faces / "devon").mkdir(parents=True)
    voices.mkdir(parents=True)
    monkeypatch.setattr(config, "_OWNER_PROFILE", {"name": "Devon Mercer", "aliases": ["Chief"]})

    # Existing folder spelling takes precedence so case-duplicate folders are never created
    assert config.canonical_identity_name("Devon", search_dirs=[faces, voices]) == "devon"
    assert config.canonical_identity_name("Devon Mercer", search_dirs=[faces, voices]) == "devon"
    assert config.canonical_identity_name("Chief", search_dirs=[faces, voices]) == "devon"
    assert config.canonical_identity_name("alex", search_dirs=[faces, voices]) == "Alex"
    assert config.canonical_identity_name("McLeod", search_dirs=[faces, voices]) == "McLeod"
    assert config.canonical_identity_name("../etc", search_dirs=[faces, voices]) is None
    assert config.canonical_identity_name("Unknown", search_dirs=[faces, voices]) is None
    assert config.canonical_identity_name("user", search_dirs=[faces, voices]) is None

    # Owner matching accepts full name, first name, and aliases; rejects guests
    assert config.is_owner_name("Devon Mercer") is True
    assert config.is_owner_name("devon") is True
    assert config.is_owner_name("Chief") is True
    assert config.is_owner_name("Northri") is False
    assert config.is_owner_name(None) is False

    # Placeholder "Master" in owner.json does not treat everyone named Master as owner
    monkeypatch.setattr(config, "_OWNER_PROFILE", {"name": "Master"})
    assert config.owner_name() is None
    assert config.is_owner_name("Master") is False


@pytest.mark.skipif(sys.platform == "win32", reason="brain.respond uses Linux strftime %-d")
def test_set_honorific_reaches_brain_respond_live(tmp_path, monkeypatch):
    """Verify B2: updating honorific at runtime reaches the system prompt passed to Claude."""
    from core import brain, config, db, llm

    monkeypatch.setattr(config, "USER_DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "_OWNER_PROFILE", {"name": "Sean", "title": "Master"})
    monkeypatch.setattr(config, "SYSTEM_PROMPT", config.SYSTEM_PROMPT)
    monkeypatch.setattr(config, "OWNER_LOCATION", config.OWNER_LOCATION)
    monkeypatch.setattr(db, "_DB_PATH", tmp_path / "state.db")
    monkeypatch.setattr(db, "_local", threading.local())
    db.init_db()

    captured: dict[str, str] = {}

    def _fake_run_conversation(*, system, system_suffix, **_kw):
        captured["system"] = system
        captured["system_suffix"] = system_suffix
        return "Acknowledged, Magos."

    monkeypatch.setattr(llm, "run_conversation", _fake_run_conversation)
    monkeypatch.setattr(brain._memory, "store_in_background", lambda *a, **kw: None)

    res = config.set_honorific("Magos")
    assert "Magos" in res
    assert "Magos" in config.SYSTEM_PROMPT

    brain.respond("Report status.", speaker_name="Sean")
    assert "Magos" in captured["system"]


# ── 2. Face recognition P0 fixes, disk fallback, swap & embedder toggle ──────

def test_face_rec_prefers_bundled_sface_and_embedder_toggle(tmp_path, monkeypatch):
    pytest.importorskip("cv2")
    from core import config, face_rec

    assert face_rec._BUNDLED_SFACE_PATH.exists()
    assert face_rec._resolve_sface_path() == face_rec._BUNDLED_SFACE_PATH

    monkeypatch.setattr(config, "FACE_EMBEDDER", "edgeface_s")
    monkeypatch.setattr(config, "FACE_EMBEDDER_MODEL_PATH", str(tmp_path / "missing.onnx"))
    assert face_rec.active_embedder_name() == "sface"

    dummy = tmp_path / "edgeface_s_gamma_05.onnx"
    dummy.write_bytes(b"placeholder")
    monkeypatch.setattr(config, "FACE_EMBEDDER_MODEL_PATH", str(dummy))
    assert face_rec.active_embedder_name() == "edgeface_s"


def test_face_rec_margin_outlier_and_dim_mismatch_safety(monkeypatch):
    pytest.importorskip("cv2")
    from core import config, face_rec

    monkeypatch.setattr(config, "FACE_COSINE_THRESHOLD", 0.363)
    monkeypatch.setattr(config, "FACE_ID_MARGIN", 0.08)

    v1 = np.array([1.0, 0.0, 0.0], dtype=np.float32)
    v2 = np.array([0.98, 0.2, 0.0], dtype=np.float32)
    v2 /= np.linalg.norm(v2)
    db = {"Sean": [v1, v1, v1], "Twin": [v2, v2, v2]}
    m = face_rec._match_embedding(v1, db, (0, 0, 50, 50), 0.9, "sface")
    assert not m.accepted
    assert m.name is None
    assert "low_margin" in m.reason

    v_other = np.array([0.0, 1.0, 0.0], dtype=np.float32)
    db2 = {"Sean": [v1, v1, v1], "Northri": [v_other, v_other, v_other]}
    m2 = face_rec._match_embedding(v1, db2, (0, 0, 50, 50), 0.9, "sface")
    assert m2.accepted and m2.name == "Sean" and m2.margin > 0.9

    # Single bad outlier template inside a 3-template profile cannot hijack via max
    assert face_rec._score_profile([v_other, v_other, v1.copy()], v1) == pytest.approx(0.5, abs=0.01)

    # Dimension mismatch returns -1.0 safely instead of raising ValueError
    assert face_rec._cosine(np.ones(128, dtype=np.float32), np.ones(512, dtype=np.float32)) == -1.0


def test_face_rec_disk_fallback_and_interrupted_backup_recovery(tmp_path, monkeypatch):
    pytest.importorskip("cv2")
    from core import face_rec

    faces_dir = tmp_path / "faces"
    backup = faces_dir / ".backup_Sean_12345"
    backup.mkdir(parents=True)
    (backup / "raw_0.jpg").write_bytes(b"img")

    monkeypatch.setattr(face_rec, "FACES_DIR", faces_dir)
    monkeypatch.setattr(face_rec, "MODEL_PATH", faces_dir / "face_model.pkl")
    monkeypatch.setattr(face_rec, "_embeddings_db", {})

    # Even with empty RAM cache and no pickle, disk fallback recovers backup and reports profile
    assert face_rec.has_profile("sean") is True
    assert (faces_dir / "Sean" / "raw_0.jpg").exists()


def test_face_rec_train_skips_nonface_and_clears_on_last_profile_purge(tmp_path, monkeypatch):
    cv2 = pytest.importorskip("cv2")
    from core import face_rec

    faces_dir = tmp_path / "faces"
    model_path = faces_dir / "face_model.pkl"
    monkeypatch.setattr(face_rec, "FACES_DIR", faces_dir)
    monkeypatch.setattr(face_rec, "MODEL_PATH", model_path)
    monkeypatch.setattr(face_rec, "_embeddings_db", {"Sean": [np.ones(128, dtype=np.float32)]})

    sean_dir = faces_dir / "Sean"
    sean_dir.mkdir(parents=True)
    cv2.imwrite(str(sean_dir / "room.jpg"), np.zeros((480, 640, 3), dtype=np.uint8))
    model_path.write_bytes(b"stale-pickle")

    msg = face_rec.train()
    assert "cleared" in msg.lower()
    assert not model_path.exists()
    assert face_rec._embeddings_db == {}


def test_camera_register_face_nondestructive_failure_and_atomic_swap(tmp_path, monkeypatch):
    pytest.importorskip("cv2")
    from core import camera, config, face_rec, sfx

    faces_dir = tmp_path / "faces"
    sean_dir = faces_dir / "Sean"
    sean_dir.mkdir(parents=True)
    existing = sean_dir / "keep_me.jpg"
    existing.write_bytes(b"precious-existing-photo")

    monkeypatch.setattr(config, "CAMERA_ENABLED", True)
    monkeypatch.setattr(face_rec, "FACES_DIR", faces_dir)
    monkeypatch.setattr(camera.time, "sleep", lambda _s: None)
    monkeypatch.setattr(sfx, "play", lambda *a, **kw: None)

    # 1. Failure preserves existing files
    monkeypatch.setattr(camera, "get_camera_backend", lambda: (lambda: np.zeros((480, 640, 3), dtype=np.uint8), lambda: None))
    msg = camera.register_face("Sean")
    assert "failed" in msg.lower() and "preserved" in msg.lower()
    assert existing.read_bytes() == b"precious-existing-photo"

    # 2. Successful capture swaps staging dir atomically and replaces old files
    bright_frame = np.full((480, 640, 3), 120, dtype=np.uint8)
    bright_frame[::2, ::2] = 160  # high std so not blank
    monkeypatch.setattr(camera, "get_camera_backend", lambda: (lambda: bright_frame.copy(), lambda: None))
    monkeypatch.setattr(face_rec, "detect_faces", lambda _f, score_threshold=0.6: [np.ones(15, dtype=np.float32)])
    monkeypatch.setattr(face_rec, "assess_face_quality", lambda _f, _r, **_kw: (True, {"reason": "ok"}))
    monkeypatch.setattr(face_rec, "train", lambda: "trained-ok")

    ok_msg = camera.register_face("Sean")
    assert "registered successfully" in ok_msg.lower()
    assert not existing.exists()
    saved_raws = list(sean_dir.glob("raw_*.jpg"))
    assert len(saved_raws) == 10
    assert not list(faces_dir.glob(".staging_*"))
    assert not list(faces_dir.glob(".backup_*"))


def test_camera_vision_prompt_distinguishes_owner_vs_guest(monkeypatch):
    from core import camera, config

    monkeypatch.setattr(config, "_OWNER_PROFILE", {"name": "Devon Mercer"})
    monkeypatch.setattr(config, "SKULL_NAME", "Omega-7")
    _, owner_prompt = camera._get_vision_prompt("Devon")
    _, guest_prompt = camera._get_vision_prompt("Northri")
    assert "master 'Devon'" in owner_prompt
    assert "master" not in guest_prompt.lower()
    assert "Northri" in guest_prompt


# ── 3. Speaker ID 3-state verdict, read-only web mode, last-profile purge ────

def test_speaker_id_3_state_and_readonly_web_isolation(tmp_path, monkeypatch):
    sid = pytest.importorskip("core.speaker_id")
    from core import config

    monkeypatch.setattr(sid, "_LAST_SPEAKER_PATH", tmp_path / "last_speaker.json")
    monkeypatch.setattr(sid, "_last_confident", None)
    monkeypatch.setattr(sid, "_last_confident_loaded", True)
    monkeypatch.setattr(sid, "_loaded_model_name", None)
    monkeypatch.setattr(config, "SPEAKER_COSINE_THRESHOLD", 0.45)
    monkeypatch.setattr(config, "SPEAKER_AMBIGUITY_BAND", 0.10)

    sean_vec = np.array([1.0, 0.0, 0.0], dtype=np.float32)
    monkeypatch.setattr(sid, "_speaker_models", {"Sean": [sean_vec, sean_vec, sean_vec]})
    monkeypatch.setattr(sid, "_extract_voiced_pcm", lambda _w: (np.ones(16000 * 2, dtype=np.float32), 2.0))

    probe = [np.array([1.0, 0.0, 0.0], dtype=np.float32)]
    monkeypatch.setattr(sid, "_embed_pcm", lambda _pcm, **_kw: probe[0])

    long_wav = _make_sine_wav(secs=1.5)
    r_ok = sid.identify_speaker_result(long_wav, update_continuity=True)
    assert r_ok.status == "accept" and r_ok.name == "Sean"
    assert sid._last_confident is not None

    # Borderline score (0.40 in [0.35, 0.45)) abstains and carries recent speaker
    v_border = np.array([0.40, float(np.sqrt(1.0 - 0.40 ** 2)), 0.0], dtype=np.float32)
    probe[0] = v_border
    r_amb = sid.identify_speaker_result(long_wav, update_continuity=True)
    assert r_amb.status == "abstain" and r_amb.name == "Sean" and r_amb.carried is True

    # Read-only reject (web upload) returns reject WITHOUT evicting local continuity
    probe[0] = np.array([0.0, 1.0, 0.0], dtype=np.float32)
    r_web = sid.identify_speaker_result(long_wav, update_continuity=False)
    assert r_web.status == "reject" and r_web.name is None
    assert sid._last_confident[0] == "Sean"

    # Local-mic reject evicts continuity
    r_local = sid.identify_speaker_result(long_wav, update_continuity=True)
    assert r_local.status == "reject" and r_local.name is None
    assert sid._last_confident is None


def test_speaker_id_last_profile_purge_clears_model_and_cache(tmp_path, monkeypatch):
    sid = pytest.importorskip("core.speaker_id")

    voices_dir = tmp_path / "voices"
    voices_dir.mkdir()
    model_path = voices_dir / "speaker_embeddings.npz"
    model_path.write_bytes(b"stale")
    legacy_pkl = voices_dir / "speaker_model.pkl"
    legacy_pkl.write_bytes(b"stale-legacy")
    last_path = tmp_path / "last_speaker.json"
    last_path.write_text(json.dumps({"name": "Sean", "at": time.time()}))

    monkeypatch.setattr(sid, "VOICES_DIR", voices_dir)
    monkeypatch.setattr(sid, "MODEL_PATH", model_path)
    monkeypatch.setattr(sid, "_LAST_SPEAKER_PATH", last_path)
    monkeypatch.setattr(sid, "_speaker_models", {"Sean": [np.ones(4, dtype=np.float32)]})
    monkeypatch.setattr(sid, "_last_confident", ("Sean", time.time()))

    msg = sid.train_speaker_model()
    assert "cleared" in msg.lower()
    assert not model_path.exists()
    assert not legacy_pkl.exists()
    assert not last_path.exists()
    assert sid._speaker_models == {}
    assert sid._last_confident is None


def test_speaker_id_jax_prompts_have_no_40k_jargon(monkeypatch):
    sid = pytest.importorskip("core.speaker_id")
    from core import config

    monkeypatch.setattr(config, "SKULL_NAME", "Jax")
    qs = sid._enrollment_questions()
    assert len(qs) == sid.VOICE_ENROLLMENT_PROMPT_COUNT
    joined = " ".join(qs).lower()
    assert "omnissiah" not in joined and "mars" not in joined


# ── 4. B1: End-to-end purge clears main._last_identified (callback & __main__) ─

def test_purge_clears_carried_speaker_via_callback_and_dunder_main(tmp_path, monkeypatch):
    """Verify B1: _execute_purge_identity clears main._last_identified even under `python -m core.main`."""
    pytest.importorskip("cv2")
    from core import brain, db, face_rec, speaker_id

    faces_dir = tmp_path / "faces"
    voices_dir = tmp_path / "voices"
    (faces_dir / "Alex").mkdir(parents=True)
    (faces_dir / ".staging_Alex_999").mkdir(parents=True)
    (voices_dir / "Alex").mkdir(parents=True)
    (voices_dir / ".backup_Alex_999").mkdir(parents=True)

    monkeypatch.setattr(face_rec, "FACES_DIR", faces_dir)
    monkeypatch.setattr(face_rec, "MODEL_PATH", faces_dir / "face_model.pkl")
    monkeypatch.setattr(face_rec, "_embeddings_db", {})
    monkeypatch.setattr(speaker_id, "VOICES_DIR", voices_dir)
    monkeypatch.setattr(speaker_id, "MODEL_PATH", voices_dir / "speaker_embeddings.npz")
    monkeypatch.setattr(speaker_id, "_LAST_SPEAKER_PATH", tmp_path / "last_speaker.json")
    monkeypatch.setattr(speaker_id, "_speaker_models", {})
    monkeypatch.setattr(db, "_DB_PATH", tmp_path / "state.db")
    monkeypatch.setattr(db, "_local", threading.local())
    db.init_db()

    # Path A: explicit callback registered by main()
    forgotten: list[str] = []
    monkeypatch.setattr(brain, "_FORGET_CARRIED_SPEAKER_CB", forgotten.append)
    brain._execute_purge_identity("Alex")
    assert forgotten == ["Alex"]
    assert not (faces_dir / ".staging_Alex_999").exists()
    assert not (voices_dir / ".backup_Alex_999").exists()

    # Path B: fallback when running as `python -m core.main` (`__main__`, no `core.main` key)
    (faces_dir / "Alex").mkdir(parents=True)
    forgotten2: list[str] = []
    fake_main = types.SimpleNamespace(forget_carried_speaker=forgotten2.append)
    monkeypatch.setattr(brain, "_FORGET_CARRIED_SPEAKER_CB", None)
    monkeypatch.delitem(sys.modules, "core.main", raising=False)
    monkeypatch.setitem(sys.modules, "__main__", fake_main)
    brain._execute_purge_identity("Alex")
    assert forgotten2 == ["Alex"]


def test_main_carry_forward_respects_decisive_rejection(monkeypatch):
    m = pytest.importorskip("core.main")
    monkeypatch.setattr(m, "_last_identified", None)
    assert m._carry_speaker_forward("Sean") == "Sean"
    assert m._carry_speaker_forward(None, rejected=False) == "Sean"
    assert m._carry_speaker_forward(None, rejected=True) is None
    assert m._last_identified is None
    assert m._carry_speaker_forward(None, rejected=False) is None

    m._carry_speaker_forward("Sean")
    m.forget_carried_speaker("sean")
    assert m._last_identified is None


# ── 5. Physical eye-code confirmation, retries, expiry & overwrite gate ──────

def test_web_confirm_code_digits_tens_teens_repeats_and_independence():
    from core import web

    login_code = web.issue_access_code()

    # Test tens/teens parsing directly
    assert web._extract_code_digits("forty-seven twelve") == "4712"
    assert web._extract_code_digits("the code for you is 4 7 1 2, 4 7 1 2") == "47124712"

    code = web.issue_confirm_code()
    assert len(code) == 4 and code.isdigit()
    assert web.confirm_code_remaining_tries() == web.CONFIRM_CODE_MAX_TRIES

    # Rejects brute-force digit spam (counts as 1 try)
    assert not web.verify_confirm_code("01234567890123")
    assert web.confirm_code_remaining_tries() == web.CONFIRM_CODE_MAX_TRIES - 1

    # Accepts exact repeated dictation ("4712 4712 4712")
    assert web.verify_confirm_code(f"{code} {code} {code}") is True
    assert web.verify_confirm_code(code) is False  # single-use
    assert web._check_access_code(login_code) is True  # web sign-in code untouched


def test_main_eye_code_retry_confirm_and_expired_fallthrough(monkeypatch):
    m = pytest.importorskip("core.main")
    from core import intents, web

    spoken: list[str] = []
    ran: list[tuple] = []
    monkeypatch.setattr(m, "_say", lambda _t, text: spoken.append(text) or False)
    monkeypatch.setattr(m, "_run_maintenance", lambda a, arg, _ow: ran.append((a, arg)))

    code = web.issue_confirm_code()
    wrong = "0000" if code != "0000" else "9999"
    expires = time.time() + 60.0

    # 1. First wrong guess keeps pending_maintenance alive for retry
    turn = m._Turn(wrong, wrong, "Sean", None, pending_maintenance=("overwrite_voice", "Sean", expires))
    assert m._h_maintenance_reply(intents.Intent("maintenance_reply", {"answer": None}), turn) is True
    assert turn.pending_maintenance is not None
    assert not ran

    # 2. Second guess with correct code executes the action
    turn2 = m._Turn(f"it is {code}", f"it is {code}", "Sean", None, pending_maintenance=turn.pending_maintenance)
    assert m._h_maintenance_reply(intents.Intent("maintenance_reply", {"answer": None}), turn2) is True
    assert turn2.pending_maintenance is None
    assert ran == [("overwrite_voice", "Sean")]

    # 3. Expired eye code returns False so an unrelated command is not swallowed
    web.issue_confirm_code()
    turn3 = m._Turn("what time is it", "what time is it", "Sean", None,
                    pending_maintenance=("purge", "Sean", time.time() - 5.0))
    assert m._h_maintenance_reply(intents.Intent("maintenance_reply", {"answer": None}), turn3) is False


def test_brain_overwrite_gate_blocks_unauthenticated_voice_allows_web(monkeypatch):
    pytest.importorskip("cv2")
    from core import brain, camera, face_rec

    gated: list[str] = []
    registered: list[str] = []
    monkeypatch.setattr(face_rec, "has_profile", lambda n: n.lower() == "sean")
    monkeypatch.setattr(brain, "_OVERWRITE_FACE_CB", lambda n: gated.append(n) or "confirm-eye-code")
    monkeypatch.setattr(camera, "register_face", lambda n: registered.append(n) or "ok")

    # Unauthenticated voice turn -> gated by eye code
    monkeypatch.setattr(brain, "_current_turn_from_web", False)
    assert brain._tool_register_face({"name": "Sean"}) == "confirm-eye-code"
    assert gated == ["Sean"] and registered == []

    # Authenticated web remote turn -> allowed directly
    monkeypatch.setattr(brain, "_current_turn_from_web", True)
    assert brain._tool_register_face({"name": "Sean"}) == "ok"
    assert registered == ["Sean"]


# ── 6. Memory isolation & B3 history alternation purge ───────────────────────

def test_memory_guest_cannot_replace_owner_facts(tmp_path, monkeypatch):
    from core import db, llm, memory

    monkeypatch.setattr(db, "_DB_PATH", tmp_path / "state.db")
    monkeypatch.setattr(db, "_local", threading.local())
    db.init_db()
    db.add_memory_fact("Devon lives in Portland", longterm=False, personality="omega7")

    called = []
    monkeypatch.setattr(
        llm,
        "simple",
        lambda *_a, **_kw: called.append(1) or json.dumps([
            {"fact": "Alex lives in Seattle", "replaces": ["Devon lives in Portland"]}
        ]),
    )
    memory.extract_and_store(
        "I live in Seattle",
        "Noted, Alex.",
        personality="omega7",
        speaker_name="Alex",
        is_owner=False,
    )
    facts = db.get_memory_facts(longterm=False, personality="omega7")
    # Wave 2 hardening: non-owners can neither overwrite owner facts nor inject persistent memories.
    assert "Devon lives in Portland" in facts
    assert "Alex lives in Seattle" not in facts
    assert called == []


def test_db_word_boundary_purge_and_paired_history_alternation(tmp_path, monkeypatch):
    """Verify B3: purging a speaker removes both user and paired assistant turns and preserves alternation."""
    from core import db

    monkeypatch.setattr(db, "_DB_PATH", tmp_path / "state.db")
    monkeypatch.setattr(db, "_local", threading.local())
    db.init_db()
    db.add_memory_fact("Al prefers dark roast", longterm=False, personality="omega7")
    db.add_memory_fact("Sean always drinks tea", longterm=False, personality="omega7")

    # Three full exchanges: Al, Sean, Al
    db.append_history("user", "[Al]: Hello from Seattle", personality="omega7")
    db.append_history("assistant", "Greetings Al of Seattle.", personality="omega7")
    db.append_history("user", "[Sean]: What time is it", personality="omega7")
    db.append_history("assistant", "It is noon.", personality="omega7")
    db.append_history("user", "[Al]: Remember my dog Rex", personality="omega7")
    db.append_history("assistant", "Rex is noted, Al.", personality="omega7")

    assert db.remove_facts_by_name("Al") == 1
    assert db.get_memory_facts(longterm=False, personality="omega7") == ["Sean always drinks tea"]

    removed_hist = db.remove_history_by_speaker("Al")
    assert removed_hist == 4  # 2 user rows + 2 paired assistant replies
    hist = db.get_history(personality="omega7")
    assert len(hist) == 2
    assert hist[0]["role"] == "user" and "[Sean]:" in hist[0]["content"]
    assert hist[1]["role"] == "assistant" and "noon" in hist[1]["content"]
    # Verify strict user/assistant alternation and zero residual mentions of Al
    for idx, turn in enumerate(hist):
        assert turn["role"] == ("user" if idx % 2 == 0 else "assistant")
        assert "al" not in turn["content"].lower()


def test_db_purge_unknown_name_does_not_delete_leading_assistant_rows(tmp_path, monkeypatch):
    """Verify R1: purging a nonexistent/misspelled name returns 0 even when history
    starts with an assistant row (e.g. after 60-row trim or record_assistant_turn)."""
    from core import db

    monkeypatch.setattr(db, "_DB_PATH", tmp_path / "state.db")
    monkeypatch.setattr(db, "_local", threading.local())
    db.init_db()

    # Simulate trimmed histories starting with an assistant reply in two personalities
    db.append_history("assistant", "Good morning, Master Sean.", personality="omega7")
    db.append_history("user", "[Sean]: Status report.", personality="omega7")
    db.append_history("assistant", "All systems nominal.", personality="omega7")
    db.append_history("assistant", "Woof! Good morning!", personality="jax")
    db.append_history("user", "[Sean]: Good boy.", personality="jax")

    assert db.remove_history_by_speaker("Alix") == 0
    assert len(db.get_history(personality="omega7")) == 3
    assert len(db.get_history(personality="jax")) == 2

    # Purging another speaker also preserves pre-existing leading assistant rows
    db.append_history("user", "[Alex]: Hi there.", personality="omega7")
    db.append_history("assistant", "Hello Alex.", personality="omega7")
    assert db.remove_history_by_speaker("Alex") == 2
    assert len(db.get_history(personality="omega7")) == 3


# ── 7. Wake-word int16 clipping & factory reset ──────────────────────────────

def test_wake_word_to_target_clips_without_int16_wraparound():
    ww = pytest.importorskip("core.wake_word")
    hot = np.concatenate([np.full(240, -32768, dtype=np.int16), np.full(240, 32767, dtype=np.int16)])
    out = ww._to_target(hot, 48000)
    assert out.dtype == np.int16
    assert out[-20:].min() > 20000


def test_factory_reset_wipes_sqlite_and_biometrics_preserves_rules(tmp_path):
    import factory_reset

    (tmp_path / "state.db").write_bytes(b"sqlite")
    (tmp_path / "state.db-wal").write_bytes(b"wal")
    (tmp_path / "web_sessions.json").write_text("{}")
    (tmp_path / "owner.json").write_text("{}")
    (tmp_path / "eye_style_omega7.json").write_text("{}")
    (tmp_path / ".env").write_text("KEY=1")
    (tmp_path / "faces" / "Sean").mkdir(parents=True)
    (tmp_path / "faces" / "Sean" / "raw_0.jpg").write_bytes(b"img")
    (tmp_path / "voices" / "Sean").mkdir(parents=True)
    (tmp_path / "voices" / "Sean" / "sample_0.wav").write_bytes(b"wav")
    (tmp_path / "wake_clips").mkdir()
    (tmp_path / "wake_clips" / "clip.wav").write_bytes(b"clip")
    (tmp_path / "bardstale").mkdir()
    (tmp_path / "bardstale" / "save.dsk").write_bytes(b"save")
    rules_db = tmp_path / "necromunda_rules.db"
    rules_db.write_bytes(b"keep-rules")

    found = factory_reset.reset_data_dir(tmp_path, dry_run=True)
    assert len(found) >= 10
    assert (tmp_path / "state.db").exists()

    factory_reset.reset_data_dir(tmp_path, dry_run=False)
    for gone in ("state.db", "state.db-wal", "web_sessions.json", ".env", "faces", "voices", "wake_clips", "bardstale"):
        assert not (tmp_path / gone).exists()
    assert rules_db.exists()
