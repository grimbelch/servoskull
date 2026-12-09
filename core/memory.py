from __future__ import annotations
import json
import queue
import threading

from core import config
from core import llm as _llm
from core import db

_EXTRACT_SYSTEM = """\
You are a memory extraction system for an AI assistant. \
Given a single conversation exchange (with speaker attribution) plus the facts already known, extract any NEW facts worth remembering long-term about the speaker or people they mention. \
Include: names, locations (home, work, city), relationships, occupations, hobbies, preferences, pets, important possessions. \
Do NOT include transient information (current questions, today's weather, etc.). \
Do NOT repeat a fact that is already known unless the exchange CORRECTS it. \
IMPORTANT SPEAKER ATTRIBUTION RULE: Pay strict attention to who is speaking. \
If the speaker is a guest or Unknown/Unregistered (NOT the owner), attribute any facts about them explicitly by name (e.g. "Alex lives in Seattle") or skip if unknown, and NEVER put owner facts into "replaces". \
Only when the OWNER speaks may single-valued owner attributes (name, home address) supersede outdated facts via "replaces". \
Return a JSON array of objects, each {"fact": "<short fact string>", "replaces": ["<exact existing fact to delete>", ...]}. \
Use an empty "replaces" list for a purely additive fact. \
Return [] if nothing new or memorable was said. \
Return ONLY the JSON array — no explanation, no markdown."""

_MAX_FACTS = 150
_MAX_FACT_CHARS = 250
_MIN_FORGET_QUERY_CHARS = 3
_MAX_FORGET_MATCHES = 3


def _clean_fact_text(text: str) -> str:
    cleaned = " ".join(str(text or "").replace("\x00", "").split())
    return cleaned[:_MAX_FACT_CHARS].strip()

# ── Long-term explicit memory (only changes on direct user instruction) ────────

def load_longterm(personality: str | None = None) -> list[str]:
    return db.get_memory_facts(longterm=True, personality=personality)

def remember(fact: str, personality: str | None = None) -> str:
    """Add a fact to long-term memory. Returns confirmation string."""
    fact = _clean_fact_text(fact)
    if not fact:
        return "Cannot store an empty fact."
    p = personality or config.get_personality_key()
    facts = load_longterm(personality=p)
    if fact.lower() in {f.lower() for f in facts}:
        return "Already committed to long-term memory."
    db.add_memory_fact(fact, longterm=True, personality=p)
    print(f"[memory] Longterm stored ({p}): {fact!r}")
    return f"Committed to long-term memory: {fact}"

def forget(query: str, personality: str | None = None, *, force: bool = False) -> str:
    """Remove facts matching query. Refuses overly broad wipes unless force=True."""
    p = personality or config.get_personality_key()
    facts = load_longterm(personality=p)
    q = (query or "").strip().lower()
    if len(q) < _MIN_FORGET_QUERY_CHARS:
        return (
            f"Refused: forget query must be at least {_MIN_FORGET_QUERY_CHARS} characters "
            "to prevent accidental mass erasure."
        )
    matches = [f for f in facts if q in f.lower()]
    if not matches:
        return f"No long-term memory found matching: {query}"
    if len(matches) > _MAX_FORGET_MATCHES and not force:
        return (
            f"Refused: '{query}' matches {len(matches)} facts (limit {_MAX_FORGET_MATCHES}). "
            "Be more specific so memories are not wiped in bulk."
        )
    for m in matches:
        db.remove_memory_fact(m, longterm=True, personality=p)
    removed = "; ".join(matches)
    print(f"[memory] Longterm removed ({p}): {removed!r}")
    return f"Erased from long-term memory: {removed}"

def update(query: str, new_fact: str, personality: str | None = None) -> str:
    """Replace the fact matching query with new_fact. Returns confirmation string."""
    new_fact = _clean_fact_text(new_fact)
    if not new_fact:
        return "Cannot update to an empty fact."
    p = personality or config.get_personality_key()
    facts = load_longterm(personality=p)
    q = (query or "").strip().lower()
    if len(q) < _MIN_FORGET_QUERY_CHARS:
        return f"Refused: update query must be at least {_MIN_FORGET_QUERY_CHARS} characters."
    matches = [f for f in facts if q in f.lower()]
    if not matches:
        return f"No long-term memory found matching: {query}. Use remember_fact to add it as new."
    if len(matches) > _MAX_FORGET_MATCHES:
        return f"Refused: '{query}' matches {len(matches)} facts; narrow the query first."
    for m in matches:
        db.update_memory_fact(m, new_fact, longterm=True, personality=p)
    print(f"[memory] Longterm updated ({p}): {matches} → {new_fact!r}")
    return f"Updated long-term memory: {'; '.join(matches)} → {new_fact}"

def longterm_prompt(facts: list[str]) -> str:
    if not facts:
        return ""
    lines = "\n".join(f"- {f}" for f in facts)
    return f"\n\nEXPLICITLY REMEMBERED FACTS (permanent until forgotten):\n{lines}"

# ── Short-term implicit memory (extracted automatically) ─────────────────────────

def load(personality: str | None = None) -> list[str]:
    return db.get_memory_facts(longterm=False, personality=personality)

def facts_prompt(facts: list[str]) -> str:
    """Format the facts list for injection into the system prompt."""
    if not facts:
        return ""
    lines = "\n".join(f"- {f}" for f in facts)
    return f"\n\nKNOWN FACTS ABOUT THE USER AND THEIR WORLD:\n{lines}\nRefer to these naturally when relevant."

def extract_and_store(
    user_text: str,
    assistant_text: str,
    personality: str | None = None,
    *,
    speaker_name: str | None = None,
    is_owner: bool = True,
) -> None:
    """Extract memorable facts from one exchange and merge into memory. Runs in background.

    Only owner turns may mutate persisted memory so guests or unknown voices
    cannot poison or overwrite long-term context.
    """
    if not is_owner:
        return
    p = personality or config.get_personality_key()
    try:
        existing = load(personality=p)
        existing_block = "\n".join(f"- {f}" for f in existing) or "(none yet)"
        speaker_desc = (
            f"{speaker_name} (OWNER)" if (speaker_name and is_owner)
            else f"{speaker_name} (GUEST - NOT OWNER)" if speaker_name
            else "Unknown/Unregistered (NOT OWNER)"
        )
        fast_model = getattr(config, "CLAUDE_FAST_MODEL", None) or None
        raw = _llm.simple(
            _EXTRACT_SYSTEM,
            f"Already known facts:\n{existing_block}\n\n"
            f"New exchange:\nSpeaker: {speaker_desc}\nUser said: {user_text}\nAssistant replied: {assistant_text}",
            max_tokens=400,
            model=fast_model,
        ).strip()
        
        # Models sometimes wrap JSON in a ```json fence — strip it before parsing.
        if raw.startswith("```"):
            raw = raw.strip("`")
            raw = raw[raw.find("["):raw.rfind("]") + 1] if "[" in raw else raw
            
        items = json.loads(raw)
        if not isinstance(items, list) or not items:
            return

        # Accept either bare strings (legacy) or {"fact", "replaces"} objects.
        new_items: list[tuple[str, list[str]]] = []
        for it in items:
            if isinstance(it, str):
                cleaned = _clean_fact_text(it)
                if cleaned:
                    new_items.append((cleaned, []))
            elif isinstance(it, dict) and isinstance(it.get("fact"), str):
                cleaned = _clean_fact_text(it["fact"])
                if not cleaned:
                    continue
                # Hard guardrail in code: guests and unknown speakers can NEVER delete
                # or overwrite existing facts via "replaces".
                replaces = [r for r in (it.get("replaces") or []) if isinstance(r, str)] if is_owner else []
                new_items.append((cleaned, replaces))
        
        if not new_items:
            return

        changed = False
        for fact, replaces in new_items:
            # Delete any facts the model flagged as superseded (case-insensitive).
            for r in replaces:
                rl = r.lower()
                matches = [f for f in existing if f.lower() == rl]
                for m in matches:
                    db.remove_memory_fact(m, longterm=False, personality=p)
                    changed = True
                    existing.remove(m)
                    
            if fact.lower() not in {f.lower() for f in existing}:
                db.add_memory_fact(fact, longterm=False, personality=p)
                existing.append(fact)
                changed = True

        if changed:
            db.enforce_memory_limit(_MAX_FACTS, personality=p)
            print(f"[memory] Memory updated ({p}) → {len(existing)} fact(s)")
            
    except Exception as e:
        print(f"[memory] Extraction error ({p}): {e}")

# Memory extraction costs a Claude call, so skip exchanges that can't contain a
# personal fact, and run extractions one at a time on a single worker thread.
_MIN_WORDS_FOR_EXTRACTION = 4
_extract_queue: "queue.Queue[tuple[str, str, str, str | None, bool]]" = queue.Queue(maxsize=8)
_worker_started = False
_worker_lock = threading.Lock()


def _extract_worker() -> None:
    while True:
        user_text, assistant_text, p, speaker_name, is_owner = _extract_queue.get()
        try:
            extract_and_store(user_text, assistant_text, p, speaker_name=speaker_name, is_owner=is_owner)
        finally:
            _extract_queue.task_done()


def store_in_background(
    user_text: str,
    assistant_text: str,
    personality: str | None = None,
    *,
    speaker_name: str | None = None,
    is_owner: bool = True,
) -> None:
    global _worker_started
    if not is_owner:
        return
    if len(user_text.split()) < _MIN_WORDS_FOR_EXTRACTION or not assistant_text.strip():
        return
    p = personality or config.get_personality_key()
    with _worker_lock:
        if not _worker_started:
            threading.Thread(target=_extract_worker, daemon=True, name="memory-extract").start()
            _worker_started = True
    try:
        _extract_queue.put_nowait((user_text, assistant_text, p, speaker_name, bool(is_owner)))
    except queue.Full:
        print("[memory] Extraction backlog full — skipping this exchange.")

def purge_memory_of_name(name: str, personality: str | None = None) -> int:
    """Remove any facts from memory and longterm_memory containing the name (case-insensitive).
    Returns the total number of facts removed.
    """
    return db.remove_facts_by_name(name, personality=personality)

