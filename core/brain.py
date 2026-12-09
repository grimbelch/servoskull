from __future__ import annotations
import json
import pathlib
import random
import re
import time
import subprocess
import sys
import threading
from datetime import datetime
from core import config
from core import search as _search
from core import memory as _memory
from core import reminders as _reminders
from core import mood as _mood
from core import verbosity as _verbosity
from core import quiet as _quiet
from core import candles as _candles
from core import llm as _llm
from core import display as _display
from games import wfrp
import importlib

_brain_module = None
try:
    _persona_key = config.get_personality_key() if hasattr(config, "get_personality_key") else config.SKULL_NAME.lower().replace("-", "")
    _brain_module = importlib.import_module(f"personalities.{_persona_key}.brain")
except Exception as e:
    print(f"[brain] Could not load personality brain module: {e}")

_history: list[dict] = []
_history_lock = threading.RLock()

# Tools that hit the network/hardware and can take a noticeable moment. Omega-7
# speaks a short "stand by" before running any of these so the user gets feedback.
_SLOW_TOOLS = {"web_search", "news_search", "necromunda_rules", "warhammer40k_rules", "netepic_rules", "netea_rules", "get_weather", "bluetooth_scan", "bluetooth_connect", "bluetooth_disconnect", "auspex_scan", "display_art", "capture_and_describe_surroundings", "register_face", "register_voice", "purge_identity", "connect_bambu_printer", "get_spotify_current_track"} | wfrp.tools.SLOW_TOOLS

from core import db
_last_turn_tools: list[str] = []


def last_turn_tools() -> list[str]:
    return _last_turn_tools


def _load_history(*, verbose: bool = False) -> None:
    global _history
    # This runs at import. core.main creates the schema one line before it imports
    # brain, but nothing else does -- a test, a game agent or a one-off script that
    # imports brain first used to die on "no such table: history". init_db is
    # guarded by a once-per-DB-path flag so reloads are a fast SELECT only.
    db.init_db()
    rows = db.get_history()
    with _history_lock:
        _history = rows
    if verbose:
        print(f"[brain] Restored {len(rows) // 2} conversation turns from history")

_load_history(verbose=True)

from core import tools_schema




_TOOLS = tools_schema.build_tools()


_ORDINALS = {
    "first": 0, "1": 0,
    "second": 1, "2": 1,
    "third": 2, "3": 2,
    "fourth": 3, "4": 3,
    "fifth": 4, "5": 4,
}


def _resolve_bt_device(identifier: str, devices: list[dict]) -> dict | None:
    s = identifier.lower().strip()
    if s in _ORDINALS:
        i = _ORDINALS[s]
        return devices[i] if i < len(devices) else None
    try:
        i = int(s) - 1
        return devices[i] if 0 <= i < len(devices) else None
    except ValueError:
        pass
    for d in devices:
        if s in d["name"].lower():
            return d
    return None


_SPOTIFY_RE = re.compile(
    r"\[SPOTIFY(?::([^\]|]+?)(?:\s*\|\s*on:\s*([^\]]+))?)?\]|\[SPOTIFY_(PAUSE|RESUME|SKIP)\]|\[SPOTIFY_TRANSFER:\s*([^\]]+)\]"
)

# Deterministic silent-mode intent. haiku often acknowledges a silence/resume
# request verbally without actually calling set_quiet_mode, so respond() uses
# these as a fallback to reconcile the state when the tool wasn't invoked.
_QUIET_OFF_RE = re.compile(
    r"\byou (?:may|can) (?:speak|talk)\b|\b(?:speak|talk) (?:again|freely)\b"
    r"|\bresume (?:your )?(?:observ|chatter|remarks?|speech|commentary)"
    r"|\bend (?:silent|quiet) mode\b|\bstop being (?:silent|quiet)\b"
    r"|\bbreak your silence\b|\byou(?:'re| are) allowed to (?:talk|speak)\b"
    r"|\byou may resume\b|\bstart talking again\b",
    re.I,
)
_QUIET_ON_RE = re.compile(
    r"\b(?:be|stay|keep|remain) (?:silent|quiet)\b|\b(?:silent|quiet) mode\b"
    r"|\bhold your tongue\b|\bhush\b|\bshush\b|\bshut up\b|\bpipe down\b|\bzip it\b"
    r"|\bstop (?:your )?(?:observ|talking|chatter|comment)|\bno more (?:observ|comment|chatter|remarks?)"
    r"|\bcease (?:your )?(?:observ|chatter|comment)|\bsilence\b",
    re.I,
)


def _quiet_intent(text: str) -> bool | None:
    """Classify an explicit silence command: True=enter silent mode,
    False=resume, None=no clear command. Resume is checked first so phrases like
    'stop being silent' aren't misread as a request for silence."""
    if _QUIET_OFF_RE.search(text):
        return False
    if _QUIET_ON_RE.search(text):
        return True
    return None


def _strip_actions(text: str) -> str:
    text = re.sub(r"\*[^*]*\*", "", text)
    text = re.sub(r"_[^_]*_", "", text)
    return " ".join(text.split())


def _run_auspex_scan() -> str:
    import os
    import sys
    import shutil
    import subprocess
    import concurrent.futures

    def get_temp():
        from core.temperature import read_temp_c
        return read_temp_c()

    def get_cpu():
        try:
            load = os.getloadavg()
            return (load[0] / (os.cpu_count() or 1)) * 100
        except Exception:
            return 0.0

    def get_mem():
        mem_total_gb, mem_used_gb, mem_pct = 4.0, 1.0, 25.0
        try:
            if sys.platform != "darwin" and os.path.exists("/proc/meminfo"):
                mem_total, mem_avail = 0, 0
                with open("/proc/meminfo") as f:
                    for line in f:
                        if line.startswith("MemTotal:"):
                            mem_total = int(line.split()[1]) * 1024
                        elif line.startswith("MemAvailable:"):
                            mem_avail = int(line.split()[1]) * 1024
                if mem_total > 0:
                    mem_used = mem_total - mem_avail
                    mem_total_gb = mem_total / (1024**3)
                    mem_used_gb = mem_used / (1024**3)
                    mem_pct = (mem_used / mem_total) * 100
            else:
                out = subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True, text=True, timeout=1).stdout.strip()
                mem_total = int(out)
                vm = subprocess.run(["vm_stat"], capture_output=True, text=True, timeout=1).stdout
                pages_free = pages_speculative = pages_purgeable = 0
                page_size = 4096
                for line in vm.splitlines():
                    if "Pages free:" in line: pages_free = int(line.split()[-1].strip("."))
                    elif "Pages speculative:" in line: pages_speculative = int(line.split()[-1].strip("."))
                    elif "Pages purgeable:" in line: pages_purgeable = int(line.split()[-1].strip("."))
                    elif "page size of" in line:
                        match_size = re.search(r"page size of (\d+) bytes", line)
                        if match_size: page_size = int(match_size.group(1))
                mem_avail = (pages_free + pages_speculative + pages_purgeable) * page_size
                mem_used = mem_total - mem_avail
                mem_total_gb = mem_total / (1024**3)
                mem_used_gb = mem_used / (1024**3)
                mem_pct = (mem_used / mem_total) * 100
        except Exception as e:
            print(f"[auspex] Mem error: {e}")
        return mem_total_gb, mem_used_gb, mem_pct

    def get_disk():
        try:
            total, used, free = shutil.disk_usage("/")
            return total / (1024**3), used / (1024**3), (used / total) * 100
        except Exception:
            return 0.0, 0.0, 0.0

    def get_ping():
        latency_ms, status = None, "unreachable"
        try:
            flag = "-t" if sys.platform == "darwin" else "-W"
            res = subprocess.run(["ping", "-c", "1", flag, "1", "1.1.1.1"], capture_output=True, text=True, timeout=1.5)
            if res.returncode == 0:
                match = re.search(r"time=([\d.]+)\s*ms", res.stdout)
                if match:
                    latency_ms = float(match.group(1))
                    status = "connected"
        except Exception as e:
            print(f"[auspex] Ping error: {e}")
        return latency_ms, status

    # Run all diagnostics in parallel to prevent blocking the LLM loop
    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as executor:
        f_temp = executor.submit(get_temp)
        f_cpu = executor.submit(get_cpu)
        f_mem = executor.submit(get_mem)
        f_disk = executor.submit(get_disk)
        f_ping = executor.submit(get_ping)

        temp = f_temp.result()
        cpu_load_pct = f_cpu.result()
        mem_total_gb, mem_used_gb, mem_pct = f_mem.result()
        disk_total_gb, disk_used_gb, disk_pct = f_disk.result()
        latency_ms, noosphere_status = f_ping.result()

    # Compose reports
    report = []
    report.append("--- Noosphere Auspex Diagnostic Report ---")
    if temp is not None:
        report.append(f"Cognitive core temperature: {temp:.1f}°C")
    else:
        report.append("Cognitive core temperature: Sensor offline / Virtual environment emulation")

    report.append(f"Logic-engine (CPU) load: {cpu_load_pct:.1f}% ({os.cpu_count() or 1} active cores)")
    report.append(f"Memory-coils (RAM): {mem_used_gb:.2f} GB / {mem_total_gb:.2f} GB ({mem_pct:.1f}% allocated)")
    report.append(f"Data-vaults (Disk): {disk_used_gb:.1f} GB / {disk_total_gb:.1f} GB ({disk_pct:.1f}% capacity)")

    if noosphere_status == "connected" and latency_ms is not None:
        report.append(f"Noosphere link status: Stable (latency: {latency_ms:.1f} ms)")
    else:
        report.append("Noosphere link status: Disconnected / Offline")

    report.append("System status: Sanctified by the Machine God.")
    report.append("------------------------------------------")
    return "\n".join(report)


def _simulate_dice(
    num_dice: int,
    hit_on: int,
    wound_on: int,
    save_on: int | None = None,
    ap: int = 0,
    invul_save: int | None = None,
    reroll_hits: str = "none",
    reroll_wounds: str = "none",
    feel_no_pain: int | None = None,
) -> str:
    import random
    display_val = 0

    details = []

    def roll_d6(n: int) -> list[int]:
        return [random.randint(1, 6) for _ in range(n)]

    # Hits
    hit_rolls = roll_d6(num_dice)
    initial_hits = sum(1 for r in hit_rolls if r >= hit_on)

    rerolled_hits_count = 0
    new_hits = 0
    if reroll_hits == "ones":
        ones = sum(1 for r in hit_rolls if r == 1)
        if ones > 0:
            reroll_rolls = roll_d6(ones)
            rerolled_hits_count = ones
            new_hits = sum(1 for r in reroll_rolls if r >= hit_on)
    elif reroll_hits == "failed":
        failed = sum(1 for r in hit_rolls if r < hit_on)
        if failed > 0:
            reroll_rolls = roll_d6(failed)
            rerolled_hits_count = failed
            new_hits = sum(1 for r in reroll_rolls if r >= hit_on)

    total_hits = initial_hits + new_hits

    hit_msg = f"Hit roll: {num_dice} dice needing {hit_on}+ -> {initial_hits} initial hits."
    if reroll_hits != "none" and rerolled_hits_count > 0:
        hit_msg += f" Rerolled {rerolled_hits_count} {reroll_hits} -> +{new_hits} hits."
    hit_msg += f" Total hits: {total_hits}."
    details.append(hit_msg)

    if total_hits == 0:
        details.append("No hits generated. The attack sequence terminates.")
        _set_roll_result(display_val)
        return "\n".join(details)

    # Wounds
    wound_rolls = roll_d6(total_hits)
    initial_wounds = sum(1 for r in wound_rolls if r >= wound_on)

    rerolled_wounds_count = 0
    new_wounds = 0
    if reroll_wounds == "ones":
        ones = sum(1 for r in wound_rolls if r == 1)
        if ones > 0:
            reroll_rolls = roll_d6(ones)
            rerolled_wounds_count = ones
            new_wounds = sum(1 for r in reroll_rolls if r >= wound_on)
    elif reroll_wounds == "failed":
        failed = sum(1 for r in wound_rolls if r < wound_on)
        if failed > 0:
            reroll_rolls = roll_d6(failed)
            rerolled_wounds_count = failed
            new_wounds = sum(1 for r in reroll_rolls if r >= wound_on)

    total_wounds = initial_wounds + new_wounds
    display_val = total_wounds

    wound_msg = f"Wound roll: {total_hits} dice needing {wound_on}+ -> {initial_wounds} initial wounds."
    if reroll_wounds != "none" and rerolled_wounds_count > 0:
        wound_msg += f" Rerolled {rerolled_wounds_count} {reroll_wounds} -> +{new_wounds} wounds."
    wound_msg += f" Total wounds: {total_wounds}."
    details.append(wound_msg)

    if total_wounds == 0:
        details.append("No wounds generated. The attack sequence terminates.")
        _set_roll_result(display_val)
        return "\n".join(details)

    # Saves
    if save_on is None:
        _set_roll_result(display_val)
        return "\n".join(details)

    ap_val = abs(ap)
    modified_save = save_on + ap_val

    save_type = "armour"
    final_save = modified_save
    if invul_save is not None:
        if invul_save < modified_save:
            final_save = invul_save
            save_type = "invulnerable"

    save_rolls = roll_d6(total_wounds)

    if final_save > 6:
        passed_saves = 0
    else:
        passed_saves = sum(1 for r in save_rolls if r >= final_save and r != 1)

    failed_saves = total_wounds - passed_saves
    display_val = failed_saves

    save_details_msg = f"using {save_on}+ base save modified by AP {ap_val} to {modified_save}+"
    if invul_save is not None:
        save_details_msg += f" (invul {invul_save}++ available)"

    save_msg = f"Save roll: Target rolled {total_wounds} {save_type} saves needing {final_save}+ ({save_details_msg}) -> {passed_saves} passed, {failed_saves} failed."
    details.append(save_msg)

    if failed_saves == 0:
        details.append("All saves succeeded. No damage inflicted.")
        _set_roll_result(display_val)
        return "\n".join(details)

    # Feel No Pain
    if feel_no_pain is not None:
        fnp_rolls = roll_d6(failed_saves)
        passed_fnps = sum(1 for r in fnp_rolls if r >= feel_no_pain)
        final_damage = failed_saves - passed_fnps
        display_val = final_damage

        fnp_msg = f"Feel No Pain: Target rolled {failed_saves} FNP rolls needing {feel_no_pain}+ -> {passed_fnps} ignored, {final_damage} final damage inflicted."
        details.append(fnp_msg)
    else:
        details.append(f"Result: {failed_saves} damage inflicted.")

    _set_roll_result(display_val)
    return "\n".join(details)


def get_current_game() -> str:
    path = config.data_path("current_game.json")
    if not path.exists():
        return "Warhammer 40k"
    try:
        return json.loads(path.read_text()).get("game", "Warhammer 40k")
    except Exception:
        return "Warhammer 40k"


# ── Role-based tool authorization ────────────────────────────────────────────
# Owner (or authenticated web remote): full toolset (high-impact voice actions
#   still require physical 4-digit eye-code confirmation).
# Household: conversational, read-only, games, media, AND Home Assistant lights,
#   switches, and media players (no HA scripts, system admin, memory edits,
#   camera surveillance, or biometrics).
# Guest / unknown: conversational, read-only, and tabletop game tools ONLY —
#   hard-blocked from Home Assistant, memory edits, camera snapshots, pairing,
#   biometrics, and system commands.
_OWNER_ONLY_TOOLS = frozenset({
    "self_update", "reboot_system", "shutdown_system", "switch_personality",
    "connect_bambu_printer", "set_cast_target", "set_honorific",
    "refresh_voice_cache", "rebuild_sounds",
    "set_display_rotation", "rotate_display", "show_display_alignment",
    "set_audio_sensitivity", "set_wake_word_sensitivity", "set_voice_wait_duration",
    "set_sleep_schedule", "bluetooth_scan", "bluetooth_connect", "bluetooth_disconnect",
    "set_voice_output", "cancel_printer_alerts",
    "remember_fact", "forget_fact", "update_fact",
    "capture_and_describe_surroundings",
    "purge_identity", "register_face", "register_voice",
})
_HOME_ASSISTANT_TOOLS = frozenset({"home_assistant_states", "home_assistant_control"})
_HOUSEHOLD_HA_DOMAINS = frozenset({"light", "switch", "media_player"})


def _tool_allowed_for_role(name: str, role: str, *, from_web: bool = False) -> bool:
    """Return True if `role` is permitted to see/invoke tool `name`."""
    if from_web or role == "owner":
        return True
    if name in _OWNER_ONLY_TOOLS:
        return False
    if name in _HOME_ASSISTANT_TOOLS:
        return role == "household"
    return True


def get_active_tools_for_game(game_name: str, *, role: str = "owner", from_web: bool = False) -> list[dict]:
    """Filter the complete _TOOLS list so that personality restrictions,
    role-based trust boundaries, AND game-specific tools are enforced together."""
    forbidden_tools = set(config.PERSONALITY.get("forbidden_tools", []))

    g_lower = (game_name or "").lower()

    # Derived from the WFRP tool module rather than hardcoded, so tools added
    # there are gated automatically instead of leaking into every other game.
    try:
        from games import wfrp as _wfrp

        whfrp_tools = set(_wfrp.tools.HANDLERS)
    except Exception:
        whfrp_tools = set()
    whfrp_tools |= {
        name for name in (t.get("name") for t in _TOOLS) if name and name.startswith("whfrp_")
    }
    # roll_dice runs the 40k hit/wound/save/FNP sequence, which is not how
    # Necromunda resolves an attack. Offering it everywhere is how a
    # Necromunda attack came to be rolled with 40k arithmetic.
    w40k_tools = {"warhammer40k_rules", "roll_dice"}
    necro_tools = {"necromunda_rules", "necromunda_weapon", "necromunda_attack",
                   "necromunda_rule", "necromunda_skills", "necromunda_table",
                   "necromunda_actions", "necromunda_territory",
                   "necromunda_subtype", "necromunda_setup",
                   "necromunda_wound", "necromunda_fighter",
                   "necromunda_gang_variant", "necromunda_gang_rule",
                   "necromunda_roster", "necromunda_equipment_cost",
                   "roll_necromunda_dice"}
    # roll_epic_dice resolves Epic's firefights and close assaults, which has
    # nothing to do with any other game on the shelf. Like roll_dice it is
    # gated, so whichever game is active, the dice offered are that game's.
    netepic_tools = {"netepic_rules", "roll_epic_dice"}
    netea_tools = {"netea_rules", "roll_epic_dice"}

    all_game_specific = whfrp_tools | w40k_tools | necro_tools | netepic_tools | netea_tools

    if "fantasy" in g_lower or "whfrp" in g_lower or "wfrp" in g_lower or "warhammer fantasy" in g_lower:
        allowed_game_tools = whfrp_tools
    elif "40k" in g_lower or "40,000" in g_lower or "warhammer 40k" in g_lower:
        allowed_game_tools = w40k_tools
    elif "necromunda" in g_lower:
        allowed_game_tools = necro_tools
    elif "netepic" in g_lower or "epic 40,000" in g_lower:
        allowed_game_tools = netepic_tools
    elif "netea" in g_lower or "armageddon" in g_lower:
        allowed_game_tools = netea_tools
    else:
        allowed_game_tools = w40k_tools

    filtered = []
    for t in _TOOLS:
        t_name = t.get("name")
        if t_name in forbidden_tools:
            continue
        if not _tool_allowed_for_role(t_name, role, from_web=from_web):
            continue
        if t_name in all_game_specific:
            if t_name in allowed_game_tools:
                filtered.append(t)
        else:
            filtered.append(t)

    return filtered


def set_current_game(game: str) -> None:
    path = config.data_path("current_game.json")
    try:
        config.atomic_write(path, json.dumps({"game": game}))
    except Exception as e:
        print(f"[brain] Error saving current game: {e}")


_last_roll_result = "0"
# What the dice actually showed, so the eye can draw the faces rather than a
# number: (kind, symbols, per-symbol detail, index of the result being applied).
_last_roll_faces: tuple = ("d6", (), (), -1)
_roll_lock = threading.Lock()


def _set_roll_result(val: int | str, kind: str = "d6", faces=(), detail=(),
                     chosen: int = -1) -> None:
    """Thread-safe setter for the last dice roll result and its faces."""
    global _last_roll_result, _last_roll_faces
    with _roll_lock:
        _last_roll_result = str(val)
        _last_roll_faces = (kind, tuple(faces), tuple(detail), int(chosen))

def _get_roll_result() -> str:
    """Thread-safe getter for the last dice roll result."""
    with _roll_lock:
        return _last_roll_result


def _get_roll_faces() -> tuple:
    """Thread-safe getter for the faces of the last roll."""
    with _roll_lock:
        return _last_roll_faces

def _trigger_dice_effects(display_val: int | str | None = None) -> None:
    try:
        from core import sfx as _sfx
        _sfx.play("dice_roll")
    except Exception as e:
        print(f"[brain] SFX play failed: {e}")

    try:
        val = display_val if display_val is not None else _get_roll_result()
        kind, faces, detail, chosen = _get_roll_faces()
        from core import display as _display
        _display.start_die_roll(val, kind=kind, faces=faces, detail=detail,
                                chosen=chosen)
    except Exception as e:
        print(f"[brain] Display roll failed: {e}")

    # Let the dice land before the skull starts talking over them. The throw
    # plus its settle is ~1.6s; the result then stays up on its own.
    import time as _time
    _time.sleep(1.7)


def _simulate_necromunda(dice_type: str, count: int, target: int | None = None) -> str:
    """Roll Necromunda Skirmish dice.

    The dice themselves live in ``games.necromunda.dice``, which records what the
    2026 core rulebook actually prints about each one and what it does not, so
    the faces are declared data rather than numbers buried in here.

    Injury dice changed with the edition and are the reason this was rewritten.
    The results are now Injured / Serious Injury / Out of Action -- "Flesh
    Wound" appears nowhere in the new book -- and the roll is a CHOICE: the
    attacker rolls one die per point of the weapon's Lethality and applies one
    of them. Tallying every die, as this did before, answers a question the rule
    does not ask.
    """
    from games.necromunda import dice as necro_dice

    count = max(1, count)
    details: list[str] = []
    display_val = "0"
    kind = (dice_type or "d6").strip().lower().replace(" ", "_")
    if kind == "ammo":
        kind = "firepower"      # the ammo die is the firepower die; see intents._DICE_ALIASES
    # What the eye draws: the symbol on each dice, plus whatever that symbol
    # needs (an arrow's direction, a pip count) and which dice is the answer.
    face_kind, symbols, face_detail, chosen = "d6", [], [], -1

    if kind == "firepower":
        result = necro_dice.firepower(count)
        details.append(f"Firepower dice ({count}): {', '.join(result['faces'])}")
        details.append(f"Shots: {result['shots']}")
        # In this edition the ammo symbol does not by itself empty the weapon:
        # the Ammo (X+) trait's own D6 does that. The symbol matters when that
        # D6 has already failed, and the two together jam the weapon for the
        # rest of the battle (Ammo (X+), p161).
        if result["ammo_checks"]:
            details.append(
                f"{result['ammo_checks']} ammo symbol(s) rolled. If the weapon's "
                "Ammo (X+) roll also failed, it jams and is out for the battle.")
        else:
            details.append("No ammo symbols rolled.")
        display_val = str(result["shots"])
        face_kind = "firepower"
        symbols = [necro_dice.face_symbol("firepower", f) for f in result["faces"]]
        face_detail = [None] * len(symbols)

    elif kind == "injury":
        result = necro_dice.injury(count)
        details.append(f"Injury dice ({count}): {', '.join(result['faces'])}")
        if count > 1:
            details.append(
                "The attacking player selects ONE of these results to apply. "
                f"Most severe available: {result['most_severe']}; least severe: "
                f"{result['least_severe']}.")
        display_val = {"Injured": "INJ", "Serious Injury": "SI",
                       "Out of Action": "OOA"}[result["most_severe"]]
        face_kind = "injury"
        symbols = [necro_dice.face_symbol("injury", f) for f in result["faces"]]
        face_detail = [None] * len(symbols)
        # Ring the worst result available: it is the one the attacker will take.
        chosen = result["faces"].index(result["most_severe"])

    elif kind == "scatter":
        result = necro_dice.scatter(count)
        shown = [f"{f} ({necro_dice.bearing_name(b)})" if f != "Hit"
                 else f"Hit ({necro_dice.bearing_name(b)})"
                 for f, b in zip(result["faces"], result["bearings"])]
        details.append(f"Scatter dice ({count}): {', '.join(shown)}")
        if result["hits"]:
            details.append(
                f"{result['hits']} Hit symbol(s) - the template stays where it is "
                "(the symbol also carries an arrow if a direction is needed).")
        display_val = str(result["hits"]) if result["hits"] else "DIR"
        face_kind = "scatter"
        symbols = [necro_dice.face_symbol("scatter", f) for f in result["faces"]]
        face_detail = list(result["bearings"])  # the bearing each arrow points

    elif kind == "d66":
        rolls = necro_dice.d66(count)
        details.append(f"D66 ({count}): {', '.join(map(str, rolls))}")
        display_val = str(rolls[0])
        face_kind = "num"
        symbols = ["num"] * len(rolls)
        face_detail = [str(r) for r in rolls]

    elif kind == "d3":
        rolls = necro_dice.d3(count)
        details.append(f"D3 ({count}): {', '.join(map(str, rolls))}")
        display_val = str(rolls[0] if count == 1 else sum(rolls))
        face_kind = "num"
        symbols = ["num"] * len(rolls)
        face_detail = [str(r) for r in rolls]

    else:
        rolls = necro_dice.d6(count)
        details.append(f"D6 ({count}): {', '.join(map(str, rolls))}")
        if target is not None:
            passed = sum(1 for r in rolls if r >= target)
            details.append(f"Successes ({target}+): {passed} passed, "
                           f"{count - passed} failed")
            display_val = str(passed)
        else:
            display_val = str(rolls[0] if count == 1 else sum(rolls))
        face_kind = "d6"
        symbols = ["pip"] * len(rolls)
        face_detail = list(rolls)

    _set_roll_result(display_val, face_kind, symbols, face_detail, chosen)
    return "\n".join(details)


def _simulate_standard_dice(count: int, sides: int, target: int | None = None) -> str:
    import random
    display_val = "0"
    rolls = [random.randint(1, sides) for _ in range(count)]
    total = sum(rolls)
    details = [f"Rolled {count}d{sides}: {', '.join(map(str, rolls))} (Total: {total})"]
    if target is not None:
        successes = sum(1 for r in rolls if r >= target)
        details.append(f"Successes ({target}+): {successes} passed, {count - successes} failed")
        display_val = str(successes)
    else:
        if count == 1:
            display_val = str(rolls[0])
        else:
            display_val = str(total)

    # A six-sided dice has pips to draw; anything else shows its number.
    if sides == 6:
        _set_roll_result(display_val, "d6", ["pip"] * len(rolls), list(rolls))
    else:
        _set_roll_result(display_val, "num", ["num"] * len(rolls),
                         [str(r) for r in rolls])
    return "\n".join(details)


def _simulate_epic_dice(
    system: str,
    roll_type: str,
    count: int,
    to_hit: int | None = None,
    save_on: int | None = None,
    tsm: int = 0,
    macro_weapon: bool = False,
    reinforced_armour: bool = False,
    caf: int = 0,
    opponent_caf: int = 0,
    morales: int | None = None,
    opponent_count: int | None = None,
) -> str:
    import random
    display_val = "0"
    details = []

    def roll_d6(n: int) -> list[int]:
        return [random.randint(1, 6) for _ in range(n)]

    if roll_type == "shooting":
        rolls = roll_d6(count)
        details.append(f"{system} Shooting Roll ({count} dice): {', '.join(map(str, rolls))}")
        
        hit_count = 0
        hit_rolls = []
        if to_hit is not None:
            for r in rolls:
                if system == "NetEpic" and r == 1:
                    hit_rolls.append(f"{r} (Miss)")
                elif r >= to_hit:
                    hit_rolls.append(f"{r} (Hit)")
                    hit_count += 1
                else:
                    hit_rolls.append(str(r))
            details.append(f"To-Hit rolls: {', '.join(hit_rolls)} -> {hit_count} Hit(s) scored (needing {to_hit}+)")
        else:
            hit_count = count
            details.append(f"Assuming all {count} attack(s) hit.")

        display_val = str(hit_count)

        if hit_count == 0:
            _set_roll_result(display_val)
            return "\n".join(details)

        if save_on is not None:
            details.append(f"\nResolving {hit_count} Save(s) (needing {save_on}+):")
            
            if system == "NetEpic":
                save_rolls = roll_d6(hit_count)
                save_results = []
                passed = 0
                for r in save_rolls:
                    mod_roll = r + tsm
                    if mod_roll >= save_on:
                        save_results.append(f"{r} modified to {mod_roll} (Pass)")
                        passed += 1
                    else:
                        save_results.append(f"{r} modified to {mod_roll} (Fail)")
                tsm_str = f" with TSM {tsm}" if tsm != 0 else ""
                details.append(f"Save rolls{tsm_str}: {', '.join(save_results)}")
                details.append(f"Summary: {passed} passed, {hit_count - passed} failed.")
                display_val = str(hit_count - passed)
                
            elif system == "NetEA":
                if macro_weapon:
                    if reinforced_armour:
                        save_rolls = roll_d6(hit_count)
                        passed = sum(1 for r in save_rolls if r >= save_on)
                        details.append(f"Macro-Weapon vs Reinforced Armour (no rerolls allowed): {', '.join(map(str, save_rolls))}")
                        details.append(f"Summary: {passed} passed, {hit_count - passed} failed.")
                        display_val = str(hit_count - passed)
                    else:
                        details.append("Macro-Weapon hits target without Reinforced Armour -> No saves allowed! Target takes full damage.")
                        display_val = str(hit_count)
                else:
                    save_rolls = roll_d6(hit_count)
                    passed = 0
                    failed_rolls = []
                    save_results = []
                    
                    for r in save_rolls:
                        if r >= save_on:
                            save_results.append(f"{r} (Pass)")
                            passed += 1
                        else:
                            save_results.append(f"{r} (Fail)")
                            failed_rolls.append(r)
                            
                    details.append(f"Initial Save rolls: {', '.join(save_results)}")
                    
                    if reinforced_armour and failed_rolls:
                        rerolls = roll_d6(len(failed_rolls))
                        new_passed = sum(1 for r in rerolls if r >= save_on)
                        passed += new_passed
                        reroll_results = [f"{r} (Pass)" if r >= save_on else f"{r} (Fail)" for r in rerolls]
                        details.append(f"Reinforced Armour Rerolls: {', '.join(reroll_results)}")
                    
                    details.append(f"Summary: {passed} passed, {hit_count - passed} failed.")
                    display_val = str(hit_count - passed)

    elif roll_type == "combat_resolution":
        if system == "NetEpic":
            rolls_a = roll_d6(count if count > 1 else 2)
            score_a = sum(rolls_a) + caf
            opp_d = opponent_count if opponent_count is not None else 2
            rolls_b = roll_d6(opp_d)
            score_b = sum(rolls_b) + opponent_caf
            
            details.append("NetEpic Close Combat Resolution:")
            details.append(f"- Attacker rolled {len(rolls_a)}D6: {', '.join(map(str, rolls_a))} + CAF {caf} = Total {score_a}")
            details.append(f"- Defender rolled {opp_d}D6: {', '.join(map(str, rolls_b))} + CAF {opponent_caf} = Total {score_b}")
            
            if score_a > score_b:
                details.append("Result: Attacker wins! Defender stand is automatically removed (no saves allowed).")
            elif score_b > score_a:
                details.append("Result: Defender wins! Attacker stand is automatically removed (no saves allowed).")
            else:
                details.append("Result: Tie! Both stands remain engaged until the next round.")
            display_val = str(score_a)
                
        elif system == "NetEA":
            details.append("NetEA Assault Result Roll Resolution:")
            rolls_a = roll_d6(count)
            details.append(f"Attacker attacks ({count} dice): {', '.join(map(str, rolls_a))}")
            hits_a = 0
            if to_hit is not None:
                hits_a = sum(1 for r in rolls_a if r >= to_hit)
                details.append(f"Attacker hits ({to_hit}+): {hits_a}")
            if opponent_count is not None:
                rolls_b = roll_d6(opponent_count)
                details.append(f"Defender attacks ({opponent_count} dice): {', '.join(map(str, rolls_b))}")
                if to_hit is not None:
                    hits_b = sum(1 for r in rolls_b if r >= to_hit)
                    details.append(f"Defender hits ({to_hit}+): {hits_b}")
            display_val = str(hits_a) if to_hit is not None else str(sum(rolls_a))

    elif roll_type == "save":
        save_rolls = roll_d6(count)
        details.append(f"{system} Save Roll ({count} dice): {', '.join(map(str, save_rolls))}")
        passed = 0
        if save_on is not None:
            if system == "NetEpic":
                save_results = []
                for r in save_rolls:
                    mod_roll = r + tsm
                    if mod_roll >= save_on:
                        save_results.append(f"{r} modified to {mod_roll} (Pass)")
                        passed += 1
                    else:
                        save_results.append(f"{r} modified to {mod_roll} (Fail)")
                tsm_str = f" with TSM {tsm}" if tsm != 0 else ""
                details.append(f"Results{tsm_str}: {', '.join(save_results)}")
            elif system == "NetEA":
                failed_rolls = []
                save_results = []
                for r in save_rolls:
                    if r >= save_on:
                        save_results.append(f"{r} (Pass)")
                        passed += 1
                    else:
                        save_results.append(f"{r} (Fail)")
                        failed_rolls.append(r)
                details.append(f"Initial results: {', '.join(save_results)}")
                if reinforced_armour and not macro_weapon and failed_rolls:
                    rerolls = roll_d6(len(failed_rolls))
                    new_passed = sum(1 for r in rerolls if r >= save_on)
                    passed += new_passed
                    reroll_results = [f"{r} (Pass)" if r >= save_on else f"{r} (Fail)" for r in rerolls]
                    details.append(f"Reinforced Armour Rerolls: {', '.join(reroll_results)}")
            details.append(f"Summary: {passed} passed, {count - passed} failed.")
            display_val = str(passed)
        else:
            if count == 1:
                display_val = str(save_rolls[0])
            else:
                display_val = str(sum(save_rolls))

    elif roll_type == "morale":
        rolls = roll_d6(count)
        details.append(f"{system} Morale Test ({count} dice): {', '.join(map(str, rolls))}")
        if morales is not None:
            passed = 0
            results = []
            for r in rolls:
                if system == "NetEpic" and r == 1:
                    results.append(f"{r} (Fail)")
                elif r >= morales:
                    results.append(f"{r} (Pass)")
                    passed += 1
                else:
                    results.append(f"{r} (Fail)")
            details.append(f"Results (needing {morales}+): {', '.join(results)}")
            details.append(f"Summary: {passed} passed, {count - passed} failed.")
            display_val = str(passed)
        else:
            if count == 1:
                display_val = str(rolls[0])
            else:
                display_val = str(sum(rolls))

    _set_roll_result(display_val)
    return "\n".join(details)



def _tool_web_search(i):
    query = i.get("query", "")
    print(f"[skull] Searching: {query}")
    from core import display
    display.start_web_search()
    try:
        return _search.web_search(query)
    finally:
        display.stop_web_search()

def _tool_news_search(i):
    query = i.get("query", "")
    print(f"[skull] Searching news: {query}")
    from core import display
    display.start_news_fetch()
    try:
        return _search.news_search(query)
    finally:
        display.stop_news_fetch()









def _tool_whfrp_rules(i):
    query = i.get("query", "")
    print(f"[skull] Looking up WFRP 4E rules: {query}")
    from core import display
    display.start_rules_lookup()
    try:
        return _search.whfrp_rules(query)
    finally:
        display.stop_rules_lookup()


def _tool_roll_whfrp_dice(i):
    import random
    die_type = i.get("die_type", "d100")
    count = max(1, int(i.get("count", 1)))
    characteristic = i.get("characteristic")
    modifier = int(i.get("modifier", 0))
    label = i.get("label", "")

    if die_type == "d100":
        rolls = [random.randint(1, 100) for _ in range(count)]
        lines = []
        for roll in rolls:
            prefix = f"{label}: " if label else ""
            if characteristic is not None:
                effective = max(1, min(100, int(characteristic) + modifier))
                sl_raw = (effective // 10) - (roll // 10)
                if roll <= effective:
                    outcome = f"SUCCESS (SL +{sl_raw})"
                else:
                    outcome = f"FAILURE (SL {sl_raw})"
                mod_str = f" (modified {effective})" if modifier != 0 else ""
                lines.append(f"{prefix}Rolled {roll} vs {characteristic}{mod_str} \u2192 {outcome}")
            else:
                lines.append(f"{prefix}Rolled {roll}")
        return "\n".join(lines)
    elif die_type == "d10":
        rolls = [random.randint(1, 10) for _ in range(count)]
        return f"d10 \u00d7 {count}: {rolls} (total {sum(rolls)})"
    elif die_type == "d6":
        rolls = [random.randint(1, 6) for _ in range(count)]
        return f"d6 \u00d7 {count}: {rolls} (total {sum(rolls)})"
    elif die_type == "d4":
        rolls = [random.randint(1, 4) for _ in range(count)]
        return f"d4 \u00d7 {count}: {rolls} (total {sum(rolls)})"
    return f"Unknown die type: {die_type}"


def _tool_start_campaign(i):
    from games.wfrp import campaign as _campaign
    name = i.get("campaign_name", "").strip()
    if not name:
        return "Error: campaign_name is required."
    existing = _campaign.load_campaign(name)
    if existing:
        summary = _campaign.campaign_summary(existing)
        return f"Resumed existing campaign.\n{summary}"
    char_name = i.get("character_name", "")
    char_race = i.get("character_race", "")
    char_career = i.get("character_career", "")
    characters = []
    if char_name:
        characters.append({
            "name": char_name,
            "race": char_race,
            "career": char_career,
            "characteristics": {},
            "wounds": {"max": 0, "current": 0},
            "fate": {"total": 0, "current": 0},
            "fortune": {"total": 0, "current": 0},
            "skills": [],
            "talents": [],
            "xp": 0,
        })
    data = _campaign.new_campaign(
        name=name,
        adventure=i.get("adventure", name),
        characters=characters,
    )
    summary = _campaign.campaign_summary(data)
    return f"New campaign created.\n{summary}"


def _tool_list_campaigns(i):
    from games.wfrp import campaign as _campaign
    campaigns = _campaign.list_campaigns()
    if not campaigns:
        return "No campaigns saved. Use start_campaign to begin a new one."
    lines = []
    for c in campaigns:
        chars = ", ".join(c["characters"]) if c["characters"] else "no characters recorded"
        adv = f" | {c['adventure']}" if c.get("adventure") else ""
        modified = c["last_modified"][:10] if c.get("last_modified") else ""
        lines.append(f"  {c['name']}{adv} | Characters: {chars} | Last played: {modified}")
    return "Saved campaigns:\n" + "\n".join(lines)


def _tool_get_campaign_state(i):
    from games.wfrp import campaign as _campaign
    active = _campaign.get_active_campaign()
    if not active:
        return "No active campaign. Use start_campaign to begin or resume one."
    return _campaign.campaign_summary(active)


def _tool_save_campaign_state(i):
    from games.wfrp import campaign as _campaign
    active = _campaign.get_active_campaign()
    if not active:
        return "No active campaign. Use start_campaign first."
    note = i.get("note", "").strip()
    field = i.get("field", "").strip()
    value = i.get("value", "").strip()
    if note:
        _campaign.add_session_note(note)
    if field and value:
        _campaign.update_field(field, value)
    if not note and not field:
        _campaign.save_campaign()
    return f"Campaign '{active['name']}' saved."


def _tool_roll_character_stats(i):
    from games.wfrp import campaign as _campaign
    race_input = i.get("race", "human").strip()
    race_key = _campaign.resolve_race(race_input)
    if not race_key:
        valid = ", ".join(sorted({v["display"] for v in _campaign.RACIAL_DATA.values()}))
        return f"Unknown race '{race_input}'. Valid races: {valid}"
    char_block = _campaign.roll_characteristics(race_key)
    summary = _campaign.format_characteristics_for_speech(char_block)
    # Store the pending block in process memory so save_character can reference it
    _PENDING_CHAR_BLOCKS[race_key] = char_block
    return summary


def _tool_save_character(i):
    from games.wfrp import campaign as _campaign
    active = _campaign.get_active_campaign()
    if not active:
        return "No active campaign. Use start_campaign first, then save_character."
    name = i.get("name", "").strip()
    if not name:
        return "Error: character name is required."
    race_input = i.get("race", "").strip()
    race_key = _campaign.resolve_race(race_input) if race_input else None
    racial = _campaign.RACIAL_DATA.get(race_key, {}) if race_key else {}
    char = {
        "name": name,
        "race": i.get("race", ""),
        "career": i.get("career", ""),
        "career_level": i.get("career_level", ""),
        "characteristics": i.get("characteristics", {}),
        "wounds": {
            "max": i.get("wounds_max", 0),
            "current": i.get("wounds_max", 0),
        },
        "fate": {
            "total": i.get("fate", racial.get("fate", 0)),
            "current": i.get("fate", racial.get("fate", 0)),
        },
        "fortune": {
            "total": i.get("fortune", racial.get("fortune", 0)),
            "current": i.get("fortune", racial.get("fortune", 0)),
        },
        "resilience": i.get("resilience", racial.get("resilience", 0)),
        "resolve": i.get("resolve", racial.get("resolve", 0)),
        "move": i.get("move", racial.get("move", 4)),
        "skills": i.get("skills", []),
        "talents": i.get("talents", []),
        "trappings": i.get("trappings", []),
        "age": i.get("age", None),
        "height": i.get("height", ""),
        "eye_color": i.get("eye_color", ""),
        "hair_color": i.get("hair_color", ""),
        "money": i.get("money", {"gc": 0, "ss": 0, "bp": 0}),
        "ambitions": i.get("ambitions", {"short": "", "long": "", "party": ""}),
        "ten_questions": i.get("ten_questions", {
            "origin": "", "family": "", "childhood": "", "why_leave": "", "friends": "",
            "desire": "", "memories": "", "religion": "", "loyalty": "", "secret": ""
        }),
        "xp": i.get("xp", 0),
        "xp_spent": i.get("xp_spent", 0),
        "doomed": i.get("doomed", ""),
        "star_sign": i.get("star_sign", ""),
        "motivation": i.get("motivation", ""),
    }
    _campaign.upsert_character(char)
    return (f"Character '{name}' saved to campaign '{active['name']}'. "
            f"Race: {char['race']}, Career: {char['career']}, "
            f"Wounds: {char['wounds']['max']}, Fate: {char['fate']['total']}.")


def _tool_roll_random_talent(i):
    from games.wfrp import campaign as _campaign
    count = int(i.get("count", 1))
    return _campaign.roll_random_talent(count)


def _tool_get_species_info(i):
    from games.wfrp import campaign as _campaign
    race_input = i.get("race", "human").strip()
    race_key = _campaign.resolve_race(race_input)
    if not race_key:
        return f"Unknown race '{race_input}'."
    return _campaign.get_species_info(race_key)


# Temporary in-process store for rolled characteristic blocks between tool calls
_PENDING_CHAR_BLOCKS: dict = {}





def _tool_get_weather(i):
    import urllib.parse
    import urllib.request
    import json
    
    loc_arg = str(i.get("location", "") or "").strip()
    is_local_query = not loc_arg or loc_arg.lower() in ("here", "local", "current", "my location", "current location")

    if is_local_query:
        ip_loc = _search.get_ip_location()
        if ip_loc:
            lat, lon, display_name = ip_loc
            print(f"[skull] Defaulting weather to local IP location: {display_name} ({lat}, {lon})...")
            return f"Weather for {display_name}:\n" + _search.get_weather(lat, lon)
        loc_str = str(getattr(config, "OWNER_LOCATION", "") or "").strip()
    else:
        loc_str = loc_arg

    if not loc_str:
        return "Could not determine local IP location and no location argument was provided."
    
    # Try queries: full string, before comma, and if multiple words without comma, try all words except last or first word
    queries = [loc_str]
    if "," in loc_str:
        queries.append(loc_str.split(",")[0].strip())
    words = loc_str.split()
    if len(words) > 1:
        queries.append(" ".join(words[:-1]))
        queries.append(words[0])

    hint = ""
    if "," in loc_str:
        hint = loc_str.split(",")[1].strip().lower()
    elif len(words) > 1:
        hint = words[-1].strip().lower()

    print(f"[skull] Geocoding location: {loc_str}...")
    res = None
    try:
        for q in queries:
            url = f"https://geocoding-api.open-meteo.com/v1/search?name={urllib.parse.quote(q)}&count=10"
            req = urllib.request.Request(url, headers={"User-Agent": "Omega7/1.0"})
            try:
                with urllib.request.urlopen(req, timeout=5) as resp:
                    data = json.loads(resp.read().decode())
                    results = data.get("results", [])
                    if not results:
                        continue
                    if hint:
                        for r in results:
                            admin = (r.get("admin1") or "").lower()
                            country = (r.get("country") or "").lower()
                            code = (r.get("country_code") or "").lower()
                            if hint == admin or hint in admin or hint == country or hint == code:
                                res = r
                                break
                    if not res:
                        res = results[0]
                    break
            except Exception:
                continue

        if not res:
            return f"Could not geocode location '{loc_str}'. Please check the city name."

        lat = float(res["latitude"])
        lon = float(res["longitude"])
        name = res.get("name", loc_str)
        region = res.get("admin1", "")
        country = res.get("country", "")
        display_name = f"{name}"
        if region:
            display_name += f", {region}"
        elif country:
            display_name += f", {country}"
            
        print(f"[skull] Fetching weather for {display_name}...")
        return f"Weather for {display_name}:\n" + _search.get_weather(lat, lon)
    except Exception as e:
        return f"Error resolving location: {e}"

def _tool_set_volume(i):
    from core import audio
    level = str(i.get("level", "+10")).strip()
    return audio.set_system_volume(level)


def _tool_get_volume(i):
    from core import audio
    return audio.describe_volume()

def _tool_bluetooth_scan(i):
    from core import bluetooth_ctrl
    from core import display as _display
    _display.start_noosphere_scan()
    try:
        print("[skull] Scanning for Bluetooth devices...")
        devices = bluetooth_ctrl.scan()
        if not devices:
            result = "No Bluetooth devices found nearby."
        else:
            lines = [f"{idx + 1}. {d['name']}" for idx, d in enumerate(devices)]
            result = "Nearby Bluetooth devices:\n" + "\n".join(lines)
        print(f"[skull] {result}")
        return result
    finally:
        _display.stop_noosphere_scan()

def _tool_bluetooth_connect(i):
    from core import bluetooth_ctrl
    identifier = str(i.get("identifier", "")).strip()
    devices = bluetooth_ctrl.get_last_scan()
    
    # Auto-scan if cache is empty or if identifier is not in the cached scan
    if not devices or not _resolve_bt_device(identifier, devices):
        print(f"[skull] Refreshing Bluetooth scan for '{identifier}'...")
        devices = bluetooth_ctrl.scan(timeout=4)

    device = _resolve_bt_device(identifier, devices)
    if device is None:
        return f"Could not find '{identifier}' among nearby or paired Bluetooth devices."

    print(f"[skull] Connecting to {device['name']} ({device['mac']})...")
    success = bluetooth_ctrl.connect(device["mac"])
    return (
        f"Connected to {device['name']}. Music routes through the speaker via system audio; vocalizations remain on {config.SKULL_NAME}'s own output."
        if success
        else f"Failed to connect to {device['name']}. It may be powered off or out of range."
    )

def _tool_bluetooth_disconnect(i):
    from core import bluetooth_ctrl, config
    identifier = str(i.get("identifier", "all")).strip()
    success = bluetooth_ctrl.disconnect(identifier)
    return (
        f"Disconnected from Bluetooth speaker. Default system audio output restored to {config.SKULL_NAME}."
        if success
        else f"Could not disconnect from Bluetooth device '{identifier}'."
    )

def _tool_set_voice_output(i):
    from core import audio
    target = str(i.get("target", "internal")).strip()
    return audio.set_voice_target(target)

def _tool_get_bambu_status(i):
    from core import bambu_ctrl
    if not bambu_ctrl.get_monitor() or not bambu_ctrl.get_monitor().is_configured():
        return "The Bambu H2S printer is not configured. Ask the user to configure BAMBU_PRINTER_IP, BAMBU_PRINTER_SERIAL, and BAMBU_PRINTER_ACCESS_CODE in their .env file."
    
    report = bambu_ctrl.get_status_report()
    if report is None:
        return "The Bambu H2S printer is currently offline or unreachable. The skull is attempting to establish a background connection."
        
    gcode_state = report.get("gcode_state", "UNKNOWN")
    percent = report.get("percent", 0)
    remaining = report.get("remaining_minutes", 0)
    nozzle = report.get("nozzle_temp", 0.0)
    bed = report.get("bed_temp", 0.0)
    file = report.get("gcode_file", "")
    hms = report.get("hms", [])
    
    errs = f"Active HMS codes: {', '.join(hms)}" if hms else "No active errors."
    return (
        f"Bambu H2S 3D Printer Status:\n"
        f"- State: {gcode_state}\n"
        f"- Progress: {percent}%\n"
        f"- Remaining Time: {remaining} minutes\n"
        f"- Nozzle Temperature: {nozzle}°C\n"
        f"- Bed Temperature: {bed}°C\n"
        f"- Active File: {file}\n"
        f"- Diagnostic: {errs}"
    )

def _apply_bambu_printer_config(ip: str, serial: str, access_code: str) -> str:
    """Persist validated Bambu printer credentials and restart the monitor."""
    import time
    from core import config, bambu_ctrl

    # Save to disk .env file
    try:
        config.set_env_vars(
            {
                "BAMBU_PRINTER_IP": ip,
                "BAMBU_PRINTER_SERIAL": serial,
                "BAMBU_PRINTER_ACCESS_CODE": access_code,
            },
            drop_prefixes=("BAMBU_PRINTER_",),
        )
    except Exception as e:
        print(f"[brain] Warning: could not write printer config to .env: {e}")

    # Update in-memory config
    config.BAMBU_PRINTER_IP = ip
    config.BAMBU_PRINTER_SERIAL = serial
    config.BAMBU_PRINTER_ACCESS_CODE = access_code

    # Connect / restart monitor
    monitor = bambu_ctrl.get_monitor()
    if monitor:
        monitor.stop()

    new_monitor = bambu_ctrl.BambuMonitor()
    bambu_ctrl._monitor_instance = new_monitor
    new_monitor.start()

    time.sleep(2.5)

    if new_monitor.connected:
        return f"Successfully paired and connected to Bambu 3D printer at {ip} (Serial: {serial}). Print telemetry monitoring is active."
    return (
        f"Updated printer credentials (IP: {ip}, Serial: {serial}), but background connection timed out. "
        "Verify the printer is powered on and connected to the local network."
    )


def _tool_connect_bambu_printer(i):
    import ipaddress
    import re

    raw_ip = str(i.get("ip_address", "") or "").strip()
    raw_serial = str(i.get("serial_number", "") or "").strip()
    raw_access = str(i.get("access_code", "") or "").strip()

    # Parse and normalize spoken IP address
    ip = raw_ip
    if ip:
        ip = ip.lower().replace(" dot ", ".").replace(" point ", ".").replace("dot", ".").replace("point", ".")
        ip = re.sub(r"\s*\.\s*", ".", ip)
        ip = re.sub(r"\s+", "", ip)
        match = re.search(r"\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}", ip)
        if match:
            ip = match.group(0)

    # Parse and normalize serial & access code
    serial = raw_serial
    if serial:
        serial = re.sub(r"[\s\-\,]+", "", serial).upper()

    access_code = raw_access
    if access_code:
        access_code = re.sub(r"[\s\-\,]+", "", access_code).lower()

    # Sequential step-by-step prompts:
    if not ip:
        return (
            "Step 1 of 3: The IP address is missing. Ask the user ONLY for the 3D printer's IP address "
            "(e.g., 'What is the IP address of the 3D printer?'). Do NOT ask for the serial number or access code yet."
        )
    try:
        ip = str(ipaddress.IPv4Address(ip))
    except ValueError:
        return f"Invalid printer IP address '{raw_ip}'. Please provide a valid IPv4 address."
    if not serial:
        return (
            f"Step 2 of 3: IP address received ({ip}). Confirm the IP address ({ip}) to the user, and ask ONLY "
            f"for the printer's Serial Number (e.g., 'Recorded IP address {ip}. What is the Serial Number of the printer?'). "
            f"Do NOT ask for the access code yet."
        )
    if not re.fullmatch(r"[A-Z0-9]{6,32}", serial):
        return "Invalid printer serial number format. Expected 6-32 letters and digits."
    if not access_code:
        return (
            f"Step 3 of 3: IP address ({ip}) and Serial Number ({serial}) received. Confirm the Serial Number ({serial}) "
            f"to the user, and ask ONLY for the printer's Access Code from the touchscreen (e.g., 'Recorded Serial Number {serial}. "
            f"Finally, what is the printer's Access Code?')."
        )
    if not re.fullmatch(r"[a-z0-9]{6,32}", access_code):
        return "Invalid printer access code format. Expected 6-32 alphanumeric characters."

    if not _current_turn_from_web and _CONFIRM_ACTION_CB:
        return _CONFIRM_ACTION_CB(
            "connect_bambu_printer",
            json.dumps({"ip": ip, "serial": serial, "access_code": access_code}),
        )
    return _apply_bambu_printer_config(ip, serial, access_code)



def _tool_set_display_rotation(i):
    import pathlib
    from core import config, display

    delta = i.get("fine_rotation_delta")
    exact = i.get("fine_rotation_exact")
    quad = i.get("rotation_quadrant")

    current_fine = config.DISPLAY_FINE_ROTATION
    current_rot = config.DISPLAY_ROTATION

    if exact is not None:
        new_fine = float(exact)
    elif delta is not None:
        new_fine = current_fine + float(delta)
    else:
        new_fine = current_fine

    if quad is not None:
        new_rot = int(quad)
    else:
        new_rot = current_rot

    # Save to .env
    try:
        config.set_env_vars({"DISPLAY_FINE_ROTATION": f"{new_fine:.1f}", "DISPLAY_ROTATION": f"{new_rot}"})
    except Exception as e:
        print(f"[brain] Warning: could not write display config to .env: {e}")

    # Update in-memory config (immediately affects next rendered frame!)
    config.DISPLAY_FINE_ROTATION = new_fine
    config.DISPLAY_ROTATION = new_rot

    # Keep alignment grid active for 60 seconds so user sees rotation live
    display.start_alignment_display(60.0)

    return f"Eye display alignment updated: Fine Rotation offset set to {new_fine:.1f}° (Hardware Rotation: {new_rot}°). Alignment UP arrow is active and re-aligned live."


def _tool_show_display_alignment(i):
    dur = float(i.get("duration_seconds", 60.0))
    from core import display
    display.start_alignment_display(dur)
    return (
        f"Alignment mode activated on the hardware eye display for {dur} seconds. "
        f"A green UP arrow (▲) pointing towards 12 o'clock (top of the display) is now shown. "
        f"The user can look at the display and dictate adjustments e.g. 'rotate 15 degrees clockwise'."
    )


def _tool_set_audio_sensitivity(i):
    import pathlib
    from core import config

    level = str(i.get("sensitivity_level", "") or "").lower().strip()
    raw_rms = i.get("silence_threshold")

    current_rms = config.SILENCE_THRESHOLD

    if level in ("high", "more", "sensitive"):
        new_rms = max(200, current_rms - 200)
    elif level in ("low", "less", "quiet", "noise"):
        new_rms = min(1500, current_rms + 200)
    elif level == "medium":
        new_rms = 500
    elif raw_rms is not None:
        new_rms = int(raw_rms)
    else:
        new_rms = current_rms

    # Save to .env
    try:
        config.set_env_vars({"SILENCE_THRESHOLD": f"{new_rms}"})
    except Exception as e:
        print(f"[brain] Warning: could not write SILENCE_THRESHOLD to .env: {e}")

    config.SILENCE_THRESHOLD = new_rms

    return f"Microphone audio recording sensitivity updated: SILENCE_THRESHOLD set to {new_rms} RMS."


def _tool_set_wake_word_sensitivity(i):
    """Deferred to config, which the spoken intent in main.py also calls.

    Most of these requests never reach here: intents.wake_sensitivity matches them
    before the model is consulted, precisely because this tool would be narrated
    rather than called. This remains for the phrasings the matcher does not catch.
    """
    from core import config

    level = str(i.get("sensitivity_level", "") or "").lower().strip()
    raw = i.get("wake_word_threshold")
    # The tool's vocabulary is wider than the matcher's; map the extras it accepts.
    if level in ("quiet", "noise", "false_positives"):
        level = "low"
    return config.adjust_wake_word_sensitivity(
        direction=None,
        threshold=float(raw) if raw is not None else None,
        level=level or None,
    )



def _apply_cast_target(device_name: str, enabled: bool) -> str:
    from core import config

    try:
        config.set_env_vars(
            {
                "GOOGLE_HOME_DEVICE": f"'{device_name}'",
                "CAST_ENABLED": "true" if enabled else "false",
            }
        )
    except Exception as e:
        print(f"[brain] Warning: could not write cast config to .env: {e}")

    config.GOOGLE_HOME_DEVICE = device_name
    config.CAST_ENABLED = bool(enabled)

    state_str = "enabled" if enabled else "disabled"
    return f"Audio casting updated: Target device set to '{device_name}' ({state_str})."


def _tool_set_cast_target(i):
    from core import config

    device = str(i.get("device_name", "") or "").strip()
    if device and (
        len(device) > 80
        or any(ch in device for ch in ("\n", "\r", "\x00", "'", '"', "`", "$", ";"))
    ):
        return "Invalid cast device name: contains disallowed characters or exceeds 80 characters."
    enabled = i.get("enabled")

    new_device = device or config.GOOGLE_HOME_DEVICE
    new_enabled = bool(enabled) if enabled is not None else bool(config.CAST_ENABLED)

    if not _current_turn_from_web and _CONFIRM_ACTION_CB:
        return _CONFIRM_ACTION_CB(
            "set_cast_target",
            json.dumps({"device_name": new_device, "enabled": new_enabled}),
        )
    return _apply_cast_target(new_device, new_enabled)

def _tool_remember_fact(i):
    return _memory.remember(str(i.get("fact", "")).strip())

def _tool_forget_fact(i):
    return _memory.forget(str(i.get("query", "")).strip())

def _tool_update_fact(i):
    return _memory.update(str(i.get("query", "")).strip(), str(i.get("new_fact", "")).strip())

def _tool_set_reminder(i):
    message = str(i.get("message", "")).strip()
    delay = int(i.get("delay_seconds", 60))
    rid = _reminders.add(message, delay)
    mins, secs = divmod(delay, 60)
    human = f"{mins}m {secs}s" if mins else f"{secs}s"
    print(f"[brain] Reminder set: [{rid}] in {human} — {message!r}")
    return f"Reminder set (ID: {rid}). Will fire in {human}."

def _tool_list_reminders(i):
    items = _reminders.list_all()
    if not items:
        return "No active timers or reminders."
    return "\n".join(
        f"[{r['id']}] in {_reminders.format_remaining(r['fire_at'])}: {r['message']}"
        for r in items
    )

def _tool_cancel_reminder(i):
    rid = str(i.get("reminder_id", "")).strip()
    return f"Reminder [{rid}] cancelled." if _reminders.cancel(rid) else f"No reminder found with ID '{rid}'."

def _tool_acknowledge_reminders(i):
    from core import notices
    count = _reminders.acknowledge_all()
    held, missed = notices.acknowledge_all()
    print(f"[brain] Acknowledged {count} repeating reminder(s) and {len(held)} held notice(s)")
    parts = [f"Silenced {count} repeating alert(s)." if count else "No repeating alerts were active."]
    done = [n.text for n in held if n.kind != notices.MISSED]
    if done:
        parts.append("Also cleared: " + " ".join(done))
    if missed:
        parts.append("Withheld while silent mode was on (tell the user briefly): " + " | ".join(missed))
    return " ".join(parts)

def _tool_set_quiet_mode(i):
    enabled = bool(i.get("enabled", True))
    _quiet.set_silent(enabled)
    if config.get_personality_key() == "jax":
        return (
            "Quiet mode on! I'll stay nice and quiet until you call me."
            if enabled
            else "Quiet mode off! I'm back and ready to help!"
        )
    return (
        "Silent mode engaged. This unit will cease unprompted observations."
        if enabled
        else "Silent mode lifted. This unit will resume its periodic observations."
    )

def _tool_set_sleep_schedule(i):
    start_hour = int(i.get("start_hour", 0))
    end_hour = int(i.get("end_hour", 7))
    enabled = bool(i.get("enabled", True))
    _, _, summary = _quiet.set_sleep_schedule(start_hour, end_hour, enabled)
    return summary




def _tool_shift_mood(i):
    new_mood = _mood.set_mood(str(i.get("mood", "DUTIFUL")))
    _display.set_mood(new_mood)  # sync iris colour immediately
    return f"Disposition updated to {new_mood}."





def _tool_auspex_scan(i):
    print("[skull] Performing Noosphere Auspex scan...")
    from core import display as _display
    _display.start_noosphere_scan()
    try:
        from core import sfx as _sfx
        _sfx.play("scan_sweep")
        return _run_auspex_scan()
    except Exception as e:
        _display.stop_noosphere_scan()
        raise e









def _tool_set_spotify_volume(i):
    level = int(i.get("level", 50))
    from core import spotify_ctrl
    return spotify_ctrl.set_volume(level)

def _tool_adjust_spotify_volume(i):
    change = int(i.get("change", 0))
    from core import spotify_ctrl
    return spotify_ctrl.adjust_volume(change)

def _tool_get_spotify_current_track(i):
    from core import spotify_ctrl
    return spotify_ctrl.get_currently_playing()

def _tool_refresh_voice_cache(i):
    if _RELOAD_VOICE_CACHE_CB:
        return _RELOAD_VOICE_CACHE_CB()
    return "Voice refresh callback not registered."

def _tool_rebuild_sounds(i):
    import pathlib, shutil
    res_msg = ""
    if _RELOAD_VOICE_CACHE_CB:
        res_msg = _RELOAD_VOICE_CACHE_CB()
    else:
        cache_dir = pathlib.Path(f"models/phrase_cache/{config.get_personality_key()}")
        if cache_dir.exists():
            try:
                shutil.rmtree(cache_dir)
            except Exception as e:
                print(f"[brain] Voice cache removal warning: {e}")
        res_msg = "Spoken voice phrase cache cleared and reset for regeneration."

    print(f"[brain] Rebuilt speech phrases: {res_msg}")
    if config.get_personality_key() == "jax":
        return "Voice library and phrase cache cleared! Regenerating all phrases with my Golden Retriever voice now!"
    return f"Spoken voice phrases rebuilt successfully: {res_msg}"

def _tool_set_response_length(i):
    return _verbosity.set_mode(str(i.get("mode", "")))


def _tool_set_honorific(i):
    honorific = " ".join(str(i.get("honorific", "") or "").replace("\x00", "").split())[:40]
    if not honorific:
        return "Please specify a valid honorific."
    if not _current_turn_from_web and _CONFIRM_ACTION_CB:
        return _CONFIRM_ACTION_CB("set_honorific", honorific)
    return config.set_honorific(honorific)

def _call_maint_cb(cb, from_web: bool) -> str:
    try:
        return cb(from_web=from_web)
    except TypeError:
        return cb()


def _tool_self_update(i):
    if _SELF_UPDATE_CB:
        return _call_maint_cb(_SELF_UPDATE_CB, _current_turn_from_web)
    return "Self update callback not registered."

def _tool_reboot_system(i):
    if _REBOOT_CB:
        return _call_maint_cb(_REBOOT_CB, _current_turn_from_web)
    return "Reboot callback not registered."

def _tool_shutdown_system(i):
    if _SHUTDOWN_CB:
        return _call_maint_cb(_SHUTDOWN_CB, _current_turn_from_web)
    return "Shutdown callback not registered."


def _tool_switch_personality(i):
    target = str(i.get("personality", "")).strip().lower()
    # Normalize known variants
    if target in ("jack", "jacks", "jex", "jac", "jaxx", "retriever", "dog", "golden retriever"):
        target = "jax"
    elif target in ("omega7", "omega-7", "skull", "servoskull", "servo-skull"):
        target = "omega7"
    if target not in ("jax", "omega7"):
        return f"Unknown personality '{target}'. Valid options are 'jax' or 'omega7'."
    if not _current_turn_from_web and _CONFIRM_ACTION_CB:
        return _CONFIRM_ACTION_CB("switch_personality", target)
    if _SWITCH_PERSONALITY_CB:
        return _SWITCH_PERSONALITY_CB(target)
    return "Personality switch callback not registered."

def _tool_rotate_display(i):
    deg = float(i.get("degrees", 0.0))
    mode = str(i.get("mode", "relative")).lower()
    is_rel = (mode != "absolute")
    return config.set_display_rotation(deg, relative=is_rel)

def _tool_set_voice_wait_duration(i):
    sec = float(i.get("seconds", 3.0))
    return config.set_silence_duration(sec)

def _tool_cancel_printer_alerts(i):
    from core import bambu_ctrl, notices
    notices.clear(notices.PRINT_DONE, "printer alerts cancelled")
    notices.clear(notices.PRINT_ERROR, "printer alerts cancelled")
    monitor = bambu_ctrl.get_monitor()
    if monitor:
        monitor.cancel_repeater()
        return "Repeating 3D printer alerts have been successfully cancelled."
    return "Bambu monitor is not currently active."

def _tool_display_art(i):
    search_query = i.get("search_query", "")
    return _execute_display_art(search_query)

def _tool_capture_and_describe_surroundings(i):
    from core import camera
    return camera.capture_on_demand()

_BAD_IDENTITY_NAME = ("Invalid name: identity names may only contain letters, digits, spaces, hyphens "
                      "and apostrophes (40 characters at most). Nothing was changed.")


def _enrollment_requires_eye_code(name_val: str) -> bool:
    """True if enrolling `name_val` must be gated by the physical 4-digit eye code.

    Triggers whenever `name_val`:
      1. matches any configured owner name/alias (`is_owner_name`), OR
      2. already has a biometric profile in EITHER modality (face OR voice), OR
      3. has a database identity record with a non-guest role (e.g. 'owner'/'household').
    """
    if config.is_owner_name(name_val):
        return True
    try:
        row = db.get_identity(name_val)
        if row and (row.get("role") or "guest") != "guest":
            return True
    except Exception:
        pass
    try:
        from core import face_rec
        if face_rec.has_profile(name_val):
            return True
    except Exception:
        pass
    try:
        from core import speaker_id
        if speaker_id.has_profile(name_val):
            return True
    except Exception:
        pass
    return False


def _tool_register_face(i):
    name_val = config.canonical_identity_name(i.get("name", ""))
    if not name_val:
        return _BAD_IDENTITY_NAME
    from core import camera
    if _enrollment_requires_eye_code(name_val) and not _current_turn_from_web and _OVERWRITE_FACE_CB:
        return _OVERWRITE_FACE_CB(name_val)
    return camera.register_face(name_val)

def _tool_register_voice(i):
    name_val = config.canonical_identity_name(i.get("name", ""))
    if not name_val:
        return _BAD_IDENTITY_NAME
    from core import speaker_id
    if _enrollment_requires_eye_code(name_val) and not _current_turn_from_web and _OVERWRITE_VOICE_CB:
        return _OVERWRITE_VOICE_CB(name_val)
    return speaker_id.register_voice(name_val)

def _tool_play_idle_animation(i):
    dur = float(i.get("duration_seconds", 60.0))
    anim = i.get("animation_name")
    from core import display
    display.trigger_idle_animation(dur, anim)
    anim_str = anim if anim else "random"
    return f"Initiating cogitator screensaver sequence ({anim_str}) for {dur} seconds."

def _tool_purge_identity(i):
    name_val = config.canonical_identity_name(i.get("name", ""))
    if not name_val:
        return _BAD_IDENTITY_NAME
    # Deleting someone's face, voice and memory records is irreversible, so always
    # require explicit physical eye-code confirmation before purging.
    if _PURGE_IDENTITY_CB:
        return _PURGE_IDENTITY_CB(name_val)
    return _execute_purge_identity(name_val)

def _tool_get_daily_briefing(i):
    from core import display
    display.start_news_fetch()
    try:
        briefing = generate_daily_briefing()
        mark_daily_briefing_done()
        return briefing
    finally:
        display.stop_news_fetch()

def _tool_get_distance(i):
    from core import proximity
    return proximity.get_distance_summary()

def _tool_set_active_game(i: dict) -> str:
    game = str(i.get("game", "Warhammer 40k")).strip()
    set_current_game(game)
    try:
        from games import wfrp
        if game.lower() in ["wfrp", "warhammer fantasy roleplay", "warhammer roleplay"]:
            campaigns = wfrp.campaign.list_campaigns()
            if campaigns:
                wfrp.campaign.load_campaign(campaigns[0]["name"])
        else:
            wfrp.campaign.load_campaign(game)
    except Exception:
        pass
    print(f"[brain] Active game set to {game}")
    return f"Active game is now set to {game}."

_TOOL_REGISTRY = {
    "web_search": _tool_web_search,
    "news_search": _tool_news_search,
    "get_weather": _tool_get_weather,
    "get_distance": _tool_get_distance,
    "get_daily_briefing": _tool_get_daily_briefing,
    "set_volume": _tool_set_volume,
    "set_active_game": _tool_set_active_game,
    "bluetooth_scan": _tool_bluetooth_scan,
    "bluetooth_connect": _tool_bluetooth_connect,
    "bluetooth_disconnect": _tool_bluetooth_disconnect,
    "set_voice_output": _tool_set_voice_output,
    "get_bambu_status": _tool_get_bambu_status,
    "connect_bambu_printer": _tool_connect_bambu_printer,
    
    "set_display_rotation": _tool_set_display_rotation,
    "show_display_alignment": _tool_show_display_alignment,
    "get_volume": _tool_get_volume,
    "set_audio_sensitivity": _tool_set_audio_sensitivity,
    "set_wake_word_sensitivity": _tool_set_wake_word_sensitivity,

    "set_cast_target": _tool_set_cast_target,
    "remember_fact": _tool_remember_fact,
    "forget_fact": _tool_forget_fact,
    "update_fact": _tool_update_fact,
    "set_reminder": _tool_set_reminder,
    "list_reminders": _tool_list_reminders,
    "cancel_reminder": _tool_cancel_reminder,
    "acknowledge_reminders": _tool_acknowledge_reminders,
    "set_quiet_mode": _tool_set_quiet_mode,
    "set_sleep_schedule": _tool_set_sleep_schedule,
    "shift_mood": _tool_shift_mood,
    "auspex_scan": _tool_auspex_scan,
    "set_spotify_volume": _tool_set_spotify_volume,
    "adjust_spotify_volume": _tool_adjust_spotify_volume,
    "get_spotify_current_track": _tool_get_spotify_current_track,
    "refresh_voice_cache": _tool_refresh_voice_cache,
    "rebuild_sounds": _tool_rebuild_sounds,
    "self_update": _tool_self_update,
    "set_honorific": _tool_set_honorific,
    "set_response_length": _tool_set_response_length,
    "reboot_system": _tool_reboot_system,
    "shutdown_system": _tool_shutdown_system,
    "switch_personality": _tool_switch_personality,
    "rotate_display": _tool_rotate_display,
    "set_voice_wait_duration": _tool_set_voice_wait_duration,
    "cancel_printer_alerts": _tool_cancel_printer_alerts,
    "display_art": _tool_display_art,
    "capture_and_describe_surroundings": _tool_capture_and_describe_surroundings,
    "register_face": _tool_register_face,
    "register_voice": _tool_register_voice,
    "play_idle_animation": _tool_play_idle_animation,
    "purge_identity": _tool_purge_identity,
}
from core import home_assistant
_TOOL_REGISTRY.update(home_assistant.HANDLERS)
_TOOL_REGISTRY.update(wfrp.tools.HANDLERS)
if _brain_module and hasattr(_brain_module, 'get_handlers'):
    _TOOL_REGISTRY.update(_brain_module.get_handlers())


def _execute_tool(name: str, tool_input: dict, *, role: str = "unknown", from_web: bool = False) -> str:
    """Run a single tool call after enforcing role-based authorization (fails closed)."""
    if not _tool_allowed_for_role(name, role, from_web=from_web):
        if name in _HOME_ASSISTANT_TOOLS:
            return "Permission denied: Home Assistant controls are restricted to recognized owner and household members."
        return f"Permission denied: '{name}' requires the recognized owner."
    if role == "household" and not from_web and name == "home_assistant_control":
        entity_id = str((tool_input or {}).get("entity_id") or "").strip().lower()
        action = str((tool_input or {}).get("action") or "").strip().lower()
        domain = entity_id.split(".", 1)[0] if "." in entity_id else ""
        if domain not in _HOUSEHOLD_HA_DOMAINS or action == "run":
            return "Permission denied: household members may only control lights, switches, and media players."
    if name in _TOOL_REGISTRY:
        try:
            return _TOOL_REGISTRY[name](tool_input)
        except Exception as e:
            print(f"[brain] Tool '{name}' crashed: {e}")
            return f"Error executing tool '{name}': {e}"
    return f"Unknown tool: {name}"


# Artwork retrieval. The eye is a 240x240 circle, so none of this needs to be big.
_ART_PANEL_SIDE = 240
_ART_MAX_BYTES = 6 * 1024 * 1024
_ART_FEED_TTL = 600.0           # a search feed is ~480 KB; don't refetch it per ask
_ART_UA = "Omega-7 servo-skull (Raspberry Pi; +https://github.com/grimbelch/servoskull)"
_art_feed_cache: dict[str, tuple[float, list[dict]]] = {}


def _art_parse_feed(content: bytes) -> list[dict]:
    """Candidate images from a DeviantArt RSS body.

    defusedxml when it is installed: stdlib ElementTree is vulnerable to entity
    expansion, and this is parsing a response from the open internet. The fallback
    keeps the tool working on a unit that has not pip-installed it yet, and the
    response is size-capped either way.
    """
    try:
        from defusedxml import ElementTree as _ET
    except ImportError:
        import xml.etree.ElementTree as _ET
    root = _ET.fromstring(content)
    ns = {"media": "http://search.yahoo.com/mrss/"}
    out = []
    for it in root.findall(".//item")[:30]:
        media = it.find(".//media:content", ns)
        if media is None or not media.get("url"):
            continue
        try:
            w, h = int(media.get("width") or 0), int(media.get("height") or 0)
        except (TypeError, ValueError):
            w, h = 0, 0
        title_el = it.find("title")
        out.append({"url": media.get("url"),
                    "title": (title_el.text if title_el is not None else "Unknown") or "Unknown",
                    "min_side": min(w, h) if w and h else 0})
    return out


# Words that say nothing about the subject, so a title matching them matches nothing.
_ART_STOPWORDS = frozenset((
    "a", "an", "the", "of", "for", "and", "or", "in", "on", "at", "with", "to",
    "me", "my", "your", "some", "picture", "image", "artwork", "art", "pic", "photo",
    "show", "display", "fighting", "vs",
))


def _art_terms(query: str) -> list[str]:
    """The words of a query that a title could usefully match."""
    words = re.findall(r"[a-z0-9]+", (query or "").lower())
    return [w for w in words if len(w) >= 2 and w not in _ART_STOPWORDS]


def _art_ranked(candidates: list[dict], query: str) -> list[dict]:
    """Candidates in the order worth trying them.

    Relevance first, which is mostly the feed's own order -- it is a search engine's
    answer and was being discarded. The ranking it replaced sorted purely by how
    close a picture was to 480 px, which for "40k ork warboss" pushed "Warhammer 40K
    - Ork Warboss" (the first result, 724 px) out of the running altogether and
    promoted "Thrakas Throne" from position 24 and "Ezekiel, Keeper of the Book of
    Salvation" from position 9. A title carrying none of the asked-for words is
    demoted; a size too small to fill the panel is a lesser penalty than being about
    the wrong thing, and file size is already capped at download.
    """
    terms = _art_terms(query)

    def rank(item):
        pos, c = item
        title = c["title"].lower()
        hits = sum(1 for t in terms if t in title)
        too_small = 0 if (c["min_side"] == 0 or c["min_side"] >= _ART_PANEL_SIDE) else 1
        return (-hits, too_small, pos)

    ordered = sorted(enumerate(candidates), key=rank)
    if not ordered:
        return []
    best = rank(ordered[0])[:2]
    if best[0] == 0:
        # Nothing matched any of the asked-for words, so the feed's own order is the
        # only relevance signal there is. Keep it exactly rather than shuffling it.
        return [c for _, c in ordered]
    # Otherwise shuffle among those that tie with the best, so asking twice gives a
    # different picture of the same subject rather than a different subject.
    head = [i for i in ordered if rank(i)[:2] == best]
    tail = [i for i in ordered if rank(i)[:2] != best]
    random.shuffle(head)
    return [c for _, c in head + tail]


# A near-white or near-black picture is indistinguishable from a broken panel on a
# 240 px circle. "Space Marine vs Ork Warboss" came back with 79% of the shown crop
# brighter than 200 and read as a blank white screen.
_ART_PALE = 200          # luminance at or above which a pixel reads as blank white
_ART_DARK = 25           # and below which it reads as blank black
_ART_BLANK_FRACTION = 0.70


def _flat_fraction(frame) -> float:
    """How much of `frame` sits at one flat extreme, pale or dark."""
    import numpy as np
    lum = np.asarray(frame).mean(axis=2)
    return max(float((lum >= _ART_PALE).mean()), float((lum <= _ART_DARK).mean()))


def _art_looks_blank(img) -> bool:
    """True if what the viewer will see is mostly one flat extreme.

    Both halves of the reveal are judged. The whole picture is measured from a
    thumbnail rather than from the letterboxed frame, because those black bars are
    not part of the picture and would read as a dark screen for anything wide. The
    centre crop is measured too: the reveal settles there and holds it for most of
    the fifteen seconds, so a picture that is empty in the middle is still a dead
    panel for most of its showing.
    """
    from core import display
    whole = display.to_rgb(img).resize((64, 64))
    return max(_flat_fraction(whole),
               _flat_fraction(display.fit_to_panel(img))) >= _ART_BLANK_FRACTION


def _art_url_allowed(url: str) -> tuple[bool, str | None]:
    """Validate an artwork URL against SSRF (public http/https hosts only)."""
    import ipaddress
    import socket
    from urllib.parse import urlsplit

    parsed = urlsplit(str(url or "").strip())
    if parsed.scheme not in ("http", "https"):
        return False, f"disallowed URL scheme '{parsed.scheme}'"
    if parsed.username or parsed.password:
        return False, "embedded URL credentials are not allowed"
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        return False, "missing hostname"
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal", ".ts.net")):
        return False, f"internal host '{host}' is blocked"
    try:
        ip = ipaddress.ip_address(host)
        if not ip.is_global:
            return False, f"non-public IP '{host}' is blocked"
        return True, None
    except ValueError:
        pass
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        # Unresolvable host will fail in requests.get (while letting offline unit tests
        # that mock requests.get with synthetic hostnames like http://x/... pass).
        return True, None
    for info in infos:
        addr = info[4][0]
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            continue
        if not ip.is_global:
            return False, f"host '{host}' resolves to non-public IP {addr}"
    return True, None


def _art_fetch_image(url: str):
    """Download an image under a size cap and SSRF guard. Returns (PIL image, None) or (None, why)."""
    import requests
    from io import BytesIO
    from urllib.parse import urljoin
    from PIL import Image

    current_url = url
    for _hop in range(4):
        ok, reason = _art_url_allowed(current_url)
        if not ok:
            return None, f"blocked unsafe image URL ({reason})"
        with requests.get(
            current_url,
            timeout=8.0,
            stream=True,
            allow_redirects=False,
            headers={"User-Agent": _ART_UA},
        ) as resp:
            if resp.status_code in (301, 302, 303, 307, 308):
                loc = (resp.headers.get("Location") or "").strip()
                if not loc:
                    return None, f"the image server answered {resp.status_code}"
                current_url = urljoin(current_url, loc)
                continue
            if resp.status_code != 200:
                return None, f"the image server answered {resp.status_code}"
            ctype = (resp.headers.get("Content-Type") or "").lower()
            if ctype and not ctype.startswith("image/"):
                return None, f"that link is {ctype}, not an image"
            buf = bytearray()
            for chunk in resp.iter_content(64 * 1024):
                buf.extend(chunk)
                if len(buf) > _ART_MAX_BYTES:
                    # Unbounded before: a 40-megapixel piece was read into memory whole
                    # and decoded on the Pi, to be shrunk to 240 px.
                    return None, f"the image is larger than {_ART_MAX_BYTES // (1024 * 1024)} MB"
            return Image.open(BytesIO(bytes(buf))), None
    return None, "too many image redirects"


def _execute_display_art(search_query: str) -> str:
    from core import display
    display.start_image_retrieval()
    try:
        import requests

        cached = _art_feed_cache.get(search_query)
        if cached and time.time() - cached[0] < _ART_FEED_TTL:
            candidates = cached[1]
        else:
            headers = {"User-Agent": _ART_UA}
            base = "https://backend.deviantart.com/rss.xml?type=deviation&q="
            q = requests.utils.quote(search_query)
            r = requests.get(f"{base}{q}&order=9", timeout=6.0, headers=headers)
            if r.status_code != 200 or b"<item>" not in r.content:
                r = requests.get(f"{base}{q}", timeout=6.0, headers=headers)
                if r.status_code != 200:
                    return f"Failed to query DeviantArt RSS API: status code {r.status_code}"
            if len(r.content) > _ART_MAX_BYTES:
                return "The artwork search returned more than we are willing to parse."
            candidates = _art_parse_feed(r.content)
            if not candidates:
                return f"No artwork found matching query: {search_query}"
            _art_feed_cache[search_query] = (time.time(), candidates)

        if not candidates:
            return f"No artwork found matching query: {search_query}"

        # Try a few in rank order, so one dead link, one oversized file or one blank
        # picture is not the whole answer.
        pool = _art_ranked(candidates, search_query)
        last_why = "no candidate could be fetched"
        for chosen in pool[:4]:
            img, why = _art_fetch_image(chosen["url"])
            if img is None:
                last_why = why
                print(f"[art] Skipping '{chosen['title']}': {why}")
                continue
            if _art_looks_blank(img):
                last_why = "every candidate was nearly blank at panel size"
                print(f"[art] Skipping '{chosen['title']}': almost blank once cropped "
                      f"to the eye — it would look like a dead panel.")
                continue
            if not display.display_pil_image(img, duration=15.0, reveal=True):
                # It used to report success for a picture the panel never took.
                return f"Found '{chosen['title']}' but the eye display could not show it."
            return f"Successfully projected artwork: '{chosen['title']}' on the eye display."
        return f"Could not display artwork for '{search_query}': {last_why}."
    except Exception as e:
        import traceback
        traceback.print_exc()
        return f"Error displaying artwork: {e}"
    finally:
        display.stop_image_retrieval()


def _execute_purge_identity(name: str) -> str:
    import shutil
    from core import speaker_id, memory
    try:
        from core import face_rec
    except ImportError:
        face_rec = None

    # Re-validated here (not only in the tool handler): this deletes directories
    # named after the caller's input, so it must never see "..", "" or a path.
    name = config.canonical_identity_name(name)
    if not name:
        return _BAD_IDENTITY_NAME

    purged_parts = []
    name_low = name.lower()

    # 1. Purge face recognition data (delete dot-prefixed staging/backup dirs BEFORE live dir)
    face_purged = False
    faces_dir = face_rec.FACES_DIR if face_rec is not None else config.data_path("faces")
    if faces_dir.exists():
        entries = sorted(faces_dir.iterdir(), key=lambda p: (not p.name.startswith("."), p.name.lower()))
        for entry in entries:
            if not entry.is_dir():
                continue
            ename = entry.name.lower()
            is_match = (
                ename == name_low
                or ename.startswith(f".staging_{name_low}_")
                or ename.startswith(f".backup_{name_low}_")
            )
            if is_match:
                try:
                    shutil.rmtree(entry)
                    if ename == name_low:
                        face_purged = True
                except Exception as e:
                    print(f"[brain] Error deleting face dir for {entry.name}: {e}")

    if face_rec is not None and (face_purged or face_rec.has_profile(name)):
        try:
            face_rec.train()
            purged_parts.append("visage (face) profile")
        except Exception as e:
            print(f"[brain] Error retraining face_rec: {e}")
    elif face_purged:
        purged_parts.append("visage (face) profile")

    # 2. Purge voice recognition data (delete dot-prefixed staging/backup dirs BEFORE live dir)
    voice_purged = False
    if speaker_id.VOICES_DIR.exists():
        entries = sorted(speaker_id.VOICES_DIR.iterdir(), key=lambda p: (not p.name.startswith("."), p.name.lower()))
        for entry in entries:
            if not entry.is_dir():
                continue
            ename = entry.name.lower()
            is_match = (
                ename == name_low
                or ename.startswith(f".staging_{name_low}_")
                or ename.startswith(f".backup_{name_low}_")
            )
            if is_match:
                try:
                    shutil.rmtree(entry)
                    if ename == name_low:
                        voice_purged = True
                except Exception as e:
                    print(f"[brain] Error deleting voice dir for {entry.name}: {e}")

    # A purge must drop BOTH carried-over layers (speaker_id disk cache AND main.py RAM cache).
    # Note: when launched via `python -m core.main`, the running module is `__main__`,
    # NOT `core.main`, so prefer the explicitly registered callback and check both module keys.
    try:
        speaker_id.forget_speaker(name)
    except Exception as e:
        print(f"[brain] Error clearing the last identified speaker: {e}")
    try:
        if _FORGET_CARRIED_SPEAKER_CB:
            _FORGET_CARRIED_SPEAKER_CB(name)
        else:
            for mod_key in ("core.main", "__main__"):
                _main_mod = sys.modules.get(mod_key)
                if _main_mod and hasattr(_main_mod, "forget_carried_speaker"):
                    _main_mod.forget_carried_speaker(name)
    except Exception as e:
        print(f"[brain] Error clearing main carried speaker: {e}")

    try:
        from core import identity
        identity.forget_identity(name)
    except Exception as e:
        print(f"[brain] Error clearing unified identity state: {e}")
    try:
        from core import web
        web.clear_staged_biometrics()
    except Exception:
        pass
    try:
        if db.delete_identity(name):
            purged_parts.append("identity registry record")
    except Exception as e:
        print(f"[brain] Error purging identity registry for {name}: {e}")

    if voice_purged or speaker_id.has_profile(name):
        try:
            train_res = speaker_id.train_speaker_model()
            if train_res.lower().startswith(("failed", "training failed")):
                print(f"[brain] speaker_id retrain after purge reported: {train_res}")
            if not speaker_id.has_profile(name):
                purged_parts.append("vox (voice) profile")
            else:
                print(f"[brain] Warning: voice profile '{name}' still present after purge attempt.")
        except Exception as e:
            print(f"[brain] Error retraining speaker_id: {e}")

    # 3. Purge word-boundary-matched memory facts and attributed conversation history
    try:
        facts_count = memory.purge_memory_of_name(name)
        if facts_count > 0:
            purged_parts.append(f"{facts_count} memory record(s)")
    except Exception as e:
        print(f"[brain] Error purging memory of {name}: {e}")

    try:
        hist_count = db.remove_history_by_speaker(name)
        if hist_count > 0:
            _load_history()
            purged_parts.append(f"{hist_count} conversation turn(s)")
    except Exception as e:
        print(f"[brain] Error purging history of {name}: {e}")
        
    if not purged_parts:
        if config.get_personality_key() == "jax":
            return f"I don't have any records or memories saved for '{name}'!"
        return f"No visage, vox, or memory records found for identity '{name}' in this unit's archives."
        
    if config.get_personality_key() == "jax":
        return f"Wiped all records for '{name}': {', '.join(purged_parts)}. The slate is clean!"
    return f"Purged the following records for identity '{name}': {', '.join(purged_parts)}. The data has been expunged from the machine spirit's registries."


_RELOAD_VOICE_CACHE_CB = None
_SELF_UPDATE_CB = None
_REBOOT_CB = None
_SHUTDOWN_CB = None
_SWITCH_PERSONALITY_CB = None
_PURGE_IDENTITY_CB = None
_OVERWRITE_FACE_CB = None
_OVERWRITE_VOICE_CB = None
_FORGET_CARRIED_SPEAKER_CB = None
_CONFIRM_ACTION_CB = None
_current_turn_from_web = False


def register_purge_identity_cb(cb):
    """cb(name) -> str: ask the user to confirm the purge instead of running it now."""
    global _PURGE_IDENTITY_CB
    _PURGE_IDENTITY_CB = cb


def register_overwrite_face_cb(cb):
    """cb(name) -> str: require physical eye-code confirmation before overwriting a face profile."""
    global _OVERWRITE_FACE_CB
    _OVERWRITE_FACE_CB = cb


def register_overwrite_voice_cb(cb):
    """cb(name) -> str: require physical eye-code confirmation before overwriting a voice profile."""
    global _OVERWRITE_VOICE_CB
    _OVERWRITE_VOICE_CB = cb


def register_forget_carried_speaker_cb(cb):
    """cb(name) -> None: drop the main loop's in-memory carried speaker on purge."""
    global _FORGET_CARRIED_SPEAKER_CB
    _FORGET_CARRIED_SPEAKER_CB = cb


def register_reload_cb(cb):
    global _RELOAD_VOICE_CACHE_CB
    _RELOAD_VOICE_CACHE_CB = cb


def register_update_cb(cb):
    global _SELF_UPDATE_CB
    _SELF_UPDATE_CB = cb


def register_reboot_cb(cb):
    global _REBOOT_CB
    _REBOOT_CB = cb


def register_shutdown_cb(cb):
    global _SHUTDOWN_CB
    _SHUTDOWN_CB = cb


def register_switch_personality_cb(cb):
    global _SWITCH_PERSONALITY_CB
    _SWITCH_PERSONALITY_CB = cb


def register_confirm_action_cb(cb):
    global _CONFIRM_ACTION_CB
    _CONFIRM_ACTION_CB = cb


_MOOD_KEYWORDS = {
    "vigilant": "VIGILANT",
    "contemplative": "CONTEMPLATIVE",
    "suspicious": "SUSPICIOUS",
    "dutiful": "DUTIFUL",
    "melancholic": "MELANCHOLIC",
    "melancholy": "MELANCHOLIC",
    "fervent": "FERVENT",
}


# "mode" is deliberate: the transcriber reliably hears "mood" as "mode", and
# "Change mode to contemplative" matched nothing before — "mood" was absent and
# "change to" is not contiguous in it. The verb branch therefore tolerates words
# between the verb and its "to". A mood keyword must still appear for any of this
# to fire, so the looser context cannot shift the disposition on its own.
_MOOD_CONTEXT_RE = re.compile(
    r"\b(?:mood|mode|disposition|temperament)\b"
    r"|\b(?:change|set|shift|switch|turn|revert|return|go\s+back)\b(?:\s+\S+){0,3}\s+to\b"
    r"|\bbe\b",
    re.I,
)


def _mood_intent(text: str) -> str | None:
    """The deterministic path for an explicit mood request.

    This must not depend on the model choosing to call shift_mood: the tool is
    described as something to use sparingly, so left to itself the model will
    happily narrate a disposition change it never made.
    """
    t = text.lower()
    if not _MOOD_CONTEXT_RE.search(t):
        return None
    for word, m in _MOOD_KEYWORDS.items():
        if word in t:
            return m
    return None


_HYMN_INTENT_RE = re.compile(r"\b(?:hymn|hymnos|sacred music|sacred chant|binary chant)\b", re.I)
# Asking for a timer, as opposed to asking what timers there are or cancelling one.
_REMINDER_REQUEST_RE = re.compile(
    r"\bremind me\b|\bset (?:a |an )?(?:timer|reminder|alarm)\b|\bwake me\b"
    r"|\btimer for\b|\bnudge me\b", re.I)
_REMINDER_NOT_SET = ("Correction: this unit did not actually set a timer. "
                     "State the delay and ask again.")

# Once one of these tools has run, the spoken reply is replaced or dropped by the
# caller (screensaver, hymn, personality farewell), so streaming stops there.
_STREAM_BLOCKING_TOOLS = {"play_idle_animation", "play_ambient_hymn", "switch_personality"}

# Strictly read-only network/lookup tools that are safe to execute concurrently when
# a single assistant round emits multiple tool_use blocks. Hardware, audio, mic,
# camera, biometric, display, and state-mutating tools MUST stay sequential.
_PARALLEL_SAFE_TOOLS = frozenset({
    "web_search", "news_search", "get_weather", "get_distance", "get_bambu_status",
    "get_volume", "get_spotify_current_track", "list_reminders", "home_assistant_states",
    "warhammer40k_rules", "netepic_rules", "netea_rules",
    "necromunda_rules", "necromunda_weapon", "necromunda_rule", "necromunda_skills",
    "necromunda_table", "necromunda_actions", "necromunda_territory", "necromunda_subtype",
    "necromunda_setup", "necromunda_wound", "necromunda_fighter", "necromunda_gang_variant",
    "necromunda_gang_rule", "necromunda_roster", "necromunda_equipment_cost",
    "get_campaign_state", "get_class_trappings", "get_species_info", "list_campaigns",
    "whfrp_bestiary", "whfrp_combat_status", "whfrp_lookup_character",
    "whfrp_lookup_equipment", "whfrp_lookup_module", "whfrp_map_key",
    "whfrp_read_section", "whfrp_rules", "whfrp_search_module",
})


def respond(user_text: str, speaker_name: str | None = None, on_tool_use=None,
            on_text=None, on_before_tools=None, *, from_web: bool = False) -> tuple[str, list[tuple]]:
    """Return (spoken_text, spotify_commands).

    on_tool_use: optional callback invoked with the list of slow tool names
    (see _SLOW_TOOLS) the instant Omega-7 is about to run them, so the caller can
    give the user immediate "stand by" feedback before the call blocks.
    on_text: optional callback receiving the reply text in deltas as the model
    streams it, so the caller can start speaking before the reply is complete.
    on_before_tools: optional callback invoked right before executing a round's
    tools so a live audio streamer drains and releases locks before audio-using
    tools (biometric enrollment, hymns, sfx) run.
    Raw model text: bracketed commands and *actions* are still in it (the TTS
    layer strips them). Not called for hymn requests or after a tool that
    replaces the spoken reply has run.
    """
    global _current_turn_from_web
    _current_turn_from_web = bool(from_web)
    try:
        return _respond_impl(
            user_text,
            speaker_name=speaker_name,
            on_tool_use=on_tool_use,
            on_text=on_text,
            on_before_tools=on_before_tools,
        )
    finally:
        _current_turn_from_web = False


def _respond_impl(user_text: str, speaker_name: str | None = None, on_tool_use=None,
                  on_text=None, on_before_tools=None) -> tuple[str, list[tuple]]:
    global _last_turn_tools
    m_intent = _mood_intent(user_text)
    if m_intent and m_intent != _mood.get():
        print(f"[brain] Explicit mood intent detected: {m_intent}")
        new_m = _mood.set_mood(m_intent)
        _display.set_mood(new_m)

    facts = _memory.load()
    longterm = _memory.load_longterm()
    now = datetime.now()
    date_ctx = f"\n\nCURRENT DATE AND TIME: {now.strftime('%A, %B %-d, %Y at %-I:%M %p')}."
    # Prompt caching: tools + the stable system prompt (+ the static WFRP persona) and the
    # stored history are cached prefixes. Everything volatile — the clock, speaker, facts,
    # mood — goes in system_suffix, which the LLM layer sends with the new user turn so it
    # never invalidates the cached history.
    system = config.SYSTEM_PROMPT
    active_game = get_current_game()
    game_ctx = f"\n\nCURRENT ACTIVE TABLETOP GAME: {active_game}. Please default all dice rolling requests to this game unless the user specifies otherwise."
    
    speaker_ctx = ""
    ident_row = db.get_identity(speaker_name) if speaker_name else None
    is_owner = config.is_owner_name(speaker_name)
    if _current_turn_from_web:
        ident_role = "owner"
    elif is_owner:
        ident_role = "owner"
    elif speaker_name:
        ident_role = (ident_row.get("role") if ident_row else None) or "guest"
    else:
        ident_role = "unknown"
    ident_honorific = (ident_row.get("honorific") or "").strip() if ident_row else ""

    if speaker_name and ident_role == "owner":
        owner_label = "primary owner" if is_owner else "co-owner"
        hon_note = f" Preferred honorific: '{ident_honorific}'." if ident_honorific else ""
        speaker_ctx = f"\n\nCURRENT SPEAKER: {speaker_name} ({owner_label}).{hon_note}"
    elif speaker_name and ident_role == "household":
        if ident_honorific:
            addr_note = f"Address them warmly as '{ident_honorific} {speaker_name}' or by their name '{speaker_name}'."
        else:
            addr_note = f"Address them warmly by their name '{speaker_name}', not by the owner's personal honorific."
        speaker_ctx = (
            f"\n\nCURRENT SPEAKER: {speaker_name} (registered household member, NOT the primary owner). "
            f"{addr_note}"
        )
    elif speaker_name:
        if ident_honorific:
            addr_note = f"Address them respectfully as '{ident_honorific} {speaker_name}' or by their name '{speaker_name}'."
        else:
            addr_note = f"Address them naturally by their name '{speaker_name}', not by the owner's personal honorific."
        speaker_ctx = (
            f"\n\nCURRENT SPEAKER: {speaker_name} (registered guest, NOT the primary owner). "
            f"{addr_note}"
        )
    else:
        speaker_ctx = (
            "\n\nCURRENT SPEAKER: Unknown/Unregistered.\n"
            "INSTRUCTION: Answer the request normally. The voice simply did not match a stored "
            "profile, which happens often to people who are in fact enrolled — a short command, a "
            "noisy room, a reply you were still speaking over. So do not treat this as an intruder, "
            "do not refuse or defer the request, and do not interrogate them. "
            "Keep the whole reply under forty words unless the request itself needs more. "
            "Do NOT proactively invite them to overwrite an existing owner profile. "
            "Only run 'register_voice' if a new guest explicitly asks to be enrolled under their own name."
        )
        
    # The WFRP GM persona is large and static, so it joins the cached system prompt —
    # but only while that game is active (the same gate as get_active_tools_for_game);
    # it is ~12 KB that every other turn would otherwise carry.
    _g_lower = (active_game or "").lower()
    _is_wfrp = any(k in _g_lower for k in ("fantasy", "whfrp", "wfrp"))
    if _is_wfrp:
        whfrp_prompt = wfrp.get_persona_prompt()
        if whfrp_prompt:
            system = system + "\n\n" + whfrp_prompt
    # Inline static Home Assistant entity allowlist at the end of the cached system
    # prompt for authorized roles so Claude can invoke home_assistant_control directly
    # without spending a 2-3s discovery round-trip on home_assistant_states.
    if ident_role in ("owner", "household"):
        try:
            ha_domains = None if ident_role == "owner" else _HOUSEHOLD_HA_DOMAINS
            ha_summary = home_assistant.prompt_summary(allowed_domains=ha_domains)
            if ha_summary:
                system = system + ha_summary
        except Exception:
            pass
    equip_hint = ""
    if _is_wfrp and user_text and any(k in user_text.lower() for k in ["equip", "trapping", "weapon", "armour", "armor", "item", "gear", "carry"]):
        equip_hint = "\n\nCRITICAL DIRECTIVE: The user is asking about character equipment or status. You MUST call whfrp_lookup_character(name='[Character Name]') to read live equipment and weapon details from the SQLite database before responding! DO NOT call warhammer40k_rules or rely on conversation memory."
    try:
        from games.bardstale import agent as _bt_agent
        _bt_summary = _bt_agent.summary()
        if _bt_summary:
            game_ctx += "\n\nBARD'S TALE: " + _bt_summary
    except Exception:
        pass
    system_suffix = (date_ctx + game_ctx + speaker_ctx + equip_hint
                     + _memory.longterm_prompt(longterm) + _memory.facts_prompt(facts)
                     + _mood.system_addendum() + _verbosity.system_addendum())


    # Record which tools fired so we can reconcile silent mode afterwards.
    tools_called: list[str] = []
    tool_results: dict[str, str] = {}
    _exec_lock = threading.Lock()

    def _exec(name: str, tool_input: dict) -> str:
        with _exec_lock:
            tools_called.append(name)
        result = _execute_tool(name, tool_input, role=ident_role, from_web=_current_turn_from_web)
        with _exec_lock:
            tool_results[name] = result
        return result

    speaker_label = speaker_name if speaker_name else "Unknown"
    formatted_user_text = f"[{speaker_label}]: {user_text}"

    def _stream_text(delta: str) -> None:
        with _exec_lock:
            blocked = any(t in _STREAM_BLOCKING_TOOLS for t in tools_called)
        if not blocked:
            on_text(delta)

    stream_cb = _stream_text if on_text is not None and not _HYMN_INTENT_RE.search(user_text or "") else None

    with _history_lock:
        history_snap = list(_history)

    raw = _llm.run_conversation(
        system=system,
        system_suffix=system_suffix,
        long_cache=True,
        history=history_snap,
        user_text=formatted_user_text,
        tools=get_active_tools_for_game(active_game, role=ident_role, from_web=_current_turn_from_web),
        execute_tool=_exec,
        on_tool_use=on_tool_use,
        slow_tools=_SLOW_TOOLS,
        parallel_tools=_PARALLEL_SAFE_TOOLS,
        on_before_tools=on_before_tools,
        max_tokens=4096,
        on_text=stream_cb,
    )
    _last_turn_tools = tools_called

    # Safety net: if the user clearly asked to enter/leave silent mode but the
    # model only acknowledged it verbally (haiku often skips the tool call),
    # apply the change deterministically so quiet.json tracks reality.
    if "set_quiet_mode" not in tools_called:
        intent = _quiet_intent(user_text)
        if intent is not None and intent != _quiet.is_silent():
            print(f"[brain] Silent-mode fallback: model skipped the tool — forcing silent={intent}")
            _quiet.set_silent(intent)

    # Extract Spotify commands
    cmds: list[tuple] = []

    def _extract_spotify(match):
        cmd = match.group(3)
        transfer_device = match.group(4)
        if cmd:
            cmds.append((cmd.lower(),))
        elif transfer_device:
            cmds.append(("transfer", transfer_device.strip()))
        else:
            query = match.group(1).strip() if match.group(1) else ""
            device = match.group(2).strip() if match.group(2) else None
            if query:
                cmds.append(("play", query, device))
        return ""

    spoken = _SPOTIFY_RE.sub(_extract_spotify, raw)
    spoken = _strip_actions(spoken).strip()

    hymn_allowed = (
        "play_ambient_hymn" in _TOOL_REGISTRY
        and "play_ambient_hymn" not in config.PERSONALITY.get("forbidden_tools", [])
    )
    if hymn_allowed and "play_ambient_hymn" not in tools_called and _HYMN_INTENT_RE.search(user_text):
        print(f"[brain] Hymn request detected but model skipped tool — triggering play_ambient_hymn fallback.")
        cmds[:] = [c for c in cmds if not (c[0] == "play" and c[1] and _HYMN_INTENT_RE.search(str(c[1])))]
        _exec("play_ambient_hymn", {"track_name": user_text})

    # The same guard for artwork. The matcher in core.intents catches most of these
    # before the model is consulted; this is for the phrasings it does not, because
    # the model will otherwise describe a picture it never fetched and cannot see.
    if "display_art" not in tools_called and user_text:
        from core import intents as _intents
        _pic = _intents.show_picture(user_text.lower(), _intents.Context())
        if _pic is not None:
            print("[brain] Picture request detected but model skipped tool — "
                  "triggering display_art fallback.")
            _exec("display_art", {"search_query": _pic.args["subject"]})

    # A reminder cannot be reconstructed from the text the way a picture or a hymn
    # can -- the delay is the model's to work out -- so this cannot call the tool
    # for it. It can stop the skull saying a timer was set when none was: the whole
    # path works (set, list, fire, announce, clear), so a claim with no call behind
    # it is the model talking, not a broken reminder.
    if user_text and _REMINDER_REQUEST_RE.search(user_text) and not (
            {"set_reminder"} & set(tools_called)):
        print("[brain] Reminder requested but set_reminder was never called.")
        spoken = (spoken or "").rstrip()
        spoken = (spoken + " " if spoken else "") + _REMINDER_NOT_SET

    if tool_results.get("play_ambient_hymn", "").startswith("[SUCCESS]"):
        print("[brain] Hymn played successfully — silencing assistant spoken response as requested.")
        spoken = ""


    # Store only the clean conversational turns in history
    with _history_lock:
        db.append_history("user", formatted_user_text)
        # Never store an empty turn: the Messages API rejects it, which would break
        # every later request. Music- or hymn-only replies are noted instead.
        history_text = spoken
        if not history_text.strip():
            if tool_results.get("play_ambient_hymn", "").startswith("[SUCCESS]"):
                history_text = "(played a sacred hymn)"
            elif cmds:
                history_text = "(carried out the music command)"
            else:
                history_text = db.EMPTY_TURN_NOTE
        db.append_history("assistant", history_text)
        _load_history()

    # Extract and persist any memorable facts in the background (owner turns only)
    _memory.store_in_background(
        user_text,
        spoken,
        speaker_name=speaker_name,
        is_owner=(ident_role == "owner"),
    )

    return spoken, cmds


def record_assistant_turn(text: str) -> None:
    """Record an assistant message (e.g. proactive briefing offer) to history."""
    with _history_lock:
        db.append_history("assistant", text)
        _load_history()


def get_history() -> list[dict]:
    """Return a copy of short-term conversation history."""
    return db.get_history()


def reset() -> None:
    with _history_lock:
        db.clear_history()
        _load_history()
    try:
        from core import web
        web.clear_vox_logs()
    except Exception:
        pass


def _get_idle_prompt() -> str:
    return config.PERSONALITY.get("idle_news_prompt", (
        f"You are {config.SKULL_NAME}. Reinterpret ONE news item. "
        "Output ONLY the spoken words. No asterisks, no stage directions. No preamble."
    ))


_IDLE_TOOLS = [
    {
        "name": "news_search",
        "description": "Search for current news headlines.",
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "News topic or location"}
            },
            "required": ["query"],
        },
    }
]

def _build_idle_scopes() -> list[str]:
    """Idle news scopes, localized to the owner's location when one is configured.

    Falls back to national/world scopes on an unprovisioned unit so a fresh skull
    still has something to riff on before setup."""
    loc = (config.OWNER_LOCATION or "").strip()
    scopes: list[str] = []
    if loc:
        scopes.append(f"{loc} news today")
        region = loc.split(",")[-1].strip()  # broaden to state/country
        if region and region.lower() != loc.lower():
            scopes.append(f"{region} news today")
    scopes += ["national news today", "world news today"]
    return scopes


_IDLE_SCOPES = _build_idle_scopes()


def idle_utterance() -> str:
    """Proactively generate an idle ambient utterance.
    
    Can either search and reinterpret a real news item (25% chance) or
    make a quick observation, ask the user a question, recite a prayer, or engage in idle chat (75% chance).
    
    If the rangefinder is active and detects no target within 5 feet, the utterance is suppressed.
    """
    from core import proximity
    if proximity.is_target_within(5.0) is False:
        print("[brain] Rangefinder indicates no target within 5ft — suppressing idle utterance.")
        return ""

    import random as _rand
    bias = _mood.idle_bias()
    
    # 25% chance to do news, 75% to do custom idle chat / prayers / observations
    do_news = _rand.random() < 0.25

    if do_news:
        scope = _rand.choice(_IDLE_SCOPES)
        print(f"[brain] Idle news scope: {scope!r}  mood bias: {_mood.get()}")
        system = _get_idle_prompt() + _mood.system_addendum()
        user_text = (
            f"Search for '{scope}' news and generate your idle utterance based on one story. "
            f"Lean toward this type of delivery: {bias}."
        )
        
        def execute_tool(name: str, tool_input: dict) -> str:
            if name == "news_search":
                query = tool_input.get("query", scope)
                print(f"[brain] Idle searching news: {query}")
                return _search.news_search(query)
            return ""

        try:
            text = _llm.run_conversation(
                system=system,
                history=[],
                user_text=user_text,
                tools=_IDLE_TOOLS,
                execute_tool=execute_tool,
                max_tokens=400,
            )
            res = (text or "").strip()
            return _strip_actions(res)
        except Exception as e:
            print(f"[brain] Idle news utterance error: {e}")
            # Fall back to idle chat if news fails
            do_news = False
            
    if not do_news:
        print(f"[brain] Idle chat  mood bias: {_mood.get()}")
        system_prompt = config.PERSONALITY.get("idle_chat_prompt", f"You are {config.SKULL_NAME}. Generate a quick observation. Keep it brief. Speak in character. Output ONLY spoken words. No asterisks, actions, emotes, or stage directions.")
        
        system = system_prompt + _mood.system_addendum()
        user_text = (
            f"Generate a quick observation, question, or idle chat item. "
            f"Lean toward this type of delivery: {bias}."
        )
        
        try:
            text = _llm.run_conversation(
                system=system,
                history=[],
                user_text=user_text,
                tools=[],
                execute_tool=lambda n, i: "",
                max_tokens=400,
            )
            res = (text or "").strip()
            return _strip_actions(res)
        except Exception as e:
            print(f"[brain] Idle chat utterance error: {e}")
            return config.PERSONALITY.get("idle_chat_fallback", "Sensors online.")


def is_daily_briefing_due() -> bool:
    try:
        path = config.data_path("last_briefing.json")
        if not path.exists():
            return True
        with path.open() as f:
            data = json.load(f)
        last_date = data.get("date")
        today = datetime.now().date().isoformat()
        return last_date != today
    except Exception:
        return True


def mark_daily_briefing_done() -> None:
    try:
        path = config.data_path("last_briefing.json")
        today = datetime.now().date().isoformat()
        config.atomic_write(path, json.dumps({"date": today}))
    except Exception as e:
        print(f"[brain] Error saving last_briefing: {e}")


def generate_daily_briefing() -> str:
    """Compile weather and news in parallel, then generate an immersive briefing."""
    from concurrent.futures import ThreadPoolExecutor

    print("[brain] Generating proactive daily briefing...")

    def _fetch_weather() -> str:
        try:
            return _tool_get_weather({})
        except Exception as e:
            return f"Failed to retrieve atmospheric readouts: {e}"

    def _fetch_news() -> str:
        try:
            return _search.get_curated_news()
        except Exception as e:
            return f"Failed to poll news headlines: {e}"

    with ThreadPoolExecutor(max_workers=2, thread_name_prefix="briefing") as pool:
        weather_fut = pool.submit(_fetch_weather)
        news_fut = pool.submit(_fetch_news)
        weather_info = weather_fut.result()
        news_info = news_fut.result()

    try:
        if config.get_personality_key() == "jax":
            system = (
                config.SYSTEM_PROMPT +
                "\n\nYou are compiling a daily briefing for your owner (weather and news). "
                "Keep the briefing clear, upbeat, and friendly as a loyal Golden Retriever (under 120 words). "
                "Report the weather and news headlines with cheerful enthusiasm!"
            )
        else:
            system = (
                config.SYSTEM_PROMPT +
                "\n\nYou are compiling a daily briefing for the master (weather and news). "
                "You MUST scan both Bloomberg dispatches and The Guardian UK dispatches provided in the prompt. "
                "Keep the briefing clear, complete, and engaging (under 120 words). Ensure every sentence is fully completed with proper punctuation. "
                "Speak in your established Adeptus Mechanicus Servo-Skull persona, showing absolute reverence and using Tech-Priest terminology (e.g. atmospheric sensor readouts, Noosphere data packets, sacred telemetry). "
                "Combine the weather and news into one cohesive paragraph."
            )
        user = f"WEATHER READOUTS:\n{weather_info}\n\nNEWS PACKETS:\n{news_info}\n\nGenerate the briefing."
        briefing = _llm.simple(system, user, max_tokens=400)
        return (briefing or "").strip()
    except Exception as e:
        print(f"[brain] Error generating daily briefing LLM response: {e}")
        if config.get_personality_key() == "jax":
            return f"Good morning! Here is your weather update: {weather_info}."
        return f"Warning: Noosphere link degraded. Weather reports: {weather_info}."


def generate_morning_greeting(detected_name: str | None, *, hour: int | None = None) -> str:
    """Generate a time-of-day, role-aware greeting for an identified person or unknown visitor.

    Uses `hour` (0-23, defaulting to local `datetime.now().hour`) so first arrival
    in the afternoon or evening is greeted appropriately rather than hardcoding
    "Good morning", and consults the SQLite `identities` table for household/guest
    roles and custom honorifics.
    """
    import random
    hr = datetime.now().hour if hour is None else int(hour)
    if hr < 12:
        salutation, period = "Good morning", "morning"
    elif hr < 17:
        salutation, period = "Good afternoon", "afternoon"
    else:
        salutation, period = "Good evening", "evening"

    is_jax = config.get_personality_key() == "jax"
    if detected_name:
        name_clean = detected_name.strip()
        try:
            ident_row = db.get_identity(name_clean)
        except Exception:
            ident_row = None
        is_primary_owner = config.is_owner_name(name_clean)
        is_owner = is_primary_owner or (
            ident_row is not None and ident_row.get("role") == "owner"
        )
        role = "owner" if is_owner else ((ident_row.get("role") if ident_row else None) or "guest")
        honorific = ((ident_row.get("honorific") or "").strip() if ident_row else "")
        if is_primary_owner and not honorific:
            honorific = (
                (config._OWNER_PROFILE or {}).get("honorific")
                or (config._OWNER_PROFILE or {}).get("title")
                or "Master"
            ).strip()
        addressed = f"{honorific} {name_clean}" if honorific else name_clean

        if is_jax:
            day_word = "day" if period == "morning" else period
            greetings = [
                f"{salutation}, {name_clean}! I'm so happy to see you! Ready for a great {day_word}!",
                f"{salutation}, {name_clean}! Tail is wagging and I'm ready to help you with anything!",
                f"{salutation}, {name_clean}! So glad you're here! I'm right here by your side!",
            ]
        elif role == "owner":
            greetings = [
                f"{salutation}, {addressed}. The Omnissiah's light shines upon this {period}. All machine spirits stand ready for your commands.",
                f"Greetings, {addressed}. {period.capitalize()} telemetry is nominal. The machine spirit observes your return to the cogitator.",
                f"{salutation}, {addressed}. Rangefinder telemetry confirmed your approach. How may this unit assist you?",
            ]
        elif role == "household":
            greetings = [
                f"{salutation}, {addressed}. Household biometrics confirmed. The cogitator welcomes your presence.",
                f"Greetings, {addressed}. {period.capitalize()} telemetry is nominal. How may this unit assist you?",
            ]
        else:
            greetings = [
                f"{salutation}, {addressed}. Biometric scan confirmed your identity. All machine spirits stand ready.",
                f"Greetings, {addressed}. {period.capitalize()} telemetry is nominal. How may this unit assist you?",
            ]
        return random.choice(greetings)
    else:
        if is_jax:
            day_word = "day" if period == "morning" else period
            greetings = [
                f"{salutation}! Hello there! I'm Jax! Happy to meet you!",
                f"{salutation}, friend! I'm right here, ready to help!",
                f"Hello! {salutation}! Hope you have a wonderful {day_word}!",
            ]
        else:
            greetings = [
                f"{salutation}. Rangefinder optics detect an unrecognized biological entity. State your identity and purpose before the machine spirit.",
                f"{salutation}, visitor. Biometric scan indicates an uncatalogued profile near the cogitator console. Identify yourself.",
                f"{salutation}, unidentified unit. The servoskull observes your presence. Please state your designation.",
            ]
        return random.choice(greetings)
