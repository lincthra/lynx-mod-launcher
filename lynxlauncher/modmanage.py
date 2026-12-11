"""Install, update, uninstall, enable and disable mods in a manager profile.

Lookups use the sites' per-package API (the same one the update check uses), so nothing
has to download the whole package index. Files are laid out the way Gale lays them out
(modinstall.map_file); BepInExPack goes to the profile root, as Gale does.

Safety, as with the Gale updater:
  - everything is downloaded and staged before the profile changes;
  - replaced and removed mod folders go to <data>/mod-backups/<profile>/<time>/ (5 kept);
  - config files are only added when missing, never overwritten;
  - a failure halfway puts the old folders back.
Disabling renames every file in the mod's folders to <name>.old, as Gale does, so BepInEx
skips them; enabling renames them back.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import tempfile
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Callable
from urllib.parse import urlsplit

from .modinstall import CONFIG, SEPARATED, ModInstallError, map_file, unique_paths
from .modupdates import API, BACKENDS, PAGE, is_newer, parse_version
from .paths import user_data_dir
from .profiles import ModRecord, Profile

log = logging.getLogger(__name__)

BEPINEX_PACK = "denikson-BepInExPack_Valheim"
PACK_DIR = "BepInExPack_Valheim"
DISABLED_SUFFIX = ".old"
KEEP_BACKUPS = 5
_DEP = re.compile(r"^(?P<ident>.+)-(?P<version>\d+(?:\.\d+)*)$")
_IDENT = re.compile(r"^[A-Za-z0-9_]+-[A-Za-z0-9_]+$")

GetBytes = Callable[[str], bytes]
Download = Callable[[str, Path], None]
Out = Callable[[str], None]


@dataclass
class Package:
    """One version of a mod, from a site or from a zip."""
    ident: str
    version: str
    backend: str | None            # thunderstore | hexium | None (a local zip)
    download_url: str = ""
    dependencies: list[str] = field(default_factory=list)
    description: str = ""
    zip_path: Path | None = None   # local zips
    pin: bool = False              # an older version picked on purpose: keep it there

    @property
    def name(self) -> str:
        return self.ident.partition("-")[2].replace("_", " ")

    @property
    def site(self) -> str:
        return {"thunderstore": "Thunderstore", "hexium": "Hexium"}.get(self.backend or "", "local zip")

    def to_dict(self) -> dict:
        return {"ident": self.ident, "name": self.name, "version": self.version, "backend": self.backend,
                "site": self.site, "description": self.description, "pin": self.pin}


# -- finding packages -----------------------------------------------------------------------

def parse_ref(text: str) -> tuple[str | None, str]:
    """'Owner-Name', 'Owner-Name-1.2.3' or a Thunderstore/Hexium page URL -> (backend or None, ident)."""
    text = (text or "").strip()
    if "://" in text or text.startswith(("thunderstore.io", "valheim.hexium.gg", "hexium.gg")):
        url = urlsplit(text if "://" in text else "https://" + text)
        backend = "hexium" if "hexium" in url.netloc else "thunderstore"
        parts = [p for p in url.path.split("/") if p]
        for marker in ("p", "mods", "package"):
            if marker in parts and len(parts) > parts.index(marker) + 2:
                i = parts.index(marker)
                return backend, f"{parts[i + 1]}-{parts[i + 2]}"
        raise ModInstallError(f"Couldn't find a mod in that link: {text}")
    m = _DEP.match(text)
    ident = m["ident"] if m and _IDENT.match(m["ident"]) else text
    if not _IDENT.match(ident):
        raise ModInstallError("Give a mod as Owner-Name (like Azumatt-AzuCraftyBoxes) or paste its Thunderstore link.")
    return None, ident


def lookup(get_bytes: GetBytes, ident: str, backend: str | None = None) -> Package:
    """Newest version of a mod. Tries the given site, else Thunderstore then Hexium."""
    owner, _, name = ident.partition("-")
    tried = []
    for b in ([backend] if backend else []) + [b for b in BACKENDS if b != backend]:
        try:
            data = json.loads(get_bytes(API[b].format(owner=owner, name=name)))
        except Exception as e:  # noqa: BLE001 - 404 = not on that site
            tried.append(f"{b}: {e}")
            continue
        latest = data.get("latest") if isinstance(data, dict) else None
        if isinstance(latest, dict) and latest.get("version_number") and latest.get("download_url"):
            return Package(f"{latest.get('namespace') or owner}-{latest.get('name') or name}",
                           str(latest["version_number"]), b, str(latest["download_url"]),
                           [d for d in latest.get("dependencies") or [] if isinstance(d, str)],
                           str(latest.get("description") or ""))
    log.debug("lookup %s failed: %s", ident, tried)
    raise ModInstallError(f"Couldn't find {ident} on Thunderstore or Hexium.")


def read_zip(zip_path: Path, profile: Profile, owner: str = "") -> Package:
    """A Thunderstore-style zip (manifest.json at the top) as a local package."""
    try:
        with zipfile.ZipFile(zip_path) as z:
            names = {n.lower(): n for n in z.namelist()}
            if "manifest.json" not in names:
                raise ModInstallError("That zip has no manifest.json at the top, so it isn't a Thunderstore-style mod.")
            manifest = json.loads(z.read(names["manifest.json"]).decode("utf-8-sig"))
    except zipfile.BadZipFile as e:
        raise ModInstallError("That file isn't a zip.") from e
    except ValueError as e:
        raise ModInstallError(f"The zip's manifest.json isn't valid JSON: {e}") from e
    name = str(manifest.get("name") or "").strip()
    version = str(manifest.get("version_number") or "").strip()
    if not re.match(r"^[A-Za-z0-9_]+$", name) or not version:
        raise ModInstallError("The zip's manifest.json needs a name (letters, numbers, _) and a version_number.")
    if not owner:
        owner = str(manifest.get("author") or manifest.get("namespace") or "").strip()
    if not owner:  # an earlier build of the same mod already in the profile keeps its owner
        for r in profile.records():
            if r.ident.partition("-")[2].lower() == name.lower():
                owner = r.ident.partition("-")[0]
                break
        else:
            for d in profile.untracked():
                if d.partition("-")[2].lower() == name.lower():
                    owner = d.partition("-")[0]
                    break
    owner = re.sub(r"[^A-Za-z0-9_]", "", owner) or "Local"
    deps = [d for d in manifest.get("dependencies") or [] if isinstance(d, str)]
    return Package(f"{owner}-{name}", version, None, "", deps, str(manifest.get("description") or ""), zip_path)


# -- planning ---------------------------------------------------------------------------------

@dataclass
class InstallPlan:
    packages: list[Package] = field(default_factory=list)  # requested first, then dependencies
    requested: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)

    def to_dict(self, profile: Profile) -> dict:
        have = {r.ident.lower(): r for r in profile.records()}
        items = []
        for p in self.packages:
            cur = have.get(p.ident.lower())
            items.append({**p.to_dict(), "installed": cur.version if cur else None,
                          "dependency": p.ident not in self.requested})
        return {"items": items, "problems": self.problems}


def plan_install(profile: Profile, wanted: list[Package], get_bytes: GetBytes) -> InstallPlan:
    """The packages to install: wanted ones plus any dependency that's missing or too old."""
    have = {r.ident.lower(): r for r in profile.records()}
    plan = InstallPlan(requested=[p.ident for p in wanted])
    chosen: dict[str, Package] = {}
    queue = list(wanted)
    for p in wanted:
        chosen[p.ident.lower()] = p
    while queue:
        pkg = queue.pop(0)
        for dep in pkg.dependencies:
            m = _DEP.match(dep)
            if not m:
                continue
            ident, need = m["ident"], m["version"]
            key = ident.lower()
            if key in chosen:
                if parse_version(chosen[key].version) < parse_version(need):
                    plan.problems.append(f"{pkg.name} needs {ident} {need}, newer than {chosen[key].version}.")
                continue
            cur = have.get(key)
            if cur and parse_version(cur.version) >= parse_version(need):
                if not cur.enabled:
                    plan.problems.append(f"{pkg.name} needs {ident}, which is installed but disabled.")
                continue
            try:
                found = lookup(get_bytes, ident, pkg.backend)
            except ModInstallError as e:
                plan.problems.append(f"{pkg.name} needs {ident} {need}: {e}")
                continue
            if parse_version(found.version) < parse_version(need):
                plan.problems.append(f"{pkg.name} needs {ident} {need}, but the newest is {found.version}.")
                continue
            chosen[key] = found
            plan.packages.append(found)
            queue.append(found)
    plan.packages = list(wanted) + [p for p in plan.packages if p not in wanted]
    return plan


def dependents(profile: Profile, ident: str) -> list[str]:
    """Enabled mods in the profile whose manifest says they need ident."""
    out = []
    for r in profile.records():
        if not r.enabled or r.ident.lower() == ident.lower():
            continue
        for dep in profile.mod_manifest(r.ident).get("dependencies") or []:
            m = _DEP.match(dep) if isinstance(dep, str) else None
            if m and m["ident"].lower() == ident.lower():
                out.append(r.ident)
                break
    return out


def orphans_after_removing(profile: Profile, ident: str) -> list[str]:
    """Dependencies of ident that nothing else in the profile would still need."""
    deps = []
    for dep in profile.mod_manifest(ident).get("dependencies") or []:
        m = _DEP.match(dep) if isinstance(dep, str) else None
        if m and m["ident"] != BEPINEX_PACK:
            deps.append(m["ident"])
    have = {r.ident.lower(): r.ident for r in profile.records()}
    out = []
    for d in deps:
        real = have.get(d.lower())
        if real and not [x for x in dependents(profile, real) if x.lower() != ident.lower()]:
            out.append(real)
    return out


# -- files -------------------------------------------------------------------------------------

def map_pack_file(path: str) -> str | None:
    """BepInExPack's zip: BepInExPack_Valheim/... goes to the profile root; the rest is skipped."""
    parts = [p for p in PurePosixPath(path.replace("\\", "/")).parts if p not in ("", ".", "/")]
    if len(parts) < 2 or parts[0] != PACK_DIR or ".." in parts:
        return None
    return "/".join(parts[1:])


def stage(pkg: Package, zip_path: Path, dest: Path) -> list[str]:
    written = []
    with zipfile.ZipFile(zip_path) as z:
        for info in z.infolist():
            if info.is_dir():
                continue
            rel = map_pack_file(info.filename) if pkg.ident == BEPINEX_PACK else map_file(info.filename, pkg.ident)
            if rel is None:
                continue
            out = dest / rel
            if not str(out.resolve()).startswith(str(dest.resolve())):
                raise ModInstallError(f"{pkg.ident}: unsafe path in zip: {info.filename}")
            out.parent.mkdir(parents=True, exist_ok=True)
            with z.open(info) as src, open(out, "wb") as f:
                shutil.copyfileobj(src, f)
            written.append(rel)
    written = unique_paths(written)
    if pkg.ident == BEPINEX_PACK:
        if "BepInEx/core/BepInEx.Preloader.dll" not in written:
            raise ModInstallError("That BepInExPack has no BepInEx/core/BepInEx.Preloader.dll in it.")
        # BepInExPack's own manifest/icon, so the mod list can show them
        with zipfile.ZipFile(zip_path) as z:
            for n in ("manifest.json", "icon.png", "README.md"):
                if n in z.namelist():
                    p = dest / "BepInEx" / "core" / pkg.ident / n
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_bytes(z.read(n))
                    written.append(p.relative_to(dest).as_posix())
    elif not any(r.startswith(tuple(SEPARATED.values())) for r in written):
        raise ModInstallError(f"{pkg.ident}: the package has no mod files in it")
    return written


def backups_root(profile: Profile) -> Path:
    return user_data_dir() / "mod-backups" / profile.name


def _new_backup(profile: Profile) -> Path:
    root = backups_root(profile)
    path = root / time.strftime("%Y%m%d-%H%M%S")
    n = 1
    while path.exists():
        n += 1
        path = root / f"{time.strftime('%Y%m%d-%H%M%S')}-{n}"
    path.mkdir(parents=True)
    runs = sorted(p for p in root.iterdir() if p.is_dir())
    for old in runs[:-KEEP_BACKUPS]:
        shutil.rmtree(old, ignore_errors=True)
    return path


def _mod_dirs(profile: Profile, ident: str) -> list[Path]:
    return [profile.path / t / ident for t in SEPARATED.values() if (profile.path / t / ident).exists()]


def install(profile: Profile, packages: list[Package], download: Download, out: Out = log.info,
            progress: Callable[[float], None] | None = None) -> list[str]:
    """Download, stage and put packages in place. Returns lines describing what changed."""
    if not packages:
        return []
    work = Path(tempfile.mkdtemp(prefix="lynx-install-"))
    changes: list[str] = []
    try:
        staged = []
        for i, pkg in enumerate(packages):
            out(f"Downloading {pkg.name} {pkg.version}…")
            zpath = pkg.zip_path or work / f"{pkg.ident}.zip"
            if pkg.zip_path is None:
                download(pkg.download_url, zpath)
            dest = work / "stage" / pkg.ident
            staged.append((pkg, dest, stage(pkg, zpath, dest)))
            if progress:
                progress(0.8 * (i + 1) / len(packages))
        out("Installing…")
        backup = _new_backup(profile)
        moved: list[tuple[Path, Path]] = []   # (where it was, where it went)
        added: list[Path] = []
        records = {r.ident.lower(): r for r in profile.records()}
        try:
            for pkg, dest, written in staged:
                for old in _mod_dirs(profile, pkg.ident):  # the old version's folders, whole
                    to = backup / old.relative_to(profile.path)
                    to.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(old), str(to))
                    moved.append((old, to))
                new_cfg = 0
                for rel in written:
                    src, dst = dest / rel, profile.path / rel
                    if rel.startswith(CONFIG[1] + "/") or rel == "BepInEx/config":
                        if dst.exists():
                            continue  # never overwrite a config
                        new_cfg += 1
                    elif dst.exists():  # BepInExPack's root files: keep the old one in the backup
                        to = backup / rel
                        to.parent.mkdir(parents=True, exist_ok=True)
                        shutil.move(str(dst), str(to))
                        moved.append((dst, to))
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(src), str(dst))
                    added.append(dst)
                cur = records.get(pkg.ident.lower())
                if cur:
                    changes.append(f"{pkg.name}: {cur.version} → {pkg.version}")
                    cur.ident, cur.version, cur.backend, cur.enabled = pkg.ident, pkg.version, pkg.backend, True
                    cur.pinned = pkg.pin
                else:
                    changes.append(f"{pkg.name} {pkg.version} installed")
                    records[pkg.ident.lower()] = ModRecord(pkg.ident, pkg.version, pkg.backend, True, pkg.pin)
                if pkg.pin:
                    changes.append(f"{pkg.name}: kept at {pkg.version} (update checks skip it until you unpin it)")
                if new_cfg:
                    changes.append(f"{pkg.name}: added {new_cfg} config file(s)")
            profile.set_records(list(records.values()))
            profile.save()
        except Exception:
            out("Something went wrong; putting the old files back.")
            for p in reversed(added):
                if p.is_file():
                    p.unlink()
            for pkg, _d, _w in staged:
                for t in SEPARATED.values():
                    shutil.rmtree(profile.path / t / pkg.ident, ignore_errors=True)
            for where, to in reversed(moved):
                where.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(to), str(where))
            raise
        if progress:
            progress(1.0)
        return changes
    finally:
        shutil.rmtree(work, ignore_errors=True)


def uninstall(profile: Profile, idents: list[str]) -> list[str]:
    if any(i == BEPINEX_PACK for i in idents):
        raise ModInstallError("BepInExPack is what loads every other mod, so it can't be removed.")
    records = {r.ident.lower(): r for r in profile.records()}
    backup = _new_backup(profile)
    changes = []
    for ident in idents:
        dirs = _mod_dirs(profile, ident)
        if not dirs and ident.lower() not in records:
            raise ModInstallError(f"{ident} isn't installed.")
        for d in dirs:
            to = backup / d.relative_to(profile.path)
            to.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(d), str(to))
        records.pop(ident.lower(), None)
        changes.append(f"{ident.partition('-')[2].replace('_', ' ')} removed")
    profile.set_records(list(records.values()))
    profile.save()
    return changes


def set_enabled(profile: Profile, ident: str, enabled: bool) -> int:
    """Rename the mod's files to/from <name>.old, like Gale. Returns how many were renamed."""
    if ident == BEPINEX_PACK and not enabled:
        raise ModInstallError("BepInExPack can't be disabled: it's what loads every other mod.")
    n = 0
    for d in _mod_dirs(profile, ident):
        for f in sorted(d.rglob("*")):
            if not f.is_file():
                continue
            old = f.name.lower().endswith(DISABLED_SUFFIX)
            if not enabled and not old:
                f.rename(f.with_name(f.name + DISABLED_SUFFIX))
                n += 1
            elif enabled and old and not f.with_name(f.name[: -len(DISABLED_SUFFIX)]).exists():
                f.rename(f.with_name(f.name[: -len(DISABLED_SUFFIX)]))
                n += 1
    recs = profile.records()
    for r in recs:
        if r.ident.lower() == ident.lower():
            r.enabled = enabled
            break
    else:  # an untracked folder: start tracking it
        version = str(profile.mod_manifest(ident).get("version_number", ""))
        recs.append(ModRecord(ident, version, None, enabled))
    profile.set_records(recs)
    profile.save()
    return n


def set_pinned(profile: Profile, ident: str, pinned: bool) -> None:
    recs = profile.records()
    for r in recs:
        if r.ident.lower() == ident.lower():
            r.pinned = pinned
            break
    else:
        raise ModInstallError(f"{ident} isn't in this profile's mod list.")
    profile.set_records(recs)
    profile.save()


def package_version(entry: dict, version: str) -> Package:
    """A specific version from a browse-index entry (see modindex: "vs" holds the versions)."""
    newest = entry["vs"][0][0] if entry.get("vs") else entry.get("v")
    for v, _date, url, deps in entry.get("vs") or []:
        if v == version:
            return Package(entry["id"], v, entry["b"], url, list(deps), entry.get("d", ""), pin=(v != newest))
    raise ModInstallError(f"{entry['id']} {version} isn't on {entry['b']}.")


def check_updates(profile: Profile, get_bytes: GetBytes) -> list[dict]:
    """Enabled site mods with a newer version. Local zips and BepInExPack are skipped."""
    from concurrent.futures import ThreadPoolExecutor

    def one(r: ModRecord):
        if not r.enabled or r.pinned or r.backend not in BACKENDS or r.ident == BEPINEX_PACK:
            return None
        try:
            pkg = lookup(get_bytes, r.ident, r.backend)
        except ModInstallError:
            return None
        if pkg.backend == r.backend and is_newer(pkg.version, r.version):
            owner, _, name = r.ident.partition("-")
            return {"ident": r.ident, "name": pkg.name, "installed": r.version, "latest": pkg.version,
                    "backend": r.backend, "url": PAGE[r.backend].format(owner=owner, name=name)}
        return None

    with ThreadPoolExecutor(max_workers=8) as pool:
        found = [u for u in pool.map(one, profile.records()) if u]
    return sorted(found, key=lambda u: u["name"].lower())
