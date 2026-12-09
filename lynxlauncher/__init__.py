"""Lynx Mod Launcher: keeps friends' Valheim mods in sync with a published folder."""

__version__ = "0.0.0"  # CI stamps the release tag here for built launchers (scripts/set_build_info.py)
if __version__ == "0.0.0":  # an install from the repo (pipx): the version setuptools-scm worked out from git
    try:
        from importlib.metadata import version as _dist_version

        __version__ = _dist_version("lynx-mod-launcher")
    except Exception:  # noqa: BLE001 - running straight from a checkout
        pass
APP_NAME = "Lynx Mod Launcher"
VALHEIM_APPID = "892970"
