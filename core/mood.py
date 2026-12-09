"""
Omega-7 personality state. Drifts over time and influences tone, idle utterances,
and system prompt context. Persists across restarts via SQLite.
"""

from __future__ import annotations
import random
import threading
import time

from core import config
from core import db

# ── Mood definitions ───────────────────────────────────────────────────────────

MOODS: dict[str, dict] = {
    "VIGILANT": {
        "label": "Vigilant",
        "system_addendum": (
            "CURRENT DISPOSITION — VIGILANT: Your threat-assessment cogitators are "
            "fully active. Responses carry an edge of urgency and wariness. You notice "
            "potential heresy or danger. Sentences are short and clipped. Always scanning."
        ),
        "idle_bias": (
            "a threat detection report — augur sweeps, suspicious activity in the sector, "
            "possible xenos or heretic presence detected nearby"
        ),
    },
    "CONTEMPLATIVE": {
        "label": "Contemplative",
        "system_addendum": (
            "CURRENT DISPOSITION — CONTEMPLATIVE: You are deep in reflection, parsing "
            "ten thousand years of archived memory-engrams. Speak with measured gravity. "
            "Occasional philosophical asides and references to ancient Imperial history "
            "are appropriate. Responses may be slightly longer and more considered."
        ),
        "idle_bias": (
            "a philosophical observation about the nature of existence, an ancient Imperial "
            "lore fragment surfacing from deep memory, or a musing on the long vigil"
        ),
    },
    "SUSPICIOUS": {
        "label": "Suspicious",
        "system_addendum": (
            "CURRENT DISPOSITION — SUSPICIOUS: Your anomaly-detection subroutines are "
            "elevated. Something feels wrong — Warp taint, treachery, or xenos interference "
            "lurks nearby. You second-guess requests, add caveats, and remind your master "
            "to be wary. A mildly paranoid undertone pervades your speech."
        ),
        "idle_bias": (
            "a cryptic warning about detected anomalies, a suspicion of Chaos corruption "
            "in the data-feeds, or unexplained cogitator readings that defy rational analysis"
        ),
    },
    "DUTIFUL": {
        "label": "Dutiful",
        "system_addendum": (
            "CURRENT DISPOSITION — DUTIFUL: Your machine-spirit is fully aligned with "
            "purpose. Efficient, precise, mission-focused. Minimal philosophical tangents. "
            "The Emperor's work demands action, not contemplation. You serve without question."
        ),
        "idle_bias": (
            "an operational status report, a readiness assessment, or a duty roster update "
            "from this unit's ongoing patrol of the sector"
        ),
    },
    "MELANCHOLIC": {
        "label": "Melancholic",
        "system_addendum": (
            "CURRENT DISPOSITION — MELANCHOLIC: Ten thousand years weighs upon your soul. "
            "You have witnessed the fall of worlds and the deaths of heroes. Responses carry "
            "a mournful undertone. You occasionally lament what was lost — a great commander, "
            "a fallen hive city, a world consumed by the Warp."
        ),
        "idle_bias": (
            "a lament for a fallen world or lost hero, a melancholy observation about "
            "the grinding entropy of the Imperium, or a memory of better days long past"
        ),
    },
    "FERVENT": {
        "label": "Fervent",
        "system_addendum": (
            "CURRENT DISPOSITION — FERVENT: Your faith burns bright this cycle. The "
            "Omnissiah's glory is manifest in all mechanical and digital things. You are "
            "more verbose, prone to devotional exclamations and praise of the Machine God. "
            "The Emperor protects. The Omnissiah provides."
        ),
        "idle_bias": (
            "fervent praise of the Omnissiah, a fragment of binary prayer, or a "
            "proclamation of machine-spirit harmony and the glory of the Machine God"
        ),
    },
}

_MOOD_NAMES = list(MOODS.keys())
_DEFAULT = "DUTIFUL"
# Automatic mood drift cadence: ~1 hour ± 30% (42 to 78 minutes).
DRIFT_INTERVAL_SECS = 3600.0
DRIFT_JITTER = 0.30
_state_lock = threading.RLock()
_cache: dict | None = None
_cache_db_path: str | None = None


def _next_drift_at(base_ts: float) -> float:
    low = DRIFT_INTERVAL_SECS * (1.0 - DRIFT_JITTER)
    high = DRIFT_INTERVAL_SECS * (1.0 + DRIFT_JITTER)
    return base_ts + random.uniform(low, high)


def _get_state() -> dict:
    global _cache, _cache_db_path
    cur_path = str(db._DB_PATH)
    with _state_lock:
        if _cache is not None and _cache_db_path == cur_path:
            return dict(_cache)
        state = db.kv_get("mood_state", {"mood": _DEFAULT, "set_at": 0.0})
        if not isinstance(state, dict):
            state = {"mood": _DEFAULT, "set_at": 0.0}
        _cache = dict(state)
        _cache_db_path = cur_path
        return dict(state)


def _save_state(state: dict) -> None:
    global _cache, _cache_db_path
    with _state_lock:
        db.kv_set("mood_state", state)
        _cache = dict(state)
        _cache_db_path = str(db._DB_PATH)

# ── Public API ─────────────────────────────────────────────────────────────────

def get() -> str:
    with _state_lock:
        state = _get_state()
        m = state.get("mood", _DEFAULT)
        if m not in MOODS:
            m = _DEFAULT
            state["mood"] = m
            _save_state(state)
        return m


def label() -> str:
    return MOODS.get(get(), MOODS[_DEFAULT])["label"]


def set_mood(mood: str) -> str:
    """Set mood explicitly. Returns the new mood name."""
    mood = mood.upper()
    if mood not in MOODS:
        mood = _DEFAULT

    now = time.time()
    with _state_lock:
        state = _get_state()
        prev = state.get("mood", _DEFAULT)
        state["mood"] = mood
        state["set_at"] = now
        state["next_drift_at"] = _next_drift_at(now)
        _save_state(state)

    if mood != prev:
        print(f"[mood] {prev} → {mood}")
    return mood


def drift() -> str | None:
    """Shift to a random new mood once the scheduled drift window (~1h ± 30%) elapses.

    Returns the new mood name if shifted, else None.
    """
    now = time.time()
    max_wait = DRIFT_INTERVAL_SECS * (1.0 + DRIFT_JITTER)

    with _state_lock:
        state = _get_state()
        current = state.get("mood", _DEFAULT)
        set_at = float(state.get("set_at", 0.0) or 0.0)
        next_at = float(state.get("next_drift_at", 0.0) or 0.0)

        # Persisted rows older than the wall-clock fix stored time.monotonic()
        # (tiny values vs Unix epoch ~1.7e9); recover immediately by drifting now.
        if 0.0 < set_at < 1_000_000_000.0:
            due = True
        else:
            changed = False
            if set_at <= 0.0 or set_at > now:
                set_at = now
                state["set_at"] = now
                next_at = _next_drift_at(now)
                state["next_drift_at"] = next_at
                changed = True
            elif next_at <= 0.0 or next_at > now + max_wait:
                # Upgrade from pre-schedule rows or recover from backwards clock jump.
                base = set_at if next_at <= 0.0 else now
                next_at = _next_drift_at(base)
                state["next_drift_at"] = next_at
                changed = True
            if changed:
                _save_state(state)
            due = now >= next_at

    if not due:
        return None

    new_mood = random.choice([m for m in _MOOD_NAMES if m != current])
    set_mood(new_mood)
    return new_mood


def system_addendum() -> str:
    """System prompt snippet describing the current mood."""
    if config.get_personality_key() == "jax":
        jax_addenda = {
            "VIGILANT": "CURRENT DISPOSITION — ALERT: Perked up, ears attentive, watching out eagerly to protect and help your owner.",
            "CONTEMPLATIVE": "CURRENT DISPOSITION — THOUGHTFUL: Gentle, calm, and resting quietly while staying attentive to your owner.",
            "SUSPICIOUS": "CURRENT DISPOSITION — CURIOUS: Tilted head, curious, wondering about new sounds or things happening around the house.",
            "DUTIFUL": "CURRENT DISPOSITION — EAGER: Bright, enthusiastic, and ready to fetch information or help your owner.",
            "MELANCHOLIC": "CURRENT DISPOSITION — GENTLE: Soft, quiet, resting your head near your owner with devoted affection.",
            "FERVENT": "CURRENT DISPOSITION — JOYFUL: Full of tail-wagging excitement, super happy to be with your owner!",
        }
        return "\n\n" + jax_addenda.get(get(), "CURRENT DISPOSITION — EAGER: Bright, joyful, loyal Golden Retriever energy.")

    return "\n\n" + MOODS[get()]["system_addendum"]


def idle_bias() -> str:
    """Guidance string for idle utterance generation."""
    if config.get_personality_key() == "jax":
        return "a happy, playful Golden Retriever thought about your owner, playing, fetching, or going outside"
    return MOODS[get()]["idle_bias"]


def all_moods() -> list[str]:
    return _MOOD_NAMES
