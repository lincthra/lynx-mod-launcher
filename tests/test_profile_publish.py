"""Stage 1: each manager profile keeps its own publish settings; secrets stay out of profile.json."""

import json
import os
import stat
import sys

import pytest

from lynxlauncher import publisher, secrets
from lynxlauncher.manager_server import ManagerApp, ManagerHTTPServer
from lynxlauncher.profiles import ProfileStore
from lynxlauncher.publisher import PublishError, clean_settings, config_from_data, load_config, publish

from .conftest import write
from .test_manager import call, wait_job

TOML = ('profile = "Gale1"\ndest = "{dest}"\nname = "Pack"\nkeep = ["a.cfg"]\nexclude = ["x/"]\n'
        '[server]\nenabled = true\ndest = "root@10.0.0.9:/srv/vol1"\nrsync_args = ["--chown=1:2"]\n'
        '[server.restart]\npanel = "https://p.example.com"\nserver_id = "abc123"\n'
        '[launcher]\nstatus_query = "10.0.0.9:2457"\nserver_name = "Test"\n')


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("LYNX_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("LYNX_PELICAN_KEY", raising=False)


def test_clean_settings_keeps_known_keys_and_drops_empties():
    out = clean_settings({"dest": "github:a/b", "profile": "Gale1", "source": "/x", "name": "", "keep": [],
                          "server": {"enabled": False, "dest": "", "restart": {"panel": "", "server_id": ""}}})
    assert out == {"dest": "github:a/b", "server": {"enabled": False}}
    with pytest.raises(PublishError, match="dest"):
        clean_settings({"name": "x"})
    with pytest.raises(PublishError):
        clean_settings({"dest": "x", "keep": "not a list"})


def test_profile_settings_build_the_same_config_as_publish_toml(tmp_path):
    toml = tmp_path / "publish.toml"
    toml.write_text(TOML.format(dest=(tmp_path / "web").as_posix()))
    from_file = load_config(toml)
    stored = publisher.settings_from_toml(toml)
    assert "profile" not in stored and "source" not in stored
    from_profile = config_from_data(stored, from_file.source, "Gale1")
    assert from_profile == from_file


def test_id_is_stable_across_rename_and_clone_gets_its_own_without_publish(tmp_path):
    store = ProfileStore(tmp_path / "profiles")
    p = store.create("A")
    pid = p.id
    write(p.path, "BepInEx/plugins/M.dll", b"x")
    p.data["publish"] = {"dest": "/somewhere"}
    p.save()
    assert store.rename("A", "B").id == pid
    c = store.clone("B", "C")
    assert c.id != pid and c.publish is None and "id" in json.loads((c.path / "profile.json").read_text())
    assert store.get("B").publish == {"dest": "/somewhere"}
    assert store.get("B").summary()["publishes"] and not c.summary()["publishes"]


def test_two_profiles_cannot_share_a_destination(tmp_path):
    store = ProfileStore(tmp_path / "profiles")
    a, b = store.create("A"), store.create("B")
    a.data["publish"] = {"dest": "github:me/pack", "server": {"dest": "root@h:/srv/v1"}}
    a.save()
    assert store.publish_conflict(b, {"dest": "GITHUB:me/pack/"}).startswith("A already uses that storage")
    assert "game server" in store.publish_conflict(b, {"dest": "/other", "server": {"dest": "root@h:/srv/v1/"}})
    assert store.publish_conflict(b, {"dest": "/other"}) is None
    assert store.publish_conflict(a, a.publish) is None  # itself doesn't count
    with pytest.raises(PublishError, match="already uses"):
        b.data["publish"] = {"dest": "github:me/pack"}
        b.save()
        publisher.config_from_manager_profile("B", store)


def test_secrets_are_private_and_never_land_in_profile_json(tmp_path):
    store = ProfileStore(tmp_path / "profiles")
    p = store.create("A")
    secrets.put(p.id, "pelican_key", "ptlc_SECRET")
    path = secrets.secrets_dir() / f"{p.id}.json"
    if os.name != "nt":  # Windows has no unix file modes
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert secrets.get(p.id, "pelican_key") == "ptlc_SECRET" and secrets.get("nope", "pelican_key") == ""
    assert "ptlc_SECRET" not in (p.path / "profile.json").read_text()
    secrets.put(p.id, "pelican_key", "")
    assert not secrets.has(p.id, "pelican_key")
    with pytest.raises(ValueError):
        secrets.put("../evil", "k", "v")


def test_restart_key_order_env_then_profile_then_shared_file(tmp_path, monkeypatch):
    from lynxlauncher.restarter import RestartConfig, RestartError

    store = ProfileStore(tmp_path / "profiles")
    p = store.create("A")
    cfg = RestartConfig("https://p", "id", "h", secret_id=p.id)
    with pytest.raises(RestartError, match="no Pelican API key"):
        cfg.api_key()
    shared = tmp_path / "xdg/lynx-mod-launcher/pelican.key"
    shared.parent.mkdir(parents=True)
    shared.write_text("shared-key\n")
    assert cfg.api_key() == "shared-key"
    secrets.put(p.id, "pelican_key", "profile-key")
    assert cfg.api_key() == "profile-key"
    monkeypatch.setenv("LYNX_PELICAN_KEY", "env-key")
    assert cfg.api_key() == "env-key"


def test_publishing_a_manager_profile_matches_publish_toml_output(tmp_path, gale_profile, web_root):
    store = ProfileStore(tmp_path / "profiles")
    p = store.create("A")
    for rel in ("BepInEx/plugins/ModB.dll", "BepInEx/config/shared.cfg", "doorstop_config.ini"):
        write(p.path, rel, (gale_profile / rel).read_bytes())
    p.data["publish"] = {"dest": str(web_root), "name": "A pack"}
    p.save()
    cfg = publisher.config_from_manager_profile("A", store)
    assert cfg.source == p.path and cfg.name == "A pack"
    m = publish(cfg, out=lambda msg: None)
    paths = {e.path for e in m.files}
    assert "BepInEx/plugins/ModB.dll" in paths and "profile.json" not in paths  # the manager's own record isn't published
    with pytest.raises(PublishError, match="no publish settings"):
        publisher.config_from_profile(store.create("B"))


@pytest.fixture
def served(tmp_path):
    app = ManagerApp(ProfileStore(tmp_path / "profiles"), token="secret-token", launch=lambda p, s: [],
                     open_folder_fn=lambda p: None, get_bytes=lambda u: b"", download=lambda u, d: None)
    srv = ManagerHTTPServer(app)
    srv.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}", app
    srv.shutdown()


def test_manager_import_save_state_and_run(served, tmp_path):
    base, app = served
    app.store.create("P")
    app.store.create("Q")
    conf = tmp_path / "xdg/lynx-mod-launcher/publish.toml"
    conf.parent.mkdir(parents=True)
    conf.write_text(TOML.format(dest=(tmp_path / "web").as_posix()))
    app.publish_cmd = [sys.executable, "-c", "import sys; print(' '.join(sys.argv[1:]))"]

    # no settings, and publish.toml doesn't point at it: nothing to run, but import is offered
    st = json.loads(call(base, "GET", "/api/profiles/P/publish")[1])
    assert st["mode"] == "none" and st["import_available"] and not st["configured"]
    assert call(base, "POST", "/api/profiles/P/publish-run", {"action": "check"})[0] == 400

    # import copies the settings into the profile and leaves publish.toml alone
    before = conf.read_text()
    code, raw = call(base, "POST", "/api/profiles/P/publish-import")
    st = json.loads(raw)
    assert code == 200 and st["mode"] == "profile" and st["configured"] and st["name"] == "Pack"
    assert st["settings"]["server"]["restart"]["server_id"] == "abc123" and conf.read_text() == before
    assert "profile" not in app.store.get("P").publish
    assert call(base, "POST", "/api/profiles/P/publish-import")[0] == 400  # only once

    # the same places can't be imported into a second profile
    code, raw = call(base, "POST", "/api/profiles/Q/publish-import")
    assert code == 400 and "already uses" in json.loads(raw)["error"]

    # a run goes through --manager-profile
    job = wait_job(base, json.loads(call(base, "POST", "/api/profiles/P/publish-run", {"action": "check"})[1])["job"])
    assert job["state"] == "done" and "--no-server --dry-run --manager-profile P" in "\n".join(job["log"])

    # saving the form validates, and settings don't leak secrets into profile.json
    code, raw = call(base, "POST", "/api/profiles/Q/publish-settings", {"settings": {"dest": ""}})
    assert code == 400
    code, raw = call(base, "POST", "/api/profiles/Q/publish-settings",
                     {"settings": {"dest": str(tmp_path / "web2"), "name": "Q pack", "keep": ["k.cfg"], "junk": 1}})
    assert code == 200 and app.store.get("Q").publish == {"dest": str(tmp_path / "web2"), "name": "Q pack", "keep": ["k.cfg"]}
    assert app.store.get("Q").summary()["publishes"]


def test_legacy_profile_keeps_working_until_imported(served, tmp_path):
    base, app = served
    prof = app.store.create("P")
    conf = tmp_path / "xdg/lynx-mod-launcher/publish.toml"
    conf.parent.mkdir(parents=True)
    conf.write_text(f'source = "{prof.path.as_posix()}"\ndest = "/tmp/nowhere"\n')
    app.publish_cmd = [sys.executable, "-c", "import sys; print(' '.join(sys.argv[1:]))"]
    st = json.loads(call(base, "GET", "/api/profiles/P/publish")[1])
    assert st["mode"] == "legacy" and st["import_available"]
    job = wait_job(base, json.loads(call(base, "POST", "/api/profiles/P/publish-run", {"action": "check"})[1])["job"])
    assert job["state"] == "done" and "--manager-profile" not in "\n".join(job["log"])


def test_panel_key_goes_to_the_secrets_file_not_the_profile(served, tmp_path):
    base, app = served
    prof = app.store.create("P")
    code, raw = call(base, "POST", "/api/profiles/P/publish-secret", {"key": "pelican_key", "value": "ptlc_SECRET"})
    st = json.loads(raw)
    assert code == 200 and st["has_pelican_key"] is True and "ptlc_SECRET" not in raw.decode()
    assert "ptlc_SECRET" not in (prof.path / "profile.json").read_text()
    assert secrets.get(app.store.get("P").id, "pelican_key") == "ptlc_SECRET"
    assert call(base, "POST", "/api/profiles/P/publish-secret", {"key": "../x", "value": "v"})[0] == 400
    call(base, "POST", "/api/profiles/P/publish-secret", {"key": "pelican_key", "value": ""})
    assert not secrets.has(app.store.get("P").id, "pelican_key")


def test_publish_state_can_skip_the_slow_server_probe(served, tmp_path, monkeypatch):
    """The page loads the state with status=0 and asks the status separately, so a down server doesn't hold the page."""
    from lynxlauncher import serverstatus

    base, app = served
    app.store.create("P")
    conf = tmp_path / "xdg/lynx-mod-launcher/publish.toml"
    conf.parent.mkdir(parents=True)
    conf.write_text(TOML.format(dest=(tmp_path / "web").as_posix()))
    call(base, "POST", "/api/profiles/P/publish-import")
    probes = []

    def fake_probe(target, timeout=3.0):
        probes.append(1)
        return serverstatus.Status(True, 2, 10, "Test")
    monkeypatch.setattr(serverstatus, "probe", fake_probe)
    fast = json.loads(call(base, "GET", "/api/profiles/P/publish?status=0")[1])
    assert fast["mode"] == "profile" and fast["status"] is None and not probes
    slow = json.loads(call(base, "GET", "/api/profiles/P/publish-status")[1])
    assert slow["status"]["online"] is True and slow["status"]["players"] == 2 and probes
