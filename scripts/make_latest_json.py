"""CI helper: write latest.json (what installed launchers read to find a newer version).

usage: make_latest_json.py VERSION REPO TAG DIR
DIR holds LynxModLauncher.exe and LynxModLauncher-linux; their download URLs point at the release TAG.
"""
import hashlib
import json
import sys
from pathlib import Path

version, repo, tag, folder = sys.argv[1:5]
folder = Path(folder)


def asset(name):
    data = (folder / name).read_bytes()
    return {"url": f"https://github.com/{repo}/releases/download/{tag}/{name}",
            "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}


json.dump({"version": version.lstrip("v"),
           "assets": {"windows": asset("LynxModLauncher.exe"), "linux": asset("LynxModLauncher-linux")}},
          open(folder / "latest.json", "w"), indent=1)
print(f"wrote {folder / 'latest.json'} for {version}")
