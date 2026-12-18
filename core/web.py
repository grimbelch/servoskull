from __future__ import annotations
from core import web_campaign
import concurrent.futures
import http.server
import os
import threading
import json
import queue
import time
import sys
import collections
from pathlib import Path
from core import config

# Thread-safe commands queue and wake states (bounded so bursts can never grow unboundedly)
_COMMAND_QUEUE_MAXSIZE = 32
_command_queue: queue.Queue = queue.Queue(maxsize=_COMMAND_QUEUE_MAXSIZE)
_wake_requested = False
_cancel_event = None
_cancel_lock = threading.Lock()
_setup_complete_cb = None
_setup_complete_lock = threading.Lock()
_web_audio_executor: concurrent.futures.ThreadPoolExecutor | None = None
_web_audio_exec_lock = threading.Lock()
_WEB_AUDIO_MAX_PENDING = 4
_web_audio_slots = threading.BoundedSemaphore(_WEB_AUDIO_MAX_PENDING)
_AUDIO_HISTORY_MAX_CLIPS = 32
_AUDIO_HISTORY_MAX_BYTES = 8 * 1024 * 1024

# Thread-safe log buffers (Telemetry vs Vox Channel)
_log_buffer = collections.deque(maxlen=100)
_log_lock = threading.RLock()

_vox_buffer = collections.deque(maxlen=100)
_vox_lock = threading.RLock()
_vox_dirty = False
_vox_flusher_started = False
_vox_flush_stop = threading.Event()
_VOX_FLUSH_INTERVAL = 5.0
_active_server: ThreadingHTTPServer | None = None
_server_lock = threading.Lock()

_latest_audio_bytes: bytes | None = None
_latest_audio_id: int = 0
_audio_lock = threading.Lock()
_audio_history = collections.OrderedDict()
_audio_history_bytes = 0

# Scoped Biometrics panel state (Phase 3): single-slot staged diagnostic samples
# (bounded RAM on 2 GiB Pi 5, 5-min TTL with timer cleanup, single-consume),
# unified `_bio_busy_op` mutex across enroll/add_sample/purge, and main-loop
# enrollment & eye-code purge handoffs so HTTP threads never race audio or history.
_BIO_SAMPLE_TTL_SECS = 300.0
_BIO_ENROLL_TIMEOUT_SECS = 360.0
_bio_lock = threading.Lock()
_bio_staged: dict[str, dict] = {}
_bio_prune_timer: threading.Timer | None = None
_bio_busy_op: str | None = None
_bio_busy_started_at: float = 0.0
_bio_token_seq: int = 0
_bio_active_token: int | None = None
_bio_purge_handoff_until: float = 0.0
_bio_main_runner_active: bool = False
_bio_enroll_queue: queue.Queue = queue.Queue()
_bio_purge_request_cb = None
_bio_enroll_state: dict = {
    "running": False,
    "kind": None,
    "name": None,
    "started_at": 0.0,
    "last_message": "",
    "last_ok": None,
    "finished_at": 0.0,
}


def _bio_prune_expired_locked(now: float | None = None) -> None:
    t = time.time() if now is None else float(now)
    for k in list(_bio_staged.keys()):
        if t - float(_bio_staged[k].get("created_at", 0.0)) > _BIO_SAMPLE_TTL_SECS:
            _bio_staged.pop(k, None)


def _bio_schedule_prune_locked() -> None:
    global _bio_prune_timer
    if _bio_prune_timer is not None:
        try:
            _bio_prune_timer.cancel()
        except Exception:
            pass
    if not _bio_staged:
        _bio_prune_timer = None
        return

    def _prune_cb():
        with _bio_lock:
            _bio_prune_expired_locked()
            if _bio_staged:
                _bio_schedule_prune_locked()

    t = threading.Timer(_BIO_SAMPLE_TTL_SECS + 1.0, _prune_cb)
    t.daemon = True
    t.start()
    _bio_prune_timer = t


def _bio_check_timeout_locked(now: float | None = None) -> None:
    global _bio_busy_op, _bio_busy_started_at, _bio_active_token
    t = time.time() if now is None else float(now)
    if _bio_busy_op == "enroll" and _bio_busy_started_at > 0.0 and (t - _bio_busy_started_at) > _BIO_ENROLL_TIMEOUT_SECS:
        print("[web] Biometrics enrollment timed out after 6 min — releasing lock.")
        _bio_busy_op = None
        _bio_busy_started_at = 0.0
        _bio_active_token = None
        _bio_enroll_state.update({
            "running": False,
            "last_message": "Enrollment timed out after 6 minutes.",
            "last_ok": False,
            "finished_at": t,
        })


def _bio_try_claim_locked(op: str) -> tuple[int | None, str | None]:
    """Attempt to claim the single biometric mutating-op slot.

    Returns `(token, None)` on success or `(None, error_message)` if busy.
    """
    global _bio_busy_op, _bio_busy_started_at, _bio_token_seq, _bio_active_token
    _bio_check_timeout_locked()
    if _bio_busy_op is not None:
        return None, f"Another biometric operation ('{_bio_busy_op}') is currently in progress; wait for it to finish."
    _bio_token_seq += 1
    _bio_busy_op = op
    _bio_busy_started_at = time.time()
    _bio_active_token = _bio_token_seq
    return _bio_active_token, None


def _bio_release_locked(op: str | None = None, *, token: int | None = None) -> None:
    global _bio_busy_op, _bio_busy_started_at, _bio_active_token
    if token is not None and _bio_active_token != token:
        return
    if op is None or _bio_busy_op == op:
        _bio_busy_op = None
        _bio_busy_started_at = 0.0
        _bio_active_token = None


def has_active_confirm_code() -> bool:
    """True while a physical 4-digit eye confirmation code is currently armed."""
    with _auth_lock:
        return _confirm_code is not None and time.time() <= _confirm_code_expires


def clear_staged_biometrics() -> None:
    """Drop all staged test frames/audio immediately (e.g. after any purge)."""
    with _bio_lock:
        _bio_staged.clear()
        _bio_schedule_prune_locked()


def set_biometrics_runner_active(active: bool) -> None:
    """Called by core.main on startup so web enrollments run sequentially on the main loop."""
    global _bio_main_runner_active
    with _bio_lock:
        _bio_main_runner_active = bool(active)


def register_purge_request_cb(cb) -> None:
    """Register main-loop callback `cb(name) -> str` for eye-code-confirmed purges."""
    global _bio_purge_request_cb
    with _bio_lock:
        _bio_purge_request_cb = cb


def pop_biometrics_enroll_job() -> tuple[int, str, str] | None:
    """Pop the live queued `(token, kind, canonical_name)` enrollment job for the main loop.

    Drops any stale timed-out jobs and restarts the execution timeout clock once popped.
    """
    global _bio_busy_started_at
    with _bio_lock:
        _bio_check_timeout_locked()
        while True:
            try:
                tok, kind, name = _bio_enroll_queue.get_nowait()
            except queue.Empty:
                return None
            if _bio_busy_op == "enroll" and _bio_active_token == tok:
                _bio_busy_started_at = time.time()
                return (tok, kind, name)


def finish_biometrics_enroll_job(ok: bool, message: str, *, token: int | None = None) -> None:
    """Mark the active enrollment job complete and release its token-scoped mutex."""
    with _bio_lock:
        if token is not None and _bio_active_token != token:
            return
        _bio_enroll_state.update({
            "running": False,
            "last_message": str(message or ""),
            "last_ok": bool(ok),
            "finished_at": time.time(),
        })
        _bio_release_locked("enroll", token=token)


def is_biometrics_enrollment_running() -> bool:
    """True while a Web Remote guided face/voice enrollment is pending or active."""
    with _bio_lock:
        _bio_check_timeout_locked()
        return bool(_bio_enroll_state["running"])


def is_biometrics_busy() -> bool:
    """True while any mutating biometric operation (enroll, add_sample, purge) is running."""
    with _bio_lock:
        _bio_check_timeout_locked()
        return _bio_busy_op is not None


def run_under_bio_op(op: str, fn, *, wait_secs: float = 15.0):
    """Run `fn()` while holding the biometric mutex (never falls through unlocked)."""
    deadline = time.monotonic() + max(0.0, float(wait_secs))
    tok: int | None = None
    while True:
        with _bio_lock:
            tok, err = _bio_try_claim_locked(op)
            if err is None:
                _bio_staged.clear()
                _bio_schedule_prune_locked()
                break
        if time.monotonic() >= deadline:
            return "Biometric system is currently busy; please try again once the active operation finishes."
        if threading.current_thread() is threading.main_thread():
            try:
                from core import watchdog
                watchdog.beat()
            except Exception:
                pass
        time.sleep(0.1)
    try:
        return fn()
    finally:
        with _bio_lock:
            _bio_release_locked(op, token=tok)


def _bio_reset_for_tests() -> None:
    """Clear staged biometric test samples, locks, callbacks, and queue (tests only)."""
    global _bio_busy_op, _bio_busy_started_at, _bio_active_token, _bio_purge_handoff_until
    global _bio_main_runner_active, _bio_purge_request_cb
    with _bio_lock:
        _bio_staged.clear()
        _bio_schedule_prune_locked()
        _bio_busy_op = None
        _bio_busy_started_at = 0.0
        _bio_active_token = None
        _bio_purge_handoff_until = 0.0
        _bio_main_runner_active = False
        _bio_purge_request_cb = None
        while not _bio_enroll_queue.empty():
            try:
                _bio_enroll_queue.get_nowait()
            except queue.Empty:
                break
        _bio_enroll_state.update({
            "running": False,
            "kind": None,
            "name": None,
            "started_at": 0.0,
            "last_message": "",
            "last_ok": None,
            "finished_at": 0.0,
        })


# ── Web remote access control ─────────────────────────────────────────────────────
# Every page, API route and stream requires a login, except while the unit is still
# unconfigured (the first-run setup wizard).
#
# Logging in takes a 4-digit code that only exists while someone near the skull has
# asked for it ("show the web access code"): it is shown large on the eye, never
# spoken or logged, is fresh each time, expires after ACCESS_CODE_TTL seconds and is
# destroyed after ACCESS_CODE_MAX_TRIES wrong guesses. A successful login gives the
# browser its own random session key (HttpOnly cookie, valid a year), so the short
# code is only ever used to sign in. Scripts can send "Authorization: Bearer <key>".
_AUTH_COOKIE = "omega7_session"
# Branding assets served without a session, so a phone can install the
# terminal to its home screen from the login screen itself. None of them
# reveal anything about the unit beyond its name.
_PUBLIC_ASSETS = frozenset({
    "/manifest.webmanifest",
    "/favicon.svg",
    "/static/icon-180.png",
    "/static/icon-192.png",
    "/static/icon-512.png",
    "/static/icon-maskable-512.png",
})
# Routes permitted unauthenticated ONLY while the appliance is unconfigured (setup wizard).
_SETUP_GET_PATHS = frozenset({
    "/",
    "/api/app.js",
    "/api/state",
    "/api/wifi/status",
    "/api/wifi/scan",
    "/manifest.webmanifest",
    "/favicon.svg",
})
_SETUP_POST_PATHS = frozenset({
    "/api/setup/test_key",
    "/api/setup/save",
    "/api/wifi/connect",
    "/api/wifi/hotspot",
})
ACCESS_CODE_TTL = 600.0
ACCESS_CODE_MAX_TRIES = 5
_SESSION_MAX_AGE = 30 * 24 * 3600  # 30 days
_MAX_SESSIONS = 50
_auth_lock = threading.Lock()
_access_code: str | None = None
_access_code_expires = 0.0
_access_code_failures = 0
_confirm_code: str | None = None
_confirm_code_expires = 0.0
_confirm_code_failures = 0
CONFIRM_CODE_TTL = 60.0
CONFIRM_CODE_MAX_TRIES = 3
_sessions: dict[str, float] | None = None   # sha256(session key) -> created (epoch s)
_login_failures: collections.deque = collections.deque()
_login_failures_by_ip: dict[str, collections.deque] = {}
_LOGIN_FAILURE_WINDOW = 300.0
_LOGIN_FAILURE_LIMIT = 10
_LOGIN_GLOBAL_FAILURE_LIMIT = 40
_https_enabled = False


def issue_access_code() -> str:
    """Create a fresh 4-digit sign-in code (replacing any previous one) and return it."""
    global _access_code, _access_code_expires, _access_code_failures
    import secrets
    with _auth_lock:
        _access_code = f"{secrets.randbelow(10000):04d}"
        _access_code_expires = time.time() + ACCESS_CODE_TTL
        _access_code_failures = 0
    print("[web] Issued a web remote sign-in code (shown on the eye).")
    return _access_code


def _check_access_code(candidate: str) -> bool:
    """True if `candidate` is the live code. Wrong guesses count toward destroying it."""
    global _access_code, _access_code_failures
    import hmac
    digits = "".join(ch for ch in (candidate or "") if ch.isdigit())
    with _auth_lock:
        if _access_code is None or time.time() > _access_code_expires:
            _access_code = None
            return False
        if hmac.compare_digest(digits, _access_code):
            _access_code = None  # single use
            return True
        _access_code_failures += 1
        if _access_code_failures >= ACCESS_CODE_MAX_TRIES:
            _access_code = None
            print("[web] Too many wrong sign-in codes — code destroyed; ask the skull for a new one.")
        return False


def issue_confirm_code() -> str:
    """Create a fresh 4-digit physical-presence confirmation code shown on the eye.

    Separate from the web sign-in code so confirming a profile overwrite or purge
    never invalidates an active sign-in code.
    """
    global _confirm_code, _confirm_code_expires, _confirm_code_failures
    import secrets
    code = f"{secrets.randbelow(10000):04d}"
    with _auth_lock:
        _confirm_code = code
        _confirm_code_expires = time.time() + CONFIRM_CODE_TTL
        _confirm_code_failures = 0
    print("[web] Issued physical confirmation code (shown on the eye).")
    return code


_SINGLE_DIGITS = {
    "zero": 0, "oh": 0,
    "one": 1, "two": 2, "three": 3, "four": 4,
    "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
}
_TEENS = {
    "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14,
    "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19,
}
_TENS = {
    "twenty": 20, "thirty": 30, "forty": 40, "fourty": 40,
    "fifty": 50, "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90,
}


def _extract_code_digits(candidate: str) -> str:
    """Extract digit characters and spoken numbers (including tens/teens like
    'forty-seven twelve' -> '4712') from a Whisper transcript."""
    import re
    tokens = re.findall(r"[A-Za-z0-9]+", (candidate or "").lower())
    out: list[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok.isdigit():
            out.append(tok)
            i += 1
        elif tok in _TENS:
            val = _TENS[tok]
            if i + 1 < len(tokens) and tokens[i + 1] in _SINGLE_DIGITS and _SINGLE_DIGITS[tokens[i + 1]] > 0:
                val += _SINGLE_DIGITS[tokens[i + 1]]
                i += 2
            else:
                i += 1
            out.append(str(val))
        elif tok in _TEENS:
            out.append(str(_TEENS[tok]))
            i += 1
        elif tok in _SINGLE_DIGITS:
            out.append(str(_SINGLE_DIGITS[tok]))
            i += 1
        else:
            i += 1
    return "".join(out)


def confirm_code_remaining_tries() -> int:
    """Remaining attempts on the live physical confirmation code (0 if none or expired)."""
    with _auth_lock:
        if _confirm_code is None or time.time() > _confirm_code_expires:
            return 0
        return max(0, CONFIRM_CODE_MAX_TRIES - _confirm_code_failures)


def verify_confirm_code(candidate: str) -> bool:
    """True if `candidate` matches the live 4-digit confirmation code.

    Accepts exact 4-digit strings, spaced/worded dictations ('forty-seven twelve'),
    and exact repeated dictations ('4712 4712'), while rejecting brute-force digit
    spam (>8 non-repeating digits).
    """
    global _confirm_code, _confirm_code_failures
    import hmac
    digits = _extract_code_digits(candidate)
    with _auth_lock:
        if _confirm_code is None or time.time() > _confirm_code_expires:
            _confirm_code = None
            return False
        code = _confirm_code
        matched = False
        if len(digits) >= 4:
            # Allow exact repetitions of the same 4-digit group (e.g. "4712, 4712, 4712")
            if len(digits) % 4 == 0 and len(digits) <= 16:
                groups = [digits[j : j + 4] for j in range(0, len(digits), 4)]
                if all(hmac.compare_digest(g, groups[0]) for g in groups):
                    matched = hmac.compare_digest(groups[0], code)
            if not matched and len(digits) <= 8:
                matched = any(
                    hmac.compare_digest(digits[j : j + 4], code) for j in range(len(digits) - 3)
                )
        if matched:
            _confirm_code = None  # single use
            return True
        _confirm_code_failures += 1
        if _confirm_code_failures >= CONFIRM_CODE_MAX_TRIES:
            _confirm_code = None
        return False


def clear_confirm_code() -> None:
    global _confirm_code, _confirm_code_expires, _confirm_code_failures
    with _auth_lock:
        _confirm_code = None
        _confirm_code_expires = 0.0
        _confirm_code_failures = 0


def _session_hash(key: str) -> str:
    import hashlib
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def _load_sessions() -> dict[str, float]:
    global _sessions
    if _sessions is None:
        try:
            data = json.loads(config.data_path("web_sessions.json").read_text(encoding="utf-8"))
            _sessions = {k: float(v) for k, v in data.items()} if isinstance(data, dict) else {}
        except (OSError, ValueError):
            _sessions = {}
    return _sessions


def _new_session() -> str:
    """Create and persist a session; only its hash is stored on disk."""
    import secrets
    key = secrets.token_urlsafe(32)
    with _auth_lock:
        sessions = _load_sessions()
        now = time.time()
        for h in [h for h, t in sessions.items() if now - t > _SESSION_MAX_AGE]:
            del sessions[h]
        sessions[_session_hash(key)] = now
        for h, _ in sorted(sessions.items(), key=lambda kv: kv[1])[:-_MAX_SESSIONS]:
            del sessions[h]
        config.atomic_write(config.data_path("web_sessions.json"), json.dumps(sessions), mode=0o600)
    return key


def _bridge_token_valid(key: str) -> bool:
    """The Home Assistant panel's long-lived service credential.

    Browser sessions expire after _SESSION_MAX_AGE, but the HA bridge is a
    headless integration with nobody to re-enter an eye code. Its token lives in
    ha_bridge_credentials.json (0600); deleting that file revokes it.
    """
    import hmac
    try:
        data = json.loads(config.data_path("ha_bridge_credentials.json").read_text(encoding="utf-8"))
        token = data.get("token") if isinstance(data, dict) else None
    except (OSError, ValueError):
        return False
    if not isinstance(token, str) or len(token) < 32:
        return False
    return hmac.compare_digest(key.encode("utf-8"), token.encode("utf-8"))


def _session_valid(key: str) -> bool:
    if not key:
        return False
    with _auth_lock:
        created = _load_sessions().get(_session_hash(key))
    if created is not None and time.time() - created <= _SESSION_MAX_AGE:
        return True
    return _bridge_token_valid(key)


def _revoke_session(key: str) -> bool:
    """Remove a single session token from memory and web_sessions.json."""
    if not key:
        return False
    h = _session_hash(key)
    with _auth_lock:
        sessions = _load_sessions()
        if h not in sessions:
            return False
        del sessions[h]
        config.atomic_write(config.data_path("web_sessions.json"), json.dumps(sessions), mode=0o600)
        return True


def _revoke_all_sessions() -> int:
    """Revoke every active web session (panic logout / rotate)."""
    with _auth_lock:
        sessions = _load_sessions()
        count = len(sessions)
        sessions.clear()
        config.atomic_write(config.data_path("web_sessions.json"), json.dumps(sessions), mode=0o600)
        return count


def _login_locked_out(client_ip: str = "") -> bool:
    now = time.time()
    with _auth_lock:
        while _login_failures and now - _login_failures[0] > _LOGIN_FAILURE_WINDOW:
            _login_failures.popleft()
        if len(_login_failures) >= _LOGIN_GLOBAL_FAILURE_LIMIT:
            return True
        if client_ip:
            dq = _login_failures_by_ip.get(client_ip)
            if dq is not None:
                while dq and now - dq[0] > _LOGIN_FAILURE_WINDOW:
                    dq.popleft()
                if not dq:
                    _login_failures_by_ip.pop(client_ip, None)
                elif len(dq) >= _LOGIN_FAILURE_LIMIT:
                    return True
        return False


def _record_login_failure(client_ip: str = "") -> None:
    now = time.time()
    with _auth_lock:
        _login_failures.append(now)
        if client_ip:
            # Cap tracked IPs so a rotating-IP scan cannot grow memory unboundedly.
            if len(_login_failures_by_ip) >= 256 and client_ip not in _login_failures_by_ip:
                oldest = min(
                    _login_failures_by_ip.items(),
                    key=lambda kv: kv[1][-1] if kv[1] else 0.0,
                )[0]
                _login_failures_by_ip.pop(oldest, None)
            dq = _login_failures_by_ip.setdefault(client_ip, collections.deque())
            dq.append(now)


def _safe_next_path(location: str | None) -> str:
    """Allow only local relative paths (reject protocol-relative //, backslashes, any control char)."""
    loc = str(location or "/").strip()
    if (
        not loc.startswith("/")
        or loc.startswith("//")
        or "\\" in loc
        or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in loc)
    ):
        return "/"
    return loc


_LOGIN_PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="color-scheme" content="dark"><meta name="theme-color" content="#04120a">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-title" content="Omega-7">
<title>Omega-7 Access</title>
<link rel="manifest" href="/manifest.webmanifest">
<link rel="icon" href="/favicon.svg" type="image/svg+xml">
<link rel="apple-touch-icon" href="/static/icon-180.png">
<style>
:root{--acc:#46ff78;--ink:#dcffe6;--ink-3:#65b47e;--line:rgba(70,255,120,.22)}
*{box-sizing:border-box;margin:0}
body{min-height:100svh;display:grid;place-items:center;padding:24px;
background:radial-gradient(900px 560px at 50% -10%,rgba(70,255,120,.07),transparent 70%),#020a05;
color:var(--ink);font-family:'Share Tech Mono',ui-monospace,'Courier New',monospace}
.crt{position:fixed;inset:0;pointer-events:none;z-index:2;
background:repeating-linear-gradient(180deg,rgba(0,0,0,0) 0 2px,rgba(0,0,0,.22) 2px 4px)}
form{position:relative;z-index:3;width:min(380px,100%);display:flex;flex-direction:column;gap:14px;
padding:28px;border:1px solid var(--line);border-radius:12px;
background:linear-gradient(180deg,#0a1d10,#061308);box-shadow:0 30px 70px -40px #000}
.sigil{width:46px;height:46px;fill:var(--acc);filter:drop-shadow(0 0 10px rgba(70,255,120,.45));
animation:spin 24s linear infinite}
@keyframes spin{to{transform:rotate(360deg)}}
@media(prefers-reduced-motion:reduce){.sigil{animation:none}}
h1{font-size:15px;letter-spacing:.18em;text-transform:uppercase}
.sub{font-size:10.5px;letter-spacing:.2em;text-transform:uppercase;color:var(--ink-3)}
input{width:100%;background:rgba(0,0,0,.6);color:var(--ink);border:1px solid var(--line);
border-radius:6px;padding:14px;font:600 24px/1 'Share Tech Mono',monospace;letter-spacing:.5em;
text-align:center;text-indent:.5em}
input:focus{outline:none;border-color:var(--acc);box-shadow:0 0 0 3px rgba(70,255,120,.16)}
button{background:var(--acc);color:#021007;border:0;border-radius:6px;padding:13px 16px;
font:700 12px/1 'Share Tech Mono',monospace;letter-spacing:.16em;text-transform:uppercase;cursor:pointer}
button:hover{background:#6bffa0}
button:focus-visible{outline:2px solid var(--acc);outline-offset:3px}
.err{color:#ff5f4a;font-size:12px;line-height:1.5}
.hint{color:var(--ink-3);font-size:11.5px;line-height:1.6}
</style></head><body>
<div class="crt" aria-hidden="true"></div>
<form method="post" action="/login">
<div style="display:flex;align-items:center;gap:14px">
<svg class="sigil" viewBox="0 0 100 100" aria-hidden="true">
<path d="M50 20c-16.5 0-30 13.5-30 30s13.5 30 30 30 30-13.5 30-30-13.5-30-30-30zm0 10c11 0 20 9 20 20s-9 20-20 20-20-9-20-20 9-20 20-20z"/>
<path d="M50 0l6 14h-12zM50 100l6-14h-12zM0 50l14-6v12zM100 50l-14-6v12zM15 15l10 10-8 8zM85 85l-10-10 8-8zM15 85l10-10-8-8zM85 15l-10 10 8 8z"/>
</svg>
<div><h1>Omega-7</h1><div class="sub">Access rite</div></div>
</div>
__MESSAGE__
<label for="code" class="sub">Four-digit access code</label>
<input id="code" name="code" placeholder="0000" inputmode="numeric" pattern="[0-9]*" maxlength="4"
 autocomplete="one-time-code" autofocus aria-describedby="code-hint">
<input type="hidden" name="next" value="__NEXT__">
<button type="submit">Authenticate</button>
<p class="hint" id="code-hint">Ask the skull: &ldquo;show the web access code&rdquo;. The code lasts 10 minutes.</p>
</form></body></html>"""


def publish_web_audio(wav_bytes: bytes) -> None:
    global _latest_audio_bytes, _latest_audio_id, _audio_history_bytes
    if not wav_bytes:
        return
    with _audio_lock:
        _latest_audio_bytes = wav_bytes
        _latest_audio_id = max(_latest_audio_id + 1, int(time.time() * 1000))
        _audio_history[_latest_audio_id] = wav_bytes
        _audio_history_bytes += len(wav_bytes)
        while len(_audio_history) > _AUDIO_HISTORY_MAX_CLIPS or (_audio_history_bytes > _AUDIO_HISTORY_MAX_BYTES and len(_audio_history) > 1):
            _, old = _audio_history.popitem(last=False)
            _audio_history_bytes -= len(old)


def get_latest_web_audio() -> tuple[bytes | None, int]:
    with _audio_lock:
        return _latest_audio_bytes, _latest_audio_id


def get_web_audio_ids():
    with _audio_lock:
        return list(_audio_history)


def get_web_audio_clip(clip_id):
    with _audio_lock:
        return _audio_history.get(clip_id)


def flush_vox_logs() -> None:
    """Persist dirty vox log entries to SQLite (safe to call from background flusher or shutdown)."""
    global _vox_dirty
    with _vox_lock:
        if not _vox_dirty:
            return
        snapshot = list(_vox_buffer)
        _vox_dirty = False
    try:
        from core import db
        db.kv_set("telemetry_vox", snapshot)
    except Exception:
        with _vox_lock:
            _vox_dirty = True


def _vox_flush_loop() -> None:
    while not _vox_flush_stop.wait(timeout=_VOX_FLUSH_INTERVAL):
        flush_vox_logs()
    flush_vox_logs()


def _ensure_vox_flusher_locked() -> None:
    global _vox_flusher_started
    if _vox_flusher_started:
        return
    _vox_flusher_started = True
    _vox_flush_stop.clear()
    threading.Thread(target=_vox_flush_loop, daemon=True, name="web-vox-flush").start()


def log_vox(speaker: str, text: str, timestamp: str | None = None) -> None:
    global _vox_dirty
    if not text or not text.strip():
        return
    if not timestamp:
        timestamp = time.strftime("%H:%M:%S")
    entry = {
        "time": timestamp,
        "speaker": speaker.strip() if speaker else "User",
        "text": text.strip()
    }
    with _vox_lock:
        if _vox_buffer and _vox_buffer[-1]["text"] == entry["text"] and _vox_buffer[-1]["speaker"] == entry["speaker"]:
            return
        _vox_buffer.append(entry)
        _vox_dirty = True
        _ensure_vox_flusher_locked()


_vox_history_loaded = False


def clear_vox_logs() -> None:
    global _vox_history_loaded, _vox_dirty
    with _vox_lock:
        _vox_buffer.clear()
        _vox_history_loaded = True
        _vox_dirty = True
        _ensure_vox_flusher_locked()


def load_vox_history_from_brain() -> None:
    global _vox_history_loaded
    if _vox_history_loaded:
        return
    _vox_history_loaded = True
    try:
        from core import brain
        history = list(brain.get_history() or [])
        import re
        for item in history:
            if not isinstance(item, dict):
                continue
            role = item.get("role")
            content = item.get("content", "")
            if not content:
                continue
            if role == "user":
                m = re.match(r'^\[([^\]]+)\]:\s*(.+)$', content)
                if m:
                    spk = m.group(1)
                    txt = m.group(2)
                else:
                    spk = "User"
                    txt = content
                log_vox(spk, txt, timestamp="History")
            elif role == "assistant":
                log_vox(config.SKULL_NAME, content, timestamp="History")
    except Exception as e:
        print(f"[web] History load error: {e}")


def get_vox_logs() -> list[dict]:
    with _vox_lock:
        if not _vox_history_loaded:
            load_vox_history_from_brain()
        if not _vox_buffer:
            try:
                from core import db
                items = db.kv_get("telemetry_vox", [])
                if isinstance(items, list) and items:
                    return items
            except Exception:
                pass
        return list(_vox_buffer)


class WebLogRedirect:
    def __init__(self, original_stdout):
        self.original_stdout = original_stdout

    def write(self, s):
        try:
            self.original_stdout.write(s)
        except Exception:
            pass
        if s and s.strip():
            try:
                import re
                clean_s = re.sub(r'\x1b\[[0-9;]*[mK]', '', s.strip())
                now_str = time.strftime("%H:%M:%S")

                m_heard = re.match(r'^\[skull\]\s+Heard(?:\s*\(([^)]+)\))?:\s*(.+)$', clean_s)
                m_skull = re.match(r'^\[skull\]\s+([^:]+):\s*(.+)$', clean_s)

                if m_heard:
                    spk = m_heard.group(1) or "User"
                    txt = m_heard.group(2)
                    log_vox(spk, txt, timestamp=now_str)
                elif clean_s.startswith("[skull] Idle:"):
                    txt = clean_s[len("[skull] Idle:"):].strip()
                    log_vox(config.SKULL_NAME, txt, timestamp=now_str)
                elif clean_s.startswith("[skull] Daily Briefing:"):
                    txt = clean_s[len("[skull] Daily Briefing:"):].strip()
                    log_vox(config.SKULL_NAME, txt, timestamp=now_str)
                elif m_skull and m_skull.group(1).strip() in (config.SKULL_NAME, "Omega-7", "Servo-Skull"):
                    spk = m_skull.group(1).strip()
                    txt = m_skull.group(2)
                    log_vox(spk, txt, timestamp=now_str)
                else:
                    with _log_lock:
                        _log_buffer.append(f"[{now_str}] {clean_s}")
            except Exception:
                pass
        return len(s) if s else 0

    def flush(self):
        self.original_stdout.flush()


# Redirect stdout to capture logs
sys.stdout = WebLogRedirect(sys.stdout)


def get_logs() -> list[str]:
    with _log_lock:
        res = list(_log_buffer)
        if not res:
            try:
                from core import db
                items = db.kv_get("telemetry_logs", [])
                if isinstance(items, list) and items:
                    return items
            except Exception:
                pass
        return res


def register_cancel_event(evt) -> None:
    global _cancel_event
    with _cancel_lock:
        _cancel_event = evt


def trigger_cancel() -> None:
    global _cancel_event
    with _cancel_lock:
        if _cancel_event is not None:
            _cancel_event.set()


def register_setup_complete_cb(cb) -> None:
    """Register a hook invoked when the setup wizard saves configuration."""
    global _setup_complete_cb
    with _setup_complete_lock:
        _setup_complete_cb = cb


def _notify_setup_complete() -> None:
    """Stop the setup announcement repeater regardless of how core.main was launched
    (`python -m core.main` loads it as `__main__`, whereas imports load `core.main`)."""
    with _setup_complete_lock:
        cb = _setup_complete_cb
    if cb is not None:
        try:
            cb()
            return
        except Exception as e:
            print(f"[web] setup-complete callback error: {e}")
    for mod_name in ("core.main", "__main__"):
        mod = sys.modules.get(mod_name)
        fn = getattr(mod, "stop_setup_repeater", None) if mod is not None else None
        if callable(fn):
            try:
                fn()
                return
            except Exception as e:
                print(f"[web] stop_setup_repeater ({mod_name}) error: {e}")


def _get_web_audio_executor() -> concurrent.futures.ThreadPoolExecutor:
    global _web_audio_executor
    with _web_audio_exec_lock:
        if _web_audio_executor is None:
            _web_audio_executor = concurrent.futures.ThreadPoolExecutor(
                max_workers=2, thread_name_prefix="web_audio",
            )
        return _web_audio_executor


def queue_command(text: str, speaker_name: str | None = None, *, authenticated: bool = True) -> None:
    item = (text, speaker_name, bool(authenticated))
    try:
        _command_queue.put_nowait(item)
    except queue.Full:
        # Drop oldest pending command so HTTP handlers never block and queue stays bounded.
        try:
            _command_queue.get_nowait()
        except queue.Empty:
            pass
        try:
            _command_queue.put_nowait(item)
        except queue.Full:
            print("[web] Command queue full — dropping command.")
            return
    trigger_cancel()

def get_queued_command() -> tuple[str, str | None, bool] | None:
    try:
        return _command_queue.get_nowait()
    except queue.Empty:
        return None

def request_wake() -> None:
    global _wake_requested
    _wake_requested = True
    trigger_cancel()

def pop_wake_request() -> bool:
    global _wake_requested
    if _wake_requested:
        _wake_requested = False
        return True
    return False


_psutil_lock = threading.Lock()


def get_ram_usage() -> str:
    try:
        with _psutil_lock:
            import psutil
            mem = psutil.virtual_memory()
            return f"{mem.percent:.1f}%"
    except Exception:
        return "42.5%"


def get_ram_total() -> str:
    try:
        with _psutil_lock:
            import psutil
            mem = psutil.virtual_memory()
            total_gb = mem.total / (1024**3)
            val = f"{total_gb:.1f}"
            if val.endswith('.0'):
                val = val[:-2]
            return f"{val} GB"
    except Exception:
        return "2 GB"


def get_storage_usage() -> str:
    try:
        with _psutil_lock:
            import psutil
            disk = psutil.disk_usage('/')
            return f"{disk.percent:.1f}%"
    except Exception:
        try:
            import os
            st = os.statvfs('/')
            total = st.f_blocks * st.f_frsize
            free = st.f_bavail * st.f_frsize
            used = total - free
            percent = (used / total) * 100
            return f"{percent:.1f}%"
        except Exception:
            return "61.2%"


def get_storage_total() -> str:
    try:
        with _psutil_lock:
            import psutil
            disk = psutil.disk_usage('/')
            total_gb = disk.total / (1024**3)
            val = f"{total_gb:.1f}"
            if val.endswith('.0'):
                val = val[:-2]
            return f"{val} GB"
    except Exception:
        try:
            import os
            st = os.statvfs('/')
            total = st.f_blocks * st.f_frsize
            val = f"{total / (1024**3):.1f}"
            if val.endswith('.0'):
                val = val[:-2]
            return f"{val} GB"
        except Exception:
            return "64 GB"


def get_cpu_usage() -> str:
    try:
        with _psutil_lock:
            import psutil
            pct = psutil.cpu_percent(interval=None)
            if pct > 0.0:
                return f"{pct:.1f}%"
    except Exception:
        pass

    try:
        import os
        load = os.getloadavg()[0]
        cores = os.cpu_count() or 1
        pct = min(100.0, max(0.0, (load / cores) * 100.0))
        return f"{pct:.1f}%"
    except Exception:
        return "5.0%"


def get_fabricator_status() -> dict:
    try:
        from core import bambu_ctrl
        status = bambu_ctrl.get_status_report()
        if status is None:
            monitor = bambu_ctrl.get_monitor()
            if monitor and monitor.is_configured():
                return {"text": "OFFLINE", "percent": 0.0}
            return {"text": "UNCONFIGURED", "percent": 0.0}
        
        state = status.get("gcode_state", "UNKNOWN").upper()
        percent = float(status.get("percent", 0))
        if state in ("RUNNING", "PREPARE") or percent > 0:
            return {"text": f"{percent:.0f}%", "percent": percent}
        return {"text": state, "percent": percent}
    except Exception:
        return {"text": "UNAVAILABLE", "percent": 0.0}

_TLS_HANDSHAKE_TIMEOUT = 15.0   # seconds a client gets to finish the TLS handshake
_CONNECTION_IDLE_TIMEOUT = 60.0  # seconds a connection may sit idle mid-request


_HTTP_MAX_WORKERS = 24
_MJPEG_SEM = threading.Semaphore(4)


class ThreadingHTTPServer(http.server.HTTPServer):
    """Bounded thread-pool HTTP server that does the TLS handshake on each
    connection's own worker thread. Wrapping the listening socket instead would
    run every handshake inside accept() on the single serving thread, so one
    client that connects and says nothing would freeze the whole remote; using a
    bounded pool caps worker threads and FDs under concurrent/stalled traffic."""
    allow_reuse_address = True
    daemon_threads = True
    ssl_context = None

    def __init__(
        self,
        server_address,
        RequestHandlerClass,
        bind_and_activate=True,
        max_workers: int = _HTTP_MAX_WORKERS,
    ):
        self._pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=max_workers, thread_name_prefix="web_http"
        )
        self._pool_closed = False
        super().__init__(server_address, RequestHandlerClass, bind_and_activate=bind_and_activate)

    def process_request_thread(self, request, client_address):
        try:
            self.finish_request(request, client_address)
        except Exception:
            self.handle_error(request, client_address)
        finally:
            self.shutdown_request(request)

    def process_request(self, request, client_address):
        if self._pool_closed:
            self.shutdown_request(request)
            return
        try:
            self._pool.submit(self.process_request_thread, request, client_address)
        except RuntimeError:
            self.shutdown_request(request)

    def server_close(self):
        self._pool_closed = True
        try:
            super().server_close()
        finally:
            self._pool.shutdown(wait=False, cancel_futures=True)

    def finish_request(self, request, client_address):
        if self.ssl_context is None:
            request.settimeout(_CONNECTION_IDLE_TIMEOUT)
            return super().finish_request(request, client_address)
        import ssl
        request.settimeout(_TLS_HANDSHAKE_TIMEOUT)
        try:
            tls = self.ssl_context.wrap_socket(request, server_side=True)
        except (ssl.SSLError, OSError):
            return  # failed or stalled handshake: drop just this connection
        try:
            tls.settimeout(_CONNECTION_IDLE_TIMEOUT)
            self.RequestHandlerClass(tls, client_address, self)
        finally:
            try:
                tls.close()
            except OSError:
                pass

_web_client_connected = False


def has_web_client_connected() -> bool:
    """Return True if any web client has connected to the Web Remote server."""
    return _web_client_connected


def test_api_key(provider: str, key: str) -> tuple[bool, str]:
    """Test an API key live with its respective provider."""
    if not key or not key.strip():
        return False, "API key cannot be empty."
    key = key.strip()
    provider = provider.lower().strip()

    try:
        if provider == "anthropic":
            import anthropic
            client = anthropic.Anthropic(api_key=key)
            msg = client.messages.create(
                model=config.CLAUDE_MODEL,
                max_tokens=10,
                messages=[{"role": "user", "content": "ping"}]
            )
            return True, f"Anthropic API key valid! Response: '{msg.content[0].text.strip()}'"
        elif provider == "elevenlabs":
            import requests
            r = requests.get("https://api.elevenlabs.io/v1/voices", headers={"xi-api-key": key}, timeout=8)
            if r.status_code == 200:
                voices = len(r.json().get("voices", []))
                return True, f"ElevenLabs API key valid! Access to {voices} voice profiles."
            else:
                return False, f"ElevenLabs API key invalid (HTTP {r.status_code})."
        elif provider == "openai":
            import requests
            r = requests.get("https://api.openai.com/v1/models", headers={"Authorization": f"Bearer {key}"}, timeout=8)
            if r.status_code == 200:
                return True, "OpenAI API key valid!"
            else:
                return False, f"OpenAI API key invalid (HTTP {r.status_code})."
        else:
            return False, f"Unknown API provider: '{provider}'."
    except Exception as e:
        return False, f"Verification failed: {e}"


class WebRequestHandler(http.server.BaseHTTPRequestHandler):
    _MAX_BODY_BYTES = 1_048_576

    def _read_body(self, max_bytes: int | None = None) -> str | None:
        limit = max_bytes or self._MAX_BODY_BYTES
        content_length = int(self.headers.get("Content-Length", 0))
        if content_length > limit:
            self.send_response(413)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"error": "body too large"}')
            return None
        if content_length <= 0:
            return "{}"
        return self.rfile.read(content_length).decode("utf-8")

    def log_message(self, format, *args):
        pass

    def end_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        # same-origin keeps same-origin form POSTs (e.g. /login) sending the real
        # Origin header instead of `Origin: null` while stripping cross-origin referers.
        self.send_header("Referrer-Policy", "same-origin")
        if _https_enabled:
            self.send_header("Strict-Transport-Security", "max-age=31536000")
        super().end_headers()

    def _presented_session_token(self) -> str:
        from http.cookies import SimpleCookie
        try:
            cookie = SimpleCookie(self.headers.get("Cookie", ""))
            if _AUTH_COOKIE in cookie and cookie[_AUTH_COOKIE].value:
                return cookie[_AUTH_COOKIE].value
        except Exception:
            pass
        auth = self.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            return auth[7:].strip()
        return ""

    # ── access control ────────────────────────────────────────────────────────
    def _is_authenticated(self) -> bool:
        return _session_valid(self._presented_session_token())

    def _is_setup_route(self, method: str, path: str) -> bool:
        if method == "GET":
            return path in _SETUP_GET_PATHS or path.startswith("/static/")
        if method == "POST":
            return path in _SETUP_POST_PATHS
        return False

    # Request bodies are capped before any handler reads them (handlers read
    # Content-Length bytes into memory): 10 MB for recorded audio, 1 MB otherwise.
    _BODY_LIMITS = {
        "/api/upload_audio": 10 * 1024 * 1024,
        "/api/biometrics/test_voice": 10 * 1024 * 1024,
    }
    _DEFAULT_BODY_LIMIT = 1024 * 1024

    def _body_size_ok(self, path: str) -> bool:
        raw = self.headers.get("Content-Length")
        if raw is None:
            return True  # no body; handlers treat a missing length as empty
        try:
            length = int(raw)
        except ValueError:
            length = -1
        limit = self._BODY_LIMITS.get(path, self._DEFAULT_BODY_LIMIT)
        if length < 0 or length > limit:
            self.close_connection = True
            self._send_json({"error": f"request body must be 0-{limit} bytes"}, 413 if length > limit else 400)
            return False
        return True

    def _is_cross_site(self) -> bool:
        """True for requests another website or sandboxed null origin caused the browser to send."""
        sec_fetch = self.headers.get("Sec-Fetch-Site", "").strip().lower()
        if sec_fetch == "cross-site":
            return True
        origin = self.headers.get("Origin")
        if origin is not None:
            o = origin.strip().lower()
            if o == "null" or not o:
                # Allow privacy-stripped `Origin: null` ONLY when browser fetch metadata
                # explicitly vouches `Sec-Fetch-Site: same-origin`; reject sandboxed/cross-site.
                return sec_fetch != "same-origin"
            from urllib.parse import urlparse
            return urlparse(origin).netloc.lower() != (self.headers.get("Host") or "").lower()
        return False

    def _make_session_cookie(self, token: str) -> str:
        cookie = f"{_AUTH_COOKIE}={token}; Path=/; Max-Age={_SESSION_MAX_AGE}; HttpOnly; SameSite=Lax"
        if _https_enabled:
            cookie += "; Secure"
        return cookie

    def _set_auth_cookie_and_redirect(self, location: str) -> None:
        cookie = self._make_session_cookie(_new_session())
        self.send_response(303)
        self.send_header("Set-Cookie", cookie)
        self.send_header("Location", _safe_next_path(location))
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _send_login_page(self, status: int = 200, message: str = "", next_path: str = "/") -> None:
        import html
        safe_next = _safe_next_path(next_path)
        body = (_LOGIN_PAGE.replace("__MESSAGE__", f'<p class="err">{html.escape(message)}</p>' if message else "")
                .replace("__NEXT__", html.escape(safe_next, quote=True))).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _attempt_login(self, code: str, next_path: str) -> None:
        client_ip = str((self.client_address or ("",))[0] or "")
        safe_next = _safe_next_path(next_path)
        if _login_locked_out(client_ip):
            self._send_login_page(429, "Too many attempts. Wait a few minutes.", safe_next)
            return
        if code and _check_access_code(code):
            print("[web] Web remote login succeeded.")
            self._set_auth_cookie_and_redirect(safe_next)
        else:
            _record_login_failure(client_ip)
            print("[web] Web remote login failed.")
            self._send_login_page(401, "Access denied.", safe_next)

    def _guard(self, method: str) -> bool:
        """Run access control. Returns True if the request was fully handled here."""
        from urllib.parse import urlsplit, parse_qs
        parts = urlsplit(self.path)
        path = parts.path.rstrip("/") or "/"
        query = parse_qs(parts.query)

        if method != "GET" and self._is_cross_site():
            self._send_json({"error": "cross-site request refused"}, 403)
            return True
        if method != "GET" and not self._body_size_ok(path):
            return True
        if path == "/logout":
            if method != "POST":
                self._send_json({"error": "POST required for logout"}, 405)
                return True
            tok = self._presented_session_token()
            if tok:
                _revoke_session(tok)
            cookie = f"{_AUTH_COOKIE}=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax"
            if _https_enabled:
                cookie += "; Secure"
            self.send_response(303)
            self.send_header("Set-Cookie", cookie)
            self.send_header("Location", "/login")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return True
        if path == "/login":
            if method == "POST":
                from urllib.parse import parse_qs as _pq
                length = max(0, min(int(self.headers.get("Content-Length", 0) or 0), 4096))
                form = _pq(self.rfile.read(length).decode("utf-8", "replace"))
                self._attempt_login(form.get("code", [""])[0], form.get("next", ["/"])[0])
            else:
                self._send_login_page(next_path=query.get("next", ["/"])[0])
            return True
        if method == "GET" and path in _PUBLIC_ASSETS:
            return False
        if not config.is_configured():
            if self._is_setup_route(method, path):
                return False
            self._send_json({"error": "appliance setup required"}, 403)
            return True
        if self._is_authenticated():
            return False
        if method == "GET" and not (path.startswith("/api/") or path.startswith("/static/")
                                    or path.startswith("/asset/") or "." in path.rsplit("/", 1)[-1]):
            from urllib.parse import quote
            self.send_response(303)
            self.send_header("Location", f"/login?next={quote(_safe_next_path(path))}")
            self.send_header("Content-Length", "0")
            self.end_headers()
        else:
            self._send_json({"error": "login required"}, 401)
        return True

    def _send_json(self, data: dict, status_code: int = 200, extra_headers: dict[str, str] | None = None) -> None:
        try:
            body = json.dumps(data, default=str).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            if extra_headers:
                for hk, hv in extra_headers.items():
                    self.send_header(hk, hv)
            self.end_headers()
            self.wfile.write(body)
        except Exception as e:
            print(f"[web] send_json error: {e}")

    def do_OPTIONS(self):
        # The remote is same-origin only: no CORS grants to other websites.
        self.send_response(204)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _handle_root(self) -> None:
        body = _load_html_client_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        self.send_header("Pragma", "no-cache")
        self.send_header("Expires", "0")
        self.end_headers()
        self.wfile.write(body)

    def _handle_module_viewer(self) -> None:
        self._send_page("module_viewer.html")

    def _handle_campaign_page(self) -> None:
        self._send_page("static/campaign.html")

    def _send_page(self, relative_path: str) -> None:
        """Serve one of the book-styled pages from core/."""
        import os
        try:
            target = os.path.join(os.path.dirname(__file__), *relative_path.split("/"))
            with open(target, "r", encoding="utf-8") as f:
                html_body = f.read()
            body = html_body.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
            self.send_header("Pragma", "no-cache")
            self.send_header("Expires", "0")
            self.end_headers()
            self.wfile.write(body)
        except Exception as e:
            print(f"[web] Error loading page {relative_path!r}: {e}")
            body = b"Internal server error"
            self.send_response(500)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    def _handle_static(self) -> None:
        """Serve a front-end asset from core/static.

        The 40K terminal client is embedded in this module as a string, but the
        book-styled campaign and module pages are large enough that keeping
        their CSS and JS as real files is worth a route of their own.
        """
        import os
        try:
            rel = self.path.split("?")[0][len("/static/"):]
            base = os.path.realpath(os.path.join(os.path.dirname(__file__), "static"))
            target = os.path.realpath(os.path.join(base, rel))
            if not target.startswith(base + os.sep) or not os.path.isfile(target):
                self.send_response(404)
                self.end_headers()
                return
            ext = target.rsplit(".", 1)[-1].lower() if "." in os.path.basename(target) else ""
            mime = {
                "css": "text/css; charset=utf-8",
                "js": "application/javascript; charset=utf-8",
                "svg": "image/svg+xml",
                "png": "image/png",
                "woff2": "font/woff2",
                "html": "text/html; charset=utf-8",
                "ico": "image/x-icon",
                "webmanifest": "application/manifest+json",
            }.get(ext)
            if mime is None:
                self.send_response(404)
                self.end_headers()
                return
            with open(target, "rb") as f:
                data = f.read()
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(data)
        except Exception as e:
            print(f"[web] Static asset error: {e}")
            self.send_response(500)
            self.end_headers()

    def _handle_rules_image(self) -> None:
        import os
        try:
            rel_path = self.path.split("?")[0][len("/rules_images/"):]
            rules_base = os.path.realpath(os.path.join(os.path.dirname(__file__), "..", "games", "wfrp", "rules"))
            img_path = os.path.realpath(os.path.join(rules_base, rel_path))
            if not img_path.startswith(rules_base + os.sep):
                self.send_response(403)
                self.end_headers()
                return
            ext = os.path.splitext(img_path)[1].lower()
            mime = {
                ".png": "image/png",
                ".jpg": "image/jpeg",
                ".jpeg": "image/jpeg",
                ".webp": "image/webp",
                ".gif": "image/gif",
            }.get(ext)
            if mime is None:
                self.send_response(404)
                self.end_headers()
                return
            if os.path.isfile(img_path):
                with open(img_path, "rb") as f:
                    body = f.read()
                self.send_response(200)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "public, max-age=86400")
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(404)
                self.end_headers()
        except Exception as e:
            print(f"[web] Rules image error: {e}")
            self.send_response(500)
            self.end_headers()

    def _handle_module_image(self) -> None:
        """Serve a module asset addressed by its repository-relative path.

        Asset paths are stored in the database relative to the repository root
        ("games/wfrp/rules/modules/<slug>/images/x.png") so that the database
        can be built on a workstation and served from the Pi. The canonical URL
        is therefore /asset/<that path>.

        The older /images/modules/<...> form is kept working for anything still
        linking to it; it was resolving against games/ and so pointed at
        games/images/modules/<...>, which has never existed.
        """
        import os
        try:
            rel_path = self.path.split("?")[0]
            repo_base = os.path.realpath(os.path.join(os.path.dirname(__file__), ".."))
            games_base = os.path.realpath(os.path.join(repo_base, "games"))

            if rel_path.startswith("/asset/"):
                base = repo_base
                rel_path = rel_path[len("/asset/"):]
            else:
                base = games_base
                rel_path = rel_path.lstrip("/")

            img_path = os.path.realpath(os.path.join(base, rel_path))
            # Only ever serve artwork out of the games tree, whichever form the
            # request took (realpath resolves symlinks before containment check).
            if not img_path.startswith(games_base + os.sep):
                self.send_response(403)
                self.end_headers()
                return
            ext = img_path.rsplit(".", 1)[-1].lower()
            mime = {
                "jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png",
                "webp": "image/webp", "gif": "image/gif", "svg": "image/svg+xml",
            }.get(ext)
            # Images only: never the campaign database, source code or other files.
            if mime is None:
                self.send_response(404)
                self.end_headers()
                return
            if os.path.isfile(img_path):
                with open(img_path, "rb") as f:
                    data = f.read()
                self.send_response(200)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "public, max-age=86400")
                if ext == "svg":
                    # SVG can carry script; sandbox it if opened directly.
                    self.send_header("Content-Security-Policy", "sandbox")
                self.end_headers()
                self.wfile.write(data)
            else:
                self.send_response(404)
                self.end_headers()
        except Exception as e:
            print(f"[web] Module image error: {e}")
            self.send_response(500)
            self.end_headers()

    _FAVICON = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100">'
        '<rect width="100" height="100" rx="18" fill="#04120a"/>'
        '<g fill="#46ff78">'
        '<path d="M50 24c-14.4 0-26 11.6-26 26s11.6 26 26 26 26-11.6 26-26-11.6-26-26-26zm0 9'
        'c9.4 0 17 7.6 17 17s-7.6 17-17 17-17-7.6-17-17 7.6-17 17-17z"/>'
        '<path d="M50 6l5 13H45zM50 94l5-13H45zM6 50l13-5v10zM94 50l-13-5v10z'
        'M19 19l9 9-7 7zM81 81l-9-9 7-7zM19 81l9-9-7-7zM81 19l-9 9 7 7z"/>'
        '<circle cx="50" cy="50" r="8"/>'
        '</g></svg>'
    )

    def _send_asset(self, body: bytes, content_type: str, max_age: int = 86400) -> None:
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", f"public, max-age={max_age}")
        self.end_headers()
        self.wfile.write(body)

    def _handle_favicon(self) -> None:
        self._send_asset(self._FAVICON.encode("utf-8"), "image/svg+xml")

    def _handle_manifest(self) -> None:
        """The web-app manifest, so the terminal installs to a phone home screen."""
        name = str(config.SKULL_NAME or "Omega-7")
        manifest = {
            "name": f"{name} Cogitator Terminal",
            "short_name": name,
            "description": f"Remote terminal for the {name} servo-skull.",
            "start_url": "/",
            "scope": "/",
            "display": "standalone",
            "background_color": "#020a05",
            "theme_color": "#04120a",
            "icons": [
                {"src": "/static/icon-192.png", "sizes": "192x192", "type": "image/png"},
                {"src": "/static/icon-512.png", "sizes": "512x512", "type": "image/png"},
                {"src": "/static/icon-maskable-512.png", "sizes": "512x512",
                 "type": "image/png", "purpose": "maskable"},
            ],
        }
        self._send_asset(json.dumps(manifest).encode("utf-8"), "application/manifest+json", 3600)

    def _handle_camera_capture(self) -> None:
        """Take a fresh frame through the optic and return it as a JPEG.

        A POST because it works the hardware: it wakes the sensor, waits for
        auto-exposure to settle and publishes the frame, so the ocular feed and
        anything else watching see the same picture.
        """
        try:
            from core import camera
            data, reason = camera.capture_still()
        except Exception as e:
            self._send_json({"status": "error", "message": str(e)}, 503)
            return
        if not data:
            self._send_json({"status": "error", "message": reason}, 503)
            return
        self.send_response(200)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        self.end_headers()
        self.wfile.write(data)

    def _handle_app_js(self) -> None:
        import os
        try:
            with open(os.path.join(os.path.dirname(__file__), "app.js"), "rb") as f:
                js_body = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "application/javascript; charset=utf-8")
            self.send_header("Content-Length", str(len(js_body)))
            self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
            self.end_headers()
            self.wfile.write(js_body)
        except Exception as e:
            print(f"Failed to serve app.js: {e}")
            self.send_response(404)
            self.end_headers()

    def _handle_api_state(self) -> None:
        if not config.is_configured():
            from core import wifi_provisioner
            self._send_json({
                "is_configured": False,
                "configured": False,
                "skull_name": config.SKULL_NAME,
                "wifi": wifi_provisioner.get_status(),
            })
            return
        from core import display, temperature, brain
        try:
            disp_state = display.get_state()
        except Exception:
            disp_state = {}

        try:
            t_val = temperature.read_temp_c()
            if t_val is not None:
                temp = f"{t_val:.1f}°C"
            else:
                temp = "42.0°C"
        except Exception:
            temp = "Unavailable"

        from core import quiet, mood, proximity
        master_name = str(config._OWNER_PROFILE.get("name") or "Unknown").upper()
        active_game = brain.get_current_game() if hasattr(brain, "get_current_game") else "None"
        if not active_game:
            active_game = "None"

        def get_proximity():
            # Read the live in-memory reading; it is no longer mirrored to SQLite.
            return {
                "enabled": config.PROXIMITY_ENABLED,
                "available": proximity.available(),
                "distance_cm": round(proximity.get_latest_distance_cm(), 1) if proximity.get_latest_distance_cm() is not None else None,
                "summary": proximity.get_distance_summary_short(),
            }

        state_data = {
            "skull_name": config.SKULL_NAME,
            "display": disp_state if isinstance(disp_state, dict) else {},
            "temperature": temp or "Unavailable",
            "power": temperature.power_status(),
            "cpu": get_cpu_usage(),
            "ram": get_ram_usage(),
            "ram_total": get_ram_total(),
            "storage": get_storage_usage(),
            "storage_total": get_storage_total(),
            "master": master_name,
            "silent_mode": "ACTIVE" if quiet.is_silent() else "INACTIVE",
            "mood": mood.label() if hasattr(mood, "label") else "DUTIFUL",
            "fabricator": get_fabricator_status(),
            "active_game": str(active_game),
            "screensavers": display.get_screensaver_names() if hasattr(display, "get_screensaver_names") else [],
            "logs": get_logs(),
            "vox_logs": get_vox_logs(),
            "camera_active": (lambda: getattr(sys.modules.get("core.camera"), "is_camera_active", lambda: False)())() if "core.camera" in sys.modules else (config.data_path("latest_frame.jpg").exists() and (time.time() - config.data_path("latest_frame.jpg").stat().st_mtime) < 60.0),
            "audio_id": get_latest_web_audio()[1],
            "audio_ids": get_web_audio_ids(),
            "proximity": get_proximity(),
            "wifi": (lambda: getattr(sys.modules.get("core.wifi_provisioner"), "get_status", lambda: {})())() if "core.wifi_provisioner" in sys.modules else {},
            "is_configured": config.is_configured(),
        }
        self._send_json(state_data)

    def _handle_wifi_status(self) -> None:
        from core import wifi_provisioner
        self._send_json(wifi_provisioner.get_status())

    def _handle_wifi_scan(self) -> None:
        from core import wifi_provisioner
        networks = wifi_provisioner.scan_networks()
        self._send_json({"networks": networks})

    def _handle_custom_image(self) -> None:
        from core import display
        img_bytes = display.get_ocular_frame_bytes()
        if img_bytes:
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(img_bytes)))
            self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
            self.send_header("Pragma", "no-cache")
            self.send_header("Expires", "0")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(img_bytes)
        else:
            self.send_response(404)
            self.end_headers()

    def _handle_ocular_stream(self) -> None:
        from core import display
        if not _MJPEG_SEM.acquire(blocking=False):
            self.send_response(503)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"Too many active video streams")
            return
        try:
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
            self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
            self.send_header("Pragma", "no-cache")
            self.send_header("Expires", "0")
            self.end_headers()
            last_seq = -1
            last_sent_at = 0.0
            while not getattr(self.server, "_pool_closed", False) and not display._stop.is_set():
                seq, img_bytes = display.wait_for_ocular_frame(last_seq, timeout=1.0)
                now = time.monotonic()
                if img_bytes and (seq != last_seq or (now - last_sent_at) >= 1.0):
                    self.wfile.write(b"--frame\r\n")
                    self.wfile.write(b"Content-Type: image/jpeg\r\n")
                    self.wfile.write(f"Content-Length: {len(img_bytes)}\r\n\r\n".encode())
                    self.wfile.write(img_bytes)
                    self.wfile.write(b"\r\n")
                    last_sent_at = now
                last_seq = seq
        except Exception:
            pass
        finally:
            _MJPEG_SEM.release()

    def _handle_camera_stream(self) -> None:
        if not _MJPEG_SEM.acquire(blocking=False):
            self.send_response(503)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"Too many active video streams")
            return
        try:
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
            self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
            self.send_header("Pragma", "no-cache")
            self.send_header("Expires", "0")
            self.end_headers()
            from core import camera
            while not getattr(self.server, "_pool_closed", False):
                img_bytes = camera.get_camera_frame_bytes()
                if img_bytes:
                    self.wfile.write(b"--frame\r\n")
                    self.wfile.write(b"Content-Type: image/jpeg\r\n")
                    self.wfile.write(f"Content-Length: {len(img_bytes)}\r\n\r\n".encode())
                    self.wfile.write(img_bytes)
                    self.wfile.write(b"\r\n")
                time.sleep(0.04)
        except Exception:
            pass
        finally:
            _MJPEG_SEM.release()

    def _handle_game_status(self) -> None:
        """GET /api/game/status — current player or the idle Bard's Tale save status."""
        try:
            from games import console
            agent = console.current()
            if agent is None:
                from games.bardstale import agent
            self._send_json(agent.get_status())
        except Exception as e:
            self._send_json({"running": False, "error": str(e)})

    def _handle_game_start(self) -> None:
        """Start Bard's Tale by default, or Doom on an explicit game selection."""
        try:
            data = self._read_json() or {}
            from games import console
            name = data.get("game", "bardstale")
            if name == "doom":
                from games.doom import agent
                problem = console.start(agent, narrate=data.get("narrate", True) is True)
            elif name == "bardstale":
                from games.bardstale import agent
                # Reuse the running service's speech lock.
                _main = sys.modules.get("__main__")
                if not hasattr(_main, "_game_narrate"):
                    import core.main as _main
                problem = console.start(agent, _main._game_narrate, new_game=bool(data.get("new")))
            else:
                self._send_json({"ok": False, "error": "Unknown game"}, 400)
                return
            if problem:
                self._send_json({"ok": False, "error": problem}, 400)
                return
            self._send_json({"ok": True})
        except Exception as e:
            import traceback
            traceback.print_exc()
            self._send_json({"ok": False, "error": str(e)}, 500)

    def _handle_game_stop(self) -> None:
        """POST /api/game/stop — stop the active player."""
        try:
            from games import console
            console.stop()
            self._send_json({"ok": True})
        except Exception as e:
            self._send_json({"ok": False, "error": str(e)}, 500)

    def _read_json(self) -> dict:
        try:
            content_length = int(self.headers.get("Content-Length", 0))
            if content_length > 0:
                raw_body = self.rfile.read(content_length).decode("utf-8")
                return json.loads(raw_body) if raw_body.strip() else {}
        except Exception:
            pass
        return {}

    def _handle_memory_get(self) -> None:
        try:
            from core import memory, config
            p = None
            if "?" in self.path:
                import urllib.parse
                qs = urllib.parse.parse_qs(self.path.split("?", 1)[1])
                if "personality" in qs:
                    p = qs["personality"][0]
            active_p = p or config.get_personality_key()
            longterm = memory.load_longterm(personality=active_p)
            shortterm = memory.load(personality=active_p)
            self._send_json({"ok": True, "personality": active_p, "longterm": longterm, "shortterm": shortterm})
        except Exception as e:
            self._send_json({"ok": False, "error": str(e)}, 500)

    def _handle_memory_add(self) -> None:
        try:
            data = self._read_json() or {}
            fact = data.get("fact", "").strip()
            longterm = data.get("longterm", True)
            p = data.get("personality")
            if not fact:
                self._send_json({"ok": False, "error": "Fact is empty"}, 400)
                return
            from core import db, memory
            if longterm:
                msg = memory.remember(fact, personality=p)
            else:
                db.add_memory_fact(fact, longterm=False, personality=p)
                msg = f"Added auto-extracted fact: {fact}"
            self._send_json({"ok": True, "message": msg, "longterm": memory.load_longterm(personality=p), "shortterm": memory.load(personality=p)})
        except Exception as e:
            self._send_json({"ok": False, "error": str(e)}, 500)

    def _handle_memory_update(self) -> None:
        try:
            data = self._read_json() or {}
            old_fact = data.get("old_fact", "").strip()
            new_fact = data.get("new_fact", "").strip()
            longterm = data.get("longterm", True)
            p = data.get("personality")
            if not old_fact or not new_fact:
                self._send_json({"ok": False, "error": "Missing old_fact or new_fact"}, 400)
                return
            from core import db, memory
            db.update_memory_fact(old_fact, new_fact, longterm=bool(longterm), personality=p)
            self._send_json({"ok": True, "longterm": memory.load_longterm(personality=p), "shortterm": memory.load(personality=p)})
        except Exception as e:
            self._send_json({"ok": False, "error": str(e)}, 500)

    def _handle_memory_delete(self) -> None:
        try:
            data = self._read_json() or {}
            fact = data.get("fact", "").strip()
            longterm = data.get("longterm", True)
            p = data.get("personality")
            if not fact:
                self._send_json({"ok": False, "error": "Missing fact"}, 400)
                return
            from core import db, memory
            db.remove_memory_fact(fact, longterm=bool(longterm), personality=p)
            self._send_json({"ok": True, "longterm": memory.load_longterm(personality=p), "shortterm": memory.load(personality=p)})
        except Exception as e:
            self._send_json({"ok": False, "error": str(e)}, 500)

    # ── Biometrics Management API (Phase 3) ──────────────────────────────────

    def _handle_biometrics_get(self) -> None:
        try:
            from core import db, identity, proximity, speaker_id
            try:
                from core import face_rec
            except ImportError:
                face_rec = None

            face_stats = face_rec.profile_stats() if face_rec is not None else {}
            voice_stats = speaker_id.profile_stats()
            db_rows = {r["canonical_key"]: r for r in db.list_identities()}

            merged: dict[str, dict] = {}

            def _ensure(display_name: str) -> dict:
                key = display_name.strip().lower()
                if key not in merged:
                    row = db_rows.get(key)
                    is_primary = config.is_owner_name(display_name)
                    default_role = "owner" if is_primary else "guest"
                    default_hon = ""
                    if is_primary:
                        default_hon = str(
                            (config._OWNER_PROFILE or {}).get("honorific")
                            or (config._OWNER_PROFILE or {}).get("title")
                            or ""
                        ).strip()
                    merged[key] = {
                        "name": (row["display_name"] if row else display_name),
                        "canonical_key": key,
                        "role": (row["role"] if row else default_role),
                        "honorific": (row["honorific"] if row else default_hon),
                        "is_primary_owner": is_primary,
                        "face_samples": 0,
                        "face_templates": 0,
                        "voice_samples": 0,
                        "voice_templates": 0,
                    }
                return merged[key]

            for r in db_rows.values():
                _ensure(r["display_name"])
            for name, st in face_stats.items():
                rec = _ensure(name)
                rec["face_samples"] = int(st.get("samples", 0))
                rec["face_templates"] = int(st.get("templates", 0))
            for name, st in voice_stats.items():
                rec = _ensure(name)
                rec["voice_samples"] = int(st.get("samples", 0))
                rec["voice_templates"] = int(st.get("templates", 0))
            # Only add a placeholder owner row if no DB/enrolled profile already matches
            # the primary owner (avoids showing both full name and first name).
            owner = config.owner_name()
            if owner and not any(p["is_primary_owner"] for p in merged.values()):
                _ensure(owner.split()[0] or owner)

            role_rank = {"owner": 0, "household": 1, "guest": 2}
            profiles = sorted(
                merged.values(),
                key=lambda p: (role_rank.get(p["role"], 9), p["canonical_key"]),
            )

            id_snap = identity.snapshot()
            latest_cm = proximity.get_latest_distance_cm() if proximity.available() else None
            id_snap["tof_available"] = bool(proximity.available())
            id_snap["tof_latest_cm"] = round(float(latest_cm), 1) if latest_cm is not None else None

            with _bio_lock:
                _bio_check_timeout_locked()
                _bio_prune_expired_locked()
                enroll_snap = dict(_bio_enroll_state)
                busy_op = _bio_busy_op

            models = {
                "face_embedder": face_rec.active_embedder_name() if face_rec is not None else str(getattr(config, "FACE_EMBEDDER", "sface")),
                "face_threshold": float(getattr(config, "FACE_COSINE_THRESHOLD", 0.363)),
                "face_margin": float(getattr(config, "FACE_ID_MARGIN", 0.06)),
                "speaker_model": speaker_id.active_model_name(),
                "speaker_threshold": float(getattr(config, "SPEAKER_COSINE_THRESHOLD", 0.45)),
                "speaker_ambiguity_band": float(getattr(config, "SPEAKER_AMBIGUITY_BAND", 0.10)),
                "speaker_margin": float(getattr(config, "SPEAKER_ID_MARGIN", 0.06)),
            }

            self._send_json({
                "ok": True,
                "profiles": profiles,
                "identity": id_snap,
                "models": models,
                "enrollment": enroll_snap,
                "busy": busy_op is not None,
                "busy_op": busy_op,
            })
        except Exception as e:
            self._send_json({"ok": False, "error": str(e)}, 500)

    def _handle_biometrics_profile(self) -> None:
        try:
            data = self._read_json() or {}
            name = str(data.get("name") or "").strip()
            role = data.get("role")
            honorific = data.get("honorific")
            canonical = config.canonical_identity_name(name)
            if not canonical:
                self._send_json(
                    {"ok": False, "error": "Invalid identity name: letters, digits, spaces, hyphens and apostrophes only."},
                    400,
                )
                return
            if config.is_owner_name(canonical) and role is not None and str(role).strip().lower() != "owner":
                self._send_json(
                    {"ok": False, "error": "The primary owner's role must remain 'owner'."},
                    400,
                )
                return
            from core import db
            row = db.upsert_identity(canonical, role=role, honorific=honorific)
            self._send_json({"ok": True, "profile": row})
        except ValueError as e:
            self._send_json({"ok": False, "error": str(e)}, 400)
        except Exception as e:
            self._send_json({"ok": False, "error": str(e)}, 500)

    def _handle_biometrics_test_face(self) -> None:
        try:
            import base64
            import secrets
            from core import camera

            with _bio_lock:
                _bio_check_timeout_locked()
                if _bio_busy_op == "enroll":
                    self._send_json(
                        {"ok": False, "error": "Cannot run face test while an enrollment is in progress."},
                        409,
                    )
                    return

            frame, matches, face_found = camera.capture_and_identify_all()
            if frame is None:
                self._send_json(
                    {"ok": False, "error": "Camera is disabled or returned no frame."},
                    503,
                )
                return

            blank_frame = camera.is_frame_blank(frame)
            formatted = []
            for m in matches:
                formatted.append({
                    "name": m.name,
                    "accepted": bool(m.accepted),
                    "score": round(float(m.score), 4),
                    "runner_up_name": m.runner_up_name,
                    "runner_up_score": round(float(m.runner_up_score), 4) if m.runner_up_score is not None else None,
                    "margin": round(float(m.margin), 4) if m.margin is not None else None,
                    "det_score": round(float(m.det_score), 3),
                    "reason": m.reason,
                    "embedder": m.embedder,
                })

            sample_id = None
            if not blank_frame and face_found and len(matches) == 1:
                sample_id = secrets.token_hex(12)
                with _bio_lock:
                    _bio_prune_expired_locked()
                    _bio_staged["face"] = {
                        "token": sample_id,
                        "created_at": time.time(),
                        "payload": frame.copy() if hasattr(frame, "copy") else frame,
                    }
                    _bio_schedule_prune_locked()

            preview_b64 = None
            try:
                jpeg = camera._encode_display_jpeg(frame, quality=72)
                if jpeg:
                    preview_b64 = base64.b64encode(jpeg).decode("ascii")
            except Exception:
                preview_b64 = None

            self._send_json({
                "ok": True,
                "face_found": bool(face_found),
                "blank_frame": bool(blank_frame),
                "matches": formatted,
                "sample_id": sample_id,
                "can_add_sample": bool(sample_id),
                "preview_jpeg_b64": preview_b64,
                "threshold": float(getattr(config, "FACE_COSINE_THRESHOLD", 0.363)),
                "margin_required": float(getattr(config, "FACE_ID_MARGIN", 0.06)),
            })
        except Exception as e:
            self._send_json({"ok": False, "error": str(e)}, 500)

    def _handle_biometrics_test_voice(self) -> None:
        try:
            import secrets
            from core import speaker_id

            content_length = int(self.headers.get("Content-Length", 0) or 0)
            wav_bytes = self.rfile.read(content_length) if content_length > 0 else b""
            if len(wav_bytes) < 100:
                self._send_json({"ok": False, "error": "Audio sample too short."}, 400)
                return

            # Strictly read-only diagnostic check: never mutates live continuity state.
            res = speaker_id.identify_speaker_result(wav_bytes, update_continuity=False)
            voiced_secs = float(res.voiced_secs)
            # On a fresh unit with no enrolled voice models yet, still measure voiced
            # duration so the owner can stage and add their first sample.
            if res.reason == "no_models" and voiced_secs <= 0.0:
                try:
                    _, voiced_secs = speaker_id._extract_voiced_pcm(wav_bytes)
                    voiced_secs = float(voiced_secs)
                except Exception:
                    voiced_secs = 0.0

            sample_id = None
            if voiced_secs >= 1.0:
                sample_id = secrets.token_hex(12)
                with _bio_lock:
                    _bio_prune_expired_locked()
                    _bio_staged["voice"] = {
                        "token": sample_id,
                        "created_at": time.time(),
                        "payload": wav_bytes,
                    }
                    _bio_schedule_prune_locked()

            self._send_json({
                "ok": True,
                "status": res.status,
                "name": res.name,
                "lean_name": res.lean_name,
                "score": round(float(res.score), 4) if res.score is not None else None,
                "voiced_secs": round(voiced_secs, 2),
                "reason": res.reason,
                "sample_id": sample_id,
                "can_add_sample": bool(sample_id),
                "threshold": float(getattr(config, "SPEAKER_COSINE_THRESHOLD", 0.45)),
                "ambiguity_band": float(getattr(config, "SPEAKER_AMBIGUITY_BAND", 0.10)),
                "margin_required": float(getattr(config, "SPEAKER_ID_MARGIN", 0.06)),
            })
        except Exception as e:
            self._send_json({"ok": False, "error": str(e)}, 500)

    def _handle_biometrics_add_sample(self) -> None:
        tok: int | None = None
        try:
            data = self._read_json() or {}
            kind = str(data.get("kind") or "").strip().lower()
            name = str(data.get("name") or "").strip()
            sample_id = str(data.get("sample_id") or "").strip()

            if kind not in ("face", "voice"):
                self._send_json({"ok": False, "error": "kind must be 'face' or 'voice'."}, 400)
                return
            canonical = config.canonical_identity_name(name)
            if not canonical:
                self._send_json(
                    {"ok": False, "error": "Invalid identity name: letters, digits, spaces, hyphens and apostrophes only."},
                    400,
                )
                return
            if not sample_id:
                self._send_json({"ok": False, "error": "Missing sample_id."}, 400)
                return

            with _bio_lock:
                tok, busy_err = _bio_try_claim_locked("add_sample")
                if busy_err:
                    self._send_json({"ok": False, "error": busy_err}, 409)
                    return
                _bio_prune_expired_locked()
                entry = _bio_staged.get(kind)
                if not entry or entry.get("token") != sample_id:
                    self._send_json(
                        {"ok": False, "error": "Staged sample expired or not found. Run a fresh test first."},
                        400,
                    )
                    return
                # Single-consume: pop before committing so the same sample cannot be submitted twice.
                payload = _bio_staged.pop(kind)["payload"]
                _bio_schedule_prune_locked()

            if kind == "face":
                from core import face_rec
                ok, msg = face_rec.add_face_sample(canonical, payload)
            else:
                from core import speaker_id
                ok, msg = speaker_id.add_voice_sample(canonical, payload)

            if not ok:
                self._send_json({"ok": False, "error": msg}, 400)
                return

            try:
                from core import db
                db.upsert_identity(canonical)
            except Exception:
                pass
            self._send_json({"ok": True, "kind": kind, "name": canonical, "message": msg})
        except Exception as e:
            self._send_json({"ok": False, "error": str(e)}, 500)
        finally:
            if tok is not None:
                with _bio_lock:
                    _bio_release_locked("add_sample", token=tok)

    def _handle_biometrics_enroll(self) -> None:
        try:
            data = self._read_json() or {}
            kind = str(data.get("kind") or "").strip().lower()
            name = str(data.get("name") or "").strip()

            if kind not in ("face", "voice"):
                self._send_json({"ok": False, "error": "kind must be 'face' or 'voice'."}, 400)
                return
            canonical = config.canonical_identity_name(name)
            if not canonical:
                self._send_json(
                    {"ok": False, "error": "Invalid identity name: letters, digits, spaces, hyphens and apostrophes only."},
                    400,
                )
                return

            if has_active_confirm_code():
                self._send_json(
                    {"ok": False, "error": "A physical eye-code confirmation is pending; complete or cancel it first."},
                    409,
                )
                return

            with _bio_lock:
                if time.time() < _bio_purge_handoff_until:
                    self._send_json(
                        {"ok": False, "error": "A physical purge confirmation was just requested; complete or cancel it first."},
                        409,
                    )
                    return
                tok, busy_err = _bio_try_claim_locked("enroll")
                if busy_err or tok is None:
                    self._send_json({"ok": False, "error": busy_err or "Biometric system busy."}, 409)
                    return
                _bio_enroll_state.update({
                    "running": True,
                    "kind": kind,
                    "name": canonical,
                    "started_at": time.time(),
                    "last_message": f"Queued guided {kind} enrollment for {canonical}...",
                    "last_ok": None,
                })
                use_main_runner = _bio_main_runner_active

            if use_main_runner:
                # Queue onto core.main's main loop so enrollment NEVER collides with
                # active turns, reminders, morning greetings, or barge-in mic capture.
                _bio_enroll_queue.put((tok, kind, canonical))
                trigger_cancel()
            else:
                def _run_enroll(job_tok=tok):
                    msg = ""
                    ok = False
                    try:
                        if kind == "face":
                            from core import camera
                            msg = camera.register_face(canonical)
                            low = (msg or "").lower()
                            ok = "registered successfully" in low and "failed" not in low
                        else:
                            from core import speaker_id
                            msg = speaker_id.register_voice(canonical)
                            low = (msg or "").lower()
                            ok = "registration complete" in low and "failed" not in low
                        if ok:
                            try:
                                from core import db
                                db.upsert_identity(canonical)
                            except Exception:
                                pass
                    except Exception as err:
                        msg = f"{kind.capitalize()} enrollment error: {err}"
                        ok = False
                    finally:
                        finish_biometrics_enroll_job(ok, msg, token=job_tok)

                trigger_cancel()
                threading.Thread(target=_run_enroll, daemon=True, name=f"bio-enroll-{kind}").start()

            self._send_json(
                {
                    "ok": True,
                    "started": True,
                    "kind": kind,
                    "name": canonical,
                    "message": f"Started guided {kind} enrollment for {canonical}. Stand before {config.SKULL_NAME} and follow its prompts.",
                },
                202,
            )
        except Exception as e:
            self._send_json({"ok": False, "error": str(e)}, 500)

    def _handle_biometrics_purge(self) -> None:
        global _bio_purge_handoff_until
        tok: int | None = None
        try:
            data = self._read_json() or {}
            name = str(data.get("name") or "").strip()
            canonical = config.canonical_identity_name(name)
            if not canonical:
                self._send_json(
                    {"ok": False, "error": "Invalid identity name: letters, digits, spaces, hyphens and apostrophes only."},
                    400,
                )
                return

            with _bio_lock:
                tok, busy_err = _bio_try_claim_locked("purge")
                if busy_err:
                    self._send_json({"ok": False, "error": busy_err}, 409)
                    return
                purge_cb = _bio_purge_request_cb
                _bio_staged.clear()
                _bio_schedule_prune_locked()

            # Policy: irreversible identity purges ALWAYS require physical eye-code
            # confirmation and execute on core.main's main thread (never bypassing
            # the eye-code trust boundary or mutating conversation history from HTTP).
            if purge_cb is None:
                self._send_json(
                    {"ok": False, "error": "Physical eye-code confirmation is unavailable (main loop not connected)."},
                    503,
                )
                return

            with _bio_lock:
                _bio_purge_handoff_until = time.time() + 10.0
            purge_cb(canonical)
            trigger_cancel()
            self._send_json(
                {
                    "ok": True,
                    "confirmation_required": True,
                    "name": canonical,
                    "message": (
                        f"Physical confirmation required: read the 4-digit code shown on "
                        f"{config.SKULL_NAME}'s eye screen aloud to confirm purging '{canonical}'."
                    ),
                },
                202,
            )
        except Exception as e:
            self._send_json({"ok": False, "error": str(e)}, 500)
        finally:
            if tok is not None:
                with _bio_lock:
                    _bio_release_locked("purge", token=tok)

    def _handle_biometrics_calibrate_tof(self) -> None:
        try:
            data = self._read_json() or {}
            from core import identity, proximity
            if data.get("reset"):
                ok, msg = identity.reset_tof_calibration()
                self._send_json({"ok": ok, "baseline_cm": None, "message": msg})
                return
            if not proximity.available():
                self._send_json(
                    {"ok": False, "error": "VL53L1X rangefinder is disabled or unavailable."},
                    503,
                )
                return
            cm = proximity.read_cm_average(samples=5)
            ok, msg, baseline_cm = identity.calibrate_empty_scene(cm)
            if not ok:
                self._send_json({"ok": False, "error": msg, "measured_cm": cm}, 400)
                return
            self._send_json({"ok": True, "baseline_cm": baseline_cm, "measured_cm": cm, "message": msg})
        except Exception as e:
            self._send_json({"ok": False, "error": str(e)}, 500)

    def do_GET(self) -> None:
        global _web_client_connected
        if self._guard("GET"):
            return
        _web_client_connected = True

        path_clean = self.path.split("?")[0].rstrip("/")
        if not path_clean:
            path_clean = "/"

        if web_campaign.dispatch_request(self, self.path, "GET"):
            return

        if path_clean.startswith("/static/"):
            self._handle_static()
            return

        if path_clean.startswith("/module/"):
            self._handle_module_viewer()
            return

        if path_clean.startswith("/images/modules/") or path_clean.startswith("/asset/"):
            self._handle_module_image()
            return

        if path_clean.startswith("/rules_images/"):
            self._handle_rules_image()
            return

        get_routes = {
            "/": self._handle_root,
            "/campaign": self._handle_campaign_page,
            "/memory": self._handle_root,
            "/biometrics": self._handle_root,
            "/api/memory": self._handle_memory_get,
            "/api/biometrics": self._handle_biometrics_get,
            "/api/app.js": self._handle_app_js,
            "/manifest.webmanifest": self._handle_manifest,
            "/favicon.svg": self._handle_favicon,
            "/api/state": self._handle_api_state,
            "/api/wifi/status": self._handle_wifi_status,
            "/api/wifi/scan": self._handle_wifi_scan,
            "/api/custom_image.jpg": self._handle_custom_image,
            "/api/ocular_frame.jpg": self._handle_custom_image,
            "/api/ocular_stream.mjpeg": self._handle_ocular_stream,
            "/api/camera_stream.mjpeg": self._handle_camera_stream,
            "/api/game/status": self._handle_game_status,
        }

        handler = get_routes.get(path_clean)
        if handler:
            handler()
            return

        if self.path.startswith("/api/last_speech.wav"):
            from urllib.parse import urlsplit, parse_qs
            query = parse_qs(urlsplit(self.path).query)
            try:
                clip_id = int(query["id"][0]) if "id" in query else None
            except (ValueError, IndexError):
                self.send_error(400, "Invalid audio id")
                return
            wav_bytes = get_web_audio_clip(clip_id) if clip_id is not None else get_latest_web_audio()[0]
            if wav_bytes:
                self.send_response(200)
                self.send_header("Content-Type", "audio/wav")
                self.send_header("Content-Length", str(len(wav_bytes)))
                self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
                self.send_header("Pragma", "no-cache")
                self.send_header("Expires", "0")
                self.end_headers()
                self.wfile.write(wav_bytes)
            else:
                self.send_response(404)
                self.end_headers()
            return

        if self.path.startswith("/api/camera_frame.jpg"):
            try:
                from core import camera
                img_bytes = camera.get_camera_frame_bytes()
                if img_bytes:
                    self.send_response(200)
                    self.send_header("Content-Type", "image/jpeg")
                    self.send_header("Content-Length", str(len(img_bytes)))
                    self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
                    self.send_header("Pragma", "no-cache")
                    self.send_header("Expires", "0")
                    self.end_headers()
                    self.wfile.write(img_bytes)
                else:
                    self.send_response(404)
                    self.end_headers()
            except Exception:
                self.send_response(404)
                self.end_headers()
            return

        self.send_response(404)
        self.end_headers()

    def _handle_setup_test_key(self) -> None:
        try:
            content_length = int(self.headers.get('Content-Length', 0))
            post_data = self.rfile.read(content_length).decode('utf-8')
            data = json.loads(post_data)
            provider = data.get("provider", "")
            key = data.get("key", "")
            success, msg = test_api_key(provider, key)
            self._send_json({"status": "ok" if success else "error", "message": msg})
        except Exception as e:
            self._send_json({"status": "error", "message": str(e)}, 500)

    def _handle_setup_save(self) -> None:
        try:
            content_length = int(self.headers.get('Content-Length', 0))
            post_data = self.rfile.read(content_length).decode('utf-8')
            data = json.loads(post_data)

            settings_data = {}
            if "skull_name" in data:
                settings_data["SKULL_NAME"] = data["skull_name"]
            if "keys" in data:
                keys = data["keys"]
                if "anthropic" in keys and keys["anthropic"]:
                    settings_data["ANTHROPIC_API_KEY"] = keys["anthropic"]
                if "elevenlabs" in keys and keys["elevenlabs"]:
                    settings_data["ELEVENLABS_API_KEY"] = keys["elevenlabs"]
                if "elevenlabs_voice_id" in keys and keys["elevenlabs_voice_id"]:
                    # Stored per personality; a plain ELEVENLABS_VOICE_ID was never read.
                    voice_owner = data.get("skull_name") or config.SKULL_NAME
                    settings_data[config.voice_id_setting_name(voice_owner)] = keys["elevenlabs_voice_id"]
                if "openai" in keys and keys["openai"]:
                    settings_data["OPENAI_API_KEY"] = keys["openai"]

            config.save_settings(settings_data)
            _notify_setup_complete()

            if "owner" in data:
                config.save_owner_profile(data["owner"])

            if "wifi" in data and data["wifi"].get("ssid"):
                from core import wifi_provisioner
                wifi_provisioner.connect_network(data["wifi"]["ssid"], data["wifi"].get("password"))
                wifi_provisioner.stop_hotspot()

            cookie = self._make_session_cookie(_new_session())
            self._send_json(
                {"status": "ok", "message": "Appliance initialized successfully!"},
                extra_headers={"Set-Cookie": cookie},
            )

            # The name, keys and persona are read at import time across the app, so
            # the process restarts to load them; systemd brings it straight back
            # (Restart=on-failure counts exit code 3 as a failure) and the boot
            # phrase announces the newly configured unit. A manual run just logs it.
            if os.environ.get("INVOCATION_ID"):
                print("[web] Setup saved — restarting the service to load the new configuration.")
                threading.Timer(2.0, lambda: os._exit(3)).start()
            else:
                print("[web] Setup saved — restart the skull to load the new configuration.")
        except Exception as e:
            self._send_json({"status": "error", "message": str(e)}, 500)

    def _handle_wifi_connect(self) -> None:
        try:
            content_length = int(self.headers.get('Content-Length', 0))
            post_data = self.rfile.read(content_length).decode('utf-8')
            data = json.loads(post_data)
            ssid = data.get("ssid", "")
            password = data.get("password", "")
            from core import wifi_provisioner
            success, msg = wifi_provisioner.connect_network(ssid, password)
            self._send_json({"status": "ok" if success else "error", "message": msg})
        except Exception as e:
            self._send_json({"status": "error", "message": str(e)}, 500)

    def _handle_wifi_hotspot(self) -> None:
        try:
            from core import wifi_provisioner
            success, msg = wifi_provisioner.start_hotspot()
            self._send_json({"status": "ok" if success else "error", "message": msg})
        except Exception as e:
            self._send_json({"status": "error", "message": str(e)}, 500)

    def _handle_auth_revoke_all(self) -> None:
        revoked = _revoke_all_sessions()
        cookie = f"{_AUTH_COOKIE}=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax"
        if _https_enabled:
            cookie += "; Secure"
        self._send_json(
            {"ok": True, "revoked": revoked},
            extra_headers={"Set-Cookie": cookie},
        )

    def _handle_wake(self) -> None:
        request_wake()
        self._send_json({"status": "ok", "message": "Wake request triggered."})

    def _handle_screensaver(self) -> None:
        try:
            content_length = int(self.headers.get('Content-Length', 0))
            post_data = self.rfile.read(content_length).decode('utf-8')
            data = json.loads(post_data)
            anim = data.get("animation", "").strip()
            if anim:
                from core import display
                display.trigger_idle_animation(300.0, anim)
                log_vox("Omega-7", f"Executing cogitator visual emulation ({anim}).")
                self._send_json({"status": "ok", "message": f"Triggered screensaver: {anim}"})
            else:
                self._send_json({"status": "error", "message": "Animation parameter is empty."}, 400)
        except Exception as e:
            self._send_json({"status": "error", "message": str(e)}, 500)

    def _handle_command(self) -> None:
        try:
            content_length = int(self.headers.get('Content-Length', 0))
            post_data = self.rfile.read(content_length).decode('utf-8')
            data = json.loads(post_data)
            cmd = data.get("command", "").strip()
            if cmd:
                owner = config.owner_name() or "Owner"
                queue_command(cmd, speaker_name=owner, authenticated=True)
                self._send_json({"status": "ok", "message": f"Queued command: {cmd}"})
            else:
                self._send_json({"status": "error", "message": "Command parameter is empty."}, 400)
        except Exception as e:
            self._send_json({"status": "error", "message": str(e)}, 500)

    def _handle_upload_audio(self) -> None:
        if not _web_audio_slots.acquire(blocking=False):
            self._send_json({"status": "error", "message": "Audio upload queue busy; try again shortly."}, 429)
            return
        handed_off = False
        try:
            content_length = int(self.headers.get('Content-Length', 0))
            wav_bytes = self.rfile.read(content_length)
            
            if len(wav_bytes) < 100:
                self._send_json({"status": "error", "message": "Audio file too short."}, 400)
                return
            
            def _process_web_audio(audio_data):
                try:
                    from core import speaker_id, transcribe
                    # Read-only voice check: phone-mic uploads must NEVER mutate the
                    # local Pi microphone's continuity state. The web session itself
                    # is already authenticated by the eye access code, so unrecognized
                    # web uploads attribute to the session owner.
                    speaker_name = speaker_id.identify_speaker(audio_data, update_continuity=False)
                    if not speaker_name:
                        speaker_name = config.owner_name() or "Owner"
                    print(f"[web] Attributed web audio upload to session speaker: {speaker_name}")
                    
                    user_text = transcribe.transcribe(audio_data)
                    print(f"[web] Transcribed audio upload: {user_text}")
                    
                    if user_text.strip():
                        queue_command(user_text, speaker_name=speaker_name, authenticated=True)
                except Exception as err:
                    print(f"[web] Error processing uploaded audio: {err}")
                finally:
                    _web_audio_slots.release()
                    
            _get_web_audio_executor().submit(_process_web_audio, wav_bytes)
            handed_off = True
            self._send_json({"status": "ok", "message": "Audio received and processing initiated."})
        except Exception as e:
            self._send_json({"status": "error", "message": str(e)}, 500)
        finally:
            if not handed_off:
                _web_audio_slots.release()

    def do_POST(self) -> None:
        if self._guard("POST"):
            return
        path_clean = self.path.split("?")[0].rstrip("/")

        if web_campaign.dispatch_request(self, self.path, "POST"):
            return

        post_routes = {
            "/api/setup/test_key": self._handle_setup_test_key,
            "/api/setup/save": self._handle_setup_save,
            "/api/wifi/connect": self._handle_wifi_connect,
            "/api/wifi/hotspot": self._handle_wifi_hotspot,
            "/api/wake": self._handle_wake,
            "/api/screensaver": self._handle_screensaver,
            "/api/camera/capture": self._handle_camera_capture,
            "/api/command": self._handle_command,
            "/api/upload_audio": self._handle_upload_audio,
            "/api/game/start": self._handle_game_start,
            "/api/game/stop": self._handle_game_stop,
            "/api/memory/add": self._handle_memory_add,
            "/api/memory/update": self._handle_memory_update,
            "/api/memory/delete": self._handle_memory_delete,
            "/api/biometrics/profile": self._handle_biometrics_profile,
            "/api/biometrics/test_face": self._handle_biometrics_test_face,
            "/api/biometrics/test_voice": self._handle_biometrics_test_voice,
            "/api/biometrics/add_sample": self._handle_biometrics_add_sample,
            "/api/biometrics/enroll": self._handle_biometrics_enroll,
            "/api/biometrics/purge": self._handle_biometrics_purge,
            "/api/biometrics/calibrate_tof": self._handle_biometrics_calibrate_tof,
            "/api/auth/revoke_all": self._handle_auth_revoke_all,
        }

        handler = post_routes.get(path_clean)
        if handler:
            handler()
            return

        self.send_response(404)
        self.end_headers()

def _build_tls_san_and_cn() -> tuple[str, str]:
    """Build dynamic self-signed TLS SAN & CN from local host/config (no hardcoded domains)."""
    import ipaddress
    import re
    import socket

    hostname = (socket.gethostname() or "omega7").strip()
    dns_names: list[str] = []
    ip_addrs: list[str] = ["127.0.0.1"]
    extra_host = (os.getenv("WEB_TLS_HOST") or config._cfg("WEB_TLS_HOST", "") or "").strip()
    for cand in (hostname, f"{hostname}.local", "omega7", "omega7.local", extra_host):
        cand = cand.strip()
        if not cand or cand in dns_names:
            continue
        if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.\-]{0,252}", cand):
            dns_names.append(cand)
    try:
        from core import wifi_provisioner
        ip_str = (wifi_provisioner.get_status().get("ip") or "").strip()
        if ip_str:
            ipaddress.ip_address(ip_str)
            if ip_str not in ip_addrs:
                ip_addrs.append(ip_str)
    except Exception:
        pass
    cn = extra_host if (extra_host and extra_host in dns_names) else (f"{hostname}.local" if hostname else "omega7.local")
    entries = [f"DNS:{d}" for d in dns_names] + [f"IP:{ip}" for ip in ip_addrs]
    return "subjectAltName=" + ",".join(entries), cn


def _run_server(port: int) -> None:
    try:
        import os
        import ssl
        import subprocess

        use_https = getattr(config, "WEB_SERVER_HTTPS", True)
        # The certificate and private key live with the other per-unit data, never
        # in the code directory: a key next to the source ended up committed to the
        # public repo, so every unit was serving the same (published) private key.
        config.USER_DATA_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
        cert_file = str(config.data_path("cert.pem"))
        key_file = str(config.data_path("key.pem"))

        if use_https:
            if not os.path.exists(cert_file) or not os.path.exists(key_file):
                print("[web] Generating self-signed SSL certificate with dynamic SAN for secure audio capture context...")
                san_ext, cn = _build_tls_san_and_cn()
                subprocess.run([
                    "openssl", "req", "-new", "-newkey", "rsa:2048", "-days", "3650",
                    "-nodes", "-x509", "-keyout", key_file, "-out", cert_file,
                    "-subj", f"/C=US/ST=Mars/L=Mechanicus/O=Adeptus/CN={cn}",
                    "-addext", san_ext,
                ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                os.chmod(key_file, 0o600)
            except OSError:
                pass

        server = ThreadingHTTPServer(("0.0.0.0", port), WebRequestHandler)
        try:
            if use_https:
                if not (os.path.exists(cert_file) and os.path.exists(key_file)):
                    raise RuntimeError("WEB_SERVER_HTTPS=True but TLS cert/key missing; refusing to downgrade to HTTP.")
                context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                context.minimum_version = ssl.TLSVersion.TLSv1_2
                context.load_cert_chain(certfile=cert_file, keyfile=key_file)
                server.ssl_context = context  # handshakes happen per connection, off the accept loop
                global _https_enabled
                _https_enabled = True
                print(f"[web] Servoskull Web Remote Server running SECURELY on HTTPS port {port}")
            else:
                print(f"[web] Servoskull Web Remote Server running on HTTP port {port} (WEB_SERVER_HTTPS=false)")
        except Exception:
            server.server_close()
            raise

        with _server_lock:
            global _active_server
            _active_server = server
        try:
            server.serve_forever()
        finally:
            with _server_lock:
                if _active_server is server:
                    _active_server = None
            server.server_close()
    except Exception as e:
        print(f"[web] Server failed to start: {e}")


def stop() -> None:
    """Gracefully stop the HTTP server, worker pools, and flush any buffered vox logs."""
    global _web_audio_executor
    _vox_flush_stop.set()
    flush_vox_logs()
    with _web_audio_exec_lock:
        audio_exec = _web_audio_executor
        _web_audio_executor = None
    if audio_exec is not None:
        try:
            audio_exec.shutdown(wait=False)
        except Exception:
            pass
    with _server_lock:
        srv = _active_server
    if srv is not None:
        try:
            srv.shutdown()
        except Exception:
            pass
        try:
            srv.server_close()
        except Exception:
            pass

def start() -> None:
    """Start the HTTP server on a background thread."""
    if not getattr(config, "WEB_SERVER_ENABLED", True):
        return
    import socket
    port = getattr(config, "WEB_SERVER_PORT", 8080)
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            if s.connect_ex(("127.0.0.1", port)) == 0:
                print(f"[web] Web server port {port} already active (omega7-web standalone service).")
                return
    except Exception:
        pass
    threading.Thread(target=_run_server, args=(port,), daemon=True).start()

# Web Remote root HTML lives in core/static/index.html (extracted out of web.py
# so the server stays lean and HTML/CSS edits don't inflate Python memory at boot).
_HTML_CLIENT_PATH = Path(__file__).resolve().parent / "static" / "index.html"
_html_client_lock = threading.Lock()
_html_client_bytes: bytes | None = None


def _load_html_client_bytes() -> bytes:
    """Return UTF-8 bytes of core/static/index.html, cached after first load."""
    global _html_client_bytes
    with _html_client_lock:
        if _html_client_bytes is None:
            _html_client_bytes = _HTML_CLIENT_PATH.read_bytes()
        return _html_client_bytes


def __getattr__(name: str):
    if name == "HTML_CLIENT":
        return _load_html_client_bytes().decode("utf-8")
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
