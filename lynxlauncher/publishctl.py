"""Publish and server tools for the manager: the same lynx-publish runs as the launcher's
Server tools window, started as a child process with its output streamed to the page.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
from pathlib import Path

ACTIONS: dict[str, tuple[str, list[str]]] = {
    "check": ("Check publish", ["--no-server", "--dry-run"]),
    "publish": ("Publish", ["--no-server"]),
    "server-check": ("Check server update", ["--server-only", "--dry-run"]),
    "server-push": ("Update server", ["--server-only", "--no-restart"]),
    "restart-empty": ("Restart when empty", ["--restart-when-empty"]),
    "restart-now": ("Restart now", ["--restart-now"]),
    "restart-status": ("Restart status", ["--restart-status"]),
    "restart-cancel": ("Cancel restart", ["--restart-cancel"]),
}
SERVER_CHANGED = "Restart the Valheim server so it picks up"


def config_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "lynx-mod-launcher" / "publish.toml"


def _same(a: Path, b: Path) -> bool:
    try:
        return a.expanduser().resolve() == b.expanduser().resolve()
    except OSError:
        return False


def profile_state(prof, profiles_root: Path, probe_status: bool = True) -> dict:
    """The Publish page's state for one manager profile.

    mode "profile": it has its own publish settings (what Publish uses);
    mode "legacy":  no settings yet, but publish.toml still points at it, so the old way keeps working;
    mode "none":    it publishes nowhere yet.
    """
    from . import secrets
    from .publisher import PublishError, config_from_profile
    from .restarter import current_job, pin_required
    from .serverstatus import probe, target_from_config

    toml = state(profiles_root, probe_status)
    out = {"name": prof.name, "per_profile": False, "mode": "none", "config": toml.get("config", ""),
           "import_available": bool(toml.get("configured")), "settings": prof.publish or {},
           "has_pelican_key": secrets.has(prof.id, "pelican_key"),
           "pin_required": pin_required(), "configured": False, "status": None}
    if prof.publish is None:
        if toml.get("configured") and toml.get("managed_profile") == prof.name:
            toml.update({"mode": "legacy", "per_profile": False, "import_available": True, "settings": {},
                         "has_pelican_key": out["has_pelican_key"]})
            return toml
        return out
    try:
        cfg = config_from_profile(prof)
    except PublishError as e:
        out.update({"mode": "profile", "per_profile": True, "error": str(e)})
        return out
    out.update({"mode": "profile", "per_profile": True, "configured": True, "name": cfg.name, "source": str(cfg.source),
                "gale_source": None, "dest": cfg.dest, "managed_profile": prof.name, "server": bool(cfg.server.dest),
                "restart": cfg.server.restart is not None, "restart_waiting": bool(current_job()),
                "import_available": False})
    target = target_from_config(cfg, prof.path)
    if target and probe_status:
        st = probe(target, timeout=2.0)
        out["status"] = {"online": st.online, "players": st.players, "max": st.max_players, "text": st.text(cfg.name)}
    return out


def state(profiles_root: Path, probe_status: bool = True) -> dict:
    path = config_path()
    if not path.is_file():
        return {"configured": False, "config": str(path)}
    from .publisher import PublishError, load_config
    from .restarter import current_job, pin_required

    try:
        cfg = load_config(path)
    except PublishError as e:
        return {"configured": False, "config": str(path), "error": str(e)}
    managed = None
    if profiles_root.is_dir():
        for p in profiles_root.iterdir():
            if p.is_dir() and _same(p, cfg.source):
                managed = p.name
    gale_source = None  # publish.toml still points at a Gale profile
    try:
        from .publisher import gale_profile_path

        if _same(cfg.source.parent, gale_profile_path("x").parent):
            gale_source = cfg.source.name
    except Exception:  # noqa: BLE001
        pass
    out = {"configured": True, "config": str(path), "name": cfg.name, "source": str(cfg.source),
           "gale_source": gale_source,
           "dest": cfg.dest, "managed_profile": managed, "server": bool(cfg.server.dest),
           "restart": cfg.server.restart is not None, "restart_waiting": bool(current_job()),
           "pin_required": pin_required(), "status": None}
    from .serverstatus import find_target, probe

    target = find_target(cfg.source, path)
    if target and probe_status:
        st = probe(target, timeout=2.0)
        out["status"] = {"online": st.online, "players": st.players, "max": st.max_players,
                         "text": st.text(cfg.name)}
    return out


def set_source(profile_dir: Path) -> str:
    """Point publish.toml at a manager profile: source = "<dir>", and comment out profile = ….

    Only top-level lines (before the first [table]) are touched; the old file is kept as
    publish.toml.bak.
    """
    path = config_path()
    text = path.read_text("utf-8")
    lines = text.splitlines(keepends=True)
    first_table = next((i for i, l in enumerate(lines) if re.match(r"\s*\[", l)), len(lines))
    value = str(Path(profile_dir)).replace("\\", "\\\\").replace('"', '\\"')
    new_line = f'source = "{value}"  # set by Lynx Mod Manager\n'
    placed = False
    for i in range(first_table):
        if re.match(r"\s*source\s*=", lines[i]):
            lines[i] = new_line if not placed else "# " + lines[i]
            placed = True
        elif re.match(r"\s*profile\s*=", lines[i]):
            lines[i] = "# " + lines[i]
    if not placed:
        lines.insert(first_table, new_line)
    shutil.copy2(path, path.with_suffix(".toml.bak"))
    new = "".join(lines)
    import tomllib

    tomllib.loads(new)  # never write a file the publisher can't read
    tmp = path.with_suffix(".toml.tmp")
    tmp.write_text(new, "utf-8")
    os.replace(tmp, path)
    return str(path)


def run(action: str, job, cmd_prefix: list[str] | None = None, manager_profile: str | None = None) -> dict:
    """Run one lynx-publish action, appending its output to job.log. Blocks until it ends."""
    from .restarter import child_env, publisher_cmd

    label, args = ACTIONS[action]
    cmd = (cmd_prefix or publisher_cmd()) + args
    if manager_profile:
        cmd += ["--manager-profile", manager_profile]
    job.log.append(f"$ lynx-publish {' '.join(cmd[len(cmd_prefix or publisher_cmd()):])}")
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, errors="replace", env=child_env(), cwd=str(Path.home()))
    changed = False
    for line in proc.stdout:
        line = line.rstrip("\n")
        job.log.append(line)
        if SERVER_CHANGED in line:
            changed = True
    rc = proc.wait()
    job.log.append(f"[{label}: {'done' if rc == 0 else f'exit code {rc}'}]")
    if rc != 0:
        raise RuntimeError(f"{label} failed (exit code {rc}). The log above says why.")
    return {"server_changed": changed and action == "server-push"}
