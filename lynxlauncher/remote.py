"""Phone access: the manager reachable over Tailscale, behind a password.

Off until turned on in the manager's Settings page. When on, the manager listens on a
second address, this computer's Tailscale IP, on a fixed port (default 47823), so
a phone in the same tailnet can open http://<tailscale-ip>:47823 or the MagicDNS name. It
never listens on the LAN or the internet. Tailscale already encrypts the traffic.

Signing in takes the password set in Settings. That gives the phone a session (30 days)
stored as a hash in <data>/manager-settings.json. Five wrong passwords from one address
lock it out for 10 minutes.

"Keep running in the background" (Linux) installs a systemd user service that runs
`lynx-manager --no-window` at login, so the phone works while the window is closed.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

from .paths import user_data_dir

log = logging.getLogger(__name__)

DEFAULT_PORT = 47823
SESSION_DAYS = 30
MAX_FAILS = 5
LOCKOUT_SECONDS = 600
PBKDF2_ROUNDS = 200_000
SERVICE = "lynx-manager.service"


class RemoteError(Exception):
    pass


# -- settings --------------------------------------------------------------------------------

def settings_path() -> Path:
    return user_data_dir() / "manager-settings.json"


class Settings:
    """manager-settings.json: {"remote": {...}, "password": {...}, "sessions": {sha: {...}}}"""

    def __init__(self, path: Path | None = None):
        self.path = Path(path) if path else settings_path()
        self.lock = threading.Lock()
        self.data = self._load()

    def _load(self) -> dict:
        try:
            d = json.loads(self.path.read_text("utf-8"))
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)  # holds password and session hashes
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(self.data, f, indent=1)
        os.replace(tmp, self.path)

    @property
    def remote(self) -> dict:
        r = self.data.get("remote")
        return r if isinstance(r, dict) else {}

    @property
    def remote_enabled(self) -> bool:
        return bool(self.remote.get("enabled")) and self.has_password

    @property
    def port(self) -> int:
        try:
            return int(self.remote.get("port") or DEFAULT_PORT)
        except (TypeError, ValueError):
            return DEFAULT_PORT

    def set_remote(self, enabled: bool, port: int | None = None) -> None:
        with self.lock:
            r = dict(self.remote)
            r["enabled"] = bool(enabled)
            if port:
                if not 1024 <= int(port) <= 65535:
                    raise RemoteError("Pick a port between 1024 and 65535.")
                r["port"] = int(port)
            self.data["remote"] = r
            self.save()

    # password
    @property
    def has_password(self) -> bool:
        p = self.data.get("password")
        return isinstance(p, dict) and bool(p.get("hash"))

    def set_password(self, password: str) -> None:
        if len(password) < 8:
            raise RemoteError("Use at least 8 characters.")
        salt = secrets.token_hex(16)
        digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), PBKDF2_ROUNDS).hex()
        with self.lock:
            self.data["password"] = {"salt": salt, "hash": digest, "rounds": PBKDF2_ROUNDS}
            self.data["sessions"] = {}  # a new password signs every device out
            self.save()

    def check_password(self, password: str) -> bool:
        p = self.data.get("password")
        if not isinstance(p, dict) or not p.get("hash"):
            return False
        digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(p["salt"]),
                                     int(p.get("rounds", PBKDF2_ROUNDS))).hex()
        return hmac.compare_digest(digest, p["hash"])

    # sessions
    def _sessions(self) -> dict:
        s = self.data.get("sessions")
        if not isinstance(s, dict):
            s = {}
            self.data["sessions"] = s
        return s

    def new_session(self, device: str) -> str:
        token = secrets.token_urlsafe(32)
        now = time.time()
        with self.lock:
            sessions = self._sessions()
            for k in [k for k, v in sessions.items() if v.get("expires", 0) < now]:
                sessions.pop(k)
            sessions[_hash(token)] = {"device": device[:120], "created": int(now), "seen": int(now),
                                      "expires": int(now + SESSION_DAYS * 86400)}
            self.save()
        return token

    def session_ok(self, token: str) -> bool:
        if not token:
            return False
        s = self._sessions().get(_hash(token))
        if not s or s.get("expires", 0) < time.time():
            return False
        if time.time() - s.get("seen", 0) > 3600:  # note when a device was last used, at most hourly
            with self.lock:
                s["seen"] = int(time.time())
                self.save()
        return True

    def end_session(self, token: str) -> None:
        with self.lock:
            self._sessions().pop(_hash(token), None)
            self.save()

    def sessions(self) -> list[dict]:
        now = time.time()
        return sorted(({"id": k[:12], "device": v.get("device", ""), "created": v.get("created"), "seen": v.get("seen")}
                       for k, v in self._sessions().items() if v.get("expires", 0) >= now),
                      key=lambda s: -(s["seen"] or 0))

    def end_all_sessions(self) -> None:
        with self.lock:
            self.data["sessions"] = {}
            self.save()


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class RateLimiter:
    """Wrong passwords per address: MAX_FAILS within the lockout window locks it out."""

    def __init__(self, max_fails: int = MAX_FAILS, window: float = LOCKOUT_SECONDS):
        self.max_fails, self.window = max_fails, window
        self.fails: dict[str, list[float]] = {}
        self.lock = threading.Lock()

    def blocked(self, addr: str) -> float:
        """Seconds until addr may try again (0 = now)."""
        with self.lock:
            recent = [t for t in self.fails.get(addr, []) if time.time() - t < self.window]
            self.fails[addr] = recent
            if len(recent) >= self.max_fails:
                return self.window - (time.time() - recent[0])
            return 0.0

    def failed(self, addr: str) -> None:
        with self.lock:
            self.fails.setdefault(addr, []).append(time.time())

    def succeeded(self, addr: str) -> None:
        with self.lock:
            self.fails.pop(addr, None)


# -- Tailscale ---------------------------------------------------------------------------------

def _run(cmd: list[str]) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=4).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def _in_tailnet(ip: str) -> bool:
    parts = ip.split(".")
    return len(parts) == 4 and parts[0] == "100" and 64 <= int(parts[1]) <= 127  # 100.64.0.0/10


def tailscale_info() -> dict:
    """{"ip": "100.x.y.z" or None, "names": [MagicDNS name, host name], "running": bool}"""
    exe = shutil.which("tailscale")
    info: dict = {"ip": None, "names": [], "installed": bool(exe)}
    if exe:
        try:
            st = json.loads(_run([exe, "status", "--json"]) or "{}")
        except ValueError:
            st = {}
        me = st.get("Self") or {}
        for ip in me.get("TailscaleIPs") or []:
            if _in_tailnet(ip):
                info["ip"] = ip
                break
        dns = str(me.get("DNSName") or "").rstrip(".")
        host = str(me.get("HostName") or "")
        info["names"] = [n for n in (dns, host.lower()) if n]
        if not info["ip"]:
            for line in _run([exe, "ip", "-4"]).splitlines():
                if _in_tailnet(line.strip()):
                    info["ip"] = line.strip()
                    break
    if not info["ip"] and sys.platform.startswith("linux"):  # Tailscale without its CLI on PATH
        for m in re.finditer(r"inet (\d+\.\d+\.\d+\.\d+)/", _run(["ip", "-4", "-o", "addr"])):
            if _in_tailnet(m.group(1)):
                info["ip"] = m.group(1)
                break
    info["running"] = bool(info["ip"])
    return info


def serve_points_at(ip: str, port: int) -> bool:
    """Is `tailscale serve` proxying HTTPS to our listener?"""
    exe = shutil.which("tailscale")
    return bool(exe) and f"{ip}:{port}" in _run([exe, "serve", "status", "--json"])


# -- background service (Linux, systemd --user) ---------------------------------------------------

def _unit_path() -> Path:
    base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / "systemd" / "user" / SERVICE


def manager_command() -> list[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable, "--lynx-manager", "--no-window"]
    found = shutil.which("lynx-manager")
    return [found, "--no-window"] if found else [sys.executable, "-m", "lynxlauncher.manager_app", "--no-window"]


def service_supported() -> bool:
    return sys.platform.startswith("linux") and bool(shutil.which("systemctl"))


def service_enabled() -> bool:
    return service_supported() and _unit_path().is_file() and \
        _run(["systemctl", "--user", "is-enabled", SERVICE]).strip() == "enabled"


def service_active() -> bool:
    return service_supported() and _run(["systemctl", "--user", "is-active", SERVICE]).strip() == "active"


def enable_service() -> None:
    if not service_supported():
        raise RemoteError("Running in the background needs systemd (Linux) for now.")
    cmd = " ".join(f'"{c}"' if " " in c else c for c in manager_command())
    unit = (f"[Unit]\nDescription=Lynx Mod Manager (phone access)\nAfter=network-online.target\n\n"
            f"[Service]\nExecStart={cmd}\nRestart=on-failure\nRestartSec=10\n\n[Install]\nWantedBy=default.target\n")
    path = _unit_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(unit, "utf-8")
    for args in (["daemon-reload"], ["enable", SERVICE]):
        r = subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True)
        if r.returncode != 0:
            raise RemoteError(f"systemctl {' '.join(args)} failed: {r.stderr.strip() or r.stdout.strip()}")


def disable_service() -> None:
    if not service_supported():
        return
    subprocess.run(["systemctl", "--user", "disable", "--now", SERVICE], capture_output=True)
    _unit_path().unlink(missing_ok=True)
    subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True)


def start_service() -> None:
    subprocess.run(["systemctl", "--user", "start", SERVICE], capture_output=True)
