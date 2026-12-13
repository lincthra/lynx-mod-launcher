"""The launcher half of the single app: /api/launcher/* (sync, launch, settings, update, help)."""

import json
import time
from pathlib import Path

import pytest

from lynxlauncher import selfupdate
from lynxlauncher.launcher_app import LauncherCore
from lynxlauncher.manager_server import ManagerApp, ManagerHTTPServer
from lynxlauncher.profiles import ProfileStore
from lynxlauncher.serverstatus import Status, Target

from .conftest import write
from .test_manager import call, wait_job


@pytest.fixture
def env(tmp_path, monkeypatch, server, do_publish):
    monkeypatch.setenv("LYNX_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    do_publish()
    core = LauncherCore(server, data_dir=tmp_path / "data")
    game = tmp_path / "game"
    write(game, "valheim.x86_64", b"x")
    core.set_game_dir(game)
    app = ManagerApp(ProfileStore(tmp_path / "profiles"), token="secret-token", core=core, launch=lambda p, s: [],
                     open_folder_fn=lambda p: None, get_bytes=lambda u: b"", download=lambda u, d: None,
                     watch_seconds=3, poll_seconds=0.05)
    app.server_poll_seconds = 0.05
    srv = ManagerHTTPServer(app)
    srv.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}", app, core
    srv.shutdown()


def get(base, path):
    code, raw = call(base, "GET", path)
    return code, json.loads(raw)


def post(base, path, body=None):
    code, raw = call(base, "POST", path, body or {})
    return code, json.loads(raw)


def test_state_defaults(env):
    base, app, core = env
    code, st = get(base, "/api/launcher/state")
    assert code == 200 and st["start_view"] == "simple" and st["game_found"] and not st["can_launch"]
    assert st["auto_update"] is True and st["server"] == {"known": False} and st["update"]["state"] == "idle"
    assert st["can_self_update"] is False  # not a frozen exe with an update address


def test_sync_job_reports_progress_and_enables_launch(env):
    base, app, core = env
    code, r = post(base, "/api/launcher/sync")
    job = wait_job(base, r["job"])
    assert job["state"] == "done" and job["result"]["ok"] and job["result"]["can_launch"], job
    assert job["detail"]["phase"] in ("apply", "download", "scan", "manifest")
    assert (core.profile_dir / "BepInEx/plugins/ModB.dll").is_file()
    assert get(base, "/api/launcher/state")[1]["can_launch"] is True


def test_sync_error_is_a_result_not_a_crash(tmp_path, env):
    base, app, core = env
    core.manifest_url = "http://127.0.0.1:9/manifest.json"
    job = wait_job(base, post(base, "/api/launcher/sync")[1]["job"])
    assert job["state"] == "done" and job["result"]["ok"] is False and job["result"]["headline"]


def test_launch_needs_game_and_mods(env, tmp_path, monkeypatch):
    from lynxlauncher import steam

    base, app, core = env
    monkeypatch.setattr(steam, "find_valheim", lambda *a, **k: None)
    code, r = post(base, "/api/launcher/launch")
    assert code == 400 and "nothing to launch" in r["error"]
    core.settings.game_dir = ""
    core._game_override = None
    assert "Valheim" in post(base, "/api/launcher/launch")[1]["error"]


def test_launch_follows_the_log_remembers_the_count_and_leaves_no_profile_json(env):
    base, app, core = env
    wait_job(base, post(base, "/api/launcher/sync")[1]["job"])
    started = []

    def fake_start(status):
        status("Starting Steam…")
        log = core.profile_dir / "BepInEx" / "LogOutput.log"
        log.write_text("[Message:   BepInEx] BepInEx 5.4.23\n[Info   :   BepInEx] 2 plugins to load\n"
                       "[Info   :   BepInEx] Loading [Jotunn 2.30.2]\n[Info   :   BepInEx] Loading [Kvist 1.0.0]\n"
                       "[Message:   BepInEx] Chainloader startup complete (2 loaded, 0 skipped, 0 failed)\n")
        started.append(1)
        return ["a note"]
    app.launcher._start_game = fake_start
    job = wait_job(base, post(base, "/api/launcher/launch")[1]["job"])
    assert job["state"] == "done" and started and job["result"]["loaded"] == 2 and job["result"]["warnings"] == ["a note"]
    assert core.settings.last_mod_count == "2"
    assert not (core.profile_dir / "profile.json").exists()  # sync would treat it as a stray file


def test_launch_waits_for_the_server_then_starts(env):
    base, app, core = env
    wait_job(base, post(base, "/api/launcher/sync")[1]["job"])
    state = {"online": False}
    app.server_target_fn = lambda path: Target("127.0.0.1", 2457, "pridelands")
    app.server_probe_fn = lambda t: Status(state["online"])
    started = []
    app.launcher._start_game = lambda status: (started.append(1), [])[1]
    (core.profile_dir / "BepInEx" / "LogOutput.log").write_text(
        "[Message:   BepInEx] Chainloader startup complete (1 loaded, 0 skipped, 0 failed)\n")
    assert post(base, "/api/launcher/launch-check")[1] == {"known": True, "online": False, "name": "pridelands"}
    jid = post(base, "/api/launcher/launch", {"wait": True})[1]["job"]
    time.sleep(0.3)
    job = get(base, f"/api/jobs/{jid}")[1]
    assert job["detail"]["phase"] == "server" and not started
    state["online"] = True
    assert wait_job(base, jid)["state"] == "done" and started


def test_server_status_is_cached(env):
    base, app, core = env
    n = {"probes": 0}
    app.server_target_fn = lambda path: Target("127.0.0.1", 2457, "pride")
    def probe(t):
        n["probes"] += 1
        return Status(True, 3, 10, "Pridelands")
    app.server_probe_fn = probe
    a = get(base, "/api/launcher/state")[1]["server"]
    b = get(base, "/api/launcher/state")[1]["server"]
    assert a == b and a["online"] and a["players"] == 3 and a["text"] == "Pridelands: online, 3/10 players" and n["probes"] == 1


def test_game_folder_is_validated(env, tmp_path):
    base, app, core = env
    assert post(base, "/api/launcher/game-dir", {"path": str(tmp_path / "nope")})[0] == 400
    good = tmp_path / "valheim2"
    write(good, "valheim.exe", b"x")
    code, st = post(base, "/api/launcher/game-dir", {"path": f'"{good}"'})
    assert code == 200 and st["game_dir"] == str(good)
    assert core.settings.game_dir == str(good)


def test_settings_round_trip_and_validation(env):
    base, app, core = env
    code, st = post(base, "/api/launcher/settings", {"start_view": "advanced", "launch_mode": "steam", "auto_update": False})
    assert code == 200 and st["start_view"] == "advanced" and st["launch_mode"] == "steam" and st["auto_update"] is False
    assert LauncherCore("x", data_dir=core.data_dir).settings.start_view == "advanced"  # persisted
    assert post(base, "/api/launcher/settings", {"start_view": "cool"})[0] == 400
    assert post(base, "/api/launcher/settings", {"launch_mode": "rm"})[0] == 400


def test_self_update_installs_when_idle_and_relaunches(env, monkeypatch):
    base, app, core = env
    monkeypatch.setattr(selfupdate, "is_frozen", lambda: True)
    core.stable_update_url = "http://example.invalid/latest.json"
    info = selfupdate.UpdateInfo("9.9.9", "http://x/exe", "0" * 64, 1)
    monkeypatch.setattr(core, "check_self_update", lambda: info)
    seen = {}
    monkeypatch.setattr(core, "apply_self_update", lambda i, progress=None: (progress(1, 2), Path("/new/exe"))[1])
    app.launcher.relaunch_fn = lambda exe: seen.setdefault("exe", exe)
    assert app.launcher.start_update_check() is True
    for _ in range(100):
        if "exe" in seen:
            break
        time.sleep(0.05)
    assert seen["exe"] == Path("/new/exe") and app.launcher.update["state"] == "ready"
    assert app.launcher.update["version"] == "9.9.9"


def test_self_update_waits_while_something_runs_and_reports_failure(env, monkeypatch):
    base, app, core = env
    monkeypatch.setattr(selfupdate, "is_frozen", lambda: True)
    core.stable_update_url = "http://example.invalid/latest.json"
    info = selfupdate.UpdateInfo("9.9.9", "http://x/exe", "0" * 64, 1)
    monkeypatch.setattr(core, "check_self_update", lambda: info)
    release = {"go": False}
    app.jobs.start("sync", "busy", lambda job: (time.sleep(0.4), {})[1])
    app.launcher.start_update_check()
    time.sleep(0.2)
    assert app.launcher.update["state"] == "available"  # a sync is running: not now
    time.sleep(0.4)
    def boom(i, progress=None):
        raise OSError("disk full")
    monkeypatch.setattr(core, "apply_self_update", boom)
    assert app.launcher.apply_update() is False
    assert app.launcher.update["state"] == "failed" and "disk full" in app.launcher.update["error"]


def test_not_frozen_means_no_self_update(env):
    base, app, core = env
    assert post(base, "/api/launcher/self-update", {"action": "check"})[0] == 400


def test_diagnostics_and_logs(env, tmp_path):
    base, app, core = env
    opened = []
    app.open_folder_fn = opened.append
    app.launcher.diagnostics_fn = lambda c, log, line: tmp_path / "Lynx-diagnostics.zip"
    job = wait_job(base, post(base, "/api/launcher/diagnostics")[1]["job"])
    assert job["state"] == "done" and job["result"]["name"] == "Lynx-diagnostics.zip" and opened == [tmp_path]
    assert post(base, "/api/launcher/open-logs")[0] == 200 and opened[-1] == core.data_dir / "logs"


# -- the one entry point -------------------------------------------------------------------------------

def test_lynx_manager_flag_is_the_same_app(tmp_path, monkeypatch):
    """`--lynx-manager` (the old second program) is just the app; flags after it still parse."""
    from lynxlauncher import launcher_app, manager_app

    seen = {}
    monkeypatch.setenv("LYNX_HOME", "restored-by-monkeypatch")
    monkeypatch.setattr(manager_app, "run_app", lambda core, args: (seen.update(args=args, core=core), 0)[1])
    assert launcher_app.main(["--lynx-manager", "--no-window", "--view", "advanced", "--data-dir", str(tmp_path / "d"),
                              "--manifest-url", "http://x/m.json"]) == 0
    assert seen["args"].no_window and seen["args"].view == "advanced" and seen["core"].manifest_url == "http://x/m.json"
    import os
    assert os.environ["LYNX_HOME"] == str(tmp_path / "d")  # the data folder carries profiles, state and logs too
    assert launcher_app.main([ "--no-window", "--data-dir", str(tmp_path / "d")]) == 0
    assert manager_app.main(["--no-window", "--data-dir", str(tmp_path / "d")]) == 0  # lynx-manager the script


def test_self_update_restarts_in_place_on_linux(tmp_path, monkeypatch):
    calls = {}
    monkeypatch.setattr(selfupdate.os, "execve", lambda path, argv, env: calls.update(path=path, argv=argv, env=env))
    monkeypatch.setattr(selfupdate.os, "chdir", lambda p: calls.update(cwd=p))
    selfupdate.exec_new(tmp_path / "Lynx", ["--resume"])
    assert calls["path"] == str(tmp_path / "Lynx") and calls["argv"] == [str(tmp_path / "Lynx"), "--resume"]
    assert calls["env"]["PYINSTALLER_RESET_ENVIRONMENT"] == "1" and calls["cwd"] == tmp_path


def test_resume_reads_port_and_token_from_the_state_file(tmp_path, monkeypatch):
    from lynxlauncher import manager_app

    monkeypatch.setenv("LYNX_HOME", str(tmp_path / "home"))
    assert manager_app._resume_info() is None
    manager_app.write_state("http://127.0.0.1:41234/?t=tok", "tok")
    assert manager_app._resume_info() == (41234, "tok")


def test_app_quits_when_the_page_is_gone_but_not_while_working(env, monkeypatch):
    from lynxlauncher import manager_app

    base, app, core = env
    monkeypatch.setattr(manager_app, "IDLE_SECONDS", 0.3)
    real_sleep = time.sleep
    monkeypatch.setattr(manager_app.time, "sleep", lambda s: real_sleep(0.05))
    app.jobs.start("sync", "busy", lambda job: (real_sleep(0.6), {})[1])
    t0 = time.monotonic()
    manager_app._wait_idle(app)
    assert time.monotonic() - t0 >= 0.6  # stayed up while the job ran, left soon after it ended


def test_menu_entry_is_one_launcher_entry_and_the_old_manager_entry_goes(tmp_path, monkeypatch):
    import sys

    from lynxlauncher import manager_app

    if not sys.platform.startswith("linux"):
        pytest.skip("Linux menu entries only")
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.setenv("XDG_SESSION_TYPE", "x11")
    apps = tmp_path / "applications"
    apps.mkdir()
    (apps / "lynx-mod-manager.desktop").write_text("[Desktop Entry]\nName=Lynx Mod Manager\nExec=/x --lynx-manager\n")
    manager_app.install_desktop_entry()
    entry = (apps / "lynx-mod-launcher.desktop").read_text()
    assert "Name=Lynx Mod Launcher" in entry and "--lynx-manager" not in entry and "StartupWMClass=lynx-mod-launcher" in entry
    assert not (apps / "lynx-mod-manager.desktop").exists()
    # a development copy leaves an existing entry alone
    (apps / "lynx-mod-launcher.desktop").write_text("[Desktop Entry]\nName=Mine\n")
    manager_app.install_desktop_entry()
    assert "Name=Mine" in (apps / "lynx-mod-launcher.desktop").read_text()


def test_window_is_slim_for_the_launcher_and_big_for_the_manager():
    from lynxlauncher import manager_app

    assert manager_app.window_size("simple") == manager_app.SIMPLE_SIZE and manager_app.SIMPLE_SIZE[0] < 700
    assert manager_app.window_size("advanced") == (1180, 780)
    assert manager_app.window_size("") == manager_app.SIMPLE_SIZE  # unknown = the launcher, like the default view


def _own_profile(app, name="Mine"):
    prof = app.store.create(name)
    write(prof.path, "BepInEx/core/BepInEx.Preloader.dll", b"x")
    return prof


def test_default_profile_is_validated_listed_and_falls_back_when_gone(env):
    base, app, core = env
    _own_profile(app)
    st = get(base, "/api/launcher/state")[1]
    assert st["profiles"] == ["Mine"] and st["simple_target"] == "pack:default" and not st["target_missing"]
    assert st["packs"][0]["id"] == "default"
    assert post(base, "/api/launcher/settings", {"simple_target": "profile:Nope"})[0] == 400
    st = post(base, "/api/launcher/settings", {"simple_target": "profile:Mine"})[1]
    assert st["simple_target"] == "profile:Mine" and st["can_launch"] is True  # the profile's own BepInEx, no sync needed
    app.store.delete("Mine")
    st = get(base, "/api/launcher/state")[1]
    assert st["simple_target"] == "pack:default" and st["target_missing"] is True
    assert post(base, "/api/launcher/settings", {"simple_target": "pack:default"})[1]["target_missing"] is False
    assert post(base, "/api/launcher/settings", {"simple_target": "pack:nope"})[0] == 400


def test_simple_view_with_a_default_profile_skips_the_download_and_launches_that_profile(env):
    base, app, core = env
    _own_profile(app)
    post(base, "/api/launcher/settings", {"simple_target": "profile:Mine"})
    job = wait_job(base, post(base, "/api/launcher/sync")[1]["job"])
    assert job["result"]["headline"] == "Mine" and job["result"]["can_launch"] and "isn't updated" in job["result"]["detail"]
    assert not (core.profile_dir / "BepInEx/plugins/ModB.dll").exists()  # the published pack was not fetched
    launched = []
    app.launch_fn = lambda path, status: (launched.append(path), [])[1]
    (app.store.root / "Mine" / "BepInEx").mkdir(exist_ok=True)
    (app.store.root / "Mine" / "BepInEx" / "LogOutput.log").write_text(
        "[Message:   BepInEx] Chainloader startup complete (1 loaded, 0 skipped, 0 failed)\n")
    job = wait_job(base, post(base, "/api/launcher/launch")[1]["job"])
    assert job["state"] == "done" and launched == [app.store.root / "Mine"]


def test_server_status_follows_the_default_profile(env):
    base, app, core = env
    prof = _own_profile(app)
    seen = []
    app.server_target_fn = lambda path: (seen.append(path), Target("127.0.0.1", 2457, "x"))[1]
    app.server_probe_fn = lambda t: Status(True, 1, 10, "X")
    post(base, "/api/launcher/settings", {"simple_target": "profile:Mine"})
    get(base, "/api/launcher/state")
    assert seen and seen[-1] == prof.path  # asked about the profile, not the published pack


def test_update_channel_setting_and_state(env):
    base, app, core = env
    st = get(base, "/api/launcher/state")[1]
    assert st["update_channel"] == "stable" and st["update_channel_available"] is False  # no test address baked into this build
    core.test_update_url = "http://t/latest.json"
    assert post(base, "/api/launcher/settings", {"update_channel": "test"})[1]["update_channel"] == "test"
    assert core.settings.update_channel == "test"
    assert post(base, "/api/launcher/settings", {"update_channel": "nightly"})[0] == 400


def test_window_placement_memory_is_dropped_so_the_requested_size_wins(tmp_path):
    from lynxlauncher import manager_app

    prefs = tmp_path / "Default" / "Preferences"
    prefs.parent.mkdir()
    prefs.write_text(json.dumps({"browser": {"app_window_placement": {"x": 1}, "other": 2}, "keep": True}))
    manager_app.forget_window_placement(tmp_path)
    assert json.loads(prefs.read_text()) == {"browser": {"other": 2}, "keep": True}
    manager_app.forget_window_placement(tmp_path / "missing")  # no profile yet: nothing to do


def test_gear_opens_a_settings_window_or_says_it_could_not(env):
    base, app, core = env
    asked = []
    app.open_window_fn = lambda view: (asked.append(view), True)[1]
    assert post(base, "/api/launcher/open-settings")[1] == {"opened": True} and asked == ["settings"]
    app.open_window_fn = lambda view: False  # no Chromium-family browser: the page shows the settings inline instead
    assert post(base, "/api/launcher/open-settings")[1] == {"opened": False}


def test_settings_window_link_keeps_its_flags_through_the_token_redirect(env):
    import urllib.request

    base, app, core = env

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):
            return None
    opener = urllib.request.build_opener(NoRedirect)
    try:
        opener.open(f"{base}/?t=secret-token&view=settings&win=1")
    except urllib.error.HTTPError as e:
        assert e.code == 303 and e.headers["Location"] == "/?view=settings&win=1"


def test_wayland_taskbar_icon_matches_the_id_the_browser_gives_the_window(tmp_path, monkeypatch):
    from lynxlauncher import manager_app

    assert manager_app.wayland_app_id("/usr/bin/vivaldi-stable") == "vivaldi-127.0.0.1__-Default"  # seen on a real window
    assert manager_app.wayland_app_id("/usr/bin/chromium") == "chromium-127.0.0.1__-Default"
    assert manager_app.wayland_app_id("/usr/bin/google-chrome-stable") == "chrome-127.0.0.1__-Default"
    assert manager_app.wayland_app_id(None) == manager_app.APP_ID
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-1")
    monkeypatch.setattr(manager_app, "find_chromium", lambda: "/usr/bin/vivaldi-stable")
    assert manager_app.window_class() == "vivaldi-127.0.0.1__-Default"
    monkeypatch.delenv("WAYLAND_DISPLAY")
    monkeypatch.setenv("XDG_SESSION_TYPE", "x11")
    assert manager_app.window_class() == manager_app.APP_ID  # X11 honours --class


def test_close_on_launch_setting_and_exit_endpoint(env):
    base, app, core = env
    assert get(base, "/api/launcher/state")[1]["close_on_launch"] is True  # on by default
    assert post(base, "/api/launcher/settings", {"close_on_launch": False})[1]["close_on_launch"] is False
    assert core.settings.close_on_launch == "no"
    quits = []
    app.quit_fn = lambda: quits.append(1)
    assert post(base, "/api/launcher/exit")[1] == {"ok": True} and quits == [1]


def test_launch_and_check_can_name_a_profile(env):
    """Advanced view: the same launcher routes, told which manager profile to launch."""
    base, app, core = env
    prof = app.store.create("Mine")
    (prof.path / "BepInEx" / "core").mkdir(parents=True)
    (prof.path / "BepInEx" / "core" / "BepInEx.Preloader.dll").write_bytes(b"x")
    (prof.path / "BepInEx" / "LogOutput.log").write_text(
        "[Message:   BepInEx] Chainloader startup complete (1 loaded, 0 skipped, 0 failed)\n")
    app.server_target_fn = lambda path: Target("127.0.0.1", 2457, "pridelands")
    app.server_probe_fn = lambda t: Status(False)
    assert post(base, "/api/launcher/launch-check", {"profile": "Mine"})[1] == {"known": True, "online": False, "name": "pridelands"}
    launched = []
    app.launch_fn = lambda path, status: (launched.append(path), [])[1]
    job = wait_job(base, post(base, "/api/launcher/launch", {"profile": "Mine"})[1]["job"])
    assert job["state"] == "done" and launched == [prof.path]
    code, r = post(base, "/api/launcher/launch", {"profile": "Nope"})
    assert code == 400
