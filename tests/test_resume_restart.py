"""A real process updates itself and restarts into the new program with the same port and token,
so the window that is open reconnects by itself."""

import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

HARNESS = '''
import os, sys
from pathlib import Path
sys.path.insert(0, {root!r})
from lynxlauncher import launcher_app, selfupdate
from lynxlauncher.launcher_app import LauncherCore
new = Path(os.environ["NEW_APP"])
new.write_text('#!/bin/sh\\ncd {root}\\nexec {py} -m lynxlauncher.launcher_app "$@"\\n')
new.chmod(0o755)
LauncherCore.self_update_enabled = lambda self: True
LauncherCore.check_self_update = lambda self: selfupdate.UpdateInfo("9.9.9", "x", "0" * 64, 1)
LauncherCore.apply_self_update = lambda self, info, progress=None: (progress(1, 1), new)[1]
sys.exit(launcher_app.main(sys.argv[1:]))
'''


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="exec-style restart is the Linux path")
def test_update_restarts_in_place_with_same_port_and_token(tmp_path):
    harness = tmp_path / "harness.py"
    harness.write_text(HARNESS.format(root=str(ROOT), py=sys.executable))
    data = tmp_path / "data"
    port = 38600 + os.getpid() % 300
    env = dict(os.environ, NEW_APP=str(tmp_path / "newapp.sh"), XDG_CONFIG_HOME=str(tmp_path / "xdg"),
               XDG_DATA_HOME=str(tmp_path / "share"))
    proc = subprocess.Popen([sys.executable, str(harness), "--no-window", "--data-dir", str(data), "--port", str(port)],
                            env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        state = {}
        for _ in range(100):
            try:
                state = json.loads((data / "manager.json").read_text())
                break
            except (OSError, ValueError):
                time.sleep(0.1)
        token = state["token"]
        # wait for the restart: the process becomes `... --resume` (same pid)
        cmdline = ""
        for _ in range(150):
            try:
                cmdline = Path(f"/proc/{proc.pid}/cmdline").read_text()
            except OSError:
                cmdline = ""
            if "--resume" in cmdline:
                break
            time.sleep(0.1)
        assert "--resume" in cmdline and "launcher_app" in cmdline, cmdline
        reply = None
        for _ in range(100):
            try:
                req = urllib.request.Request(f"http://127.0.0.1:{port}/api/ping", headers={"X-Lynx-Token": token})
                reply = json.loads(urllib.request.urlopen(req, timeout=2).read())
                break
            except OSError:
                time.sleep(0.1)
        assert reply and reply["ok"], "the restarted app didn't answer with the old token"
        assert json.loads((data / "manager.json").read_text())["token"] == token
    finally:
        proc.terminate()
        proc.wait(10)
