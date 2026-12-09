import sqlite3
import json
import re
import threading
import time
from typing import Optional
from core import config

_DB_PATH = config.USER_DATA_DIR / "state.db"
# Use thread-local storage for connections since sqlite connections can't be shared across threads.
_local = threading.local()
_init_lock = threading.Lock()
_initialized_path: str | None = None


def _get_conn():
    want = str(_DB_PATH)
    conn = getattr(_local, "conn", None)
    if conn is not None and getattr(_local, "db_path", None) != want:
        try:
            conn.close()
        except Exception:
            pass
        conn = None
        _local.conn = None
    if conn is None:
        conn = sqlite3.connect(want, timeout=15.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=15000")
        # With WAL (enabled persistently once in init_db), NORMAL stays consistent
        # after power loss and avoids an fsync on every commit.
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA temp_store=MEMORY")
        _local.conn = conn
        _local.db_path = want
    return conn


def close_thread_conn() -> None:
    """Close the calling thread's SQLite connection (if any)."""
    conn = getattr(_local, "conn", None)
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass
        _local.conn = None
        _local.db_path = None


def checkpoint(mode: str = "TRUNCATE") -> None:
    """Force a WAL checkpoint (e.g. during clean shutdown) to keep state.db-wal bounded."""
    if mode not in ("PASSIVE", "FULL", "RESTART", "TRUNCATE"):
        mode = "PASSIVE"
    try:
        conn = _get_conn()
        conn.execute(f"PRAGMA wal_checkpoint({mode})")
    except Exception as e:
        print(f"[db] WAL checkpoint ({mode}) skipped: {e}")


def _current_personality(personality: Optional[str] = None) -> str:
    if personality:
        return str(personality).strip().lower()
    return config.get_personality_key()


def init_db(force: bool = False):
    global _initialized_path
    want = str(_DB_PATH)
    if not force and _initialized_path == want:
        return
    with _init_lock:
        if not force and _initialized_path == want:
            return
        conn = _get_conn()
        # Set WAL mode once per database file (persistent in the SQLite header)
        # instead of acquiring an exclusive WAL header lock on every new thread.
        conn.execute("PRAGMA journal_mode=WAL")
        with conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    personality TEXT NOT NULL DEFAULT 'omega7',
                    role TEXT NOT NULL,
                    content TEXT NOT NULL
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS memory_facts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    personality TEXT NOT NULL DEFAULT 'omega7',
                    fact TEXT NOT NULL,
                    is_longterm BOOLEAN NOT NULL DEFAULT 0,
                    UNIQUE(personality, fact, is_longterm)
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS reminders (
                    id TEXT PRIMARY KEY,
                    message TEXT NOT NULL,
                    fire_at TEXT NOT NULL,
                    repeating BOOLEAN NOT NULL DEFAULT 0
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS kv_store (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS identities (
                    canonical_key TEXT PRIMARY KEY,
                    display_name TEXT NOT NULL,
                    role TEXT NOT NULL DEFAULT 'guest',
                    honorific TEXT NOT NULL DEFAULT '',
                    updated_at REAL NOT NULL DEFAULT 0
                )
            """)
        _check_schema_upgrades(conn)
        _run_migrations()
        _initialized_path = want


def _check_schema_upgrades(conn):
    """Upgrade existing SQLite tables to support per-personality scoping."""
    # 1. Check memory_facts
    cursor = conn.execute("PRAGMA table_info(memory_facts)")
    mem_cols = [row['name'] for row in cursor.fetchall()]
    if mem_cols and "personality" not in mem_cols:
        print("[db] Migrating memory_facts table to support per-personality scoping...")
        with conn:
            conn.execute("""
                CREATE TABLE memory_facts_new (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    personality TEXT NOT NULL DEFAULT 'omega7',
                    fact TEXT NOT NULL,
                    is_longterm BOOLEAN NOT NULL DEFAULT 0,
                    UNIQUE(personality, fact, is_longterm)
                )
            """)
            old_rows = conn.execute("SELECT id, fact, is_longterm FROM memory_facts").fetchall()
            for r in old_rows:
                fact_str = r['fact']
                is_lt = r['is_longterm']
                p = "jax" if "jax" in fact_str.lower() else "omega7"
                conn.execute(
                    "INSERT OR IGNORE INTO memory_facts_new (id, personality, fact, is_longterm) VALUES (?, ?, ?, ?)",
                    (r['id'], p, fact_str, is_lt)
                )
            conn.execute("DROP TABLE memory_facts")
            conn.execute("ALTER TABLE memory_facts_new RENAME TO memory_facts")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_mem_personality ON memory_facts(personality, is_longterm)")
        print("[db] memory_facts migration complete.")

    # 2. Check history
    cursor = conn.execute("PRAGMA table_info(history)")
    hist_cols = [row['name'] for row in cursor.fetchall()]
    if hist_cols and "personality" not in hist_cols:
        print("[db] Migrating history table to support per-personality scoping...")
        current_p = config.get_personality_key()
        with conn:
            conn.execute("""
                CREATE TABLE history_new (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    personality TEXT NOT NULL DEFAULT 'omega7',
                    role TEXT NOT NULL,
                    content TEXT NOT NULL
                )
            """)
            old_rows = conn.execute("SELECT id, role, content FROM history").fetchall()
            for r in old_rows:
                conn.execute(
                    "INSERT INTO history_new (id, personality, role, content) VALUES (?, ?, ?, ?)",
                    (r['id'], current_p, r['role'], r['content'])
                )
            conn.execute("DROP TABLE history")
            conn.execute("ALTER TABLE history_new RENAME TO history")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_hist_personality ON history(personality)")
        print("[db] history migration complete.")


def _run_migrations():
    """Migrate data from legacy JSON files into SQLite on first boot."""
    conn = _get_conn()
    
    # Check if we already migrated
    cursor = conn.execute("SELECT value FROM kv_store WHERE key = 'migrated_json'")
    row = cursor.fetchone()
    if row and row['value'] == 'true':
        return

    print("[db] Running initial JSON to SQLite migrations...")
    p = config.get_personality_key()

    # Migrate history
    history_path = config.USER_DATA_DIR / config.HISTORY_FILE
    if history_path.exists():
        try:
            with history_path.open() as f:
                history = json.load(f)
            with conn:
                for item in history:
                    conn.execute("INSERT INTO history (personality, role, content) VALUES (?, ?, ?)", 
                                 (p, item["role"], json.dumps(item["content"]) if isinstance(item["content"], (list, dict)) else item["content"]))
            print(f"[db] Migrated {len(history)} history turns.")
            history_path.rename(history_path.with_suffix(".json.bak"))
        except Exception as e:
            print(f"[db] Error migrating history: {e}")

    # Migrate short-term memory
    mem_path = config.data_path("memory.json")
    if mem_path.exists():
        try:
            with mem_path.open() as f:
                facts = json.load(f)
            with conn:
                for f in facts:
                    conn.execute("INSERT OR IGNORE INTO memory_facts (personality, fact, is_longterm) VALUES (?, ?, 0)", (p, str(f),))
            print(f"[db] Migrated {len(facts)} memory facts.")
            mem_path.rename(mem_path.with_suffix(".json.bak"))
        except Exception as e:
            print(f"[db] Error migrating memory: {e}")

    # Migrate long-term memory
    lt_mem_path = config.data_path("longterm_memory.json")
    if lt_mem_path.exists():
        try:
            with lt_mem_path.open() as f:
                lt_facts = json.load(f)
            with conn:
                for f in lt_facts:
                    conn.execute("INSERT OR IGNORE INTO memory_facts (personality, fact, is_longterm) VALUES (?, ?, 1)", (p, str(f),))
            print(f"[db] Migrated {len(lt_facts)} long-term memory facts.")
            lt_mem_path.rename(lt_mem_path.with_suffix(".json.bak"))
        except Exception as e:
            print(f"[db] Error migrating longterm memory: {e}")

    # Migrate reminders
    rem_path = config.data_path("reminders.json")
    if rem_path.exists():
        try:
            with rem_path.open() as f:
                rems = json.load(f)
            with conn:
                for r in rems:
                    conn.execute("INSERT OR REPLACE INTO reminders (id, message, fire_at, repeating) VALUES (?, ?, ?, ?)",
                                 (r["id"], r["message"], r["fire_at"], r.get("repeating", False)))
            print(f"[db] Migrated {len(rems)} reminders.")
            rem_path.rename(rem_path.with_suffix(".json.bak"))
        except Exception as e:
            print(f"[db] Error migrating reminders: {e}")

    # Mark migration done
    with conn:
        conn.execute("INSERT OR REPLACE INTO kv_store (key, value) VALUES ('migrated_json', 'true')")
    print("[db] Migrations finished.")


# ── History API ─────────────────────────────────────────────────────────────

EMPTY_TURN_NOTE = "(no spoken reply)"
HISTORY_TRIM_SLACK = 20


def append_history(role: str, content, personality: Optional[str] = None):
    conn = _get_conn()
    p = _current_personality(personality)
    if isinstance(content, (list, dict)):
        content = json.dumps(content)
    elif not str(content or "").strip():
        content = EMPTY_TURN_NOTE
    with conn:
        conn.execute("INSERT INTO history (personality, role, content) VALUES (?, ?, ?)", (p, role, content))
        
        # Enforce the history limit in chunks: trimming a turn or two on every append
        # would change the start of the conversation each time and defeat prompt
        # caching, so let it grow by HISTORY_TRIM_SLACK rows, then cut back to the limit.
        limit = int(config.HISTORY_LIMIT)
        count = conn.execute("SELECT COUNT(*) FROM history WHERE personality = ?", (p,)).fetchone()[0]
        if count > limit + HISTORY_TRIM_SLACK:
            conn.execute(
                "DELETE FROM history WHERE personality = ? AND id NOT IN (SELECT id FROM history WHERE personality = ? ORDER BY id DESC LIMIT ?)",
                (p, p, limit)
            )

def get_history(personality: Optional[str] = None) -> list[dict]:
    conn = _get_conn()
    p = _current_personality(personality)
    cursor = conn.execute("SELECT role, content FROM history WHERE personality = ? ORDER BY id ASC", (p,))
    res = []
    for row in cursor.fetchall():
        content_str = row['content']
        try:
            if content_str.startswith('[') or content_str.startswith('{'):
                content = json.loads(content_str)
            else:
                content = content_str
        except json.JSONDecodeError:
            content = content_str
        if isinstance(content, str) and not content.strip():
            # The Messages API rejects empty turns; an empty row would make every
            # later request fail. Keep the turn (roles must alternate) with a note.
            content = EMPTY_TURN_NOTE
        res.append({"role": row['role'], "content": content})
    return res

def clear_history(personality: Optional[str] = None):
    conn = _get_conn()
    p = _current_personality(personality)
    with conn:
        conn.execute("DELETE FROM history WHERE personality = ?", (p,))

# ── Memory API ──────────────────────────────────────────────────────────────

def get_memory_facts(longterm: bool, personality: Optional[str] = None) -> list[str]:
    conn = _get_conn()
    p = _current_personality(personality)
    cursor = conn.execute(
        "SELECT fact FROM memory_facts WHERE is_longterm = ? AND personality = ? ORDER BY id ASC",
        (1 if longterm else 0, p)
    )
    return [row['fact'] for row in cursor.fetchall()]

def add_memory_fact(fact: str, longterm: bool = False, personality: Optional[str] = None):
    conn = _get_conn()
    p = _current_personality(personality)
    with conn:
        conn.execute(
            "INSERT OR IGNORE INTO memory_facts (personality, fact, is_longterm) VALUES (?, ?, ?)",
            (p, fact, 1 if longterm else 0)
        )

def remove_memory_fact(fact: str, longterm: bool = False, personality: Optional[str] = None):
    conn = _get_conn()
    p = _current_personality(personality)
    with conn:
        conn.execute(
            "DELETE FROM memory_facts WHERE fact = ? AND is_longterm = ? AND personality = ?",
            (fact, 1 if longterm else 0, p)
        )
        
def enforce_memory_limit(limit: int, personality: Optional[str] = None):
    conn = _get_conn()
    p = _current_personality(personality)
    with conn:
        conn.execute(
            "DELETE FROM memory_facts WHERE is_longterm = 0 AND personality = ? AND id NOT IN (SELECT id FROM memory_facts WHERE is_longterm = 0 AND personality = ? ORDER BY id DESC LIMIT ?)",
            (p, p, int(limit))
        )

def update_memory_fact(old_fact: str, new_fact: str, longterm: bool = False, personality: Optional[str] = None):
    conn = _get_conn()
    p = _current_personality(personality)
    with conn:
        conn.execute(
            "UPDATE memory_facts SET fact = ? WHERE fact = ? AND is_longterm = ? AND personality = ?",
            (new_fact, old_fact, 1 if longterm else 0, p)
        )

def remove_history_by_speaker(name: str, personality: Optional[str] = None) -> int:
    """Remove conversation exchanges attributed to `[name]: ...` (user + paired assistant reply).

    Deletes each matched user turn along with any immediately following assistant
    row(s) of the same personality, preserving role alternation without touching
    unrelated personalities or pre-existing leading assistant rows.
    Returns the number of deleted rows.
    """
    clean = (name or "").strip()
    if not clean:
        return 0
    conn = _get_conn()
    prefix = f"[{clean.lower()}]:"
    with conn:
        if personality:
            personalities = [_current_personality(personality)]
        else:
            personalities = [
                r["personality"]
                for r in conn.execute("SELECT DISTINCT personality FROM history").fetchall()
            ]
        to_delete: list[int] = []
        for p in personalities:
            rows = conn.execute(
                "SELECT id, role, content FROM history WHERE personality = ? ORDER BY id ASC",
                (p,),
            ).fetchall()
            skip_following_assistant = False
            for r in rows:
                role = r["role"]
                content = (r["content"] or "").strip().lower()
                if role == "user" and content.startswith(prefix):
                    to_delete.append(r["id"])
                    skip_following_assistant = True
                elif role == "assistant" and skip_following_assistant:
                    to_delete.append(r["id"])
                else:
                    skip_following_assistant = False
        if not to_delete:
            return 0
        placeholders = ",".join("?" for _ in to_delete)
        cursor = conn.execute(f"DELETE FROM history WHERE id IN ({placeholders})", to_delete)
        return cursor.rowcount


def remove_facts_by_name(name: str, personality: Optional[str] = None) -> int:
    """Remove memory facts mentioning `name` using strict word-boundary matching.

    Avoids SQL `LIKE '%name%'` false hits (e.g. purging 'Al' deleting 'always').
    """
    import re
    clean = (name or "").strip()
    if not clean:
        return 0
    pattern = re.compile(rf"(?<!\w){re.escape(clean)}(?!\w)", re.IGNORECASE)
    conn = _get_conn()
    with conn:
        if personality:
            p = _current_personality(personality)
            rows = conn.execute("SELECT id, fact FROM memory_facts WHERE personality = ?", (p,)).fetchall()
        else:
            rows = conn.execute("SELECT id, fact FROM memory_facts").fetchall()
        ids = [r["id"] for r in rows if pattern.search(r["fact"] or "")]
        if not ids:
            return 0
        placeholders = ",".join("?" for _ in ids)
        cursor = conn.execute(f"DELETE FROM memory_facts WHERE id IN ({placeholders})", ids)
        return cursor.rowcount

# ── Reminders API ───────────────────────────────────────────────────────────

def add_reminder(rid: str, message: str, fire_at: str, repeating: bool = False):
    conn = _get_conn()
    with conn:
        conn.execute("INSERT INTO reminders (id, message, fire_at, repeating) VALUES (?, ?, ?, ?)",
                     (rid, message, fire_at, 1 if repeating else 0))

def get_all_reminders() -> list[dict]:
    conn = _get_conn()
    cursor = conn.execute("SELECT id, message, fire_at, repeating FROM reminders")
    return [{"id": r['id'], "message": r['message'], "fire_at": r['fire_at'], "repeating": bool(r['repeating'])} for r in cursor.fetchall()]

def get_due_reminders(now_iso: str) -> list[dict]:
    conn = _get_conn()
    with conn:
        cursor = conn.execute("DELETE FROM reminders WHERE fire_at <= ? RETURNING id, message, fire_at, repeating", (now_iso,))
        return [{"id": r['id'], "message": r['message'], "fire_at": r['fire_at'], "repeating": bool(r['repeating'])} for r in cursor.fetchall()]

def remove_reminder(rid: str) -> bool:
    conn = _get_conn()
    with conn:
        cursor = conn.execute("DELETE FROM reminders WHERE id = ?", (rid,))
        return cursor.rowcount > 0

def remove_repeating_reminders() -> int:
    conn = _get_conn()
    with conn:
        cursor = conn.execute("DELETE FROM reminders WHERE repeating = 1")
        return cursor.rowcount

# ── KV Store API ────────────────────────────────────────────────────────────

def kv_get(key: str, default=None):
    conn = _get_conn()
    cursor = conn.execute("SELECT value FROM kv_store WHERE key = ?", (key,))
    row = cursor.fetchone()
    if row:
        try:
            return json.loads(row['value'])
        except json.JSONDecodeError:
            return row['value']
    return default

def kv_set(key: str, value):
    conn = _get_conn()
    with conn:
        conn.execute("INSERT OR REPLACE INTO kv_store (key, value) VALUES (?, ?)", (key, json.dumps(value)))


# ── Identities Registry API ─────────────────────────────────────────────────

VALID_IDENTITY_ROLES = ("owner", "household", "guest")
_MAX_HONORIFIC_LEN = 40
_HONORIFIC_ALLOWED_RE = re.compile(r"[^A-Za-z0-9 .'\-]")


def _ensure_identities_table(conn) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS identities (
            canonical_key TEXT PRIMARY KEY,
            display_name TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT 'guest',
            honorific TEXT NOT NULL DEFAULT '',
            updated_at REAL NOT NULL DEFAULT 0
        )
    """)


def _clean_honorific(raw: Optional[str]) -> str:
    text = re.sub(r"\s+", " ", str(raw or "")).strip()
    text = _HONORIFIC_ALLOWED_RE.sub("", text).strip()
    return text[:_MAX_HONORIFIC_LEN].strip()


def upsert_identity(
    name: str,
    *,
    role: Optional[str] = None,
    honorific: Optional[str] = None,
) -> dict:
    """Create or update a biometric identity record (canonical name, role, honorific).

    Validates `name` via `config.canonical_identity_name` and enforces
    `role in ('owner', 'household', 'guest')`. Passing `role=None` or
    `honorific=None` preserves any existing value (defaulting new records to
    'owner' if `config.is_owner_name(name)` else 'guest', and empty honorific).
    """
    canonical = config.canonical_identity_name(name)
    if not canonical:
        raise ValueError(
            "Invalid identity name: letters, digits, spaces, hyphens and apostrophes only."
        )
    key = canonical.lower()
    conn = _get_conn()
    with conn:
        _ensure_identities_table(conn)
        existing = conn.execute(
            "SELECT display_name, role, honorific FROM identities WHERE canonical_key = ?",
            (key,),
        ).fetchone()

        if role is not None:
            norm_role = str(role).strip().lower()
            if norm_role not in VALID_IDENTITY_ROLES:
                raise ValueError(f"Invalid role '{role}'. Must be one of: {', '.join(VALID_IDENTITY_ROLES)}.")
            final_role = norm_role
        elif existing is not None:
            final_role = existing["role"]
        else:
            final_role = "owner" if config.is_owner_name(canonical) else "guest"

        if honorific is not None:
            final_honorific = _clean_honorific(honorific)
        elif existing is not None:
            final_honorific = existing["honorific"]
        else:
            final_honorific = ""

        now = time.time()
        conn.execute(
            """
            INSERT INTO identities (canonical_key, display_name, role, honorific, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(canonical_key) DO UPDATE SET
                display_name = excluded.display_name,
                role = excluded.role,
                honorific = excluded.honorific,
                updated_at = excluded.updated_at
            """,
            (key, canonical, final_role, final_honorific, now),
        )
    return {
        "canonical_key": key,
        "display_name": canonical,
        "role": final_role,
        "honorific": final_honorific,
        "updated_at": now,
    }


def get_identity(name: Optional[str]) -> Optional[dict]:
    """Look up a stored identity record by name (case-insensitive), or None."""
    key = (name or "").strip().lower()
    if not key:
        return None
    conn = _get_conn()
    try:
        row = conn.execute(
            "SELECT canonical_key, display_name, role, honorific, updated_at "
            "FROM identities WHERE canonical_key = ?",
            (key,),
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    if not row:
        return None
    return {
        "canonical_key": row["canonical_key"],
        "display_name": row["display_name"],
        "role": row["role"],
        "honorific": row["honorific"],
        "updated_at": float(row["updated_at"]),
    }


def list_identities() -> list[dict]:
    """Return all stored identity records ordered owner -> household -> guest, then A-Z."""
    conn = _get_conn()
    try:
        rows = conn.execute(
            """
            SELECT canonical_key, display_name, role, honorific, updated_at
            FROM identities
            ORDER BY
                CASE role WHEN 'owner' THEN 0 WHEN 'household' THEN 1 ELSE 2 END,
                LOWER(display_name) ASC
            """
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    return [
        {
            "canonical_key": r["canonical_key"],
            "display_name": r["display_name"],
            "role": r["role"],
            "honorific": r["honorific"],
            "updated_at": float(r["updated_at"]),
        }
        for r in rows
    ]


def delete_identity(name: Optional[str]) -> bool:
    """Delete an identity record by name (case-insensitive). Returns True if deleted."""
    key = (name or "").strip().lower()
    if not key:
        return False
    conn = _get_conn()
    try:
        with conn:
            cursor = conn.execute("DELETE FROM identities WHERE canonical_key = ?", (key,))
            return cursor.rowcount > 0
    except sqlite3.OperationalError:
        return False
