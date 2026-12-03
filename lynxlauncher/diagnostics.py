"""One-click "Save diagnostics": a zip on the desktop a friend can send to whoever runs the server.

Holds what's needed to see what's actually on their PC, and nothing private:
  - summary.txt: launcher version, OS, game folder, launch mode, pack address, server status
  - launcher.log (+ the previous one) and the game's BepInEx LogOutput.log
  - files.txt: every file in the launcher's profile with size and SHA-256, plus how each one
    compares with the published pack (same / different / missing / extra)
  - the launcher's own bookkeeping (installed.json, server.json)
No config file contents go in, only names and hashes: configs can hold passwords
(AutoServerPassword) and per-character data.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import subprocess
import sys
import time
import zipfile
from pathlib import Path

from . import APP_NAME, __version__
from .manifest import Manifest

STATE_DIRNAME = ".lynx"


def desktop_dir() -> Path:
    home = Path.home()
    if sys.platform.startswith("linux"):
        try:
            out = subprocess.run(["xdg-user-dir", "DESKTOP"], capture_output=True, text=True, timeout=3).stdout.strip()
            if out and Path(out).is_dir() and Path(out) != home:
                return Path(out)
        except (OSError, subprocess.SubprocessError):
            pass
    for d in (home / "Desktop", home / "OneDrive" / "Desktop"):
        if d.is_dir():
            return d
    return home


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def file_report(profile: Path, manifest: Manifest | None) -> str:
    published = {e.path.lower(): e for e in manifest.files} if manifest else {}
    seen = set()
    lines = ["status     size        sha256                                                            path"]
    for p in sorted(profile.rglob("*")):
        if not p.is_file() or STATE_DIRNAME in p.relative_to(profile).parts:
            continue
        rel = p.relative_to(profile).as_posix()
        if "password" in rel.lower():  # not even a hash of saved server passwords
            lines.append(f"{'private':<10} {'':>10}  {'':64}  {rel}")
            published.pop(rel.lower(), None)
            continue
        try:
            size, digest = p.stat().st_size, _sha256(p)
        except OSError as e:
            lines.append(f"unreadable {'':>10}  {'':64}  {rel}  ({e})")
            continue
        entry = published.get(rel.lower())
        if entry is None:
            status = "extra" if manifest else "-"
        else:
            seen.add(rel.lower())
            status = "same" if entry.sha256 == digest else "DIFFERENT"
        lines.append(f"{status:<10} {size:>10}  {digest}  {rel}")
    for key, e in sorted(published.items()):
        if key not in seen:
            lines.append(f"{'MISSING':<10} {e.size:>10}  {e.sha256}  {e.path}")
    return "\n".join(lines) + "\n"


def save(core, log_path: Path, server_line: str = "", out_dir: Path | None = None) -> Path:
    """Write the zip and return its path. `core` is the LauncherCore."""
    out_dir = out_dir or desktop_dir()
    out_dir.mkdir(parents=True, exist_ok=True)
    dest = out_dir / f"LynxDiagnostics-{time.strftime('%Y%m%d-%H%M')}.zip"
    profile = Path(core.profile_dir)
    state = profile / STATE_DIRNAME
    manifest = None
    try:
        manifest = Manifest.from_json((state / "manifest.json").read_text("utf-8"))
    except (OSError, ValueError):
        pass
    s = core.settings
    summary = [
        f"{APP_NAME} {__version__}",
        f"saved: {time.strftime('%Y-%m-%d %H:%M:%S %Z')}",
        f"system: {platform.platform()} / Python {platform.python_version()} / frozen={getattr(sys, 'frozen', False)}",
        f"game folder: {getattr(s, 'game_dir', '') or '(auto)'}",
        f"launch mode: {getattr(s, 'launch_mode', '?')}",
        f"pack address: {getattr(core, 'manifest_url', '?')}",
        f"profile: {profile}",
        f"published pack: {manifest.name + ' version ' + manifest.version if manifest else 'unknown (never synced?)'}",
        f"server: {server_line or 'unknown'}",
    ]
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("summary.txt", "\n".join(summary) + "\n")
        for src, name in ((log_path, "launcher.log"), (log_path.with_name(log_path.name + ".1"), "launcher.log.1"),
                          (profile / "BepInEx" / "LogOutput.log", "LogOutput.log"),
                          (state / "installed.json", "installed.json"), (state / "server.json", "server.json")):
            if src.is_file():
                z.write(src, name)
        z.writestr("files.txt", file_report(profile, manifest))
    return dest
