"""CI smoke test for the BUILT executable (the PyInstaller exe, not the Python sources).

usage: smoke_exe.py EXE EXPECTED_VERSION

Runs on the Windows and Linux runners right after PyInstaller. It proves what pytest can't:
the packaged app starts, serves its page and API, reports the stamped version, and a real
self-update (download, SHA check, swap the exe, restart into it with the same port and token)
works on that OS. Windows can't exec, so there it is the spawn-and-exit path.

It cannot check the app window or launching Valheim. The local "update server" is this script;
the update it offers is the same exe copied under a higher version number.
"""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

WIN = sys.platform.startswith("win")
WAIT = 90  # seconds; a onefile exe unpacks itself on first start, slow on a cold Windows runner


def fail(msg: str) -> None:
    print(f"SMOKE FAIL: {msg}", flush=True)
    raise SystemExit(1)


def step(msg: str) -> None:
    print(f"-- {msg}", flush=True)


def free_port() -> int:
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class UpdateServer:
    """Serves latest.json and the 'new' exe. Offers VERSION until the exe was downloaded once,
    then says there is nothing newer (the new process is the same binary and would update forever)."""

    def __init__(self, exe_bytes: bytes, offer: str | None):
        self.exe_bytes, self.offer, self.downloaded = exe_bytes, offer, False
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                if self.path == "/latest.json":
                    version = outer.offer if (outer.offer and not outer.downloaded) else "0.0.1"
                    asset = {"url": "/exe", "sha256": hashlib.sha256(outer.exe_bytes).hexdigest(),
                             "size": len(outer.exe_bytes)}
                    body = json.dumps({"version": version, "assets": {"windows": asset, "linux": asset}}).encode()
                elif self.path == "/exe":
                    body = outer.exe_bytes
                    outer.downloaded = True
                else:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}/latest.json"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def stop(self) -> None:
        self.httpd.shutdown()


def api(base: str, token: str, path: str, timeout: float = 5):
    req = urllib.request.Request(base + path, headers={"X-Lynx-Token": token})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, r.read()


def read_state(data: Path) -> dict | None:
    try:
        return json.loads((data / "manager.json").read_text())
    except (OSError, ValueError):
        return None


def wait_for(what: str, check, timeout: float = WAIT):
    end = time.monotonic() + timeout
    last = None
    while time.monotonic() < end:
        try:
            got = check()
            if got:
                return got
        except (OSError, urllib.error.URLError, ValueError) as e:
            last = e
        time.sleep(0.5)
    fail(f"timed out waiting for {what}" + (f" (last error: {last})" if last else ""))


def kill_tree(pid: int) -> None:
    if WIN:  # the onefile exe is a bootloader plus the real process: take both
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True)
    else:
        try:
            os.kill(pid, 9)
        except OSError:
            pass


def start(exe: Path, data: Path, port: int, update_url: str) -> subprocess.Popen:
    env = dict(os.environ, LYNX_UPDATE_URL=update_url)
    return subprocess.Popen([str(exe), "--no-window", "--data-dir", str(data), "--port", str(port)],
                            env=env, cwd=str(exe.parent), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def up(data: Path, port: int):
    """Wait until the app answers its ping; returns (base url, token, ping dict, pid)."""
    def check():
        st = read_state(data)
        if not st:
            return None
        base = st["url"].split("/?")[0].rstrip("/")
        code, body = api(base, st["token"], "/api/ping")
        return (base, st["token"], json.loads(body), st["pid"]) if code == 200 else None
    got = wait_for("the app to answer /api/ping", check)
    if f":{port}" not in got[0]:
        fail(f"app is on {got[0]}, expected port {port}")
    return got


def log_text(data: Path) -> str:
    try:
        return (data / "logs" / "launcher.log").read_text(errors="replace")
    except OSError:
        return ""


def main() -> None:
    exe_in, expected = Path(sys.argv[1]).resolve(), sys.argv[2]
    work = Path(tempfile.mkdtemp(prefix="lynx-smoke-"))
    exe_bytes = exe_in.read_bytes()
    pids: list[int] = []
    try:
        # ---- 1. starts, serves, right version, nothing to update -------------------------------------
        step("start the exe, no update on offer")
        app_dir = work / "app1"
        app_dir.mkdir()
        exe = app_dir / exe_in.name
        shutil.copy2(exe_in, exe)
        os.chmod(exe, 0o755)
        data = work / "data1"
        srv = UpdateServer(exe_bytes, offer=None)
        port = free_port()
        proc = start(exe, data, port, srv.url)
        base, token, ping, pid = up(data, port)
        pids.append(pid)
        if ping.get("version") != expected:
            fail(f"app reports version {ping.get('version')!r}, the build was stamped {expected!r}")
        step(f"running, version {ping['version']}")
        code, page = api(base, token, "/?view=simple")
        if code != 200 or b"<html" not in page.lower() or len(page) < 5000:
            fail(f"main page looks wrong (status {code}, {len(page)} bytes): the assets may be missing from the exe")
        code, state = api(base, token, "/api/launcher/state")
        if code != 200 or not isinstance(json.loads(state), dict):
            fail("launcher state is not a JSON object")
        try:
            api(base, "wrong-token", "/api/launcher/state")
            fail("API answered with a wrong token")
        except urllib.error.HTTPError as e:
            if e.code not in (401, 403):
                fail(f"wrong token got HTTP {e.code}, expected 401/403")
        time.sleep(3)  # give the startup update check time to run
        if srv.downloaded:
            fail("app downloaded an update although none was offered")
        kill_tree(pid)
        proc.wait(timeout=30)
        srv.stop()

        # ---- 1b. the launch splash: the packaged Tcl/Tk opens a window and it closes by itself -------------
        step("open the launch splash (--splash-selftest)")
        cmd = [str(exe), "--splash-selftest"]
        if not WIN and not os.environ.get("DISPLAY"):
            xvfb = shutil.which("xvfb-run")
            cmd = [xvfb, "-a", *cmd] if xvfb else None
        if cmd is None:
            print("-- no display and no xvfb-run: splash check skipped", flush=True)
        else:
            r = subprocess.run(cmd, cwd=str(exe.parent), timeout=120, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            if r.returncode != 0:
                fail("the splash selftest failed (is Tcl/Tk missing from the exe?): " + r.stdout.decode(errors="replace")[-400:])

        # ---- 2. self-update: download, verify, swap, restart into the new exe -------------------------
        step("start the exe again with a newer version on offer")
        app_dir = work / "app2"
        app_dir.mkdir()
        exe = app_dir / exe_in.name
        shutil.copy2(exe_in, exe)
        os.chmod(exe, 0o755)
        data = work / "data2"
        srv = UpdateServer(exe_bytes, offer="99.0.0")
        port = free_port()
        proc = start(exe, data, port, srv.url)
        before = wait_for("the app to write its state file", lambda: read_state(data))
        pid_before = before["pid"]
        wait_for("the app to download the offered update", lambda: srv.downloaded)
        step("update downloaded; waiting for the restart into the new exe")
        want = "relaunching" if WIN else "restarting into"
        wait_for(f"the log line {want!r}", lambda: want in log_text(data))
        # the restarted app must come back on the same port with the same token
        first = before
        if WIN:  # the new process writes its state file a moment after it starts serving
            wait_for("the new process to write its state file",
                     lambda: (read_state(data) or {}).get("pid") not in (None, pid_before))
        base, token, ping, pid2 = up(data, port)
        pids.append(pid2)
        if token != first["token"]:
            fail("token changed across the restart (an open window would not reconnect)")
        text = log_text(data)
        if "updated launcher to 99.0.0" not in text:
            fail("log has no 'updated launcher to 99.0.0' line")
        if WIN and pid2 == pid_before:
            fail("Windows should have started a new process, but the pid is unchanged")
        # the new process cleans up the swapped-out exe
        leftovers = [p.name for p in app_dir.iterdir() if p.suffix in (".new", ".old")]
        deadline = time.monotonic() + 20
        while leftovers and time.monotonic() < deadline:
            time.sleep(1)
            leftovers = [p.name for p in app_dir.iterdir() if p.suffix in (".new", ".old")]
        if leftovers:
            fail(f"leftover files after the update: {leftovers}")
        if hashlib.sha256(exe.read_bytes()).hexdigest() != hashlib.sha256(exe_bytes).hexdigest():
            fail("exe on disk does not match the downloaded update")
        step("self-update OK")
        kill_tree(pid2)
        srv.stop()
        print("SMOKE OK", flush=True)
    finally:
        for p in pids:
            kill_tree(p)
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    main()
