"""Wave 2 security & secret-scrub regression tests."""

from __future__ import annotations

import http.client
import json
import pathlib
import stat
import sys
import threading
import urllib.parse

import numpy as np
import pytest


# ── 1. Secret & PII scrub (L-1, L-2) ─────────────────────────────────────────

def test_no_committed_secrets_or_personal_tailnet_domain():
    import re
    root = pathlib.Path(__file__).resolve().parent.parent

    web_src = (root / "core/web.py").read_text(encoding="utf-8")
    assert not re.search(r"\.ts\.net\b", web_src), "Hardcoded Tailscale domain found in core/web.py"
    index_src = (root / "core/static/index.html").read_text(encoding="utf-8")
    assert not re.search(r"\.ts\.net\b", index_src), "Hardcoded Tailscale domain found in core/static/index.html"

    schema_src = (root / "core/tools_schema.py").read_text(encoding="utf-8")
    assert not re.search(r"192\.168\.\d+\.\d+", schema_src), "LAN IP leaked in core/tools_schema.py"
    assert "192.0.2.50" in schema_src
    assert "01P00A000000000" in schema_src
    assert "12345678" in schema_src

    foundry_md = (root / "FOUNDRY_VTT_BRIDGE.md").read_text(encoding="utf-8")
    assert not re.search(r"192\.168\.\d+\.\d+", foundry_md), "LAN IP leaked in FOUNDRY_VTT_BRIDGE.md"
    assert "<your-tailnet>.ts.net" in foundry_md

    gi = (root / ".gitignore").read_text(encoding="utf-8")
    for pat in ("*.db", "/home_assistant.json", "/home_assistant.token", "*.token", "web_sessions.json"):
        assert pat in gi
    assert "\nhome_assistant.*\n" not in gi  # must not match tracked core/home_assistant.py


# ── 2. .env injection & Bambu/Cast validation (C-2, M-2) ─────────────────────

def test_set_env_vars_rejects_injection_and_sets_0600(tmp_path, monkeypatch):
    from core import config

    env_path = tmp_path / ".env"
    monkeypatch.setattr(config, "env_file", lambda: env_path)

    with pytest.raises(ValueError):
        config.set_env_vars({"GOOD_KEY": "ok\nEVIL=1"})
    with pytest.raises(ValueError):
        config.set_env_vars({"GOOD_KEY": "ok\rEVIL=1"})
    with pytest.raises(ValueError):
        config.set_env_vars({"GOOD_KEY": "ok\x00EVIL"})
    with pytest.raises(ValueError):
        config.set_env_vars({"BAD KEY": "val"})

    config.set_env_vars({"TEST_KEY": "safe_value"})
    assert env_path.read_text(encoding="utf-8").strip() == "TEST_KEY=safe_value"
    if sys.platform != "win32":
        assert stat.S_IMODE(env_path.stat().st_mode) == 0o600


def test_cast_and_bambu_validation_and_no_access_code_leak(monkeypatch):
    from core import brain

    monkeypatch.setattr(brain, "_current_turn_from_web", False)
    assert "Invalid cast device name" in brain._tool_set_cast_target({"device_name": "Living Room\nEVIL=1"})
    assert "Invalid cast device name" in brain._tool_set_cast_target({"device_name": "Living;rm -rf /"})

    confirmed = []
    monkeypatch.setattr(brain, "_CONFIRM_ACTION_CB", lambda action, arg: confirmed.append((action, arg)) or "eye-code")
    res = brain._tool_connect_bambu_printer({
        "ip_address": "192.0.2.50",
        "serial_number": "01P00A000000000",
        "access_code": "secretcode99",
    })
    assert res == "eye-code"
    assert confirmed and confirmed[0][0] == "connect_bambu_printer"

    # When applying directly (e.g. after confirmation), timeout message must NEVER echo access_code.
    from core import bambu_ctrl, config

    class _FakeMonitor:
        connected = False
        def start(self): pass
        def stop(self): pass

    monkeypatch.setattr(config, "set_env_vars", lambda *a, **k: None)
    monkeypatch.setattr(bambu_ctrl, "get_monitor", lambda: None)
    monkeypatch.setattr(bambu_ctrl, "BambuMonitor", _FakeMonitor)
    import time as _t
    monkeypatch.setattr(_t, "sleep", lambda _s: None)
    out = brain._apply_bambu_printer_config("192.0.2.50", "01P00A000000000", "secretcode99")
    assert "secretcode99" not in out


# ── 3. Role-based tool gating & eye-code confirmation (C-1, C-4) ─────────────

def test_role_based_tool_gating_owner_household_guest_unknown(monkeypatch):
    from core import brain

    # Guests & unknown voices: hard-blocked from HA, memory edits, camera snapshots, biometrics, system cmds.
    # Also verify _execute_tool fails CLOSED by default (no role arg -> treated as unknown).
    assert "Permission denied" in brain._execute_tool("reboot_system", {})
    for role in ("guest", "unknown"):
        names = {t["name"] for t in brain.get_active_tools_for_game("Warhammer 40k", role=role)}
        for blocked in (
            "home_assistant_states", "home_assistant_control",
            "remember_fact", "forget_fact", "update_fact",
            "capture_and_describe_surroundings",
            "reboot_system", "shutdown_system", "self_update", "switch_personality",
            "connect_bambu_printer", "set_cast_target", "set_honorific", "purge_identity",
            "register_face", "register_voice",
        ):
            assert blocked not in names, f"{blocked} exposed to {role}"
            err = brain._execute_tool(blocked, {}, role=role)
            assert "Permission denied" in err

    # Household: allowed HA lights/switches/media, blocked from HA scripts & owner-only tools (incl. biometrics).
    hh_names = {t["name"] for t in brain.get_active_tools_for_game("Warhammer 40k", role="household")}
    assert "reboot_system" not in hh_names
    assert "remember_fact" not in hh_names
    assert "capture_and_describe_surroundings" not in hh_names
    assert "register_voice" not in hh_names
    assert "register_face" not in hh_names
    assert "Permission denied" in brain._execute_tool("register_voice", {"name": "Ally"}, role="household")
    assert "Permission denied" in brain._execute_tool("reboot_system", {}, role="household")
    assert "Permission denied" in brain._execute_tool("forget_fact", {"query": "coffee"}, role="household")
    assert "Permission denied" in brain._execute_tool(
        "home_assistant_control", {"entity_id": "script.unlock_front_door", "action": "run"}, role="household"
    )
    called_ha = []
    monkeypatch.setitem(brain._TOOL_REGISTRY, "home_assistant_control", lambda args: called_ha.append(args) or "ok")
    assert brain._execute_tool(
        "home_assistant_control", {"entity_id": "light.living_room", "action": "turn_on"}, role="household"
    ) == "ok"
    assert brain._execute_tool(
        "home_assistant_control", {"entity_id": "media_player.den", "action": "media_pause"}, role="household"
    ) == "ok"
    assert len(called_ha) == 2

    # Owner & authenticated web remote get full access.
    owner_names = {t["name"] for t in brain.get_active_tools_for_game("Warhammer 40k", role="owner")}
    assert "reboot_system" in owner_names and "remember_fact" in owner_names


def test_canonical_owner_collapse_and_new_owner_enrollment_requires_eye_code(tmp_path, monkeypatch):
    from core import brain, camera, config, face_rec, speaker_id

    monkeypatch.setattr(config, "_OWNER_PROFILE", {"name": "Devon Mercer", "aliases": ["Chief"]})
    # With no folders on disk yet, all owner variants collapse to one canonical name ("Devon").
    empty = [tmp_path / "faces", tmp_path / "voices"]
    assert config.canonical_identity_name("Devon Mercer", search_dirs=empty) == "Devon"
    assert config.canonical_identity_name("devon", search_dirs=empty) == "Devon"
    assert config.canonical_identity_name("Chief", search_dirs=empty) == "Devon"

    # Even when NO profile exists yet, enrolling an owner name by voice MUST trigger eye-code!
    monkeypatch.setattr(face_rec, "has_profile", lambda _n: False)
    monkeypatch.setattr(speaker_id, "has_profile", lambda _n: False)
    gated = []
    monkeypatch.setattr(brain, "_OVERWRITE_FACE_CB", lambda n: gated.append(("face", n)) or "eye-code")
    monkeypatch.setattr(brain, "_OVERWRITE_VOICE_CB", lambda n: gated.append(("voice", n)) or "eye-code")
    monkeypatch.setattr(camera, "register_face", lambda n: "direct-face")
    monkeypatch.setattr(speaker_id, "register_voice", lambda n: "direct-voice")
    monkeypatch.setattr(brain, "_current_turn_from_web", False)

    assert brain._tool_register_face({"name": "Chief"}) == "eye-code"
    assert brain._tool_register_voice({"name": "Devon Mercer"}) == "eye-code"
    assert gated == [("face", "Devon"), ("voice", "Devon")]

    # Cross-modality & DB non-guest identity check (B4): even if Ally has NO voice profile,
    # having a household DB identity OR a face profile MUST trigger eye-code!
    from core import db
    monkeypatch.setattr(db, "_DB_PATH", tmp_path / "b4.db")
    monkeypatch.setattr(db, "_initialized_path", None)
    db.close_thread_conn()
    db.init_db()
    db.upsert_identity("Ally", role="household")
    assert brain._enrollment_requires_eye_code("Ally") is True
    assert brain._tool_register_voice({"name": "Ally"}) == "eye-code"


def test_local_shortcuts_enforce_owner_role_and_eye_codes(tmp_path, monkeypatch):
    from core import config, db, intents, main, speaker_id

    monkeypatch.setattr(db, "_DB_PATH", tmp_path / "local.db")
    monkeypatch.setattr(db, "_initialized_path", None)
    db.close_thread_conn()
    db.init_db()
    monkeypatch.setattr(config, "_OWNER_PROFILE", {"name": "Devon Mercer"})
    monkeypatch.setattr(speaker_id, "enrolled_names", lambda: ["Devon"])
    spoken = []
    armed = []
    monkeypatch.setattr(main, "_say", lambda _t, txt: spoken.append(txt) or False)
    monkeypatch.setattr(main, "_arm_eye_code_if_needed", lambda a: armed.append(a))

    # Non-owner blocked from local maintenance, personality switch, honorific, web access code, and cast toggle.
    t_guest = main._Turn("reboot yourself", "reboot yourself", None, None, from_web=False)
    assert main._h_maintenance_command(intents.Intent("maintenance", {"action": "reboot"}), t_guest) is True
    assert t_guest.pending_maintenance is None and "denied" in spoken[-1].lower()

    assert main._h_personality_switch(intents.Intent("personality_switch", {"target": "jax"}), t_guest) is True
    assert t_guest.pending_maintenance is None and "denied" in spoken[-1].lower()

    assert main._h_honorific(intents.Intent("honorific", {"name": "Lord"}), t_guest) is True
    assert t_guest.pending_maintenance is None and "denied" in spoken[-1].lower()

    assert main._h_web_access_code(intents.Intent("web_access_code", {}), t_guest) is True
    assert "denied" in spoken[-1].lower()

    assert main._h_voice_output(intents.Intent("voice_output", {"cast": True}), t_guest) is True
    assert t_guest.pending_maintenance is None and "denied" in spoken[-1].lower()
    assert armed == []

    # Recognized owner gets physical 4-digit eye-code confirmation for reboot, switch, honorific, cast toggle.
    t_owner = main._Turn("reboot yourself", "reboot yourself", "Devon", None, from_web=False)
    assert main._h_maintenance_command(intents.Intent("maintenance", {"action": "reboot"}), t_owner) is True
    assert t_owner.pending_maintenance is not None and t_owner.pending_maintenance[0] == "reboot"

    t_sw = main._Turn("switch to jax", "switch to jax", "Devon", None, from_web=False)
    assert main._h_personality_switch(intents.Intent("personality_switch", {"target": "jax"}), t_sw) is True
    assert t_sw.pending_maintenance is not None and t_sw.pending_maintenance[0] == "switch_personality"

    t_hon = main._Turn("call me Archmagos", "call me archmagos", "Devon", None, from_web=False)
    assert main._h_honorific(intents.Intent("honorific", {"name": "Archmagos"}), t_hon) is True
    assert t_hon.pending_maintenance is not None and t_hon.pending_maintenance[0] == "set_honorific"

    t_cast = main._Turn("cast on", "cast on", "Devon", None, from_web=False)
    assert main._h_voice_output(intents.Intent("voice_output", {"cast": True}), t_cast) is True
    assert t_cast.pending_maintenance is not None and t_cast.pending_maintenance[0] == "set_cast_target"
    assert "do not say that it has happened" not in spoken[-1].lower()
    assert armed == ["reboot", "switch_personality", "set_honorific", "set_cast_target"]


# ── 4. Memory hardening (H-5) ────────────────────────────────────────────────

def test_memory_hardening_limits_and_owner_gate(tmp_path, monkeypatch):
    from core import db, memory

    monkeypatch.setattr(db, "_DB_PATH", tmp_path / "mem.db")
    monkeypatch.setattr(db, "_initialized_path", None)
    db.close_thread_conn()
    db.init_db()

    # Cap at 250 chars and strip newlines.
    memory.remember("Line1\nLine2 " + "X" * 300, personality="omega7")
    stored = memory.load_longterm(personality="omega7")
    assert len(stored) == 1
    assert "\n" not in stored[0]
    assert len(stored[0]) <= 250

    for i in range(4):
        memory.remember(f"Coffee preference item {i}", personality="omega7")

    # Reject short query (<3 chars) and bulk wipe (>3 matches without force).
    assert "Refused" in memory.forget("co", personality="omega7")
    assert "Refused" in memory.forget("coffee", personality="omega7")
    assert len(memory.load_longterm(personality="omega7")) == 5

    # Explicit force=True permits bulk removal.
    assert "Erased" in memory.forget("coffee", personality="omega7", force=True)
    assert len(memory.load_longterm(personality="omega7")) == 1

    # Non-owner background extraction must NOT call LLM.
    called = []
    monkeypatch.setattr(memory._llm, "simple", lambda *a, **k: called.append(a) or "[]")
    memory.extract_and_store("I live on Mars now and love cats", "Noted.", personality="omega7", is_owner=False)
    assert called == []


# ── 5. Web Remote auth, setup lockdown, CSRF, revocation, headers (H-1, H-2, M-3) ──

@pytest.fixture
def web_srv(tmp_path, monkeypatch):
    from core import config, db, web

    monkeypatch.setattr(config, "USER_DATA_DIR", tmp_path)
    monkeypatch.setattr(db, "_DB_PATH", tmp_path / "web.db")
    monkeypatch.setattr(db, "_initialized_path", None)
    db.close_thread_conn()
    db.init_db()
    monkeypatch.setattr(web, "_sessions", {})
    monkeypatch.setattr(web, "_login_failures", web.collections.deque())
    monkeypatch.setattr(web, "_login_failures_by_ip", {})
    monkeypatch.setattr(web, "_https_enabled", False)

    server = web.ThreadingHTTPServer(("127.0.0.1", 0), web.WebRequestHandler, max_workers=4)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    yield port, web
    server.shutdown()
    server.server_close()


def _raw_req(port: int, method: str, path: str, headers: dict | None = None, body: bytes = b""):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    hdrs = {"Host": f"127.0.0.1:{port}"}
    if headers:
        hdrs.update(headers)
    conn.request(method, path, body=body, headers=hdrs)
    resp = conn.getresponse()
    raw = resp.read()
    status = resp.status
    resp_headers = dict(resp.getheaders())
    conn.close()
    return status, resp_headers, raw


def test_web_setup_mode_lockdown(web_srv, monkeypatch):
    port, web = web_srv
    from core import config, wifi_provisioner

    monkeypatch.setattr(config, "is_configured", lambda: False)
    monkeypatch.setattr(wifi_provisioner, "get_status", lambda: {"connected": False, "is_ap": True})

    # Setup endpoints allowed and /api/state returns minimal payload with is_configured: False.
    st, hdrs, raw = _raw_req(port, "GET", "/api/state")
    assert st == 200
    body = json.loads(raw.decode())
    assert body["is_configured"] is False
    assert body["configured"] is False
    assert "logs" not in body and "vox" not in body and "master_name" not in body
    assert hdrs.get("X-Content-Type-Options") == "nosniff"
    assert hdrs.get("X-Frame-Options") == "DENY"
    assert hdrs.get("Referrer-Policy") == "same-origin"

    # Admin APIs blocked with 403 while unconfigured.
    for path in ("/api/memory", "/api/biometrics", "/api/camera_stream.mjpeg"):
        st, _, _ = _raw_req(port, "GET", path)
        assert st == 403
    st, _, _ = _raw_req(port, "POST", "/api/command", body=b'{"command":"hi"}')
    assert st == 403


def test_web_post_only_login_logout_revocation_csrf_and_open_redirect(web_srv, monkeypatch):
    port, web = web_srv
    from core import config

    monkeypatch.setattr(config, "is_configured", lambda: True)
    code = web.issue_access_code()

    # GET ?code= must NOT log in!
    st, hdrs, _ = _raw_req(port, "GET", f"/?code={code}")
    assert st == 303 and "/login" in hdrs.get("Location", "")
    assert "omega7_session=" not in hdrs.get("Set-Cookie", "")

    st, hdrs, _ = _raw_req(port, "GET", f"/login?code={code}")
    assert st == 200  # login form, NOT authenticated
    assert "omega7_session=" not in hdrs.get("Set-Cookie", "")

    # POST /login rejects cross-site Origin: null (without Sec-Fetch-Site: same-origin),
    # allows real same-origin browser POST (Origin: http://host OR Origin: null + Sec-Fetch-Site: same-origin),
    # and sanitizes tab-embedded open redirect `/\t/evil.com`.
    form_bad = urllib.parse.urlencode({"code": code, "next": "/\t/evil.com"}).encode()
    st, _, _ = _raw_req(
        port, "POST", "/login",
        headers={"Content-Type": "application/x-www-form-urlencoded", "Origin": "null"},
        body=form_bad,
    )
    assert st == 403

    st, hdrs, _ = _raw_req(
        port, "POST", "/login",
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Origin": "null",
            "Sec-Fetch-Site": "same-origin",
        },
        body=form_bad,
    )
    assert st == 303
    assert hdrs.get("Location") == "/"
    cookie = hdrs.get("Set-Cookie", "").split(";")[0]
    assert cookie.startswith("omega7_session=")

    # Authenticated request succeeds.
    st, _, _ = _raw_req(port, "GET", "/api/memory", headers={"Cookie": cookie})
    assert st == 200

    # Origin: null on POST is rejected as cross-site (403).
    st, _, _ = _raw_req(
        port, "POST", "/api/wake",
        headers={"Cookie": cookie, "Origin": "null"},
    )
    assert st == 403

    # GET /logout is refused (405); POST /logout revokes the session server-side!
    st, _, _ = _raw_req(port, "GET", "/logout", headers={"Cookie": cookie})
    assert st == 405

    st, _, _ = _raw_req(port, "POST", "/logout", headers={"Cookie": cookie})
    assert st == 303

    # Revoked cookie is now rejected (401).
    st, _, _ = _raw_req(port, "GET", "/api/memory", headers={"Cookie": cookie})
    assert st == 401

    # Revoke-all wipes every active session.
    tok1 = web._new_session()
    tok2 = web._new_session()
    st, _, raw = _raw_req(port, "POST", "/api/auth/revoke_all", headers={"Authorization": f"Bearer {tok1}"})
    assert st == 200 and json.loads(raw.decode())["revoked"] >= 2
    assert web._session_valid(tok1) is False
    assert web._session_valid(tok2) is False


# ── 6. Subprocess, Pickle-Free Face DB, SFace Pin, SSRF, RSS Cap (H-3, H-4, M-2) ─

def test_tts_fallback_uses_stdin_not_positional_arg(monkeypatch):
    from core import tts

    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["kwargs"] = kwargs

    monkeypatch.setattr(tts.subprocess, "run", fake_run)
    monkeypatch.setattr(tts.sys, "platform", "linux")
    tts.synthesize_fallback("-v en+f3 --evil-flag hello")
    assert captured["cmd"] == ["espeak", "-s", "150", "--stdin"]
    assert captured["kwargs"].get("input") == "-v en+f3 --evil-flag hello"


def test_wifi_ssid_validation_rejects_option_injection(monkeypatch):
    from core import wifi_provisioner

    ok, msg = wifi_provisioner.connect_network("--help")
    assert not ok and "'-'" in msg
    ok2, msg2 = wifi_provisioner.connect_network("Home\nNet")
    assert not ok2 and "control" in msg2.lower()
    ok3, msg3 = wifi_provisioner.connect_network("A" * 33)
    assert not ok3 and "32-byte" in msg3

    # Verify nmcli args do NOT pass a bogus '--' positional argument (B2).
    cmds = []

    class _OkProc:
        returncode = 0
        stdout = ""
        stderr = ""

    monkeypatch.setattr(wifi_provisioner.subprocess, "run", lambda cmd, **k: cmds.append(cmd) or _OkProc())
    ok4, _ = wifi_provisioner.connect_network("HomeNet", "secret123")
    assert ok4 is True
    assert all("--" not in c for c in cmds)
    assert any(c[:5] == ["nmcli", "device", "wifi", "connect", "HomeNet"] for c in cmds)


def test_face_rec_pickle_free_npz_roundtrip_and_sface_sha256_check(tmp_path, monkeypatch):
    pytest.importorskip("cv2")
    from core import face_rec

    # Ensure pickle is no longer imported in face_rec.
    assert not hasattr(face_rec, "pickle")

    model_path = tmp_path / "face_embeddings.npz"
    monkeypatch.setattr(face_rec, "FACES_DIR", tmp_path)
    monkeypatch.setattr(face_rec, "MODEL_PATH", model_path)
    monkeypatch.setattr(face_rec, "_embeddings_db", {})
    monkeypatch.setattr(face_rec, "_loaded_embedder", None)
    monkeypatch.setattr(face_rec, "_failed_model_sig", None)
    monkeypatch.setattr(face_rec, "active_embedder_name", lambda: "sface")

    v = np.zeros(128, dtype=np.float32)
    v[0] = 1.0
    face_rec._atomic_save_model({"model_version": face_rec.MODEL_VERSION, "embedder": "sface", "profiles": {"Devon": [v]}})
    assert model_path.exists()
    with np.load(model_path, allow_pickle=False) as arc:
        assert "__meta__" in arc

    assert face_rec.load_model(allow_background_retrain=False) is True
    assert "Devon" in face_rec._embeddings_db

    # SFace downloader rejects SHA-256 mismatch.
    target = tmp_path / "models" / "face_recognition_sface_2021dec.onnx"
    monkeypatch.setattr(face_rec, "_resolve_sface_path", lambda: target)

    class _BadResp:
        def raise_for_status(self): pass
        def iter_content(self, chunk_size=65536):
            yield b"tampered-model-bytes"

    monkeypatch.setattr(face_rec.requests, "get", lambda *a, **k: _BadResp())
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        face_rec.ensure_model_exists()
    assert not target.exists()


def test_art_ssrf_guard_blocks_private_and_non_http_urls():
    from core import brain

    for bad in (
        "file:///etc/passwd",
        "http://127.0.0.1:8080/api/state",
        "http://169.254.169.254/latest/meta-data/",
        "http://192.168.1.1/admin",
        "http://localhost/secret",
        "https://omega7.local/api/state",
        "http://user:pass@example.com/a.png",
    ):
        img, why = brain._art_fetch_image(bad)
        assert img is None and "blocked unsafe image URL" in why, f"Failed to block {bad}"


def test_guardian_rss_enforces_2mb_cap(monkeypatch):
    from core import search

    class _HugeResp:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self, n=-1):
            return b"A" * (search._RSS_MAX_BYTES + 1)

    monkeypatch.setattr(search.urllib.request, "urlopen", lambda *a, **k: _HugeResp())
    with pytest.raises(ValueError, match="2 MB"):
        search._fetch_guardian_rss()
