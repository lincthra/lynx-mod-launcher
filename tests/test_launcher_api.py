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
    core.update_url = "http://example.invalid/latest.json"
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
    core.update_url = "http://example.invalid/latest.json"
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
