"""The manager's own mod profiles.

Each profile is a folder under <data>/profiles/<name>/ laid out like a Gale profile
(BepInEx/, doorstop files, …) plus a profile.json that lists its mods:

    {"schema": 1, "name": "AtlanticaPoV", "created": "2026-12-07T01:40:00Z",
     "imported_from": "gale:AtlanticaPoV",
     "mods": [{"ident": "treextr-PathOfValheiman", "version": "6.0.16",
               "backend": "thunderstore", "enabled": true}, …]}

"ident" is Thunderstore's Owner-Name. "backend" is thunderstore, hexium or null for a
mod imported from a zip. Files are always independent copies (see cowcopy), so changing
one profile can never change another.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .cowcopy import copy_tree
from .paths import user_data_dir

SCHEMA = 1
PROFILE_JSON = "profile.json"
MOD_DIRS = ("BepInEx/plugins", "BepInEx/patchers", "BepInEx/core", "BepInEx/monomod")
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.()+-]{0,63}$")
_WIN_RESERVED = {"con", "prn", "aux", "nul"} | {f"com{i}" for i in range(1, 10)} | {f"lpt{i}" for i in range(1, 10)}


class ProfileError(Exception):
    pass


def check_name(name: str) -> str:
    name = (name or "").strip()
    if not _NAME.match(name) or name.endswith((".", " ")) or name.split(".")[0].lower() in _WIN_RESERVED:
        raise ProfileError("Use 1–64 letters, numbers, spaces or _ . ( ) + -, starting with a letter or number.")
    return name


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


@dataclass
class ModRecord:
    ident: str
    version: str
    backend: str | None = "thunderstore"
    enabled: bool = True
    pinned: bool = False  # kept at this version on purpose: update checks skip it

    @property
    def owner(self) -> str:
        return self.ident.partition("-")[0] if "-" in self.ident else ""

    @property
    def name(self) -> str:
        return self.ident.partition("-")[2] if "-" in self.ident else self.ident


@dataclass
class ModView:
    """What the manager shows for one mod in a profile."""
    ident: str
    name: str
    owner: str
    version: str
    backend: str | None
    enabled: bool
    description: str = ""
    files: int = 0
    size: int = 0
    has_icon: bool = False
    tracked: bool = True  # False: a folder in BepInEx with no entry in profile.json
    pinned: bool = False
    changed: int = 0  # newest modification time of the mod's folders (install/update time)
    dependencies: list = field(default_factory=list)  # "Owner-Name-1.2.3", from the mod's manifest


def _dir_stats(folder: Path) -> tuple[int, int]:
    files = size = 0
    for root, _d, names in os.walk(folder):
        for n in names:
            try:
                size += os.stat(os.path.join(root, n)).st_size
                files += 1
            except OSError:
                pass
    return files, size


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text("utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


@dataclass
class Profile:
    path: Path
    data: dict = field(default_factory=dict)

    @property
    def name(self) -> str:
        return self.path.name

    @classmethod
    def load(cls, path: Path) -> "Profile":
        return cls(Path(path), _read_json(Path(path) / PROFILE_JSON))

    @property
    def id(self) -> str:
        """A stable id that survives renames; keys the profile's secrets file."""
        if not isinstance(self.data.get("id"), str) or not self.data["id"]:
            self.data["id"] = uuid.uuid4().hex
        return self.data["id"]

    @property
    def publish(self) -> dict | None:
        """This profile's own publish settings (same shape as publish.toml, no secrets)."""
        pub = self.data.get("publish")
        return pub if isinstance(pub, dict) and pub else None

    def save(self) -> None:
        self.data["schema"] = SCHEMA
        self.data["name"] = self.name
        self.id  # make sure there is one
        tmp = self.path / (PROFILE_JSON + ".tmp")
        tmp.write_text(json.dumps(self.data, indent=1) + "\n", "utf-8")
        os.replace(tmp, self.path / PROFILE_JSON)

    def records(self) -> list[ModRecord]:
        out = []
        for m in self.data.get("mods", []):
            if isinstance(m, dict) and isinstance(m.get("ident"), str):
                out.append(ModRecord(m["ident"], str(m.get("version", "")), m.get("backend"),
                                     m.get("enabled", True) is not False, m.get("pinned") is True))
        return out

    def set_records(self, records: list[ModRecord]) -> None:
        self.data["mods"] = [asdict(r) for r in records]

    def mod_folders(self, ident: str) -> list[Path]:
        return [self.path / d / ident for d in MOD_DIRS if (self.path / d / ident).is_dir()]

    def mod_manifest(self, ident: str) -> dict:
        for folder in self.mod_folders(ident):
            for name in ("manifest.json", "manifest.json.old"):  # .old: a disabled mod (Gale style)
                data = _read_json(folder / name)
                if data:
                    return data
        return {}

    def icon_path(self, ident: str) -> Path | None:
        for folder in self.mod_folders(ident):
            for name in ("icon.png", "icon.png.old"):
                if (folder / name).is_file():
                    return folder / name
        return None

    def has_bepinex(self) -> bool:
        return (self.path / "BepInEx" / "core" / "BepInEx.Preloader.dll").is_file()

    def untracked(self) -> list[str]:
        """Mod folders (Owner-Name) in BepInEx that profile.json doesn't list."""
        seen = {r.ident.lower() for r in self.records()}
        out: list[str] = []
        for d in MOD_DIRS:
            folder = self.path / d
            if not folder.is_dir():
                continue
            for sub in sorted(folder.iterdir()):
                if sub.is_dir() and "-" in sub.name and sub.name.lower() not in seen:
                    seen.add(sub.name.lower())
                    out.append(sub.name)
        return out

    def mods(self) -> list[ModView]:
        views = []
        for r in self.records():
            v = self._view(r.ident, r.version, r.backend, r.enabled, True)
            v.pinned = r.pinned
            views.append(v)
        # folders nobody listed (dropped in by hand, or left over): show them so nothing hides
        for ident in self.untracked():
            version = str(self.mod_manifest(ident).get("version_number", ""))
            views.append(self._view(ident, version, None, True, False))
        views.sort(key=lambda v: v.name.lower())
        return views

    def _view(self, ident: str, version: str, backend, enabled: bool, tracked: bool) -> ModView:
        owner, _, name = ident.partition("-") if "-" in ident else ("", "", ident)
        files = size = changed = 0
        for folder in self.mod_folders(ident):
            f, s = _dir_stats(folder)
            files += f
            size += s
            try:
                changed = max(changed, int(folder.stat().st_mtime))
            except OSError:
                pass
        manifest = self.mod_manifest(ident)
        desc = manifest.get("description", "")
        deps = [d for d in manifest.get("dependencies") or [] if isinstance(d, str)]
        return ModView(ident, name.replace("_", " "), owner, version, backend, enabled,
                       desc if isinstance(desc, str) else "", files, size, self.icon_path(ident) is not None, tracked,
                       False, changed, deps)

    def summary(self) -> dict:
        files, size = _dir_stats(self.path)
        return {"name": self.name, "mods": len(self.records()) + len(self.untracked()), "files": files, "size": size,
                "created": self.data.get("created", ""), "imported_from": self.data.get("imported_from", ""),
                "bepinex": self.has_bepinex(), "publishes": self.publish is not None}


class ProfileStore:
    def __init__(self, root: Path | None = None):
        self.root = Path(root) if root else user_data_dir() / "profiles"
        self.trash = self.root.parent / "profiles-trash"

    def list(self) -> list[Profile]:
        if not self.root.is_dir():
            return []
        out = [Profile.load(p) for p in sorted(self.root.iterdir(), key=lambda p: p.name.lower())
               if p.is_dir() and not p.name.endswith(".lynx-copying") and (p / PROFILE_JSON).is_file()]
        return out

    def path_for(self, name: str) -> Path:
        return self.root / check_name(name)

    def get(self, name: str) -> Profile:
        p = self.path_for(name)
        if not (p / PROFILE_JSON).is_file():
            raise ProfileError(f"There's no profile called {name!r}.")
        return Profile.load(p)

    def _free(self, name: str) -> Path:
        p = self.path_for(name)
        taken = {q.name.lower() for q in self.root.iterdir()} if self.root.is_dir() else set()
        if p.exists() or p.name.lower() in taken:
            raise ProfileError(f"A profile called {name!r} already exists.")
        return p

    def create(self, name: str) -> Profile:
        p = self._free(name)
        p.mkdir(parents=True)
        prof = Profile(p, {"created": now_iso(), "mods": []})
        prof.save()
        return prof

    def add_copy(self, src_dir: Path, name: str, data: dict, progress=None) -> Profile:
        """Make a profile by copying a folder (used by clone and Gale import)."""
        dst = self._free(name)
        self.root.mkdir(parents=True, exist_ok=True)
        copy_tree(src_dir, dst, progress, skip=lambda rel: rel in (PROFILE_JSON, PROFILE_JSON + ".tmp"))
        prof = Profile(dst, data)
        prof.save()
        return prof

    def publish_conflict(self, prof: Profile, settings: dict) -> str | None:
        """Two profiles must not publish (or push a server) to the same place: they would overwrite each other."""
        def places(d: dict) -> dict[str, str]:
            out = {}
            for label, value in (("storage", d.get("dest")), ("game server", (d.get("server") or {}).get("dest"))):
                if isinstance(value, str) and value.strip():
                    out[label] = value.strip().rstrip("/\\").lower()
            return out

        mine = places(settings)
        for other in self.list():
            if other.path.name == prof.path.name or other.publish is None:
                continue
            for label, value in places(other.publish).items():
                if mine.get(label) == value:
                    return f"{other.name} already uses that {label} ({value}). Each profile needs its own."
        return None

    def clone(self, name: str, new_name: str, progress=None) -> Profile:
        src = self.get(name)
        data = json.loads(json.dumps(src.data))
        data["created"] = now_iso()
        data["cloned_from"] = src.name
        data.pop("id", None)       # a clone is a new profile ...
        data.pop("publish", None)  # ... and must never publish to the same place as the original
        return self.add_copy(src.path, new_name, data, progress)

    def rename(self, name: str, new_name: str) -> Profile:
        src = self.get(name)
        new_name = check_name(new_name)
        if new_name.lower() == name.lower() and new_name != name:  # case-only rename
            tmp = src.path.with_name(src.path.name + ".lynx-renaming")
            os.replace(src.path, tmp)
            os.replace(tmp, self.root / new_name)
        else:
            os.replace(src.path, self._free(new_name))
        prof = Profile.load(self.root / new_name)
        prof.save()
        return prof

    def delete(self, name: str) -> Path:
        """Move the profile to profiles-trash (nothing is really deleted)."""
        src = self.get(name)
        self.trash.mkdir(parents=True, exist_ok=True)
        dst = self.trash / f"{src.name}-{time.strftime('%Y%m%d-%H%M%S')}"
        shutil.move(str(src.path), str(dst))
        return dst
