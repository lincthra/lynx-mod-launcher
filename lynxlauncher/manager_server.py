"""The manager's local web server: a JSON API plus the one-page UI in assets/manager.html.

Security, since anything on the machine (or a web page in a browser) can reach a port:
  * it listens on 127.0.0.1 only, unless told otherwise;
  * every API call needs the secret token, sent in the X-Lynx-Token header (web pages on
    other sites can't set that header without a CORS preflight, which this server never
    approves). GET requests may pass it as ?t= instead, for <img> icons;
  * the page itself is only served with the token (in the URL once, then a cookie);
  * the Host header must be this server's own address, which defeats DNS rebinding.
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import secrets
import subprocess
import sys
import threading
import tempfile
import time
import traceback
import uuid
from dataclasses import asdict, dataclass, field
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable
from urllib.parse import parse_qs, unquote, urlsplit

from . import __version__
from .launchwatch import LaunchWatcher
from .configedit import ConfigError
from .remote import RemoteError
from .modinstall import ModInstallError
from .profiles import ProfileError, ProfileStore

log = logging.getLogger(__name__)

ASSETS = Path(__file__).with_name("assets")


def _build_id() -> str:
    """Changes whenever the installed code does, so a newer manager can replace an old one still running."""
    import hashlib

    h = hashlib.sha256()
    here = Path(__file__).parent
    for f in sorted(list(here.glob("*.py")) + [here / "assets" / "manager.html", here / "assets" / "login.html"]):
        try:
            h.update(f.name.encode() + f.read_bytes())
        except OSError:
            pass
    return h.hexdigest()[:16]


BUILD = _build_id()
ASSET = ASSETS / "manager.html"
_PAGE_HTML: str | None = None


def page_html() -> str:
    """The page, read once per process: a running app always serves the page that matches its own code."""
    global _PAGE_HTML
    if _PAGE_HTML is None:
        _PAGE_HTML = ASSET.read_text("utf-8")
    return _PAGE_HTML
LOGIN = ASSETS / "login.html"
PUBLIC_ASSETS = ({"icon.png"} | {f"splash/f{i:02d}.png" for i in range(60)}
                 | {f"icons/lynx-{n}.png" for n in (16, 24, 32, 48, 64, 128, 192, 256, 512)})
MANIFEST = {  # lets a phone add the manager to its home screen as an app
    "name": "Lynx Mod Manager", "short_name": "Lynx Mods", "start_url": "/", "display": "standalone",
    "background_color": "#14181c", "theme_color": "#14181c",
    "icons": [{"src": f"/assets/icons/lynx-{n}.png", "sizes": f"{n}x{n}", "type": "image/png"} for n in (192, 512)],
}
LOCAL_ONLY = {"open", "open-game", "open-url", "settings", "shutdown", "game-dir", "self-update", "diagnostics", "open-logs", "open-settings", "exit"}  # things that act on this PC's desktop, or change access
CSP = ("default-src 'self'; img-src 'self' data: https:; style-src 'self' 'unsafe-inline'; "
       "script-src 'self' 'unsafe-inline'; frame-ancestors 'none'; manifest-src 'self'")  # no secrets: served without the token
OPEN_URL_HOSTS = ("thunderstore.io", "hexium.gg")
MAX_BODY = 4 * 1024 * 1024  # config files are edited whole
MAX_UPLOAD = 512 * 1024 * 1024
WATCH_SECONDS = 600  # how long a launch keeps following the game's log
NO_START_SECONDS = 180  # no game process and no log this long after Launch: Valheim didn't open
GAME_CHECK_SECONDS = 2.0  # how often the watch looks for the game process


# -- background jobs (copies and launches can take a while) -------------------------------

@dataclass
class Job:
    id: str
    kind: str
    title: str
    state: str = "running"  # running | done | error
    message: str = ""
    progress: float | None = None
    result: dict = field(default_factory=dict)
    detail: dict = field(default_factory=dict)  # launch: phase, loaded, total, last_mod, errors
    cancel: bool = False
    log: list = field(default_factory=list)  # publish: the command's output lines
    started: float = field(default_factory=time.time)


class Jobs:
    def __init__(self):
        self._jobs: dict[str, Job] = {}
        self._lock = threading.Lock()

    def start(self, kind: str, title: str, fn: Callable[[Job], dict | None]) -> Job:
        job = Job(uuid.uuid4().hex[:12], kind, title)
        with self._lock:
            self._jobs[job.id] = job
            # keep the last 50
            for old in sorted(self._jobs.values(), key=lambda j: j.started)[:-50]:
                self._jobs.pop(old.id, None)

        def run():
            try:
                job.result = fn(job) or {}
                job.state = "done"
                job.progress = 1.0
            except (ProfileError, LaunchError, FileExistsError, ModInstallError, RuntimeError, ConfigError) as e:
                job.state, job.message = "error", str(e)
            except Exception as e:  # noqa: BLE001
                log.error("job %s failed:\n%s", kind, traceback.format_exc())
                job.state, job.message = "error", f"{type(e).__name__}: {e}"

        threading.Thread(target=run, name=f"job-{kind}", daemon=True).start()
        return job

    def get(self, job_id: str) -> Job | None:
        return self._jobs.get(job_id)

    def running(self) -> list[Job]:
        return [j for j in self._jobs.values() if j.state == "running"]


def _game_running() -> bool:
    from .launchwatch import game_running

    return game_running()


class LaunchError(Exception):
    pass


def default_launch(profile_dir: Path, status: Callable[[str], None]) -> list[str]:
    from . import doorstop
    from .launcher_app import LauncherCore

    core = LauncherCore("", profile_dir=profile_dir)
    if core.find_game() is None:
        raise LaunchError("Couldn't find Valheim. Open the launcher once and pick the Valheim folder.")
    try:
        spec = core.prepare_launch()
        core.ensure_steam(spec, status)
    except doorstop.DoorstopError as e:
        raise LaunchError(str(e)) from e
    core.launch(spec)
    return spec.warnings


def open_folder(path: Path) -> None:
    if sys.platform.startswith("win"):
        os.startfile(str(path))  # type: ignore[attr-defined]  # noqa: S606
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(path)])
    else:
        from .doorstop import child_env

        subprocess.Popen(["xdg-open", str(path)], env=child_env(), start_new_session=True,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def open_in_browser(url: str) -> None:
    """The system's default browser (xdg-open honours the desktop's choice, e.g. Vivaldi)."""
    if sys.platform.startswith("win"):
        os.startfile(url)  # type: ignore[attr-defined]  # noqa: S606
    elif sys.platform == "darwin":
        subprocess.Popen(["open", url])
    else:
        from .doorstop import child_env

        subprocess.Popen(["xdg-open", url], env=child_env(), start_new_session=True,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


# -- the app the handler talks to ---------------------------------------------------------

class ManagerApp:
    def __init__(self, store: ProfileStore | None = None, token: str | None = None,
                 launch: Callable[[Path, Callable[[str], None]], list[str]] = default_launch,
                 gale_db: Path | None = None, open_folder_fn: Callable[[Path], None] = open_folder,
                 get_bytes: Callable[[str], bytes] | None = None, download: Callable[[str, Path], None] | None = None,
                 watch_seconds: float = WATCH_SECONDS, poll_seconds: float = 0.5,
                 index=None, open_url_fn: Callable[[str], None] | None = None,
                 settings=None, tailscale_fn: Callable[[], dict] | None = None, core=None,
                 game_running_fn: Callable[[], bool] | None = None):
        self.store = store or ProfileStore()
        if get_bytes is None or download is None:
            from .http import HttpFetcher

            fetcher = HttpFetcher(timeout=60)

            def _download(url: str, dest: Path) -> None:
                with open(dest, "wb") as f:
                    fetcher.download(url, f.write)
            get_bytes = get_bytes or fetcher.get_bytes
            download = download or _download
        self.get_bytes, self.download = get_bytes, download
        self.watch_seconds, self.poll_seconds = watch_seconds, poll_seconds
        self.plans: dict[str, tuple[str, object, float]] = {}  # id -> (profile, InstallPlan, time)
        self.uploads = Path(tempfile.mkdtemp(prefix="lynx-uploads-"))
        from .modindex import ModIndex

        self.index = index or ModIndex(self.store.root.parent / "cache", self.get_bytes)
        self.open_url_fn = open_url_fn
        self.unlocked = False  # Server tools PIN entered this session
        from .remote import RateLimiter, Settings

        self.settings = settings or Settings()
        self.limiter = RateLimiter()
        self.remote_srv: "ManagerHTTPServer | None" = None
        self.remote_error = ""
        self.tailscale_fn = tailscale_fn
        self.on_shutdown: Callable[[], None] | None = None  # set by manager_app
        self.quit_fn: Callable[[], None] = lambda: None  # set by manager_app: close the app (window mode only)
        # set by manager_app: show the launch splash for a job (and where its game log is); True if it opened
        self.splash_fn: Callable[[Job, Path], bool] | None = None
        self.game_running_fn = game_running_fn or _game_running
        self.open_window_fn: Callable[[str], bool] = lambda view: False  # set by manager_app: another window, if possible
        self.publish_cmd: list[str] | None = None  # tests: a fake lynx-publish
        self.token = token or secrets.token_urlsafe(24)
        self.jobs = Jobs()
        self.launch_fn = launch
        self.server_target_fn: Callable[[Path], object] | None = None  # tests: where to ask; default find_target
        self.server_probe_fn: Callable[[object], object] | None = None  # tests: a fake probe
        self.server_poll_seconds = 5.0
        self.gale_db = gale_db
        self.open_folder_fn = open_folder_fn
        self.lock = threading.Lock()  # profile changes one at a time
        self.last_seen = time.monotonic()  # the last time a page talked to us (the app quits when nobody does)
        from .launcher_api import LauncherService

        self.launcher = LauncherService(self, core)  # the Simple view's half: sync, update, launch the pack

    def touch(self) -> None:
        self.last_seen = time.monotonic()

    # GET
    def state(self) -> dict:
        return {"version": __version__, "profiles": [p.summary() for p in self.store.list()],
                "root": str(self.store.root), "jobs": [asdict(j) for j in self.jobs.running()]}

    def profile(self, name: str) -> dict:
        prof = self.store.get(name)
        return {**prof.summary(), "path": str(prof.path), "mods": [asdict(m) for m in prof.mods()]}

    def gale_list(self) -> dict:
        from .galeimport import gale_profiles

        try:
            items = gale_profiles(self.gale_db)
        except Exception as e:  # noqa: BLE001
            return {"available": False, "error": str(e), "profiles": []}
        return {"available": True, "profiles": [{"name": g.name, "mods": g.mod_count, "path": str(g.path)} for g in items]}

    # POST
    def _progress(self, job: Job):
        def fn(done: int, total: int) -> None:
            job.progress = done / total if total else None
        return fn

    def create(self, body: dict) -> dict:
        with self.lock:
            return {"profile": self.store.create(body.get("name", "")).name}

    def clone(self, name: str, body: dict) -> dict:
        new = body.get("name", "")
        self.store.get(name)  # fail now, not in the job
        from .profiles import check_name

        check_name(new)

        def run(job: Job):
            with self.lock:
                return {"profile": self.store.clone(name, new, self._progress(job)).name}
        return {"job": self.jobs.start("clone", f"Copying {name} to {new}", run).id}

    def rename(self, name: str, body: dict) -> dict:
        with self.lock:
            return {"profile": self.store.rename(name, body.get("name", "")).name}

    def delete(self, name: str) -> dict:
        with self.lock:
            return {"trash": str(self.store.delete(name))}

    def gale_import(self, body: dict) -> dict:
        from .galeimport import gale_profiles, import_profile
        from .profiles import check_name

        wanted, new = body.get("gale", ""), check_name(body.get("name", ""))
        gale = next((g for g in gale_profiles(self.gale_db) if g.name == wanted), None)
        if gale is None:
            raise ProfileError(f"Gale has no profile called {wanted!r}.")

        def run(job: Job):
            with self.lock:
                prof = import_profile(self.store, gale, new, self._progress(job))
            return {"profile": prof.name}
        return {"job": self.jobs.start("import", f"Importing {wanted} from Gale", run).id}

    def _server_target(self, prof):
        if self.server_target_fn:
            return self.server_target_fn(prof.path)
        from . import publishctl, serverstatus

        if prof.publish is not None:
            from .publisher import PublishError, config_from_profile

            try:
                t = serverstatus.target_from_config(config_from_profile(prof), prof.path)
                if t:
                    return t
            except PublishError:
                pass
        # Only the profile publish.toml still points at (legacy mode) may use its server; any other
        # profile asks just its own .lynx/server.json (a subscribed pack), never another profile's server.
        cfg_path = None
        if prof.publish is None:
            try:
                from .publisher import load_config

                cfg = load_config(publishctl.config_path())
                if publishctl._same(cfg.source, prof.path):
                    cfg_path = publishctl.config_path()
            except Exception:  # noqa: BLE001 - no usable publish.toml: nothing is legacy
                pass
        return serverstatus.find_target(prof.path, cfg_path)

    def _probe(self, target):
        if self.server_probe_fn:
            return self.server_probe_fn(target)
        from . import serverstatus

        return serverstatus.probe(target)

    def launch_check(self, name: str) -> dict:
        """Is the game server up? The page asks before Launch, to offer waiting like the launcher does."""
        prof = self.store.get(name)
        target = self._server_target(prof)
        if target is None:
            return {"known": False}
        st = self._probe(target)
        return {"known": True, "online": bool(st.online), "name": getattr(target, "name", "") or ""}

    def launch(self, name: str, body: dict | None = None) -> dict:
        prof = self.store.get(name)
        if not prof.has_bepinex():
            raise ProfileError("This profile doesn't have BepInEx installed, so it can't launch yet.")

        def save_count(count: int) -> None:
            with self.lock:
                fresh = type(prof).load(prof.path)
                fresh.data["last_mod_count"] = count
                fresh.save()
        return self._start_launch(f"Launching {name}", prof.path, int(prof.data.get("last_mod_count") or 0), save_count,
                                  lambda: self._server_target(prof), lambda status: self.launch_fn(prof.path, status),
                                  bool((body or {}).get("wait")))

    def _start_launch(self, title: str, path: Path, expected: int, save_count: Callable[[int], None],
                      target_fn: Callable[[], object], launch_fn: Callable[[Callable[[str], None]], list[str]],
                      wait: bool) -> dict:
        """Run a launch as a job: optionally wait for the game server, start Valheim, follow its log.

        Shared by manager profiles and the launcher's own synced profile.
        """
        for j in self.jobs.running():
            if j.kind == "launch":
                if j.detail.get("phase") == "pending":
                    raise ProfileError("A launch is already starting.")
                j.cancel = True  # an older launch that's only watching the log (or waiting for the server): let it go

        def run(job: Job):
            def status(msg: str) -> None:
                job.message = msg
            if wait:
                target = target_fn()
                label = (getattr(target, "name", "") or "the server") if target else ""
                job.detail = {"phase": "server", "server": label}
                while target is not None and not job.cancel:
                    job.message = f"Waiting for {label} to come online…"
                    if self._probe(target).online:
                        break
                    slept = 0.0
                    while slept < self.server_poll_seconds and not job.cancel:
                        time.sleep(min(0.2, self.server_poll_seconds))
                        slept += 0.2
                if job.cancel:
                    job.message = "Stopped waiting for the server."
                    return {"cancelled": True}
            job.message = "Starting Valheim…"
            job.detail = {"phase": "pending", "expected": expected}
            started = time.time()
            splash = False
            if self.splash_fn:  # the splash is up before Steam and the game start, so it can show what goes wrong
                try:
                    splash = bool(self.splash_fn(job, path / "BepInEx"))
                except Exception:  # noqa: BLE001 - never block a launch on the splash
                    log.exception("splash failed")
            job.result = {"splash": splash}
            warnings = launch_fn(status)
            job.result = {"warnings": warnings, "splash": splash}
            return self._watch(job, path, started, save_count)
        return {"job": self.jobs.start("launch", title, run).id}

    def _watch(self, job: Job, path: Path, started: float, save_count: Callable[[int], None]) -> dict:
        """Follow LogOutput.log like the launcher's splash does, until the mods are loaded."""
        watcher = LaunchWatcher(path / "BepInEx" / "LogOutput.log", started - 1)
        expected = job.detail.get("expected", 0)
        job.message = "Valheim is starting…"
        deadline = time.monotonic() + self.watch_seconds
        seen, misses, next_check = False, 0, 0.0  # has a game process been seen; checks in a row without one
        while time.monotonic() < deadline and not job.cancel:
            st = watcher.poll()
            job.detail = {"phase": st.phase, "loaded": st.loaded, "total": st.total or expected,
                          "final": st.final, "last_mod": st.last_mod, "errors": len(st.errors),
                          "expected": expected, "elapsed": round(time.time() - started)}
            if st.total or expected:
                job.progress = min(0.99, st.loaded / (st.total or expected)) if st.phase == "loading" else job.progress
            if st.phase == "ready":
                count = st.final or st.loaded
                job.message = f"{count} mods loaded. Valheim is opening!" if count else "Mods loaded. Valheim is opening!"
                if count:
                    save_count(count)
                return {**job.result, "loaded": count, "errors": len(st.errors)}
            if time.monotonic() >= next_check:  # log errors alone are not a failed launch; a dead game is
                next_check = time.monotonic() + GAME_CHECK_SECONDS
                if self.game_running_fn():
                    seen, misses = True, 0
                elif seen:
                    misses += 1
            if seen and misses >= 2:
                job.message = "Valheim closed before the mods finished loading."
                job.detail["phase"] = "failed"
                return {**job.result, "failed": "crashed", "loaded": st.loaded, "errors": len(st.errors)}
            if not seen and st.phase == "waiting" and time.time() - started > NO_START_SECONDS:
                job.message = "Valheim didn't open."
                job.detail["phase"] = "failed"
                return {**job.result, "failed": "no-start"}
            time.sleep(self.poll_seconds)
        job.message = "Stopped watching. Valheim may still be starting."
        return {**job.result, "gave_up": True}

    # mods
    def _plan_reply(self, name: str, plan) -> dict:
        pid = uuid.uuid4().hex[:12]
        now = time.time()
        self.plans = {k: v for k, v in self.plans.items() if now - v[2] < 3600}
        self.plans[pid] = (name, plan, now)
        return {"plan": pid, **plan.to_dict(self.store.get(name))}

    def resolve(self, name: str, body: dict) -> dict:
        from .modmanage import lookup, parse_ref, plan_install

        prof = self.store.get(name)
        wanted, seen = [], set()
        refs = [(None, r) for r in body.get("refs", []) if isinstance(r, str) and r.strip()]
        refs += [(m.get("backend"), m.get("ident", "")) for m in body.get("mods", []) if isinstance(m, dict)]
        versions = {str(m.get("ident", "")).lower(): str(m["version"]) for m in body.get("mods", [])
                    if isinstance(m, dict) and m.get("version")}
        for backend, ref in refs:
            if backend is None:
                backend, ident = parse_ref(ref)
            else:
                ident = ref
            if ident.lower() in versions:
                from .modmanage import package_version

                entry = self._index_entry(backend, ident)
                pkg = package_version(entry, versions[ident.lower()])
            else:
                pkg = lookup(self.get_bytes, ident, backend)
            if pkg.ident.lower() not in seen:
                seen.add(pkg.ident.lower())
                wanted.append(pkg)
        if not wanted:
            raise ProfileError("Nothing to install.")
        return self._plan_reply(name, plan_install(prof, wanted, self.get_bytes))

    def upload(self, name: str, zip_path: Path, owner: str) -> dict:
        from .modmanage import plan_install, read_zip

        prof = self.store.get(name)
        pkg = read_zip(zip_path, prof, owner)
        return self._plan_reply(name, plan_install(prof, [pkg], self.get_bytes))

    def install(self, name: str, body: dict) -> dict:
        from .modmanage import install

        entry = self.plans.pop(str(body.get("plan", "")), None)
        if entry is None or entry[0] != name:
            raise ProfileError("That install plan has expired. Try again.")
        plan = entry[1]

        def run(job: Job):
            def out(msg: str) -> None:
                job.message = msg

            def progress(f: float) -> None:
                job.progress = f
            with self.lock:
                changes = install(self.store.get(name), plan.packages, self.download, out, progress)
            job.message = ""
            return {"changes": changes}
        n = len(plan.packages)
        return {"job": self.jobs.start("install", f"Installing {n} mod{'s' if n != 1 else ''}", run).id}

    def _index_entry(self, backend: str | None, ident: str) -> dict:
        self.index.ensure()
        for b in ([backend] if backend else []) + ["thunderstore", "hexium"]:
            e = self.index.find(b, ident)
            if e:
                return e
        if any(s["loading"] for s in self.index.status().values()):
            raise ProfileError("The mod list is still downloading. Try again in a moment.")
        raise ProfileError(f"{ident} isn't in the mod list (local mods have no other versions).")

    def versions(self, name: str, query: dict) -> dict:
        ident = (query.get("ident") or [""])[0]
        backend = (query.get("backend") or [""])[0] or None
        rec = next((r for r in self.store.get(name).records() if r.ident.lower() == ident.lower()), None)
        e = self._index_entry(backend, ident)
        return {"ident": e["id"], "backend": e["b"], "installed": rec.version if rec else None,
                "pinned": bool(rec and rec.pinned),
                "versions": [{"version": v, "date": d, "deps": deps} for v, d, _url, deps in e.get("vs", [])]}

    def pin(self, name: str, body: dict) -> dict:
        from .modmanage import set_pinned

        with self.lock:
            set_pinned(self.store.get(name), str(body.get("ident", "")), bool(body.get("pinned")))
        return {}

    # configs
    def configs(self, name: str) -> dict:
        from .configedit import list_files

        prof = self.store.get(name)
        return {"files": list_files(prof.path, [(m.ident, m.name) for m in prof.mods()])}

    def config_read(self, name: str, query: dict) -> dict:
        from .configedit import read

        return read(self.store.get(name).path, (query.get("path") or [""])[0])

    def config_write(self, name: str, body: dict) -> dict:
        from .configedit import read, write
        from .modmanage import backups_root

        prof = self.store.get(name)
        rel = str(body.get("path", ""))
        with self.lock:
            if "text" in body:
                write(prof.path, rel, text=str(body["text"]), backup_dir=backups_root(prof) / "configs")
            else:
                vals = {(str(v["section"]), str(v["key"])): str(v["value"]) for v in body.get("values", [])
                        if isinstance(v, dict)}
                write(prof.path, rel, values=vals, backup_dir=backups_root(prof) / "configs")
        return read(prof.path, rel)

    # publish / server
    def publish_state(self, name: str | None = None, probe_status: bool = True) -> dict:
        from . import publishctl

        st = (publishctl.state(self.store.root, probe_status) if name is None
              else publishctl.profile_state(self.store.get(name), self.store.root, probe_status))
        st["unlocked"] = self.unlocked or not st.get("pin_required")
        st["running"] = next((j.id for j in self.jobs.running() if j.kind == "publish"), None)
        return st

    def publish_status(self, name: str) -> dict:
        """Just the server status line for a profile's Publish page (the page polls it in the background)."""
        st = self.publish_state(name)
        return {"status": st.get("status"), "restart_waiting": st.get("restart_waiting", False)}

    def _need_unlock(self) -> None:
        from .restarter import pin_required

        if pin_required() and not self.unlocked:
            raise ProfileError("Enter the Server tools PIN first.")

    def publish_unlock(self, body: dict) -> dict:
        from .restarter import check_pin

        if not check_pin(str(body.get("pin", ""))):
            raise ProfileError("That PIN isn't right.")
        self.unlocked = True
        return {"unlocked": True}

    def publish_save(self, name: str, body: dict) -> dict:
        """Store this profile's own publish settings (the form on the Publish page)."""
        from .publisher import PublishError, clean_settings

        self._need_unlock()
        prof = self.store.get(name)
        raw = body.get("settings")
        if not isinstance(raw, dict):
            raise ProfileError("No settings sent.")
        try:
            settings = clean_settings(raw)
        except PublishError as e:
            raise ProfileError(str(e)) from None
        clash = self.store.publish_conflict(prof, settings)
        if clash:
            raise ProfileError(clash)
        with self.lock:
            fresh = type(prof).load(prof.path)
            fresh.data["publish"] = settings
            fresh.save()
        return self.publish_state(name)

    def publish_secret(self, name: str, body: dict) -> dict:
        """Store a key for this profile outside profile.json (see secrets.py). An empty value removes it."""
        from . import secrets

        self._need_unlock()
        prof = self.store.get(name)
        key, value = str(body.get("key", "")), str(body.get("value", "")).strip()
        if key not in ("pelican_key",):
            raise ProfileError("Unknown key.")
        with self.lock:
            prof.save()  # makes sure the profile has an id
            secrets.put(prof.id, key, value)
        return self.publish_state(name)

    def publish_import(self, name: str) -> dict:
        """One-time copy of publish.toml's settings into this profile (publish.toml itself is left alone)."""
        from . import publishctl
        from .publisher import PublishError, settings_from_toml

        self._need_unlock()
        prof = self.store.get(name)
        if prof.publish is not None:
            raise ProfileError(f"{name} already has its own publish settings.")
        try:
            settings = settings_from_toml(publishctl.config_path())
        except PublishError as e:
            raise ProfileError(str(e)) from None
        clash = self.store.publish_conflict(prof, settings)
        if clash:
            raise ProfileError(clash)
        with self.lock:
            fresh = type(prof).load(prof.path)
            fresh.data["publish"] = settings
            fresh.save()
        return self.publish_state(name)

    def publish_run(self, body: dict, name: str | None = None) -> dict:
        from . import publishctl

        self._need_unlock()
        manager_profile = None
        if name is not None:
            st = publishctl.profile_state(self.store.get(name), self.store.root)
            if st["mode"] == "profile":
                manager_profile = name
            elif st["mode"] != "legacy":
                raise ProfileError(f"{name} has no publish settings yet. Fill them in or import them from publish.toml.")
        action = str(body.get("action", ""))
        if action not in publishctl.ACTIONS:
            raise ProfileError("Unknown action.")
        if any(j.kind == "publish" for j in self.jobs.running()):
            raise ProfileError("Something is already running. Wait for it to finish.")
        label = publishctl.ACTIONS[action][0]

        def run(job: Job):
            return publishctl.run(action, job, self.publish_cmd, manager_profile)
        return {"job": self.jobs.start("publish", label, run).id}

    def make_published(self, name: str) -> dict:
        from . import publishctl

        self._need_unlock()
        prof = self.store.get(name)
        return {"config": publishctl.set_source(prof.path)}

    def uninstall_info(self, name: str, body: dict) -> dict:
        from .modmanage import dependents, orphans_after_removing

        prof = self.store.get(name)
        ident = str(body.get("ident", ""))
        return {"dependents": dependents(prof, ident), "orphans": orphans_after_removing(prof, ident)}

    def uninstall(self, name: str, body: dict) -> dict:
        from .modmanage import uninstall

        idents = [i for i in body.get("idents", []) if isinstance(i, str) and i]
        with self.lock:
            return {"changes": uninstall(self.store.get(name), idents)}

    def enable(self, name: str, body: dict) -> dict:
        from .modmanage import dependents, set_enabled

        ident, on = str(body.get("ident", "")), bool(body.get("enabled"))
        with self.lock:
            prof = self.store.get(name)
            renamed = set_enabled(prof, ident, on)
            return {"renamed": renamed, "dependents": [] if on else dependents(prof, ident)}

    def updates(self, name: str) -> dict:
        from .modmanage import check_updates

        return {"updates": check_updates(self.store.get(name), self.get_bytes)}

    # browsing
    def browse(self, query: dict) -> dict:
        def q(k: str, d: str = "") -> str:
            return (query.get(k) or [d])[0]
        self.index.ensure()
        try:
            offset, limit = max(0, int(q("offset", "0"))), min(100, max(1, int(q("limit", "40"))))
        except ValueError:
            offset, limit = 0, 40
        total, items = self.index.search(q("q"), q("source", "all"), q("category"), q("sort", "downloads"),
                                         offset, limit, q("deprecated") == "1")
        have: dict[str, tuple[str, bool, str | None]] = {}
        if q("profile"):
            try:
                have = {r.ident.lower(): (r.version, r.enabled, r.backend) for r in self.store.get(q("profile")).records()}
            except ProfileError:
                pass
        from .modupdates import is_newer

        out = []
        for e in items:
            cur = have.get(e["id"].lower())
            sites = [{**site, "update": bool(cur and site["b"] == cur[2] and is_newer(site["v"], cur[0]))}
                     for site in e["sites"]]
            e = {k: v for k, v in e.items() if k != "vs"}
            out.append({**e, "sites": sites, "installed": cur[0] if cur else None,
                        "installed_from": cur[2] if cur else None, "update": any(x["update"] for x in sites)})
        return {"total": total, "offset": offset, "items": out, "status": self.index.status()}

    def categories(self) -> dict:
        self.index.ensure()
        return {"categories": self.index.categories(), "status": self.index.status()}

    def open_url(self, body: dict) -> dict:
        url = str(body.get("url", ""))
        host = urlsplit(url).hostname or ""
        if not url.startswith("https://") or not any(host == h or host.endswith("." + h) for h in OPEN_URL_HOSTS):
            raise ProfileError("Only Thunderstore and Hexium pages can be opened from here.")
        (self.open_url_fn or open_in_browser)(url)
        return {}

    # phone access
    def _tailscale(self) -> dict:
        from .remote import tailscale_info

        return (self.tailscale_fn or tailscale_info)()

    def apply_remote(self) -> None:
        """Start or stop the Tailscale listener to match the settings."""
        want = self.settings.remote_enabled
        if self.remote_srv and (not want or self.remote_srv.server_address[1] != self.settings.port):
            self.remote_srv.shutdown()
            self.remote_srv.server_close()
            self.remote_srv = None
        if not want or self.remote_srv:
            if not want:
                self.remote_error = ""
            return
        ts = self._tailscale()
        if not ts.get("ip"):
            self.remote_error = ("Tailscale isn't running on this computer." if ts.get("installed")
                                 else "Tailscale isn't installed on this computer.")
            return
        try:
            srv = ManagerHTTPServer(self, ts["ip"], self.settings.port, remote=True, names=ts.get("names", []))
        except OSError as e:
            self.remote_error = f"Couldn't listen on {ts['ip']}:{self.settings.port}: {e.strerror or e}"
            return
        srv.start()
        self.remote_srv, self.remote_error = srv, ""
        log.info("phone access on http://%s:%d/", ts["ip"], self.settings.port)

    def keep_remote_up(self, every: float = 30.0) -> None:
        """Tailscale often starts after us (at login): keep trying until the listener is up."""
        def loop():
            while True:
                time.sleep(every)
                if self.settings.remote_enabled and not self.remote_srv:
                    try:
                        self.apply_remote()
                    except Exception as e:  # noqa: BLE001
                        log.debug("phone access retry: %s", e)
        threading.Thread(target=loop, name="remote-retry", daemon=True).start()

    def settings_state(self, remote_request: bool) -> dict:
        from . import remote

        ts = self._tailscale()
        port = self.settings.port
        addrs = ([f"http://{ts['ip']}:{port}/"] if ts.get("ip") else []) + [f"http://{n}:{port}/" for n in ts.get("names", [])[:1]]
        if ts.get("ip") and ts.get("names") and remote.serve_points_at(ts["ip"], port):
            addrs.insert(0, f"https://{ts['names'][0]}/")  # tailscale serve: HTTPS, so the phone can install it as an app
        return {
            "is_remote": remote_request,
            "remote": {"enabled": bool(self.settings.remote.get("enabled")), "port": port,
                       "has_password": self.settings.has_password, "listening": bool(self.remote_srv),
                       "error": self.remote_error, "addresses": addrs},
            "tailscale": ts,
            "service": {"supported": remote.service_supported(), "enabled": remote.service_enabled(),
                        "active": remote.service_active()},
            "sessions": self.settings.sessions(),
        }

    def settings_write(self, action: str, body: dict) -> dict:
        from . import remote

        if action == "password":
            self.settings.set_password(str(body.get("password", "")))
        elif action == "remote":
            enabled = bool(body.get("enabled"))
            if enabled and not self.settings.has_password:
                raise remote.RemoteError("Set a password first.")
            self.settings.set_remote(enabled, body.get("port"))
            self.apply_remote()
        elif action == "service":
            (remote.enable_service if body.get("enabled") else remote.disable_service)()
        elif action == "sessions-clear":
            self.settings.end_all_sessions()
        else:
            return None
        return self.settings_state(False)

    def open_game(self) -> dict:
        from .launcher_app import LauncherCore

        game = LauncherCore("").find_game()
        if game is None:
            raise ProfileError("Couldn't find Valheim. Open the launcher once and pick the Valheim folder.")
        self.open_folder_fn(Path(game))
        return {"path": str(game)}

    def open(self, name: str) -> dict:
        self.open_folder_fn(self.store.get(name).path)
        return {}


# -- HTTP ----------------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    server: "ManagerHTTPServer"
    server_version = f"LynxManager/{__version__}"

    def log_message(self, fmt, *args):  # quiet: into the log, not stderr
        log.debug("%s %s", self.address_string(), fmt % args)

    # helpers
    def _send(self, code: int, body: bytes, ctype: str, extra: dict | None = None) -> None:
        headers = {"Content-Type": ctype, "Content-Length": str(len(body)), "Cache-Control": "no-store",
                   "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer", **(extra or {})}
        self.send_response(code)
        for k, v in headers.items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, code: int, data: dict) -> None:
        self._send(code, json.dumps(data).encode(), "application/json")

    def _host_ok(self) -> bool:
        host = (self.headers.get("Host") or "").lower()
        return host in self.server.allowed_hosts

    def _cookie(self, name: str) -> str:
        c = cookies.SimpleCookie(self.headers.get("Cookie", ""))
        return c[name].value if name in c else ""

    def _token_ok(self, query: dict, allow_query: bool) -> bool:
        app = self.server.app
        tok = self.headers.get("X-Lynx-Token", "")
        if not tok and allow_query:
            tok = (query.get("t") or [""])[0] or self._cookie("lynx_session" if self.server.remote else "lynx_token")
        if not tok:
            return False
        if self.server.remote:  # over Tailscale only a signed-in session counts
            return app.settings.session_ok(tok)
        return hmac.compare_digest(tok, app.token)

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_BODY:
            raise ValueError("request too large")
        raw = self.rfile.read(n) if n else b"{}"
        data = json.loads(raw or b"{}")
        if not isinstance(data, dict):
            raise ValueError("expected a JSON object")
        return data

    # routing
    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def do_OPTIONS(self):  # never approve cross-site requests
        self._send(403, b"", "text/plain")

    def _handle(self, method: str) -> None:
        if not self._host_ok():
            self._send(403, b"wrong host", "text/plain")
            return
        url = urlsplit(self.path)
        query = parse_qs(url.query)
        parts = [unquote(p) for p in url.path.split("/") if p]
        app = self.server.app
        if method == "GET" and not parts:
            self._page(query)
            return
        if parts == ["manifest.webmanifest"] and method == "GET":
            self._send(200, json.dumps(MANIFEST).encode(), "application/manifest+json", {"Cache-Control": "max-age=86400"})
            return
        if parts == ["login"] and self.server.remote:
            self._login(method)
            return
        if parts == ["logout"] and method == "POST" and self.server.remote:
            tok = self.headers.get("X-Lynx-Token", "") or self._cookie("lynx_session")
            if tok:
                app.settings.end_session(tok)
            self._send(200, b"{}", "application/json", {"Set-Cookie": "lynx_session=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict"})
            return
        if method == "GET" and parts[0] == "assets" and "/".join(parts[1:]) in PUBLIC_ASSETS:
            f = ASSETS.joinpath(*parts[1:])
            if f.is_file():
                self._send(200, f.read_bytes(), "image/png", {"Cache-Control": "max-age=86400"})
                return
        if not parts or parts[0] != "api":
            self._send(404, b"not found", "text/plain")
            return
        if not self._token_ok(query, allow_query=(method == "GET")):
            self._json(401, {"error": "not signed in"})
            return
        app.touch()
        if self.server.remote and len(parts) > 1 and (parts[1] in LOCAL_ONLY or parts[-1] in LOCAL_ONLY) \
                and not (method == "GET" and parts[1] == "settings"):
            self._json(403, {"error": "That only works on the computer itself."})
            return
        try:
            result = self._route(method, parts[1:], app, query)
        except (ProfileError, ValueError, FileExistsError, ModInstallError, ConfigError, RemoteError) as e:
            self._json(400, {"error": str(e)})
            return
        except Exception as e:  # noqa: BLE001
            log.error("API error:\n%s", traceback.format_exc())
            self._json(500, {"error": f"{type(e).__name__}: {e}"})
            return
        if result is None:
            self._json(404, {"error": "not found"})
        elif isinstance(result, tuple):  # (bytes, content type)
            self._send(200, result[0], result[1], {"Cache-Control": "max-age=3600"})
        else:
            self._json(200, result)

    def _route(self, method: str, p: list[str], app: ManagerApp, query: dict):
        if method == "GET":
            if p == ["ping"]:
                return {"ok": True, "version": __version__, "build": BUILD}
            if p == ["state"]:
                return app.state()
            if p == ["gale", "profiles"]:
                return app.gale_list()
            if p == ["browse"]:
                return app.browse(query)
            if p == ["browse", "categories"]:
                return app.categories()
            if len(p) == 2 and p[0] == "jobs":
                job = app.jobs.get(p[1])
                if not job:
                    return None
                data = asdict(job)
                since = int((query.get("since") or ["0"])[0] or 0)
                data["log"], data["log_total"] = job.log[since:], len(job.log)
                return data
            if p == ["launcher", "state"]:
                return app.launcher.state()
            if p == ["publish"]:
                return app.publish_state()
            if p == ["settings"]:
                return app.settings_state(self.server.remote)
            if p == ["qr"]:
                from .qrcode import svg

                text = (query.get("text") or [""])[0]
                if not text or len(text) > 300:
                    raise ValueError("QR text must be 1-300 characters.")
                return (svg(text).encode(), "image/svg+xml")
            if len(p) == 3 and p[0] == "profiles" and p[2] == "publish":
                return app.publish_state(p[1], probe_status=(query.get("status") or ["1"])[0] != "0")
            if len(p) == 3 and p[0] == "profiles" and p[2] == "publish-status":
                return app.publish_status(p[1])
            if len(p) == 3 and p[0] == "profiles" and p[2] == "versions":
                return app.versions(p[1], query)
            if len(p) == 3 and p[0] == "profiles" and p[2] == "configs":
                return app.configs(p[1])
            if len(p) == 3 and p[0] == "profiles" and p[2] == "config":
                return app.config_read(p[1], query)
            if len(p) == 2 and p[0] == "profiles":
                return app.profile(p[1])
            if len(p) == 3 and p[0] == "profiles" and p[2] == "updates":
                return app.updates(p[1])
            if len(p) == 4 and p[0] == "profiles" and p[2] == "icon":
                icon = app.store.get(p[1]).icon_path(p[3])
                return (icon.read_bytes(), "image/png") if icon else None
            return None
        if len(p) == 3 and p[0] == "profiles" and p[2] == "upload":
            return self._upload(p[1], query, app)
        body = self._body()
        if p == ["profiles"]:
            return app.create(body)
        if p == ["gale", "import"]:
            return app.gale_import(body)
        if p == ["browse", "refresh"]:
            app.index.ensure(force=True)
            return {"status": app.index.status()}
        if p == ["open-url"]:
            return app.open_url(body)
        if p == ["open-game"]:
            return app.open_game()
        if p == ["shutdown"]:  # a newer manager is taking over
            if app.on_shutdown is None:
                raise ProfileError("This manager can't be stopped from here.")
            from .manager_app import should_replace

            theirs = (self.headers.get("X-Lynx-Version", ""), self.headers.get("X-Lynx-Build", ""))
            if not should_replace(theirs, (__version__, BUILD)):
                # an older copy (say, an outdated built launcher's) asking: it opens a window onto us instead
                raise ProfileError(f"This manager ({__version__}) is newer than the one asking ({theirs[0] or 'old'}).")
            threading.Thread(target=app.on_shutdown, name="shutdown", daemon=True).start()
            return {"ok": True}
        if len(p) == 2 and p[0] == "settings":
            return app.settings_write(p[1], body)
        if len(p) == 3 and p[0] == "jobs" and p[2] == "cancel":
            job = app.jobs.get(p[1])
            if job is None:
                raise ProfileError("No such job.")
            if job.kind == "launch":  # only the launch wait/watch understands cancel
                job.cancel = True
            return {"ok": True}
        if len(p) == 2 and p[0] == "launcher":
            lc = app.launcher
            handlers = {"sync": lambda: lc.sync(), "launch": lambda: lc.launch(body), "launch-check": lambda: lc.launch_check(body),
                        "game-dir": lambda: lc.set_game_dir(body), "settings": lambda: lc.save_settings(body),
                        "self-update": lambda: lc.update_action(body), "diagnostics": lambda: lc.diagnostics(),
                        "open-logs": lambda: lc.open_logs(), "exit": lambda: lc.exit_app(),
                        "open-settings": lambda: {"opened": bool(app.open_window_fn("settings"))}}
            if p[1] in handlers:
                return handlers[p[1]]()
            return None
        if p == ["publish", "unlock"]:
            return app.publish_unlock(body)
        if p == ["publish", "run"]:
            return app.publish_run(body)
        if len(p) == 3 and p[0] == "profiles":
            name, action = p[1], p[2]
            if action == "clone":
                return app.clone(name, body)
            if action == "rename":
                return app.rename(name, body)
            if action == "delete":
                return app.delete(name)
            if action == "launch":
                return app.launch(name, body)
            if action == "launch-check":
                return app.launch_check(name)
            if action == "open":
                return app.open(name)
            if action == "resolve":
                return app.resolve(name, body)
            if action == "install":
                return app.install(name, body)
            if action == "uninstall-info":
                return app.uninstall_info(name, body)
            if action == "uninstall":
                return app.uninstall(name, body)
            if action == "enable":
                return app.enable(name, body)
            if action == "pin":
                return app.pin(name, body)
            if action == "config":
                return app.config_write(name, body)
            if action == "publish-run":
                return app.publish_run(body, name)
            if action == "publish-settings":
                return app.publish_save(name, body)
            if action == "publish-secret":
                return app.publish_secret(name, body)
            if action == "publish-import":
                return app.publish_import(name)
            if action == "make-published":
                return app.make_published(name)
        return None

    def _upload(self, name: str, query: dict, app: ManagerApp) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0 or n > MAX_UPLOAD:
            raise ValueError("The zip is empty or too large.")
        dest = app.uploads / f"{uuid.uuid4().hex}.zip"
        left = n
        with open(dest, "wb") as f:
            while left:
                chunk = self.rfile.read(min(left, 1024 * 1024))
                if not chunk:
                    raise ValueError("The upload was cut off.")
                f.write(chunk)
                left -= len(chunk)
        return app.upload(name, dest, (query.get("owner") or [""])[0])

    def _login(self, method: str) -> None:
        app = self.server.app
        if method == "GET":
            self._send(200, LOGIN.read_bytes(), "text/html; charset=utf-8", {"Content-Security-Policy": CSP})
            return
        addr = self.client_address[0]
        wait = app.limiter.blocked(addr)
        if wait:
            self._json(429, {"error": f"Too many wrong passwords. Try again in {int(wait // 60) + 1} min."})
            return
        try:
            body = self._body()
        except ValueError:
            body = {}
        if not app.settings.check_password(str(body.get("password", ""))):
            app.limiter.failed(addr)
            self._json(401, {"error": "Wrong password."})
            return
        app.limiter.succeeded(addr)
        device = (self.headers.get("User-Agent") or "a device")[:120]
        token = app.settings.new_session(f"{device} ({addr})")
        cookie = f"lynx_session={token}; Path=/; Max-Age={30 * 86400}; HttpOnly; SameSite=Strict"
        self._send(200, b'{"ok": true}', "application/json", {"Set-Cookie": cookie})

    def _page(self, query: dict) -> None:
        app = self.server.app
        if self.server.remote:
            tok = self._cookie("lynx_session")
            if not app.settings.session_ok(tok):
                self._send(303, b"", "text/plain", {"Location": "/login"})
                return
            html = (page_html().replace("__LYNX_TOKEN__", tok).replace("__LYNX_VERSION__", __version__)
                    .replace("__LYNX_REMOTE__", "1"))
            self._send(200, html.encode("utf-8"), "text/html; charset=utf-8", {"Content-Security-Policy": CSP})
            return
        tok = (query.get("t") or [""])[0]
        if tok and hmac.compare_digest(tok, app.token):
            # set the cookie and drop the token from the address bar
            c = cookies.SimpleCookie()
            c["lynx_token"] = app.token
            c["lynx_token"]["httponly"] = True
            c["lynx_token"]["samesite"] = "Strict"
            c["lynx_token"]["path"] = "/"
            view = (query.get("view") or [""])[0]
            where = f"/?view={view}" if view in ("simple", "advanced", "settings") else "/"  # --view for one run
            if where != "/" and "win" in query:
                where += "&win=1"  # a window that holds only the settings
            self._send(303, b"", "text/plain", {"Location": where, "Set-Cookie": c["lynx_token"].OutputString()})
            return
        if not self._token_ok(query, allow_query=True):
            self._send(401, "Open the manager from the launcher (or the link it printed).".encode(), "text/plain; charset=utf-8")
            return
        html = (page_html().replace("__LYNX_TOKEN__", app.token).replace("__LYNX_VERSION__", __version__)
                .replace("__LYNX_REMOTE__", "0"))
        self._send(200, html.encode("utf-8"), "text/html; charset=utf-8", {"Content-Security-Policy": CSP})


class ManagerHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, app: ManagerApp, host: str = "127.0.0.1", port: int = 0, remote: bool = False,
                 names: list[str] | None = None):
        super().__init__((host, port), Handler)
        self.app = app
        self.remote = remote  # the Tailscale listener: password sessions only
        real = self.server_address[1]
        hosts = {"127.0.0.1", "localhost"} if host in ("127.0.0.1", "localhost") else {host}
        hosts |= {n.lower() for n in names or []}
        self.allowed_hosts = {f"{n}:{real}" for n in hosts}
        if remote:  # through `tailscale serve` the Host is the bare MagicDNS name
            self.allowed_hosts |= {n.lower() for n in names or [] if "." in n}

    @property
    def url(self) -> str:
        host, port = self.server_address[:2]
        return f"http://{host}:{port}/?t={self.app.token}"

    def start(self) -> threading.Thread:
        t = threading.Thread(target=self.serve_forever, name="manager-http", daemon=True)
        t.start()
        return t
