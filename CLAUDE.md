# Lynx Mod Launcher

Python launcher (and admin-side manager) that keeps friends' Valheim installs in
sync with Michael's published modpack. Repo: lincthra/lynx-mod-launcher. The
modpack itself is published to the separate repo lincthra/valheim-modpack
(GitHub releases). "Pridelands" was just a nickname for one playthrough, so
never hardcode playthrough names; it must be reusable across playthroughs.

## What it does
- ONE app (since the single-app work): a local Python server plus a web page shown in
  its own window (tkinter is used only for the borderless launch splash, lynxlauncher/splash.py, which falls back to the in-page dialog). It opens in the Simple view (the friends' launcher):
  fetches manifest.json (path, size, SHA-256) over HTTPS, syncs a launcher-owned
  profile, points BepInEx doorstop at it, and launches Valheim. Install once,
  click Launch, always in sync. Supports Windows, native Linux and Proton. A gear
  icon opens Settings ("Opens in" Simple/Advanced); Advanced is the manager below.
- Publisher CLI: hashes the source profile, uploads files as GitHub release
  assets (objects-* releases), then the manifest.
- Server tools (Michael's PC): server status line, publish, server update, and
  restart-when-empty / restart-now through a restricted Pelican "lynx-restart"
  subuser API key.
- Mod update notices live in the Advanced view's Updates tab (the old Gale-based
  notice in the launcher window is gone).
- Advanced view (the Lynx Mod Manager, v0.3.x): web UI, Python backend, a Gale
  replacement for Michael's admin side. Browse, install, uninstall, edit configs,
  manage profiles, publish. Reached from his phone over Tailscale.

## Layout and commands
- Package: lynxlauncher/ (launcher_api.py, manager_server.py, modupdates.py, publisher.py, ...). Tests in
  tests/ (pytest); tests/fake_gh.py stands in for the gh CLI, including GitHub's
  rejection of zero-byte assets.
- Run tests: python3 -m pytest -q
- Install locally: pipx install --force .
- Publish: python -m lynxlauncher.publisher
- Run the client against a manifest: lynx-launcher --manifest-url <url>
  --data-dir ~/lynx-test/client
- Releases: pushing a tag like v0.3.x triggers GitHub Actions to build the
  Windows and Linux executables with PyInstaller. The MANIFEST_URL Actions
  variable holds the manifest location.
- Runtime paths on Linux: ~/.local/share/lynx-mod-launcher/profile/ (the
  launcher-owned BepInEx profile, including BepInEx/LogOutput.log) and
  ~/.local/share/lynx-mod-launcher/logs/launcher.log.
- Repo on this machine: ~/projects/Valheim/LynxModLauncher.
- The app: entry point launcher_app.main (scripts `lynx-launcher` and `lynx-manager`
  are the same thing; `--lynx-manager` on the frozen exe too). manager_app.run_app
  starts the server, then a pywebview / Chromium app-mode / default-browser window
  (--no-window just serves). Server and JSON API: manager_server.py (manager) and
  launcher_api.py (/api/launcher/*: sync, launch, settings, self-update,
  diagnostics). UI is one page: assets/manager.html with a Simple and an Advanced
  view (plus login.html). The page is read once per process. The app quits a few
  minutes after its page is gone; a self-update restarts it in place (exec) with the
  same port and token so the open window reconnects.
- Version: not hardcoded. setuptools-scm derives it from the latest git tag
  (`git describe --tags`; v0.3.5 when this was written), and CI stamps the tag
  into lynxlauncher/__init__.py for built executables. Bump by tagging.
- Two installs on Michael's PC: the frozen app (~/Desktop/LynxModLauncher-linux)
  self-updates from tagged releases only; the pipx install (lynx-launcher,
  lynx-manager, lynx-publish, used by his desktop shortcuts) never does. Both are
  the same app; a newer version replaces an older running one. After manager or
  publisher changes, rerun `pipx install --force .`. Master pushes build but
  don't release; the release job runs only on v* tags.

## Release channels
- Push to master = CI builds the exes and replaces the public rolling pre-release `dev`
  (Test channel). Tag `v*` = stable release, the only thing friends' installs follow.
  Pushing master still reaches the public (test channel only): ask before pushing, and
  before tagging. Master builds default to the Test channel, tag builds to Stable.
- The Simple view's target setting is `simple_target` ("pack:<id>" / "profile:<name>"),
  built for several subscribed packs; only one pack (id "default") exists until stage 3.

## Advanced/Simple shared behavior
- ONE launch flow: the page's launchFlow(name, profile) serves both views (launcher/launch-check and
  launcher/launch; Advanced adds {profile}). Change prompts/splash there, never per view. The offline prompt
  uses the status the page already has (no fresh probe) and rechecks while open, launching once the server is up.
- Settings "Loads" = a published pack (simple_target "") or one of his profiles. A pack target means Advanced
  opens the profile that publishes that pack. Don't assume the pack name is a profile name.
- A profile only checks a server it owns: its own publish settings, its .lynx/server.json, or (legacy) the profile publish.toml points at. Never fall back to the global publish.toml for other profiles (ManagerApp._server_target).
- Publish & server is per profile: a button in the profile action row swaps the mod frame for the publish frame
  (Actions / Settings tabs; no tabs until the profile has its own publish settings). Server status is always
  fetched in the background (publish?status=0 then publish-status), never blocking the page.

## Window and testing notes
- The app window is a Chromium-family `--app` window; Michael's default browser is Vivaldi, which
  resizes app windows just after opening, ignores --class on Wayland (app_id is
  `<browser>-127.0.0.1__-Default`) and remembers sizes. The page sizes the window itself
  (fitWindow in manager.html head); the menu entry's StartupWMClass matches the Wayland id.
- To check real window behavior: run a scratch app (`LYNX_HOME`, `--no-window --port`), open it with
  `vivaldi-stable --app=URL --user-data-dir=<scratch> --remote-debugging-port=N`, and read bounds over CDP
  (Browser.getWindowForTarget); `kdotool` gives window class/pid; `spectacle -a -b -n -o f.png` screenshots.
  Never `pkill -f` a pattern that is in your own command line; kill by pid.
- Tests must pass on Windows CI: write paths into TOML with `.as_posix()`, skip unix-mode asserts on nt.
- Pushing master publishes a public test build (the `dev` pre-release); ask first, then watch the run
  (`gh run watch`) and check `gh release list` still shows the last tag as Latest.

## Rules (Michael's decisions)
- NEVER automate restarting the Valheim server. No auto stop/start in the
  publisher or shortcuts. He often delays restarts until nobody is playing.
  Restart only on his explicit command, or through the opt-in "restart when
  empty" check he asked for (every ~5 minutes, only once nobody is in game).
- Publishing, pushing tags, and anything that reaches the server or friends'
  installs are real-world actions: ask before running them.
- Never write API keys, tokens or the Pelican subuser key into the repo, logs,
  commits or CLAUDE.md. Use environment variables or local config outside git.
- Python stays the backend. Keep Windows and Linux support. The mod-manager
  features (Advanced view) ship in the same app for everyone; it opens in Simple
  unless the player changes it in Settings (decided 2026-12-11, replacing the old
  "no mod-manager features in the friends' client" rule).
- Don't make design choices that would block making this downloadable by other
  people later (for example a web UI that only works for one person's setup).
- Keep personal configs out of syncs (the launcher keeps a list of them).
- Empty files are not uploaded (GitHub rejects zero-byte assets). The manifest
  still lists them and the client creates them locally.
- Package file layout copies Gale's exactly (modinstall.map_file): files outside a known
  BepInEx folder are flattened into plugins/<ident>/, the later same-named file wins.
  Before changing the layout, check what Gale really did in
  ~/.local/share/com.kesomannen.gale/valheim/profiles/<profile>/ (Gale rewrites
  manifest.json, so that file always differs).
- Gale mixes mods from Hexium and Thunderstore; his own mods are on both, with
  Hexium favored and updated more often.
- Windows behavior has had little real-world testing: label any Windows fix
  "not tested on Windows yet".

## Future goals (not started, do not build unasked)
Full picture: Lynx.Mod.Manager.roadmap.png in the repo root ("from one group to anyone").
NEXT (moved up 2026-12-11, ahead of stage 1 steps 2-4): ONE app. The launcher (friends'
client, "Simple") and the manager ("Advanced") become two views of a single program, so a
stale launcher can never open an old manager. Stage 1 steps 1 (per-profile publish
settings) is built; its steps 2-4 wait until the single app is done. Plan first.
Four stages, each usable on its own; the order matters:
1. Foundation: per-profile publishing (own target, server, status line); storage
   backends (GitHub releases, S3-style R2/B2, SFTP to own server, a folder); server
   adapters per profile (mod upload, player count, restart); settings move from
   publish.toml into each profile.
2. Trust (before outsiders use it): manifest v2 lists site mods as Owner-Name@version
   and the launcher downloads them from Thunderstore/Hexium itself (the fix that
   matters most: today the pack ships every file, DLLs included); mods not from a site
   are named and approved by the player on every change; only BepInEx/ files plus
   doorstop files from the real BepInExPack; signed manifests (invite link carries the
   manager's key).
3. Players: Simple/Advanced modes in one app; subscribed profiles locked but personal
   configs (keybinds, UI) kept; lml:// invites + https invite page + QR codes;
   two-click subscribe with trust warning; profile page shows server status/players
   (Launch "wait for the server?" is DONE, unreleased after v0.3.7).
4. More games: game definitions (Steam app, exe, BepInExPack name, communities);
   log readers per loader (BepInEx 5, BepInEx 6, MelonLoader); unknown log format
   falls back to a plain "starting..." screen; Hexium as a source for every game.
Anytime: "Test store", a folder on his PC as a mod source beside Thunderstore/Hexium
(Thunderstore-style zips or unpacked builds; "update" when version or file changes;
optional refresh on Launch; tagged "test build", never published unless he says so).
Server hosts: Pelican/Pterodactyl done (SFTP upload, Steam query, client-API restart);
Nitrado, AMP, G-Portal/others later. Player count is the same Steam query on any host.
Open questions (his to decide): where invite pages live; allow personal client-only
add-ons in locked profiles; which server host to add after Pelican.

## Working style
- Michael reads python. After every task, give a plain-English summary of
  what changed and what to test. Commit before and after each change.
- Real fixes, not guesses; say what was and wasn't tested.
- Plan first for anything bigger than a quick fix, and don't start building
  until he says "go".
- Record decisions and failed approaches in DECISIONS.md (see ~/.claude/CLAUDE.md
  and the Valheim notes for the convention).
