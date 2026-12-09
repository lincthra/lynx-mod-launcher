"""Start the manager: the local server, then a window onto it.

Window, in order of preference:
  1. pywebview, if installed (a real app window; uses WebView2 on Windows, WebKitGTK on Linux)
  2. a Chromium-family browser in app mode (--app=URL: its own window, no tabs or address bar)
  3. the default browser
With --no-window it just serves (and prints the address) until stopped.

Only one manager runs at a time: a second start just opens another window onto the first.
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

TITLE = f"{APP_NAME} — Manager"
CHROMIUMS = ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable", "brave", "brave-browser",
             "microsoft-edge", "microsoft-edge-stable", "vivaldi", "vivaldi-stable", "opera")
APP_ID = "lynx-mod-manager"  # window class / Wayland app id, matched by the .desktop file
WIN_CHROMIUMS = (r"Microsoft\Edge\Application\msedge.exe", r"Google\Chrome\Application\chrome.exe",
                 r"BraveSoftware\Brave-Browser\Application\brave.exe")


def manager_log_path() -> Path:
    return user_data_dir() / "logs" / "manager.log"


def window_marker() -> Path:
    return user_data_dir() / "manager-window.stamp"


def mark_window_opened() -> None:
    """Tell the launcher's Manager button that a window is up (it watches this file's time)."""
    try:
        window_marker().parent.mkdir(parents=True, exist_ok=True)
        window_marker().write_text(str(time.time()), "utf-8")
    except OSError:
        pass


def window_opened_after(t: float) -> bool:
    try:
        return float(window_marker().read_text("utf-8")) >= t
    except (OSError, ValueError):
        return False


def setup_logging(verbose: bool = False) -> None:
    logging.basicConfig(level=logging.DEBUG if verbose else logging.INFO, format="%(levelname)s: %(message)s")
    try:
        manager_log_path().parent.mkdir(parents=True, exist_ok=True)
        fh = logging.handlers.RotatingFileHandler(manager_log_path(), maxBytes=1_000_000, backupCount=2, encoding="utf-8")
        fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s"))
        logging.getLogger().addHandler(fh)
    except OSError:
        pass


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


def version_key(v: str) -> tuple:
    """Order versions: 0.3.4 < 0.3.5.dev2 < 0.3.5 (setuptools-scm style; anything odd sorts first)."""
    m = re.match(r"(\d+(?:\.\d+)*)(?:\.dev(\d+))?", v or "")
    if not m:
        return ((), 0, 0)
    release = tuple(int(x) for x in m.group(1).split("."))
    release += (0,) * (3 - len(release))
    return (release, 0 if m.group(2) else 1, int(m.group(2) or 0))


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


def install_desktop_entry() -> None:
    """Linux: a menu entry with the lynx icon, which also gives the window its taskbar icon."""
    if not sys.platform.startswith("linux"):
        return
    data = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    icons = Path(__file__).with_name("assets") / "icons"
    if getattr(sys, "frozen", False):
        exec_line = f'"{sys.executable}" --lynx-manager'
    else:
        exec_line = shutil.which("lynx-manager") or f'"{sys.executable}" -m lynxlauncher.manager_app'
    entry = (f"[Desktop Entry]\nType=Application\nName=Lynx Mod Manager\nComment=Valheim mod profiles\n"
             f"Exec={exec_line}\nIcon={APP_ID}\nTerminal=false\nCategories=Game;\nStartupWMClass={APP_ID}\n")
    try:
        for size in (16, 24, 32, 48, 64, 128, 256):  # every size, so the taskbar never scales a big one down
            src = (icons / f"lynx-{size}.png").read_bytes()
            icon = data / "icons" / "hicolor" / f"{size}x{size}" / "apps" / f"{APP_ID}.png"
            if not icon.is_file() or icon.read_bytes() != src:
                icon.parent.mkdir(parents=True, exist_ok=True)
                icon.write_bytes(src)
        desktop = data / "applications" / f"{APP_ID}.desktop"
        if not desktop.is_file() or desktop.read_text("utf-8") != entry:
            desktop.parent.mkdir(parents=True, exist_ok=True)
            desktop.write_text(entry, "utf-8")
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


def open_window(url: str, wait: bool) -> bool:
    """Show the manager. With wait=True, block until that window closes (where we can tell).

    Returns True if we could wait for the window, False if it went to a browser we can't track.
    """
    mark_window_opened()
    try:
        import webview  # type: ignore

        if wait:
            webview.create_window(TITLE, url, width=1180, height=780, min_size=(720, 480))
            webview.start(icon=str(icon_file()))
            return True
    except Exception as e:  # noqa: BLE001 - not installed, or no GTK/Qt/WebView2 backend
        log.info("pywebview not available (%s)", e)
    from .doorstop import child_env

    chrome = find_chromium()
    if chrome:
        profile = Path(tempfile.gettempdir()) / "lynx-manager-window"
        cmd = [chrome, f"--app={url}", f"--user-data-dir={profile}", "--window-size=1180,780", "--no-first-run",
               "--no-default-browser-check", f"--class={APP_ID}"]
        log.info("opening a window with %s", chrome)
        started = time.monotonic()
        try:
            out = open(manager_log_path(), "a", encoding="utf-8")  # noqa: SIM115 - the browser's own errors go here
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


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="lynx-manager", description=f"{TITLE} {__version__}")
    ap.add_argument("--no-window", action="store_true", help="just run the server and print its address")
    ap.add_argument("--port", type=int, default=0, help="port to listen on (default: any free one)")
    ap.add_argument("--profiles", type=Path, help="profile folder (default: <launcher data>/profiles)")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args(argv)
    setup_logging(args.verbose)
    if getattr(sys, "frozen", False):
        # Programs we start (the browser, xdg-open, tailscale, systemctl) must not inherit the
        # launcher's bundled libraries. Our own process already loaded its libraries, so this is safe.
        from .doorstop import child_env

        clean = child_env()
        os.environ.clear()
        os.environ.update(clean)
    log.info("starting (%s)", " ".join(argv if argv is not None else sys.argv[1:]) or "window")

    install_desktop_entry()
    from .manager_server import BUILD

    found = _running()
    if found and found[2] != BUILD:
        if should_replace((__version__, BUILD), (found[3], found[2])):
            print(f"A manager from before an update ({found[3] or '?'}) is running; replacing it with {__version__}.", flush=True)
            found = None if replace_old(found) else _running()
        else:
            print(f"A newer manager ({found[3]}) is already running; opening it instead of this one ({__version__}).",
                  flush=True)
    if found:
        print(f"The manager is already running: {found[0]}")
        if not args.no_window:
            open_window(found[0], wait=False)
        return 0

    from .manager_server import ManagerApp, ManagerHTTPServer
    from .profiles import ProfileStore

    app = ManagerApp(ProfileStore(args.profiles))
    server = ManagerHTTPServer(app, "127.0.0.1", args.port)
    server.start()
    write_state(server.url, app.token)

    def shutdown_for_newer() -> None:
        time.sleep(0.3)  # let the "ok" reach the new manager first
        while any(j.kind != "launch" for j in app.jobs.running()):
            time.sleep(0.5)
        server.shutdown()
        server.server_close()
        if app.remote_srv:
            app.remote_srv.shutdown()
            app.remote_srv.server_close()
        clear_state()
        os._exit(0)
    app.on_shutdown = shutdown_for_newer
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
    print(f"{TITLE} running at {server.url}", flush=True)
    try:
        if args.no_window:
            while True:
                time.sleep(3600)
        elif not open_window(server.url, wait=True):
            # a normal browser tab: we can't tell when it closes, so keep serving
            print("Opened in your browser. Press Ctrl+C here to stop the manager.", flush=True)
            while True:
                time.sleep(3600)
    except KeyboardInterrupt:
        pass
    finally:
        while any(j.kind != "launch" for j in app.jobs.running()):  # don't cut a copy off halfway
            time.sleep(0.5)
        server.shutdown()
        server.server_close()
        if app.remote_srv:
            app.remote_srv.shutdown()
            app.remote_srv.server_close()
        clear_state()
        # The window closed but phone access should carry on: hand over to the background service.
        from . import remote

        if not args.no_window and app.settings.remote_enabled and remote.service_enabled() and not remote.service_active():
            remote.start_service()
    return 0


if __name__ == "__main__":
    sys.exit(main())
