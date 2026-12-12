"""The launch splash: what it shows for each launch state, how a dead game is told from log errors,
and that the app keeps itself alive while the splash is up."""

import sys
import time
from pathlib import Path

import pytest

from lynxlauncher import launchwatch, manager_server, splash
from lynxlauncher.manager_server import Job, ManagerApp
from lynxlauncher.profiles import ProfileStore


def job(state="running", message="", detail=None, result=None):
    return Job("j", "launch", "Launching", state=state, message=message, detail=detail or {}, result=result or {})


def test_view_for_each_phase():
    assert splash.view_for(job(detail={"phase": "pending"}, message="Starting Steam…")).status == "Starting Steam…"
    assert splash.view_for(job(detail={"phase": "starting"})).status.startswith("Valheim is starting")
    v = splash.view_for(job(detail={"phase": "loading", "loaded": 10, "total": 40, "last_mod": "Jotunn"}))
    assert v.status == "Loading mods… 10 of 40" and v.detail == "Jotunn" and v.fraction == 0.25 and not v.failed
    assert splash.view_for(job(detail={"phase": "loading", "loaded": 3})).fraction is None
    slow = splash.view_for(job(detail={"phase": "waiting", "elapsed": 90}))
    assert "Steam" in slow.detail


def test_ready_closes_and_log_errors_do_not_matter():
    v = splash.view_for(job("done", "61 mods loaded. Valheim is opening!", {"phase": "ready", "errors": 7},
                            {"loaded": 61, "errors": 7}))
    assert v.done and not v.failed and v.fraction == 1.0


@pytest.mark.parametrize("result,words", [
    ({"failed": "crashed"}, "closed"),
    ({"failed": "no-start"}, "Steam"),
    ({"gave_up": True}, "game log"),
])
def test_dead_or_missing_game_stays_up(result, words):
    v = splash.view_for(job("done", "Valheim closed before the mods finished loading.", {}, result))
    assert v.failed and not v.done and words in (v.status + v.detail)


def test_a_failed_launch_stays_up_with_the_reason():
    v = splash.view_for(job("error", "Steam isn't installed"))
    assert v.failed and v.detail == "Steam isn't installed"


def _proc(tmp_path, names):
    root = tmp_path / "proc"
    for i, n in enumerate(names, 100):
        (root / str(i)).mkdir(parents=True)
        (root / str(i) / "comm").write_text(n + "\n")
    (root / "self").mkdir(exist_ok=True)
    return root


@pytest.mark.skipif(sys.platform.startswith("win"), reason="reads /proc")
def test_game_running_sees_native_and_proton_but_not_the_server(tmp_path):
    assert launchwatch.game_running(_proc(tmp_path / "a", ["bash", "valheim.x86_64"]))
    assert launchwatch.game_running(_proc(tmp_path / "b", ["valheim.exe"]))
    assert not launchwatch.game_running(_proc(tmp_path / "c", ["bash", "valheim_server."]))
    assert not launchwatch.game_running(_proc(tmp_path / "d", ["steam"]))
    assert not launchwatch.game_running(tmp_path / "missing")


def _app(tmp_path, running, log_text=None, watch=6, **kw):
    def fake_launch(path, status):
        if log_text is not None:
            (path / "BepInEx" / "LogOutput.log").write_text(log_text)
        return []
    app = ManagerApp(ProfileStore(tmp_path / "profiles"), token="t", launch=fake_launch, open_folder_fn=lambda p: None,
                     watch_seconds=watch, poll_seconds=0.02, game_running_fn=running, **kw)
    prof = app.store.create("P")
    (prof.path / "BepInEx" / "core").mkdir(parents=True)
    (prof.path / "BepInEx" / "core" / "BepInEx.Preloader.dll").write_bytes(b"x")
    return app


def _wait(app, jid, timeout=15):
    end = time.time() + timeout
    while time.time() < end:
        j = app.jobs.get(jid)
        if j.state != "running":
            return j
        time.sleep(0.05)
    raise AssertionError("launch never finished")


def test_game_that_dies_before_the_mods_load_is_a_failed_launch(tmp_path, monkeypatch):
    monkeypatch.setattr(manager_server, "GAME_CHECK_SECONDS", 0.05)
    calls = iter([True, True, False, False, False] + [False] * 50)
    log = "[Info   :   BepInEx] 40 plugins to load\n[Info   :   BepInEx] Loading [A 1.0.0]\n"
    app = _app(tmp_path, lambda: next(calls), log)
    j = _wait(app, app.launch("P")["job"])
    assert j.state == "done" and j.result["failed"] == "crashed"
    assert "closed before the mods finished" in j.message


def test_log_errors_alone_do_not_fail_the_launch(tmp_path, monkeypatch):
    monkeypatch.setattr(manager_server, "GAME_CHECK_SECONDS", 0.05)
    log = ("[Error  :  SomeMod] it broke\n[Info   :   BepInEx] 1 plugins to load\n[Info   :   BepInEx] Loading [A 1.0.0]\n"
           "[Message:   BepInEx] Chainloader startup complete (1 loaded, 0 skipped, 0 failed)\n")
    app = _app(tmp_path, lambda: True, log)
    j = _wait(app, app.launch("P")["job"])
    assert "failed" not in j.result and j.result["errors"] == 1


def test_game_that_never_opens_is_reported(tmp_path, monkeypatch):
    monkeypatch.setattr(manager_server, "GAME_CHECK_SECONDS", 0.05)
    monkeypatch.setattr(manager_server, "NO_START_SECONDS", 0.3)
    app = _app(tmp_path, lambda: False, None)
    j = _wait(app, app.launch("P")["job"])
    assert j.result["failed"] == "no-start" and "didn't open" in j.message


def test_splash_is_shown_before_the_game_starts_and_flagged_on_the_job(tmp_path):
    order = []
    log = ("[Info   :   BepInEx] 1 plugins to load\n[Info   :   BepInEx] Loading [A 1.0.0]\n"
           "[Message:   BepInEx] Chainloader startup complete (1 loaded, 0 skipped, 0 failed)\n")
    app = _app(tmp_path, lambda: True, log)
    app.splash_fn = lambda j, log_dir: order.append(("splash", log_dir.name)) or True
    inner = app.launch_fn

    def launch(path, status):
        order.append("launch")
        return inner(path, status)
    app.launch_fn = launch
    j = _wait(app, app.launch("P")["job"])
    assert order == [("splash", "BepInEx"), "launch"]
    assert j.result["splash"] is True


def test_no_splash_when_it_cannot_open(tmp_path):
    app = _app(tmp_path, lambda: True, "[Message:   BepInEx] Chainloader startup complete (0 loaded, 0 skipped, 0 failed)\n")
    app.splash_fn = lambda j, d: False
    assert _wait(app, app.launch("P")["job"]).result["splash"] is False


def test_a_splash_that_blows_up_does_not_stop_the_launch(tmp_path):
    app = _app(tmp_path, lambda: True, "[Message:   BepInEx] Chainloader startup complete (0 loaded, 0 skipped, 0 failed)\n")

    def boom(j, d):
        raise RuntimeError("no display")
    app.splash_fn = boom
    j = _wait(app, app.launch("P")["job"])
    assert j.state == "done" and j.result["splash"] is False


def test_show_returns_false_without_a_display(monkeypatch):
    class NoTk(splash.Splash):
        def _run(self):
            self._ok = False
            self._ready.set()
    monkeypatch.setattr(splash, "Splash", NoTk)
    assert splash.show(job()) is False
    assert not splash.is_active()


def test_selftest_runs_the_real_window_when_there_is_a_display():
    tk = pytest.importorskip("tkinter")
    try:
        r = tk.Tk()
        r.destroy()
    except tk.TclError:
        pytest.skip("no display")
    assert splash.selftest() == 0


XRANDR = """Screen 0: minimum 16 x 16, current 6300 x 3348, maximum 32767 x 32767
HDMI-A-1 connected 1920x1080+242+0 (normal left inverted right x axis y axis) 476mm x 268mm
   1920x1080     60.00*+
DP-2 connected 1134x2016+0+1080 left (normal left inverted right x axis y axis) 476mm x 268mm
DP-4 disconnected (normal left inverted right x axis y axis)
HDMI-A-3 connected primary 4032x2268+1134+1080 (normal left inverted right x axis y axis) 800mm x 450mm
"""


def test_monitors_are_parsed_and_the_one_under_the_mouse_is_picked():
    mons = splash.parse_monitors(XRANDR)
    assert len(mons) == 3 and [m[4] for m in mons] == [False, False, True]
    assert splash.pick_monitor(mons, (500, 500)) == (242, 0, 1920, 1080, False)  # inside the first monitor
    assert splash.pick_monitor(mons, (300, 100)) == (242, 0, 1920, 1080, False)
    assert splash.pick_monitor(mons, (9000, 9000)) == (1134, 1080, 4032, 2268, True)  # off every monitor: the primary
    assert splash.pick_monitor(mons, None)[4] is True
    assert splash.pick_monitor([], (1, 1)) is None
