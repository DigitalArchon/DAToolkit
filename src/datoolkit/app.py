"""Entry point: start the local server and open the desktop window."""

from __future__ import annotations

import argparse
import atexit
import fcntl
import os
import secrets
import shlex
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import uvicorn

from . import __version__, config, coredumps, disk, hostenv, recentguard
from .engine import Engine
from .hostenv import put_back, set_for_self
from .server.app import Launches, create_app, runtime_dir


def browser_opener(port: int, launches: Launches):
    """What opens the default browser on the app: on a one-time code (server.app.Launches), never the
    token, since what a browser is opened with is on its command line, which every user of this computer
    can read (/proc/<pid>/cmdline). (DA Vibe Manager's app.py, 41f957d, Nov 2026.)"""
    def open_in_browser() -> bool:
        # the browser started with the environment as it was (hostenv.open_url): not this app's GTK_USE_PORTAL=0;
        # whether one could be (the address to open by hand is printed either way)
        return hostenv.open_url(f"http://127.0.0.1:{port}/#c={launches.new()}")
    return open_in_browser


# held for as long as this process runs: see other_instance
_instance_lock = None

# How long the local server is given to start (the engine's start among it) before the app gives up
START_SECONDS = 30
# How long, once Quit or a signal asked it to, the server is given to stop (the sessions closed, the
# guacd container stopped) before the process ends without it: a loop held up by something that
# never answered never reads that it was asked
STOP_SECONDS = 10


def other_instance(directory: Path | None = None) -> str | None:
    """What to tell the technician when another DA Toolkit is already running with the same
    settings, or None when this is the only one. Each instance takes an advisory lock on a file in
    the config directory and keeps it until it ends (a crash lets go of it by itself); the one that
    finds it taken is the second. Two may run side by side, a case each: what keeps them from
    undoing each other's work is that neither saves settings over the other's newer ones
    (config.Config.save), a case is open in one of them at a time (case.Case), and the remote
    desktop service is stopped only by the last to use it (sessions/guac.py). This says so up
    front, so a refused save is no surprise."""
    global _instance_lock
    directory = config.private_dir(directory or config.config_dir())
    f = open(directory / "instance.lock", "a+")        # noqa: SIM115 - kept open: the lock is the open file
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.seek(0)
        pid = f.read().strip()
        f.close()
        return ("Another DA Toolkit is already running with these settings"
                + (f" (process {pid})" if pid.isdigit() else "") + ". Both work, a case each, but settings "
                "changed in one are refused in the other until it is restarted, and a case opens in only one "
                "of them at a time.")
    f.seek(0)
    f.truncate()
    f.write(str(os.getpid()))
    f.flush()
    _instance_lock = f
    return None


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Desktop:
    """What the page can't do itself inside the app window. WebKitGTK's async clipboard API is
    unreliable, so terminal copy/paste goes through GTK on the main thread, and exports are saved
    through the native Save dialog. The page reaches these through the local server
    (/api/desktop/..., main token only): pywebview's own JS bridge builds its functions with
    `new Function`, which the page's Content-Security-Policy rightly refuses."""

    def __init__(self, window=None):
        self._window = window

    def save_file(self, name: str, data: bytes):
        """Ask where to save `name` and write the bytes there; returns the path, or None if
        the technician cancelled. Blocks until the dialog closes: call it off the event loop.
        The folder chosen may be on a network share: the file is written by a process of its
        own, let go of when the share stops answering (disk.write_file, OSError). Until Nov 2026
        it was written here, and one that had gone kept the request, and Quit, waiting for good."""
        import webview

        name = os.path.basename(str(name)) or "export"
        chosen = self._window.create_file_dialog(webview.FileDialog.SAVE, directory=os.path.expanduser("~"),
                                                 save_filename=name)
        if not chosen:
            return None
        path = chosen if isinstance(chosen, str) else chosen[0]
        disk.write_file(Path(path), data)          # whole or not at all, this user's alone: it holds the case
        return path

    @staticmethod
    def _on_main(fn, timeout: float = 5.0):
        from gi.repository import GLib

        result: dict = {}
        done = threading.Event()

        def run():
            try:
                result["value"] = fn()
            finally:
                done.set()
            return False

        GLib.idle_add(run)
        done.wait(timeout)
        return result.get("value")

    def clipboard_get(self) -> str:
        from gi.repository import Gdk, Gtk

        return self._on_main(lambda: Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD).wait_for_text()) or ""

    def close(self) -> None:
        """Close the app window (POST /api/quit in the window: the server stopping alone left the
        window up, saying the connection was lost, until it was closed by hand). Its loop then
        ends, and main's finally puts the recent files list back and stops the server. pywebview's
        destroy hands the work to GTK's own thread, and first waits for the window to be shown:
        so from a thread of its own, never holding up the caller's loop."""
        window = self._window
        if window is not None:
            threading.Thread(target=window.destroy, name="close-window", daemon=True).start()

    def clipboard_set(self, text: str) -> None:
        from gi.repository import Gdk, Gtk

        def set_text():
            cb = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
            cb.set_text(text, -1)
            cb.store()

        self._on_main(set_text)


WEBKIT_INSTALL = ("Ubuntu, Mint, Debian: sudo apt install gir1.2-webkit2-4.1 · Fedora: sudo dnf install webkit2gtk4.1 · "
                  "Arch, CachyOS: sudo pacman -S webkit2gtk-4.1")


HOST_TYPELIB_DIRS = ("/usr/lib64/girepository-1.0", "/usr/lib/x86_64-linux-gnu/girepository-1.0",
                     "/usr/lib/girepository-1.0")


def desktop_id() -> str:
    """The name the window identifies itself by (X11 WM_CLASS, Wayland app_id). Desktops find
    the window's icon by matching it to an installed .desktop file: KWin on Wayland only by
    exact file name. AppImage integrators (AppImageLauncher, Gear Lever, ...) install our
    datoolkit.desktop under a name of their own, so when running from an AppImage, use the name
    of the installed entry that launches this AppImage; otherwise "datoolkit"."""
    appimage = os.environ.get("APPIMAGE")
    if not appimage:
        return "datoolkit"
    target = os.path.realpath(appimage)
    data_home = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
    dirs = [data_home] + (os.environ.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share").split(":")
    for base in dict.fromkeys(d for d in dirs if d):
        apps = Path(base) / "applications"
        try:
            entries = sorted(apps.rglob("*.desktop"))
        except OSError:
            continue
        for f in entries:
            try:
                lines = f.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                continue
            for line in lines:
                key, _, value = line.partition("=")
                key, value = key.strip(), value.strip()
                if key == "TryExec" and value:
                    program = value                       # a plain path
                elif key == "Exec" and value:
                    try:
                        program = shlex.split(value)[0]   # a command line, the path maybe quoted
                    except (ValueError, IndexError):
                        continue
                else:
                    continue
                if os.path.realpath(os.path.expanduser(program)) == target:
                    # a desktop-file id: the path under applications/, with "/" as "-"
                    return str(f.relative_to(apps))[:-len(".desktop")].replace("/", "-")
    return "datoolkit"


def window_icon() -> str | None:
    """The icon file for the window itself (X11 shows it; Wayland takes the desktop entry's)."""
    appdir = os.environ.get("APPDIR")
    for path in ([Path(appdir) / "datoolkit.png"] if appdir else []) + [Path(__file__).parent / "web" / "icon.svg"]:
        if not path.is_file():
            continue
        try:
            import gi
            gi.require_version("GdkPixbuf", "2.0")
            from gi.repository import GdkPixbuf
            GdkPixbuf.Pixbuf.new_from_file(str(path))    # GTK would refuse a file it can't load
            return str(path)
        except Exception:  # noqa: BLE001 - no loader for it: try the next, or go without
            continue
    return None


def _bundled_girepository() -> None:
    """Fill gaps in the host's GObject introspection, from copies bundled in the AppImage (outside
    it there are none, and this does nothing). The host's own always win:
    - PyGObject is built against girepository-2.0, which Fedora and Arch ship inside GLib but
      Debian and Ubuntu package separately (libgirepository-2.0-0) and don't always install. If
      the host has none, the bundled copy is loaded under the same soname, so PyGObject's import
      finds it already loaded.
    - GTK's typelibs refer to base ones (xlib, cairo, freetype, ...) that Arch ships separately
      (gobject-introspection-runtime). Only those the host lacks are added to the search path,
      for this process only (child programs get the original, see hostenv)."""
    import ctypes

    fallback = Path(sys.executable).resolve().parents[2] / "lib/girepository-fallback"
    if not fallback.is_dir():
        return
    try:
        ctypes.CDLL("libgirepository-2.0.so.0")
    except OSError:
        ctypes.CDLL(str(fallback / "libgirepository-2.0.so.0"), mode=ctypes.RTLD_GLOBAL)
    missing = [str(d) for d in sorted((fallback / "typelibs").glob("*"))
               if not any(os.path.exists(f"{h}/{d.name}.typelib") for h in HOST_TYPELIB_DIRS)]
    if missing:
        current = os.environ.get("GI_TYPELIB_PATH")
        set_for_self("GI_TYPELIB_PATH", ":".join(missing + ([current] if current else [])))


# The app window's size where the screen has room for it, and the least it may be made
WINDOW_SIZE = (1500, 950)
WINDOW_MIN = (900, 600)
# of the work area at most, each way: the window's frame and the desktop's panels take the rest
WINDOW_SHARE = 0.9


def work_area() -> tuple[int, int] | None:
    """The width and height of the work area of the monitor the window will most likely open on
    (the primary one, else the first), or None where GDK can't say. On Wayland GTK 3 knows no
    panels, so this is the monitor's whole size there (WINDOW_SHARE leaves room for them)."""
    try:
        import gi

        gi.require_version("Gdk", "3.0")
        from gi.repository import Gdk

        display = Gdk.Display.get_default()
        if display is None:
            return None
        monitor = display.get_primary_monitor() or (display.get_monitor(0) if display.get_n_monitors() else None)
        if monitor is None:
            return None
        rect = monitor.get_workarea()
        return (rect.width, rect.height) if rect.width > 0 and rect.height > 0 else None
    except Exception:  # noqa: BLE001 - no GDK, no display: the window keeps its usual size
        return None


def window_geometry(area: tuple[int, int] | None) -> tuple[tuple[int, int], tuple[int, int]]:
    """(size, least size) of the app window on a work area of `area` (width, height): the usual
    size where it fits in WINDOW_SHARE of the area, else that share; the least size never more than
    the size. Until Nov 2026 the window always opened 1500 wide: on a 1280-pixel screen (KDE on
    Wayland) its right side, Settings among it, was off the screen until it was maximised."""
    if not area:
        return WINDOW_SIZE, WINDOW_MIN
    room = (max(1, int(area[0] * WINDOW_SHARE)), max(1, int(area[1] * WINDOW_SHARE)))
    size = (min(WINDOW_SIZE[0], room[0]), min(WINDOW_SIZE[1], room[1]))
    return size, (min(WINDOW_MIN[0], size[0]), min(WINDOW_MIN[1], size[1]))


def create_main_window(webview, url: str):
    """The app window, fitted to the screen it opens on (window_geometry)."""
    size, least = window_geometry(work_area())
    return webview.create_window("DA Toolkit", url, width=size[0], height=size[1], min_size=least)


def harden_window(webview) -> None:
    """The app window's WebKit settings, before it starts: a file:// page may not read other files
    (pywebview allows it by default). Nothing of DA Toolkit's is file://: the page is the local
    server's, and a file dropped on the window would otherwise load in it as one (the page
    cancels drops too: app.js cancelDrop). Links meant for elsewhere still open in the browser."""
    webview.settings["ALLOW_FILE_URLS"] = False
    webview.settings["OPEN_EXTERNAL_LINKS_IN_BROWSER"] = True


def own_dialogs() -> None:
    """GTK's own file dialogs in the app window, never the desktop portal's, where the environment
    asks GTK for the portal's (GTK_USE_PORTAL=1, which some KDE desktops set). The app isn't
    dumpable (coredumps.py), and xdg-desktop-portal refuses every request of a process that isn't
    ("Portal operation not allowed: Unable to open /proc/PID/root", measured with 1.20.0), so the
    window's Attach photo dialog would never open. GTK and GLib read the variable once, as GTK
    starts: set before it does, for this process only (programs it starts get the value it was:
    hostenv). DA Toolkit uses the portal for nothing else."""
    if os.environ.get("GTK_USE_PORTAL", "").startswith("1"):
        set_for_self("GTK_USE_PORTAL", "0")


def window_problem() -> str | None:
    """Why the app window can't open here (no WebKitGTK, no display), or None if it can."""
    if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        return "There is no graphical display."
    try:
        _bundled_girepository()
        import gi

        gi.require_version("Gtk", "3.0")
        gi.require_version("WebKit2", "4.1")
        from gi.repository import Gtk, WebKit2  # noqa: F401
    except Exception as e:  # noqa: BLE001 - a missing typelib, an old GLib, a broken install: all mean "no window"
        return f"The app window needs WebKitGTK 4.1, which isn't installed ({e}). Install it ({WEBKIT_INSTALL})"
    return None


def _gvariant_text(text: str) -> str:
    """`text` as a GVariant string in its text form (what gdbus call reads), quoted and escaped."""
    escaped = text.replace("\\", "\\\\").replace("'", "\\'").replace("\n", "\\n")
    return f"'{escaped}'"


def check_telemetry() -> list[str]:
    """--check-telemetry: what, if anything, this copy of DA Toolkit could send telemetry with as it starts
    (no_telemetry.problems, once the server's modules are loaded, OpenTelemetry's API with them), said to
    the technician: [] for nothing found. It sees only this copy as it runs, and says so: not what else
    on the computer may report (DA Vibe Manager's)."""
    from . import no_telemetry
    from .server import app as _server         # noqa: F401 - FastAPI and what it loads, as the app runs with them

    found = no_telemetry.problems()
    if found:
        print("DA Toolkit found what could send telemetry:", *(f"- {p}" for p in found),
              "This checks only this copy of DA Toolkit as it runs.", sep="\n")
    else:
        print("DA Toolkit found nothing that would send telemetry: no switch for it is set, every off switch is, "
              "no known telemetry code is loaded, and OpenTelemetry's providers are its no-op ones. This checks "
              "only this copy of DA Toolkit as it runs.")
    return found


def tell_desktop(summary: str, body: str = "") -> None:
    """`summary` as a desktop notification, for whoever opened DA Toolkit from the menu, who has no terminal to read
    it in: until Nov 2026 a start that failed ("didn't start within 30 seconds") said so on stderr alone, and the
    window simply never came. Sent by gdbus (GLib's own, there wherever the window can open), a program of its own
    that is never waited for: the process ends right after, and a notification service that doesn't answer holds up
    nothing of DA Toolkit's. Only in a desktop session, and only when stderr isn't a terminal, which shows it already.
    Nothing is said if it can't be sent."""
    if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        return
    try:
        if sys.stderr.isatty():
            return
    except (AttributeError, ValueError):     # no stderr, or a closed one: the desktop is the only way to say it
        pass
    # each parameter in GVariant's text form, typed: a bare -1 (the server's own timeout) was taken by gdbus for an
    # option, and nothing was shown (seen in the lab, Fedora 44)
    argv = ["gdbus", "call", "--session", "--dest", "org.freedesktop.Notifications",
            "--object-path", "/org/freedesktop/Notifications", "--method", "org.freedesktop.Notifications.Notify",
            _gvariant_text("DA Toolkit"), "uint32 0", "''", _gvariant_text(summary), _gvariant_text(body), "@as []",
            "@a{sv} {}", "int32 -1"]
    try:
        subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True, env=hostenv.host_env())
    except OSError:                           # no gdbus here: stderr has it
        pass


def stop_on_signals(server) -> threading.Event:
    """In the browser, the signals that end DA Toolkit (Ctrl+C, SIGTERM, a logout's SIGHUP) ask the
    server to stop, as Quit does, so the engine closes the sessions, stops the guacd container and
    takes its runtime files away; a second one stops without waiting for open requests, and ends
    the process at once (the event returned is set then: see wait_for_server). Until Nov 2026
    Ctrl+C was a KeyboardInterrupt in the main thread's join of the server's thread, which Python
    3.12 then takes for ended: the process left with that thread killed and none of this done,
    and SIGTERM and SIGHUP had no handler at all. (The app window has its own: on_started.)"""
    again = threading.Event()

    def stop(signum, frame) -> None:
        if server.should_exit:
            server.force_exit = True
            again.set()
        server.should_exit = True
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, stop)
    return again


def wait_for_server(thread: threading.Thread, server, again: threading.Event | None = None,
                    stop_seconds: float | None = None) -> None:
    """In the browser: until the server's thread ends (Quit in the page, a signal), but once it
    was asked to stop, no longer than STOP_SECONDS, and not at all after a second signal. The
    server reads that it was asked from its event loop: one held up by something that never
    answered never would, and until Nov 2026 the process then stayed for good, Ctrl+C and
    SIGTERM read and nothing done about them. What isn't done by then is let go (leave)."""
    stop_seconds = STOP_SECONDS if stop_seconds is None else stop_seconds
    asked = None
    while thread.is_alive():
        thread.join(0.2)
        if server.should_exit:
            asked = asked if asked is not None else time.monotonic()
            if (again is not None and again.is_set()) or time.monotonic() - asked >= stop_seconds:
                return


def leave(code: int = 0) -> int:
    """Once the app is done (its window closed, its server stopped or given up on), the process
    ends. Python would first wait for every worker thread that isn't a daemon: those of
    asyncio.to_thread (a dialog's file being written, a container being stopped) and each task
    queued for them, with no limit, and for good if one waits on a share that has gone or a
    program that doesn't answer; asyncio.run's own shutdown waits up to five minutes for them.
    With anything but this thread still running, the process ends here, after the exit handlers
    have run and the output is flushed: what was running was for an app that is no longer
    there. Otherwise it ends as usual. (DA Media Browser's gui/app.py _leave, Nov 2026.)"""
    main_thread = threading.main_thread()
    if not any(t.is_alive() and t is not main_thread for t in threading.enumerate()):
        return code
    atexit._run_exitfuncs()
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except Exception:  # noqa: BLE001 - closed or gone: nothing to flush
            pass
    os._exit(code)


def quit_app(server, desktop: Desktop | None) -> None:
    """POST /api/quit: the server stops, and in the app window the window closes too."""
    server.should_exit = True
    if desktop is not None:
        desktop.close()


def main(argv: list[str] | None = None) -> None:
    coredumps.no_core_dumps()          # it will hold keys and passwords: none of it to a core file
    hostenv.browsers_get_the_original_environment()     # the window's links too (pywebview's webbrowser.open)
    ap = argparse.ArgumentParser(prog="datoolkit", description="Gated AI diagnostic console")
    ap.add_argument("--version", action="version", version=f"DA Toolkit {__version__}")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--browser", action="store_true",
                      help="open in the default web browser instead of the app window")
    mode.add_argument("--window", action="store_true",
                      help="open the app window even if Settings say to use the browser")
    ap.add_argument("--no-open", action="store_true",
                    help="with the browser: only print the URL (for opening it yourself)")
    ap.add_argument("--port", type=int, default=0, help="port to listen on (default: random)")
    ap.add_argument("--check-telemetry", action="store_true",
                    help="report what this copy, as it runs, could send telemetry with, then exit "
                         "(docs/security-and-privacy.md)")
    args = ap.parse_args(argv)
    if args.check_telemetry:
        raise SystemExit(1 if check_telemetry() else 0)
    if args.window and args.no_open:
        # --no-open prints the address for a browser; until Nov 2026 it won over --window without a word
        ap.error("--no-open goes with the browser (it prints the address to open): leave out --window")

    token = secrets.token_urlsafe(32)
    port = args.port or _free_port()
    cfg, notice = config.load_or_set_aside()
    if cfg.newer_format is not None:
        # said once, as the app starts: every setting changed here would otherwise seem kept
        notice = (f"{notice} Your settings were saved by a newer DA Toolkit. This one uses what it knows of them "
                  "and doesn't save over them, so changes made to them here aren't kept.").strip()
    if notice:
        print(notice, file=sys.stderr)
    second = other_instance()
    if second:
        notice = f"{notice} {second}".strip()
        print(second, file=sys.stderr)
    use_browser = args.browser or args.no_open or (cfg.settings.ui_mode == "browser" and not args.window)
    if not use_browser:
        own_dialogs()                  # before GTK starts
        problem = window_problem()
        if problem:
            put_back("GTK_USE_PORTAL")     # the browser that opens instead uses what the desktop asks
            use_browser, why = True, f"{problem}. Running in your web browser until then."
            notice = f"{notice} {why}".strip()
            print(why, file=sys.stderr)
    desktop = None if use_browser else Desktop()

    def make_engine(emit):
        engine = Engine(cfg, emit, runtime_dir())
        engine.ui_notice = notice
        return engine

    launches = Launches()
    app = create_app(token, make_engine, desktop, on_quit=lambda: quit_app(server, desktop), launches=launches)
    # timeout_graceful_shutdown: a request waiting on the technician (a certificate's question, a password)
    # doesn't hold up Quit; until Nov 2026 the process stayed for as long as the question did, five minutes
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning",
                                           ws_max_size=16 * 1024 * 1024, timeout_graceful_shutdown=3))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    started = time.monotonic()
    while not server.started:
        if not thread.is_alive():
            tell_desktop("DA Toolkit didn't start", "Its local server failed to start. Start it from a terminal "
                         "(the AppImage, or datoolkit) to see why.")
            raise SystemExit("Server failed to start.")
        if time.monotonic() - started > START_SECONDS:
            # the engine's start held up by something that didn't answer: said, and the process ends (run)
            server.should_exit = True
            said = f"DA Toolkit's local server didn't start within {START_SECONDS} seconds."
            tell_desktop("DA Toolkit didn't start", f"{said} Something it reads as it starts didn't answer: its data "
                         "folder on a network share that has gone, perhaps. Try again once it answers.")
            raise SystemExit(said)
        time.sleep(0.05)

    url = f"http://127.0.0.1:{port}/?t={token}"
    try:
        if use_browser:
            again = stop_on_signals(server)
            # for the user's own terminal, to open by hand: the token in the fragment, which a browser
            # never sends, so it is in no request's first line
            url = f"http://127.0.0.1:{port}/#t={token}"
            print(f"DA Toolkit running. Open this URL (keep it private - it grants terminal access):\n{url}",
                  flush=True)
            if not args.no_open:
                browser_opener(port, launches)()     # on a one-time code: see browser_opener
            wait_for_server(thread, server, again)     # until Quit in the page, or Ctrl+C
        else:
            import webview
            from gi.repository import GLib

            # the window's class and Wayland app_id, which desktops match to our desktop entry (and its
            # icon); under `python -m datoolkit` it would otherwise be "__main__.py"
            GLib.set_prgname(desktop_id())
            GLib.set_application_name("DA Toolkit")
            desktop._window = create_main_window(webview, url + "&desktop=1")
            window = desktop._window

            def on_started():
                from gi.repository import GLib

                def close(*_):
                    window.destroy()
                    return False

                for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
                    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, sig, close)

            harden_window(webview)
            # the Save dialog's file and the Attach photo button's kept out of the desktop's recent
            # files list (recentguard): pywebview's own dialog, and WebKit's for the page
            recentguard.guard_pywebview(window)
            webview.start(on_started, gui="gtk", private_mode=True, icon=window_icon())
    except KeyboardInterrupt:
        pass
    finally:
        recentguard.put_back()          # GTK writes the list from its model as the loop ends
        server.should_exit = True
        # in the browser, wait_for_server has waited for it already, as long as it is waited for
        thread.join(timeout=1 if use_browser else 5)


def run(argv: list[str] | None = None) -> None:
    """The command's entry point (`datoolkit`, `python -m datoolkit`): main, and then the process
    ends, whatever is still running (leave). main alone returns to its caller (the tests)."""
    import traceback

    try:
        code = main(argv)
    except SystemExit as e:
        code = e.code
    except KeyboardInterrupt:
        code = 130
    except Exception:  # noqa: BLE001 - said as Python would, and the process still ends
        traceback.print_exc()
        code = 1
    if code is None:
        code = 0
    elif not isinstance(code, int):
        print(code, file=sys.stderr)
        code = 1
    leave(code)
    raise SystemExit(code)


if __name__ == "__main__":
    run()
