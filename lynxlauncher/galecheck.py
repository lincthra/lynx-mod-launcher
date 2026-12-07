"""Catch mod files Gale has quietly changed under a profile.

Gale installs mods as hard links to its download cache, so one file on disk can sit in
the cache and in several profiles at once. If anything rewrites that file in place, every
profile sharing it changes too: that's how a PoV 7.2.1 update in one profile turned up in
another profile that Gale still listed as 6.0.16.

check_profile() only reads and warns. It looks for:
  * a mod DLL that differs from Gale's cached download of the version Gale lists, and
  * a mod DLL that is the same file as a different version of that mod (in Gale's cache
    or in another profile).
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

from .manifest import sha256_file
from .modupdates import _FULLNAME, _norm, _query_profiles, gale_data_dir

log = logging.getLogger(__name__)

MOD_DIRS = ("BepInEx/plugins", "BepInEx/patchers", "BepInEx/core", "BepInEx/monomod")


def _versions(mods_json: str) -> dict[str, str]:
    """ident -> version for the Thunderstore/Hexium mods in one profile row."""
    out: dict[str, str] = {}
    try:
        mods = json.loads(mods_json)
    except (TypeError, ValueError):
        return out
    for m in mods if isinstance(mods, list) else []:
        full = m.get("fullName") if isinstance(m, dict) else None
        fm = _FULLNAME.match(full) if isinstance(full, str) else None
        if fm:
            out[f"{fm['owner']}-{fm['name']}"] = fm["version"]
    return out


def _same(a: Path, b: Path) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def _differs(a: Path, b: Path) -> bool:
    try:
        if a.stat().st_size != b.stat().st_size:
            return True
        return sha256_file(a)[0] != sha256_file(b)[0]
    except OSError:
        return False


def _mod_dlls(profile_dir: Path, ident: str, cached: Path | None) -> list[str]:
    """Profile-relative paths of the mod's DLLs."""
    rels: set[str] = set()
    if cached and cached.is_dir():
        for f in cached.rglob("*.dll"):
            rels.add(f.relative_to(cached).as_posix())
    for d in MOD_DIRS:
        folder = profile_dir / d / ident
        if folder.is_dir():
            for f in folder.rglob("*.dll"):
                rels.add(f.relative_to(profile_dir).as_posix())
    return sorted(r for r in rels if (profile_dir / r).is_file())


def check_profile(profile_dir: Path, db: Path | None = None, cache: Path | None = None) -> list[str]:
    """Warnings about this profile's mod files. Empty if all is well or Gale isn't there."""
    profile_dir = Path(profile_dir)
    gale = gale_data_dir()
    db = db or gale / "data.sqlite3"
    if not db.is_file():
        return []
    try:
        rows = _query_profiles(db)
    except Exception as e:  # noqa: BLE001
        log.debug("galecheck: can't read %s: %s", db, e)
        return []
    if cache is None:
        candidates = [gale / "cache", profile_dir.parent.parent.parent / "cache"]
        cache = next((c for c in candidates if c.is_dir()), candidates[0])

    want = _norm(profile_dir)
    mine: dict[str, str] | None = None
    others: list[tuple[str, Path, dict[str, str]]] = []
    for name, path, mods in rows:
        pdir = Path(path) if path else profile_dir.parent / name
        if _norm(pdir) == want:
            mine = _versions(mods)
        else:
            others.append((name, pdir, _versions(mods)))
    if mine is None:
        return []

    warnings: list[str] = []
    for ident, version in sorted(mine.items()):
        cached = cache / ident / version
        for rel in _mod_dlls(profile_dir, ident, cached):
            f = profile_dir / rel
            label = f"{ident} {version}: {rel.rsplit('/', 1)[-1]}"
            try:
                shared = f.stat().st_nlink > 1
            except OSError:
                continue
            if (cached / rel).is_file() and not _same(f, cached / rel) and _differs(f, cached / rel):
                warnings.append(f"{label} doesn't match Gale's download of {version}")
            if not shared:
                continue
            vdir = cache / ident
            if vdir.is_dir():
                for other in sorted(vdir.iterdir()):
                    if other.name != version and _same(f, other / rel):
                        warnings.append(f"{label} is the same file as Gale's cached {other.name}")
            for oname, odir, overs in others:
                ov = overs.get(ident)
                if ov and ov != version and _same(f, odir / rel):
                    warnings.append(f"{label} is the same file as profile '{oname}', which has {ov}")
    return warnings


def report(profile_dir: Path, out) -> int:
    """Print warnings for the publisher. Never raises."""
    try:
        warnings = check_profile(profile_dir)
    except Exception as e:  # noqa: BLE001
        log.debug("galecheck failed: %s", e)
        return 0
    if warnings:
        out(f"WARNING: {len(warnings)} mod file(s) may not be the version Gale shows:")
        for w in warnings:
            out(f"    {w}")
        out("  Fix: close Gale, delete that version's folder in Gale's cache, then reinstall the mod in this profile.")
    return len(warnings)
