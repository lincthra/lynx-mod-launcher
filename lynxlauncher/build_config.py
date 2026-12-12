# Baked into the launcher at build time. CI rewrites these lines with
# scripts/set_manifest_url.py (MANIFEST_URL repository variable) and scripts/set_build_info.py
# (the update addresses and default channel). At run time, --manifest-url / LYNX_MANIFEST_URL
# and LYNX_UPDATE_URL override them (handy for testing).
MANIFEST_URL = "https://github.com/OWNER/valheim-modpack/releases/download/manifest/manifest.json"
# Where the launcher looks for newer versions of itself (empty = never self-update).
# Stable channel: the latest tagged release. Test channel: the rolling "dev" pre-release.
UPDATE_URL = ""
TEST_UPDATE_URL = ""
# Which channel a fresh install follows ("stable" for tagged releases, "test" for master builds).
DEFAULT_CHANNEL = "stable"
