"""Regression tests for live latency fixes and barge-in cancellation.

Covers:
1. Selective `pause_tools` in `core.llm.run_conversation`: non-audio tools
   (`news_search`, `web_search`, etc.) run immediately in parallel with pre-tool
   speech via non-blocking `on_flush_text`, while audio/lock tools still pause.
2. Immediate LLM stream/round cancellation via `cancel_event` when barge-in fires.
3. `_ACK_DELAY_SECS >= 1.5` so normal fast turns skip the 2-second canned filler.
4. Dice roll `defer_dice_settle` overlapping TTS synthesis with the 3D die tumble.
5. Morning briefing `_h_briefing` recording its spoken text to conversation history.
"""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest


def _text_block(text: str):
    return SimpleNamespace(type="text", text=text)


def _tool_block(name: str, tool_input: dict | None = None, tid: str = "t1"):
    return SimpleNamespace(type="tool_use", name=name, input=tool_input or {}, id=tid)


def _response(content, stop_reason: str = "end_turn"):
    return SimpleNamespace(
        content=content,
        stop_reason=stop_reason,
        usage=SimpleNamespace(input_tokens=10, output_tokens=10),
    )


class _FakeStream:
    def __init__(self, events, final_response, on_step=None):
        self._events = list(events)
        self._final = final_response
        self._on_step = on_step
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.closed = True
        return False

    def __iter__(self):
        for ev in self._events:
            if self._on_step is not None:
                self._on_step(ev)
            yield ev

    def get_final_message(self):
        return self._final


def test_llm_only_pauses_for_audio_locking_tools_and_flushes_others(monkeypatch):
    from core import brain, llm

    calls = {"pause": 0, "flush": 0, "tools": []}
    responses = [
        _response([_text_block("Let me check the news."), _tool_block("news_search", {"query": "music"})], "tool_use"),
        _response([_text_block("Here is the dispatch.")], "end_turn"),
    ]
    idx = [0]

    def fake_stream(**kwargs):
        resp = responses[idx[0]]
        idx[0] += 1
        evs = [SimpleNamespace(type="text", text=b.text) for b in resp.content if b.type == "text"]
        return _FakeStream(evs, resp)

    prov = object.__new__(llm._ClaudeProvider)
    prov._model = "claude-sonnet-5-5"
    prov._client = SimpleNamespace(messages=SimpleNamespace(stream=fake_stream))

    out = prov.run_conversation(
        system="sys",
        system_suffix=None,
        history=[],
        user_text="music news?",
        tools=[],
        execute_tool=lambda n, inp: (calls["tools"].append(n) or "ok"),
        on_tool_use=None,
        slow_tools=frozenset(),
        max_tokens=200,
        on_before_tools=lambda: calls.__setitem__("pause", calls["pause"] + 1),
        pause_tools=brain._AUDIO_LOCKING_TOOLS,
        on_flush_text=lambda: calls.__setitem__("flush", calls["flush"] + 1),
        on_text=lambda d: None,
    )
    assert "Here is the dispatch." in out
    assert calls["tools"] == ["news_search"]
    assert calls["pause"] == 0   # news_search MUST NOT stall behind pre-tool speech
    assert calls["flush"] == 1   # pre-tool clause flushed non-blocking


def test_llm_still_pauses_for_audio_locking_tools(monkeypatch):
    from core import brain, llm

    calls = {"pause": 0, "flush": 0}
    responses = [
        _response([_text_block("Enrolling your face now."), _tool_block("register_face", {"name": "Sean"})], "tool_use"),
        _response([_text_block("Done.")], "end_turn"),
    ]
    idx = [0]

    def fake_stream(**kwargs):
        resp = responses[idx[0]]
        idx[0] += 1
        evs = [SimpleNamespace(type="text", text=b.text) for b in resp.content if b.type == "text"]
        return _FakeStream(evs, resp)

    prov = object.__new__(llm._ClaudeProvider)
    prov._model = "claude-sonnet-5-5"
    prov._client = SimpleNamespace(messages=SimpleNamespace(stream=fake_stream))

    prov.run_conversation(
        system="sys",
        system_suffix=None,
        history=[],
        user_text="enroll face",
        tools=[],
        execute_tool=lambda n, inp: "enrolled",
        on_tool_use=None,
        slow_tools=frozenset(),
        max_tokens=200,
        on_before_tools=lambda: calls.__setitem__("pause", calls["pause"] + 1),
        pause_tools=brain._AUDIO_LOCKING_TOOLS,
        on_flush_text=lambda: calls.__setitem__("flush", calls["flush"] + 1),
        on_text=lambda d: None,
    )
    assert calls["pause"] == 1
    assert calls["flush"] == 0


def test_llm_cancel_event_aborts_stream_and_skips_tools():
    from core import llm

    cancel = threading.Event()
    emitted = []
    tool_ran = []

    evs = [
        SimpleNamespace(type="text", text="First part. "),
        SimpleNamespace(type="text", text="Second part that should not run. "),
        SimpleNamespace(type="text", text="Third part."),
    ]
    final_resp = _response([_text_block("all"), _tool_block("news_search")], "tool_use")
    stream_obj = None

    def on_step(ev):
        if len(emitted) >= 1:
            cancel.set()

    def fake_stream(**kwargs):
        nonlocal stream_obj
        stream_obj = _FakeStream(evs, final_resp, on_step=on_step)
        return stream_obj

    prov = object.__new__(llm._ClaudeProvider)
    prov._model = "claude-sonnet-5-5"
    prov._client = SimpleNamespace(messages=SimpleNamespace(stream=fake_stream))

    out = prov.run_conversation(
        system="sys",
        system_suffix=None,
        history=[],
        user_text="tell me a story",
        tools=[],
        execute_tool=lambda n, inp: tool_ran.append(n) or "ok",
        on_tool_use=None,
        slow_tools=frozenset(),
        max_tokens=200,
        cancel_event=cancel,
        on_text=lambda d: emitted.append(d),
    )
    assert stream_obj is not None and stream_obj.closed is True
    assert emitted == ["First part. "]
    assert out == "First part."
    assert tool_ran == []


def test_ack_delay_exceeds_fast_first_audio_latency():
    m = pytest.importorskip("core.main")
    assert m._ACK_DELAY_SECS >= 1.5


def test_reply_streamer_flush_text_is_non_blocking_and_sets_interrupt_event(monkeypatch):
    m = pytest.importorskip("core.main")

    monkeypatch.setattr(m.cast_audio, "is_configured", lambda: False)
    monkeypatch.setattr(m.watchdog, "beat", lambda: None)
    for obj, name in (
        (m.eyes, "on"), (m.eyes, "off"), (m.eyes, "set_amplitude"),
        (m.display, "on"), (m.display, "idle"), (m.display, "set_amplitude"),
    ):
        monkeypatch.setattr(obj, name, lambda *a, **k: None, raising=False)

    synth_sentences = []
    release_play = threading.Event()

    def fake_synth_stream(sentence):
        synth_sentences.append(sentence)
        yield (16000, b"\x10\x00" * 40)

    def fake_play_pcm_stream(chunks, **kw):
        it = iter(chunks)
        first = next(it, None)
        assert first is not None
        release_play.wait(timeout=2.0)
        for _ in it:
            pass
        return True

    monkeypatch.setattr(m.wake_word, "wait_for_wake_word", lambda **kw: False)
    monkeypatch.setattr(m.tts, "synthesize_stream", fake_synth_stream)
    monkeypatch.setattr(m.audio, "play_pcm_stream", fake_play_pcm_stream)

    streamer = m._ReplyStreamer(on_wake=None)
    # Short pre-tool sentence under min_chars that stays buffered until flush_text().
    streamer.feed("Checking now.")
    t0 = time.monotonic()
    streamer.flush_text()
    # Must return immediately without waiting for release_play!
    assert time.monotonic() - t0 < 0.2
    streamer.feed("Here is the full answer.")
    streamer.end_of_text()
    release_play.set()
    assert streamer.wait(timeout=3.0) is False
    assert synth_sentences == ["Checking now.", "Here is the full answer."]


def test_dice_defer_settle_overlaps_tts_with_tumble(monkeypatch):
    from core import brain

    monkeypatch.setattr(brain, "_DICE_SETTLE_SECS", 0.25)
    # Stub sfx and display so no hardware is touched.
    import core.sfx as sfx_mod
    import core.display as disp_mod
    monkeypatch.setattr(sfx_mod, "play", lambda *a, **k: None)
    monkeypatch.setattr(disp_mod, "start_die_roll", lambda *a, **k: None)

    t0 = time.monotonic()
    with brain.defer_dice_settle() as settle:
        brain._trigger_dice_effects("12")
        # _trigger_dice_effects returns immediately when deferred
        after_trigger = time.monotonic() - t0
        assert after_trigger < 0.1
        assert settle.land_at is not None
        # Simulate TTS synthesis taking 0.15s during the 0.25s tumble
        time.sleep(0.15)
        settle.wait_remaining()
    total = time.monotonic() - t0
    # Total should be ~0.25s (overlapped), NOT 0.25 + 0.15 = 0.40s (sequential)
    assert 0.22 <= total < 0.36


def test_h_briefing_records_assistant_turn(monkeypatch):
    m = pytest.importorskip("core.main")
    from core import brain, web

    recorded = []
    spoken = []
    monkeypatch.setattr(brain, "generate_daily_briefing", lambda: "Guardian says music labels exploit fans.")
    monkeypatch.setattr(brain, "mark_daily_briefing_done", lambda: None)
    monkeypatch.setattr(brain, "record_assistant_turn", lambda text: recorded.append(text))
    monkeypatch.setattr(web, "log_vox", lambda who, text: None)
    monkeypatch.setattr(m, "_say", lambda turn, text, **kw: spoken.append(text) or False)
    monkeypatch.setattr(m.display, "stop_noosphere_scan", lambda: None)
    monkeypatch.setattr(m.display, "stop_auspex_scan", lambda: None)

    turn = m._Turn(
        user_text="give me my morning report",
        text="give me my morning report",
        speaker_name="Sean",
        on_wake=None,
        briefing_awaiting=True,
    )
    intent = SimpleNamespace(args={"answer": "yes"})
    assert m._h_briefing(intent, turn) is True
    assert recorded == ["Guardian says music labels exploit fans."]
    assert spoken == ["Guardian says music labels exploit fans."]


def test_reply_streamer_wake_guard_clears_for_later_sentences(monkeypatch):
    """Saying the wake word in sentence 1 must not disable raw-mic barge-in for
    the rest of a 30-second reply."""
    m = pytest.importorskip("core.main")

    monkeypatch.setattr(m.cast_audio, "is_configured", lambda: False)
    monkeypatch.setattr(m.wake_word, "WAKE_WORD_MODEL", "models/Servo_Skull.onnx")
    monkeypatch.setattr(m.wake_word, "wait_for_wake_word", lambda **kw: False)
    monkeypatch.setattr(m.watchdog, "beat", lambda: None)
    monkeypatch.setattr(m, "_WAKE_GUARD_TAIL_SECS", 0.05)
    for obj, name in (
        (m.eyes, "on"), (m.eyes, "off"), (m.eyes, "set_amplitude"),
        (m.display, "on"), (m.display, "idle"), (m.display, "set_amplitude"),
    ):
        monkeypatch.setattr(obj, name, lambda *a, **k: None, raising=False)

    observed = []
    streamer_ref = [None]

    def fake_synth_stream(sentence):
        # Tag PCM bytes with sentence index so player can inspect _wake_guard state.
        tag = b"\x01\x00" if "servo-skull" in sentence.lower() else b"\x02\x00"
        yield (16000, tag * 40)

    def fake_play_pcm_stream(chunks, **kw):
        for _sr, pcm in chunks:
            if pcm[:2] == b"\x01\x00":
                observed.append(("wake_sentence", streamer_ref[0]._wake_guard.is_set()))
            else:
                time.sleep(0.12)  # wait past _WAKE_GUARD_TAIL_SECS
                observed.append(("later_sentence", streamer_ref[0]._wake_guard.is_set()))
        return True

    monkeypatch.setattr(m.tts, "synthesize_stream", fake_synth_stream)
    monkeypatch.setattr(m.audio, "play_pcm_stream", fake_play_pcm_stream)

    streamer = m._ReplyStreamer(on_wake=None)
    streamer_ref[0] = streamer
    streamer.feed("Why did the servo-skull fail as a footballer? ")
    streamer.feed("Because the Administratum moved the goalposts to another sector.")
    streamer.end_of_text()
    assert streamer.wait(timeout=3.0) is False
    assert observed == [("wake_sentence", True), ("later_sentence", False)]
