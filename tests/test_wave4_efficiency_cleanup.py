"""Wave 4 verification tests: Pi 5 2 GiB RAM hygiene, subsystem reconnect fixes,
fast model routing, unified ToolSpec gating, factory_reset & static HTML extraction."""

from __future__ import annotations

from collections import OrderedDict
import pathlib
import sys
import threading
import time
from types import SimpleNamespace

import pytest
from PIL import Image


# ── P1-3: Lazy-loaded screensavers ───────────────────────────────────────────

def test_omega7_screensavers_lazy_load_on_demand():
    # Remove any already-imported submodules to test true lazy loading.
    prefix_classic = "personalities.omega7.classic."
    prefix_lore = "personalities.omega7.lore."
    for name in list(sys.modules):
        if (name.startswith(prefix_classic) or name.startswith(prefix_lore)) and not name.endswith(("_phosphor", "_common")):
            sys.modules.pop(name, None)
    for pkg in ("personalities.omega7.screensavers", "personalities.omega7.classic", "personalities.omega7.lore"):
        sys.modules.pop(pkg, None)

    import importlib
    ss = importlib.import_module("personalities.omega7.screensavers")
    names = ss.get_screensaver_names()
    assert len(names) == 48
    assert names == list(ss.SCREENSAVER_ANIMS)

    # Zero animation submodules should be loaded just from importing screensavers!
    loaded_anims = [
        m for m in sys.modules
        if (m.startswith(prefix_classic) or m.startswith(prefix_lore))
        and not m.endswith(("_phosphor", "_common"))
    ]
    assert loaded_anims == [], f"Eagerly imported screensavers at boot: {loaded_anims}"

    # Rendering a single screensaver loads ONLY that screensaver (and its shared helper).
    bezel = Image.new("RGB", (240, 240), (0, 0, 0))
    mask = Image.new("L", (240, 240), 255)
    frame = ss.render_screensaver_frame("pong", bezel, mask, 1.0)
    assert isinstance(frame, Image.Image)
    assert "personalities.omega7.classic.pong" in sys.modules
    assert "personalities.omega7.lore.titan_duel" not in sys.modules


def test_every_omega7_screensaver_name_matches_module_stem():
    """Enforce the lazy-loading invariant: every module's NAME constant equals its filename stem."""
    import ast
    repo_root = pathlib.Path(__file__).resolve().parent.parent
    checked = 0
    for sub in ("classic", "lore"):
        for mod_file in sorted((repo_root / "personalities" / "omega7" / sub).glob("*.py")):
            if mod_file.stem.startswith("_"):
                continue
            tree = ast.parse(mod_file.read_text(encoding="utf-8"), filename=str(mod_file))
            names = [
                n.value.value
                for n in tree.body
                if isinstance(n, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == "NAME" for t in n.targets)
                and isinstance(n.value, ast.Constant)
            ]
            assert names == [mod_file.stem], f"{mod_file} NAME={names!r} != {mod_file.stem!r}"
            checked += 1
    assert checked == 48


# ── P1-3: Bounded caches & queues ────────────────────────────────────────────

def test_announcements_queue_bounded_and_preserves_high_priority():
    from core import announcements as ann

    ann.drain()
    try:
        ann.announce("critical overheating", priority=ann.SAFETY, source="temp")
        for i in range(ann._MAX_QUEUE + 20):
            ann.announce(f"obs-{i}", priority=ann.OBSERVATION, source="camera")
        items = ann.drain()
        assert len(items) == ann._MAX_QUEUE
        # SAFETY item must NEVER be evicted by lower-priority OBSERVATION flood!
        assert items[0].priority == ann.SAFETY
        assert items[0].text == "critical overheating"
        # Most recent observations are retained; oldest observations dropped.
        assert items[-1].text == f"obs-{ann._MAX_QUEUE + 19}"
    finally:
        ann.drain()


def test_announcements_wav_bytes_bounded():
    from core import announcements as ann

    ann.drain()
    try:
        big_wav = b"X" * (6 * 1024 * 1024)
        for i in range(5):
            ann.announce(wav=big_wav, priority=ann.AMBIENT, source=f"hymn-{i}")
        items = ann.drain()
        total_bytes = sum(len(a.wav) for a in items if a.wav)
        assert total_bytes <= ann._MAX_WAV_BYTES
        assert len(items) == 2
    finally:
        ann.drain()


def test_notices_missed_bounded_but_tracks_total_count():
    from core import notices

    notices.acknowledge_all()
    try:
        for i in range(notices._MAX_MISSED + 25):
            notices.add_missed(f"missed-{i}")
        pending = notices.pending()
        assert len(pending) == 1
        assert f"{notices._MAX_MISSED + 25} announcement(s)" in pending[0].text
        _, missed = notices.acknowledge_all()
        assert len(missed) == notices._MAX_MISSED
        assert missed[0] == "missed-25"
        assert missed[-1] == f"missed-{notices._MAX_MISSED + 24}"
        assert notices._missed_total == 0
    finally:
        notices.acknowledge_all()


def test_search_library_cache_lru_bounded_and_prelowercased(tmp_path, monkeypatch):
    from core import search

    monkeypatch.setattr(search, "_library_cache", OrderedDict())
    monkeypatch.setattr(search, "_MAX_CACHED_LIBRARIES", 2)

    dirs = []
    for name in ("game_a", "game_b", "game_c"):
        d = tmp_path / name
        d.mkdir()
        (d / "rule.md").write_text(f"# {name.upper()} Charge Rule\nCharging units roll 2D6.\n", encoding="utf-8")
        dirs.append(d)

    idx_a = search._load_rules_library(dirs[0])
    assert idx_a[0]["title_lower"] == idx_a[0]["title"].lower()
    assert idx_a[0]["text_lower"] == idx_a[0]["text"].lower()
    search._load_rules_library(dirs[1])
    # Touch game_a so game_b becomes LRU.
    search._load_rules_library(dirs[0])
    search._load_rules_library(dirs[2])
    assert len(search._library_cache) == 2
    assert str(dirs[0]) in search._library_cache
    assert str(dirs[2]) in search._library_cache
    assert str(dirs[1]) not in search._library_cache

    res = search._search_rules_library(dirs[2], "charge rule")
    assert "Charging units roll 2D6" in res


def test_art_feed_cache_lru_bounded(monkeypatch):
    from core import brain

    monkeypatch.setattr(brain, "_art_feed_cache", OrderedDict())
    monkeypatch.setattr(brain, "_ART_FEED_MAX_ENTRIES", 4)
    for i in range(7):
        brain._art_cache_put(f"q-{i}", [{"title": f"art-{i}"}])
    assert len(brain._art_feed_cache) == 4
    assert "q-0" not in brain._art_feed_cache
    assert "q-6" in brain._art_feed_cache


def test_web_command_queue_bounded_and_drops_oldest():
    from core import web

    while web.get_queued_command() is not None:
        pass
    try:
        for i in range(web._COMMAND_QUEUE_MAXSIZE + 5):
            web.queue_command(f"cmd-{i}", speaker_name="Owner", authenticated=True)
        got = []
        while True:
            item = web.get_queued_command()
            if item is None:
                break
            got.append(item[0])
        assert len(got) == web._COMMAND_QUEUE_MAXSIZE
        assert got[0] == "cmd-5"
        assert got[-1] == f"cmd-{web._COMMAND_QUEUE_MAXSIZE + 4}"
    finally:
        while web.get_queued_command() is not None:
            pass


# ── P1-4: Subsystem reconnect & bug fixes ────────────────────────────────────

def test_bambu_reconfigure_preserves_callback_and_stops_old(monkeypatch):
    from core import bambu_ctrl

    events = []
    cb = lambda kind, text: events.append((kind, text))
    stopped = []

    monkeypatch.setattr(bambu_ctrl.BambuMonitor, "start", lambda self: setattr(self, "running", True))
    orig_stop = bambu_ctrl.BambuMonitor.stop

    def _track_stop(self):
        stopped.append(self.ip)
        orig_stop(self)

    monkeypatch.setattr(bambu_ctrl.BambuMonitor, "stop", _track_stop)
    old_instance = bambu_ctrl._monitor_instance
    bambu_ctrl._monitor_instance = None
    try:
        m1 = bambu_ctrl.init(cb)
        m1.ip = "192.0.2.10"
        m2 = bambu_ctrl.reconfigure("192.0.2.20", "SERIAL1234", "code9999")
        assert stopped == ["192.0.2.10"]
        assert m2 is bambu_ctrl.get_monitor()
        assert m2.on_status_change_cb is cb
        assert m2.ip == "192.0.2.20"
        assert m2.serial == "SERIAL1234"
    finally:
        bambu_ctrl._monitor_instance = old_instance


def test_bt_manager_mutates_desired_on_loop_and_offloads_audio_route(tmp_path, monkeypatch):
    from core.bt import audio_route, manager as bt_mgr
    from core.bt.model import Device, Snapshot

    monkeypatch.setattr(bt_mgr, "_state_path", lambda: tmp_path / "bt.json")

    route_threads: set[int] = set()
    loop_thread_id: list[int] = []

    class _FakeBus:
        def __init__(self):
            self.connected = False
            self.discovering = False

        async def connect_bus(self):
            loop_thread_id.append(threading.get_ident())

        async def close(self):
            pass

        def on_change(self, cb):
            pass

        async def snapshot(self):
            return Snapshot(
                powered=True,
                discovering=self.discovering,
                devices=(Device(address="AA:BB:CC:DD:EE:01", name="Test", paired=True, trusted=True, connected=self.connected),),
                adapter_path="/org/bluez/hci0",
            )

        async def connect(self, mac):
            self.connected = True

        async def start_discovery(self):
            self.discovering = True

        async def stop_discovery(self):
            self.discovering = False

    def _rec_sink(mac):
        route_threads.add(threading.get_ident())
        return "bluez_output.AA_BB_CC_DD_EE_01.1" if mac else None

    monkeypatch.setattr(audio_route, "current_sink_for", _rec_sink)
    monkeypatch.setattr(audio_route, "default_sink", lambda: route_threads.add(threading.get_ident()) or "alsa_output.card")
    monkeypatch.setattr(audio_route, "set_default_sink", lambda name: route_threads.add(threading.get_ident()) or True)
    monkeypatch.setattr(audio_route, "pin_voice_to_internal", lambda: route_threads.add(threading.get_ident()))

    m = bt_mgr.BluetoothManager(bus=_FakeBus(), tick_secs=3600.0, settle_secs=0.0)
    assert m.start(timeout=5)
    try:
        out = m.set_speaker("AA:BB:CC:DD:EE:01")
        assert out.ok
        # Blocking audio_route calls ran off the asyncio loop thread via asyncio.to_thread!
        assert loop_thread_id
        assert loop_thread_id[0] not in route_threads
        snap = m.discover(seconds=0.05)
        assert snap.devices
        assert m.desired.discovering_until == 0.0
    finally:
        m.stop()


def test_bluez_properties_changed_handler_triggers_on_change():
    from core.bt.bluez import BluezBus, DEVICE_IFACE, PROPERTIES

    dbus_fast = pytest.importorskip("dbus_fast")
    bus = BluezBus()
    fired = []
    bus.on_change(lambda: fired.append(True))

    sig = SimpleNamespace(
        message_type=dbus_fast.MessageType.SIGNAL,
        interface=PROPERTIES,
        member="PropertiesChanged",
        body=[DEVICE_IFACE, {"Connected": False}, []],
    )
    assert bus._on_dbus_message(sig) is False
    assert fired == [True]

    # High-frequency RSSI / ManufacturerData updates during scan must NOT trigger reconciles.
    rssi_sig = SimpleNamespace(
        message_type=dbus_fast.MessageType.SIGNAL,
        interface=PROPERTIES,
        member="PropertiesChanged",
        body=[DEVICE_IFACE, {"RSSI": -62, "ManufacturerData": {}}, []],
    )
    bus._on_dbus_message(rssi_sig)
    assert fired == [True]

    # Unrelated interface does not fire
    other = SimpleNamespace(
        message_type=dbus_fast.MessageType.SIGNAL,
        interface=PROPERTIES,
        member="PropertiesChanged",
        body=["org.example.Other", {"Connected": True}, []],
    )
    bus._on_dbus_message(other)
    assert fired == [True]


def test_bt_manager_closes_event_loop_on_boot_failure(tmp_path, monkeypatch):
    from core.bt import manager as bt_mgr
    from core.bt.bluez import BluezUnavailable

    monkeypatch.setattr(bt_mgr, "_state_path", lambda: tmp_path / "bt.json")
    closed = []

    class _FailBus:
        async def connect_bus(self):
            raise BluezUnavailable("no bus")

        async def close(self):
            closed.append(True)

    m = bt_mgr.BluetoothManager(bus=_FailBus(), tick_secs=3600.0, settle_secs=0.0)
    assert m.start(timeout=5) is False
    m._thread.join(timeout=2)
    assert m._loop is None
    assert closed == [True]


def test_bluetooth_ctrl_rejects_invalid_mac_and_retries_failed_dbus(monkeypatch):
    from core import bluetooth_ctrl as bt, config

    monkeypatch.setattr(config, "BLUETOOTH_BACKEND", "bluetoothctl")
    monkeypatch.setattr(bt, "is_supported", lambda: True)
    assert bt.connect("AA:BB:CC:DD:EE:01\nquit") is False
    assert bt.connect("not-a-mac") is False

    # Failed D-Bus manager init is retried once retry window passes instead of staying False forever.
    monkeypatch.setattr(config, "BLUETOOTH_BACKEND", "dbus")
    monkeypatch.setattr(bt, "_manager_cache", False)
    monkeypatch.setattr(bt, "_manager_failed_at", time.monotonic() - 120.0)
    monkeypatch.setattr(bt, "_MANAGER_RETRY_SECS", 60.0)

    attempts = []

    class _OkMgr:
        def start(self):
            attempts.append(True)
            return True

    from core.bt import manager as bt_mgr
    monkeypatch.setattr(bt_mgr, "BluetoothManager", _OkMgr)
    try:
        mgr = bt._manager()
        assert mgr is not None and len(attempts) == 1
    finally:
        bt._manager_cache = None
        bt._manager_failed_at = 0.0


def test_web_setup_complete_callback_works_under_dunder_main(monkeypatch):
    from core import web

    called = []
    web.register_setup_complete_cb(lambda: called.append("registered"))
    try:
        web._notify_setup_complete()
        assert called == ["registered"]
    finally:
        web.register_setup_complete_cb(None)

    # Also falls back to __main__.stop_setup_repeater when launched via `python -m core.main`.
    fake_main = SimpleNamespace(stop_setup_repeater=lambda: called.append("dunder_main"))
    monkeypatch.delitem(sys.modules, "core.main", raising=False)
    monkeypatch.setitem(sys.modules, "__main__", fake_main)
    web._notify_setup_complete()
    assert "dunder_main" in called


def test_wfrp_show_module_image_does_not_corrupt_command_queue(tmp_path, monkeypatch):
    from core import display, web
    from games.wfrp import tools as wfrp_tools

    while web.get_queued_command() is not None:
        pass
    # Path traversal rejected cleanly
    assert "error" in wfrp_tools._tool_whfrp_show_module_image({"image_path": "../../etc/passwd"})

    # Valid image inside repo projects via display and NEVER puts a dict on web._command_queue
    repo_root = pathlib.Path(wfrp_tools.__file__).resolve().parent.parent.parent
    sample_png = repo_root / "core" / "static" / "icon-180.png"
    assert sample_png.exists()

    shown = []
    monkeypatch.setattr(display, "display_pil_image", lambda img, duration=10.0, reveal=False: shown.append((img.size, duration, reveal)) or True)
    res = wfrp_tools._tool_whfrp_show_module_image({"image_path": "core/static/icon-180.png"})
    assert res.get("status") == "success"
    assert len(shown) == 1 and shown[0][2] is True
    assert web.get_queued_command() is None


# ── B12/B13 & P1-5: Fast model routing, ToolSpec & duplicate cleanup ─────────

def test_llm_one_shot_and_conversation_kwargs_haiku_vs_sonnet(monkeypatch):
    from core import config, llm

    for haiku_model in ("claude-haiku-5-5", "claude-haiku-4-5-20251001"):
        haiku_kw = llm._one_shot_kwargs(haiku_model, 300)
        assert haiku_kw == {"max_tokens": 300, "thinking": {"type": "disabled"}}
        assert "output_config" not in haiku_kw

    sonnet_kw = llm._one_shot_kwargs("claude-sonnet-5-5", 300)
    assert sonnet_kw["max_tokens"] == 300 + llm._THINKING_HEADROOM
    assert sonnet_kw["output_config"] == llm._ONE_SHOT_CONFIG

    # Conversation thinking kwargs never send between_tools to Haiku, and never send effort to Haiku 4.5.
    monkeypatch.setattr(config, "CLAUDE_THINKING", "between_tools")
    assert llm._conversation_thinking_kwargs("claude-haiku-5-5") == {"thinking": {"type": "disabled"}}
    assert llm._conversation_thinking_kwargs("claude-haiku-4-5-20251001") == {"thinking": {"type": "disabled"}}
    assert llm._conversation_thinking_kwargs("claude-sonnet-5-5") == {"thinking": {"type": "between_tools"}}

    monkeypatch.setattr(config, "CLAUDE_THINKING", "low")
    assert llm._conversation_thinking_kwargs("claude-haiku-4-5-20251001") == {"thinking": {"type": "disabled"}}
    assert llm._conversation_thinking_kwargs("claude-haiku-5-5") == {"output_config": {"effort": "low"}}


def test_llm_fast_model_falls_back_to_primary_on_400_or_404():
    from core import llm

    class _Fake404(Exception):
        status_code = 404

    calls = []

    class _FakeProvider(llm._ClaudeProvider):
        def __init__(self):
            self._model = "claude-sonnet-5-5"
            self._client = None

        def _call_with_retry(self, on_text=None, **kwargs):
            calls.append(kwargs["model"])
            if kwargs["model"] == "claude-retired-haiku":
                raise _Fake404("model not found")
            return SimpleNamespace(
                stop_reason="end_turn",
                content=[SimpleNamespace(type="text", text="fallback ok")],
                usage=SimpleNamespace(input_tokens=1, output_tokens=2),
            )

    p = _FakeProvider()
    assert p.simple("sys", "hi", 100, model="claude-retired-haiku") == "fallback ok"
    assert calls == ["claude-retired-haiku", "claude-sonnet-5-5"]


def test_memory_and_camera_route_to_fast_model(monkeypatch):
    from core import camera, config, llm, memory

    monkeypatch.setattr(config, "CLAUDE_FAST_MODEL", "claude-haiku-5-5")
    seen_models = []

    monkeypatch.setattr(memory, "load", lambda personality=None: [])
    monkeypatch.setattr(
        llm, "simple",
        lambda system, user, max_tokens=300, *, model=None: seen_models.append(("simple", model)) or "[]",
    )
    memory.extract_and_store("My favorite color is emerald green.", "Noted!", is_owner=True)

    monkeypatch.setattr(
        llm, "vision",
        lambda system, jpeg, prompt, max_tokens=150, *, model=None: seen_models.append(("vision", model)) or "A desk.",
    )
    assert camera._ask_vision(b"\xff\xd8\xff") == "A desk."
    assert seen_models == [
        ("simple", "claude-haiku-5-5"),
        ("vision", "claude-haiku-5-5"),
    ]


def test_duplicate_tools_removed_from_schema_and_jax_has_zero_tabletop_leaks(monkeypatch):
    from core import brain, config, tools_schema

    schema_names = {t["name"] for t in tools_schema.build_tools()}
    assert "rotate_display" not in schema_names
    assert "rebuild_sounds" not in schema_names
    assert "set_display_rotation" in schema_names
    assert "refresh_voice_cache" in schema_names
    # Backwards-compatible execution aliases remain in _TOOL_REGISTRY
    assert "rotate_display" in brain._TOOL_REGISTRY
    assert "rebuild_sounds" in brain._TOOL_REGISTRY

    # Candle feature gate reads config.CANDLE_ENABLED (matching core/config.py).
    monkeypatch.setattr(config, "CANDLE_ENABLED", False)
    assert brain._feature_available("candles") is False
    monkeypatch.setattr(config, "CANDLE_ENABLED", True)
    assert brain._feature_available("candles") is True

    # Jax config forbids all tabletop game tools both in offered list AND _execute_tool().
    jax_cfg = config._load_personality_config("jax")
    monkeypatch.setattr(config, "PERSONALITY", jax_cfg)
    for game in ("WFRP", "Warhammer 40k", "Necromunda", "NetEpic"):
        jax_names = {t["name"] for t in brain.get_active_tools_for_game(game, role="owner")}
        assert not any(n.startswith(("whfrp_", "necromunda_")) for n in jax_names), f"Leak in {game}: {jax_names}"
        assert "roll_dice" not in jax_names
        assert "roll_epic_dice" not in jax_names
        assert "roll_whfrp_dice" not in jax_names
    assert "disabled for this personality" in brain._execute_tool("whfrp_lookup_equipment", {}, role="owner")


def test_tool_set_audio_sensitivity_uses_unified_config_bounds(monkeypatch):
    from core import brain, config

    writes = {}
    monkeypatch.setattr(config, "_update_env_var", lambda k, v: writes.__setitem__(k, v))
    monkeypatch.setattr(config, "SILENCE_THRESHOLD", 180)

    msg = brain._tool_set_audio_sensitivity({"sensitivity_level": "more"})
    assert config.SILENCE_THRESHOLD == 140
    assert "140" in msg
    assert writes["SILENCE_THRESHOLD"] == "140"

    brain._tool_set_audio_sensitivity({"silence_threshold": 10})
    assert config.SILENCE_THRESHOLD == config.SILENCE_THRESHOLD_FLOOR


def test_idle_scopes_update_dynamically_when_owner_location_changes(monkeypatch):
    from core import brain, config

    monkeypatch.setattr(config, "OWNER_LOCATION", "Portland, Oregon")
    scopes1 = brain._build_idle_scopes()
    assert "Portland, Oregon news today" in scopes1

    monkeypatch.setattr(config, "OWNER_LOCATION", "Austin, Texas")
    scopes2 = brain._build_idle_scopes()
    assert "Austin, Texas news today" in scopes2
    assert "Portland, Oregon news today" not in scopes2


# ── M-4 / M-5 / P2: factory_reset, static HTML & systemd hardening ───────────

def test_factory_reset_includes_debug_targets_and_appliance_wipe(tmp_path):
    import factory_reset

    data_dir = tmp_path / "data"
    repo_dir = tmp_path / "repo"
    data_dir.mkdir()
    (repo_dir / "models" / "phrase_cache").mkdir(parents=True)
    (data_dir / "latest_frame.jpg").write_bytes(b"jpg")
    (data_dir / "skull_debug.wav").write_bytes(b"wav")
    (repo_dir / ".env").write_text("KEY=val\n")
    (repo_dir / "models" / "phrase_cache" / "boot.wav").write_bytes(b"wav")

    # Standard reset removes data_dir artifacts without touching repo_dir
    factory_reset.reset_data_dir(data_dir, dry_run=False)
    assert not (data_dir / "latest_frame.jpg").exists()
    assert not (data_dir / "skull_debug.wav").exists()
    assert (repo_dir / ".env").exists()

    # Appliance wipe also removes repo .env and phrase_cache
    factory_reset.reset_data_dir(data_dir, dry_run=False, include_repo_state=True, repo_root=repo_dir)
    assert not (repo_dir / ".env").exists()
    assert not (repo_dir / "models" / "phrase_cache").exists()


def test_web_html_client_extracted_to_static_index():
    from core import web

    assert web._HTML_CLIENT_PATH.name == "index.html"
    assert web._HTML_CLIENT_PATH.is_file()
    html = web.HTML_CLIENT
    assert html.startswith("<!DOCTYPE html>")
    assert "/api/app.js" in html
    assert web._load_html_client_bytes() == html.encode("utf-8")


def test_systemd_units_have_safe_sandboxing_without_no_new_privs():
    repo_root = pathlib.Path(__file__).resolve().parent.parent
    for unit_name in ("omega7.service", "omega8.service"):
        body = (repo_root / unit_name).read_text(encoding="utf-8")
        active = [ln.strip() for ln in body.splitlines() if ln.strip() and not ln.strip().startswith("#")]
        for directive in (
            "UMask=0077",
            "PrivateTmp=yes",
            "ProtectControlGroups=yes",
            "MemoryHigh=1536M",
            "MemoryMax=1792M",
        ):
            assert directive in active, f"{directive} missing from {unit_name}"
        # Regression guard: in systemd v257 non-root units, ProtectKernelTunables and
        # ProtectKernelModules implicitly turn on NoNewPrivileges=yes, breaking sudo omega7-ctl.
        for forbidden in ("ProtectKernelTunables=", "ProtectKernelModules=", "NoNewPrivileges="):
            assert not any(ln.startswith(forbidden) for ln in active), f"{forbidden} breaks sudo in {unit_name}"


def test_web_upload_audio_returns_429_when_queue_saturated(monkeypatch):
    from core import web

    # Exhaust all upload slots to verify non-blocking 429 backpressure.
    sem = threading.BoundedSemaphore(1)
    assert sem.acquire(blocking=False)
    monkeypatch.setattr(web, "_web_audio_slots", sem)

    responses = []

    class _FakeHandler:
        def _send_json(self, payload, status=200):
            responses.append((status, payload))

    web.WebRequestHandler._handle_upload_audio(_FakeHandler())
    assert len(responses) == 1
    assert responses[0][0] == 429
    assert "busy" in responses[0][1]["message"].lower()
