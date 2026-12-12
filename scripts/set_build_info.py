"""CI helper: stamp the version, the self-update addresses and the default channel into the package.

usage: set_build_info.py VERSION REPO CHANNEL
VERSION is what setuptools-scm reports: "0.3.8" on a tag, "0.3.8.dev14+g3ee6ad7" on a master build.
CHANNEL is the channel a fresh install follows: "stable" (tag builds) or "test" (master builds).
"""
import re
import sys
from pathlib import Path

root = Path(__file__).resolve().parent.parent
version, repo, channel = (sys.argv[1:] + ["", "", "stable"])[:3]
if channel not in ("stable", "test"):
    sys.exit(f"channel must be stable or test, not {channel!r}")

if re.fullmatch(r"v?\d+\.\d+\.\d+(\.dev\d+)?([-+].*)?", version or ""):
    init = root / "lynxlauncher" / "__init__.py"
    text = re.sub(r'^__version__ = .*$', f'__version__ = "{version.lstrip("v")}"', init.read_text("utf-8"), flags=re.M)
    init.write_text(text, "utf-8")
    print(f"version {version.lstrip('v')}")
else:
    print("not a version; keeping __version__")

if repo:
    cfg = root / "lynxlauncher" / "build_config.py"
    text = cfg.read_text("utf-8")
    base = f"https://github.com/{repo}/releases"
    for key, value in (("UPDATE_URL", f"{base}/latest/download/latest.json"),
                       ("TEST_UPDATE_URL", f"{base}/download/dev/latest.json"),
                       ("DEFAULT_CHANNEL", channel)):
        text, n = re.subn(rf'^{key} = .*$', f"{key} = {value!r}", text, flags=re.M)
        if n != 1:
            sys.exit(f"{key} line not found in build_config.py")
    cfg.write_text(text, "utf-8")
    print(f"update URLs for {repo}, default channel {channel}")
