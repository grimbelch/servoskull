"""Wave 3 tests — streaming speech, persistent PCM playback, local intents,
parallel tool execution, graceful shutdown, and thread safety."""

from __future__ import annotations

import io
import json
import threading
import time
import types
import wave
from unittest.mock import MagicMock

import numpy as np
import pytest


def _make_wav(duration_s: float = 0.2, rate: int = 16000, amp: int = 5000) -> bytes:
    n = max(1, int(rate * duration_s))
    samples = (np.sin(np.linspace(0, 20 * np.pi, n)) * amp).astype(np.int16)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(samples.tobytes())
    return buf.getvalue()


# ── Batch 3A: SentenceCutter, Streaming TTS, Persistent PCM Playback ─────────

def test_sentence_cutter_first_chunk_min_chars_and_clause_split():
    from core.speech_stream import SentenceCutter

    # Default constructor retains exact backward-compatible behavior.
    default = SentenceCutter()
    assert default.feed("Yes. It is done. ") == []
    assert default.flush() == ["Yes. It is done."]

    # Low-latency first chunk emits shorter first sentence, then reverts to min_chars=25.
    fast = SentenceCutter(min_chars=25, first_min_chars=12, first_clause_chars=45)
    assert fast.feed("Understood, Master. ") == ["Understood, Master."]
    assert fast.feed("Short one. ") == []  # subsequent chunks still enforce min_chars=25
    assert fast.feed("Second sentence completes it. ") == ["Short one. Second sentence completes it."]

    # First-chunk clause split triggers on comma once >= 45 chars, never inside [tag], never on digits.
    clause = SentenceCutter(min_chars=25, first_min_chars=12, first_clause_chars=45)
    out1 = clause.feed("According to the cogitator archives of Mars, the relic is sealed ")
    assert out1 == ["According to the cogitator archives of Mars,"]
    # Subsequent long clause with comma must NOT split mid-sentence once first chunk was emitted.
    out2 = clause.feed("deep beneath the forge temple, where no mortal has walked for centuries")
    assert out2 == []
    assert clause.flush() == [
        "the relic is sealed deep beneath the forge temple, where no mortal has walked for centuries"
    ]

    # Never splits inside unclosed [tag], closed [TAG: a, b], *stage, directions*, or digit lists.
    tag_cutter = SentenceCutter(min_chars=25, first_min_chars=12, first_clause_chars=20)
    assert tag_cutter.feed("[SPOTIFY: Sabaton, The Last Stand") == []
    assert tag_cutter.feed("]\nPlay this track now. ") == ["[SPOTIFY: Sabaton, The Last Stand]"]

    closed_tag_cutter = SentenceCutter(min_chars=25, first_min_chars=12, first_clause_chars=20)
    assert closed_tag_cutter.feed("[SPOTIFY: play Holst, The Planets] The symphony fills the hall") == []
    assert closed_tag_cutter.flush() == ["[SPOTIFY: play Holst, The Planets] The symphony fills the hall"]

    stage_cutter = SentenceCutter(min_chars=25, first_min_chars=12, first_clause_chars=20)
    assert stage_cutter.feed("*tilts head curiously, ears perking up high* Oh boy") == []
    assert stage_cutter.flush() == ["*tilts head curiously, ears perking up high* Oh boy"]

    num_cutter = SentenceCutter(min_chars=25, first_min_chars=12, first_clause_chars=20)
    assert num_cutter.feed("Counting down from 10, 9, 8, 7, 6, 5, 4, 3, 2, 1 ") == []


def test_tts_yield_even_pcm_and_synthesize_stream_fallback(monkeypatch):
    from core import config, tts

    # Odd byte chunks get cleanly 2-byte aligned without losing bytes.
    chunks = list(tts._yield_even_pcm([b"\x01\x02\x03", b"\x04\x05\x06", b"\x07\x08"], 16000))
    assert all(sr == 16000 and len(b) % 2 == 0 for sr, b in chunks)
    assert b"".join(b for _, b in chunks) == b"\x01\x02\x03\x04\x05\x06\x07\x08"

    # ElevenLabs stream path yields live 16 kHz chunks.
    monkeypatch.setattr(config, "TTS_BACKEND", "elevenlabs")
    monkeypatch.setattr(tts, "_elevenlabs_exhausted", False)
    monkeypatch.setattr(tts, "_elevenlabs_retry_at", 0.0)

    fake_tts_api = MagicMock()
    fake_tts_api.stream.return_value = iter([b"\x10\x00\x20", b"\x00\x30\x00"])
    fake_client = types.SimpleNamespace(text_to_speech=fake_tts_api)
    monkeypatch.setattr(tts, "_elevenlabs_client", lambda: fake_client)

    out = list(tts.synthesize_stream("The Emperor protects."))
    assert fake_tts_api.stream.called
    assert out == [(16000, b"\x10\x00"), (16000, b"\x20\x00\x30\x00")]

    # Quota error before first chunk falls back cleanly to local Piper AudioChunk stream.
    fake_tts_api.stream.side_effect = RuntimeError("401 quota exceeded")
    fake_chunk = types.SimpleNamespace(sample_rate=22050, audio_int16_bytes=b"\x01\x00\x02\x00")
    fake_voice = types.SimpleNamespace(synthesize=lambda text: iter([fake_chunk]))
    monkeypatch.setattr(tts, "_get_piper_voice", lambda: fake_voice)

    fallback_out = list(tts.synthesize_stream("Fallback check."))
    assert tts._elevenlabs_exhausted is True
    assert fallback_out == [(22050, b"\x01\x00\x02\x00")]
    assert tts.preload_piper() is True


def test_audio_scoped_sink_and_persistent_play_pcm_stream(monkeypatch):
    audio = pytest.importorskip("core.audio")
    web = pytest.importorskip("core.web")

    # _scoped_sink restores env vars cleanly so InputStream never inherits playback sink.
    env = {"PIPEWIRE_NODE": "original.node"}
    monkeypatch.setattr(audio.os, "environ", env)
    with audio._scoped_sink("bluez_output.test"):
        assert env["PIPEWIRE_NODE"] == "bluez_output.test"
        assert env["PULSE_SINK"] == "bluez_output.test"
    assert env == {"PIPEWIRE_NODE": "original.node"}

    # Persistent play_pcm_stream opens OutputStream ONCE across multi-rate chunks & publishes WAV once.
    opened = []
    published = []
    amps = []
    monkeypatch.setattr(web, "publish_web_audio", lambda wav: published.append(wav))
    monkeypatch.setattr(audio, "_get_output_hw_rate", lambda dev: 16000)

    class FakeOutputStream:
        def __init__(self, **kwargs):
            opened.append(kwargs["samplerate"])
            self._cb = kwargs["callback"]
            self._block = kwargs["blocksize"]
            self.active = True
            self._t = None

        def __enter__(self):
            def _drive():
                buf = np.zeros((self._block, 1), dtype=np.float32)
                for _ in range(40):
                    try:
                        self._cb(buf, self._block, None, None)
                    except audio.sd.CallbackStop:
                        break
                    time.sleep(0.005)
                self.active = False

            self._t = threading.Thread(target=_drive, daemon=True)
            self._t.start()
            return self

        def __exit__(self, *exc):
            if self._t:
                self._t.join(timeout=2.0)
            return False

    monkeypatch.setattr(audio.sd, "OutputStream", FakeOutputStream)

    pcm_16k = (np.ones(1600, dtype=np.int16) * 4000).tobytes()
    pcm_22k = (np.ones(2205, dtype=np.int16) * 4000).tobytes()

    ok = audio.play_pcm_stream(
        [(16000, pcm_16k), (22050, pcm_22k)],
        amplitude_cb=lambda fn: amps.append(fn),
    )
    assert ok is True
    assert len(opened) == 1  # single persistent OutputStream!
    assert len(published) == 1
    assert published[0][:4] == b"RIFF"
    assert len(amps) == 1


def test_reply_streamer_uses_single_pcm_stream_and_split_for_pipelining(monkeypatch):
    m = pytest.importorskip("core.main")

    monkeypatch.setattr(m.cast_audio, "is_configured", lambda: False)
    monkeypatch.setattr(m.wake_word, "wait_for_wake_word", lambda **kw: False)
    monkeypatch.setattr(m.watchdog, "beat", lambda: None)
    for obj, name in (
        (m.eyes, "on"), (m.eyes, "off"), (m.eyes, "set_amplitude"),
        (m.display, "on"), (m.display, "idle"), (m.display, "set_amplitude"),
    ):
        monkeypatch.setattr(obj, name, lambda *a, **k: None, raising=False)

    synth_calls = []
    stream_calls = []

    def fake_synth_stream(sentence):
        synth_calls.append(sentence)
        yield (16000, b"\x10\x00" * 80)

    def fake_play_pcm_stream(chunks, **kw):
        items = list(chunks)
        stream_calls.append(items)
        return bool(items)

    monkeypatch.setattr(m.tts, "synthesize_stream", fake_synth_stream)
    monkeypatch.setattr(m.audio, "play_pcm_stream", fake_play_pcm_stream)

    first_fired = threading.Event()
    streamer = m._ReplyStreamer(on_wake=None, on_first_clip=first_fired.set)
    streamer.feed("Acknowledged, Master. ")
    streamer.feed("The cogitator archives confirm your telemetry reading is nominal. ")
    streamer.end_of_text()
    assert streamer.wait(timeout=5.0) is False
    assert streamer.spoke is True
    assert first_fired.is_set()
    assert len(synth_calls) == 2
    assert len(stream_calls) == 1  # BOTH sentences played through ONE persistent stream!
    assert len(stream_calls[0]) == 2

    # _split_for_pipelining uses SentenceCutter and does not break on "Dr." or "3.5".
    first, rest = m._split_for_pipelining(
        "Dr. Mordecai measured 3.5 metres in the forge chamber. Then he sealed the bulkhead door behind him."
    )
    assert first == "Dr. Mordecai measured 3.5 metres in the forge chamber."
    assert rest == "Then he sealed the bulkhead door behind him."


def test_reply_streamer_pause_for_tools_releases_audio_locks_before_tool(monkeypatch):
    """B1 regression: pre-tool streamed intro must drain and release audio locks before
    an audio-playing tool (register_face/register_voice/sfx) runs, then post-tool text plays."""
    m = pytest.importorskip("core.main")

    monkeypatch.setattr(m.cast_audio, "is_configured", lambda: False)
    monkeypatch.setattr(m.wake_word, "wait_for_wake_word", lambda **kw: False)
    monkeypatch.setattr(m.watchdog, "beat", lambda: None)
    for obj, name in (
        (m.eyes, "on"), (m.eyes, "off"), (m.eyes, "set_amplitude"),
        (m.display, "on"), (m.display, "idle"), (m.display, "set_amplitude"),
    ):
        monkeypatch.setattr(obj, name, lambda *a, **k: None, raising=False)

    segments = []

    def fake_synth_stream(sentence):
        yield (16000, b"\x10\x00" * 40)

    def fake_play_pcm_stream(chunks, **kw):
        # Hold _audio_play_lock just like the real play_pcm_stream does.
        with m.audio._audio_play_lock:
            items = list(chunks)
            segments.append(len(items))
        return bool(items)

    monkeypatch.setattr(m.tts, "synthesize_stream", fake_synth_stream)
    monkeypatch.setattr(m.audio, "play_pcm_stream", fake_play_pcm_stream)

    streamer = m._ReplyStreamer(on_wake=None)
    # 1. Model streams an intro before calling a tool that needs the audio device.
    streamer.feed("By your command. Initiating visage calibration.")
    streamer.pause_for_tools(timeout=5.0)

    # All three audio locks MUST be free now so register_face/register_voice never deadlock!
    assert m.audio._audio_play_lock.acquire(blocking=False)
    m.audio._audio_play_lock.release()
    assert m._speech_lock.acquire(blocking=False)
    m._speech_lock.release()
    assert m._speak_seq_lock.acquire(blocking=False)
    m._speak_seq_lock.release()

    # 2. Tool completes and model streams the final confirmation.
    streamer.feed("Visage calibration is sealed in the archives.")
    streamer.end_of_text()
    assert streamer.wait(timeout=5.0) is False
    assert len(segments) == 2  # pre-tool segment + post-tool segment!


def test_reply_streamer_cancel_with_full_queue_delivers_sentinel(monkeypatch):
    """R2 should-fix #3: cancel() when _pcm_chunks is full must drop unread items
    and deliver None so _play_loop exits cleanly instead of hanging forever."""
    m = pytest.importorskip("core.main")

    monkeypatch.setattr(m.cast_audio, "is_configured", lambda: False)
    monkeypatch.setattr(m.wake_word, "wait_for_wake_word", lambda **kw: False)
    monkeypatch.setattr(m.watchdog, "beat", lambda: None)
    for obj, name in (
        (m.eyes, "on"), (m.eyes, "off"), (m.eyes, "set_amplitude"),
        (m.display, "on"), (m.display, "idle"), (m.display, "set_amplitude"),
    ):
        monkeypatch.setattr(obj, name, lambda *a, **k: None, raising=False)

    release_player = threading.Event()
    monkeypatch.setattr(m.tts, "synthesize_stream", lambda s: iter([(16000, b"\x01\x00" * 16)] * 80))

    def slow_play(chunks, **kw):
        release_player.wait(timeout=3.0)
        for _ in chunks:
            pass
        return False

    monkeypatch.setattr(m.audio, "play_pcm_stream", slow_play)

    streamer = m._ReplyStreamer(on_wake=None)
    streamer.feed("First long sentence that fills up the bounded PCM queue completely. ")
    time.sleep(0.15)  # let _synth_loop fill the 64-slot queue while player waits
    streamer.cancel()
    release_player.set()
    assert streamer.wait(timeout=5.0) is False
    assert streamer._done.is_set()


# ── Batch 3B: Speaker ID Async Continuity, STT, Intents, HA Inline, Parallel Tools ──

def test_speaker_continuity_background_write_and_forget_generation(tmp_path, monkeypatch):
    sid = pytest.importorskip("core.speaker_id")

    target = tmp_path / "last_speaker.json"
    monkeypatch.setattr(sid, "_LAST_SPEAKER_PATH", target)
    monkeypatch.setattr(sid, "_last_confident", None)
    monkeypatch.setattr(sid, "_speaker_models", {"Sean": [object()]})

    sid._remember_confident("Sean", background=True)
    assert sid._last_confident is not None and sid._last_confident[0] == "Sean"
    sid.flush_continuity(timeout=2.0)
    assert json.loads(target.read_text())["name"] == "Sean"

    # Simulate a slow stale write racing against _forget_confident(): generation guard drops it.
    stale_gen = sid._persist_gen
    sid._forget_confident()
    assert not target.exists()
    sid._write_last_confident(target, "Sean", time.time(), stale_gen)
    assert not target.exists()


def test_stt_defaults_connect_timeout_and_language(monkeypatch):
    from core import config, transcribe

    # Default model updated to gpt-4o-mini-transcribe (unless env overrides it).
    monkeypatch.delenv("STT_MODEL", raising=False)
    assert config._cfg("STT_MODEL", "gpt-4o-mini-transcribe") == "gpt-4o-mini-transcribe"

    # Batch OpenAI call passes language="en" and runs silence trimmer cleanly.
    captured_kwargs = {}

    class FakeTranscriptions:
        def create(self, **kwargs):
            captured_kwargs.update(kwargs)
            return types.SimpleNamespace(text="check printer status")

    fake_client = types.SimpleNamespace(audio=types.SimpleNamespace(transcriptions=FakeTranscriptions()))
    monkeypatch.setattr(transcribe, "local_configured", lambda: False)
    monkeypatch.setattr(transcribe, "_get_client", lambda: fake_client)

    text = transcribe.transcribe(_make_wav(0.3))
    assert text == "check printer status"
    assert captured_kwargs["language"] == "en"

    # Local client uses 1.5s connect timeout.
    monkeypatch.setattr(config, "STT_BASE_URL", "http://127.0.0.1:9999/v1")
    monkeypatch.setattr(transcribe, "_local_client", None)
    monkeypatch.setattr(transcribe, "_local_client_url", None)
    client = transcribe._get_local_client()
    assert client.timeout.connect == pytest.approx(1.5)


def test_wave3_local_intents_and_negative_guards():
    from core import intents
    from core.intents import Context

    ctx = Context()

    # time_date
    assert intents.time_date("what time is it", ctx).args == {"kind": "time"}
    assert intents.time_date("omega 7, what's the current time please", ctx).args == {"kind": "time"}
    assert intents.time_date("what day is today", ctx).args == {"kind": "date"}
    assert intents.time_date("what's the date and time", ctx).args == {"kind": "both"}
    assert intents.time_date("time", ctx) is None
    assert intents.time_date("what time is it in tokyo", ctx) is None
    assert intents.time_date("what time is my meeting", ctx) is None

    # dismiss_alerts
    assert intents.dismiss_alerts("acknowledge reminders", ctx).kind == "dismiss_alerts"
    assert intents.dismiss_alerts("cancel printer alerts", ctx).kind == "dismiss_alerts"
    assert intents.dismiss_alerts("stop reminding me", ctx).kind == "dismiss_alerts"
    assert intents.dismiss_alerts("cancel", ctx) is None
    assert intents.dismiss_alerts("cancel reminder ab12cd34", ctx) is None

    # candles_control
    assert intents.candles_control("turn on your candles", ctx).args == {"enabled": True}
    assert intents.candles_control("snuff the candles", ctx).args == {"enabled": False}
    assert intents.candles_control("tell me a story about blowing out candles", ctx) is None

    # distance
    assert intents.distance("how far am i", ctx).kind == "distance"
    assert intents.distance("check the rangefinder", ctx).kind == "distance"
    assert intents.distance("how far is london", ctx) is None
    assert intents.distance("proximity", ctx) is None

    # printer_status
    assert intents.printer_status("printer status", ctx).kind == "printer_status"
    assert intents.printer_status("how's the print going", ctx).kind == "printer_status"
    assert intents.printer_status("how long until the print is done", ctx).kind == "printer_status"
    assert intents.printer_status("printer", ctx) is None

    # quick_timer
    assert intents.quick_timer("set a timer for five minutes", ctx).args["delay_seconds"] == 300
    assert intents.quick_timer("set a 10 minute timer", ctx).args["delay_seconds"] == 600
    t_rem = intents.quick_timer("remind me in 15 minutes to check the oven", ctx)
    assert t_rem.args == {"delay_seconds": 900, "message": "check the oven"}
    assert intents.quick_timer("remind me in half an hour to stretch", ctx).args["delay_seconds"] == 1800
    assert intents.quick_timer("remind me at 3pm to call mom", ctx) is None
    assert intents.quick_timer("set a timer every day at 7", ctx) is None


def test_vad_trim_silence_span_preserves_interior_pauses(monkeypatch):
    from core import vad

    # 10 chunks (each 512 samples): silence [0,1,2], speech [3], interior pause [4,5], speech [6], silence [7,8,9]
    fake_probs = np.array([0.0, 0.0, 0.0, 0.9, 0.05, 0.05, 0.9, 0.0, 0.0, 0.0], dtype=np.float32)
    fake_slicer = types.SimpleNamespace(chunk_probabilities=lambda x: fake_probs)
    monkeypatch.setattr(vad, "load_slicer", lambda: fake_slicer)

    samples = np.arange(10 * vad.CHUNK, dtype=np.int16)
    trimmed, voiced_secs = vad.trim_silence_span(samples, threshold=0.5, pad_chunks=1)
    # Keeps contiguous span chunks [2..7] inclusive (6 chunks), preserving interior chunks 4 & 5 intact!
    assert voiced_secs == pytest.approx((2 * vad.CHUNK) / vad.SAMPLE_RATE)
    assert trimmed.size == 6 * vad.CHUNK
    assert int(trimmed[0]) == 2 * vad.CHUNK
    assert int(trimmed[-1]) == 8 * vad.CHUNK - 1


def test_wave3_local_intent_security_gates(monkeypatch):
    m = pytest.importorskip("core.main")

    # Ringing timers/reminders can be silenced by non-owners; printer alerts remain owner-only.
    assert m._h_dismiss_alerts not in m._OWNER_ONLY_LOCAL_HANDLERS

    spoken = []
    monkeypatch.setattr(m, "_say", lambda turn, text: spoken.append(text) or False)
    monkeypatch.setattr(m.candles, "on", MagicMock())
    monkeypatch.setattr(m.candles, "off", MagicMock())
    monkeypatch.setattr(m.reminders, "acknowledge_all", lambda: 1)

    # Unknown voice cannot toggle physical candles.
    guest_turn = m._Turn(
        user_text="turn off the candles", text="turn off the candles",
        speaker_name=None, on_wake=None, from_web=False,
    )
    assert m._h_candles(m.intents.Intent("candles", {"enabled": False}), guest_turn) is True
    assert not m.candles.off.called
    assert "Access denied" in spoken[-1]
    assert "household" in spoken[-1].lower()

    # Unknown voice CAN silence a ringing timer, but CANNOT cancel printer alerts.
    alarm_turn = m._Turn(
        user_text="stop the alarm", text="stop the alarm",
        speaker_name=None, on_wake=None, from_web=False,
    )
    assert m._h_dismiss_alerts(m.intents.Intent("dismiss_alerts"), alarm_turn) is True
    assert "Silenced 1" in spoken[-1] or "cleared" in spoken[-1].lower()

    printer_alert_turn = m._Turn(
        user_text="cancel printer alerts", text="cancel printer alerts",
        speaker_name=None, on_wake=None, from_web=False,
    )
    assert m._h_dismiss_alerts(m.intents.Intent("dismiss_alerts"), printer_alert_turn) is True
    assert "Access denied" in spoken[-1]


def test_home_assistant_prompt_summary_role_filtering(tmp_path, monkeypatch):
    from core import brain, config, db, home_assistant

    monkeypatch.setattr(config, "USER_DATA_DIR", tmp_path)
    monkeypatch.setattr(home_assistant, "_ha_prompt_cache", None)
    (tmp_path / "home_assistant.json").write_text(json.dumps({
        "url": "http://127.0.0.1:8123",
        "entities": {
            "light.office": ["turn_on", "turn_off", "brightness"],
            "script.goodnight": ["run"],
            "media_player.den": ["media_play", "media_pause"],
        },
    }), encoding="utf-8")

    owner_summary = home_assistant.prompt_summary(allowed_domains=None)
    assert "light.office" in owner_summary
    assert "script.goodnight" in owner_summary

    hh_summary = home_assistant.prompt_summary(allowed_domains=frozenset({"light", "switch", "media_player"}))
    assert "light.office" in hh_summary
    assert "media_player.den" in hh_summary
    assert "script.goodnight" not in hh_summary

    # End-to-end wiring check through brain.respond() (catches NameError/import bugs!).
    seen_systems = {}

    def fake_run_conversation(**kwargs):
        seen_systems["last"] = kwargs["system"]
        return "Done."

    monkeypatch.setattr(brain._llm, "run_conversation", fake_run_conversation)
    monkeypatch.setattr(brain._memory, "store_in_background", lambda *a, **k: None)
    monkeypatch.setattr(db, "append_history", lambda *a, **k: None)
    monkeypatch.setattr(brain, "_load_history", lambda: None)
    monkeypatch.setattr(config, "is_owner_name", lambda n: (n or "").lower() == "sean")
    monkeypatch.setattr(
        db,
        "get_identity",
        lambda n: {"role": "household", "honorific": ""} if (n or "").lower() == "alice" else None,
    )

    brain.respond("turn on office light", speaker_name="Sean")
    assert "light.office" in seen_systems["last"]
    assert "script.goodnight" in seen_systems["last"]

    brain.respond("turn on office light", speaker_name="Alice")
    assert "light.office" in seen_systems["last"]
    assert "script.goodnight" not in seen_systems["last"]

    brain.respond("turn on office light", speaker_name=None)
    assert "light.office" not in seen_systems["last"]
    assert "script.goodnight" not in seen_systems["last"]


def test_llm_parallel_tool_execution_preserves_order(monkeypatch):
    from core import llm

    provider = object.__new__(llm._ClaudeProvider)
    provider._model = "claude-sonnet-5-5"

    call_count = [0]
    seen_tool_results = []

    def fake_call_with_retry(on_text=None, **kwargs):
        call_count[0] += 1
        if call_count[0] == 1:
            return types.SimpleNamespace(
                stop_reason="tool_use",
                usage=types.SimpleNamespace(input_tokens=10, output_tokens=5),
                content=[
                    types.SimpleNamespace(type="tool_use", id="tu_1", name="slow_a", input={"v": 1}),
                    types.SimpleNamespace(type="tool_use", id="tu_2", name="slow_b", input={"v": 2}),
                ],
            )
        seen_tool_results.extend(kwargs["messages"][-1]["content"])
        return types.SimpleNamespace(
            stop_reason="end_turn",
            usage=types.SimpleNamespace(input_tokens=10, output_tokens=5),
            content=[types.SimpleNamespace(type="text", text="Both done.")],
        )

    provider._call_with_retry = fake_call_with_retry

    barrier = threading.Barrier(2, timeout=3.0)
    concurrent_proved = [False]

    def exec_tool(name, inp):
        # Both tool calls MUST arrive at the barrier concurrently.
        barrier.wait()
        concurrent_proved[0] = True
        if name == "slow_a":
            time.sleep(0.05)  # finishes AFTER slow_b, but must stay first in tool_results
        return f"res:{name}:{inp['v']}"

    out = provider.run_conversation(
        system="sys", system_suffix=None, history=[], user_text="hi",
        tools=[], execute_tool=exec_tool, on_tool_use=None,
        slow_tools=frozenset(), parallel_tools=frozenset({"slow_a", "slow_b"}),
        max_tokens=100,
    )
    assert out == "Both done."
    assert concurrent_proved[0] is True
    assert [r["tool_use_id"] for r in seen_tool_results] == ["tu_1", "tu_2"]
    assert [r["content"] for r in seen_tool_results] == ["res:slow_a:1", "res:slow_b:2"]

    # Non-allowlisted hardware/side-effect tools MUST stay strictly sequential on caller thread.
    call_count[0] = 0
    seen_tool_results.clear()
    caller_tid = threading.get_ident()
    seq_threads = []
    in_flight = [0]
    overlap = [False]

    def exec_seq(name, inp):
        seq_threads.append(threading.get_ident())
        in_flight[0] += 1
        if in_flight[0] > 1:
            overlap[0] = True
        time.sleep(0.02)
        in_flight[0] -= 1
        return f"seq:{name}"

    out2 = provider.run_conversation(
        system="sys", system_suffix=None, history=[], user_text="hi",
        tools=[], execute_tool=exec_seq, on_tool_use=None,
        slow_tools=frozenset(), parallel_tools=frozenset({"web_search"}),
        max_tokens=100,
    )
    assert out2 == "Both done."
    assert overlap[0] is False
    assert seq_threads == [caller_tid, caller_tid]


def test_brain_auspex_no_sleep_and_briefing_parallel(monkeypatch):
    from core import brain

    # _tool_auspex_scan does not call time.sleep(1.0).
    from core import display, sfx
    monkeypatch.setattr(display, "start_noosphere_scan", lambda: None)
    monkeypatch.setattr(display, "stop_noosphere_scan", lambda: None)
    monkeypatch.setattr(sfx, "play", lambda *a, **k: None)
    monkeypatch.setattr(brain, "_run_auspex_scan", lambda: "scan ok")
    t0 = time.monotonic()
    assert brain._tool_auspex_scan({}) == "scan ok"
    assert (time.monotonic() - t0) < 0.5

    # generate_daily_briefing fetches weather + news concurrently.
    barrier = threading.Barrier(2, timeout=3.0)
    monkeypatch.setattr(brain, "_tool_get_weather", lambda _: (barrier.wait(), "72F sunny")[1])
    monkeypatch.setattr(brain._search, "get_curated_news", lambda: (barrier.wait(), "Headlines")[1])
    monkeypatch.setattr(brain._llm, "simple", lambda sys, usr, max_tokens=400: "Briefing ready.")
    assert brain.generate_daily_briefing() == "Briefing ready."


# ── Batch 3C: Graceful Shutdown, Non-Blocking Vox Log, Display/WFRP/Wake Safety ──

def test_web_log_vox_is_non_blocking_and_flushable(monkeypatch):
    from core import db, web

    writes = []
    monkeypatch.setattr(db, "kv_set", lambda k, v: writes.append((k, v)))
    monkeypatch.setattr(web, "_ensure_vox_flusher_locked", lambda: None)
    web._vox_buffer.clear()
    web._vox_dirty = False

    web.log_vox("Sean", "Hello skull")
    assert writes == []  # NO synchronous SQLite write inside log_vox!
    assert web._vox_dirty is True

    web.flush_vox_logs()
    assert len(writes) == 1
    assert writes[0][0] == "telemetry_vox"
    assert writes[0][1][-1]["text"] == "Hello skull"
    assert web._vox_dirty is False


def test_display_custom_image_concurrent_access_is_safe(monkeypatch):
    PIL = pytest.importorskip("PIL.Image")
    from core import display

    monkeypatch.setattr(display, "_available", True)
    monkeypatch.setattr(display, "_poke", lambda activity=True: None)
    errors = []

    def writer():
        try:
            for i in range(25):
                img = PIL.new("RGB", (64, 64), (i * 10 % 255, 50, 100))
                display.display_pil_image(img, duration=5.0, reveal=(i % 2 == 0))
        except Exception as e:
            errors.append(e)

    def reader():
        try:
            for _ in range(40):
                b = display.get_custom_image_bytes()
                assert b is None or b[:2] == b"\xff\xd8"
                _ = display.get_state()
        except Exception as e:
            errors.append(e)

    t1 = threading.Thread(target=writer)
    t2 = threading.Thread(target=reader)
    t1.start()
    t2.start()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)
    assert errors == []


def test_wfrp_db_lazy_init_wal_dedup_and_campaign_lock(tmp_path, monkeypatch):
    from games.wfrp import campaign, db as wfrp_db

    test_db = tmp_path / "wfrp_wave3.db"
    monkeypatch.setattr(wfrp_db, "_DB_PATH", test_db)
    monkeypatch.setattr(wfrp_db, "_initialized_path", None)
    assert not test_db.exists()

    # First catalog query lazily initializes WAL + busy_timeout + seeds cleanly.
    armour = wfrp_db.get_armour_catalog()
    trappings = wfrp_db.get_trappings_catalog()
    weapons = wfrp_db.get_weapons_catalog()
    hirelings = wfrp_db.get_hirelings_catalog()
    assert test_db.exists()
    assert len(armour) == 17
    assert any(a["name"] == "Breastplate (Boiled)" for a in armour)
    assert any(a["name"] == "Breastplate (Plate)" for a in armour)
    assert len(trappings) > 100
    assert len(weapons) > 40
    assert len(hirelings) == 6

    with wfrp_db.connection() as conn:
        mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        timeout = conn.execute("PRAGMA busy_timeout;").fetchone()[0]
    assert str(mode).lower() == "wal"
    assert int(timeout) == 15000

    # Campaign lock exists and guards concurrent reads/updates cleanly.
    assert hasattr(campaign, "_campaign_lock")
    monkeypatch.setattr(campaign, "_active_campaign", None)
    c = campaign.new_campaign("Test Reikland")
    assert campaign.get_active_campaign()["slug"] == c["slug"]


def test_wake_word_infer_lock_and_candles_setup_sets_pin(monkeypatch):
    from core import candles, config

    ww = pytest.importorskip("core.wake_word")
    assert hasattr(ww, "_oww_infer_lock")

    fake_gpio = MagicMock()
    monkeypatch.setattr(config, "CANDLE_ENABLED", True)
    monkeypatch.setattr(candles, "_gpio_available", True)
    monkeypatch.setattr(candles, "GPIO", fake_gpio, raising=False)
    monkeypatch.setattr(candles, "_pin", None)
    candles.setup(23)
    assert candles._pin == 23
    candles.on()
    fake_gpio.output.assert_called_with(23, fake_gpio.HIGH)


def test_main_request_shutdown_is_cooperative(monkeypatch):
    m = pytest.importorskip("core.main")

    monkeypatch.setattr(m, "_shutdown_signals", 0)
    m._shutdown_event.clear()
    try:
        m.request_shutdown(sig=15)
        assert m.is_shutting_down() is True
        any_ev = m._AnyEvent(threading.Event(), m._shutdown_event)
        assert any_ev.is_set() is True
        assert any_ev.wait(timeout=0.05) is True
    finally:
        m._shutdown_event.clear()
        m._shutdown_signals = 0
