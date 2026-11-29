import json

from lynxlauncher import publisher, restarter, serverstatus
from lynxlauncher.manifest import Manifest

from .conftest import write
from .test_restarter import fake_server


def test_manifest_carries_server_block_and_old_ones_still_parse():
    m = Manifest("p", "v", [], server={"name": "Pridelands", "query": "valheim.example.com:2457"})
    back = Manifest.from_json(m.to_json())
    assert back.server == {"name": "Pridelands", "query": "valheim.example.com:2457"}
    plain = Manifest("p", "v", [])
    assert "server" not in json.loads(plain.to_json())
    assert Manifest.from_json(plain.to_json()).server == {}


def test_publish_puts_status_query_in_manifest_and_sync_saves_it(do_publish, publish_cfg, server, gale_profile, tmp_path):
    profile = tmp_path / "client"
    from .test_sync import syncer

    cfg_file = tmp_path / "publish.toml"
    cfg_file.write_text(f"source = '{gale_profile}'"
                        f'\ndest = "/tmp/x"\n'
                        '[launcher]\nstatus_query = "valheim.example.com:2457"\nserver_name = "Pridelands"\n')
    cfg = publisher.load_config(cfg_file)
    assert cfg.launcher_server == {"query": "valheim.example.com:2457", "name": "Pridelands"}

    publish_cfg.launcher_server = {"query": "127.0.0.1:2457", "name": "Pridelands"}
    m = do_publish()
    assert m.server["query"] == "127.0.0.1:2457"
    assert syncer(profile).run(server).ok
    t = serverstatus.find_target(profile)
    assert (t.host, t.port, t.name) == ("127.0.0.1", 2457, "Pridelands")


def test_publisher_pc_prefers_its_lan_address(tmp_path):
    profile = tmp_path / "profile"
    write(profile, ".lynx/server.json", json.dumps({"query": "public.example.com:2457"}))
    cfg = tmp_path / "publish.toml"
    cfg.write_text('source = "/tmp/p"\ndest = "/tmp/d"\n[server]\ndest = "me@10.0.0.99:/srv"\n'
                   '[server.restart]\npanel = "https://p"\nserver_id = "x"\n')
    t = serverstatus.find_target(profile, cfg)
    assert (t.host, t.port) == ("10.0.0.99", 2457)
    assert serverstatus.find_target(profile, tmp_path / "missing.toml").host == "public.example.com"
    assert serverstatus.find_target(tmp_path / "nothing") is None


def test_probe_online_and_offline():
    port = fake_server(challenge=True)
    st = serverstatus.probe(serverstatus.Target("127.0.0.1", port), timeout=3)
    assert st.online and (st.players, st.max_players) == (3, 10)
    assert st.text() == "Pridelands: online, 3/10 players"
    off = serverstatus.probe(serverstatus.Target("127.0.0.1", 9), timeout=0.5)
    assert not off.online and off.text("Pridelands") == "Pridelands: offline or starting up"


def test_admin_pin(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    assert not restarter.pin_required() and restarter.check_pin("anything")
    restarter.set_pin("4321")
    assert restarter.pin_required()
    assert restarter.check_pin("4321") and not restarter.check_pin("1234")
    assert "4321" not in restarter.pin_path().read_text()


def test_frozen_exe_doubles_as_publisher(monkeypatch, capsys, tmp_path):
    from lynxlauncher import launcher_app

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    assert launcher_app.main(["--lynx-publish", "--restart-status"]) == 0
    assert "No restart is waiting" in capsys.readouterr().out
    monkeypatch.setattr("sys.frozen", True, raising=False)
    assert restarter.publisher_cmd()[1:] == ["--lynx-publish"]
