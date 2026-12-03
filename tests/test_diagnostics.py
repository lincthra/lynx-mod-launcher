import json
import zipfile
from types import SimpleNamespace

from lynxlauncher import diagnostics
from lynxlauncher.manifest import FileEntry, Manifest

from .conftest import write


def test_diagnostics_zip_has_logs_and_file_report_but_no_config_contents(tmp_path):
    profile = tmp_path / "profile"
    write(profile, "BepInEx/plugins/A/A.dll", b"aaa")
    write(profile, "BepInEx/config/AutoServerPassword/passwords.json", '{"secret": "hunter2"}')
    write(profile, "BepInEx/config/extra.cfg", "x")
    write(profile, "BepInEx/LogOutput.log", "[Info   :   BepInEx] Loading [A 1.0]\n")
    import hashlib

    good = hashlib.sha256(b"aaa").hexdigest()
    m = Manifest("Pack", "v1", [FileEntry("BepInEx/plugins/A/A.dll", 3, good),
                                FileEntry("BepInEx/plugins/B/B.dll", 5, "f" * 64)])
    write(profile, ".lynx/manifest.json", m.to_json())
    write(profile, ".lynx/installed.json", json.dumps({"BepInEx/plugins/A/A.dll": good}))
    log = write(tmp_path / "logs", "launcher.log", "synced\n")
    core = SimpleNamespace(profile_dir=profile, manifest_url="https://x/manifest.json",
                           settings=SimpleNamespace(game_dir="", launch_mode="auto"))
    z = diagnostics.save(core, log, "BFP Atlantica: online, 0/10 players", out_dir=tmp_path / "Desktop")
    with zipfile.ZipFile(z) as zf:
        names = set(zf.namelist())
        assert {"summary.txt", "launcher.log", "LogOutput.log", "files.txt", "installed.json"} <= names
        files = zf.read("files.txt").decode()
        everything = b"".join(zf.read(n) for n in names).decode()
    assert "same" in files and "BepInEx/plugins/A/A.dll" in files
    assert "MISSING" in files and "BepInEx/plugins/B/B.dll" in files
    assert "extra" in files and "passwords.json" in files  # listed by name...
    assert "hunter2" not in everything  # ...but never its contents
    assert hashlib.sha256(b"{\"secret\": \"hunter2\"}").hexdigest() not in files  # not even a hash
    assert "Pack version v1" in everything and "online, 0/10" in everything
