"""The launch splash: a borderless, centered window with the animated lynx while Valheim starts.

Why tkinter and not the browser window: a Chromium app window always has a title bar. The splash is
the only thing here that uses tkinter. It runs in a thread of the app itself and reads the launch
job directly, so there is nothing to start, pass a token to, or keep in sync.

If tkinter or a display isn't available, show() returns False and nothing else changes: the launcher
window keeps its own progress dialog.

Flow: Launch -> the launcher window closes -> this window -> Valheim opens -> this window closes.
It stays up (with the reason) when Valheim never opened, closed before the mods finished loading,
or the launch itself failed. Errors in the game log alone don't count: the splash closes anyway.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

log = logging.getLogger(__name__)

ASSETS = Path(__file__).with_name("assets")

# Dark theme. The animation frames are pre-rendered onto BG, so BG must match them exactly.
BG = "#14181c"
FG = "#e8ece6"
MUTED = "#8b949b"
RED = "#e0786b"
GREEN = "#44ab38"
TROUGH = "#262d33"
BORDER = "#2c343b"
FRAME_MS = 45
POLL_MS = 300
CLOSE_AFTER_READY_MS = 2000
SIZE = (380, 480)
BAR_W = 300


@dataclass
class View:
    """What the splash shows for one look at the launch job."""
    status: str = "Starting Valheim…"
    detail: str = ""
    fraction: float | None = None  # None = the bar just moves; 0..1 = progress
    failed: bool = False           # stays up, with the reason
    done: bool = False             # mods are loaded: close shortly


def view_for(job) -> View:
    """Map a launch job (manager_server.Job) onto what to show. Pure, so it is testable without a window."""
    x = job.detail or {}
    res = job.result or {}
    if job.state == "error":
        return View("Couldn't start Valheim", job.message, 0.0, failed=True)
    if job.state == "done":
        if res.get("failed") == "crashed":
            return View(job.message or "Valheim closed before it finished starting.",
                        "Open the game log to see why.", 0.0, failed=True)
        if res.get("failed") == "no-start":
            return View(job.message or "Valheim didn't open.", "Make sure Steam is running and signed in.", 0.0, failed=True)
        if res.get("gave_up"):
            return View("Valheim hasn't finished starting.", "It may just be slow. Open the game log to check.", 0.0, failed=True)
        if res.get("cancelled"):
            return View("Stopped.", "", 0.0, done=True)
        return View(job.message or "Valheim is opening!", "", 1.0, done=True)
    phase = x.get("phase", "")
    if phase == "loading":
        loaded, total = int(x.get("loaded") or 0), int(x.get("total") or 0)
        if total:
            return View(f"Loading mods… {loaded} of {total}", x.get("last_mod", ""), min(0.99, loaded / total))
        return View(f"Loading mods… {loaded}" if loaded else "Loading mods…", x.get("last_mod", ""), None)
    if phase == "starting":
        return View("Valheim is starting, loading BepInEx…")
    if phase == "waiting":
        slow = (x.get("elapsed") or 0) > 60
        return View("Waiting for Valheim to start…", "Make sure Steam is running and signed in. It can also just be slow." if slow else "")
    return View(job.message or "Starting Valheim…")


_GEOM = re.compile(r"(\d+)x(\d+)\+(-?\d+)\+(-?\d+)")


def parse_monitors(xrandr_text: str) -> list[tuple[int, int, int, int, bool]]:
    """(x, y, width, height, is_primary) of each connected monitor in `xrandr --query` output."""
    out = []
    for line in xrandr_text.splitlines():
        if " connected" not in line:
            continue
        m = _GEOM.search(line)
        if m:
            w, h, x, y = (int(g) for g in m.groups())
            out.append((x, y, w, h, " primary " in line))
    return out


def pick_monitor(mons: list[tuple[int, int, int, int, bool]], pointer: tuple[int, int] | None):
    """The monitor under the mouse (where Launch was just clicked), else the primary one, else the first."""
    if pointer:
        for m in mons:
            if m[0] <= pointer[0] < m[0] + m[2] and m[1] <= pointer[1] < m[1] + m[3]:
                return m
    return next((m for m in mons if m[4]), mons[0] if mons else None)


def centered_position(root, w: int, h: int) -> tuple[int, int]:
    """Top-left for a w x h window centered on one monitor. Tk's own screen size is ALL monitors together
    on Linux, which put the splash in the middle of the whole desktop (too high, between screens)."""
    area = None
    if not sys.platform.startswith("win"):
        try:
            from .doorstop import child_env

            text = subprocess.run(["xrandr", "--query"], capture_output=True, text=True, timeout=3, env=child_env()).stdout
            area = pick_monitor(parse_monitors(text), (root.winfo_pointerx(), root.winfo_pointery()))
        except (OSError, subprocess.SubprocessError):
            area = None
    if area:
        return area[0] + (area[2] - w) // 2, area[1] + (area[3] - h) // 2
    return (root.winfo_screenwidth() - w) // 2, (root.winfo_screenheight() - h) // 2


_current: "Splash | None" = None
_lock = threading.Lock()


def is_active() -> bool:
    """True while a splash is on screen. The app must not exit then."""
    s = _current
    return bool(s and s.alive)


def show(job, open_log: Callable[[], None] | None = None) -> bool:
    """Open the splash for a launch job. False if it can't (no tkinter or display): carry on without."""
    global _current
    with _lock:
        if _current is not None:
            _current.close()  # a newer launch replaces an older splash
        s = Splash(lambda: view_for(job), open_log)
        if not s.start():
            return False
        _current = s
        return True


def _tcl_env() -> dict[str, str]:
    """Where the frozen exe keeps Tcl/Tk's scripts. The app clears TCL_LIBRARY from its environment on purpose
    (the game must not inherit it), so tell Tk by hand."""
    out: dict[str, str] = {}
    base = getattr(sys, "_MEIPASS", None)
    if base:
        for var, folder in (("TCL_LIBRARY", "_tcl_data"), ("TK_LIBRARY", "_tk_data")):
            p = Path(base) / folder
            if p.is_dir():
                out[var] = str(p)
    return out


class Splash:
    def __init__(self, get_view: Callable[[], View], open_log: Callable[[], None] | None = None):
        self.get_view = get_view
        self.open_log = open_log
        self.alive = False
        self._ready = threading.Event()
        self._ok = False
        self._stop = False

    def start(self, timeout: float = 8.0) -> bool:
        threading.Thread(target=self._run, name="splash", daemon=True).start()
        self._ready.wait(timeout)
        return self._ok

    def close(self) -> None:
        self._stop = True  # the splash thread notices on its next tick

    # -- everything below runs in the splash thread: Tk must only be touched from one thread ------------

    def _run(self) -> None:
        self.alive = True
        try:
            import tkinter as tk

            env = _tcl_env()
            old = {k: os.environ.get(k) for k in env}
            os.environ.update(env)
            try:
                root = tk.Tk()
            finally:  # Tcl has read them by now; the game we start next must not inherit them
                for k, v in old.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v
            self._build(tk, root)
        except Exception as e:  # noqa: BLE001 - no tkinter, no display, a broken Tk: just go without
            log.info("no splash window: %s", e)
            self._ok = False
            self._ready.set()
            self.alive = False
            return
        self._ok = True
        self._ready.set()
        try:
            self.root.mainloop()
        except Exception:  # noqa: BLE001
            log.exception("splash crashed")
        finally:
            # Tk objects must be freed in the thread that made them, or Python complains at exit
            for name in ("frames", "logo", "status", "status_lbl", "bar", "detail", "root", "tk"):
                self.__dict__.pop(name, None)
            import gc

            gc.collect()
            self.alive = False

    def _build(self, tk, root) -> None:
        self.tk, self.root = tk, root
        root.withdraw()
        root.overrideredirect(True)
        root.title("Starting Valheim")
        root.configure(bg=BORDER)
        inner = tk.Frame(root, bg=BG)
        inner.pack(padx=1, pady=1, fill="both", expand=True)
        frames = []
        for p in sorted((ASSETS / "splash").glob("f*.png")):
            try:
                frames.append(tk.PhotoImage(file=str(p)))
            except tk.TclError:
                pass
        self.frames, self.frame_i = frames, 0
        close = tk.Label(inner, text="✕", bg=BG, fg=MUTED, font=("TkDefaultFont", 11), cursor="hand2")
        close.place(relx=1.0, x=-12, y=8, anchor="ne")
        close.bind("<Button-1>", lambda _e: self._quit())
        self.logo = tk.Label(inner, bg=BG, bd=0, image=frames[0] if frames else "")
        self.logo.pack(pady=(26, 6))
        tk.Label(inner, text="Starting Valheim", bg=BG, fg=FG, font=("TkDefaultFont", 16, "bold")).pack()
        self.status = tk.StringVar(value="Starting Valheim…")
        self.status_lbl = tk.Label(inner, textvariable=self.status, bg=BG, fg=FG, font=("TkDefaultFont", 11),
                                   wraplength=330, justify="center")
        self.status_lbl.pack(pady=(8, 8))
        self.bar = tk.Canvas(inner, width=BAR_W, height=6, bg=TROUGH, highlightthickness=0, bd=0)
        self.bar.pack()
        self.fill = self.bar.create_rectangle(0, 0, 0, 6, fill=GREEN, width=0)
        self.detail = tk.StringVar(value="")
        tk.Label(inner, textvariable=self.detail, bg=BG, fg=MUTED, wraplength=320, justify="center",
                 font=("TkDefaultFont", 9)).pack(pady=(8, 4))
        if self.open_log:
            link = tk.Label(inner, text="Open game log", bg=BG, fg=MUTED, cursor="hand2", font=("TkDefaultFont", 9, "underline"))
            link.pack(pady=(4, 16))
            link.bind("<Button-1>", lambda _e: self._open_log())
        for w in (inner, self.logo):
            w.bind("<ButtonPress-1>", self._drag_start)
            w.bind("<B1-Motion>", self._drag)
        root.bind("<Escape>", lambda _e: self._quit())
        w, h = SIZE
        x, y = centered_position(root, w, h)
        root.geometry(f"{w}x{h}+{x}+{y}")
        root.deiconify()
        root.lift()
        try:
            root.attributes("-topmost", True)
            root.after(1500, lambda: root.attributes("-topmost", False))  # on top while it appears, then a normal window
        except tk.TclError:
            pass
        self.frame_i, self.sweep, self.view, self.closing = 0, 0, View(), False
        root.after(FRAME_MS, self._animate)
        root.after(0, self._poll)

    def _quit(self) -> None:
        self._stop = True
        try:
            self.root.destroy()
        except Exception:  # noqa: BLE001
            pass

    def _open_log(self) -> None:
        try:
            if self.open_log:
                self.open_log()
        except Exception:  # noqa: BLE001
            log.exception("couldn't open the game log")

    def _drag_start(self, e) -> None:
        self._dx, self._dy = e.x_root - self.root.winfo_x(), e.y_root - self.root.winfo_y()

    def _drag(self, e) -> None:
        self.root.geometry(f"+{e.x_root - self._dx}+{e.y_root - self._dy}")

    def _animate(self) -> None:
        if self._stop:
            return
        if self.frames and not self.view.failed:
            self.frame_i = (self.frame_i + 1) % len(self.frames)
            self.logo.configure(image=self.frames[self.frame_i])
        v = self.view
        if v.fraction is None:  # no number to show: a stripe sweeps back and forth
            self.sweep = (self.sweep + 6) % (2 * (BAR_W - 90))
            x = self.sweep if self.sweep < BAR_W - 90 else 2 * (BAR_W - 90) - self.sweep
            self.bar.coords(self.fill, x, 0, x + 90, 6)
        else:
            self.bar.coords(self.fill, 0, 0, BAR_W * max(0.0, min(1.0, v.fraction)), 6)
        self.root.after(FRAME_MS, self._animate)

    def _poll(self) -> None:
        if self._stop:
            self._quit()
            return
        try:
            v = self.get_view()
        except Exception:  # noqa: BLE001
            log.exception("splash couldn't read the launch")
            v = self.view
        self.view = v
        self.status.set(v.status)
        self.detail.set(v.detail)
        self.status_lbl.configure(fg=RED if v.failed else FG)
        self.bar.itemconfigure(self.fill, fill=RED if v.failed else GREEN)
        if v.done and not self.closing:
            self.closing = True
            self.root.after(CLOSE_AFTER_READY_MS, self._quit)
        self.root.after(POLL_MS, self._poll)


def selftest() -> int:
    """`--splash-selftest`: show the splash through a fake launch and exit. CI runs it on the built exe,
    because that is the only place the packaged Tcl/Tk can be checked. 0 = it worked."""
    for var in ("TCL_LIBRARY", "TK_LIBRARY"):  # the app runs without these (doorstop.child_env); so must the test
        os.environ.pop(var, None)
    t0 = time.monotonic()

    def fake() -> View:
        t = time.monotonic() - t0
        if t < 1.0:
            return View("Starting Valheim…")
        if t < 2.5:
            return View(f"Loading mods… {int((t - 1) * 40)} of 60", "Some Mod", min(0.99, (t - 1) / 1.5))
        return View("60 mods loaded. Valheim is opening!", "", 1.0, done=True)
    s = Splash(fake)
    if not s.start():
        print("splash selftest: no window could be opened", flush=True)
        return 1
    deadline = time.monotonic() + 30
    while s.alive and time.monotonic() < deadline:
        time.sleep(0.2)
    if s.alive:
        print("splash selftest: the window never closed", flush=True)
        return 1
    return 0
