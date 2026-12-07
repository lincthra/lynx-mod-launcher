"""Read and edit BepInEx config files without disturbing anything but the values changed.

A BepInEx .cfg looks like:

    ## Settings file was created by plugin Jotunn v2.30.2
    ## Plugin GUID: com.jotunn.jotunn

    [Section]

    ## What the setting does
    # Setting type: Boolean
    # Default value: true
    # Acceptable values: A, B, C            (enums; flags enums also say "Multiple values…")
    # Acceptable value range: From 0 to 100
    Key = value

Editing rewrites only the "value" part of the changed "Key = value" lines; comments, blank
lines, order and line endings stay exactly as they were. Other files in BepInEx/config
(json, yaml, txt…) are edited as plain text.
"""

from __future__ import annotations

import os
import re
import shutil
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

CONFIG_DIR = "BepInEx/config"
MAX_EDIT_BYTES = 2 * 1024 * 1024
TEXT_EXTS = {".cfg", ".json", ".yml", ".yaml", ".txt", ".ini", ".toml", ".xml", ".csv", ".md", ".conf", ".properties"}

_SECTION = re.compile(r"^\s*\[(?P<name>[^\]]*)\]\s*$")
_ENTRY = re.compile(r"^(?P<key>[^=#;\[][^=]*?)\s*=\s?(?P<value>.*?)\s*$")


class ConfigError(Exception):
    pass


@dataclass
class Entry:
    section: str
    key: str
    value: str
    line: int                      # index into the file's lines
    description: str = ""
    type: str = ""                 # Boolean, Int32, Single, String, an enum's name, KeyboardShortcut…
    default: str | None = None
    choices: list[str] = field(default_factory=list)
    flags: bool = False            # enum where several values can be combined with ", "
    min: float | None = None
    max: float | None = None

    @property
    def kind(self) -> str:
        t = self.type.lower()
        if t == "boolean":
            return "bool"
        if self.choices:
            return "flags" if self.flags else "enum"
        if t in ("int32", "int64", "int16", "byte", "uint32", "uint16", "uint64", "sbyte"):
            return "int"
        if t in ("single", "double", "decimal"):
            return "float"
        return "text"


@dataclass
class Parsed:
    header: list[str]
    sections: list[dict]           # [{"name", "entries": [Entry as dict + kind]}]


def parse(text: str) -> Parsed:
    lines = text.splitlines()
    header: list[str] = []
    sections: list[dict] = []
    current: dict | None = None
    pending: list[str] = []        # comment lines since the last entry
    for i, raw in enumerate(lines):
        s = raw.strip()
        m = _SECTION.match(raw)
        if m:
            current = {"name": m["name"], "entries": []}
            sections.append(current)
            pending = []
            continue
        if s.startswith("#") or s.startswith(";"):
            if current is None and s.startswith("##"):
                header.append(s.lstrip("#").strip())
            else:
                pending.append(s)
            continue
        if not s:
            continue
        em = _ENTRY.match(raw)
        if em and current is not None:
            e = Entry(current["name"], em["key"].strip(), em["value"], i)
            desc: list[str] = []
            for c in pending:
                body = c.lstrip("#;").strip()
                if c.startswith("##"):
                    desc.append(body)
                elif body.startswith("Setting type:"):
                    e.type = body.split(":", 1)[1].strip()
                elif body.startswith("Default value:"):
                    e.default = body.split(":", 1)[1].strip()
                elif body.startswith("Acceptable values:"):
                    e.choices = [v.strip() for v in body.split(":", 1)[1].split(",") if v.strip()]
                elif body.startswith("Multiple values can be set"):
                    e.flags = True
                elif body.startswith("Acceptable value range:"):
                    rm = re.search(r"From\s+(\S+)\s+to\s+(\S+)", body)
                    if rm:
                        try:
                            e.min, e.max = float(rm.group(1)), float(rm.group(2))
                        except ValueError:
                            pass
            e.description = "\n".join(desc)
            current["entries"].append({**asdict(e), "kind": e.kind})
        pending = []
    return Parsed(header, sections)


def _newline(text: str) -> str:
    return "\r\n" if "\r\n" in text else "\n"


def set_values(text: str, changes: dict[tuple[str, str], str]) -> str:
    """Return text with the given (section, key) -> value changes applied."""
    nl = _newline(text)
    trailing = text.endswith(("\n", "\r"))
    lines = text.splitlines()
    parsed = parse(text)
    where = {(sec["name"], e["key"]): e["line"] for sec in parsed.sections for e in sec["entries"]}
    for (section, key), value in changes.items():
        if (section, key) not in where:
            raise ConfigError(f"[{section}] {key} isn't in this file.")
        value = str(value)
        if "\n" in value or "\r" in value:
            raise ConfigError(f"[{section}] {key}: values can't contain line breaks.")
        i = where[(section, key)]
        em = _ENTRY.match(lines[i])
        lines[i] = f"{em['key'].strip()} = {value}" if em else lines[i]
    out = nl.join(lines)
    return out + nl if trailing else out


# -- files in a profile -------------------------------------------------------------------------

def config_root(profile_dir: Path) -> Path:
    return Path(profile_dir) / CONFIG_DIR


def safe_path(profile_dir: Path, rel: str) -> Path:
    root = config_root(profile_dir).resolve()
    rel = (rel or "").replace("\\", "/").strip("/")
    if not rel or any(p in ("", ".", "..") for p in rel.split("/")):
        raise ConfigError("Bad file path.")
    p = (root / rel).resolve()
    if root not in p.parents:
        raise ConfigError("That file isn't in BepInEx/config.")
    return p


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


def list_files(profile_dir: Path, mods: list[tuple[str, str]]) -> list[dict]:
    """Config files with the mod each probably belongs to. mods: [(ident, display name)]."""
    root = config_root(profile_dir)
    if not root.is_dir():
        return []
    keys = sorted(((_norm(ident.partition("-")[2]), ident, name) for ident, name in mods if len(ident) > 3),
                  key=lambda k: -len(k[0]))
    out = []
    for dirpath, dirs, names in os.walk(root):
        dirs.sort()
        for n in sorted(names):
            p = Path(dirpath) / n
            rel = p.relative_to(root).as_posix()
            if n.endswith((".old", ".bak", ".lynx-tmp")) or p.suffix.lower() not in TEXT_EXTS:
                continue
            st = p.stat()
            hay = _norm(rel)
            match = next(((ident, name) for k, ident, name in keys if k and len(k) >= 4 and k in hay), None)
            out.append({"path": rel, "size": st.st_size, "mtime": int(st.st_mtime), "cfg": p.suffix.lower() == ".cfg",
                        "mod": match[0] if match else None, "mod_name": match[1] if match else None})
    return out


def read(profile_dir: Path, rel: str) -> dict:
    p = safe_path(profile_dir, rel)
    if not p.is_file():
        raise ConfigError("That file doesn't exist.")
    if p.stat().st_size > MAX_EDIT_BYTES:
        raise ConfigError("That file is too big to edit here.")
    try:
        text = p.read_bytes().decode("utf-8-sig")
    except UnicodeDecodeError as e:
        raise ConfigError("That file isn't text.") from e
    out = {"path": rel, "text": text, "mtime": int(p.stat().st_mtime), "cfg": p.suffix.lower() == ".cfg"}
    if out["cfg"]:
        parsed = parse(text)
        out["header"], out["sections"] = parsed.header, parsed.sections
    return out


def write(profile_dir: Path, rel: str, *, values: dict[tuple[str, str], str] | None = None,
          text: str | None = None, backup_dir: Path | None = None) -> str:
    """Save values (cfg) or the whole text. Keeps the previous file in backup_dir."""
    current = read(profile_dir, rel)["text"]
    if values is not None:
        new = set_values(current, values)
    elif text is not None:
        new = text
    else:
        raise ConfigError("Nothing to save.")
    if new == current:
        return current
    p = safe_path(profile_dir, rel)
    if backup_dir is not None:
        dst = backup_dir / time.strftime("%Y%m%d-%H%M%S") / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(p, dst)
    bom = p.read_bytes()[:3] == b"\xef\xbb\xbf"  # BepInEx writes one: keep it
    tmp = p.with_name(p.name + ".lynx-tmp")
    with open(tmp, "w", encoding="utf-8-sig" if bom else "utf-8", newline="") as f:
        f.write(new)
    os.replace(tmp, p)
    return new
