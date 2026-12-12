"""The app: the local server (launcher + manager API), then a window onto it.

launcher_app.main() is the one entry point and calls run_app() here. The window shows the
Simple view (the launcher) or the Advanced view (the manager), see assets/manager.html.

Window, in order of preference:
  1. pywebview, if installed (a real app window; uses WebView2 on Windows, WebKitGTK on Linux)
  2. a Chromium-family browser in app mode (--app=URL: its own window, no tabs or address bar)
  3. the default browser
With --no-window it just serves (and prints the address) until stopped.

Only one app runs at a time: a second start just opens another window onto the first.
"""

from __future__ import annotations

import argparse
import json
import logging
import logging.handlers
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import webbrowser
from pathlib import Path

from . import APP_NAME, __version__
from .paths import user_data_dir

log = logging.getLogger(__name__)

TITLE = APP_NAME
CHROMIUMS = ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable", "brave", "brave-browser",
             "microsoft-edge", "microsoft-edge-stable", "vivaldi", "vivaldi-stable", "opera")
APP_ID = "lynx-mod-launcher"  # window class / Wayland app id, matched by the .desktop file
OLD_APP_ID = "lynx-mod-manager"  # the menu entry from when the manager was a separate program
WIN_CHROMIUMS = (r"Microsoft\Edge\Application\msedge.exe", r"Google\Chrome\Application\chrome.exe",
                 r"BraveSoftware\Brave-Browser\Application\brave.exe")


def window_log_path() -> Path:
    """Where the browser window's own stderr goes (it's noisy), apart from the app's launcher.log."""
    return user_data_dir() / "logs" / "browser.log"


def state_file() -> Path:
    return user_data_dir() / "manager.json"


def _running() -> tuple[str, str, str, str] | None:
    """(url, token, build, version) of a manager that's already running, or None."""
    path = state_file()
    try:
        data = json.loads(path.read_text("utf-8"))
        url, token = data["url"], data["token"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    import urllib.request

    base = url.split("/?", 1)[0]
    req = urllib.request.Request(base + "/api/ping", headers={"X-Lynx-Token": token})
    try:
        with urllib.request.urlopen(req, timeout=2) as r:  # noqa: S310 - our own loopback server
            reply = json.loads(r.read())
            if reply.get("ok"):
                return url, token, str(reply.get("build", "")), str(reply.get("version", ""))
    except Exception:  # noqa: BLE001
        pass
    return None


def running_url() -> str | None:
    found = _running()
    return found[0] if found else None


from .selfupdate import version_key  # noqa: E402


def should_replace(mine: tuple[str, str], theirs: tuple[str, str]) -> bool:
    """(version, build) pairs. Replace a running manager only with something newer.

    A built launcher (a release) and a pipx install from the repo can both be on one PC,
    each with its own copy of the code. Without this they'd keep replacing each other, and
    whichever started last would win even if it was older.
    """
    if version_key(mine[0]) != version_key(theirs[0]):
        return version_key(mine[0]) > version_key(theirs[0])
    return mine[1] != theirs[1]  # same version, different code: a local rebuild; the newest start wins


def replace_old(found: tuple) -> bool:
    """A manager from before an update is still running: stop it so this one serves the new code.

    Returns True once it's gone. If the old one was the background service, it exits cleanly,
    so systemd leaves it stopped; this manager serves instead, and hands back to the service
    (now with the new code) when its window closes.
    """
    import urllib.request

    url, token = found[0], found[1]
    from .manager_server import BUILD

    req = urllib.request.Request(url.split("/?", 1)[0] + "/api/shutdown", data=b"{}", method="POST",
                                 headers={"X-Lynx-Token": token, "Content-Type": "application/json",
                                          "X-Lynx-Version": __version__, "X-Lynx-Build": BUILD})
    try:
        urllib.request.urlopen(req, timeout=3).read()  # noqa: S310
    except Exception as e:  # noqa: BLE001
        log.info("couldn't ask the old manager to stop: %s", e)
        return False
    for _ in range(40):  # it finishes any copy in progress first
        time.sleep(0.25)
        if not _running():
            return True
    return False


def write_state(url: str, token: str) -> None:
    path = state_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)  # the token is a password
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump({"url": url, "token": token, "pid": os.getpid(), "version": __version__}, f)
    os.replace(tmp, path)


def clear_state() -> None:
    try:
        state_file().unlink()
    except OSError:
        pass


def default_browser_command() -> str | None:
    """The desktop's default browser, if it's Chromium-based (Vivaldi, Brave, …): use that one."""
    try:
        from .doorstop import child_env

        out = subprocess.run(["xdg-settings", "get", "default-web-browser"], capture_output=True, text=True,
                             timeout=3, env=child_env()).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    stem = out.removesuffix(".desktop").lower()
    for name in CHROMIUMS:
        if stem == name or stem.startswith(name):
            for cand in (stem, name):
                found = shutil.which(cand)
                if found:
                    return found
    return None


def icon_file() -> Path:
    return Path(__file__).with_name("assets") / "icons" / "lynx-256.png"


def wayland_app_id(chrome: str | None) -> str:
    """The id a Chromium-family browser gives an --app window on Wayland.

    It ignores --class there and names the window <browser>-<host>__<path>-<profile>, so the menu entry's
    StartupWMClass has to say that for the taskbar to find our icon (else KDE shows a generic Wayland "W").
    """
    name = Path(chrome or "").name.lower()
    for start, prefix in (("vivaldi", "vivaldi"), ("google-chrome", "chrome"), ("chrome", "chrome"), ("chromium", "chromium"),
                          ("brave", "brave"), ("microsoft-edge", "msedge"), ("msedge", "msedge"), ("opera", "opera")):
        if name.startswith(start):
            return f"{prefix}-127.0.0.1__-Default"
    return APP_ID


def window_class() -> str:
    on_wayland = bool(os.environ.get("WAYLAND_DISPLAY")) or os.environ.get("XDG_SESSION_TYPE") == "wayland"
    return wayland_app_id(find_chromium()) if on_wayland else APP_ID


def install_desktop_entry() -> None:
    """Linux: one menu entry with the lynx icon, which also gives the window its taskbar icon."""
    if not sys.platform.startswith("linux"):
        return
    data = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    icons = Path(__file__).with_name("assets") / "icons"
    frozen = bool(getattr(sys, "frozen", False))
    if frozen:
        exec_line = f'"{sys.executable}"'
    else:
        exec_line = shutil.which("lynx-launcher") or f'"{sys.executable}" -m lynxlauncher.launcher_app'
    entry = (f"[Desktop Entry]\nType=Application\nName={APP_NAME}\nComment=Valheim mods: update and launch\n"
             f"Exec={exec_line}\nIcon={APP_ID}\nTerminal=false\nCategories=Game;\nStartupWMClass={window_class()}\n")
    try:
        for size in (16, 24, 32, 48, 64, 128, 256):  # every size, so the taskbar never scales a big one down
            src = (icons / f"lynx-{size}.png").read_bytes()
            icon = data / "icons" / "hicolor" / f"{size}x{size}" / "apps" / f"{APP_ID}.png"
            if not icon.is_file() or icon.read_bytes() != src:
                icon.parent.mkdir(parents=True, exist_ok=True)
                icon.write_bytes(src)
        desktop = data / "applications" / f"{APP_ID}.desktop"
        # a development copy doesn't take the menu entry away from the installed app
        if frozen or not desktop.is_file():
            if not desktop.is_file() or desktop.read_text("utf-8") != entry:
                desktop.parent.mkdir(parents=True, exist_ok=True)
                desktop.write_text(entry, "utf-8")
        old = data / "applications" / f"{OLD_APP_ID}.desktop"  # "Lynx Mod Manager", now the same app
        if old.is_file() and "Name=Lynx Mod Manager" in old.read_text("utf-8"):
            old.unlink()
    except OSError as e:
        log.info("couldn't write the desktop entry: %s", e)


def find_chromium() -> str | None:
    if not sys.platform.startswith("win"):
        preferred = default_browser_command()
        if preferred:
            return preferred
    if sys.platform.startswith("win"):
        for base in (os.environ.get("ProgramFiles(x86)"), os.environ.get("ProgramFiles"), os.environ.get("LOCALAPPDATA")):
            for rel in WIN_CHROMIUMS:
                if base and Path(base, rel).is_file():
                    return str(Path(base, rel))
        return None
    for name in CHROMIUMS:
        found = shutil.which(name)
        if found:
            return found
    return None


SIMPLE_SIZE = (520, 300)     # the slim launcher window
ADVANCED_SIZE = (1180, 780)  # the manager
SETTINGS_SIZE = (980, 760)   # Settings opens in its own window


def window_size(view: str | None) -> tuple[int, int]:
    return ADVANCED_SIZE if view == "advanced" else SIMPLE_SIZE


def open_extra_window(url: str, size: tuple[int, int]) -> bool:
    """Another app window beside the open one (Settings). Only where we can: a Chromium-family browser.

    Returns False when there's no such browser (the page then shows the settings inside its own window).
    """
    chrome = find_chromium()
    if not chrome:
        return False
    from .doorstop import child_env

    profile = Path(tempfile.gettempdir()) / "lynx-manager-window"  # same profile: the running browser opens it
    cmd = [chrome, f"--app={url}", f"--user-data-dir={profile}", f"--window-size={size[0]},{size[1]}", "--no-first-run",
           "--no-default-browser-check", f"--class={APP_ID}"]
    try:
        out = open(window_log_path(), "a", encoding="utf-8")  # noqa: SIM115
    except OSError:
        out = subprocess.DEVNULL
    try:
        subprocess.Popen(cmd, env=child_env(), stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                         start_new_session=True)
    except OSError as e:
        log.warning("couldn't open the settings window: %s", e)
        return False
    finally:
        if out is not subprocess.DEVNULL:
            out.close()
    return True


def forget_window_placement(profile: Path) -> None:
    """Chromium remembers where and how big an app window was and then ignores --window-size.

    The slim launcher and the big manager need their own sizes every time, so drop the memory.
    """
    prefs = profile / "Default" / "Preferences"
    try:
        data = json.loads(prefs.read_text("utf-8"))
        if data.get("browser", {}).pop("app_window_placement", None) is not None:
            prefs.write_text(json.dumps(data), "utf-8")
    except (OSError, ValueError, AttributeError):
        pass


def open_window(url: str, wait: bool, size: tuple[int, int] = ADVANCED_SIZE) -> bool:
    """Show the manager. With wait=True, block until that window closes (where we can tell).

    Returns True if we could wait for the window, False if it went to a browser we can't track.
    """
    try:
        import webview  # type: ignore

        if wait:
            webview.create_window(TITLE, url, width=size[0], height=size[1], min_size=(min(size[0], 480), min(size[1], 420)))
            webview.start(icon=str(icon_file()))
            return True
    except Exception as e:  # noqa: BLE001 - not installed, or no GTK/Qt/WebView2 backend
        log.info("pywebview not available (%s)", e)
    from .doorstop import child_env

    chrome = find_chromium()
    if chrome:
        profile = Path(tempfile.gettempdir()) / "lynx-manager-window"
        forget_window_placement(profile)
        cmd = [chrome, f"--app={url}", f"--user-data-dir={profile}", f"--window-size={size[0]},{size[1]}", "--no-first-run",
               "--no-default-browser-check", f"--class={APP_ID}"]
        log.info("opening a window with %s", chrome)
        started = time.monotonic()
        try:
            out = open(window_log_path(), "a", encoding="utf-8")  # noqa: SIM115 - the browser's own errors go here
        except OSError:
            out = subprocess.DEVNULL
        try:
            proc = subprocess.Popen(cmd, env=child_env(), stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                                    start_new_session=True)
        finally:
            if out is not subprocess.DEVNULL:
                out.close()
        try:  # a browser that can't start at all dies within a few seconds
            code = proc.wait(timeout=4)
        except subprocess.TimeoutExpired:
            code = None
        if code not in (None, 0):
            log.warning("%s exited with code %s; opening the default browser instead", chrome, code)
            webbrowser.open(url)
            return False
        if code is None and wait:
            proc.wait()
        # Code 0 that fast: it handed the window to a browser that was already running.
        return wait and time.monotonic() - started > 4
    log.info("no Chromium-family browser found; opening the default browser")
    webbrowser.open(url)
    return False


IDLE_SECONDS = 180  # no page for this long (and nothing running): a closed browser tab, so quit


def _resume_info() -> tuple[int, str] | None:
    """(port, token) of the instance that just restarted into this one after an update."""
    try:
        data = json.loads(state_file().read_text("utf-8"))
        port = int(data["url"].split("//", 1)[1].split("/", 1)[0].rsplit(":", 1)[1])
        return port, str(data["token"])
    except (OSError, ValueError, KeyError, IndexError, TypeError):
        return None


def _bind(app, port: int, retries: int):
    from .manager_server import ManagerHTTPServer

    for i in range(max(1, retries)):
        try:
            return ManagerHTTPServer(app, "127.0.0.1", port)
        except OSError:
            if i == retries - 1:
                raise
            time.sleep(0.5)  # the old copy is still letting go of its port


def _wait_idle(app) -> None:
    """Keep serving until nobody has looked at the page for a while (a tab we can't watch)."""
    from . import splash

    while True:
        time.sleep(2)
        if app.jobs.running() or splash.is_active():
            app.touch()
        elif time.monotonic() - app.last_seen > IDLE_SECONDS:
            return


def run_app(core, args) -> int:
    import threading

    """Start the server and show the window. `args` comes from launcher_app.main()."""
    from . import selfupdate, splash
    from .manager_server import BUILD, ManagerApp
    from .profiles import ProfileStore

    install_desktop_entry()
    start = getattr(args, "view", None) or core.settings.start_view
    start = start if start in ("simple", "advanced") else "simple"
    view_q = f"&view={start}"  # always said, so the page can size its window before it draws
    size = window_size(start)  # slim launcher, or the big manager
    resume = _resume_info() if getattr(args, "resume", False) else None
    found = None if resume else _running()
    if found and found[2] != BUILD:
        if should_replace((__version__, BUILD), (found[3], found[2])):
            print(f"An app from before an update ({found[3] or '?'}) is running; replacing it with {__version__}.", flush=True)
            found = None if replace_old(found) else _running()
        else:
            print(f"A newer app ({found[3]}) is already running; opening it instead of this one ({__version__}).",
                  flush=True)
    if found:
        print(f"The app is already running: {found[0]}")
        if not args.no_window:
            open_window(found[0] + view_q, wait=False, size=size)
        return 0

    app = ManagerApp(ProfileStore(args.profiles), token=resume[1] if resume else None, core=core)
    server = _bind(app, resume[0] if resume else args.port, 40 if resume else 1)
    server.start()
    write_state(server.url, app.token)

    def stop_serving() -> None:
        server.shutdown()
        server.server_close()
        if app.remote_srv:
            app.remote_srv.shutdown()
            app.remote_srv.server_close()

    def cleanup() -> None:
        while any(j.kind != "launch" for j in app.jobs.running()) or splash.is_active():  # copies, the launch splash
            time.sleep(0.5)
        stop_serving()
        clear_state()
        # The window closed but phone access should carry on: hand over to the background service.
        from . import remote

        if not args.no_window and app.settings.remote_enabled and remote.service_enabled() and not remote.service_active():
            remote.start_service()

    def quit_now() -> None:
        """Close the app for good (Valheim is up): the page closes its own window, we stop serving and exit."""
        if args.no_window:
            return  # the background service keeps running

        def go() -> None:
            time.sleep(0.5)
            cleanup()
            os._exit(0)
        threading.Thread(target=go, name="quit", daemon=True).start()
    app.quit_fn = quit_now

    def show_splash(job, log_dir: Path) -> bool:
        return splash.show(job, lambda: app.open_folder_fn(log_dir))
    app.splash_fn = show_splash

    def shutdown_for_newer() -> None:
        time.sleep(0.3)  # let the "ok" reach the new app first
        while any(j.kind != "launch" for j in app.jobs.running()):
            time.sleep(0.5)
        stop_serving()
        clear_state()
        os._exit(0)
    app.on_shutdown = shutdown_for_newer

    def restart_into(exe: Path) -> None:
        """A newer version was installed: become it. The open window reconnects by itself (same port and token)."""
        time.sleep(1.5)  # let the page see "restarting"
        argv = [a for a in sys.argv[1:] if a != "--resume"] + ["--resume"]
        if not sys.platform.startswith("win"):
            selfupdate.exec_new(exe, argv)  # same process id, new program: also right under systemd
        stop_serving()
        selfupdate.relaunch(exe, argv)
        os._exit(0)
    app.launcher.relaunch_fn = restart_into
    app.open_window_fn = lambda view: (not args.no_window
                                       and open_extra_window(f"{server.url}&view={view}&win=1", SETTINGS_SIZE))

    def start_remote() -> None:  # phone access, if it's on in Settings (asks Tailscale: can take seconds)
        app.apply_remote()
        if app.remote_srv:
            print(f"Phone access: http://{app.remote_srv.server_address[0]}:{app.remote_srv.server_address[1]}/", flush=True)
        elif app.remote_error:
            print(f"Phone access is on but not available: {app.remote_error}", flush=True)
    if args.no_window:
        start_remote()
    else:
        import threading

        threading.Thread(target=start_remote, name="remote-start", daemon=True).start()
    app.keep_remote_up()
    if core.self_update_enabled():
        app.launcher.start_update_check()
    print(f"{TITLE} running at {server.url}", flush=True)
    started = time.monotonic()
    try:
        if args.no_window:
            while True:
                time.sleep(3600)
        reconnected = False
        if resume:  # restarted by an update: the window that was open should come back on its own
            while time.monotonic() - started < 12 and not reconnected:
                time.sleep(0.5)
                reconnected = app.last_seen > started
        if reconnected:
            _wait_idle(app)
        elif not open_window(server.url + view_q, wait=True, size=size):
            # a normal browser tab (or a window handed to a running browser): we can't tell when it closes
            print("Opened in your browser; this quits a few minutes after the page is closed.", flush=True)
            _wait_idle(app)
    except KeyboardInterrupt:
        pass
    finally:
        cleanup()
    return 0


def main(argv: list[str] | None = None) -> int:
    """`lynx-manager` and `--lynx-manager` are the same single app now."""
    from .launcher_app import main as app_main

    return app_main(argv)


if __name__ == "__main__":
    sys.exit(main())
