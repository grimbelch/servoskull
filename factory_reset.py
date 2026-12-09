#!/usr/bin/env python3
"""Factory reset — wipe all per-unit personalization, biometrics, and runtime state.

Returns a skull to its unprovisioned, out-of-box condition: no owner profile, no
keys, no SQLite state/memory/history/reminders, no face or voice biometrics, no
wake clips, and no web sessions. Shipped character personas and hardware config
are untouched.

Removes files and directories from OMEGA7_DATA_DIR (see core/config.py).

Usage:
    python factory_reset.py --yes                  # wipe USER_DATA_DIR
    python factory_reset.py --yes --appliance-wipe # also wipe repo .env + phrase_cache
    python factory_reset.py                        # dry run: list what would be removed
"""

from __future__ import annotations

import pathlib
import shutil
import sys

from core import config

# Per-unit files written at runtime or setup. Everything here is safe to delete;
# the app recreates whatever it needs on next start.
_FILE_TARGETS = [
    "state.db",               # SQLite history, memory_facts, reminders, kv_store
    "state.db-wal",           # SQLite WAL journal
    "state.db-shm",           # SQLite WAL shared-memory index
    "owner.json",             # personalization written by the wizard
    "settings.json",          # API keys + user settings written by the wizard
    "web_sessions.json",      # authenticated web remote session hashes
    "last_speaker.json",      # whoever was last identified by voice
    "volume.json",            # persisted output volume
    "current_game.json",      # active tabletop game selection
    "last_briefing.json",     # last daily briefing date
    "telemetry_proximity.json",
    "telemetry_vox.json",
    "bluetooth.json",         # remembered BT audio device
    "necromunda_setup.json",  # per-user game setup state
    "home_assistant.json",    # per-user Home Assistant config
    "home_assistant.token",   # per-user Home Assistant token
    "ha_bridge_credentials.json",
    "cert.pem",               # per-unit self-signed TLS cert
    "key.pem",                # per-unit TLS private key
    "latest_frame.jpg",       # cached camera frame if written to disk
    "skull_debug.wav",        # debug audio recording dump
    # Legacy pre-SQLite JSON files
    "memory.json",
    "longterm_memory.json",
    "history.json",
    "reminders.json",
    "mood.json",
    "quiet.json",
    ".spotify_cache",
]

# Glob patterns for per-personality / legacy runtime files
_GLOB_TARGETS = [
    "eye_style_*.json",
    "history_*.json",
    "*.bak",
]

# Per-unit directories containing biometric profiles, wake recordings, or user campaigns
_DIR_TARGETS = [
    "faces",
    "voices",
    "biometrics",
    "wake_clips",
    "campaigns",
    "bardstale",
    "user_data",
]

_BAK_SUFFIX = ".bak"


def _candidates(
    data_dir: pathlib.Path | None = None,
    *,
    include_repo_state: bool = False,
    repo_root: pathlib.Path | None = None,
) -> list[pathlib.Path]:
    root = pathlib.Path(data_dir) if data_dir is not None else config.USER_DATA_DIR
    seen: set[pathlib.Path] = set()
    out: list[pathlib.Path] = []

    def _add(p: pathlib.Path) -> None:
        if p not in seen:
            seen.add(p)
            out.append(p)

    for name in _FILE_TARGETS:
        _add(root / name)
        _add(root / (name + _BAK_SUFFIX))

    if root.exists():
        for pattern in _GLOB_TARGETS:
            for match in sorted(root.glob(pattern)):
                if match.is_file():
                    _add(match)

    for name in _DIR_TARGETS:
        _add(root / name)

    # Also catch fallback .env inside data_dir (appliance mode) and a relocated WAKE_CAPTURE_DIR
    env_p = root / ".env"
    if env_p.is_file():
        _add(env_p)
    if data_dir is None:
        try:
            wake_cfg = pathlib.Path(getattr(config, "WAKE_CAPTURE_DIR", "")).expanduser()
            if wake_cfg.exists() and wake_cfg.is_dir() and wake_cfg.resolve() != (root / "wake_clips").resolve():
                # Only include if explicitly under USER_DATA_DIR to avoid touching external paths
                try:
                    wake_cfg.resolve().relative_to(root.resolve())
                    _add(wake_cfg)
                except ValueError:
                    pass
        except Exception:
            pass

    if include_repo_state:
        repo = pathlib.Path(repo_root) if repo_root is not None else pathlib.Path(__file__).resolve().parent
        _add(repo / ".env")
        _add(repo / ".env.bak")
        _add(repo / "models" / "phrase_cache")
        _add(repo / "latest_frame.jpg")
        _add(repo / "skull_debug.wav")

    return out


def _running_services() -> list[str]:
    """Return active omega7/omega8 systemd services on Linux, or [] elsewhere."""
    import subprocess
    if not sys.platform.startswith("linux"):
        return []
    active = []
    for svc in ("omega7.service", "omega8.service"):
        try:
            res = subprocess.run(["systemctl", "is-active", "--quiet", svc], capture_output=True, timeout=3)
            if res.returncode == 0:
                active.append(svc)
        except Exception:
            continue
    return active


def reset_data_dir(
    data_dir: pathlib.Path | None = None,
    *,
    dry_run: bool = True,
    include_repo_state: bool = False,
    repo_root: pathlib.Path | None = None,
) -> list[pathlib.Path]:
    """Inspect or wipe all per-unit state in `data_dir` (defaults to USER_DATA_DIR).

    When `include_repo_state=True` (via `--appliance-wipe`), also includes repo-root
    `.env`, `models/phrase_cache/`, and local debug artifacts.
    Returns the list of existing paths found (dry_run=True) or removed (dry_run=False).
    """
    present = [
        p for p in _candidates(
            data_dir, include_repo_state=include_repo_state, repo_root=repo_root
        )
        if p.exists()
    ]
    if dry_run:
        return present

    removed: list[pathlib.Path] = []
    for p in present:
        try:
            if p.is_dir():
                shutil.rmtree(p)
                print(f"[factory_reset] removed directory {p}")
            else:
                p.unlink()
                print(f"[factory_reset] removed {p}")
            removed.append(p)
        except Exception as e:
            print(f"[factory_reset] FAILED to remove {p}: {e}")
    return removed


def main() -> int:
    do_it = "--yes" in sys.argv or "-y" in sys.argv
    force = "--force" in sys.argv
    appliance_wipe = "--appliance-wipe" in sys.argv
    present = reset_data_dir(dry_run=True, include_repo_state=appliance_wipe)

    if not present:
        print(f"[factory_reset] Nothing to remove in {config.USER_DATA_DIR}. Already clean.")
        return 0

    if not do_it:
        print(f"[factory_reset] DRY RUN — would remove {len(present)} item(s):")
        for p in present:
            suffix = "/" if p.is_dir() else ""
            print(f"  - {p}{suffix}")
        print("\nRe-run with --yes (or --yes --appliance-wipe) to perform the reset.")
        return 0

    running = _running_services()
    if running and not force:
        svcs = " ".join(running)
        print(
            f"[factory_reset] Refusing to reset while {svcs} is running (a live service "
            f"would keep writing to unlinked SQLite/JSON files). Stop it first:\n"
            f"    sudo systemctl stop {svcs}\n"
            f"Or re-run with --yes --force."
        )
        return 1

    removed = reset_data_dir(dry_run=False, include_repo_state=appliance_wipe)
    print(f"[factory_reset] Done — {len(removed)} item(s) removed. Unit is unprovisioned.")
    if appliance_wipe:
        print(
            "\n[factory_reset] Appliance-wipe reminder — if transferring hardware to a new owner, "
            "also scrub root-owned system credentials and logs:\n"
            "    sudo rm -f /etc/raspotify/conf\n"
            "    sudo nmcli -t -f NAME connection show | grep -E '^omega7-' | xargs -r -I{} sudo nmcli connection delete '{}'\n"
            "    sudo journalctl --rotate && sudo journalctl --vacuum-time=1s"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
