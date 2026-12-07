"""Browse and search every Valheim mod on Thunderstore and Hexium.

The sites publish their whole catalogue as a chunked package index (gzip JSON, the same
one Gale reads). We download it, keep one small record per mod (its newest version's
description, icon and dependencies, plus total downloads), and save that to
<data>/cache/index-<site>.json so the next start is instant. The cache is refreshed in
the background when it's more than an hour old.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .modinstall import INDEX_URL, _gunzip
from .modupdates import BACKENDS, PAGE

log = logging.getLogger(__name__)

STALE_SECONDS = 3600
CACHE_VERSION = 2  # 2: versions list for rollbacks
MAX_VERSIONS = 40
SORTS = ("downloads", "updated", "rating", "name", "new")


def compact(backend: str, p: dict) -> dict | None:
    """One package from the index -> the fields the browser shows."""
    versions = [v for v in p.get("versions") or [] if isinstance(v, dict)]
    if not versions or not p.get("full_name"):
        return None
    from .modupdates import parse_version

    latest = max(versions, key=lambda v: parse_version(str(v.get("version_number", "0"))))
    owner = str(p.get("owner") or "")
    name = str(p.get("name") or "")
    return {
        "b": backend, "id": f"{owner}-{name}", "o": owner, "n": name,
        "d": str(latest.get("description") or ""), "i": str(latest.get("icon") or ""),
        "v": str(latest.get("version_number") or ""),
        "dl": sum(int(v.get("downloads") or 0) for v in versions),
        "r": int(p.get("rating_score") or 0), "u": str(p.get("date_updated") or ""),
        "cr": str(p.get("date_created") or ""),
        "c": [str(c) for c in p.get("categories") or []],
        "deps": [d for d in latest.get("dependencies") or [] if isinstance(d, str)],
        "dep": bool(p.get("is_deprecated")), "nsfw": bool(p.get("has_nsfw_content")),
        "pin": bool(p.get("is_pinned")),
        "url": str(p.get("package_url") or PAGE[backend].format(owner=owner, name=name)),
        "size": int(latest.get("file_size") or 0),
        # every version, newest first: [version, date, download url, dependencies] (for rollbacks)
        "vs": [[str(v.get("version_number") or ""), str(v.get("date_created") or ""), str(v.get("download_url") or ""),
                [d for d in v.get("dependencies") or [] if isinstance(d, str)]]
               for v in sorted(versions, key=lambda v: parse_version(str(v.get("version_number", "0"))), reverse=True)
               ][:MAX_VERSIONS],
    }


@dataclass
class SiteIndex:
    backend: str
    entries: list[dict] = field(default_factory=list)
    fetched: float = 0.0
    loading: bool = False
    error: str = ""
    tried: float = 0.0


class ModIndex:
    def __init__(self, cache_dir: Path, get_bytes: Callable[..., bytes], backends=BACKENDS,
                 stale_seconds: float = STALE_SECONDS):
        self.cache_dir = Path(cache_dir)
        self.get_bytes = get_bytes
        self.stale = stale_seconds
        self.sites = {b: SiteIndex(b) for b in backends}
        self._lock = threading.Lock()
        self._loaded_disk = False

    # -- loading ---------------------------------------------------------------------------
    def _cache_path(self, backend: str) -> Path:
        return self.cache_dir / f"index-{backend}.json"

    def _load_disk(self) -> None:
        for b, site in self.sites.items():
            try:
                data = json.loads(self._cache_path(b).read_text("utf-8"))
                if data.get("v") == CACHE_VERSION:
                    site.entries, site.fetched = data["entries"], float(data["fetched"])
            except (OSError, ValueError, KeyError, TypeError):
                pass
        self._loaded_disk = True

    def refresh(self, backend: str) -> None:
        """Download one site's index now (blocking)."""
        site = self.sites[backend]
        try:
            chunks = json.loads(_gunzip(self.get_bytes(INDEX_URL[backend])))
            entries = []
            for url in chunks:
                for p in json.loads(_gunzip(self.get_bytes(url, 512 * 1024 * 1024))):
                    e = compact(backend, p) if isinstance(p, dict) else None
                    if e:
                        entries.append(e)
            site.entries, site.fetched, site.error = entries, time.time(), ""
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            tmp = self._cache_path(backend).with_suffix(".tmp")
            tmp.write_text(json.dumps({"v": CACHE_VERSION, "fetched": site.fetched, "entries": entries}), "utf-8")
            tmp.replace(self._cache_path(backend))
            log.info("%s index: %d mods", backend, len(entries))
        except Exception as e:  # noqa: BLE001 - offline, site down: keep whatever we had
            site.error = f"{type(e).__name__}: {e}"
            log.warning("couldn't read %s's mod list: %s", backend, e)
        finally:
            site.loading = False

    def ensure(self, force: bool = False) -> None:
        """Load the disk cache, and start background downloads for stale or missing sites."""
        with self._lock:
            if not self._loaded_disk:
                self._load_disk()
            for b, site in self.sites.items():
                if site.loading:
                    continue
                if not force and site.error and time.time() - site.tried < 60:
                    continue  # it just failed: don't hammer the site on every keystroke
                if force or not site.entries or time.time() - site.fetched > self.stale:
                    site.loading, site.tried = True, time.time()
                    threading.Thread(target=self.refresh, args=(b,), name=f"index-{b}", daemon=True).start()

    def status(self) -> dict:
        return {b: {"mods": len(s.entries), "loading": s.loading, "error": s.error,
                    "age": round(time.time() - s.fetched) if s.fetched else None} for b, s in self.sites.items()}

    # -- searching -----------------------------------------------------------------------------
    def categories(self) -> list[dict]:
        counts: dict[str, int] = {}
        for s in self.sites.values():
            for e in s.entries:
                for c in e["c"]:
                    counts[c] = counts.get(c, 0) + 1
        return [{"name": c, "count": n} for c, n in sorted(counts.items(), key=lambda kv: kv[0].lower())]

    def search(self, q: str = "", source: str = "all", category: str = "", sort: str = "downloads",
               offset: int = 0, limit: int = 40, deprecated: bool = False, nsfw: bool = False) -> tuple[int, list[dict]]:
        words = [w for w in q.lower().split() if w]
        pool = []
        for b, s in self.sites.items():
            if source not in ("all", b):
                continue
            for e in s.entries:
                if (e["dep"] and not deprecated) or (e["nsfw"] and not nsfw):
                    continue
                if category and category not in e["c"]:
                    continue
                score = 0
                if words:
                    name, ident = e["n"].lower().replace("_", " "), e["id"].lower()
                    hay = f"{name} {ident} {e['d'].lower()} {' '.join(e['c']).lower()}"
                    if not all(w in hay for w in words):
                        continue
                    phrase = " ".join(words)
                    score = (3 if name == phrase or e["n"].lower() == phrase.replace(" ", "_") else
                             2 if name.startswith(phrase) else 1 if all(w in name or w in ident for w in words) else 0)
                pool.append((score, e))
        pool = _merge(pool)
        key = {
            "downloads": lambda se: (-se[0], -se[1]["dl"]),
            "updated": lambda se: (-se[0], _neg(se[1]["u"])),
            "new": lambda se: (-se[0], _neg(se[1]["cr"])),
            "rating": lambda se: (-se[0], -se[1]["r"], -se[1]["dl"]),
            "name": lambda se: (-se[0], se[1]["n"].lower()),
        }.get(sort if sort in SORTS else "downloads")
        pool.sort(key=key)
        return len(pool), [e for _, e in pool[offset:offset + limit]]

    def find(self, backend: str, ident: str) -> dict | None:
        site = self.sites.get(backend)
        if site:
            for e in site.entries:
                if e["id"].lower() == ident.lower():
                    return e
        return None


SITE_FIELDS = ("b", "v", "u", "cr", "dl", "url", "deps", "size", "dep")


def _merge(pool: list[tuple[int, dict]]) -> list[tuple[int, dict]]:
    """One row per mod: a mod on both Thunderstore and Hexium becomes one entry with two sites.

    The row shows the most-downloaded site's text and icon; "sites" lists each site's version,
    newest first (Thunderstore first on a tie), and "rec" names the one to install by default.
    """
    from .modupdates import parse_version

    groups: dict[str, list[tuple[int, dict]]] = {}
    order: list[str] = []
    for score, e in pool:
        k = e["id"].lower()
        if k not in groups:
            groups[k] = []
            order.append(k)
        groups[k].append((score, e))
    out = []
    for k in order:
        members = groups[k]
        best = max(members, key=lambda se: se[1]["dl"])[1]
        sites = sorted(({f: e[f] for f in SITE_FIELDS} for _, e in members),
                       key=lambda x: (parse_version(x["v"]), x["b"] == "thunderstore"), reverse=True)
        merged = {**best, "sites": sites, "rec": sites[0]["b"],
                  "dl": sum(x["dl"] for x in sites), "u": max(x["u"] for x in sites),
                  "cr": min(x["cr"] or "9" for x in sites), "v": sites[0]["v"]}
        out.append((max(s for s, _ in members), merged))
    return out


def _neg(iso: str) -> tuple:
    """Sort ISO dates newest first."""
    return tuple(-ord(ch) for ch in iso)
