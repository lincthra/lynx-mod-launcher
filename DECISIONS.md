# Decisions

- 2026-12-10: Version bumps are git tags only (setuptools-scm); v0.3.6 tagged with no code change to test the release + self-update pipeline.
- 2026-12-10: CI actions moved off Node 20 (checkout v7, setup-python v7, upload-artifact v7, download-artifact v8, action-gh-release v3); no input changes were needed.
- 2026-12-10: Self-update verified on Linux: Desktop exe went 0.3.5 -> 0.3.6 on open, SHA matched the release. Not tested on Windows yet.
- 2026-12-10: Michael: no release for CI-only changes; next tag goes out with the next larger change (first run of the new release step).
