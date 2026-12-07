"""Copy Gale profiles into the manager (Gale's own profile is left untouched)."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

from .modupdates import _query_profiles, gale_data_dir
from .profiles import ModRecord, Profile, ProfileStore, now_iso

_FULL = re.compile(r"^(?P<owner>[^-]+)-(?P<name>.+)-(?P<version>\d+(?:\.\d+)*(?:-[\w.]+)?)$")


@dataclass
class GaleProfile:
    name: str
    path: Path
    mods: list

    @property
    def mod_count(self) -> int:
        return len(self.mods)


def gale_profiles(db: Path | None = None) -> list[GaleProfile]:
    db = db or gale_data_dir() / "data.sqlite3"
    if not db.is_file():
        return []
    out = []
    for name, path, mods in _query_profiles(db):
        pdir = Path(path) if path else db.parent / "valheim" / "profiles" / name
        try:
            parsed = json.loads(mods)
        except (TypeError, ValueError):
            parsed = []
        if pdir.is_dir():
            out.append(GaleProfile(name, pdir, parsed if isinstance(parsed, list) else []))
    out.sort(key=lambda g: g.name.lower())
    return out


def records_from_gale(mods: list, profile_dir: Path) -> list[ModRecord]:
    out: list[ModRecord] = []
    plugin_dirs = {p.name.partition("-")[2].lower(): p.name
                   for p in (profile_dir / "BepInEx" / "plugins").glob("*-*") if p.is_dir()}
    for m in mods:
        if not isinstance(m, dict):
            continue
        enabled = m.get("enabled") is not False
        full = m.get("fullName")
        if isinstance(full, str):
            fm = _FULL.match(full)
            if fm:
                backend = str(m.get("backend") or "Thunderstore").lower()
                out.append(ModRecord(f"{fm['owner']}-{fm['name']}", fm["version"],
                                     backend if backend in ("thunderstore", "hexium") else "thunderstore", enabled))
            continue
        name, author, version = m.get("name"), m.get("author"), m.get("version")
        if isinstance(name, str) and name:
            ident = f"{author}-{name}" if isinstance(author, str) and author else plugin_dirs.get(name.lower(), name)
            out.append(ModRecord(ident, str(version or ""), None, enabled))
    return out


def import_profile(store: ProfileStore, gale: GaleProfile, new_name: str, progress=None) -> Profile:
    data = {"created": now_iso(), "imported_from": f"gale:{gale.name}", "mods": []}
    prof = store.add_copy(gale.path, new_name, data, progress)
    prof.set_records(records_from_gale(gale.mods, prof.path))
    prof.save()
    return prof
