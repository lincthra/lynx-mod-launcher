import json
import os
import socket
import urllib.error
import urllib.request

import pytest

from lynxlauncher.manager_server import ManagerApp, ManagerHTTPServer
from lynxlauncher.profiles import ProfileStore
from lynxlauncher.remote import RateLimiter, RemoteError, Settings


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def req(url, method="GET", body=None, headers=None):
    data = json.dumps(body).encode() if body is not None else (b"{}" if method == "POST" else None)
    r = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    if body is not None:
        r.add_header("Content-Type", "application/json")

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):
            return None
    try:
        with urllib.request.build_opener(NoRedirect).open(r, timeout=5) as resp:
            return resp.status, resp.read(), resp.headers
    except urllib.error.HTTPError as e:
        return e.code, e.read(), e.headers


def test_settings_password_and_sessions(tmp_path):
    st = Settings(tmp_path / "s.json")
    with pytest.raises(RemoteError):
        st.set_password("short")
    st.set_password("correct horse")
    assert st.check_password("correct horse") and not st.check_password("wrong one")
    tok = st.new_session("phone")
    assert st.session_ok(tok) and not st.session_ok("nope")
    raw = (tmp_path / "s.json").read_text()
    assert tok not in raw and "correct horse" not in raw  # only hashes on disk
    if os.name != "nt":  # Windows has no Unix permission bits
        assert (tmp_path / "s.json").stat().st_mode & 0o077 == 0
    assert Settings(tmp_path / "s.json").session_ok(tok)  # survives a restart
    st.set_password("another password")  # a new password signs everyone out
    assert not st.session_ok(tok)


def test_rate_limiter():
    rl = RateLimiter(max_fails=3, window=60)
    for _ in range(3):
        assert not rl.blocked("a")
        rl.failed("a")
    assert rl.blocked("a") > 0 and not rl.blocked("b")
    rl.succeeded("a")
    assert not rl.blocked("a")


@pytest.fixture
def remote_app(tmp_path, monkeypatch):
    monkeypatch.setenv("LYNX_HOME", str(tmp_path / "home"))
    port = free_port()
    settings = Settings(tmp_path / "s.json")
    app = ManagerApp(ProfileStore(tmp_path / "profiles"), token="local-token", settings=settings,
                     get_bytes=lambda u: b"", download=lambda u, d: None,
                     tailscale_fn=lambda: {"ip": "127.0.0.1", "names": ["box.tail1234.ts.net"], "installed": True})
    local = ManagerHTTPServer(app)
    local.start()
    lbase = f"http://127.0.0.1:{local.server_address[1]}"
    yield app, lbase, port
    local.shutdown()
    if app.remote_srv:
        app.remote_srv.shutdown()
        app.remote_srv.server_close()


def test_phone_access_end_to_end(remote_app):
    app, lbase, port = remote_app
    H = {"X-Lynx-Token": "local-token"}
    # needs a password first
    code, raw, _ = req(lbase + "/api/settings/remote", "POST", {"enabled": True, "port": port}, H)
    assert code == 400 and b"password" in raw
    assert req(lbase + "/api/settings/password", "POST", {"password": "phone-pass-123"}, H)[0] == 200
    code, raw, _ = req(lbase + "/api/settings/remote", "POST", {"enabled": True, "port": port}, H)
    st = json.loads(raw)
    assert code == 200 and st["remote"]["listening"], st
    assert st["remote"]["addresses"][0] == f"http://127.0.0.1:{port}/"
    rbase = f"http://127.0.0.1:{port}"

    # not signed in: the page sends you to the login, the API refuses, the local token is no good here
    code, _, headers = req(rbase + "/")
    assert code == 303 and headers["Location"] == "/login"
    assert req(rbase + "/login")[0] == 200
    assert req(rbase + "/api/state")[0] == 401
    assert req(rbase + "/api/state", headers=H)[0] == 401
    assert req(rbase + "/manifest.webmanifest")[0] == 200
    # MagicDNS name is an allowed host; anything else isn't
    assert req(rbase + "/login", headers={"Host": f"box.tail1234.ts.net:{port}"})[0] == 200
    assert req(rbase + "/login", headers={"Host": f"evil.example:{port}"})[0] == 403

    # sign in
    assert req(rbase + "/login", "POST", {"password": "nope"})[0] == 401
    code, _, headers = req(rbase + "/login", "POST", {"password": "phone-pass-123"})
    assert code == 200
    cookie = headers["Set-Cookie"]
    assert "HttpOnly" in cookie and "SameSite=Strict" in cookie
    session = cookie.split(";")[0].split("=", 1)[1]
    code, html, _ = req(rbase + "/", headers={"Cookie": f"lynx_session={session}"})
    assert code == 200 and session.encode() in html and b"local-token" not in html
    S = {"X-Lynx-Token": session}
    assert req(rbase + "/api/state", headers=S)[0] == 200
    st = json.loads(req(rbase + "/api/settings", headers=S)[1])
    assert st["is_remote"] is True and len(st["sessions"]) == 1
    # things that act on the PC's desktop, or change access, are refused from the phone
    assert req(rbase + "/api/settings/remote", "POST", {"enabled": False}, S)[0] == 403
    assert req(rbase + "/api/settings/password", "POST", {"password": "taken-over-1"}, S)[0] == 403
    assert req(rbase + "/api/open-game", "POST", {}, S)[0] == 403
    assert req(rbase + "/api/open-url", "POST", {"url": "https://thunderstore.io/"}, S)[0] == 403
    # sign out
    assert req(rbase + "/logout", "POST", {}, S)[0] == 200
    assert req(rbase + "/api/state", headers=S)[0] == 401

    # turning it off closes the listener
    req(lbase + "/api/settings/remote", "POST", {"enabled": False}, H)
    assert app.remote_srv is None
    with pytest.raises(OSError):
        urllib.request.urlopen(rbase + "/login", timeout=2)


def test_wrong_passwords_lock_out(remote_app):
    app, lbase, port = remote_app
    H = {"X-Lynx-Token": "local-token"}
    req(lbase + "/api/settings/password", "POST", {"password": "phone-pass-123"}, H)
    req(lbase + "/api/settings/remote", "POST", {"enabled": True, "port": port}, H)
    rbase = f"http://127.0.0.1:{port}"
    codes = [req(rbase + "/login", "POST", {"password": f"guess{i}"})[0] for i in range(6)]
    assert codes == [401] * 5 + [429]
    assert req(rbase + "/login", "POST", {"password": "phone-pass-123"})[0] == 429  # even the right one, for now


def test_no_tailscale_reports_why(tmp_path, monkeypatch):
    monkeypatch.setenv("LYNX_HOME", str(tmp_path / "home"))
    settings = Settings(tmp_path / "s.json")
    settings.set_password("phone-pass-123")
    settings.set_remote(True, free_port())
    app = ManagerApp(ProfileStore(tmp_path / "profiles"), settings=settings, get_bytes=lambda u: b"",
                     download=lambda u, d: None, tailscale_fn=lambda: {"ip": None, "names": [], "installed": True})
    app.apply_remote()
    assert app.remote_srv is None and "isn't running" in app.remote_error


def test_qr_endpoint_and_serve_host(remote_app):
    app, lbase, port = remote_app
    H = {"X-Lynx-Token": "local-token"}
    code, raw, headers = req(lbase + "/api/qr?text=http%3A%2F%2F100.1.2.3%3A47823%2F", headers=H)
    assert code == 200 and raw.startswith(b"<svg") and headers["Content-Type"] == "image/svg+xml"
    assert req(lbase + "/api/qr?text=", headers=H)[0] == 400
    req(lbase + "/api/settings/password", "POST", {"password": "phone-pass-123"}, H)
    req(lbase + "/api/settings/remote", "POST", {"enabled": True, "port": port}, H)
    rbase = f"http://127.0.0.1:{port}"
    # tailscale serve forwards with the bare MagicDNS name as Host
    assert req(rbase + "/login", headers={"Host": "box.tail1234.ts.net"})[0] == 200
    assert req(rbase + "/login", headers={"Host": "evil.example"})[0] == 403


def test_newer_manager_can_stop_an_old_one(remote_app):
    import threading
    app, lbase, port = remote_app
    stopped = threading.Event()
    app.on_shutdown = stopped.set
    code, raw, _ = req(lbase + "/api/ping", headers={"X-Lynx-Token": "local-token"})
    assert json.loads(raw)["build"]
    # an older manager (or one that doesn't say its version) is refused
    assert req(lbase + "/api/shutdown", "POST", {}, {"X-Lynx-Token": "local-token"})[0] == 400
    import lynxlauncher.manager_server as ms
    real = ms.__version__
    ms.__version__ = "0.3.5"
    try:
        assert req(lbase + "/api/shutdown", "POST", {}, {"X-Lynx-Token": "local-token", "X-Lynx-Version": "0.3.4"})[0] == 400
    finally:
        ms.__version__ = real
    assert not stopped.is_set()
    newer = {"X-Lynx-Token": "local-token", "X-Lynx-Version": "99.0.0", "X-Lynx-Build": "x"}
    assert req(lbase + "/api/shutdown", "POST", {}, newer)[0] == 200
    assert stopped.wait(2)
    assert req(lbase + "/api/shutdown", "POST", {})[0] == 401  # needs the token


def test_window_marker_for_the_launcher_button(tmp_path, monkeypatch):
    import time
    from lynxlauncher import manager_app

    monkeypatch.setenv("LYNX_HOME", str(tmp_path / "home"))
    before = time.time()
    assert not manager_app.window_opened_after(before)
    manager_app.mark_window_opened()
    assert manager_app.window_opened_after(before)
    assert not manager_app.window_opened_after(time.time() + 5)
    assert manager_app.manager_log_path().name == "manager.log"


def test_manager_starts_for_real(tmp_path):
    """Run lynx-manager as a real process, the way the launcher's button does."""
    import os
    import subprocess
    import sys
    import time
    from pathlib import Path

    env = dict(os.environ, LYNX_HOME=str(tmp_path / "home"), XDG_CONFIG_HOME=str(tmp_path / "xdg"),
               XDG_DATA_HOME=str(tmp_path / "share"), PYTHONPATH=str(Path(__file__).resolve().parent.parent))
    proc = subprocess.Popen([sys.executable, "-m", "lynxlauncher.manager_app", "--no-window", "--profiles",
                             str(tmp_path / "profiles")], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        line = ""
        deadline = time.time() + 15
        while time.time() < deadline and "running at" not in line:
            line = proc.stdout.readline()
            if not line and proc.poll() is not None:
                break
        assert "running at" in line, (line, proc.poll(), proc.stdout.read() if proc.poll() is not None else "")
        assert (tmp_path / "home" / "logs" / "manager.log").is_file()
    finally:
        proc.terminate()
        proc.wait(5)


def test_only_a_newer_manager_replaces_a_running_one():
    from lynxlauncher.manager_app import should_replace, version_key

    assert version_key("0.3.4") < version_key("0.3.5.dev2+gabc") < version_key("0.3.5") < version_key("0.3.10")
    # a pipx install ahead of the last release replaces the built launcher's manager, not the other way round
    assert should_replace(("0.3.5.dev1+gabc", "a"), ("0.3.4", "b"))
    assert not should_replace(("0.3.4", "b"), ("0.3.5.dev1+gabc", "a"))
    # once that change is released, the release wins
    assert should_replace(("0.3.5", "c"), ("0.3.5.dev1+gabc", "a"))
    # same version, different code (a local rebuild): the newest start wins; same code: leave it
    assert should_replace(("0.3.5", "x"), ("0.3.5", "y")) and not should_replace(("0.3.5", "x"), ("0.3.5", "x"))


def test_build_stamp_keeps_the_fallback():
    import re
    from pathlib import Path

    init = (Path(__file__).resolve().parent.parent / "lynxlauncher" / "__init__.py").read_text()
    stamped = re.sub(r'^__version__ = .*$', '__version__ = "0.3.5"', init, flags=re.M)
    ns: dict = {}
    exec(compile(stamped, "init", "exec"), ns)  # noqa: S102 - our own file
    assert ns["__version__"] == "0.3.5"
