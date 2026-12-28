# Lynx Mod Launcher

Keeps friends' Valheim mods identical to a Gale profile on your PC. Friends get one file:
open it, wait for "Updated N files" / "Up to date", click **Launch**.

## One app, two views

There is a single program. It opens in the **Simple** view (the launcher: update the mods,
see the server status, press Launch) for everyone. The gear icon opens Settings, where
**Opens in** picks which view it starts in, and **Advanced** is the mod manager (profiles,
mods, configs, publishing, phone access). The sidebar's **‹ Simple view** button and the
Simple view's **Advanced view ›** link switch for the current session.

- It shows in its own window (a Chromium-family browser in app mode, or pywebview if
  installed; otherwise a browser tab, in which case the app quits a few minutes after the
  tab is closed). There is no separate manager program: `lynx-manager` and `--lynx-manager`
  just start this app.
- It updates itself when it starts (see below) and restarts into the new version; the open
  window reconnects by itself.
- One instance at a time: starting it again opens another window onto the running one.
- `--view simple|advanced` chooses the view for one run, `--no-window` runs only the server
  (phone access), `--data-dir` moves all of its files.

```
 Gale profile (any name)  ──lynx-publish──►  GitHub Releases (public repo)   ──►  LynxModLauncher (friends)
  real DLLs + configs                         manifest  +  every file by hash        own mod folder → doorstop → Valheim
                          └─(optional) --server──►  Pelican Valheim server  BepInEx/plugins + patchers
```

The publisher uploads the actual files from your Gale profile folder: every DLL, asset
bundle and config. `manifest.json` is only the index (path, size, SHA-256) that tells the
launcher which of them it's missing. Nothing is fetched from Thunderstore, so the
published copy is the source of truth.

## Storage: GitHub Releases (recommended) or your own web server

`dest = "github:OWNER/REPO"` stores everything as release assets on a **public** repo:

- Each file is an asset named by its SHA-256, spread over 16 releases (`objects-0` … `objects-f`).
  That stays well under GitHub's 1000-assets-per-release limit.
- `manifest.json` lives in the `manifest` release. It's replaced last, after all files are up.
- Republishing uploads only files whose content changed. `--prune` deletes assets that are
  no longer used.
- The launcher's manifest URL is `https://github.com/OWNER/REPO/releases/download/manifest/manifest.json`.
  The publisher prints it after each run.

Notes:
- The repo needs one commit (e.g. a README) before releases can be created.
- Release downloads have no API rate limit, so friends don't need GitHub accounts.
- Private repos aren't supported, because the launcher would need a token. Public means
  anyone with the repo name can download the mod DLLs.
- Use `gh` on CachyOS: `sudo pacman -S github-cli && gh auth login`.

You can still use a folder served by your own web server (`dest = "/srv/www/modpack"`), or
one reached over rsync/SSH (`dest = "user@host:/srv/www/modpack"`).

## What the launcher changes on a friend's PC

- **Mod folder:** the launcher's own, not Valheim's.
  - Windows: `%LOCALAPPDATA%\LynxModLauncher\profile`
  - Linux: `~/.local/share/lynx-mod-launcher/profile`
- **Update:**
  1. Compare files against the manifest. It checks sizes first and keeps a size+mtime hash
     cache, so normal launches are instant.
  2. Download what changed into a staging folder and check each file's SHA-256.
  3. Apply. Nothing in the mod folder changes unless **every** download checks out.
- **Deleting:**
  - `BepInEx/plugins`, `patchers` and `core` are mirrored exactly. Extra files there are removed.
  - Everywhere else, including `BepInEx/config`, the launcher only removes files it installed
    and you've since dropped from the pack. Files that mods create on the friend's PC are never
    touched (SeneaL-UI stats, QuickStackStore data, server passwords).
  - Files matching **keep** patterns are installed once, then left alone.
  - Outside those three mirrored folders, a file that changed on the friend's PC (usually a mod
    re-saving its .cfg at startup) is only replaced when you publish a new version of it.
- **Can't reach the server, or the update fails:** Launch still works with what's there.
- **Valheim folder:** it only gets `winhttp.dll` plus a `doorstop_config.ini` with doorstop
  **disabled**. Each launch enables doorstop and points it at the mod folder, so starting
  Valheim from Steam stays vanilla. Existing files there are backed up once as `*.lynx-bak`.
- **Log:** `…/logs/launcher.log`. The **Open logs** button opens the folder.

| Platform | How it launches |
|---|---|
| Windows | `steam.exe -applaunch 892970 --doorstop-enabled true --doorstop-target-assembly …\BepInEx\core\BepInEx.Preloader.dll` (`"launch_mode": "direct"` in `settings.json` runs `valheim.exe` directly) |
| Linux native | `valheim.x86_64` with `LD_PRELOAD=<mod folder>/libdoorstop.so` and doorstop env vars |
| Linux Proton | `steam -applaunch 892970` with `Z:\…` paths. Steam's launch options need `WINEDLLOVERRIDES="winhttp=n,b" %command%`, which the launcher checks for and offers to copy. |

Steam is found via the Windows registry, `~/.steam`, `~/.local/share/Steam`, Flatpak or
Snap, then `libraryfolders.vdf`. If that fails, the launcher asks for the folder once.

### After clicking Launch

The launcher turns into a borderless splash screen (animated lynx, dark theme) that follows BepInEx's
`LogOutput.log`, so you see "Waiting for Steam…", then "Loading mods… 23 of 60" with the
current mod's name. It closes once BepInEx reports "Chainloader startup complete".
- **Progress bar:** the mod count comes from the previous launch.
- **Nothing happening:** after 90 seconds without any sign of Valheim it says so, and keeps watching.
- **Buttons:** "Open game log" opens BepInEx's log folder, and "Close" dismisses the splash
  at any time. It never touches the game.

### Self-update

Every tagged release also publishes `latest.json` (version and SHA-256 for each exe). On start,
the launcher checks it. If there's a newer version, it downloads it, verifies the hash, swaps
the exe and restarts. Friends never re-download by hand. A failed or offline check is logged
and ignored.
- **Windows:** the old exe is renamed to `LynxModLauncher.exe.old` and deleted on the next start.
- **Channels:** every push to master builds real exes and replaces the rolling `dev`
  pre-release (not "latest", so the friends' update address never sees it). An app switched
  to **Test** in Settings → Updates follows `dev`; **Stable** (the default for tagged builds)
  only follows tagged releases. Test builds are public by design. Switching back to Stable
  keeps the build you have until the next release. Test builds are versioned
  `0.3.8.devN+g<commit>`, which sorts before `0.3.8`, so the release replaces them.
- **Opting out:** `"auto_update": "no"` in `settings.json`, or `--no-self-update`.
- **Running from source:** self-update is skipped.

Two copies never update at once: the second waits for the first (profile lock).

### Command line (testing, Wine)

```
LynxModLauncher --sync-only                 # update, no window
LynxModLauncher --headless --print-launch   # update and show the launch command without starting
  --manifest-url URL   --game-dir DIR   --data-dir DIR   --profile-dir DIR   -v
```
The env vars `LYNX_MANIFEST_URL` and `LYNX_HOME` work too.

## Publishing

```
pipx install .   # on CachyOS (pip refuses system-wide installs); or: python -m lynxlauncher.publisher
mkdir -p ~/.config/lynx-mod-launcher && cp publish.example.toml ~/.config/lynx-mod-launcher/publish.toml

lynx-publish --dry-run --list          # what would ship
lynx-publish                           # publish the profile named in the settings
lynx-publish --profile NextPlaythrough # publish a different Gale profile
lynx-publish --server                  # also mirror plugins and patchers to the Pelican server
lynx-publish --prune                   # also delete files no longer used
lynx-publish --server-only             # only update the Pelican server
lynx-publish --confirm                 # dry run first, then ask "Go ahead?"
```

A dry run lists exactly which files would be uploaded, or says everything is already published.

### Mod update check

On the PC with `~/.config/lynx-mod-launcher/publish.toml` (yours), the launcher checks the Gale
profile's mods against Thunderstore and Hexium and shows "N mod updates available in Gale" under
the buttons. Click it for the list. Friends never see this. `lynx-publish --check-updates` prints
the same list, and a normal publish mentions any updates at the end. Nothing is installed: update
in Gale, then publish. Versions come from Gale's `data.sqlite3` (each mod's own site; zip imports
are checked on both), falling back to `BepInEx/plugins/*/manifest.json`.

### Server updates and prerequisites

A server update only touches mods the server already has, so client-only mods stay off it.
The exception is a prerequisite: if a mod on the server lists another mod in its
`manifest.json` that the server lacks (an update added a new library, say), that one is added
too, and the output says so (`adding Owner-Name (needed by ...)`). Anything in the server's
exclude list is never added. A mod's `plugins` and `patchers` folders are treated as one mod.
Nothing is added if the server already has the same DLLs elsewhere (a copy placed by hand).

### Restarting the server once nobody's on

With a `[server.restart]` section (see publish.example.toml) and a Pelican client API key in
`~/.config/lynx-mod-launcher/pelican.key`, a server update that changed something ends with
"Restart the server once nobody's on? [y/N]". Yes starts a background job: every 5 minutes it
asks the server for its player count (Steam query on port 2457), and after 2 empty checks in a
row it sends Pelican a restart (same as the panel's button, so the world saves). It leaves an
offline server alone and gives up after 24 hours. `lynx-publish --restart-when-empty` starts one
any time; `--restart-status` and `--restart-cancel` check on it or call it off. The job runs on
this PC, so it stops if the PC shuts down.

### Updating mods without opening Gale

`lynx-publish --update-mods` (or Server tools → Mod updates → Update in Gale profile) updates
every enabled mod that has a newer release on Thunderstore or Hexium, straight in the Gale
profile, and records the new versions in Gale's database so Gale agrees next time it opens.
`--dry-run` / Check only lists them. Gale must be closed. Files go where Gale would put them;
config files are only added, never overwritten; disabled mods are skipped; an update that needs
a mod you don't have is skipped and named (install that one in Gale). The replaced folders and a
copy of Gale's database are kept in `~/.local/state/lynx-mod-launcher/mod-backups/` (last 5 runs).
Then publish and update the server as usual.

### Server status and Server tools

The Simple view shows a status line under its buttons: green "online, N/10 players" or red
"offline or starting up", checked every 20 seconds (every 5 for ten minutes after a restart).
Friends' launchers ask the address in `[launcher] status_query`, which travels in the manifest;
yours asks the LAN address from `[server.restart]`.

On the PC with your publish.toml, **Advanced → Publish & server** has the same tools: check/publish the
modpack, check mod updates, check/update the server's mods, and restart (when empty, now,
status, cancel), with the output shown in the window. It runs lynx-publish underneath, so
everything also lands in the usual publish logs. To ask for a PIN before it opens:
`lynx-publish --set-admin-pin` (enter nothing to remove it).

### Desktop shortcuts (Linux)

`scripts/install-shortcuts.sh` adds **Publish Modpack** (`--no-server --confirm`) and
**Update Valheim Server** (`--server-only --confirm`) to the app menu and the desktop.
Each opens a terminal, shows the dry run, asks before doing anything, and waits for Enter at
the end. Shortcuts start in your home folder, so the script links the project's `publish.toml` into
`~/.config/lynx-mod-launcher/`.

- The settings take a Gale **profile name**, looked up in
  `~/.local/share/com.kesomannen.gale/valheim/profiles/`. You can use `source = "/any/folder"` instead.
- Logs, `*.old`, `*.bak`, `BepInEx/cache` and Gale's metadata are never published.
- The example settings also exclude the per-character and per-world data and the server
  password found in the PridelandsPoV profile.
- **Secrets guard:** a file whose name looks like a password, token or key stops the publish
  until you exclude it or list it in `allow_secrets`.
- Every run writes a full log to `~/.local/state/lynx-mod-launcher/publish-logs/` (newest 30 kept): the complete file list and every rsync line. The terminal shows only a summary and real changes, and ends with the log's path.
- Close Gale and the game while publishing. If a file changes mid-publish, it stops.
- The server push leaves extra server files alone unless `delete = true`. Restart the server
  afterwards.

### Gale's shared files

Gale hard-links mod files from its download cache into every profile, so one file on disk
can belong to several profiles. If it gets rewritten in place, all of them change. Every
publish and Check compares each mod DLL in the profile with Gale's download of the version
Gale lists, and with other versions of that mod in the cache and in other profiles. When
something looks wrong it prints a WARNING and still publishes. To fix it: close Gale, delete
`cache/<Owner-Mod>/<version>` in Gale's data folder, and reinstall the mod in the profile.

## Mod manager (work in progress)

The Advanced view is the mod manager that will replace Gale. Phase 1 covers:

- **Profiles**: list, create, clone, rename and delete them. Deleted profiles go to
  `profiles-trash/` next to `profiles/` in the launcher's data folder.
- **Import from Gale**: copies a Gale profile once. Gale's copy isn't touched.
- **Mod list**: every mod with its version, description and icon. Mod folders that aren't
  in the list are flagged "untracked".
- **Launch**: starts the game with any profile, the same way the launcher does, and follows
  BepInEx's log to show which mod is loading, like the launcher's splash screen.
- **Add mods**: by Owner-Name or a Thunderstore/Hexium link. Dependencies that are missing
  or too old are added, and you confirm the list first. You can also install a
  Thunderstore-style zip you built. A newer build of the same mod replaces the old one and
  keeps its owner name.
- **Updates**: check every Thunderstore/Hexium mod and update the ones you tick.
- **Browse**: search all of Thunderstore and Hexium by name, author, description or
  category, sorted by downloads, last update, newest, rating or name. The catalogue is
  cached in `<data>/cache/` and refreshed in the background when it's over an hour old.
  Dropping a mod zip anywhere on the window installs it.
- **Enable/disable**: renames every file in the mod's folders to `<name>.old` and back,
  the same way Gale does.
- **Uninstall**: warns about mods that depend on it and offers to remove dependencies that
  nothing else needs. BepInExPack can't be removed or disabled.

- **Versions**: right-click a mod and choose "Install another version…" to roll back, or
  forward, to any version on its site. Choosing an older one pins the mod: update checks
  skip it until you unpin it (also in the right-click menu).
- **Configs**: the Configs tab lists every file in `BepInEx/config`, with the mod it
  probably belongs to. `.cfg` files open as settings with the right control for each:
  switches, dropdowns, checkboxes for flag lists, sliders for ranges. Each setting shows
  its description and default and can be reset. Only the changed lines are rewritten. Any
  file can also be edited as plain text. The previous version is kept in
  `mod-backups/<profile>/configs/`.
- **Publish & server**: the old Server tools window's actions (check,
  publish, server update and restarts), with the output shown live, and the same PIN if
  you set one. Each profile keeps its own publish settings (where the pack is stored, the
  game server, the status line, the Pelican panel), edited in the form on that page and
  stored in the profile's `profile.json`. Two profiles can't share a destination. The panel
  key is stored apart, in `~/.config/lynx-mod-launcher/secrets/`, never in the profile.
  "Import settings from publish.toml" copies the old file's settings into a profile once;
  `publish.toml` itself is left alone and still drives the command line and Server tools.
  Until a profile is imported, the profile `publish.toml` points at keeps working as before.
  Nothing is sent until you press Publish. From a terminal:
  `lynx-publish --manager-profile NAME`.

- **Phone access** (Settings): reach the manager from your phone over Tailscale. It's off
  until you set a password and switch it on. It then listens only on this computer's
  Tailscale address, on port 47823, so phones in your tailnet open
  `http://<tailscale-ip>:47823/` or the MagicDNS name and sign in. Sessions last 30 days,
  and five wrong passwords lock that address out for 10 minutes. A phone can do everything
  except actions on the PC's desktop (opening folders) and changing access settings.
  "Launch on PC" starts the game on the computer. Settings shows a QR code for each address,
  so you can scan it with the phone's camera. For an app in the phone's app drawer, give it
  HTTPS with `tailscale serve --bg --https=443 http://<tailscale-ip>:47823`. Settings then
  shows an HTTPS code, and Chrome can "Install app" from that page. With ufw, allow the port
  on the Tailscale interface:
  `sudo ufw allow in on tailscale0 to any port 47823 proto tcp`.
- **Keep running in the background** (Settings, Linux): a systemd user service runs
  `lynx-manager --no-window` at login and takes over when you close the window, so the
  phone keeps working.

Replaced and removed mod folders go to `<data>/mod-backups/<profile>/<time>/`, and the
last 5 are kept. Config files a mod ships are only added when missing, never overwritten.

Profiles live in `<data>/profiles/<name>/` with a `profile.json`. Files are always
independent copies, never Gale-style hard links. On btrfs and XFS they're copy-on-write
clones, so a copy is instant and takes no extra space until it changes.

To publish a manager profile, point `source` in `publish.toml` at its folder. The update
check reads `profile.json`.

The manager is a small web server on 127.0.0.1 with a random port and a secret token.
The page opens in a window:

1. pywebview, if installed (`pipx inject lynx-mod-launcher "pywebview[qt]"`)
2. otherwise a Chromium-family browser in app mode (Chromium, Chrome, Brave, Edge)
3. otherwise your default browser

On Linux the app adds a "Lynx Mod Launcher" menu entry with the lynx icon (and removes the old "Lynx Mod Manager" one). That entry
also gives the window its taskbar icon. If your default browser is Chromium-based (Vivaldi,
Brave, …), the window opens in that browser. Mod pages always open in your default browser.

Only one copy runs at a time; starting it again opens another window onto it.
`lynx-launcher --no-window` (or `lynx-manager --no-window`) just prints the address.

## Building

Push to GitHub (this code can live in its own repo, separate from the modpack storage repo).
The workflow tests on Windows and Linux and builds one-file binaries with PyInstaller.

- Set the repository variable **`MANIFEST_URL`** (Actions → Variables) to bake in the real URL.
- Tag `v0.1.0` to create a release with `LynxModLauncher.exe` and `LynxModLauncher-linux`
  attached. The Linux build runs fine on CachyOS.

The app has no GUI toolkit dependency: its window is the web page, so building or running from
source needs only Python (and a Chromium-family browser to see it in an app window).

Tests run without Valheim (local HTTP server and a fake `gh`): `pip install pytest && pytest`
