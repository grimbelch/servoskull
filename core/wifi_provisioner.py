from __future__ import annotations
import subprocess
import json
import re
import time
import threading

_wifi_lock = threading.Lock()
_status_cache_lock = threading.Lock()
_status_cache: dict | None = None
_status_cache_at: float = 0.0
_STATUS_TTL_SECS = 20.0


def _invalidate_status_cache() -> None:
    global _status_cache, _status_cache_at
    with _status_cache_lock:
        _status_cache = None
        _status_cache_at = 0.0

SETUP_SSID = "Omega-7-Setup"
# Profiles this module creates are prefixed, so it only ever deletes its own.
_PROFILE_PREFIX = "omega7-"
_PASSWORD_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"  # no 0/o, 1/l/i lookalikes
_hotspot_password: str | None = None


def hotspot_password() -> str | None:
    """The current setup-hotspot password (shown on the eye), or None if not started."""
    return _hotspot_password


def _new_hotspot_password() -> str:
    import secrets
    raw = "".join(secrets.choice(_PASSWORD_ALPHABET) for _ in range(10))
    return f"{raw[:5]}-{raw[5:]}"


def get_status(force: bool = False) -> dict:
    """Return current Wi-Fi interface status, SSID, IP address, and AP mode state.

    Cached for _STATUS_TTL_SECS (20 s) to avoid spawning nmcli + ip subprocesses on
    every web dashboard poll; pass force=True during boot/setup reconnect loops.
    """
    global _status_cache, _status_cache_at
    now = time.monotonic()
    if not force:
        with _status_cache_lock:
            if _status_cache is not None and (now - _status_cache_at) < _STATUS_TTL_SECS:
                return dict(_status_cache)

    res = {
        "connected": False,
        "ssid": None,
        "ip": None,
        "is_ap": False,
        "interface": "wlan0"
    }
    try:
        # Query device status via nmcli
        p = subprocess.run(
            ["nmcli", "-t", "-f", "DEVICE,TYPE,STATE,CONNECTION", "device"],
            capture_output=True, text=True, timeout=5
        )
        if p.returncode == 0:
            for line in p.stdout.splitlines():
                parts = line.split(":")
                if len(parts) >= 4 and parts[0] == "wlan0":
                    state = parts[2]
                    conn = parts[3]
                    if state == "connected":
                        res["connected"] = True
                        res["ssid"] = conn
                        if conn in (SETUP_SSID, "Hotspot"):
                            res["is_ap"] = True
                    break

        # Query IP address for wlan0
        p_ip = subprocess.run(
            ["ip", "-4", "addr", "show", "wlan0"],
            capture_output=True, text=True, timeout=5
        )
        if p_ip.returncode == 0:
            m = re.search(r'inet\s+(\d+\.\d+\.\d+\.\d+)', p_ip.stdout)
            if m:
                res["ip"] = m.group(1)

    except Exception as e:
        print(f"[wifi] Error fetching status: {e}")

    with _status_cache_lock:
        _status_cache = dict(res)
        _status_cache_at = time.monotonic()
    return res


def has_ap_client() -> bool:
    """Check if any client device is currently associated or active on wlan0 AP."""
    try:
        p = subprocess.run(["ip", "neighbor", "show", "dev", "wlan0"], capture_output=True, text=True, timeout=3)
        if p.returncode == 0:
            for line in p.stdout.splitlines():
                if "REACHABLE" in line or "DELAY" in line:
                    return True
    except Exception as e:
        print(f"[wifi] Error checking AP client association: {e}")
    return False



def scan_networks() -> list[dict]:
    """Scan for available Wi-Fi access points and return sorted list by signal strength."""
    networks: list[dict] = []
    seen_ssids = set()
    try:
        with _wifi_lock:
            # Rescan nearby Wi-Fi networks
            subprocess.run(["nmcli", "device", "wifi", "rescan"], capture_output=True, timeout=10)
            time.sleep(1.0)
            p = subprocess.run(
                ["nmcli", "-t", "-f", "SSID,SIGNAL,SECURITY", "device", "wifi", "list"],
                capture_output=True, text=True, timeout=10
            )

        if p.returncode == 0:
            for line in p.stdout.splitlines():
                parts = line.split(":")
                if len(parts) >= 3:
                    ssid = parts[0].strip()
                    signal_str = parts[1].strip()
                    security = parts[2].strip()

                    # Skip empty SSIDs (hidden networks) and current setup AP
                    if not ssid or ssid == SETUP_SSID or ssid in seen_ssids:
                        continue
                    
                    try:
                        signal = int(signal_str)
                    except ValueError:
                        signal = 0

                    seen_ssids.add(ssid)
                    networks.append({
                        "ssid": ssid,
                        "signal": signal,
                        "security": security if security else "Open"
                    })

        # Sort by signal strength descending
        networks.sort(key=lambda x: x["signal"], reverse=True)
    except Exception as e:
        print(f"[wifi] Scan error: {e}")

    return networks


def _validate_ssid(ssid: str) -> tuple[str | None, str | None]:
    """Validate Wi-Fi SSID (reject empty, leading '-', control chars, >32 UTF-8 bytes)."""
    cleaned = (ssid or "").strip()
    if not cleaned:
        return None, "SSID cannot be empty."
    if cleaned.startswith("-"):
        return None, "SSID cannot start with '-'."
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cleaned):
        return None, "SSID contains disallowed control characters."
    if len(cleaned.encode("utf-8")) > 32:
        return None, "SSID exceeds 32-byte Wi-Fi limit."
    return cleaned, None


def connect_network(ssid: str, password: str | None = None) -> tuple[bool, str]:
    """Attempt to connect wlan0 to the specified Wi-Fi network using NetworkManager."""
    cleaned_ssid, err = _validate_ssid(ssid)
    if err or not cleaned_ssid:
        return False, err or "Invalid SSID."
    ssid = cleaned_ssid

    pwd = (password or "").strip()
    if pwd and any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in pwd):
        return False, "Wi-Fi password contains disallowed control characters."

    # Connect through a profile of our own ("omega7-<ssid>") so saved profiles — the
    # home network in particular — are never modified or deleted. A stale profile of
    # ours is replaced; if the attempt fails, only the profile we just made is
    # removed and NetworkManager falls back to the previously known networks.
    profile = f"{_PROFILE_PREFIX}{ssid}"[:64]
    cmd = ["nmcli", "device", "wifi", "connect", ssid, "name", profile]
    if pwd:
        cmd.extend(["password", pwd])

    try:
        with _wifi_lock:
            print(f"[wifi] Connecting to '{ssid}'...")
            subprocess.run(["nmcli", "connection", "delete", "id", profile], capture_output=True, timeout=5)
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
            if p.returncode != 0:
                subprocess.run(["nmcli", "connection", "delete", "id", profile], capture_output=True, timeout=5)

        if p.returncode == 0:
            print(f"[wifi] Successfully connected to '{ssid}'")
            return True, f"Successfully connected to '{ssid}'."
        else:
            err = p.stderr.strip() or p.stdout.strip() or "Connection failed."
            print(f"[wifi] Connection error for '{ssid}': {err}")
            return False, f"Failed to connect to '{ssid}': {err}"
    except subprocess.TimeoutExpired:
        return False, f"Connection to '{ssid}' timed out."
    except Exception as e:
        return False, f"Connection error: {e}"
    finally:
        _invalidate_status_cache()


def start_hotspot(ssid: str = SETUP_SSID, password: str | None = None) -> tuple[bool, str]:
    """Start the WPA2 setup hotspot on wlan0 with a fresh random password (shown on the
    eye by the caller; never a fixed, published one)."""
    global _hotspot_password
    cleaned_ssid, err = _validate_ssid(ssid)
    if err or not cleaned_ssid:
        return False, err or "Invalid hotspot SSID."
    ssid = cleaned_ssid
    password = password or _new_hotspot_password()
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in password):
        return False, "Hotspot password contains disallowed control characters."
    _hotspot_password = password
    cmd = ["nmcli", "device", "wifi", "hotspot", "ifname", "wlan0", "ssid", ssid, "password", password]

    try:
        with _wifi_lock:
            print(f"[wifi] Starting hotspot AP '{ssid}'...")
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=20)

        if p.returncode == 0:
            print(f"[wifi] Hotspot AP '{ssid}' active.")
            return True, f"Hotspot '{ssid}' started successfully."
        else:
            err = p.stderr.strip() or p.stdout.strip() or "Hotspot creation failed."
            return False, f"Failed to start hotspot: {err}"
    except Exception as e:
        return False, f"Hotspot error: {e}"
    finally:
        _invalidate_status_cache()


def stop_hotspot() -> tuple[bool, str]:
    """Disconnect the setup hotspot if active."""
    try:
        with _wifi_lock:
            p = subprocess.run(["nmcli", "connection", "down", "Hotspot"], capture_output=True, text=True, timeout=10)
        return True, "Hotspot stopped."
    except Exception as e:
        return False, f"Error stopping hotspot: {e}"
    finally:
        _invalidate_status_cache()
