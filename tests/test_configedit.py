import pytest

from lynxlauncher.configedit import ConfigError, list_files, parse, read, set_values, write

CFG = """## Settings file was created by plugin Jotunn v2.30.2\r
## Plugin GUID: com.jotunn.jotunn\r
\r
[General]\r
\r
## Show the mod list\r
# Setting type: Boolean\r
# Default value: true\r
ShowList = true\r
\r
## How loud\r
# Setting type: Single\r
# Default value: 0.5\r
# Acceptable value range: From 0 to 1\r
Volume = 0.25\r
\r
[Keys]\r
\r
## Which logs\r
# Setting type: LogLevel\r
# Default value: Warning, Error\r
# Acceptable values: None, Fatal, Error, Warning, Message, Info, Debug, All\r
# Multiple values can be set at the same time by separating them with , (e.g. Debug, Warning)\r
Levels = Warning, Error\r
\r
## Mode\r
# Setting type: Mode\r
# Default value: Fast\r
# Acceptable values: Fast, Slow\r
Mode = Slow\r
Name = a = b\r
"""


def test_parse_kinds_and_metadata():
    p = parse(CFG)
    assert p.header[1] == "Plugin GUID: com.jotunn.jotunn"
    gen, keys = p.sections
    show, vol = gen["entries"]
    assert (show["key"], show["value"], show["kind"], show["default"]) == ("ShowList", "true", "bool", "true")
    assert show["description"] == "Show the mod list"
    assert (vol["kind"], vol["min"], vol["max"]) == ("float", 0.0, 1.0)
    levels, mode, name = keys["entries"]
    assert levels["kind"] == "flags" and "Debug" in levels["choices"]
    assert mode["kind"] == "enum" and mode["value"] == "Slow"
    assert (name["key"], name["value"], name["kind"]) == ("Name", "a = b", "text")


def test_set_values_changes_only_those_lines():
    out = set_values(CFG, {("General", "Volume"): "0.8", ("Keys", "Mode"): "Fast"})
    old, new = CFG.split("\r\n"), out.split("\r\n")
    vol, mode = old.index("Volume = 0.25"), old.index("Mode = Slow")
    assert [i for i, (a, b) in enumerate(zip(old, new)) if a != b] == [vol, mode]
    assert new[vol] == "Volume = 0.8" and new[mode] == "Mode = Fast" and out.endswith("\r\n")
    with pytest.raises(ConfigError):
        set_values(CFG, {("General", "Nope"): "1"})
    with pytest.raises(ConfigError):
        set_values(CFG, {("General", "Volume"): "1\nEvil = 1"})


def test_files_read_write_and_safety(tmp_path):
    cfg = tmp_path / "BepInEx/config"
    cfg.mkdir(parents=True)
    (cfg / "com.jotunn.jotunn.cfg").write_bytes(b"\xef\xbb\xbf" + CFG.encode())
    (cfg / "Azumatt.AzuCraftyBoxes.yml").write_text("a: 1\n")
    (cfg / "sub").mkdir()
    (cfg / "sub/notes.txt").write_text("hi")
    (cfg / "image.png").write_bytes(b"\x89PNG")
    files = {f["path"]: f for f in list_files(tmp_path, [("ValheimModding-Jotunn", "Jotunn"), ("Azumatt-AzuCraftyBoxes", "AzuCraftyBoxes")])}
    assert set(files) == {"com.jotunn.jotunn.cfg", "Azumatt.AzuCraftyBoxes.yml", "sub/notes.txt"}
    assert files["com.jotunn.jotunn.cfg"]["mod"] == "ValheimModding-Jotunn"
    assert files["Azumatt.AzuCraftyBoxes.yml"]["mod_name"] == "AzuCraftyBoxes"
    data = read(tmp_path, "com.jotunn.jotunn.cfg")
    assert data["cfg"] and data["sections"][0]["name"] == "General"
    write(tmp_path, "com.jotunn.jotunn.cfg", values={("General", "ShowList"): "false"}, backup_dir=tmp_path / "bk")
    raw = (cfg / "com.jotunn.jotunn.cfg").read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf") and b"ShowList = false\r\n" in raw  # BOM and CRLF kept
    assert list((tmp_path / "bk").rglob("com.jotunn.jotunn.cfg"))  # old version backed up
    write(tmp_path, "sub/notes.txt", text="new")
    assert (cfg / "sub/notes.txt").read_text() == "new"
    for bad in ("../../etc/passwd", "/etc/passwd", "sub/../../x", ""):
        with pytest.raises(ConfigError):
            read(tmp_path, bad)
