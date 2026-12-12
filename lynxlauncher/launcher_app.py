"""Client entry point: settings, logging, sync + launch orchestration, command line."""

from __future__ import annotations

import argparse
import json
import logging
import logging.handlers
import os
import subprocess
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from . import APP_NAME, __version__, build_config
from . import doorstop, selfupdate, steam
from .http import HttpFetcher
from .paths import user_data_dir
from .sync import Fetcher, Progress, ProgressFn, Syncer, SyncResult

log = logging.getLogger("lynxlauncher")


@dataclass
class Settings:
    game_dir: str = ""
    launch_mode: str = "auto"  # auto | steam | direct (direct = run valheim.exe without Steam -applaunch; Windows only)
    close_on_launch: str = "yes"  # "no" = keep the launcher open after Valheim has started
    auto_update: str = "yes"   # "no" = never replace the launcher exe with a newer release
    last_mod_count: str = ""   # mods BepInEx loaded last time; sizes the splash progress bar
    start_view: str = "simple"  # simple | advanced: which view the app opens in
    simple_target: str = ""     # what the Simple view loads and launches: "" / "pack:<id>" / "profile:<name>"
    update_channel: str = ""    # stable | test; "" = the channel this build was made for

    @classmethod
    def load(cls, path: Path) -> "Settings":
        try:
            raw = json.loads(path.read_text("utf-8"))
            known = {k: v for k, v in raw.items() if k in cls.__dataclass_fields__ and isinstance(v, str)}
            s = cls(**known)
        except (OSError, ValueError, TypeError):
            s = cls()
        s._path = path  # type: ignore[attr-defined]
        return s

    def save(self) -> None:
        path: Path = self._path  # type: ignore[attr-defined]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(asdict(self), indent=2), "utf-8")


def setup_logging(data_dir: Path, verbose: bool = False) -> Path:
    log_dir = data_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / "launcher.log"
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    fh = logging.handlers.RotatingFileHandler(log_path, maxBytes=1_000_000, backupCount=3, encoding="utf-8")
    fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s"))
    root.addHandler(fh)
    if sys.stderr is not None:  # None in a windowed PyInstaller build
        sh = logging.StreamHandler()
        sh.setFormatter(logging.Formatter("%(levelname)s: %(message)s"))
        sh.setLevel(logging.DEBUG if verbose else logging.WARNING)
        root.addHandler(sh)
    return log_path


def update_args(disabled: bool = False) -> dict:
    """The self-update addresses and default channel for LauncherCore (LYNX_UPDATE_URL overrides both channels)."""
    if disabled:
        return {}
    env = os.environ.get("LYNX_UPDATE_URL")
    if env:
        return {"update_url": env, "test_update_url": env}
    return {"update_url": build_config.UPDATE_URL, "test_update_url": build_config.TEST_UPDATE_URL,
            "default_channel": build_config.DEFAULT_CHANNEL}


class LauncherCore:
    def __init__(
        self,
        manifest_url: str,
        data_dir: Path | None = None,
        profile_dir: Path | None = None,
        game_dir: Path | None = None,
        fetcher: Fetcher | None = None,
        update_url: str = "",
        test_update_url: str = "",
        default_channel: str = "stable",
    ):
        self.manifest_url = manifest_url
        self.stable_update_url = update_url
        self.test_update_url = test_update_url
        self.default_channel = default_channel if default_channel in ("stable", "test") else "stable"
        self.data_dir = Path(data_dir) if data_dir else user_data_dir()
        self.profile_dir = Path(profile_dir) if profile_dir else self.data_dir / "profile"
        self.settings = Settings.load(self.data_dir / "settings.json")
        self._game_override = Path(game_dir) if game_dir else None
        self.fetcher = fetcher or HttpFetcher()

    # -- game folder -------------------------------------------------------

    def find_game(self) -> Path | None:
        if self._game_override:
            return self._game_override if steam.is_valheim_dir(self._game_override) else None
        if self.settings.game_dir and steam.is_valheim_dir(Path(self.settings.game_dir)):
            return Path(self.settings.game_dir)
        found = steam.find_valheim()
        if found:
            self.settings.game_dir = str(found)
            self.settings.save()
        return found

    def set_game_dir(self, path: str | Path) -> bool:
        p = Path(path)
        if not steam.is_valheim_dir(p):
            return False
        self.settings.game_dir = str(p)
        self.settings.save()
        return True

    # -- self-update ---------------------------------------------------------

    @property
    def channel(self) -> str:
        c = self.settings.update_channel
        return c if c in ("stable", "test") else self.default_channel

    @property
    def update_url(self) -> str:
        """Where this install looks for a newer version: its channel's address (test falls back to stable)."""
        if self.channel == "test" and self.test_update_url:
            return self.test_update_url
        return self.stable_update_url

    def self_update_enabled(self) -> bool:
        return bool(self.update_url) and selfupdate.is_frozen() and self.settings.auto_update.lower() != "no"

    def check_self_update(self) -> selfupdate.UpdateInfo | None:
        """Newer launcher release, or None. Never raises: a failed check just means no update."""
        if not self.self_update_enabled():
            return None
        try:
            info = selfupdate.check(self.update_url, __version__, self.fetcher)
        except Exception as e:  # noqa: BLE001 - offline, GitHub hiccup, bad JSON: carry on
            log.warning("update check failed: %s", e)
            return None
        if info:
            log.info("launcher update available: %s -> %s", __version__, info.version)
        return info

    def apply_self_update(self, info: selfupdate.UpdateInfo, progress=None) -> Path:
        return selfupdate.apply(info, self.fetcher, selfupdate.current_exe(), progress)

    # -- sync --------------------------------------------------------------

    def sync(self, progress: ProgressFn | None = None) -> SyncResult:
        log.info("%s %s, profile %s, manifest %s", APP_NAME, __version__, self.profile_dir, self.manifest_url)
        result = Syncer(self.profile_dir, self.fetcher).run(self.manifest_url, progress or (lambda p: None))
        log.info("sync result: %s / %s", result.headline(), result.detail())
        return result

    @property
    def game_log(self) -> Path:
        return self.profile_dir / "BepInEx" / "LogOutput.log"

    def can_launch(self) -> bool:
        return self.profile_dir.joinpath(*doorstop.PRELOADER_REL).is_file()

    # -- launch ------------------------------------------------------------

    def prepare_launch(self) -> doorstop.LaunchSpec:
        game = self.find_game()
        if game is None:
            raise doorstop.DoorstopError("Couldn't find Valheim. Pick the Valheim folder first.")
        info = doorstop.detect_doorstop(self.profile_dir)
        kind = doorstop.detect_game_kind(game)
        log.info("game %s (%s), doorstop v%d", game, kind.value, info.version)
        doorstop.prepare_game_dir(game, info, kind)
        root = steam.steam_root_for_game(game)
        cmd = steam.steam_command(root)
        mode = self.settings.launch_mode
        spec = doorstop.build_launch(kind, game, info, cmd, mode)
        if kind is doorstop.GameKind.LINUX_PROTON and root is not None:
            opts = steam.launch_options(root)
            if not any("winhttp" in o.lower() for o in opts):
                spec.warnings.append(
                    "Valheim is running through Proton, so Steam needs one launch option for the mods to load.\n\n"
                    "In Steam: right-click Valheim → Properties → Launch Options, and paste:\n\n"
                    f"{doorstop.PROTON_LAUNCH_OPTIONS}\n\n"
                    "(It has been copied to your clipboard.) You only have to do this once."
                )
        return spec

    def ensure_steam(self, spec: doorstop.LaunchSpec, status=lambda msg: None, timeout: float = 180,
                     sleep=time.sleep, clock=time.time) -> None:
        """Native Linux Valheim crashes without a logged-in Steam client: start it and wait."""
        if not spec.start_steam or not sys.platform.startswith("linux"):
            return
        if steam.steam_ready():
            return
        started = clock()
        newer_than = 0.0
        if steam.steam_process_running():
            status("Waiting for Steam to sign in…")
        else:
            status("Starting Steam…")
            steam.start_steam(spec.start_steam)
            newer_than = started - 1  # ignore a login left over from a Steam that crashed
        while not steam.steam_ready(newer_than=newer_than):
            if clock() - started > timeout:
                raise doorstop.DoorstopError(
                    "Steam didn't finish starting. If it's asking you to sign in, do that, then press Launch again.")
            sleep(1)
        log.info("Steam is ready after %.0fs", clock() - started)
        status("Steam is ready, starting Valheim…")
        sleep(5)  # Steam takes a moment after login before games can talk to it

    def launch(self, spec: doorstop.LaunchSpec) -> subprocess.Popen:
        return doorstop.start(spec)


def _cli_progress(p: Progress) -> None:
    if p.phase == "download" and p.total:
        pct = 100 * p.done // p.total
        print(f"\r  downloading {pct:3d}%", end="", flush=True)
    elif p.phase == "apply" and p.done == 0:
        print("\n  installing…", flush=True)


def main(argv: list[str] | None = None) -> int:
    args_in = sys.argv[1:] if argv is None else argv
    if args_in[:1] == ["--lynx-publish"]:  # the frozen exe doubling as lynx-publish (Server tools)
        from . import publisher

        return publisher.main(args_in[1:])
    if args_in[:1] == ["--splash-selftest"]:  # CI: does the packaged Tcl/Tk open the launch splash?
        from . import splash

        return splash.selftest()
    if args_in[:1] == ["--lynx-manager"]:  # the manager used to be a separate program: same app now
        args_in = args_in[1:]
        argv = args_in
    ap = argparse.ArgumentParser(prog="LynxModLauncher", description=f"{APP_NAME} {__version__}")
    ap.add_argument("--manifest-url", help="override the built-in manifest URL")
    ap.add_argument("--game-dir", type=Path, help="Valheim folder (skips Steam detection)")
    ap.add_argument("--data-dir", type=Path, help="launcher data folder (settings, logs, profile)")
    ap.add_argument("--profile-dir", type=Path, help="mod profile folder (default: <data-dir>/profile)")
    ap.add_argument("--sync-only", action="store_true", help="update the mods without a window and exit")
    ap.add_argument("--headless", action="store_true", help="update and launch without a window")
    ap.add_argument("--print-launch", action="store_true", help="with --headless: print the launch command instead of running it")
    ap.add_argument("--no-self-update", action="store_true", help="don't check for a newer launcher")
    ap.add_argument("--no-window", action="store_true", help="just run the app's server (phone access) and print its address")
    ap.add_argument("--port", type=int, default=0, help="port for the app's server (default: any free one)")
    ap.add_argument("--profiles", type=Path, help="manager profile folder (default: <data-dir>/profiles)")
    ap.add_argument("--view", choices=["simple", "advanced"], help="open in this view this time (Settings sets the default)")
    ap.add_argument("--resume", action="store_true", help=argparse.SUPPRESS)  # restarted by a self-update
    ap.add_argument("-v", "--verbose", action="store_true")
    ap.add_argument("--version", action="version", version=__version__)
    args = ap.parse_args(args_in if argv is None else argv)
    if args.data_dir:
        os.environ["LYNX_HOME"] = str(args.data_dir)  # everything (profiles, state, logs) follows the data folder

    url = args.manifest_url or os.environ.get("LYNX_MANIFEST_URL") or build_config.MANIFEST_URL
    data_dir = args.data_dir or user_data_dir()
    log_path = setup_logging(data_dir, args.verbose)
    core = LauncherCore(url, data_dir, args.profile_dir, args.game_dir, **update_args(args.no_self_update))
    if selfupdate.is_frozen():
        selfupdate.cleanup_old()

    if not (args.sync_only or args.headless):
        if getattr(sys, "frozen", False):
            # Programs we start (the browser, xdg-open, tailscale, systemctl) must not inherit the
            # app's bundled libraries. Our own process already loaded its libraries, so this is safe.
            clean = doorstop.child_env()
            os.environ.clear()
            os.environ.update(clean)
        log.info("starting (%s)", " ".join(args_in) or "window")
        from .manager_app import run_app

        return run_app(core, args)

    if args.headless:
        info = core.check_self_update()
        if info:
            print(f"Updating launcher to {info.version}…")
            try:
                exe = core.apply_self_update(info)
                selfupdate.relaunch(exe, sys.argv[1:])
                return 0
            except Exception as e:  # noqa: BLE001
                log.error("self-update failed: %s", e)
                print(f"Launcher update failed ({e}); continuing with this version.")

    result = core.sync(_cli_progress)
    print(f"\n{result.headline()}. {result.detail()}".strip())
    if args.sync_only:
        return 0 if result.ok else 1
    if not core.can_launch():
        print("Nothing to launch yet.")
        return 1
    try:
        spec = core.prepare_launch()
    except doorstop.DoorstopError as e:
        print(f"Can't launch: {e}")
        return 1
    for w in spec.warnings:
        print(f"\nNOTE: {w}\n")
    if args.print_launch:
        print(subprocess.list2cmdline(spec.argv))
        for k in sorted(k for k, v in spec.env.items() if os.environ.get(k) != v):
            print(f"  {k}={spec.env[k]}")
        return 0
    try:
        core.ensure_steam(spec, lambda m: print(m))
    except doorstop.DoorstopError as e:
        print(f"Can't launch: {e}")
        return 1
    core.launch(spec)
    return 0


if __name__ == "__main__":
    sys.exit(main())
