"""The launcher half of the single app: sync the pack, update the app, pick the game folder,
launch Valheim, save diagnostics. Served by the same server as the manager (Advanced view);
the page's Simple view talks to /api/launcher/*.

It wraps LauncherCore (launcher_app.py), which owns the real work, and uses the manager's job
runner so the page can poll progress the same way for every long task.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path
from typing import Callable

from . import __version__, doorstop, selfupdate
from .profiles import ProfileError

log = logging.getLogger(__name__)

START_VIEWS = ("simple", "advanced")
DEFAULT_PACK = "default"  # the one published pack today (the baked-in manifest); more come with subscriptions
LAUNCH_MODES = ("auto", "steam", "direct")
BUSY_KINDS = ("sync", "launch", "update")  # one of these running blocks starting another


class LauncherService:
    def __init__(self, app, core=None):
        self.app = app
        self._core = core
        self.update: dict = {"state": "idle", "version": "", "progress": 0.0, "error": ""}
        self.relaunch_fn: Callable[[Path], None] | None = None  # set by the app: stop the server, start the new exe
        self._info = None
        self._srv: tuple[float, dict] = (0.0, {"known": False})
        self.diagnostics_fn: Callable | None = None  # tests

    @property
    def core(self):
        if self._core is None:
            import os

            from . import build_config
            from .launcher_app import LauncherCore, update_args

            url = os.environ.get("LYNX_MANIFEST_URL") or build_config.MANIFEST_URL
            self._core = LauncherCore(url, **update_args())
        return self._core

    @property
    def log_dir(self) -> Path:
        return self.core.data_dir / "logs"

    def target(self) -> tuple[str, str]:
        """What the Simple view is set to use: ("pack", id) or ("profile", name).

        Only one published pack exists for now (id "default", the baked-in manifest); more come with
        subscriptions. A profile that has since been deleted falls back to the first pack.
        """
        raw = self.core.settings.simple_target
        if raw.startswith("profile:"):
            return "profile", raw[8:]
        return "pack", raw[5:] if raw.startswith("pack:") else DEFAULT_PACK

    def own_profile(self):
        """The player's own manager profile when Simple is set to one (None for a pack, or if it's gone)."""
        kind, name = self.target()
        if kind != "profile":
            return None
        try:
            return self.app.store.get(name)
        except ProfileError:
            return None

    def packs(self) -> list[dict]:
        return [{"id": DEFAULT_PACK, "name": self.pack_name()}]

    def pack_name(self) -> str:
        try:
            m = json.loads((self.core.profile_dir / ".lynx" / "manifest.json").read_text("utf-8"))
            return str(m.get("name") or "Published pack")
        except (OSError, ValueError, AttributeError):
            return "Published pack"

    def _busy(self) -> bool:
        return any(j.kind in BUSY_KINDS for j in self.app.jobs.running())

    # -- state ------------------------------------------------------------------------

    def state(self) -> dict:
        core = self.core
        game = core.find_game()
        view = core.settings.start_view
        prof = self.own_profile()
        kind, name = self.target()
        return {
            "simple_target": f"profile:{prof.name}" if prof else f"pack:{name if kind == 'pack' else DEFAULT_PACK}",
            "packs": self.packs(),
            "profiles": [p.name for p in self.app.store.list()],
            "target_missing": kind == "profile" and prof is None,
            "update_channel": core.channel,
            "update_channel_available": bool(core.test_update_url),
            "version": __version__,
            "start_view": view if view in START_VIEWS else "simple",
            "game_dir": str(game) if game else "",
            "game_found": game is not None,
            "can_launch": prof.has_bepinex() if prof else core.can_launch(),
            "launch_mode": core.settings.launch_mode if core.settings.launch_mode in LAUNCH_MODES else "auto",
            "auto_update": core.settings.auto_update.lower() != "no",
            "close_on_launch": core.settings.close_on_launch.lower() != "no",
            "can_self_update": bool(core.update_url) and selfupdate.is_frozen(),
            "update": dict(self.update),
            "server": self.server_status(),
            "busy": self._busy(),
        }

    def _target(self):
        prof = self.own_profile()
        if prof is not None:
            return self.app._server_target(prof)
        if self.app.server_target_fn:
            return self.app.server_target_fn(self.core.profile_dir)
        from . import publishctl, serverstatus

        return serverstatus.find_target(self.core.profile_dir, publishctl.config_path())

    def server_status(self, max_age: float = 15.0) -> dict:
        """The game server's status line; asked at most every `max_age` seconds."""
        when, last = self._srv
        if time.monotonic() - when < max_age:
            return last
        target = self._target()
        if target is None:
            out = {"known": False}
        else:
            st = self.app._probe(target)
            name = getattr(st, "name", "") or getattr(target, "name", "") or ""
            out = {"known": True, "online": bool(st.online), "players": getattr(st, "players", 0),
                   "max": getattr(st, "max_players", 0), "name": name,
                   "text": st.text(name or "Server") if hasattr(st, "text") else ""}
        self._srv = (time.monotonic(), out)
        return out

    # -- sync ---------------------------------------------------------------------------

    def sync(self) -> dict:
        if self._busy():
            raise ProfileError("Something is already running. Wait for it to finish.")
        core = self.core
        prof = self.own_profile()
        if prof is not None:  # one of the player's own profiles: nothing to download
            def look(job):
                fresh = type(prof).load(prof.path)
                ok = fresh.has_bepinex()
                mods = len(fresh.records()) + len(fresh.untracked())
                self._srv = (0.0, self._srv[1])
                return {"ok": ok, "headline": fresh.name, "can_launch": ok, "offline": False, "updated": 0,
                        "detail": (f"{mods} mods. Your own profile: it isn't updated from the server." if ok
                                   else "This profile doesn't have BepInEx installed, so it can't launch yet.")}
            return {"job": self.app.jobs.start("sync", "Checking the profile", look).id}

        def run(job):
            from .sync import SyncResult

            def progress(p) -> None:
                job.detail = {"phase": p.phase, "done": p.done, "total": p.total, "message": p.message}
                job.progress = p.done / p.total if p.total else None
            job.message = "Checking for updates…"
            try:
                r = core.sync(progress)
            except Exception as e:  # noqa: BLE001 - shown on the page like any other result
                log.exception("sync crashed")
                r = SyncResult(error=f"Unexpected error: {e}")
            self._srv = (0.0, self._srv[1])  # the pack may have brought a new server address
            return {"ok": r.ok, "headline": r.headline(), "detail": r.detail(), "can_launch": core.can_launch(),
                    "offline": r.offline, "updated": r.updated}
        return {"job": self.app.jobs.start("sync", "Updating mods", run).id}

    # -- launch ---------------------------------------------------------------------------

    def launch_check(self, body: dict | None = None) -> dict:
        name = str((body or {}).get("profile") or "")
        if name:  # Advanced view: a named profile, same prompt as the Simple view's
            return self.app.launch_check(name)
        target = self._target()
        if target is None:
            return {"known": False}
        st = self.app._probe(target)
        return {"known": True, "online": bool(st.online), "name": getattr(st, "name", "") or getattr(target, "name", "") or ""}

    def _start_game(self, status: Callable[[str], None]) -> list[str]:
        from .manager_server import LaunchError

        core = self.core
        try:
            spec = core.prepare_launch()
            core.ensure_steam(spec, status)
        except (doorstop.DoorstopError, OSError) as e:
            raise LaunchError(str(e)) from e
        core.launch(spec)
        return spec.warnings

    def launch(self, body: dict | None = None) -> dict:
        core = self.core
        if any(j.kind in ("sync", "update") for j in self.app.jobs.running()):
            raise ProfileError("Wait for the update to finish first.")
        named = str((body or {}).get("profile") or "")  # Advanced view: launch this profile, same flow as Simple
        if named:
            return self.app.launch(named, body)
        prof = self.own_profile()
        if prof is not None:
            return self.app.launch(prof.name, body)
        if core.find_game() is None:
            raise ProfileError("Couldn't find Valheim. Pick your Valheim folder first.")
        if not core.can_launch():
            raise ProfileError("The mods haven't been downloaded yet, so there's nothing to launch.")

        def save_count(count: int) -> None:
            core.settings.last_mod_count = str(count)
            core.settings.save()
        return self.app._start_launch("Launching Valheim", core.profile_dir, int(core.settings.last_mod_count or 0),
                                      save_count, self._target, self._start_game, bool((body or {}).get("wait")))

    # -- settings ----------------------------------------------------------------------------

    def set_game_dir(self, body: dict) -> dict:
        path = str(body.get("path", "")).strip().strip('"')
        if not path or not self.core.set_game_dir(Path(path).expanduser()):
            raise ProfileError("That folder doesn't contain Valheim (it should have valheim.exe or valheim.x86_64 in it).")
        return self.state()

    def save_settings(self, body: dict) -> dict:
        s = self.core.settings
        if "start_view" in body:
            if body["start_view"] not in START_VIEWS:
                raise ProfileError("Unknown view.")
            s.start_view = body["start_view"]
        if "launch_mode" in body:
            if body["launch_mode"] not in LAUNCH_MODES:
                raise ProfileError("Unknown launch mode.")
            s.launch_mode = body["launch_mode"]
        if "simple_target" in body:
            t = str(body["simple_target"])
            if t.startswith("profile:"):
                self.app.store.get(t[8:])  # must exist
            elif t not in ("",) + tuple(f"pack:{p['id']}" for p in self.packs()):
                raise ProfileError("Unknown pack or profile.")
            s.simple_target = t
        if "update_channel" in body:
            if body["update_channel"] not in ("stable", "test"):
                raise ProfileError("Update channel must be stable or test.")
            s.update_channel = str(body["update_channel"])
        if "close_on_launch" in body:
            s.close_on_launch = "yes" if body["close_on_launch"] else "no"
        if "auto_update" in body:
            s.auto_update = "yes" if body["auto_update"] else "no"
        s.save()
        return self.state()

    # -- updating the app itself -----------------------------------------------------------------

    def start_update_check(self, apply: bool = True) -> bool:
        """Look for a newer release in the background and (by default) install it. False if not applicable."""
        if not self.core.self_update_enabled() or self.update["state"] in ("checking", "downloading"):
            return False
        self.update = {"state": "checking", "version": "", "progress": 0.0, "error": ""}
        threading.Thread(target=self._update_worker, args=(apply,), name="self-update", daemon=True).start()
        return True

    def _update_worker(self, apply: bool) -> None:
        core = self.core
        info = core.check_self_update()
        if info is None:
            self.update = {"state": "uptodate", "version": "", "progress": 0.0, "error": ""}
            return
        self._info = info
        self.update = {"state": "available", "version": info.version, "progress": 0.0, "error": ""}
        if apply:
            self.apply_update()

    def apply_update(self) -> bool:
        info = self._info
        if info is None or self._busy():
            return False
        self.update = {"state": "downloading", "version": info.version, "progress": 0.0, "error": ""}

        def progress(done: int, total: int) -> None:
            self.update["progress"] = done / total if total else 0.0
        try:
            exe = self.core.apply_self_update(info, progress)
        except Exception as e:  # noqa: BLE001 - carry on with this version
            log.exception("self-update failed")
            self.update = {"state": "failed", "version": info.version, "progress": 0.0, "error": str(e)}
            return False
        self.update = {"state": "ready", "version": info.version, "progress": 1.0, "error": ""}
        if self.relaunch_fn:
            self.relaunch_fn(exe)
        return True

    def update_action(self, body: dict) -> dict:
        action = body.get("action")
        if action == "check":
            if not self.start_update_check(apply=True):
                raise ProfileError("This copy of the app doesn't update itself.")
        elif action == "apply":
            threading.Thread(target=self.apply_update, name="self-update", daemon=True).start()
        else:
            raise ProfileError("Unknown action.")
        return self.state()

    # -- help ------------------------------------------------------------------------------------

    def diagnostics(self) -> dict:
        from . import diagnostics

        save = self.diagnostics_fn or diagnostics.save

        def run(job):
            job.message = "Checking every file; this takes a few seconds."
            path = save(self.core, self.log_dir / "launcher.log", self.server_status().get("text", ""))
            try:
                self.app.open_folder_fn(path.parent)
            except OSError:
                pass
            return {"path": str(path), "name": path.name, "folder": str(path.parent)}
        return {"job": self.app.jobs.start("diagnostics", "Saving diagnostics", run).id}

    def exit_app(self) -> dict:
        """The page asks the app to quit (the launcher closes itself once Valheim is up)."""
        self.app.quit_fn()
        return {"ok": True}

    def open_logs(self) -> dict:
        self.app.open_folder_fn(self.log_dir)
        return {"ok": True}
