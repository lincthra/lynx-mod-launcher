import gzip
import io
import json
import sqlite3
import zipfile

import pytest

from lynxlauncher import modinstall
from lynxlauncher.modinstall import ModInstallError, map_file, update_profile

from .conftest import write


def test_map_file_follows_gales_rules():
    i = "Owner-Mod"
    assert map_file("plugins/Mod.dll", i) == "BepInEx/plugins/Owner-Mod/Mod.dll"
    assert map_file("Mod.dll", i) == "BepInEx/plugins/Owner-Mod/Mod.dll"
    assert map_file("icon.png", i) == "BepInEx/plugins/Owner-Mod/icon.png"
    assert map_file("Some/Deep/thing.dll", i) == "BepInEx/plugins/Owner-Mod/thing.dll"  # flattened
    assert map_file("plugins/Kvist/GreydwarfSorter.dll", i) == "BepInEx/plugins/Owner-Mod/Kvist/GreydwarfSorter.dll"
    assert map_file("BepInEx/plugins/Mod.dll", i) == "BepInEx/plugins/Owner-Mod/Mod.dll"
    assert map_file("Patchers/Boot.dll", i) == "BepInEx/patchers/Owner-Mod/Boot.dll"
    assert map_file("config/owner.mod.cfg", i) == "BepInEx/config/owner.mod.cfg"
    assert map_file("BepInEx/config/sub/x.yml", i) == "BepInEx/config/sub/x.yml"
    assert map_file("Thing.mm.dll", i) == "BepInEx/monomod/Owner-Mod/Thing.mm.dll"
    assert map_file("SlimVML/a.dll", i) == "BepInEx/SlimVML/Owner-Mod/a.dll"


def pkg_zip(files: dict[str, bytes | str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, data in files.items():
            z.writestr(name, data)
    return buf.getvalue()


class FakeSites:
    """Serves both sites' package indexes (gzip, chunked like the real ones) and the zips."""

    def __init__(self):
        self.packages = {"thunderstore": [], "hexium": []}
        self.zips = {}

    def add(self, backend, owner, name, versions, pkg_uuid=None):
        vs = []
        for ver, files, deps in versions:
            url = f"https://dl.example/{backend}/{owner}-{name}-{ver}.zip"
            self.zips[url] = pkg_zip(files)
            vs.append({"version_number": ver, "uuid4": f"v-{owner}-{name}-{ver}", "download_url": url,
                       "file_size": len(self.zips[url]), "dependencies": deps})
        self.packages[backend].append({"owner": owner, "name": name, "full_name": f"{owner}-{name}",
                                       "uuid4": pkg_uuid or f"p-{owner}-{name}", "versions": vs})

    def get_bytes(self, url, limit=None):
        for b, idx in modinstall.INDEX_URL.items():
            if url == idx:
                return gzip.compress(json.dumps([f"https://chunks.example/{b}/0"]).encode())
            if url == f"https://chunks.example/{b}/0":
                return gzip.compress(json.dumps(self.packages[b]).encode())
        raise OSError(f"404 {url}")

    def download(self, url, dest):
        dest.write_bytes(self.zips[url])


def make_db(path, profile, mods):
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE profiles (id INTEGER PRIMARY KEY, name TEXT, path TEXT, mods JSON)")
    con.execute("INSERT INTO profiles (name, path, mods) VALUES (?, ?, ?)", (profile.name, str(profile), json.dumps(mods)))
    con.commit()
    con.close()


def read_db(path):
    con = sqlite3.connect(path)
    try:
        return json.loads(con.execute("SELECT mods FROM profiles").fetchone()[0])
    finally:
        con.close()


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    profile = tmp_path / "AtlanticaPoV"
    write(profile, "BepInEx/plugins/ValheimModding-Jotunn/Jotunn.dll", b"jotunn 1")
    write(profile, "BepInEx/plugins/ValheimModding-Jotunn/manifest.json", '{"version_number":"2.30.2"}')
    write(profile, "BepInEx/plugins/LynxInc-LynxModFixes/LynxModFixes.dll", b"lmf old")
    write(profile, "BepInEx/patchers/LynxInc-LynxModFixes/LynxModFixes.Preloader.dll", b"pre old")
    write(profile, "BepInEx/config/lynx.modfixes.cfg", "mine = 1\n")
    write(profile, "BepInEx/plugins/Some-Other/Other.dll", b"other")
    mods = [
        {"enabled": True, "fullName": "ValheimModding-Jotunn-2.30.2", "packageUuid": "p-ValheimModding-Jotunn",
         "versionUuid": "old", "backend": "Thunderstore", "installTime": "2026-11-01T00:00:00Z"},
        {"enabled": True, "name": "LynxModFixes", "version": "1.12.29", "uuid": "local-1"},  # zip import
        {"enabled": False, "fullName": "Some-Other-1.0.0", "packageUuid": "p-Some-Other", "versionUuid": "x"},
    ]
    db = tmp_path / "data.sqlite3"
    make_db(db, profile, mods)
    sites = FakeSites()
    sites.add("thunderstore", "ValheimModding", "Jotunn", [
        ("2.30.2", {"plugins/Jotunn.dll": b"jotunn 1"}, []),
        ("2.31.0", {"plugins/Jotunn.dll": b"jotunn 2", "manifest.json": '{"version_number":"2.31.0"}'}, []),
        ("2.32.0-beta", {"plugins/Jotunn.dll": b"beta"}, []),  # pre-release: not offered
    ])
    sites.add("hexium", "LynxInc", "LynxModFixes", [
        ("1.12.30", {"plugins/LynxModFixes.dll": b"lmf new", "patchers/LynxModFixes.Preloader.dll": b"pre new",
                     "config/lynx.modfixes.cfg": "theirs = 1\n", "config/lynx.extra.cfg": "new = 1\n"},
         ["ValheimModding-Jotunn-2.31.0", "denikson-BepInExPack_Valheim-5.4.2333"]),
    ])
    sites.add("thunderstore", "Some", "Other", [("2.0.0", {"Other.dll": b"x"}, [])])
    proc = tmp_path / "proc"
    write(proc, "1/comm", "bash\n")
    return profile, db, sites, proc


def run(setup, **kw):
    profile, db, sites, proc = setup
    lines = []
    plan = update_profile(profile, sites.get_bytes, sites.download, lines.append, db=db, proc=proc, **kw)
    return plan, lines


def test_dry_run_lists_without_changing_anything(setup):
    profile, db, _, _ = setup
    before = read_db(db)
    plan, lines = run(setup, dry_run=True)
    assert [u.line() for u in plan.updates] == ["Jotunn 2.30.2 → 2.31.0 (Thunderstore)",
                                                "LynxModFixes 1.12.29 → 1.12.30 (Hexium)"]
    assert read_db(db) == before
    assert (profile / "BepInEx/plugins/LynxInc-LynxModFixes/LynxModFixes.dll").read_bytes() == b"lmf old"


def test_updates_files_and_gale_database(setup):
    profile, db, _, _ = setup
    plan, lines = run(setup)
    assert (profile / "BepInEx/plugins/ValheimModding-Jotunn/Jotunn.dll").read_bytes() == b"jotunn 2"
    assert (profile / "BepInEx/plugins/LynxInc-LynxModFixes/LynxModFixes.dll").read_bytes() == b"lmf new"
    assert (profile / "BepInEx/patchers/LynxInc-LynxModFixes/LynxModFixes.Preloader.dll").read_bytes() == b"pre new"
    assert (profile / "BepInEx/config/lynx.modfixes.cfg").read_text() == "mine = 1\n"  # never overwritten
    assert (profile / "BepInEx/config/lynx.extra.cfg").read_text() == "new = 1\n"  # new ones are added
    assert (profile / "BepInEx/plugins/Some-Other/Other.dll").read_bytes() == b"other"  # disabled: untouched
    mods = read_db(db)
    assert mods[0]["fullName"] == "ValheimModding-Jotunn-2.31.0"
    assert mods[0]["versionUuid"] == "v-ValheimModding-Jotunn-2.31.0"
    assert mods[0]["installTime"] == "2026-11-01T00:00:00Z" and mods[0]["backend"] == "Thunderstore"
    assert mods[1]["version"] == "1.12.30" and "fullName" not in mods[1]  # stays a local mod
    assert mods[2]["fullName"] == "Some-Other-1.0.0"
    backups = list(modinstall.backups_root().iterdir())
    assert len(backups) == 1
    assert (backups[0] / "files/BepInEx/plugins/LynxInc-LynxModFixes/LynxModFixes.dll").read_bytes() == b"lmf old"
    assert (backups[0] / "data.sqlite3").exists()
    # running again finds nothing to do
    plan2, lines2 = run(setup)
    assert not plan2.updates and "All mods are up to date." in lines2


def test_refuses_while_gale_is_running(setup):
    profile, db, sites, proc = setup
    write(proc, "77/comm", "gale\n")
    before = read_db(db)
    with pytest.raises(ModInstallError, match="Gale is running"):
        run(setup)
    assert read_db(db) == before
    assert (profile / "BepInEx/plugins/ValheimModding-Jotunn/Jotunn.dll").read_bytes() == b"jotunn 1"


def test_missing_dependency_blocks_only_that_update(setup):
    profile, db, sites, proc = setup
    sites.packages["hexium"][0]["versions"][0]["dependencies"].append("Someone-NotInstalled-1.0.0")
    plan, lines = run(setup, dry_run=True)
    assert [u.entry.name for u in plan.updates] == ["Jotunn"]
    assert any("NotInstalled" in b and "isn't installed" in b for b in plan.blocked)


def test_failure_while_writing_gale_db_puts_files_back(setup, monkeypatch):
    profile, db, _, _ = setup

    def boom(*a, **k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(modinstall, "write_gale_entries", boom)
    with pytest.raises(sqlite3.OperationalError):
        run(setup)
    assert (profile / "BepInEx/plugins/ValheimModding-Jotunn/Jotunn.dll").read_bytes() == b"jotunn 1"
    assert (profile / "BepInEx/patchers/LynxInc-LynxModFixes/LynxModFixes.Preloader.dll").read_bytes() == b"pre old"


def test_bad_download_changes_nothing(setup):
    profile, db, sites, proc = setup
    url = sites.packages["thunderstore"][0]["versions"][1]["download_url"]
    sites.zips[url] = b"truncated"
    before = read_db(db)
    with pytest.raises(ModInstallError, match="expected"):
        run(setup)
    assert read_db(db) == before
    assert (profile / "BepInEx/plugins/LynxInc-LynxModFixes/LynxModFixes.dll").read_bytes() == b"lmf old"
