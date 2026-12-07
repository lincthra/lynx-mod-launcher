"""The tkinter window: status, progress bar, Launch button."""

from __future__ import annotations

import logging
import os
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from . import APP_NAME, __version__, selfupdate
from .doorstop import PROTON_LAUNCH_OPTIONS, DoorstopError
from .launcher_app import LauncherCore
from .launchwatch import LaunchWatcher
from .paths import fmt_size
from .sync import Progress, SyncResult

log = logging.getLogger(__name__)

ASSETS = Path(__file__).resolve().parent / "assets"

WAIT_WARN_SECONDS = 90       # nothing in the BepInEx log by now: say so
STALL_WARN_SECONDS = 180     # mod count hasn't moved for this long
GIVE_UP_SECONDS = 600        # stop watching (window stays open)


# Dark theme. The splash frames are pre-rendered onto BG, so BG must match them exactly.
BG = "#14181c"
FG = "#e8ece6"
MUTED = "#8b949b"
GREEN = "#44ab38"
GREEN_HI = "#55c447"
TROUGH = "#262d33"
BTN = "#242b31"
BTN_HI = "#2f373f"
BORDER = "#2c343b"
FRAME_MS = 45


def load_image(name: str):
    try:
        return tk.PhotoImage(file=str(ASSETS / name))
    except (tk.TclError, OSError) as e:
        log.debug("couldn't load %s: %s", name, e)
        return None


def apply_theme(root: tk.Tk) -> None:
    root.configure(bg=BG)
    s = ttk.Style(root)
    s.theme_use("clam")
    s.configure(".", background=BG, foreground=FG, bordercolor=BORDER, lightcolor=BG, darkcolor=BG,
                troughcolor=TROUGH, focuscolor=BG)
    s.configure("TFrame", background=BG)
    s.configure("TLabel", background=BG, foreground=FG)
    s.configure("Muted.TLabel", foreground=MUTED)
    s.configure("Link.TLabel", foreground=GREEN_HI)
    s.configure("Vertical.TScrollbar", background=BTN, troughcolor=TROUGH, bordercolor=BORDER,
                arrowcolor=FG, lightcolor=BTN, darkcolor=BTN, gripcount=0)
    s.map("Vertical.TScrollbar", background=[("active", BTN_HI)])
    s.configure("TButton", background=BTN, foreground=FG, bordercolor=BORDER, lightcolor=BTN, darkcolor=BTN,
                padding=(14, 6), relief="flat")
    s.map("TButton", background=[("disabled", BG), ("pressed", BTN_HI), ("active", BTN_HI)],
          foreground=[("disabled", "#59626a")], bordercolor=[("disabled", "#20262b")])
    s.configure("TMenubutton", background=BTN, foreground=FG, bordercolor=BORDER, lightcolor=BTN, darkcolor=BTN,
                arrowcolor=FG, padding=(14, 6))
    s.map("TMenubutton", background=[("pressed", BTN_HI), ("active", BTN_HI)])
    s.configure("Accent.TButton", background=GREEN, foreground="#0c1a0a", bordercolor=GREEN,
                lightcolor=GREEN, darkcolor=GREEN, font=("TkDefaultFont", 10, "bold"))
    s.map("Accent.TButton", background=[("disabled", "#243322"), ("pressed", "#3a9430"), ("active", GREEN_HI)],
          foreground=[("disabled", "#4f6a4b")], bordercolor=[("disabled", "#243322")])
    s.configure("Horizontal.TProgressbar", background=GREEN, troughcolor=TROUGH, bordercolor=TROUGH,
                lightcolor=GREEN, darkcolor=GREEN, thickness=8)


def center_over(win: tk.Misc, w: int, h: int, ref: tk.Misc) -> None:
    """Center `win` over `ref` (the main window), so it lands on the monitor the user is
    looking at. Tk's screen size is the whole multi-monitor desktop, so centering on
    the "screen" would put it between monitors."""
    rx, ry = ref.winfo_rootx(), ref.winfo_rooty()
    rw, rh = ref.winfo_width(), ref.winfo_height()
    if rw <= 1:  # not mapped yet: fall back to the pointer's position
        rx, ry, rw, rh = ref.winfo_pointerx(), ref.winfo_pointery(), 0, 0
    x = max(0, rx + (rw - w) // 2)
    y = max(0, ry + (rh - h) // 2)
    win.geometry(f"{w}x{h}+{x}+{y}")


class Splash:
    """Borderless, centered splash with the animated lynx. Drag anywhere to move it."""

    def __init__(self, parent: tk.Tk, on_open_log, on_close):
        self.top = top = tk.Toplevel(parent, bg=BORDER)
        top.overrideredirect(True)
        top.title("Starting Valheim")
        inner = tk.Frame(top, bg=BG)
        inner.pack(padx=1, pady=1, fill="both", expand=True)
        self.frames = [img for i in range(60) if (img := load_image(f"splash/f{i:02d}.png"))]
        self.frame_i = 0
        close = tk.Label(inner, text="✕", bg=BG, fg=MUTED, font=("TkDefaultFont", 11), cursor="hand2")
        close.place(relx=1.0, x=-12, y=8, anchor="ne")
        close.bind("<Button-1>", lambda _e: on_close())
        self.logo = tk.Label(inner, bg=BG, bd=0, image=self.frames[0] if self.frames else "")
        self.logo.pack(pady=(26, 6))
        tk.Label(inner, text="Starting Valheim", bg=BG, fg=FG, font=("TkDefaultFont", 16, "bold")).pack()
        self.status = tk.StringVar(value="Waiting for Steam to start Valheim…")
        tk.Label(inner, textvariable=self.status, bg=BG, fg=FG, font=("TkDefaultFont", 11)).pack(pady=(8, 8))
        self.bar = ttk.Progressbar(inner, length=300, mode="indeterminate", maximum=1000)
        self.bar.pack()
        self.bar.start(14)
        self.detail = tk.StringVar(value="")
        tk.Label(inner, textvariable=self.detail, bg=BG, fg=MUTED, wraplength=320, justify="center",
                 font=("TkDefaultFont", 9)).pack(pady=(8, 4))
        link = tk.Label(inner, text="Open game log", bg=BG, fg=MUTED, cursor="hand2", font=("TkDefaultFont", 9, "underline"))
        link.pack(pady=(4, 16))
        link.bind("<Button-1>", lambda _e: on_open_log())
        for w in (inner, self.logo):
            w.bind("<ButtonPress-1>", self._drag_start)
            w.bind("<B1-Motion>", self._drag)
        top.bind("<Escape>", lambda _e: on_close())
        center_over(top, 380, 480, parent)
        top.lift()
        self._animate()

    def _animate(self) -> None:
        if self.frames:
            self.frame_i = (self.frame_i + 1) % len(self.frames)
            self.logo.configure(image=self.frames[self.frame_i])
        self._anim_id = self.top.after(FRAME_MS, self._animate)

    def destroy(self) -> None:
        try:
            self.top.after_cancel(self._anim_id)
        except (AttributeError, tk.TclError):
            pass
        self.top.destroy()

    def _drag_start(self, e) -> None:
        self._dx, self._dy = e.x_root - self.top.winfo_x(), e.y_root - self.top.winfo_y()

    def _drag(self, e) -> None:
        self.top.geometry(f"+{e.x_root - self._dx}+{e.y_root - self._dy}")

    def determinate(self, fraction: float) -> None:
        if str(self.bar["mode"]) != "determinate":
            self.bar.stop()
            self.bar.configure(mode="determinate")
        self.bar.configure(value=max(0, min(1000, 1000 * fraction)))

    def stop(self) -> None:
        self.bar.stop()


class LauncherWindow:
    def __init__(self, core: LauncherCore, log_path: Path, argv: list[str] | None = None):
        self.core = core
        self.argv = argv or []
        self.log_path = log_path
        self.events: queue.Queue = queue.Queue()
        self.busy = False

        self.root = tk.Tk()
        apply_theme(self.root)
        self.root.title(APP_NAME)
        self._icon = load_image("icon.png")
        if self._icon:
            self.root.iconphoto(True, self._icon)
        self._header_img = load_image("header.png")
        # Fixed size: without this KDE shows a maximize button (drawn as a second, dead "X" when
        # min and max size are equal). The window is laid out once at its full size, so it
        # normally never needs to change; fit_window() handles the rare case it does.
        self.root.resizable(False, False)
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)

        frm = ttk.Frame(self.root, padding=18)
        frm.grid(sticky="nsew")
        self.main_frame = frm
        ttk.Label(frm, text=" Lynx Mod Launcher", image=self._header_img or "", compound="left",
                  font=("TkDefaultFont", 16, "bold")).grid(row=0, column=0, columnspan=3, sticky="w")
        ttk.Label(frm, text=f"v{__version__}", style="Muted.TLabel").grid(row=0, column=2, sticky="ne")

        self.status = tk.StringVar(value="Starting…")
        ttk.Label(frm, textvariable=self.status, font=("TkDefaultFont", 11)).grid(
            row=1, column=0, columnspan=3, sticky="w", pady=(10, 4))
        self.bar = ttk.Progressbar(frm, length=420, mode="determinate", maximum=1000)
        self.bar.grid(row=2, column=0, columnspan=3, sticky="ew")
        self.detail = tk.StringVar(value="")
        ttk.Label(frm, textvariable=self.detail, style="Muted.TLabel", wraplength=420, justify="left").grid(
            row=3, column=0, columnspan=3, sticky="w", pady=(4, 12))

        left = ttk.Frame(frm)
        left.grid(row=4, column=0, sticky="w")
        # "Help": open the logs, or save a diagnostics zip to send to whoever runs the server.
        self.logs_btn = ttk.Menubutton(left, text="Help")
        menu = tk.Menu(self.logs_btn, tearoff=False, bg=BTN, fg=FG, activebackground=GREEN,
                       activeforeground="#0c1a0a", relief="flat", borderwidth=0)
        menu.add_command(label="Save diagnostics to the Desktop…", command=self.save_diagnostics)
        menu.add_command(label="Open logs folder", command=self.open_logs)
        self.logs_btn["menu"] = menu
        self.logs_btn.grid(row=0, column=0, sticky="w")
        self.is_publisher = publisher_config_path().is_file()
        if self.is_publisher:  # Michael's PC only: publish / server update / restarts
            ttk.Button(left, text="Server tools", command=self.open_server_tools).grid(row=0, column=1, padx=(8, 0))
            self.manager_btn = ttk.Button(left, text="Manager", command=self.open_manager)
            self.manager_btn.grid(row=0, column=2, padx=(8, 0))
            self._mgr_proc = None
        self.retry_btn = ttk.Button(frm, text="Check again", command=self.start_sync, state="disabled")
        self.retry_btn.grid(row=4, column=1, sticky="e", padx=8)
        self.launch_btn = ttk.Button(frm, text="Launch", style="Accent.TButton", command=self.on_launch, state="disabled")
        self.launch_btn.grid(row=4, column=2, sticky="e")
        frm.columnconfigure(1, weight=1)
        # One info row under the buttons: server status on the left, "⬆ N mod updates" on the
        # right. It's laid out from the start (when there's anything to show), so the window
        # never has to grow later; KDE won't resize a fixed-size window after it opens.
        self.srv_row = ttk.Frame(frm)
        self.srv_row.grid(row=5, column=0, columnspan=3, sticky="ew", pady=(14, 0))
        self.srv_row.columnconfigure(2, weight=1)
        self.srv_dot = tk.Label(self.srv_row, text="●", bg=BG, fg=MUTED, font=("TkDefaultFont", 12))
        self.srv_dot.grid(row=0, column=0)
        self.srv_text = tk.StringVar(value="")
        ttk.Label(self.srv_row, textvariable=self.srv_text).grid(row=0, column=1, padx=(4, 0))
        self.updates_text = tk.StringVar(value="")
        self.updates_lbl = ttk.Label(self.srv_row, textvariable=self.updates_text, style="Link.TLabel", cursor="hand2")
        self.updates_lbl.grid(row=0, column=2, sticky="e")
        self.updates_lbl.bind("<Button-1>", lambda _e: self.show_mod_updates())
        self.mod_updates: list = []
        from . import serverstatus

        self.srv_target = serverstatus.find_target(core.profile_dir, publisher_config_path())
        if self.srv_target:
            self.srv_text.set("Checking the server…")
        else:
            self.srv_dot.grid_remove()
            if not self.is_publisher:
                self.srv_row.grid_remove()  # a friend with no status address: no row at all
        self.srv_status = None
        self.srv_fast_until = 0.0  # poll faster for a while after a restart
        self.waiting_for_server = False
        self.srv_queue: queue.Queue = queue.Queue()
        self.tools = None
        self.root.bind("<Return>", lambda _e: self.on_launch() if str(self.launch_btn["state"]) == "normal" else None)

    # -- sync in a background thread --------------------------------------

    def start_sync(self) -> None:
        if self.busy:
            return
        self.busy = True
        self.launch_btn.state(["disabled"])
        self.retry_btn.state(["disabled"])
        self.bar.configure(value=0)
        self.detail.set("")
        threading.Thread(target=self._worker, daemon=True).start()

    def _worker(self) -> None:
        if not getattr(self, "_update_checked", False):
            self._update_checked = True
            info = self.core.check_self_update()
            if info:
                self.events.put(("updating", info.version))
                try:
                    exe = self.core.apply_self_update(info, lambda d, t: self.events.put(("selfprogress", (d, t))))
                    self.events.put(("relaunch", exe))
                    return
                except Exception as e:  # noqa: BLE001
                    log.exception("self-update failed")
                    self.events.put(("update_failed", str(e)))
        try:
            result = self.core.sync(throttled(lambda p: self.events.put(("progress", p))))
        except Exception as e:  # noqa: BLE001
            log.exception("sync crashed")
            result = SyncResult(error=f"Unexpected error: {e}")
        self.events.put(("done", result))

    def poll(self) -> None:
        # Drain everything queued, but only draw the newest progress, so a fast download
        # can't keep the window too busy to lay itself out or repaint.
        latest: Progress | None = None
        done: SyncResult | None = None
        try:
            while True:
                kind, value = self.events.get_nowait()
                if kind == "progress":
                    latest = value
                elif kind == "updating":
                    self.status.set(f"Updating the launcher to v{value}…")
                elif kind == "selfprogress":
                    d, t = value
                    self.bar.configure(value=1000 * d / t if t else 0)
                elif kind == "update_failed":
                    self.detail.set(f"Launcher update failed ({value}); continuing with this version.")
                elif kind == "relaunch":
                    self.status.set("Restarting the launcher…")
                    try:
                        selfupdate.relaunch(value, self.argv)
                    except OSError as e:
                        log.error("relaunch failed: %s", e)
                        messagebox.showinfo(APP_NAME, "The launcher was updated. Please start it again.", parent=self.root)
                    self.root.after(300, self.root.destroy)
                    return
                elif kind == "mod_updates":
                    self._on_mod_updates(value)
                else:
                    done = value
        except queue.Empty:
            pass
        if latest is not None:
            self._on_progress(latest)
        if done is not None:
            self._on_done(done)
        self.root.after(80, self.poll)

    def _on_progress(self, p: Progress) -> None:
        if p.phase == "manifest":
            self.status.set("Checking for updates…")
        elif p.phase == "scan":
            self.status.set("Checking your files…")
            self.bar.configure(value=1000 * p.done / p.total if p.total else 0)
        elif p.phase == "download":
            self.status.set(f"Downloading… {fmt_size(p.done)} of {fmt_size(p.total)}")
            self.bar.configure(value=1000 * p.done / p.total if p.total else 1000)
        elif p.phase == "apply":
            self.status.set("Installing…")
            self.bar.configure(value=1000 * p.done / p.total if p.total else 1000)

    def _on_done(self, r: SyncResult) -> None:
        self.busy = False
        self.bar.configure(value=1000)
        self.status.set(r.headline())
        detail = r.detail()
        if self.core.can_launch():
            self.launch_btn.state(["!disabled"])
            self.launch_btn.focus_set()
            if r.error and "still launch" not in detail:
                detail += " You can still launch with the mods you already have."
        else:
            detail = (detail + "\n" if detail else "") + "The mods haven't been downloaded yet, so there's nothing to launch."
        self.detail.set(detail)
        self.retry_btn.state(["!disabled"])

    # -- mod updates (publisher's PC only) ------------------------------------

    def start_mod_update_check(self) -> None:
        cfg_path = publisher_config_path()
        if not cfg_path.is_file():
            return  # a friend's PC: Michael's Gale isn't here

        def work() -> None:
            try:
                from .http import HttpFetcher
                from .modupdates import check, installed_mods
                from .publisher import load_config

                cfg = load_config(cfg_path)
                updates = check(installed_mods(cfg.source), HttpFetcher(timeout=8).get_bytes)
                log.info("mod update check: %d update(s)%s", len(updates),
                         "".join(f"\n  {u.line()}" for u in updates))
                self.events.put(("mod_updates", updates))
            except Exception:  # noqa: BLE001 - only a hint; never get in the way
                log.warning("mod update check failed", exc_info=True)

        threading.Thread(target=work, daemon=True).start()

    def _on_mod_updates(self, updates: list) -> None:
        self.mod_updates = updates
        if updates:
            noun = "update" if len(updates) == 1 else "updates"
            self.updates_text.set(f"⬆ {len(updates)} mod {noun}")
        else:
            self.updates_text.set("")

    def show_mod_updates(self) -> None:
        lines = "\n".join(u.line() for u in self.mod_updates)
        messagebox.showinfo(APP_NAME, f"Newer versions are out:\n\n{lines}\n\n"
                                      "Update them in Gale, then publish as usual.", parent=self.root)

    # -- game server status ------------------------------------------------------

    def server_status_tick(self) -> None:
        """Ask the game server how it's doing every 20 s (5 s for 10 min after a restart)."""
        from . import serverstatus

        target = serverstatus.find_target(self.core.profile_dir, publisher_config_path())
        if target:
            threading.Thread(target=lambda: self.srv_queue.put(serverstatus.probe(target)), daemon=True).start()
            self.root.after(3500, lambda: self._drain_server_status(target))  # probe times out at 3 s
        self._drain_server_status(target)
        fast = time.monotonic() < self.srv_fast_until
        self.root.after(5000 if fast else 20000, self.server_status_tick)

    def _drain_server_status(self, target) -> None:
        try:
            while True:
                self.srv_status = self.srv_queue.get_nowait()
        except queue.Empty:
            pass
        if target is None:
            return
        if not self.srv_row.winfo_manager() or not self.srv_dot.winfo_manager():
            # the address only became known after a sync (a friend's first launch)
            self.srv_row.grid()
            self.srv_dot.grid()
            self.fit_window()
        if self.srv_status is None:
            self.srv_text.set("Checking the server…")
            self.srv_dot.configure(fg=MUTED)
        else:
            st = self.srv_status
            if st.online and st.name:
                self.srv_last_name = st.name
            self.srv_text.set(st.text(target.name or getattr(self, "srv_last_name", "") or "Server"))
            self.srv_dot.configure(fg=GREEN_HI if st.online else "#d9534f")
        if self.tools is not None:
            self.tools.show_status(self.srv_text.get())

    def server_restarted(self) -> None:
        self.srv_fast_until = time.monotonic() + 600

    def open_manager(self) -> None:
        """Start the mod manager in its own process (its web window wants the main thread too).

        The button shows what's happening, and ignores clicks until the manager is up, so a
        slow start can't turn into several managers.
        """
        if self._mgr_proc is not None:
            return
        from . import restarter
        from .manager_app import manager_log_path

        cmd = ([sys.executable, "--lynx-manager"] if getattr(sys, "frozen", False)
               else [sys.executable, "-m", "lynxlauncher.manager_app"])
        log_path = manager_log_path()
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            out = open(log_path, "a", encoding="utf-8")  # noqa: SIM115 - the child keeps it
            from .doorstop import child_env

            # a fresh PyInstaller process, without this one's bundled libraries in its environment
            kwargs: dict = {"env": child_env(restarter.child_env()), "stdin": subprocess.DEVNULL, "stdout": out,
                            "stderr": subprocess.STDOUT}
            if sys.platform.startswith("win"):
                kwargs["creationflags"] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
            else:
                kwargs["start_new_session"] = True
            self._mgr_proc = subprocess.Popen(cmd, **kwargs)
            out.close()
        except OSError as e:
            messagebox.showerror(APP_NAME, f"Couldn't start the manager: {e}", parent=self.root)
            return
        self.manager_btn.configure(text="Opening…", state="disabled")
        self._mgr_started = time.monotonic()
        self.root.after(400, self._watch_manager)

    def _watch_manager(self) -> None:
        from .manager_app import manager_log_path, window_opened_after

        proc, waited = self._mgr_proc, time.monotonic() - self._mgr_started
        done = proc.poll() is not None
        opened = window_opened_after(self._mgr_started_wall())
        if done and proc.returncode not in (0, None):
            self._manager_ready("Manager")
            tail = ""
            try:
                tail = "\n".join(manager_log_path().read_text("utf-8", "replace").splitlines()[-8:])
            except OSError:
                pass
            messagebox.showerror(APP_NAME, f"The manager stopped (exit code {proc.returncode}).\n\n{tail}",
                                 parent=self.root)
            return
        if opened or (done and proc.returncode == 0):
            self.manager_btn.configure(text="Manager open ✓")
            self.root.after(3000, lambda: self._manager_ready("Manager"))
            self._mgr_proc = None
            return
        if waited > 45:
            self._manager_ready("Manager")
            messagebox.showwarning(APP_NAME, "The manager is taking a long time to open. If no window shows up, "
                                             f"its log is at:\n{manager_log_path()}", parent=self.root)
            return
        self.root.after(400, self._watch_manager)

    def _mgr_started_wall(self) -> float:
        return time.time() - (time.monotonic() - self._mgr_started)

    def _manager_ready(self, text: str) -> None:
        self._mgr_proc = None
        try:
            self.manager_btn.configure(text=text, state="normal")
        except tk.TclError:
            pass

    def open_server_tools(self) -> None:
        if self.tools is not None and self.tools.alive():
            self.tools.top.lift()
            return
        from . import restarter
        from tkinter import simpledialog

        if restarter.pin_required():
            pin = simpledialog.askstring(APP_NAME, "Server tools PIN:", show="*", parent=self.root)
            if pin is None:
                return
            if not restarter.check_pin(pin):
                messagebox.showerror(APP_NAME, "That PIN isn't right.", parent=self.root)
                return
        self.tools = ServerTools(self)

    # -- launch --------------------------------------------------------------

    def ensure_game(self) -> bool:
        if self.core.find_game():
            return True
        messagebox.showinfo(APP_NAME, "Couldn't find Valheim automatically.\n\nPlease pick your Valheim folder "
                                      "(the one that contains valheim.exe).", parent=self.root)
        while True:
            picked = filedialog.askdirectory(title="Select your Valheim folder", parent=self.root)
            if not picked:
                return False
            if self.core.set_game_dir(picked):
                return True
            messagebox.showerror(APP_NAME, "That folder doesn't contain Valheim. Try again.", parent=self.root)

    def on_launch(self) -> None:
        if self.waiting_for_server:  # the button reads "Cancel" while waiting
            self._stop_waiting("Stopped waiting for the server.")
            return
        if self.busy or not self.ensure_game():
            return
        st = self.srv_status
        if self.srv_target and st is not None and not st.online:
            name = self.srv_target.name or getattr(self, "srv_last_name", "") or "the server"
            if messagebox.askyesno(APP_NAME, f"{name[0].upper() + name[1:]} looks offline or is still starting up.\n\n"
                                   "Wait until it's up, then start Valheim automatically?\n"
                                   "(No starts Valheim now.)", parent=self.root):
                self._start_waiting(name)
                return
        self._do_launch()

    # -- waiting for the server ---------------------------------------------------

    def _start_waiting(self, name: str) -> None:
        self.waiting_for_server = True
        self._wait_prev = (self.status.get(), self.detail.get())
        self.status.set(f"Waiting for {name} to come online…")
        self.detail.set("Valheim starts as soon as it's up. Click Cancel to stop waiting.")
        self.launch_btn.configure(text="Cancel")
        self.srv_fast_until = float("inf")  # check every 5 s while waiting
        self.root.after(1000, self._wait_tick)

    def _wait_tick(self) -> None:
        if not self.waiting_for_server:
            return
        st = self.srv_status
        if st is not None and st.online and not self.busy:
            self._stop_waiting(None)
            log.info("server is up: launching")
            self._do_launch()
            return
        self.root.after(1000, self._wait_tick)

    def _stop_waiting(self, message: str | None) -> None:
        self.waiting_for_server = False
        self.srv_fast_until = 0.0
        self.launch_btn.configure(text="Launch")
        prev = getattr(self, "_wait_prev", ("", ""))
        self.status.set(prev[0])
        self.detail.set(message or prev[1])

    def _do_launch(self) -> None:
        try:
            spec = self.core.prepare_launch()
        except (DoorstopError, OSError) as e:
            log.error("can't launch: %s", e)
            messagebox.showerror(APP_NAME, str(e), parent=self.root)
            return
        for warning in spec.warnings:
            if PROTON_LAUNCH_OPTIONS in warning:
                self.root.clipboard_clear()
                self.root.clipboard_append(PROTON_LAUNCH_OPTIONS)
            if not messagebox.askokcancel(APP_NAME, warning + "\n\nLaunch now?", parent=self.root):
                return
        # Starting Steam first (Linux native) can take a while, so it runs off the UI thread and
        # the splash shows what's happening. poll_splash picks up the result.
        self.launch_result: dict = {"phase": "pending", "status": "", "error": ""}
        res = self.launch_result

        def work() -> None:
            try:
                self.core.ensure_steam(spec, lambda m: res.__setitem__("status", m))
                self.core.launch(spec)
                res["phase"] = "launched"
            except (DoorstopError, OSError) as e:
                log.exception("launch failed")
                res["error"] = str(e)
                res["phase"] = "failed"

        threading.Thread(target=work, daemon=True).start()
        self.show_splash()

    # -- splash while Valheim starts ------------------------------------------

    def show_splash(self) -> None:
        self.splash = Splash(self.root, self.open_game_log, self.root.destroy)
        self.root.withdraw()
        self.watcher = LaunchWatcher(self.core.game_log)
        self.sp_started = time.monotonic()
        self.sp_last_change = (self.sp_started, -1)
        try:
            self.sp_expected = int(self.core.settings.last_mod_count or 0)
        except ValueError:
            self.sp_expected = 0
        self.root.after(500, self.poll_splash)

    def poll_splash(self) -> None:
        sp = self.splash
        res = getattr(self, "launch_result", {"phase": "launched"})
        if res["phase"] == "pending":
            sp.status.set(res["status"] or "Starting Valheim…")
            sp.detail.set("")
            self.root.after(300, self.poll_splash)
            return
        if res["phase"] == "failed":
            self.splash.destroy()
            self.splash = None
            self.root.deiconify()
            messagebox.showerror(APP_NAME, f"Couldn't start Valheim: {res['error']}", parent=self.root)
            return
        if res.get("started_at") is None:  # just launched: time the game from now, not from Steam
            res["started_at"] = time.monotonic()
            self.sp_started = res["started_at"]
            self.sp_last_change = (self.sp_started, -1)
        st = self.watcher.poll()
        now = time.monotonic()
        elapsed = now - self.sp_started
        progress = (st.loaded, st.mod_sources, st.last_mod)
        if progress != self.sp_last_change[1]:
            self.sp_last_change = (now, progress)
        if st.phase == "ready":
            sp.determinate(1.0)
            sp.status.set("Mods loaded. Valheim is opening!")
            count = st.final or st.loaded
            done = f"{count} mods loaded" if count else "All mods loaded"
            sp.detail.set(done + (f", {len(st.errors)} errors in the game log" if st.errors else ""))
            if count:
                self.core.settings.last_mod_count = str(count)
                try:
                    self.core.settings.save()
                except OSError:
                    pass
            log.info("Valheim started: %d mods loaded in %.0fs (%d Loading lines seen)", count, elapsed, st.loaded)
            self.root.after(4000, self.root.destroy)
            return
        if st.phase == "loading" and not st.loaded:
            # This profile doesn't write Info lines to disk, so there's no exact count: show the
            # mod that's talking most recently instead.
            sp.status.set("Loading mods…")
            sp.detail.set(st.last_mod)
        elif st.phase == "loading":
            expected = st.total or self.sp_expected  # this launch's count, else last launch's
            if expected:
                sp.determinate(min(0.99, st.loaded / expected))
                sp.status.set(f"Loading mods… {st.loaded} of {expected}")
            else:
                sp.status.set(f"Loading mods… {st.loaded}")
            detail = st.last_mod
            if now - self.sp_last_change[0] > STALL_WARN_SECONDS:
                detail = f"Still on {st.last_mod}… this one is slow. 'Open game log' shows what BepInEx is doing."
            sp.detail.set(detail)
        elif st.phase == "starting":
            sp.status.set("Valheim is starting, loading BepInEx…")
            sp.detail.set("")
        elif elapsed > WAIT_WARN_SECONDS:
            sp.status.set("Valheim hasn't started yet.")
            sp.detail.set("Make sure Steam is running and signed in. It can also just be slow. "
                          "This window keeps watching.")
        if elapsed > GIVE_UP_SECONDS:
            sp.stop()
            sp.status.set("Stopped watching. Valheim may still be starting.")
            return
        self.root.after(500, self.poll_splash)

    def open_game_log(self) -> None:
        self._open_folder(self.core.game_log.parent)

    def save_diagnostics(self) -> None:
        from . import diagnostics

        if self.busy:
            messagebox.showinfo(APP_NAME, "Wait for the update check to finish, then try again.", parent=self.root)
            return
        prev = (self.status.get(), self.detail.get())
        self.status.set("Saving diagnostics…")
        self.detail.set("Checking every file; this takes a few seconds.")
        result: dict = {}

        def work() -> None:
            try:
                result["path"] = diagnostics.save(self.core, self.log_path, self.srv_text.get())
            except Exception as e:  # noqa: BLE001
                log.exception("saving diagnostics failed")
                result["error"] = str(e)

        t = threading.Thread(target=work, daemon=True)
        t.start()

        def wait() -> None:
            if t.is_alive():
                self.root.after(200, wait)
                return
            self.status.set(prev[0])
            self.detail.set(prev[1])
            if "error" in result:
                messagebox.showerror(APP_NAME, f"Couldn't save diagnostics: {result['error']}", parent=self.root)
                return
            path = result["path"]
            messagebox.showinfo(
                APP_NAME,
                f"Saved {path.name} to {path.parent}.\n\n"
                "Send that file to whoever runs your server (Telegram works fine).\n"
                "It has your logs and a list of your mod files, no passwords.",
                parent=self.root)
            self._open_folder(path.parent)

        wait()

    def open_logs(self) -> None:
        self._open_folder(self.log_path.parent)

    def _open_folder(self, path: Path) -> None:
        folder = str(path)
        try:
            if sys.platform.startswith("win"):
                os.startfile(folder)  # type: ignore[attr-defined]
            else:
                subprocess.Popen(["xdg-open", folder], start_new_session=True)
        except OSError:
            messagebox.showinfo(APP_NAME, f"Logs are in:\n{folder}", parent=self.root)

    def on_close(self) -> None:
        if self.busy and not messagebox.askyesno(APP_NAME, "An update is in progress. Quit anyway?", parent=self.root):
            return
        self.root.destroy()

    def fit_window(self) -> None:
        """Grow/shrink the (non-resizable) window to fit rows that appear or disappear. Window
        managers pin a non-resizable window's size, so set it explicitly (width never shrinks)."""
        self.root.update_idletasks()
        w = max(self.root.winfo_reqwidth(), getattr(self, "_min_w", 0))
        h = self.root.winfo_reqheight()
        self._min_w = w
        # KDE ignores resizes of a fixed-size window, so unlock it for the change, then lock again
        self.root.resizable(True, True)
        self.root.minsize(w, h)
        self.root.geometry(f"{w}x{h}")
        self.root.update_idletasks()
        self.root.resizable(False, False)

    def run(self) -> int:
        # Settle the window's full size before any work starts, and don't let it shrink.
        self.root.update_idletasks()
        w, h = self.root.winfo_reqwidth(), self.root.winfo_reqheight()
        self.root.minsize(w, h)  # placement is left to the window manager (right monitor)
        self._min_w = w
        self.root.after(250, self.start_sync)
        self.root.after(1500, self.start_mod_update_check)
        self.root.after(800, self.server_status_tick)
        self.root.after(80, self.poll)
        self.root.mainloop()
        return 0


class ServerTools:
    """Michael's control panel: runs lynx-publish as a child process and shows its output."""

    ACTIONS = [
        ("Modpack", [
            ("Check publish", ["--no-server", "--dry-run"], None),
            ("Publish", ["--no-server"], "Publish the modpack to friends now?"),
        ]),
        ("Mod updates", [
            ("Check", ["--update-mods", "--dry-run"], None),
            ("Update in Gale profile", ["--update-mods"],
             "Update these mods in your Gale profile now?\n\nGale must be closed. The old versions are backed up."),
        ]),
        ("Server mods", [
            ("Check server update", ["--server-only", "--dry-run"], None),
            ("Update server", ["--server-only", "--no-restart"], "Copy the changed mods to the server now?"),
        ]),
        ("Restart", [
            ("When empty", ["--restart-when-empty"], None),
            ("Now", ["--restart-now"], "restart-now"),
            ("Status", ["--restart-status"], None),
            ("Cancel", ["--restart-cancel"], None),
        ]),
    ]

    def __init__(self, win: "LauncherWindow"):
        self.win = win
        self.top = tk.Toplevel(win.root)
        self.top.title(f"{APP_NAME} — Server tools")
        self.top.configure(bg=BG)
        self.top.protocol("WM_DELETE_WINDOW", self.close)
        frm = ttk.Frame(self.top, padding=14)
        frm.grid(sticky="nsew")
        self.top.columnconfigure(0, weight=1)
        self.top.rowconfigure(0, weight=1)
        self.status = tk.StringVar(value=win.srv_text.get() or "Server status: checking…")
        ttk.Label(frm, textvariable=self.status, font=("TkDefaultFont", 11, "bold")).grid(
            row=0, column=0, columnspan=2, sticky="w", pady=(0, 10))
        self.buttons: list[ttk.Button] = []
        for r, (group, actions) in enumerate(self.ACTIONS, start=1):
            ttk.Label(frm, text=group, style="Muted.TLabel").grid(row=r, column=0, sticky="w", padx=(0, 10), pady=3)
            row = ttk.Frame(frm)
            row.grid(row=r, column=1, sticky="w", pady=3)
            for i, (label, args, confirm) in enumerate(actions):
                b = ttk.Button(row, text=label, command=lambda a=args, c=confirm, l=label: self.run(l, a, c))
                b.grid(row=0, column=i, padx=(0, 6))
                self.buttons.append(b)
        self.out = tk.Text(frm, width=96, height=22, bg="#0e1114", fg=FG, insertbackground=FG,
                           relief="flat", wrap="none", font=("TkFixedFont", 9), highlightthickness=0, borderwidth=0)
        self.out.grid(row=10, column=0, columnspan=2, sticky="nsew", pady=(12, 0))
        sb = ttk.Scrollbar(frm, orient="vertical", command=self.out.yview)
        sb.grid(row=10, column=2, sticky="ns", pady=(12, 0))
        self.out.configure(yscrollcommand=sb.set, state="disabled")
        frm.columnconfigure(1, weight=1)
        frm.rowconfigure(10, weight=1)
        self.lines: queue.Queue = queue.Queue()
        self.proc: subprocess.Popen | None = None
        self.server_changed = False
        self.top.update_idletasks()
        center_over(self.top, self.top.winfo_reqwidth(), self.top.winfo_reqheight(), win.root)
        self.top.after(100, self.drain)

    def alive(self) -> bool:
        try:
            return bool(self.top.winfo_exists())
        except tk.TclError:
            return False

    def show_status(self, text: str) -> None:
        if self.alive():
            self.status.set(text)

    def write(self, text: str) -> None:
        self.out.configure(state="normal")
        self.out.insert("end", text)
        self.out.see("end")
        self.out.configure(state="disabled")

    def run(self, label: str, args: list[str], confirm: str | None) -> None:
        if self.proc is not None:
            return
        if confirm == "restart-now":
            st = self.win.srv_status
            who = f"{st.players} player(s) are on and will be disconnected. " if st and st.online and st.players else ""
            confirm = f"{who}Restart the server now?"
        if confirm and not messagebox.askyesno(APP_NAME, confirm, parent=self.top):
            return
        from .restarter import child_env, publisher_cmd

        cmd = publisher_cmd() + args
        self.write(f"\n$ lynx-publish {' '.join(args)}\n")
        for b in self.buttons:
            b.state(["disabled"])
        self.server_changed = False
        try:
            self.proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                         stderr=subprocess.STDOUT, text=True, errors="replace",
                                         env=child_env(), cwd=str(Path.home()))
        except OSError as e:
            self.write(f"Couldn't start lynx-publish: {e}\n")
            self._finished(label, args, -1)
            return

        def pump(proc=self.proc):
            for line in proc.stdout:
                self.lines.put(("line", line))
            self.lines.put(("done", (label, args, proc.wait())))

        threading.Thread(target=pump, daemon=True).start()

    def drain(self) -> None:
        if not self.alive():
            return
        try:
            while True:
                kind, value = self.lines.get_nowait()
                if kind == "line":
                    self.write(value)
                    if "Restart the Valheim server so it picks up" in value:
                        self.server_changed = True
                else:
                    self._finished(*value)
        except queue.Empty:
            pass
        self.top.after(100, self.drain)

    def _finished(self, label: str, args: list[str], rc: int) -> None:
        self.proc = None
        for b in self.buttons:
            b.state(["!disabled"])
        self.write(f"[{label}: {'done' if rc == 0 else f'exit code {rc}'}]\n")
        if rc == 0 and "--update-mods" in args and "--dry-run" not in args:
            self.win.start_mod_update_check()  # clears the "updates available" line
        if rc == 0 and ("--restart-now" in args or "--restart-when-empty" in args):
            self.win.server_restarted()
        if rc == 0 and "--server-only" in args and "--dry-run" not in args and self.server_changed:
            if messagebox.askyesno(APP_NAME, "The server's mods changed. Restart it once nobody's on?", parent=self.top):
                self.run("When empty", ["--restart-when-empty"], None)

    def close(self) -> None:
        if self.proc is not None and not messagebox.askyesno(
                APP_NAME, "Something is still running. Close this window anyway? (It keeps running.)", parent=self.top):
            return
        self.top.destroy()


def publisher_config_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "lynx-mod-launcher" / "publish.toml"


def throttled(fn, interval: float = 0.1):
    """Pass progress on at most every `interval` seconds (plus every phase change)."""
    last = {"t": 0.0, "phase": None}

    def wrapper(p: Progress) -> None:
        now = time.monotonic()
        if p.phase != last["phase"] or now - last["t"] >= interval or (p.total and p.done >= p.total):
            last["t"], last["phase"] = now, p.phase
            fn(p)

    return wrapper


def run_gui(core: LauncherCore, log_path: Path, argv: list[str] | None = None) -> int:
    return LauncherWindow(core, log_path, argv).run()
