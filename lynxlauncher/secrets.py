"""Per-profile secrets (panel keys, bucket keys), kept out of profile.json.

profile.json gets copied, cloned and bundled into diagnostics, so a key must never live in
it. Secrets go in ~/.config/lynx-mod-launcher/secrets/<profile id>.json, readable only by
the owner. Environment variables and the older pelican.key file still work as fallbacks
where the caller chooses (see restarter.RestartConfig.api_key).
"""

from __future__ import annotations

import json
import os
from pathlib import Path


def secrets_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "lynx-mod-launcher" / "secrets"


def _path(profile_id: str) -> Path:
    if not profile_id or not profile_id.replace("-", "").isalnum():
        raise ValueError("bad profile id")
    return secrets_dir() / f"{profile_id}.json"


def _load(profile_id: str) -> dict:
    try:
        data = json.loads(_path(profile_id).read_text("utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def get(profile_id: str, key: str) -> str:
    if not profile_id:
        return ""
    value = _load(profile_id).get(key, "")
    return value if isinstance(value, str) else ""


def put(profile_id: str, key: str, value: str) -> None:
    data = _load(profile_id)
    if value:
        data[key] = value
    else:
        data.pop(key, None)
    path = _path(profile_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)  # never world-readable, even briefly
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(tmp, path)


def has(profile_id: str, key: str) -> bool:
    return bool(get(profile_id, key))
