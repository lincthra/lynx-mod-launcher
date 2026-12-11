"""Update mods in Michael's Gale profile without opening Gale.

What it does, per mod that has a newer version on Thunderstore or Hexium:
  1. finds the newest released version in the site's package index (the same index Gale reads,
     so the package/version IDs written to Gale's database are the ones Gale itself would use);
  2. downloads the package zip and lays its files out exactly the way Gale's installer does
     (plugins/ patchers/ core/ monomod/ SlimVML/ go into BepInEx/<dir>/<Owner-Name>/, files with
     no such folder go into BepInEx/plugins/<Owner-Name>/, config/ goes into BepInEx/config/);
  3. swaps the old BepInEx/<dir>/<Owner-Name> folders for the new ones, after moving the old
     ones into a backup folder;
  4. updates the mod's entry in Gale's database (fullName + versionUuid, or version for mods
     imported from a zip), so Gale shows the new version next time it opens.

Safety rules (Michael tests on the live server, so nothing destructive by default):
  - Gale must be closed: it keeps the profile in memory and would write the old versions back.
  - everything is downloaded and checked before anything in the profile changes;
  - config files a package ships are only added when missing, never overwritten;
  - disabled mods are left alone;
  - an update whose new version needs a mod that isn't installed is skipped and reported
    (install that one in Gale); a needed mod that's installed but too old is updated as well;
  - the old folders and a copy of Gale's database go to
    ~/.local/state/lynx-mod-launcher/mod-backups/<time>/ (the last 5 runs are kept).
"""

from __future__ import annotations

import gzip
import json
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Callable

from .modupdates import BACKENDS, SKIP, _norm, gale_data_dir, is_newer, parse_version

log = logging.getLogger(__name__)

INDEX_URL = {
    "thunderstore": "https://thunderstore.io/c/valheim/api/v1/package-listing-index/",
    "hexium": "https://valheim.hexium.gg/api/v1/package-listing-index/",
}
DB_BACKEND = {"thunderstore": "Thunderstore", "hexium": "Hexium"}

# Gale's BepInEx install rules for Valheim (game/mod_loader.rs + games.json): name -> target.
SEPARATED = {"plugins": "BepInEx/plugins", "patchers": "BepInEx/patchers", "monomod": "BepInEx/monomod",
             "core": "BepInEx/core", "slimvml": "BepInEx/SlimVML"}
CONFIG = ("config", "BepInEx/config")
MONOMOD_EXT = ".mm.dll"
KEEP_BACKUPS = 5


class ModInstallError(Exception):
    pass


# -- what's installed (raw Gale entries, so they can be written back) ----------------


@dataclass
class GaleEntry:
    index: int
    raw: dict
    owner: str
    name: str
    version: str
    backend: str | None  # None: imported from a zip
    package_uuid: str = ""
    enabled: bool = True

    @property
    def ident(self) -> str:
        return f"{self.owner}-{self.name}"


_FULL = re.compile(r"^(?P<owner>[^-]+)-(?P<name>.+)-(?P<version>\d+(?:\.\d+)*(?:-[\w.]+)?)$")


def parse_entries(mods: list, plugin_owners: dict[str, str]) -> list[GaleEntry]:
    out = []
    for i, m in enumerate(mods if isinstance(mods, list) else []):
        if not isinstance(m, dict):
            continue
        enabled = m.get("enabled") is not False
        full = m.get("fullName")
        if isinstance(full, str):
            fm = _FULL.match(full)
            if fm:
                backend = str(m.get("backend") or "Thunderstore").lower()
                out.append(GaleEntry(i, m, fm["owner"], fm["name"], fm["version"],
                                     backend if backend in BACKENDS else "thunderstore",
                                     str(m.get("packageUuid", "")), enabled))
            continue
        name, version = m.get("name"), m.get("version")
        if isinstance(name, str) and name and version:
            owner = m.get("author") or plugin_owners.get(name, "")
            if owner:
                out.append(GaleEntry(i, m, owner, name, str(version), None, "", enabled))
    return out


def plugin_owners(profile_dir: Path) -> dict[str, str]:
    owners = {}
    for sub in SEPARATED.values():
        d = Path(profile_dir) / sub
        if d.is_dir():
            for p in d.iterdir():
                owner, sep, name = p.name.partition("-")
                if sep and p.is_dir():
                    owners.setdefault(name, owner)
    return owners


def find_profile_row(db: Path, profile_dir: Path) -> tuple[int, list]:
    con = sqlite3.connect(str(db), timeout=5)
    try:
        rows = con.execute("SELECT id, name, path, mods FROM profiles").fetchall()
    finally:
        con.close()
    want = _norm(profile_dir)
    for pid, name, path, mods in rows:
        if (path and _norm(Path(path)) == want) or (not path and name == Path(profile_dir).name):
            return pid, json.loads(mods)
    raise ModInstallError(f"Gale has no profile at {profile_dir}")


# -- the sites' package index ------------------------------------------------------------


@dataclass
class Release:
    backend: str
    owner: str
    name: str
    version: str
    package_uuid: str
    version_uuid: str
    download_url: str
    file_size: int = 0
    dependencies: list[str] = field(default_factory=list)

    @property
    def ident(self) -> str:
        return f"{self.owner}-{self.name}"


def _latest_released(versions: list, allow_pre: bool) -> dict | None:
    best = None
    for v in versions:
        num = str(v.get("version_number", ""))
        if not num or ("-" in num and not allow_pre):
            continue
        if best is None or is_newer(num, best["version_number"]):
            best = v
    return best


def _gunzip(data: bytes) -> bytes:
    while data[:2] == b"\x1f\x8b":  # the index files are gzip (sometimes served gzip-encoded too)
        data = gzip.decompress(data)
    return data


def fetch_releases(get_bytes: Callable[..., bytes], backend: str, wanted: dict[str, str],
                   allow_pre: set[str] = frozenset()) -> dict[str, Release]:
    """wanted: {"Owner-Name": package_uuid or ""}. Returns the newest release per ident found.

    Reads the site's chunked package index (gzip JSON), like Gale does, keeping only the
    packages asked for."""
    index = json.loads(_gunzip(get_bytes(INDEX_URL[backend])))
    by_uuid = {u: ident for ident, u in wanted.items() if u}
    found: dict[str, Release] = {}
    for url in index:
        try:
            packages = json.loads(_gunzip(get_bytes(url, 512 * 1024 * 1024)))
        except Exception as e:  # noqa: BLE001
            raise ModInstallError(f"couldn't read {backend}'s package list: {e}") from e
        for p in packages:
            ident = by_uuid.get(str(p.get("uuid4", ""))) or (p.get("full_name") if p.get("full_name") in wanted else None)
            if not ident:
                continue
            v = _latest_released(p.get("versions", []), ident in allow_pre)
            if not v:
                continue
            found[ident] = Release(backend, p.get("owner", ""), p.get("name", ""), v["version_number"],
                                   str(p.get("uuid4", "")), str(v.get("uuid4", "")), v.get("download_url", ""),
                                   int(v.get("file_size") or 0), list(v.get("dependencies") or []))
    return found


# -- planning -----------------------------------------------------------------------------


@dataclass
class PlannedUpdate:
    entry: GaleEntry
    release: Release

    def line(self) -> str:
        site = "Hexium" if self.release.backend == "hexium" else "Thunderstore"
        return f"{self.entry.name} {self.entry.version} → {self.release.version} ({site})"


@dataclass
class Plan:
    updates: list[PlannedUpdate] = field(default_factory=list)
    blocked: list[str] = field(default_factory=list)


_DEP = re.compile(r"^(?P<ident>.+)-(?P<version>\d+(?:\.\d+)*)$")


def plan_updates(entries: list[GaleEntry], releases: dict[str, dict[str, Release]]) -> Plan:
    """releases: backend -> ident -> newest Release."""
    installed = {e.ident: e for e in entries}
    candidates: dict[str, PlannedUpdate] = {}
    for e in entries:
        if not e.enabled or e.ident in SKIP:
            continue
        options = [releases.get(b, {}).get(e.ident) for b in ([e.backend] if e.backend else BACKENDS)]
        best = None
        for r in options:
            if r and is_newer(r.version, e.version) and (best is None or is_newer(r.version, best.version)):
                best = r
        if best:
            candidates[e.ident] = PlannedUpdate(e, best)

    plan = Plan()
    changed = True
    blocked: dict[str, str] = {}
    while changed:  # pull in installed dependencies that are too old; drop updates that can't be met
        changed = False
        for ident, upd in list(candidates.items()):
            for dep in upd.release.dependencies:
                m = _DEP.match(dep)
                if not m or m["ident"] in SKIP:
                    continue
                need_ident, need_ver = m["ident"], m["version"]
                have = installed.get(need_ident)
                if have is None:
                    blocked[ident] = f"{upd.line()}: needs {need_ident} {need_ver}, which isn't installed (add it in Gale)"
                    del candidates[ident]
                    changed = True
                    break
                current = candidates[need_ident].release.version if need_ident in candidates else have.version
                if parse_version(current) < parse_version(need_ver):
                    blocked[ident] = f"{upd.line()}: needs {need_ident} {need_ver}, but only {current} is available"
                    del candidates[ident]
                    changed = True
                    break
    plan.updates = sorted(candidates.values(), key=lambda u: u.entry.name.lower())
    plan.blocked = sorted(blocked.values())
    return plan


# -- Gale's file layout -----------------------------------------------------------------


def map_file(path: str, ident: str) -> str | None:
    """Where Gale puts a file from the package zip, relative to the profile (None = skip)."""
    parts = [p for p in PurePosixPath(path.replace("\\", "/")).parts if p not in ("", ".", "/")]
    if not parts or parts[-1] in ("", ".."):
        return None
    prev: list[str] = []
    rest = list(parts)
    match = None
    while rest:
        comp = rest.pop(0)
        if comp == "..":
            if prev:
                prev.pop()
            continue
        prev.append(comp)
        low = comp.lower()
        if low in SEPARATED:
            match = ("sep", SEPARATED[low])
            break
        if low == CONFIG[0]:
            match = ("config", CONFIG[1])
            break
        if low.endswith(MONOMOD_EXT):
            match = ("sep", SEPARATED["monomod"])
            break
    if match is None:  # no known folder: the plugins folder, flattened
        return f"{SEPARATED['plugins']}/{ident}/{prev[-1]}"
    kind, target = match
    tail = rest if rest else [prev[-1]]
    if any(p == ".." for p in tail):
        return None
    if kind == "sep":
        return "/".join([target, ident, *tail])
    return "/".join([target, *tail])


def unique_paths(written: list[str]) -> list[str]:
    """Drop repeats, keeping the first position. Two zip entries can map to one path (the
    plugins folder is flattened, e.g. Translations/English/X.json and Translations/Turkish/X.json):
    the later one has already overwritten the file, as in Gale, and it must be moved only once."""
    return list(dict.fromkeys(written))


def stage_package(zip_path: Path, ident: str, stage: Path) -> list[str]:
    """Extract a package into stage/ in profile layout. Returns the relative paths written."""
    written = []
    with zipfile.ZipFile(zip_path) as z:
        for info in z.infolist():
            if info.is_dir():
                continue
            rel = map_file(info.filename, ident)
            if rel is None:
                continue
            dest = stage / rel
            if not str(dest.resolve()).startswith(str(stage.resolve())):
                raise ModInstallError(f"{ident}: unsafe path in zip: {info.filename}")
            dest.parent.mkdir(parents=True, exist_ok=True)
            with z.open(info) as src, open(dest, "wb") as out:
                shutil.copyfileobj(src, out)
            written.append(rel)
    written = unique_paths(written)
    if not any(r.startswith(tuple(SEPARATED.values())) for r in written):
        raise ModInstallError(f"{ident}: the package has no mod files in it")
    return written


# -- applying -----------------------------------------------------------------------------


def gale_running(proc: Path = Path("/proc")) -> bool:
    if proc.is_dir():  # Linux (or a test's fake /proc)
        for d in proc.iterdir():
            if d.name.isdigit():
                try:
                    if d.joinpath("comm").read_text().strip().lower() == "gale":
                        return True
                except OSError:
                    pass
        return False
    if os.name == "nt":
        import subprocess

        try:
            out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq gale.exe"], capture_output=True, text=True).stdout
        except OSError:
            return False
        return "gale.exe" in out.lower()
    return False


def backups_root() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "lynx-mod-launcher" / "mod-backups"


def apply_updates(plan: Plan, profile_dir: Path, db: Path, download: Callable[[str, Path], None],
                  out: Callable[[str], None] = print, proc: Path = Path("/proc")) -> int:
    if not plan.updates:
        return 0
    if gale_running(proc):
        raise ModInstallError("Gale is running. Close it first: it would write the old versions back.")
    profile_dir = Path(profile_dir)
    backup = backups_root() / time.strftime("%Y%m%d-%H%M%S")
    work = Path(tempfile.mkdtemp(prefix="lynx-modupdate-"))
    try:
        # 1. download and stage everything; nothing in the profile has changed yet
        staged: dict[str, tuple[PlannedUpdate, Path, list[str]]] = {}
        for upd in plan.updates:
            ident = upd.entry.ident
            out(f"  downloading {upd.line()}")
            zpath = work / f"{ident}.zip"
            download(upd.release.download_url, zpath)
            if upd.release.file_size and zpath.stat().st_size != upd.release.file_size:
                raise ModInstallError(f"{ident}: download was {zpath.stat().st_size} bytes, expected {upd.release.file_size}")
            stage = work / "stage" / ident
            staged[ident] = (upd, stage, stage_package(zpath, ident, stage))

        # 2. back up Gale's database and the folders we're about to replace
        backup.mkdir(parents=True, exist_ok=True)
        for suffix in ("", "-wal", "-shm"):
            f = db.with_name(db.name + suffix)
            if f.exists():
                shutil.copy2(f, backup / f.name)
        moved: list[tuple[Path, Path]] = []
        try:
            for ident, (upd, stage, written) in staged.items():
                for target in SEPARATED.values():
                    old = profile_dir / target / ident
                    if old.exists():
                        dst = backup / "files" / target / ident
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        shutil.move(str(old), str(dst))
                        moved.append((old, dst))
                # 3. put the new files in place
                added_cfg = 0
                for rel in written:
                    src, dst = stage / rel, profile_dir / rel
                    if rel.startswith(CONFIG[1] + "/"):
                        if dst.exists():
                            continue  # never overwrite a config
                        added_cfg += 1
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(src), str(dst))
                if added_cfg:
                    out(f"    {ident}: added {added_cfg} new config file(s)")
            # 4. tell Gale
            write_gale_entries(db, profile_dir, [u for u, _, _ in staged.values()])
        except Exception:
            out("  something went wrong; putting the old files back")
            for ident in staged:
                for target in SEPARATED.values():
                    shutil.rmtree(profile_dir / target / ident, ignore_errors=True)
            for old, dst in moved:
                shutil.move(str(dst), str(old))
            raise
        out(f"  backup of the old versions: {backup}")
        _prune_backups()
        return len(staged)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def write_gale_entries(db: Path, profile_dir: Path, updates: list[PlannedUpdate]) -> None:
    con = sqlite3.connect(str(db), timeout=10)
    try:
        con.execute("BEGIN IMMEDIATE")
        pid, mods = None, None
        want = _norm(profile_dir)
        for rid, name, path, raw in con.execute("SELECT id, name, path, mods FROM profiles").fetchall():
            if (path and _norm(Path(path)) == want) or (not path and name == Path(profile_dir).name):
                pid, mods = rid, json.loads(raw)
                break
        if pid is None:
            raise ModInstallError(f"Gale has no profile at {profile_dir}")
        for upd in updates:
            e, r = upd.entry, upd.release
            m = mods[e.index]
            if e.backend is None:  # imported from a zip: keep it a local mod, bump its version
                m["version"] = r.version
            else:
                m["fullName"] = f"{r.owner}-{r.name}-{r.version}"
                m["versionUuid"] = r.version_uuid
                m["packageUuid"] = r.package_uuid or m.get("packageUuid")
                m["backend"] = DB_BACKEND[r.backend]
        con.execute("UPDATE profiles SET mods = ? WHERE id = ?", (json.dumps(mods), pid))
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def _prune_backups() -> None:
    runs = sorted(p for p in backups_root().iterdir() if p.is_dir())
    for old in runs[:-KEEP_BACKUPS]:
        shutil.rmtree(old, ignore_errors=True)


# -- the whole thing ---------------------------------------------------------------------------


def update_profile(profile_dir: Path, get_bytes, download, out=print, dry_run=False,
                   db: Path | None = None, proc: Path = Path("/proc")) -> Plan:
    db = db or gale_data_dir() / "data.sqlite3"
    if not db.is_file():
        raise ModInstallError(f"Gale's database isn't at {db}")
    pid, mods = find_profile_row(db, profile_dir)
    entries = parse_entries(mods, plugin_owners(profile_dir))
    wanted: dict[str, dict[str, str]] = {b: {} for b in BACKENDS}
    pre = {e.ident for e in entries if "-" in e.version}
    for e in entries:
        if e.enabled and e.ident not in SKIP:
            for b in ([e.backend] if e.backend else BACKENDS):
                wanted[b][e.ident] = e.package_uuid if e.backend == b else ""
    releases = {}
    for b in BACKENDS:
        if wanted[b]:
            out(f"Reading {'Hexium' if b == 'hexium' else 'Thunderstore'}'s package list…")
            releases[b] = fetch_releases(get_bytes, b, wanted[b], pre)
    # dependencies: also look up installed mods the new versions need (already covered: wanted
    # holds every enabled mod), so plan_updates can see their newest versions.
    plan = plan_updates(entries, releases)
    if not plan.updates and not plan.blocked:
        out("All mods are up to date.")
        return plan
    for u in plan.updates:
        out(f"  {u.line()}")
    for b in plan.blocked:
        out(f"  skipped: {b}")
    if dry_run or not plan.updates:
        return plan
    n = apply_updates(plan, profile_dir, db, download, out, proc)
    out(f"Updated {n} mod(s) in the Gale profile. Publish to send them to friends.")
    return plan
