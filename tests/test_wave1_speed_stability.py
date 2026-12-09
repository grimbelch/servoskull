"""Wave 1 tests — speed, latency, stability, caching, and bounded concurrency."""

from __future__ import annotations

import threading
import time
import urllib.request
from unittest.mock import MagicMock

import numpy as np
import pytest


# ── core/llm.py ───────────────────────────────────────────────────────────────

def test_conversation_thinking_kwargs_model_versions(monkeypatch):
    from core import config, llm

    monkeypatch.setattr(config, "CLAUDE_THINKING", "disabled")
    # Only Sonnet 5.5 accepts between_tools.
    assert llm._conversation_thinking_kwargs("claude-sonnet-5-5") == {"thinking": {"type": "between_tools"}}
    assert llm._conversation_thinking_kwargs("claude-sonnet-5-5-20260401") == {"thinking": {"type": "between_tools"}}
    # Opus 5.5, Fable, Mythos reject both disabled and between_tools -> omit thinking.
    assert llm._conversation_thinking_kwargs("claude-opus-5-5") == {}
    assert llm._conversation_thinking_kwargs("claude-fable-1") == {}
    assert llm._conversation_thinking_kwargs("claude-mythos-1") == {}
    # All other models accept disabled.
    assert llm._conversation_thinking_kwargs("claude-opus-5") == {"thinking": {"type": "disabled"}}
    assert llm._conversation_thinking_kwargs("claude-sonnet-5") == {"thinking": {"type": "disabled"}}
    assert llm._conversation_thinking_kwargs("claude-haiku-5-5") == {"thinking": {"type": "disabled"}}
    assert llm._conversation_thinking_kwargs("claude-haiku-4-5-20251001") == {"thinking": {"type": "disabled"}}
    assert llm._conversation_thinking_kwargs("claude-sonnet-4-6") == {"thinking": {"type": "disabled"}}
    assert llm._conversation_thinking_kwargs("claude-3-7-sonnet-20250219") == {"thinking": {"type": "disabled"}}

    monkeypatch.setattr(config, "CLAUDE_THINKING", "low")
    assert llm._conversation_thinking_kwargs("claude-sonnet-5-5") == {"output_config": {"effort": "low"}}

    monkeypatch.setattr(config, "CLAUDE_THINKING", "adaptive")
    assert llm._conversation_thinking_kwargs("claude-sonnet-5-5") == {}


def test_system_blocks_1h_vs_5m_ttl():
    from core import llm

    long_blocks = llm._system_blocks("Static system prompt", long_ttl=True)
    assert len(long_blocks) == 1
    assert long_blocks[0]["cache_control"] == {"type": "ephemeral", "ttl": "1h"}

    short_blocks = llm._system_blocks("Mood prompt", long_ttl=False)
    assert len(short_blocks) == 1
    assert short_blocks[0]["cache_control"] == {"type": "ephemeral"}


def test_normalize_messages_preserves_leading_assistant_and_merges_consecutive():
    from core import llm

    raw = [
        {"role": "assistant", "content": "Good morning!"},
        {"role": "assistant", "content": "Still morning."},
        {"role": "user", "content": "Hi"},
        {"role": "user", "content": "Are you there?"},
        {"role": "assistant", "content": "Yes."},
        {"role": "assistant", "content": "Ready."},
    ]
    norm = llm._normalize_messages(raw)
    assert [m["role"] for m in norm] == ["user", "assistant", "user", "assistant"]
    assert norm[0]["content"] == "(session resumed)"
    assert norm[1]["content"] == "Good morning!\n\nStill morning."
    assert norm[2]["content"] == "Hi\n\nAre you there?"
    assert norm[3]["content"] == "Yes.\n\nReady."


def test_set_breakpoints_skips_latest_on_round_zero():
    from core import llm

    msgs = [
        {"role": "user", "content": "old q"},
        {"role": "assistant", "content": "old a"},
        {"role": "user", "content": "new q"},
    ]
    llm._set_breakpoints(msgs, history_end=1, include_latest=False)
    assert msgs[1]["content"][-1]["cache_control"] == {"type": "ephemeral"}
    assert isinstance(msgs[2]["content"], str)  # untouched on round 0

    llm._set_breakpoints(msgs, history_end=1, include_latest=True)
    assert msgs[2]["content"][-1]["cache_control"] == {"type": "ephemeral"}


# ── core/db.py ────────────────────────────────────────────────────────────────

def test_db_init_wal_once_and_checkpoint(tmp_path, monkeypatch):
    from core import db

    test_db = tmp_path / "wave1.db"
    monkeypatch.setattr(db, "_DB_PATH", test_db)
    monkeypatch.setattr(db, "_initialized_path", None)
    db.close_thread_conn()

    db.init_db()
    assert db._initialized_path == str(test_db)
    conn = db._get_conn()
    mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    timeout = conn.execute("PRAGMA busy_timeout").fetchone()[0]
    assert mode.lower() == "wal"
    assert timeout >= 15000

    db.kv_set("k1", {"v": 42})
    assert db.kv_get("k1") == {"v": 42}
    db.checkpoint("TRUNCATE")
    db.close_thread_conn()


# ── core/brain.py ─────────────────────────────────────────────────────────────

def test_active_tools_applies_both_forbidden_and_game_filters(monkeypatch):
    from core import brain, config

    # Jax forbids WFRP/Necromunda tools even if active_game is set to wfrp.
    monkeypatch.setattr(
        config,
        "PERSONALITY",
        {"forbidden_tools": ["whfrp_lookup_equipment", "roll_whfrp_dice", "start_campaign"]},
    )
    jax_tools = {t["name"] for t in brain.get_active_tools_for_game("WFRP")}
    assert "whfrp_lookup_equipment" not in jax_tools
    assert "roll_whfrp_dice" not in jax_tools
    assert "start_campaign" not in jax_tools
    assert "necromunda_gang_rule" not in jax_tools

    # Omega-7 (no forbidden_tools) gets necromunda_gang_rule only in necromunda mode,
    # and WFRP tools only in WFRP mode (both "WFRP" and "Warhammer Fantasy Roleplay").
    monkeypatch.setattr(config, "PERSONALITY", {"forbidden_tools": []})
    wfrp_tools = {t["name"] for t in brain.get_active_tools_for_game("WFRP")}
    necro_tools = {t["name"] for t in brain.get_active_tools_for_game("necromunda")}
    assert "necromunda_gang_rule" not in wfrp_tools
    assert "necromunda_gang_rule" in necro_tools
    assert "whfrp_lookup_equipment" in wfrp_tools
    assert "start_campaign" in wfrp_tools
    assert "whfrp_lookup_equipment" not in necro_tools


# ── core/vad.py ───────────────────────────────────────────────────────────────

def test_silero_vad_feed_chunks_returns_per_chunk_probs():
    from core.vad import CHUNK, SAMPLE_RATE, SileroVAD

    fake_sess = MagicMock()
    calls = []

    def fake_run(out_names, feed_dict):
        calls.append(len(calls) + 1)
        prob = 0.1 * len(calls)
        return np.array([[prob]], dtype=np.float32), np.zeros((2, 1, 128), dtype=np.float32)

    fake_sess.run.side_effect = fake_run
    v = SileroVAD.__new__(SileroVAD)
    v._session = fake_sess
    v._sr = np.array(SAMPLE_RATE, dtype=np.int64)
    v._lock = threading.Lock()
    v.reset()

    # 2.5 chunks -> should emit exactly 2 probabilities and buffer the half-chunk.
    samples = np.zeros(CHUNK * 2 + CHUNK // 2, dtype=np.int16)
    probs = v.feed_chunks(samples)
    assert len(probs) == 2
    assert pytest.approx(probs, abs=1e-5) == [0.1, 0.2]

    # Another 0.5 chunk -> completes the 3rd chunk.
    probs2 = v.feed_chunks(np.zeros(CHUNK - CHUNK // 2, dtype=np.int16))
    assert len(probs2) == 1
    assert pytest.approx(probs2[0], abs=1e-5) == 0.3


# ── core/quiet.py & core/mood.py RAM caches ───────────────────────────────────

def test_quiet_ram_cache_hits_and_write_through(tmp_path, monkeypatch):
    from core import db, quiet

    monkeypatch.setattr(db, "_DB_PATH", tmp_path / "q.db")
    monkeypatch.setattr(db, "_initialized_path", None)
    db.close_thread_conn()
    db.init_db()
    quiet._cache = None
    quiet._cache_db_path = None

    orig_kv_get = db.kv_get
    reads = []

    def spy_get(key, default=None):
        reads.append(key)
        return orig_kv_get(key, default)

    monkeypatch.setattr(db, "kv_get", spy_get)

    assert quiet.is_silent() in (True, False)
    assert len(reads) == 1  # single DB read on cold cache, not 2
    quiet.is_silent()
    quiet.is_in_sleep_hours()
    quiet.get_sleep_schedule()
    assert len(reads) == 1  # subsequent reads served from RAM

    quiet.set_silent(True)
    assert quiet.is_silent() is True
    assert len(reads) == 1


def test_mood_ram_cache_hits_and_write_through(tmp_path, monkeypatch):
    from core import db, mood

    monkeypatch.setattr(db, "_DB_PATH", tmp_path / "m.db")
    monkeypatch.setattr(db, "_initialized_path", None)
    db.close_thread_conn()
    db.init_db()
    mood._cache = None
    mood._cache_db_path = None

    orig_kv_get = db.kv_get
    reads = []

    def spy_get(key, default=None):
        reads.append(key)
        return orig_kv_get(key, default)

    monkeypatch.setattr(db, "kv_get", spy_get)

    assert mood.get() == "DUTIFUL"
    assert len(reads) == 1
    assert mood.get() == "DUTIFUL"
    assert len(reads) == 1
    mood.set_mood("VIGILANT")
    assert mood.get() == "VIGILANT"
    assert len(reads) == 1


# ── core/wifi_provisioner.py TTL cache ────────────────────────────────────────

def test_wifi_status_ttl_cache_and_force(monkeypatch):
    from core import wifi_provisioner

    wifi_provisioner._invalidate_status_cache()
    calls = []

    class FakeProc:
        def __init__(self, stdout):
            self.returncode = 0
            self.stdout = stdout
            self.stderr = ""

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        if cmd[0] == "nmcli":
            return FakeProc("wlan0:wifi:connected:HomeNet\n")
        return FakeProc("    inet 192.168.1.50/24 brd 192.168.1.255 scope global wlan0\n")

    monkeypatch.setattr(wifi_provisioner.subprocess, "run", fake_run)

    s1 = wifi_provisioner.get_status()
    assert s1["connected"] is True and s1["ssid"] == "HomeNet" and s1["ip"] == "192.168.1.50"
    assert len(calls) == 2

    # Cached hit — zero new subprocess spawns.
    s2 = wifi_provisioner.get_status()
    assert s2 == s1
    assert len(calls) == 2

    # Force bypasses cache.
    wifi_provisioner.get_status(force=True)
    assert len(calls) == 4


# ── core/display.py Condition & font LRU ──────────────────────────────────────

def test_display_wait_for_ocular_frame_notifies_on_blit():
    from PIL import Image
    from core import display

    img = Image.new("RGB", (240, 240), (10, 20, 30))
    start_seq = display._current_frame_seq
    result = {}

    def waiter():
        result["out"] = display.wait_for_ocular_frame(start_seq, timeout=2.0)

    t = threading.Thread(target=waiter, daemon=True)
    t.start()
    time.sleep(0.05)
    display._blit(img)
    t.join(timeout=2.0)

    assert not t.is_alive()
    seq, jpeg = result["out"]
    assert seq == start_seq + 1
    assert jpeg is not None and jpeg[:2] == b"\xff\xd8"


def test_display_wait_for_ocular_frame_blocks_when_no_frame_yet(monkeypatch):
    from core import display

    monkeypatch.setattr(display, "_current_frame_image", None)
    monkeypatch.setattr(display, "_current_frame_seq", 0)
    monkeypatch.setattr(display, "_frame_jpeg_cache", (-1, None))

    t0 = time.monotonic()
    seq, jpeg = display.wait_for_ocular_frame(-1, timeout=0.12)
    elapsed = time.monotonic() - t0
    assert seq == 0
    assert jpeg is None
    assert elapsed >= 0.08  # must block on Condition instead of busy-spinning


# ── core/main.py delayed ack & async search filler ───────────────────────────

def test_acknowledge_skips_when_cancelled_early(monkeypatch):
    from core import audio, main

    played = []
    monkeypatch.setattr(main, "_ACK_DELAY_SECS", 0.3)
    monkeypatch.setattr(main, "_ack_wavs", [b"RIFF" + b"\x00" * 60])
    monkeypatch.setattr(audio, "play_wav_bytes", lambda *a, **k: played.append(a))

    cancel = threading.Event()
    t = threading.Thread(target=main._acknowledge, args=(cancel,), daemon=True)
    t.start()
    time.sleep(0.03)
    cancel.set()
    t.join(timeout=1.0)
    assert played == []


def test_announce_search_cancels_pending_ack_and_avoids_double_filler(monkeypatch):
    from core import audio, main

    played = []
    monkeypatch.setattr(main, "_ACK_DELAY_SECS", 0.25)
    monkeypatch.setattr(main, "_ack_wavs", [b"RIFF" + b"A" * 60])
    monkeypatch.setattr(main, "_search_wavs", [b"RIFF" + b"S" * 60])
    monkeypatch.setattr(audio, "play_wav_bytes", lambda wav, **k: played.append(wav))

    main._turn_reply_started.clear()
    main._ack_started_at = 0.0
    cancel = threading.Event()
    main._active_ack_cancel = cancel
    try:
        ack_t = threading.Thread(target=main._acknowledge, args=(cancel,), daemon=True)
        ack_t.start()
        time.sleep(0.03)
        main._announce_search(["web_search"])
        ack_t.join(timeout=1.0)
        time.sleep(0.08)
    finally:
        main._active_ack_cancel = None

    assert cancel.is_set()
    assert played == [b"RIFF" + b"S" * 60]  # only search filler, never both


def test_announce_search_skips_after_recent_ack_or_reply_started(monkeypatch):
    from core import audio, main

    played = []
    monkeypatch.setattr(main, "_search_wavs", [b"RIFF" + b"\x00" * 60])
    monkeypatch.setattr(audio, "play_wav_bytes", lambda *a, **k: played.append(a))

    main._turn_reply_started.clear()
    main._ack_started_at = time.monotonic()
    main._announce_search(["web_search"])
    time.sleep(0.05)
    assert played == []  # suppressed due to recent ack

    main._ack_started_at = 0.0
    main._turn_reply_started.set()
    main._announce_search(["web_search"])
    time.sleep(0.05)
    assert played == []  # suppressed because reply already started


# ── core/web.py bounded HTTP thread pool ──────────────────────────────────────

def test_web_threading_http_server_uses_bounded_pool():
    from core import web

    server = web.ThreadingHTTPServer(("127.0.0.1", 0), web.WebRequestHandler, max_workers=4)
    try:
        assert server._pool._max_workers == 4
        port = server.server_address[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=3) as resp:
            assert resp.status in (200, 401, 403, 404)
    except urllib.error.HTTPError as e:
        assert e.code in (200, 401, 403, 404)
    finally:
        server.shutdown()
        server.server_close()
        assert server._pool_closed is True
