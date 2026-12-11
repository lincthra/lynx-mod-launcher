"""Server status for the launcher window: is the Valheim server up, and how many are on.

Asks the game server directly with the Steam query (A2S_INFO) that Valheim answers on its game
port + 1, so it works for friends without any login. Where to ask:
  - on the publisher's PC: [server.restart] query from publish.toml (the LAN address), else
  - the "server" block the publisher put in the manifest ([launcher] status_query), which the
    launcher saves to <profile>/.lynx/server.json on every sync so it also works offline.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)


@dataclass
class Target:
    host: str
    port: int
    name: str = ""


@dataclass
class Status:
    online: bool
    players: int = 0
    max_players: int = 0
    name: str = ""
    error: str = ""

    def text(self, fallback_name: str = "Server") -> str:
        name = self.name or fallback_name
        if not self.online:
            return f"{name}: offline or starting up"
        noun = "player" if self.players == 1 else "players"
        return f"{name}: online, {self.players}/{self.max_players} {noun}"


def parse_hostport(value: str) -> Target | None:
    host, _, port = str(value).strip().rpartition(":")
    if not host or not port.isdigit():
        return None
    return Target(host.strip("[]"), int(port))


def find_target(profile_dir: Path, publisher_config: Path | None = None) -> Target | None:
    if publisher_config and publisher_config.is_file():
        try:
            from .publisher import load_config

            rc = load_config(publisher_config).server.restart
            if rc:
                return Target(rc.query_host, rc.query_port)
        except Exception as e:  # noqa: BLE001 - fall back to the manifest's address
            log.debug("publisher config has no usable server query: %s", e)
    try:
        info = json.loads((Path(profile_dir) / ".lynx" / "server.json").read_text("utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(info, dict):
        return None
    t = parse_hostport(info.get("query", ""))
    if t:
        t.name = str(info.get("name", ""))
    return t


def target_from_config(cfg, profile_dir: Path | None = None) -> Target | None:
    """Where to ask for a profile's own publish settings: its restart query, else its launcher status query."""
    rc = cfg.server.restart
    if rc:
        t = Target(rc.query_host, rc.query_port)
    else:
        t = parse_hostport(cfg.launcher_server.get("query", ""))
    if t:
        t.name = str(cfg.launcher_server.get("name", ""))
        return t
    return find_target(profile_dir, None) if profile_dir else None


def probe(target: Target, timeout: float = 3.0) -> Status:
    from .restarter import RestartError, query_players

    try:
        players, maxp, name = query_players(target.host, target.port, timeout=timeout)
    except (OSError, ValueError, RestartError) as e:
        return Status(False, error=str(e))
    return Status(True, players, maxp, name or target.name)
