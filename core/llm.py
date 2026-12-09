"""
LLM backend for Omega-7 — Claude (Anthropic).

The whole codebase talks to the model through three entry points so call sites
stay independent of the client details:

    run_conversation(...)  agentic tool-use loop  → final assistant text
    simple(system, user)   single-shot completion → text
    vision(system, jpeg)   image + prompt          → text

Tool schemas are passed in Anthropic's shape ({name, description, input_schema}).
Persisted history is plain {"role", "content"(str)} turns.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import threading

from core import config, watchdog


# ── Public API ──────────────────────────────────────────────────────────────────

def run_conversation(*, system: str, history: list[dict], user_text: str,
                     tools: list[dict], execute_tool, on_tool_use=None,
                     slow_tools=frozenset(), parallel_tools=frozenset(),
                     on_before_tools=None, pause_tools=None, on_flush_text=None,
                     cancel_event=None, max_tokens: int = 4096,
                     system_suffix: str | None = None, long_cache: bool = False,
                     on_text=None, model: str | None = None) -> str:
    """Run the full tool-use loop and return the final assistant text.

    execute_tool(name, input_dict) -> str        runs one tool, returns its result
    on_tool_use(slow_names: list[str])            called once per turn before slow tools run
    slow_tools                                    names that should trigger on_tool_use
    parallel_tools                                explicit allowlist of read-only tools safe to
                                                  run concurrently when a round emits >1 tool_use
    on_before_tools()                             optional hook called before executing tools that
                                                  need audio/mic locks released (filtered by
                                                  `pause_tools` when supplied)
    pause_tools                                   optional set of tool names that trigger
                                                  `on_before_tools`; if None, all tools trigger it
    on_flush_text()                               optional non-blocking hook called before tools
                                                  that do NOT pause playback so any buffered
                                                  pre-tool sentence is flushed cleanly
    cancel_event                                  optional threading.Event checked during streaming
                                                  and between rounds to abort immediately on barge-in
    system_suffix                                 volatile per-turn context (date/speaker/facts/mood).
                                                  Sent with the new user turn, not in the system
                                                  prompt, so tools + system + history stay cacheable
    long_cache                                    if True, give Breakpoint #1 (tools+system) a 1h
                                                  ephemeral TTL instead of the default 5m TTL
    on_text(delta: str)                           if given, responses are streamed and every piece of
                                                  assistant text is passed here as it arrives. The
                                                  returned text is exactly the concatenation of what
                                                  on_text received, so a caller that speaks the deltas
                                                  has spoken the whole reply
    model                                         optional model override (e.g. CLAUDE_FAST_MODEL)
    """
    return _provider().run_conversation(
        system=system, system_suffix=system_suffix, long_cache=long_cache,
        history=history, user_text=user_text,
        tools=tools, execute_tool=execute_tool, on_tool_use=on_tool_use,
        slow_tools=slow_tools, parallel_tools=parallel_tools,
        on_before_tools=on_before_tools, pause_tools=pause_tools,
        on_flush_text=on_flush_text, cancel_event=cancel_event,
        max_tokens=max_tokens, on_text=on_text,
        model=model,
    )


def simple(system: str, user: str, max_tokens: int = 300, *, model: str | None = None) -> str:
    """Single-shot completion with a system prompt and one user message."""
    return _provider().simple(system, user, max_tokens, model=model)


def vision(system: str, jpeg_bytes: bytes, prompt: str, max_tokens: int = 150,
           *, model: str | None = None) -> str:
    """Describe a JPEG image given a system prompt and instruction."""
    return _provider().vision(system, jpeg_bytes, prompt, max_tokens, model=model)


# ── Prompt caching helpers ────────────────────────────────────────────────────
# Caching is a prefix match (tools → system → messages); any byte change before a
# cache_control breakpoint invalidates everything after it. Breakpoints used:
#   1. end of the stable system prompt        (tools + system)
#   2. end of the stored conversation history (reused by the next turn)
#   3. the latest message in the tool loop    (reused by the next loop iteration)
# Volatile per-turn context (clock, speaker, facts, mood) rides in the NEW user turn,
# after all of them, so it never invalidates the cached history.

_EPHEMERAL = {"type": "ephemeral"}
# 1-hour cache on the static tools+system prefix (~10k-16k tokens) so sporadic
# desk conversations don't pay a full cache miss every 5 minutes.
_EPHEMERAL_LONG = {"type": "ephemeral", "ttl": "1h"}

# Per-request timeout (seconds) and SDK retries for connection errors, 429s and 5xx.
_REQUEST_TIMEOUT = 45.0
_MAX_RETRIES = 2
# Tool-use rounds per turn before the model must answer in plain text.
_MAX_TOOL_ROUNDS = 8
# Tool output longer than this is never spoken as a fallback reply.
_MAX_FALLBACK_TOOL_TEXT = 300
# simple() and vision() take max_tokens as the length of the visible answer, but
# the model thinks first (adaptive thinking is on whenever `thinking` is omitted)
# and those tokens count against the same cap. At 400 the morning briefing came
# back cut off mid-sentence, or empty when thinking used the lot. Low effort keeps
# the thinking short on these one-shot jobs; this is room for what remains.
_THINKING_HEADROOM = 4000
_ONE_SHOT_CONFIG = {"effort": "low"}


_OMIT_THINKING_PREFIXES = ("claude-opus-5-5", "claude-fable-", "claude-mythos-")
_NO_EFFORT_PREFIXES = ("claude-haiku-4-", "claude-3-")


def _is_model_rejection(exc: BaseException) -> bool:
    """True if an Anthropic error indicates the requested model or model-specific
    option was rejected (HTTP 400 or 404), warranting a fallback to CLAUDE_MODEL."""
    return getattr(exc, "status_code", None) in (400, 404)


def _conversation_thinking_kwargs(model: str | None = None) -> dict:
    """Keep voice conversations snappy by turning off pre-response thinking by default.

    Anthropic model support:
      - claude-sonnet-5-5*: accepts {"type": "between_tools"} (rejects "disabled")
      - claude-opus-5-5*, claude-fable-*, claude-mythos-*: reject both; omit `thinking`
      - claude-haiku-4-*: accepts "disabled", rejects "between_tools" and output_config.effort
      - claude-haiku-5-5*: accepts "disabled" and output_config.effort, rejects "between_tools"
      - all other models: accept "disabled"
    Set CLAUDE_THINKING=low (or medium/high/adaptive/between_tools) in .env to override.
    """
    mode = (getattr(config, "CLAUDE_THINKING", "disabled") or "disabled").strip().lower()
    m = ((model if model is not None else getattr(config, "CLAUDE_MODEL", "")) or "").strip().lower()
    if mode == "between_tools":
        if m.startswith("claude-sonnet-5-5"):
            return {"thinking": {"type": "between_tools"}}
        if m.startswith(_OMIT_THINKING_PREFIXES):
            return {}
        return {"thinking": {"type": "disabled"}}
    if mode in ("disabled", "off", "none", "false", "0"):
        if m.startswith("claude-sonnet-5-5"):
            return {"thinking": {"type": "between_tools"}}
        if m.startswith(_OMIT_THINKING_PREFIXES):
            return {}
        return {"thinking": {"type": "disabled"}}
    if mode in ("low", "medium", "high"):
        if m.startswith(_NO_EFFORT_PREFIXES):
            return {"thinking": {"type": "disabled"}}
        return {"output_config": {"effort": mode}}
    if mode in ("adaptive", "on", "true", "1", "default"):
        return {}
    print(f"[llm] Unknown CLAUDE_THINKING={mode!r}; leaving model default thinking setting.")
    return {}


def _one_shot_kwargs(model: str, max_tokens: int) -> dict:
    """Model-appropriate token/thinking parameters for one-shot simple()/vision() calls.

    Haiku 4.5 does not support `output_config={"effort": ...}` (returns HTTP 400)
    and accepts `thinking={"type": "disabled"}` directly with no thinking headroom.
    Sonnet/Opus 5.x use adaptive thinking with `output_config={"effort": "low"}`
    plus `_THINKING_HEADROOM`.
    """
    m = (model or "").strip().lower()
    if "haiku" in m:
        return {"max_tokens": max_tokens, "thinking": {"type": "disabled"}}
    return {
        "max_tokens": max_tokens + _THINKING_HEADROOM,
        "output_config": _ONE_SHOT_CONFIG,
    }


def _system_blocks(system: str, *, long_ttl: bool = False) -> list[dict]:
    cc = _EPHEMERAL_LONG if long_ttl else _EPHEMERAL
    return [{"type": "text", "text": system, "cache_control": cc}]


def _normalize_messages(history: list[dict]) -> list[dict]:
    """Ensure stored history satisfies Anthropic's strict role-alternation rules.

    If history begins with an assistant turn (e.g. a proactive greeting recorded
    after a reset), prepend a minimal synthetic user turn so that context is
    preserved rather than dropped; merge consecutive same-role rows so the
    Messages API never rejects a turn with HTTP 400.
    """
    normalized: list[dict] = []
    for h in history:
        role = h.get("role")
        content = h.get("content")
        if role not in ("user", "assistant"):
            continue
        if not normalized and role == "assistant":
            normalized.append({"role": "user", "content": "(session resumed)"})
        if normalized and normalized[-1]["role"] == role:
            prev = normalized[-1]["content"]
            if isinstance(prev, str) and isinstance(content, str):
                normalized[-1]["content"] = f"{prev}\n\n{content}"
            else:
                prev_blocks = _as_blocks(normalized[-1])
                add_blocks = [{"type": "text", "text": content}] if isinstance(content, str) else list(content)
                prev_blocks.extend(add_blocks)
        else:
            normalized.append({"role": role, "content": content})
    return normalized


def _as_blocks(message: dict) -> list:
    content = message["content"]
    if isinstance(content, str):
        content = [{"type": "text", "text": content}]
        message["content"] = content
    return content


def _set_breakpoints(messages: list[dict], history_end: int, *, include_latest: bool = False) -> None:
    """Mark the end of the stored history (and the latest message during multi-round
    tool loops); clear any others so the request never exceeds the 4-breakpoint limit."""
    for m in messages:
        c = m.get("content")
        if isinstance(c, list):
            for b in c:
                if isinstance(b, dict):
                    b.pop("cache_control", None)
    targets = {history_end}
    if include_latest:
        targets.add(len(messages) - 1)
    for idx in targets:
        if 0 <= idx < len(messages):
            content = _as_blocks(messages[idx])
            if content and isinstance(content[-1], dict):
                content[-1]["cache_control"] = _EPHEMERAL


def _log_cache(response, where: str) -> None:
    from core import config as _cfg
    if not getattr(_cfg, "AUDIO_DEBUG", False):
        return
    u = response.usage
    read = getattr(u, "cache_read_input_tokens", 0) or 0
    write = getattr(u, "cache_creation_input_tokens", 0) or 0
    print(f"[llm] {where} cache: read={read} write={write} uncached_input={u.input_tokens}")


def _one_shot_text(response, where: str) -> str:
    """All the text of a one-shot reply, warning if it was cut off at max_tokens."""
    if response.stop_reason == "max_tokens":
        print(f"[llm] {where} reply hit max_tokens ({response.usage.output_tokens} tokens) "
              "and is cut short.")
    return " ".join(b.text for b in response.content
                    if getattr(b, "type", None) == "text" and b.text).strip()


# ── Provider (lazy, cached) ──────────────────────────────────────────────────────

_cached: "_ClaudeProvider | None" = None
_cached_key: tuple[str, str] | None = None
_provider_lock = threading.Lock()


def _provider() -> "_ClaudeProvider":
    global _cached, _cached_key
    want = (config.ANTHROPIC_API_KEY, config.CLAUDE_MODEL)
    old = None
    with _provider_lock:
        if _cached is None or _cached_key != want:
            old = _cached
            _cached = _ClaudeProvider()
            _cached_key = want
        provider = _cached
    if old is not None:
        try:
            old._client.close()
        except Exception:
            pass
    return provider


class _ClaudeProvider:
    def __init__(self):
        from anthropic import Anthropic
        if not config.ANTHROPIC_API_KEY:
            raise RuntimeError("ANTHROPIC_API_KEY is not set.")
        # A stalled connection must not freeze the skull for minutes: bound each
        # request and let the SDK retry transient failures with backoff.
        self._client = Anthropic(api_key=config.ANTHROPIC_API_KEY,
                                 timeout=_REQUEST_TIMEOUT, max_retries=_MAX_RETRIES)
        self._model = config.CLAUDE_MODEL

    def run_conversation(self, *, system, system_suffix, history, user_text, tools, execute_tool,
                         on_tool_use, slow_tools, max_tokens, parallel_tools=frozenset(),
                         on_before_tools=None, pause_tools=None, on_flush_text=None,
                         cancel_event=None, long_cache=False, on_text=None, model=None):
        active_model = model or self._model
        system_blocks = _system_blocks(system, long_ttl=long_cache)
        messages = _normalize_messages(history)
        history_end = len(messages) - 1
        if system_suffix:
            user_content = [
                {"type": "text", "text": f"<turn_context>{system_suffix}\n</turn_context>"},
                {"type": "text", "text": user_text},
            ]
        else:
            user_content = user_text
        # If stored history somehow ended on a user turn (e.g. crashed mid-turn),
        # merge so user/assistant roles still strictly alternate.
        if messages and messages[-1]["role"] == "user":
            prev_blocks = _as_blocks(messages[-1])
            add_blocks = [{"type": "text", "text": user_content}] if isinstance(user_content, str) else list(user_content)
            prev_blocks.extend(add_blocks)
            history_end = len(messages) - 2
        else:
            messages.append({"role": "user", "content": user_content})

        last_tool_text_result = ""
        # Text from every round, in order. A round that ends in a tool call may
        # still say something first ("Consulting the archives."); when streaming,
        # that has already been spoken, so it belongs in the returned reply too.
        texts: list[str] = []
        rounds = 0
        thinking_kw = _conversation_thinking_kwargs(active_model)
        while True:
            if cancel_event is not None and cancel_event.is_set():
                return " ".join(texts)
            watchdog.beat()  # each round is bounded by the request timeout and retries
            # Only place Breakpoint #3 on messages[-1] once inside a tool loop;
            # on round 0 the user message carries ephemeral <turn_context> that
            # is stripped before saving to history, so caching it would never be read.
            _set_breakpoints(messages, history_end, include_latest=(rounds > 0))
            extra = dict(thinking_kw)
            if rounds >= _MAX_TOOL_ROUNDS:
                # Runaway tool loop: force a plain-text answer from what it has.
                print(f"[llm] Tool-use limit ({_MAX_TOOL_ROUNDS} rounds) reached — requesting final answer.")
                extra["tool_choice"] = {"type": "none"}
            stream_parts: list[str] = []

            def _wrapped_on_text(delta: str) -> None:
                stream_parts.append(delta)
                if on_text is not None:
                    on_text(delta)

            round_cb = _wrapped_on_text if on_text is not None else None
            try:
                response = self._call_with_retry(
                    on_text=round_cb,
                    cancel_event=cancel_event,
                    model=active_model, max_tokens=max_tokens, system=system_blocks,
                    tools=tools, messages=messages, **extra,
                )
            except Exception as e:
                if active_model != self._model and rounds == 0 and not texts and _is_model_rejection(e):
                    print(f"[llm] Fast model {active_model!r} rejected ({e}); falling back to {self._model!r}.")
                    active_model = self._model
                    thinking_kw = _conversation_thinking_kwargs(active_model)
                    extra = dict(thinking_kw)
                    stream_parts.clear()
                    response = self._call_with_retry(
                        on_text=round_cb,
                        cancel_event=cancel_event,
                        model=active_model, max_tokens=max_tokens, system=system_blocks,
                        tools=tools, messages=messages, **extra,
                    )
                else:
                    raise
            if response is None:
                partial = "".join(stream_parts).strip()
                if partial:
                    texts.append(partial)
                return " ".join(texts)
            _log_cache(response, "run_conversation")
            round_text = " ".join(
                b.text for b in response.content
                if getattr(b, "type", None) == "text" and getattr(b, "text", None)
            ).strip()
            if round_text:
                texts.append(round_text)
            if cancel_event is not None and cancel_event.is_set():
                return " ".join(texts)
            if response.stop_reason != "tool_use" or rounds >= _MAX_TOOL_ROUNDS:
                if (not round_text and last_tool_text_result
                        and len(last_tool_text_result) <= _MAX_FALLBACK_TOOL_TEXT
                        and "INSTRUCTION" not in last_tool_text_result):
                    # A short, speakable tool result (e.g. a dice roll) with no model text.
                    if on_text is not None:
                        on_text(last_tool_text_result)
                    texts.append(last_tool_text_result)
                return " ".join(texts)
            rounds += 1

            tool_blocks = [b for b in response.content if getattr(b, "type", None) == "tool_use"]
            needs_pause = bool(
                tool_blocks
                and on_before_tools is not None
                and (pause_tools is None or any(b.name in pause_tools for b in tool_blocks))
            )
            if needs_pause:
                try:
                    on_before_tools()
                except Exception as e:
                    print(f"[llm] before-tools hook error: {e}")
            elif tool_blocks and on_flush_text is not None:
                try:
                    on_flush_text()
                except Exception as e:
                    print(f"[llm] flush-text hook error: {e}")
            if cancel_event is not None and cancel_event.is_set():
                return " ".join(texts)

            slow = [b.name for b in tool_blocks if b.name in slow_tools]
            if slow and on_tool_use is not None:
                try:
                    on_tool_use(slow)
                except Exception as e:
                    print(f"[llm] tool-use notify error: {e}")

            tool_results = []
            can_parallel = (
                len(tool_blocks) > 1
                and bool(parallel_tools)
                and all(b.name in parallel_tools for b in tool_blocks)
            )
            if not can_parallel:
                for block in tool_blocks:
                    watchdog.beat()
                    result = execute_tool(block.name, dict(block.input))
                    watchdog.beat()
                    if isinstance(result, str) and result.strip():
                        last_tool_text_result = result.strip()
                    tool_results.append({
                        "type": "tool_result",
                        "tool_use_id": block.id,
                        "content": result,
                    })
            else:
                # Run explicitly allowlisted read-only tools concurrently while preserving exact order.
                def _run_block(blk):
                    return execute_tool(blk.name, dict(blk.input))

                with ThreadPoolExecutor(max_workers=min(4, len(tool_blocks)), thread_name_prefix="llm_tool") as pool:
                    futures = [pool.submit(_run_block, blk) for blk in tool_blocks]
                    for block, fut in zip(tool_blocks, futures):
                        watchdog.beat()
                        result = fut.result()
                        watchdog.beat()
                        if isinstance(result, str) and result.strip():
                            last_tool_text_result = result.strip()
                        tool_results.append({
                            "type": "tool_result",
                            "tool_use_id": block.id,
                            "content": result,
                        })
            messages.append({"role": "assistant", "content": response.content})
            messages.append({"role": "user", "content": tool_results})

    def _call_with_retry(self, on_text=None, cancel_event=None, **kwargs):
        # Retries with backoff and the request timeout are handled by the SDK client.
        if on_text is None:
            return self._client.messages.create(**kwargs)
        # Streamed: text deltas go to on_text as they arrive; tool calls and usage
        # come back in the assembled final message exactly as with create().
        emitted = False
        try:
            with self._client.messages.stream(**kwargs) as stream:
                for event in stream:
                    watchdog.beat()
                    if cancel_event is not None and cancel_event.is_set():
                        return None
                    if event.type == "text" and event.text:
                        emitted = True
                        on_text(event.text)
                if cancel_event is not None and cancel_event.is_set():
                    return None
                return stream.get_final_message()
        except Exception as e:
            if cancel_event is not None and cancel_event.is_set():
                return None
            if emitted:
                raise
            # Nothing was spoken yet, so a plain request loses nothing.
            watchdog.beat()
            print(f"[llm] Streaming failed before any text ({type(e).__name__}: {e}) — retrying unstreamed.")
            fallback_client = (
                self._client.with_options(max_retries=1)
                if hasattr(self._client, "with_options")
                else self._client
            )
            response = fallback_client.messages.create(**kwargs)
            watchdog.beat()
            for block in response.content:
                if getattr(block, "type", None) == "text" and block.text:
                    on_text(block.text)
            return response

    def simple(self, system, user, max_tokens, *, model=None):
        active_model = model or self._model
        sys_blocks = _system_blocks(system)
        msgs = [{"role": "user", "content": user}]
        try:
            r = self._call_with_retry(
                model=active_model,
                system=sys_blocks,
                messages=msgs,
                **_one_shot_kwargs(active_model, max_tokens),
            )
        except Exception as e:
            if active_model != self._model and _is_model_rejection(e):
                print(f"[llm] Fast model {active_model!r} rejected in simple() ({e}); falling back to {self._model!r}.")
                r = self._call_with_retry(
                    model=self._model,
                    system=sys_blocks,
                    messages=msgs,
                    **_one_shot_kwargs(self._model, max_tokens),
                )
            else:
                raise
        _log_cache(r, "simple")
        return _one_shot_text(r, "simple")

    def vision(self, system, jpeg_bytes, prompt, max_tokens, *, model=None):
        import base64
        active_model = model or self._model
        b64 = base64.standard_b64encode(jpeg_bytes).decode()
        sys_blocks = _system_blocks(system)
        msgs = [{"role": "user", "content": [
            {"type": "image", "source": {"type": "base64",
                                         "media_type": "image/jpeg", "data": b64}},
            {"type": "text", "text": prompt},
        ]}]
        try:
            r = self._call_with_retry(
                model=active_model,
                system=sys_blocks,
                messages=msgs,
                **_one_shot_kwargs(active_model, max_tokens),
            )
        except Exception as e:
            if active_model != self._model and _is_model_rejection(e):
                print(f"[llm] Fast model {active_model!r} rejected in vision() ({e}); falling back to {self._model!r}.")
                r = self._call_with_retry(
                    model=self._model,
                    system=sys_blocks,
                    messages=msgs,
                    **_one_shot_kwargs(self._model, max_tokens),
                )
            else:
                raise
        return _one_shot_text(r, "vision")
