# Decisions

- 2026-12-10: Version bumps are git tags only (setuptools-scm); v0.3.6 tagged with no code change to test the release + self-update pipeline.
- 2026-12-10: CI actions moved off Node 20 (checkout v7, setup-python v7, upload-artifact v7, download-artifact v8, action-gh-release v3); no input changes were needed.
- 2026-12-10: Self-update verified on Linux: Desktop exe went 0.3.5 -> 0.3.6 on open, SHA matched the release. Not tested on Windows yet.
- 2026-12-10: Michael: no release for CI-only changes; next tag goes out with the next larger change (first run of the new release step).
- 2026-12-10: IslandsOfValheim install crash (FileNotFoundError) = two zip entries flattening to one path, staged file moved twice. Fix: dedupe the written list; map_file unchanged.
- 2026-12-10: Bug report said Gale keeps Translations/<lang>/; checked PridelandsPoV: Gale flattens to plugins/<ident>/IslandsOfValheim.json, Turkish (later entry) wins. Kept Gale's layout, not subfolder preservation (would change every root-level package and diverge from Gale).
- 2026-12-10: v0.3.7 tagged (IslandsOfValheim fix); first release run on the v7/v8/v3 actions succeeded: linux, exe and latest.json published.
- 2026-12-10: Michael confirmed IslandsOfValheim and OceanAdventures both install correctly on 0.3.7.
- 2026-12-10: Wrap-up: Gale-layout rule (flattening, check Gale's real profile first) added to CLAUDE.md.
- 2026-12-11: Toasts get a close X (all toasts via toast(); the job-progress toast is replaced by the done toast, so it has none). Unreleased until the next tag.
- 2026-12-11: Manager Launch (and Launch on PC) now does the launcher's offline-server prompt (Wait for the server / Start now / Cancel). Wait lives in the launch job (phase 'server', polls every 5s, no time limit like the launcher; Cancel via POST jobs/<id>/cancel). No server target known = launches straight away. Not tested in a real browser/game yet.
- 2026-12-11: Michael added Lynx.Mod.Manager.roadmap.png (4 stages: foundation, trust, players, more games). Summarised in CLAUDE.md Future goals; stage 2 manifest v2 (site mods by Owner-Name@version) is flagged as the fix that matters most. Still not started; plan before building.
- 2026-12-11: Stage 1 step 1 built: per-profile publish settings in profile.json (same keys as publish.toml; stable profile id; clone drops id+publish; no two profiles may share dest/server dest). Secrets (Pelican key) in ~/.config/lynx-mod-launcher/secrets/<id>.json 0600, after env var, before shared pelican.key. lynx-publish --manager-profile NAME. Profile with no settings: 'legacy' mode if publish.toml points at it (old behaviour), else 'none' (import or fill form). Old global /api/publish endpoints kept one release. Publish page form not tried in a browser yet (extension was offline). Steps 2-4 (status/restart per profile, server adapters, storage) not started.
