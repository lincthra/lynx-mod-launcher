import io
import json
import time
import zipfile
from pathlib import Path

import pytest

from lynxlauncher.modinstall import ModInstallError
from lynxlauncher.modmanage import (BEPINEX_PACK, Package, check_updates, dependents, install, lookup,
                                    orphans_after_removing, parse_ref, plan_install, read_zip, set_enabled,
                                    uninstall)
from lynxlauncher.profiles import ModRecord, ProfileStore


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("LYNX_HOME", str(tmp_path / "home"))


def mod_zip(name, version, deps=(), files=None, author=None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        man = {"name": name, "version_number": version, "dependencies": list(deps), "description": f"{name} desc"}
        if author:
            man["author"] = author
        z.writestr("manifest.json", json.dumps(man))
        z.writestr("icon.png", b"png")
        for path, data in (files or {f"plugins/{name}.dll": f"{name} {version}"}).items():
            z.writestr(path, data)
    return buf.getvalue()


def pack_zip() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("manifest.json", json.dumps({"name": "BepInExPack_Valheim", "version_number": "5.4.2333"}))
        z.writestr("BepInExPack_Valheim/BepInEx/core/BepInEx.Preloader.dll", "pre")
        z.writestr("BepInExPack_Valheim/BepInEx/config/BepInEx.cfg", "cfg")
        z.writestr("BepInExPack_Valheim/winhttp.dll", "w")
        z.writestr("BepInExPack_Valheim/doorstop_config.ini", "ini")
        z.writestr("README.md", "readme")
    return buf.getvalue()


class FakeSite:
    """The sites' per-package API plus downloads."""

    def __init__(self):
        self.packages = {}  # (backend, ident) -> (version, deps, zipbytes)

    def add(self, ident, version, deps=(), backend="thunderstore", data=None, files=None):
        name = ident.partition("-")[2]
        self.packages[(backend, ident)] = (version, list(deps), data or mod_zip(name, version, deps, files))

    def get_bytes(self, url):
        for (backend, ident), (version, deps, _) in self.packages.items():
            owner, _, name = ident.partition("-")
            host = "hexium.gg" if backend == "hexium" else "thunderstore.io"
            if url.endswith(f"/package/{owner}/{name}/") and host in url:
                return json.dumps({"latest": {"namespace": owner, "name": name, "version_number": version,
                                              "dependencies": deps, "description": "d",
                                              "download_url": f"https://dl/{backend}/{ident}/{version}"}}).encode()
        raise OSError("404")

    def download(self, url, dest: Path):
        backend, ident = url.rsplit("/", 3)[1:3]
        dest.write_bytes(self.packages[(backend, ident)][2])


@pytest.fixture
def site():
    return FakeSite()


@pytest.fixture
def profile(tmp_path):
    return ProfileStore(tmp_path / "profiles").create("Test")


def test_parse_ref():
    assert parse_ref("Azumatt-AzuCraftyBoxes") == (None, "Azumatt-AzuCraftyBoxes")
    assert parse_ref("Azumatt-AzuCraftyBoxes-1.2.3") == (None, "Azumatt-AzuCraftyBoxes")
    assert parse_ref("https://thunderstore.io/c/valheim/p/ValheimModding/Jotunn/") == ("thunderstore", "ValheimModding-Jotunn")
    assert parse_ref("https://valheim.hexium.gg/mods/Someone/Thing") == ("hexium", "Someone-Thing")
    with pytest.raises(ModInstallError):
        parse_ref("not a mod")


def test_lookup_falls_back_to_hexium(site):
    site.add("A-B", "1.0.0", backend="hexium")
    pkg = lookup(site.get_bytes, "A-B")
    assert pkg.backend == "hexium" and pkg.version == "1.0.0"
    with pytest.raises(ModInstallError):
        lookup(site.get_bytes, "No-Such")


def test_install_with_dependencies_then_update(site, profile):
    site.add("ValheimModding-Jotunn", "2.30.0")
    site.add("Me-Thing", "1.0.0", deps=["denikson-BepInExPack_Valheim-5.4.2333", "ValheimModding-Jotunn-2.20.0"],
             files={"plugins/Thing.dll": "v1", "config/thing.cfg": "default"})
    site.add(BEPINEX_PACK, "5.4.2333", data=pack_zip())
    plan = plan_install(profile, [lookup(site.get_bytes, "Me-Thing")], site.get_bytes)
    assert [p.ident for p in plan.packages] == ["Me-Thing", BEPINEX_PACK, "ValheimModding-Jotunn"]
    assert not plan.problems
    changes = install(profile, plan.packages, site.download)
    assert len(changes) >= 3
    assert profile.has_bepinex() and (profile.path / "winhttp.dll").is_file()
    assert (profile.path / "BepInEx/plugins/Me-Thing/Thing.dll").read_text() == "v1"
    assert (profile.path / "BepInEx/plugins/Me-Thing/manifest.json").is_file()
    versions = {r.ident: r.version for r in profile.records()}
    assert versions == {"Me-Thing": "1.0.0", BEPINEX_PACK: "5.4.2333", "ValheimModding-Jotunn": "2.30.0"}
    # the pack shows up with its version and isn't "untracked"
    views = {m.ident: m for m in profile.mods()}
    assert views[BEPINEX_PACK].tracked and views[BEPINEX_PACK].has_icon is False

    # user edits the config; update keeps it and drops files the new version no longer has
    (profile.path / "BepInEx/config/thing.cfg").write_text("mine")
    (profile.path / "BepInEx/plugins/Me-Thing/old_extra.dll").write_text("old")
    site.add("Me-Thing", "1.1.0", deps=["ValheimModding-Jotunn-2.20.0"],
             files={"plugins/Thing.dll": "v2", "config/thing.cfg": "new default"})
    ups = check_updates(profile, site.get_bytes)
    assert [(u["ident"], u["latest"]) for u in ups] == [("Me-Thing", "1.1.0")]
    plan = plan_install(profile, [lookup(site.get_bytes, "Me-Thing", "thunderstore")], site.get_bytes)
    assert [p.ident for p in plan.packages] == ["Me-Thing"]  # Jotunn 2.30 already satisfies 2.20
    install(profile, plan.packages, site.download)
    assert (profile.path / "BepInEx/plugins/Me-Thing/Thing.dll").read_text() == "v2"
    assert not (profile.path / "BepInEx/plugins/Me-Thing/old_extra.dll").exists()
    assert (profile.path / "BepInEx/config/thing.cfg").read_text() == "mine"
    backups = list((Path(__import__("os").environ["LYNX_HOME"]) / "mod-backups" / "Test").iterdir())
    assert any((b / "BepInEx/plugins/Me-Thing/old_extra.dll").is_file() for b in backups)


def test_dependency_too_old_everywhere_is_a_problem(site, profile):
    site.add("A-Dep", "1.0.0")
    site.add("A-Mod", "1.0.0", deps=["A-Dep-2.0.0"])
    plan = plan_install(profile, [lookup(site.get_bytes, "A-Mod")], site.get_bytes)
    assert [p.ident for p in plan.packages] == ["A-Mod"]
    assert "newest is 1.0.0" in plan.problems[0]


def test_bad_download_changes_nothing(site, profile):
    site.add("A-Mod", "1.0.0")
    install(profile, [lookup(site.get_bytes, "A-Mod")], site.download)
    site.add("A-Mod", "2.0.0")
    site.add("A-Broken", "1.0.0", data=b"not a zip")
    with pytest.raises(Exception):
        install(profile, [lookup(site.get_bytes, "A-Mod"), lookup(site.get_bytes, "A-Broken")], site.download)
    assert (profile.path / "BepInEx/plugins/A-Mod/Mod.dll").read_text() == "Mod 1.0.0"
    assert {r.ident: r.version for r in profile.records()} == {"A-Mod": "1.0.0"}


def test_uninstall_dependents_and_orphans(site, profile):
    site.add("A-Lib", "1.0.0")
    site.add("A-Mod", "1.0.0", deps=["A-Lib-1.0.0"])
    site.add("A-Other", "1.0.0")
    install(profile, plan_install(profile, [lookup(site.get_bytes, "A-Mod"), lookup(site.get_bytes, "A-Other")],
                                  site.get_bytes).packages, site.download)
    assert dependents(profile, "A-Lib") == ["A-Mod"]
    assert orphans_after_removing(profile, "A-Mod") == ["A-Lib"]
    uninstall(profile, ["A-Mod", "A-Lib"])
    assert [r.ident for r in profile.records()] == ["A-Other"]
    assert not (profile.path / "BepInEx/plugins/A-Mod").exists()
    with pytest.raises(ModInstallError):
        uninstall(profile, [BEPINEX_PACK])


def test_enable_disable_renames_dlls(site, profile):
    site.add("A-Mod", "1.0.0", files={"plugins/Mod.dll": "x", "plugins/readme.txt": "r"})
    install(profile, [lookup(site.get_bytes, "A-Mod")], site.download)
    n = len([f for f in (profile.path / "BepInEx/plugins/A-Mod").iterdir()])
    assert set_enabled(profile, "A-Mod", False) == n  # every file, like Gale
    assert (profile.path / "BepInEx/plugins/A-Mod/Mod.dll.old").is_file()
    assert (profile.path / "BepInEx/plugins/A-Mod/readme.txt.old").is_file()
    assert profile.records()[0].enabled is False
    views = {m.ident: m for m in profile.mods()}
    assert views["A-Mod"].has_icon and views["A-Mod"].version == "1.0.0"  # icon.png.old still found
    assert profile.mod_manifest("A-Mod")["version_number"] == "1.0.0"
    assert check_updates(profile, site.get_bytes) == []  # disabled mods aren't checked
    assert set_enabled(profile, "A-Mod", True) == n
    assert (profile.path / "BepInEx/plugins/A-Mod/Mod.dll").is_file()
    assert not list((profile.path / "BepInEx/plugins/A-Mod").glob("*.old"))


def test_read_zip_owner(tmp_path, profile):
    z = tmp_path / "m.zip"
    z.write_bytes(mod_zip("LynxShredder", "1.0.1"))
    assert read_zip(z, profile).ident == "Local-LynxShredder"
    assert read_zip(z, profile, "Lincthra").ident == "Lincthra-LynxShredder"
    profile.set_records([ModRecord("Lincthra-LynxShredder", "1.0.0", None)])
    profile.save()
    assert read_zip(z, profile).ident == "Lincthra-LynxShredder"  # an earlier build keeps its owner
    z.write_bytes(mod_zip("LynxShredder", "1.0.1", author="Someone"))
    assert read_zip(z, profile).ident == "Someone-LynxShredder"
    bad = tmp_path / "bad.zip"
    bad.write_bytes(b"nope")
    with pytest.raises(ModInstallError):
        read_zip(bad, profile)


def test_local_zip_install_and_rebuild(tmp_path, site, profile):
    z = tmp_path / "m.zip"
    z.write_bytes(mod_zip("LynxShredder", "1.0.0"))
    pkg = read_zip(z, profile, "Lincthra")
    install(profile, plan_install(profile, [pkg], site.get_bytes).packages, site.download)
    z.write_bytes(mod_zip("LynxShredder", "1.0.1"))
    changes = install(profile, [read_zip(z, profile)], site.download)
    assert changes == ["LynxShredder: 1.0.0 → 1.0.1"]
    assert (profile.path / "BepInEx/plugins/Lincthra-LynxShredder/LynxShredder.dll").read_text() == "LynxShredder 1.0.1"
    [r] = profile.records()
    assert r.backend is None and r.version == "1.0.1"


def test_same_name_files_in_flattened_folders_install(site, profile):
    # aetuss-IslandsOfValheim 2.3.3: no plugins/ folder, two translation files with one name.
    # Gale flattens both to the mod's plugins folder and the later one wins; installing used to
    # crash moving the same staged file twice.
    files = {"IslandsOfValheim.dll": "dll",
             "Translations/English/IslandsOfValheim.json": "english",
             "Translations/Turkish/IslandsOfValheim.json": "turkish"}
    site.add("aetuss-IslandsOfValheim", "2.3.3", files=files)
    pkg = lookup(site.get_bytes, "aetuss-IslandsOfValheim")
    assert install(profile, [pkg], site.download) == ["IslandsOfValheim 2.3.3 installed"]
    folder = profile.path / "BepInEx/plugins/aetuss-IslandsOfValheim"
    assert (folder / "IslandsOfValheim.json").read_text() == "turkish"
    assert (folder / "IslandsOfValheim.dll").read_text() == "dll"
