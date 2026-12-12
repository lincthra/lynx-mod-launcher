"""Stable and Test update channels: version order, which address each channel uses, the CI helpers."""

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from lynxlauncher import selfupdate
from lynxlauncher.launcher_app import LauncherCore, update_args

ROOT = Path(__file__).resolve().parent.parent


def test_dev_builds_sort_before_their_release():
    k = selfupdate.version_key
    assert k("0.3.8.dev14+g3ee6ad7") < k("0.3.8.dev15") < k("0.3.8") < k("0.3.9.dev1") < k("0.3.9")
    assert k("0.3.7") < k("0.3.8.dev1")


class Fake:
    def __init__(self, version):
        self.doc = {"version": version, "assets": {"linux": {"url": "x", "sha256": "0" * 64, "size": 1}}}

    def get_bytes(self, url):
        return json.dumps(self.doc).encode()


def test_test_build_updates_to_a_newer_dev_and_to_the_release_but_not_backwards():
    cur = "0.3.8.dev14+g3ee6ad7"
    assert selfupdate.check("http://x/latest.json", cur, Fake("0.3.8.dev15"), "linux")
    assert selfupdate.check("http://x/latest.json", cur, Fake("0.3.8"), "linux")  # the release replaces its dev builds
    assert selfupdate.check("http://x/latest.json", cur, Fake("0.3.8.dev14"), "linux") is None
    assert selfupdate.check("http://x/latest.json", cur, Fake("0.3.7"), "linux") is None


def core(tmp_path, **kw):
    return LauncherCore("http://m/manifest.json", tmp_path, update_url="http://s/latest.json",
                        test_update_url="http://t/latest.json", **kw)


def test_channel_picks_the_address(tmp_path):
    c = core(tmp_path)
    assert c.channel == "stable" and c.update_url == "http://s/latest.json"
    c.settings.update_channel = "test"
    assert c.update_url == "http://t/latest.json"
    assert core(tmp_path / "b", default_channel="test").update_url == "http://t/latest.json"  # a master build starts on test
    c.settings.update_channel = "bogus"
    assert c.channel == "stable"


def test_env_override_wins_for_both_channels(monkeypatch):
    monkeypatch.setenv("LYNX_UPDATE_URL", "http://env/latest.json")
    a = update_args()
    assert a["update_url"] == a["test_update_url"] == "http://env/latest.json"
    assert update_args(disabled=True) == {}


def make_tree(tmp_path):
    t = tmp_path / "tree"
    (t / "lynxlauncher").mkdir(parents=True)
    (t / "scripts").mkdir()
    shutil.copy(ROOT / "lynxlauncher/build_config.py", t / "lynxlauncher")
    shutil.copy(ROOT / "lynxlauncher/__init__.py", t / "lynxlauncher")
    for f in ("set_build_info.py", "make_latest_json.py"):
        shutil.copy(ROOT / "scripts" / f, t / "scripts")
    return t


@pytest.mark.parametrize("version,channel", [("0.3.8", "stable"), ("0.3.8.dev14+g3ee6ad7", "test")])
def test_set_build_info_stamps_version_urls_and_channel(tmp_path, version, channel):
    t = make_tree(tmp_path)
    subprocess.run([sys.executable, str(t / "scripts/set_build_info.py"), version, "me/repo", channel], check=True)
    cfg = (t / "lynxlauncher/build_config.py").read_text()
    assert "me/repo/releases/latest/download/latest.json" in cfg and "me/repo/releases/download/dev/latest.json" in cfg
    assert f'DEFAULT_CHANNEL = {channel!r}' in cfg
    assert f'__version__ = "{version}"' in (t / "lynxlauncher/__init__.py").read_text()


def test_latest_json_is_what_selfupdate_reads(tmp_path):
    t = make_tree(tmp_path)
    rel = tmp_path / "rel"
    rel.mkdir()
    (rel / "LynxModLauncher.exe").write_bytes(b"win")
    (rel / "LynxModLauncher-linux").write_bytes(b"lin")
    subprocess.run([sys.executable, str(t / "scripts/make_latest_json.py"), "0.3.8.dev14+gabc", "me/repo", "dev", str(rel)], check=True)

    class F:
        def get_bytes(self, url):
            return (rel / "latest.json").read_bytes()
    info = selfupdate.check("https://github.com/me/repo/releases/download/dev/latest.json", "0.3.8.dev13", F(), "linux")
    assert info and info.version == "0.3.8.dev14+gabc" and info.size == 3
    assert info.url == "https://github.com/me/repo/releases/download/dev/LynxModLauncher-linux"


def test_workflow_parses_and_keeps_stable_release_separate():
    import yaml

    wf = yaml.safe_load((ROOT / ".github/workflows/build.yml").read_text())
    assert "publish-test" in wf["jobs"] and "release" in wf["jobs"]
    text = (ROOT / ".github/workflows/build.yml").read_text()
    assert "--prerelease --latest=false" in text  # friends' releases/latest must never point at a test build
