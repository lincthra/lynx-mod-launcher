import json
import os
import sqlite3
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from lynxlauncher.cowcopy import copy_tree
from lynxlauncher.galeimport import gale_profiles, import_profile, records_from_gale
from lynxlauncher.manager_server import ManagerApp, ManagerHTTPServer
from lynxlauncher.modupdates import installed_mods
from lynxlauncher.profiles import ProfileError, ProfileStore, check_name

POV = "BepInEx/plugins/treextr-PathOfValheiman"


def put(path: Path, data: bytes = b"x"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def make_gale(tmp_path: Path) -> Path:
    """A Gale data folder with one profile whose PoV DLL is hard-linked from the cache."""
    root = tmp_path / "gale"
    prof = root / "valheim" / "profiles" / "AtlanticaPoV"
    cache = root / "cache" / "treextr-PathOfValheiman" / "6.0.16" / POV / "PathOfValheiman.dll"
    put(cache, b"pov 6.0.16")
    (prof / POV).mkdir(parents=True)
    os.link(cache, prof / POV / "PathOfValheiman.dll")
    put(prof / POV / "manifest.json", json.dumps({"version_number": "6.0.16", "description": "Big overhaul"}).encode())
    put(prof / POV / "icon.png", b"\x89PNG fake")
    put(prof / "BepInEx/core/BepInEx.Preloader.dll")
    put(prof / "BepInEx/plugins/Lincthra-LynxShredder/LynxShredder.dll")
    put(prof / "BepInEx/config/some.cfg", b"a = 1")
    db = root / "data.sqlite3"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE profiles (id INTEGER PRIMARY KEY, name TEXT, path TEXT, mods TEXT)")
    mods = [{"enabled": True, "fullName": "treextr-PathOfValheiman-6.0.16", "backend": "Thunderstore"},
            {"enabled": False, "name": "LynxShredder", "author": None, "version": "1.0.0"}]
    con.execute("INSERT INTO profiles (name, path, mods) VALUES (?, ?, ?)", ("AtlanticaPoV", str(prof), json.dumps(mods)))
    con.commit()
    con.close()
    return db


# -- copies ------------------------------------------------------------------------------

def test_copy_tree_breaks_hard_links(tmp_path):
    a = tmp_path / "src" / "f.dll"
    put(a, b"one")
    os.link(a, tmp_path / "src" / "g.dll")
    copy_tree(tmp_path / "src", tmp_path / "dst")
    (tmp_path / "dst" / "f.dll").write_bytes(b"changed")
    assert a.read_bytes() == b"one"
    assert (tmp_path / "dst" / "g.dll").stat().st_nlink == 1
    assert not (tmp_path / "dst.lynx-copying").exists()


def test_copy_tree_refuses_existing_destination(tmp_path):
    put(tmp_path / "src" / "a")
    (tmp_path / "dst").mkdir()
    with pytest.raises(FileExistsError):
        copy_tree(tmp_path / "src", tmp_path / "dst")


# -- profiles ----------------------------------------------------------------------------

@pytest.mark.parametrize("bad", ["", "../x", "a/b", ".hidden", "con", "x" * 65, "trailing."])
def test_bad_names(bad):
    with pytest.raises(ProfileError):
        check_name(bad)


def test_store_create_clone_rename_delete(tmp_path):
    store = ProfileStore(tmp_path / "profiles")
    p = store.create("Test")
    put(p.path / "BepInEx/plugins/A-B/b.dll", b"data")
    with pytest.raises(ProfileError):
        store.create("test")  # case-insensitive clash
    c = store.clone("Test", "Test copy")
    assert (c.path / "BepInEx/plugins/A-B/b.dll").read_bytes() == b"data"
    assert c.data["cloned_from"] == "Test"
    r = store.rename("Test copy", "Renamed")
    assert r.name == "Renamed" and json.loads((r.path / "profile.json").read_text())["name"] == "Renamed"
    store.rename("Renamed", "renamed")  # case-only rename works
    assert [q.name for q in store.list()] == ["renamed", "Test"]
    trash = store.delete("renamed")
    assert trash.is_dir() and (trash / "BepInEx/plugins/A-B/b.dll").is_file()
    assert [q.name for q in store.list()] == ["Test"]


def test_untracked_folders_show_up(tmp_path):
    store = ProfileStore(tmp_path / "profiles")
    p = store.create("P")
    put(p.path / "BepInEx/plugins/Some-Mod/x.dll")
    mods = p.mods()
    assert [(m.ident, m.tracked) for m in mods] == [("Some-Mod", False)]


# -- Gale import -------------------------------------------------------------------------

def test_gale_import_copies_and_lists_mods(tmp_path):
    db = make_gale(tmp_path)
    [g] = gale_profiles(db)
    store = ProfileStore(tmp_path / "profiles")
    prof = import_profile(store, g, "Atlantica")
    dll = prof.path / POV / "PathOfValheiman.dll"
    assert dll.read_bytes() == b"pov 6.0.16" and dll.stat().st_nlink == 1  # not linked to Gale's cache
    recs = {r.ident: r for r in prof.records()}
    assert recs["treextr-PathOfValheiman"].version == "6.0.16"
    assert recs["treextr-PathOfValheiman"].backend == "thunderstore"
    assert recs["Lincthra-LynxShredder"].backend is None and not recs["Lincthra-LynxShredder"].enabled
    views = {m.ident: m for m in prof.mods()}
    assert views["treextr-PathOfValheiman"].description == "Big overhaul"
    assert views["treextr-PathOfValheiman"].has_icon
    assert prof.data["imported_from"] == "gale:AtlanticaPoV"
    # the publisher's update check reads profile.json for manager profiles (disabled mods skipped)
    assert [m.ident for m in installed_mods(prof.path)] == ["treextr-PathOfValheiman"]


def test_records_from_gale_hexium_and_local():
    recs = records_from_gale([{"fullName": "A-B-1.2.3", "backend": "Hexium"},
                              {"name": "Local", "author": "Me", "version": "0.1"}, "junk"], Path("/nonexistent"))
    assert [(r.ident, r.version, r.backend) for r in recs] == [("A-B", "1.2.3", "hexium"), ("Me-Local", "0.1", None)]


# -- HTTP --------------------------------------------------------------------------------

@pytest.fixture
def served(tmp_path):
    launched = []
    db = make_gale(tmp_path)
    app = ManagerApp(ProfileStore(tmp_path / "profiles"), token="secret-token",
                     launch=lambda path, status: (launched.append(path), ["a note"])[1],
                     gale_db=db, open_folder_fn=lambda p: None, get_bytes=lambda u: b"", download=lambda u, d: None,
                     watch_seconds=0.2, poll_seconds=0.05)
    srv = ManagerHTTPServer(app)
    srv.start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    yield base, app, launched
    srv.shutdown()


def call(base, method, path, body=None, token="secret-token", host=None):
    data = json.dumps(body).encode() if body is not None else (b"{}" if method == "POST" else None)
    req = urllib.request.Request(base + path, data=data, method=method)
    if token:
        req.add_header("X-Lynx-Token", token)
    if host:
        req.add_header("Host", host)
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def wait_job(base, job_id):
    for _ in range(100):
        code, raw = call(base, "GET", f"/api/jobs/{job_id}")
        job = json.loads(raw)
        if job["state"] != "running":
            return job
        time.sleep(0.05)
    raise AssertionError("job didn't finish")


def test_api_needs_token_and_right_host(served):
    base, _, _ = served
    assert call(base, "GET", "/api/state", token=None)[0] == 401
    assert call(base, "GET", "/api/state", token="wrong")[0] == 401
    assert call(base, "GET", "/api/state", host="evil.example:80")[0] == 403
    assert call(base, "POST", "/api/profiles", {"name": "x"}, token=None)[0] == 401
    assert call(base, "GET", "/", token=None)[0] == 401
    assert call(base, "GET", "/api/state")[0] == 200


def test_page_sets_cookie_and_hides_token(served):
    base, _, _ = served
    req = urllib.request.Request(base + "/?t=secret-token")

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):
            return None
    opener = urllib.request.build_opener(NoRedirect)
    with pytest.raises(urllib.error.HTTPError) as e:
        opener.open(req, timeout=5)
    assert e.value.code == 303
    cookie = e.value.headers["Set-Cookie"]
    assert "HttpOnly" in cookie and "SameSite=Strict" in cookie
    req = urllib.request.Request(base + "/", headers={"Cookie": "lynx_token=secret-token"})
    with urllib.request.urlopen(req, timeout=5) as r:
        html = r.read().decode()
    assert '"secret-token"' in html and "__LYNX_TOKEN__" not in html


def test_import_clone_launch_over_http(served):
    base, app, launched = served
    code, raw = call(base, "GET", "/api/gale/profiles")
    assert code == 200 and json.loads(raw)["profiles"][0]["name"] == "AtlanticaPoV"
    code, raw = call(base, "POST", "/api/gale/import", {"gale": "AtlanticaPoV", "name": "Atlantica"})
    assert code == 200, raw
    assert wait_job(base, json.loads(raw)["job"])["state"] == "done"
    code, raw = call(base, "GET", "/api/profiles/Atlantica")
    detail = json.loads(raw)
    assert detail["bepinex"] and {m["ident"] for m in detail["mods"]} == {"treextr-PathOfValheiman", "Lincthra-LynxShredder"}
    code, raw = call(base, "GET", "/api/profiles/Atlantica/icon/treextr-PathOfValheiman?t=secret-token", token=None)
    assert code == 200 and raw.startswith(b"\x89PNG")
    code, raw = call(base, "POST", "/api/profiles/Atlantica/clone", {"name": "Atlantica test"})
    assert wait_job(base, json.loads(raw)["job"])["state"] == "done"
    code, raw = call(base, "POST", "/api/profiles/Atlantica%20test/launch")
    job = wait_job(base, json.loads(raw)["job"])
    assert job["state"] == "done" and job["result"]["warnings"] == ["a note"]
    assert launched == [app.store.root / "Atlantica test"]
    # errors come back as 400 with a message
    code, raw = call(base, "POST", "/api/gale/import", {"gale": "AtlanticaPoV", "name": "atlantica"})
    assert code == 200
    assert "already exists" in wait_job(base, json.loads(raw)["job"])["message"]
    code, raw = call(base, "POST", "/api/profiles/Nope/launch")
    assert code == 400 and b"no profile" in raw


def test_launch_refused_without_bepinex(served):
    base, _, _ = served
    call(base, "POST", "/api/profiles", {"name": "Empty"})
    code, raw = call(base, "POST", "/api/profiles/Empty/launch")
    assert code == 400 and b"BepInEx" in raw


# -- phase 2 over HTTP ---------------------------------------------------------------------------

from tests.test_modmanage import FakeSite, mod_zip  # noqa: E402


@pytest.fixture
def served2(tmp_path, monkeypatch):
    monkeypatch.setenv("LYNX_HOME", str(tmp_path / "home"))
    site = FakeSite()
    log_lines = []

    def fake_launch(path, status):
        status("Starting Steam…")
        log = path / "BepInEx" / "LogOutput.log"
        log.write_text("".join(log_lines))
        return []
    app = ManagerApp(ProfileStore(tmp_path / "profiles"), token="secret-token", launch=fake_launch,
                     get_bytes=site.get_bytes, download=site.download, open_folder_fn=lambda p: None,
                     watch_seconds=5, poll_seconds=0.05)
    srv = ManagerHTTPServer(app)
    srv.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}", app, site, log_lines
    srv.shutdown()


def test_add_mod_update_disable_uninstall_over_http(served2):
    base, app, site, _ = served2
    site.add("A-Lib", "1.0.0")
    site.add("A-Mod", "1.0.0", deps=["A-Lib-1.0.0"])
    call(base, "POST", "/api/profiles", {"name": "P"})
    code, raw = call(base, "POST", "/api/profiles/P/resolve", {"refs": ["https://thunderstore.io/c/valheim/p/A/Mod/"]})
    plan = json.loads(raw)
    assert code == 200 and [i["ident"] for i in plan["items"]] == ["A-Mod", "A-Lib"]
    assert plan["items"][1]["dependency"] is True
    code, raw = call(base, "POST", "/api/profiles/P/install", {"plan": plan["plan"]})
    job = wait_job(base, json.loads(raw)["job"])
    assert job["state"] == "done", job
    assert job["result"]["changes"] == ["Mod 1.0.0 installed", "Lib 1.0.0 installed"]
    # a plan can only be used once
    assert call(base, "POST", "/api/profiles/P/install", {"plan": plan["plan"]})[0] == 400
    site.add("A-Mod", "1.1.0", deps=["A-Lib-1.0.0"])
    ups = json.loads(call(base, "GET", "/api/profiles/P/updates")[1])["updates"]
    assert [(u["ident"], u["latest"]) for u in ups] == [("A-Mod", "1.1.0")]
    plan = json.loads(call(base, "POST", "/api/profiles/P/resolve", {"mods": [{"ident": "A-Mod", "backend": "thunderstore"}]})[1])
    assert [(i["ident"], i["installed"]) for i in plan["items"]] == [("A-Mod", "1.0.0")]
    wait_job(base, json.loads(call(base, "POST", "/api/profiles/P/install", {"plan": plan["plan"]})[1])["job"])
    r = json.loads(call(base, "POST", "/api/profiles/P/enable", {"ident": "A-Lib", "enabled": False})[1])
    assert r["renamed"] == 3 and r["dependents"] == ["A-Mod"]  # dll, manifest, icon
    info = json.loads(call(base, "POST", "/api/profiles/P/uninstall-info", {"ident": "A-Mod"})[1])
    assert info == {"dependents": [], "orphans": ["A-Lib"]}
    r = json.loads(call(base, "POST", "/api/profiles/P/uninstall", {"idents": ["A-Mod", "A-Lib"]})[1])
    assert r["changes"] == ["Mod removed", "Lib removed"]
    detail = json.loads(call(base, "GET", "/api/profiles/P")[1])
    assert detail["mods"] == []


def test_upload_zip_over_http(served2):
    base, app, site, _ = served2
    call(base, "POST", "/api/profiles", {"name": "P"})
    req = urllib.request.Request(base + "/api/profiles/P/upload?owner=Lincthra", data=mod_zip("LynxShredder", "1.0.0"),
                                 method="POST", headers={"X-Lynx-Token": "secret-token", "Content-Type": "application/zip"})
    with urllib.request.urlopen(req, timeout=5) as r:
        plan = json.loads(r.read())
    assert [(i["ident"], i["site"]) for i in plan["items"]] == [("Lincthra-LynxShredder", "local zip")]
    job = wait_job(base, json.loads(call(base, "POST", "/api/profiles/P/install", {"plan": plan["plan"]})[1])["job"])
    assert job["state"] == "done"
    assert (app.store.root / "P/BepInEx/plugins/Lincthra-LynxShredder/LynxShredder.dll").is_file()
    req = urllib.request.Request(base + "/api/profiles/P/upload", data=b"junk", method="POST",
                                 headers={"X-Lynx-Token": "secret-token"})
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(req, timeout=5)
    assert e.value.code == 400


def test_launch_follows_the_game_log(served2):
    base, app, site, log_lines = served2
    prof = app.store.create("P")
    put(prof.path / "BepInEx/core/BepInEx.Preloader.dll")
    (prof.path / "BepInEx").mkdir(exist_ok=True)
    log_lines.extend([
        "[Message:   BepInEx] BepInEx 5.4.23\n",
        "[Info   :   BepInEx] 2 plugins to load\n",
        "[Info   :   BepInEx] Loading [Jotunn 2.30.2] (com.jotunn.jotunn)\n",
        "[Info   :   BepInEx] Loading [Kvist 1.0.0]\n",
        "[Message:   BepInEx] Chainloader startup complete (2 loaded, 0 skipped, 0 failed)\n",
    ])
    job = wait_job(base, json.loads(call(base, "POST", "/api/profiles/P/launch")[1])["job"])
    assert job["state"] == "done", job
    assert job["result"]["loaded"] == 2 and "2 mods loaded" in job["message"]
    assert job["detail"]["last_mod"] == "Kvist 1.0.0"
    assert app.store.get("P").data["last_mod_count"] == 2


def _server_fixture(app, prof_name="P"):
    prof = app.store.create(prof_name)
    put(prof.path / "BepInEx/core/BepInEx.Preloader.dll")
    (prof.path / "BepInEx").mkdir(exist_ok=True)
    state = {"online": False, "probes": 0}
    from lynxlauncher.serverstatus import Status, Target

    app.server_target_fn = lambda path: Target("127.0.0.1", 2457, "pridelands")
    def probe(target):
        state["probes"] += 1
        return Status(state["online"])
    app.server_probe_fn = probe
    app.server_poll_seconds = 0.05
    return state


def test_launch_check_reports_server_state(served2):
    base, app, site, log_lines = served2
    state = _server_fixture(app)
    r = json.loads(call(base, "POST", "/api/profiles/P/launch-check", {})[1])
    assert r == {"known": True, "online": False, "name": "pridelands"}
    state["online"] = True
    assert json.loads(call(base, "POST", "/api/profiles/P/launch-check", {})[1])["online"] is True
    app.server_target_fn = lambda path: None
    assert json.loads(call(base, "POST", "/api/profiles/P/launch-check", {})[1]) == {"known": False}


def test_launch_waits_for_the_server_then_starts(served2):
    base, app, site, log_lines = served2
    state = _server_fixture(app)
    launched = []
    ready = "[Message:   BepInEx] Chainloader startup complete (1 loaded, 0 skipped, 0 failed)\n"

    def fake_launch(path, status):
        launched.append(path)
        (path / "BepInEx" / "LogOutput.log").write_text(ready)  # what a started game writes
        return []
    app.launch_fn = fake_launch
    jid = json.loads(call(base, "POST", "/api/profiles/P/launch", {"wait": True})[1])["job"]
    time.sleep(0.3)
    job = json.loads(call(base, "GET", f"/api/jobs/{jid}")[1])
    assert job["state"] == "running" and job["detail"]["phase"] == "server" and not launched
    state["online"] = True
    job = wait_job(base, jid)
    assert job["state"] == "done" and launched, job


def test_launch_wait_can_be_cancelled(served2):
    base, app, site, log_lines = served2
    _server_fixture(app)
    launched = []
    app.launch_fn = lambda path, status: (launched.append(path), [])[1]
    jid = json.loads(call(base, "POST", "/api/profiles/P/launch", {"wait": True})[1])["job"]
    time.sleep(0.2)
    assert call(base, "POST", f"/api/jobs/{jid}/cancel", {})[0] == 200
    job = wait_job(base, jid)
    assert job["state"] == "done" and job["result"] == {"cancelled": True} and not launched


def test_launch_without_wait_ignores_an_offline_server(served2):
    base, app, site, log_lines = served2
    state = _server_fixture(app)
    launched = []
    app.launch_fn = lambda path, status: (launched.append(path), [])[1]
    jid = json.loads(call(base, "POST", "/api/profiles/P/launch", {})[1])["job"]
    wait_job(base, jid)
    assert launched and state["probes"] == 0


def test_browse_open_url_and_assets(tmp_path, monkeypatch):
    from tests.test_modindex import fake_site, pkg
    from lynxlauncher.modindex import ModIndex

    monkeypatch.setenv("LYNX_HOME", str(tmp_path / "home"))
    opened = []
    idx = ModIndex(tmp_path / "cache", fake_site({"thunderstore": [pkg("A", "Mod", "2.0.0"), pkg("B", "Other")]}))
    idx.refresh("thunderstore")
    idx._loaded_disk = True
    idx.sites["hexium"].fetched = time.time()  # pretend Hexium is loaded (and empty)
    app = ManagerApp(ProfileStore(tmp_path / "profiles"), token="secret-token", index=idx,
                     get_bytes=lambda u: b"", download=lambda u, d: None, open_url_fn=opened.append)
    prof = app.store.create("P")
    from lynxlauncher.profiles import ModRecord
    prof.set_records([ModRecord("A-Mod", "1.0.0")])
    prof.save()
    srv = ManagerHTTPServer(app)
    srv.start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        r = json.loads(call(base, "GET", "/api/browse?profile=P&sort=name")[1])
        assert r["total"] == 2
        a = next(i for i in r["items"] if i["id"] == "A-Mod")
        assert a["installed"] == "1.0.0" and a["update"] is True
        assert json.loads(call(base, "GET", "/api/browse/categories")[1])["categories"] == [{"name": "Tools", "count": 2}]
        assert call(base, "POST", "/api/open-url", {"url": "https://thunderstore.io/c/valheim/p/A/Mod/"})[0] == 200
        assert opened == ["https://thunderstore.io/c/valheim/p/A/Mod/"]
        assert call(base, "POST", "/api/open-url", {"url": "https://evil.example/"})[0] == 400
        assert call(base, "POST", "/api/open-url", {"url": "file:///etc/passwd"})[0] == 400
        # the logo is public, everything else still needs the token
        assert call(base, "GET", "/assets/icon.png", token=None)[0] == 200
        assert call(base, "GET", "/assets/splash/f07.png", token=None)[0] == 200
        assert call(base, "GET", "/assets/manager.html", token=None)[0] == 404
    finally:
        srv.shutdown()


def test_rollback_pin_configs_and_publish(tmp_path, monkeypatch):
    import sys
    from tests.test_modindex import fake_site, pkg
    from tests.test_modmanage import FakeSite, mod_zip
    from lynxlauncher.modindex import ModIndex

    monkeypatch.setenv("LYNX_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    site = FakeSite()
    site.add("A-Mod", "2.0.0")
    p = pkg("A", "Mod", "2.0.0")
    p["versions"] = [{"version_number": "2.0.0", "download_url": "https://dl/thunderstore/A-Mod/2.0.0", "downloads": 1},
                     {"version_number": "1.0.0", "download_url": "https://dl/thunderstore/A-Mod/1.0.0", "downloads": 1,
                      "date_created": "2026-01-01T00:00:00Z"}]
    site.packages[("thunderstore", "A-Mod-old")] = None
    idx = ModIndex(tmp_path / "cache", fake_site({"thunderstore": [p]}))
    idx.refresh("thunderstore")
    idx._loaded_disk = True
    idx.sites["hexium"].fetched = time.time()

    def download(url, dest):
        version = url.rsplit("/", 1)[1]
        dest.write_bytes(mod_zip("Mod", version))
    app = ManagerApp(ProfileStore(tmp_path / "profiles"), token="secret-token", index=idx,
                     get_bytes=site.get_bytes, download=download)
    srv = ManagerHTTPServer(app)
    srv.start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        call(base, "POST", "/api/profiles", {"name": "P"})
        plan = json.loads(call(base, "POST", "/api/profiles/P/resolve", {"refs": ["A-Mod"]})[1])
        wait_job(base, json.loads(call(base, "POST", "/api/profiles/P/install", {"plan": plan["plan"]})[1])["job"])
        v = json.loads(call(base, "GET", "/api/profiles/P/versions?ident=A-Mod&backend=thunderstore")[1])
        assert [x["version"] for x in v["versions"]] == ["2.0.0", "1.0.0"] and v["installed"] == "2.0.0"
        # roll back: installs 1.0.0 and pins it
        plan = json.loads(call(base, "POST", "/api/profiles/P/resolve",
                               {"mods": [{"ident": "A-Mod", "backend": "thunderstore", "version": "1.0.0"}]})[1])
        assert plan["items"][0]["version"] == "1.0.0" and plan["items"][0]["pin"] is True
        job = wait_job(base, json.loads(call(base, "POST", "/api/profiles/P/install", {"plan": plan["plan"]})[1])["job"])
        assert job["state"] == "done", job
        [rec] = app.store.get("P").records()
        assert (rec.version, rec.pinned) == ("1.0.0", True)
        assert json.loads(call(base, "GET", "/api/profiles/P/updates")[1])["updates"] == []  # pinned: no nagging
        call(base, "POST", "/api/profiles/P/pin", {"ident": "A-Mod", "pinned": False})
        assert [u["latest"] for u in json.loads(call(base, "GET", "/api/profiles/P/updates")[1])["updates"]] == ["2.0.0"]

        # configs
        cfgdir = app.store.root / "P/BepInEx/config"
        cfgdir.mkdir(parents=True)
        (cfgdir / "A.Mod.cfg").write_text("[General]\n\n# Setting type: Boolean\n# Default value: true\nOn = true\n")
        files = json.loads(call(base, "GET", "/api/profiles/P/configs")[1])["files"]
        assert [f["path"] for f in files] == ["A.Mod.cfg"]
        data = json.loads(call(base, "GET", "/api/profiles/P/config?path=A.Mod.cfg")[1])
        assert data["sections"][0]["entries"][0]["kind"] == "bool"
        code, raw = call(base, "POST", "/api/profiles/P/config",
                         {"path": "A.Mod.cfg", "values": [{"section": "General", "key": "On", "value": "false"}]})
        assert code == 200 and "On = false" in (cfgdir / "A.Mod.cfg").read_text()
        assert call(base, "GET", "/api/profiles/P/config?path=../profile.json")[0] == 400

        # publish: not configured yet
        assert json.loads(call(base, "GET", "/api/publish")[1])["configured"] is False
        conf = tmp_path / "xdg/lynx-mod-launcher/publish.toml"
        conf.parent.mkdir(parents=True)
        conf.write_text('profile = "AtlanticaPoV"\ndest = "/tmp/nowhere"\n\n[server]\nenabled = false\n')
        code, raw = call(base, "POST", "/api/profiles/P/make-published")
        assert code == 200, raw
        text = conf.read_text()
        import tomllib
        assert "# profile = " in text and tomllib.loads(text)["source"] == str(app.store.root / "P")
        st = json.loads(call(base, "GET", "/api/publish")[1])
        assert st["configured"] and st["managed_profile"] == "P"
        # a run streams its output (fake lynx-publish)
        app.publish_cmd = [sys.executable, "-c", "import sys; print('hello'); print(' '.join(sys.argv[1:]))"]
        job = wait_job(base, json.loads(call(base, "POST", "/api/publish/run", {"action": "check"})[1])["job"])
        assert job["state"] == "done" and "hello" in job["log"] and "--no-server --dry-run" in job["log"]
        assert call(base, "POST", "/api/publish/run", {"action": "rm -rf"})[0] == 400
        # with a PIN set, actions need it
        from lynxlauncher import restarter
        restarter.set_pin("1234")
        app.unlocked = False
        assert call(base, "POST", "/api/publish/run", {"action": "check"})[0] == 400
        assert call(base, "POST", "/api/publish/unlock", {"pin": "nope"})[0] == 400
        assert call(base, "POST", "/api/publish/unlock", {"pin": "1234"})[0] == 200
    finally:
        srv.shutdown()


def test_publish_state_names_gale_source(tmp_path, monkeypatch):
    from lynxlauncher import publishctl

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("LYNX_GALE_PROFILES", str(tmp_path / "gale"))
    (tmp_path / "gale/AtlanticaPoV").mkdir(parents=True)
    conf = publishctl.config_path()
    conf.parent.mkdir(parents=True)
    conf.write_text('profile = "AtlanticaPoV"\ndest = "/tmp/nowhere"\n')
    (tmp_path / "profiles/AtlanticaPoV").mkdir(parents=True)
    (tmp_path / "profiles/Launchtester").mkdir(parents=True)
    st = publishctl.state(tmp_path / "profiles")
    assert st["gale_source"] == "AtlanticaPoV" and st["managed_profile"] is None


def test_unpublished_profile_never_checks_another_profiles_server(tmp_path, monkeypatch):
    from lynxlauncher import publishctl

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    store = ProfileStore(tmp_path / "profiles")
    app = ManagerApp(store, token="t")
    pub, local = store.create("Pub"), store.create("Local")
    conf = publishctl.config_path()
    conf.parent.mkdir(parents=True)
    conf.write_text(f'source = "{pub.path.as_posix()}"\ndest = "{(tmp_path / "d").as_posix()}"\n'
                    '[server]\ndest = "x"\n[server.restart]\npanel = "https://p"\nserver_id = "s"\n'
                    'query = "10.0.0.9:2457"\n')
    assert app._server_target(pub) is not None  # legacy: publish.toml still points at it
    assert app._server_target(local) is None  # a local profile must not borrow it
