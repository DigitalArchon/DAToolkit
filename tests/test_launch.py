"""How DAToolkit starts: app window or browser, the fallback, Quit, and a clean environment for
the programs it starts (it may run from an AppImage)."""

import asyncio
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI

from datoolkit import app as app_mod
from datoolkit.engine import UserError
from datoolkit.hostenv import host_env
from datoolkit.server.app import create_app

from test_engine import env  # noqa: F401


def test_no_display_means_no_window(monkeypatch):
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    assert "no graphical display" in app_mod.window_problem()


def test_missing_webkit_says_what_to_install(monkeypatch):
    gi = pytest.importorskip("gi")      # PyGObject: the system's, which a plain venv (CI's) doesn't see

    monkeypatch.setenv("DISPLAY", ":99")

    def refuse(namespace, version):
        if namespace == "WebKit2":
            raise ValueError("Namespace WebKit2 not available")
    monkeypatch.setattr(gi, "require_version", refuse)
    problem = app_mod.window_problem()
    assert "WebKitGTK 4.1" in problem and "gir1.2-webkit2-4.1" in problem and "webkit2gtk4.1" in problem


async def test_open_in_setting_is_validated(env):  # noqa: F811
    engine, _, _ = env
    with pytest.raises(UserError):
        engine.save_settings({"ui_mode": "tab"})
    engine.save_settings({"ui_mode": "browser"})
    assert engine.cfg.settings.ui_mode == "browser"
    engine.ui_notice = "Running in your web browser until then."
    assert engine.snapshot()["ui_notice"] == "Running in your web browser until then."


async def test_quit_needs_the_token_and_only_exists_when_it_can_quit(env, tmp_path):  # noqa: F811
    engine, _, _ = env
    quit_called = asyncio.Event()
    app: FastAPI = create_app("main", lambda emit: engine, companion_dir=tmp_path, on_quit=quit_called.set)
    app.state.engine = engine
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        assert (await c.post("/api/quit", headers={"x-token": "nope"})).status_code == 403
        assert (await c.post("/api/quit", headers={"x-token": "main"})).status_code == 200
        await asyncio.wait_for(quit_called.wait(), 2)
    plain: FastAPI = create_app("main", lambda emit: engine, companion_dir=tmp_path)
    plain.state.engine = engine
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=plain), base_url="http://t") as c:
        assert (await c.post("/api/quit", headers={"x-token": "main"})).status_code == 404


def test_appimage_variables_stay_out_of_child_programs(monkeypatch):
    monkeypatch.setenv("APPDIR", "/tmp/.mount_DAToolkit")
    monkeypatch.setenv("APPIMAGE", "/home/x/DAToolkit.AppImage")
    monkeypatch.setenv("HOME_TEST_KEEP", "1")
    env = host_env(TERM="xterm-256color")
    assert "APPDIR" not in env and "APPIMAGE" not in env
    assert env["HOME_TEST_KEEP"] == "1" and env["TERM"] == "xterm-256color"


async def test_a_terminal_session_doesnt_see_the_appimage(env, monkeypatch):  # noqa: F811
    engine, _, _ = env
    monkeypatch.setenv("APPDIR", "/tmp/.mount_DAToolkit")
    engine.new_case("env", "open")
    sess = engine.sessions.spawn("probe", ["/bin/sh", "-c", 'echo "appdir=[${APPDIR:-}] term=$TERM"; sleep 0.2'], {},
                                 name="probe", kind="local")
    for _ in range(100):
        if b"appdir=" in sess.backlog:
            break
        await asyncio.sleep(0.02)
    assert b"appdir=[] term=xterm-256color" in bytes(sess.backlog)
    engine.sessions.close_all()


def test_a_variable_changed_for_datoolkit_itself_reaches_children_unchanged(monkeypatch):
    from datoolkit import hostenv

    monkeypatch.setattr(hostenv, "ORIGINAL", {})
    monkeypatch.delenv("GI_TYPELIB_PATH", raising=False)
    monkeypatch.setenv("XDG_DATA_DIRS", "/usr/share")
    hostenv.set_for_self("GI_TYPELIB_PATH", "/appimage/typelibs/xlib-2.0")
    hostenv.set_for_self("XDG_DATA_DIRS", "/appimage/share:/usr/share")
    env = host_env()
    assert "GI_TYPELIB_PATH" not in env and env["XDG_DATA_DIRS"] == "/usr/share"


def test_the_window_takes_the_name_of_the_installed_desktop_entry(tmp_path, monkeypatch):
    from datoolkit.app import desktop_id
    img = tmp_path / "Apps" / "DA Toolkit.AppImage"
    img.parent.mkdir()
    img.write_bytes(b"")
    (tmp_path / "link.AppImage").symlink_to(img)
    home, sys_dir = tmp_path / "home", tmp_path / "sys"
    (home / "applications" / "kde").mkdir(parents=True)
    (sys_dir / "applications").mkdir(parents=True)
    monkeypatch.setenv("XDG_DATA_HOME", str(home))
    monkeypatch.setenv("XDG_DATA_DIRS", str(sys_dir))
    monkeypatch.delenv("APPIMAGE", raising=False)
    assert desktop_id() == "datoolkit"                         # not an AppImage
    monkeypatch.setenv("APPIMAGE", str(img))
    (home / "applications" / "other.desktop").write_text("[Desktop Entry]\nExec=/usr/bin/other %U\n")
    assert desktop_id() == "datoolkit"                         # AppImage, but not integrated
    # AppImageLauncher style: its own file name, the AppImage path quoted, reached through a link
    (home / "applications" / "appimagekit_5c1e-DA_Toolkit.desktop").write_text(
        f'[Desktop Entry]\nName=DA Toolkit\nExec="{tmp_path / "link.AppImage"}" %U\n')
    assert desktop_id() == "appimagekit_5c1e-DA_Toolkit"
    (home / "applications" / "appimagekit_5c1e-DA_Toolkit.desktop").unlink()
    (home / "applications" / "kde" / "datoolkit.desktop").write_text(f"[Desktop Entry]\nTryExec={img}\nExec=x\n")
    assert desktop_id() == "kde-datoolkit"                     # a subdirectory joins the id with "-"


def test_the_window_icon_is_one_gtk_can_load(tmp_path, monkeypatch):
    pytest.importorskip("gi")           # GTK's own loader decides, and needs PyGObject
    from datoolkit.app import window_icon
    monkeypatch.delenv("APPDIR", raising=False)
    assert window_icon().endswith("icon.svg")
    monkeypatch.setenv("APPDIR", str(tmp_path))
    (tmp_path / "datoolkit.png").write_bytes(b"not a png")    # unreadable: falls back
    assert window_icon().endswith("icon.svg")


async def test_bad_requests_get_a_400_and_a_refused_settings_save_changes_nothing(env, tmp_path):  # noqa: F811
    engine, _, _ = env
    app: FastAPI = create_app("main", lambda emit: engine, companion_dir=tmp_path)
    app.state.engine = engine
    app.state.companion.add_device("test phone", "phone")
    m = {"x-token": "main"}
    engine.new_case("c", "open")
    engine.queue.add("c", [{"session_id": "s", "command": "uptime", "risk": "read_only"}])
    font, scroll = engine.cfg.settings.font_size, engine.cfg.settings.scrollback
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        assert (await c.post("/api/case", json={"name": None}, headers=m)).status_code == 200    # an untitled case
        engine.queue.add("c", [{"session_id": "s", "command": "uptime", "risk": "read_only"}])
        for path, body in (("/api/case", {"name": "x", "sensitivity": "secret"}),
                           ("/api/queue/1/move", {"delta": "up"}), ("/api/settings", {"font_size": "big"}),
                           ("/api/hosts", {"host": {"name": "h", "kind": "ssh", "host": "h.lan", "port": "22a"}}),
                           ("/api/settings", {"font_size": 22, "scrollback": 50000, "companion_port": 443})):
            r = await c.post(path, json=body, headers=m)
            assert r.status_code == 400 and r.json()["error"], (path, body, r.status_code)
        assert (engine.cfg.settings.font_size, engine.cfg.settings.scrollback) == (font, scroll)
        # each number is held to what it can be, and refused in the words Settings → General labels it with
        for body, said in (({"font_size": 999}, "Terminal font size must be a whole number from 6 to 40."),
                           ({"capture_max_lines": 0}, "Max lines per result must be a whole number of 1 or more."),
                           ({"scrollback": 5}, "Terminal scrollback must be a whole number of 100 or more."),
                           ({"context_warn_tokens": 1.5}, "Warn when prompt tokens exceed must be a whole number of 1000 or more."),
                           ({"capture_max_chars": 2.5}, "Max characters per result must be a whole number of 1 or more.")):
            r = await c.post("/api/settings", json=body, headers=m)
            assert (r.status_code, r.json()["error"]) == (400, said), body
        assert (await c.post("/api/settings", json={"font_size": 16.0, "capture_max_chars": "30000"}, headers=m)).status_code == 200
        assert (engine.cfg.settings.font_size, engine.cfg.settings.capture_max_chars) == (16, 30000)
        # a token with characters outside ASCII is a wrong token, on both ports, not a crash
        assert (await c.get("/api/state", headers={"x-token": "tök".encode("latin-1")})).status_code == 403
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app.state.companion.app), base_url="http://t") as c:
        assert (await c.get("/api/companion/state", headers={"x-token": "tök".encode("latin-1")})).status_code == 403


def test_the_browser_is_opened_on_a_one_time_code_never_the_token(monkeypatch, capsys):
    """A browser's command line shows every user of this computer what it was opened with: it was the
    token (?t=…), which gave them terminal access for as long as the app ran. (DA Vibe Manager's test.)"""
    import uvicorn

    from datoolkit import hostenv
    from datoolkit.app import browser_opener
    from datoolkit.server.app import Launches

    opened, launches = [], Launches()
    # as hostenv.open_url starts the technician's browser (BROWSER's command, or xdg-open)
    monkeypatch.setattr(hostenv, "_browsers", lambda url: [["xdg-open", url]])
    monkeypatch.setattr(hostenv, "_launch", lambda argv: opened.append(argv[-1]) or True)
    assert browser_opener(8123, launches)()
    assert browser_opener(8123, launches)()             # a second launch: a code of its own
    assert all(u.startswith("http://127.0.0.1:8123/#c=") and "t=" not in u for u in opened)
    first, second = (u.split("#c=")[1] for u in opened)
    assert first != second and launches.take(second) and launches.take(first)
    assert not launches.take(first)                       # once

    class Server:                      # starts, and is done at once
        def __init__(self, config):
            self.started, self.should_exit = False, False

        def run(self):
            self.started = True

    opened.clear()
    monkeypatch.setattr(uvicorn, "Server", Server)
    app_mod.main(["--browser", "--port", "48577"])
    assert len(opened) == 1 and opened[0].startswith("http://127.0.0.1:48577/#c=")
    printed = capsys.readouterr().out                      # to open by hand, in the user's own terminal
    token = printed.split("#t=", 1)[1].split()[0]
    assert len(token) > 30 and token not in opened[0]


def test_a_launch_code_is_good_once_briefly_and_only_to_this_user(monkeypatch):
    import os

    from datoolkit.server import app as server_mod

    launches = server_mod.Launches()
    code = launches.new()
    assert not launches.take("guessed") and not launches.take(code + "x")
    monkeypatch.setattr(server_mod, "peer_uid", lambda peer, server: os.getuid() + 1)
    assert not launches.take(code, ("127.0.0.1", 40000), ("127.0.0.1", 8123))     # another user's process
    monkeypatch.setattr(server_mod, "peer_uid", lambda peer, server: os.getuid())
    assert launches.take(code, ("127.0.0.1", 40001), ("127.0.0.1", 8123))         # still this user's to use
    late = launches.new()
    monkeypatch.setattr(server_mod.time, "monotonic",
                        lambda real=server_mod.time.monotonic: real() + server_mod.LAUNCH_SECONDS + 1)
    assert not launches.take(late)


def test_the_peer_of_a_loopback_connection_is_known_by_its_user():
    import os
    import socket

    from datoolkit.server.app import peer_uid

    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    client = socket.create_connection(server.getsockname())
    try:
        assert peer_uid(client.getsockname(), server.getsockname()) == os.getuid()
        assert peer_uid(("127.0.0.1", 1), server.getsockname()) is None
    finally:
        client.close()
        server.close()


async def test_the_page_exchanges_its_code_for_the_token_and_nothing_else_does(env, tmp_path):  # noqa: F811
    from datoolkit.server.app import Launches

    engine, _, _ = env
    launches = Launches()
    app: FastAPI = create_app("secret", lambda emit: engine, companion_dir=tmp_path, launches=launches)
    app.state.engine = engine
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as c:
        code = launches.new()
        r = await c.post("/api/launch", json={"code": code})
        assert r.status_code == 200 and r.json() == {"token": "secret"}
        r = await c.post("/api/launch", json={"code": code})
        assert r.status_code == 403 and "used already" in r.json()["error"]
        assert (await c.post("/api/launch", json={"code": "nope"})).status_code == 403
        assert (await c.post("/api/launch", content=b"x" * 2000)).status_code == 413     # nothing big read
        assert (await c.post("/api/launch", content=b"{")).status_code == 403
        assert (await c.post("/api/state", headers={})).status_code == 403              # the rest needs the token


def test_the_app_window_lets_no_file_page_read_other_files():
    """pywebview's default lets a file:// page read other files, and a file dropped on the window
    loaded in it as one; nothing of DA Toolkit's is file://."""
    import types

    fake = types.SimpleNamespace(settings={"ALLOW_FILE_URLS": True, "OPEN_EXTERNAL_LINKS_IN_BROWSER": True})
    app_mod.harden_window(fake)
    assert fake.settings == {"ALLOW_FILE_URLS": False, "OPEN_EXTERNAL_LINKS_IN_BROWSER": True}
    web = Path(app_mod.__file__).parent / "web"
    for name in ("app.js", "index.html"):           # no address of the page's own is a file's (comments aside)
        code = "\n".join(line for line in (web / name).read_text().splitlines() if not line.lstrip().startswith("//"))
        assert "file://" not in code, name


@pytest.mark.parametrize("area, size, least", [
    ((1280, 800), (1152, 720), (900, 600)),       # a 1280-pixel screen: 1500 wide put Settings off it
    ((1366, 768), (1229, 691), (900, 600)),
    ((1920, 1080), (1500, 950), (900, 600)),      # room for the usual size: unchanged
    ((800, 600), (720, 540), (720, 540)),         # smaller than the least size: that follows the screen too
    (None, (1500, 950), (900, 600)),              # GDK can't say: as before
])
def test_the_window_fits_the_work_area_it_opens_on(area, size, least):
    assert app_mod.window_geometry(area) == (size, least)


def test_the_window_is_created_at_the_fitted_size(monkeypatch):
    made = {}

    class FakeWebview:
        @staticmethod
        def create_window(title, url, **kw):
            made.update(kw, title=title, url=url)
            return "window"

    monkeypatch.setattr(app_mod, "work_area", lambda: (1280, 770))
    assert app_mod.create_main_window(FakeWebview, "http://127.0.0.1:1/?t=x&desktop=1") == "window"
    assert (made["width"], made["height"], made["min_size"]) == (1152, 693, (900, 600))
    assert made["url"].endswith("&desktop=1")


def test_the_work_area_is_read_from_the_screen_gdk_opens_on(tmp_path):
    """GDK's own answer on a real (virtual) 1280x800 screen, in a process of its own."""
    import importlib.util
    import json
    import shutil
    import subprocess
    import sys

    if not shutil.which("xvfb-run") or importlib.util.find_spec("gi") is None:
        pytest.skip("needs Xvfb and PyGObject")
    code = ("import json; from datoolkit import app; a = app.work_area(); "
            "print(json.dumps([a, app.window_geometry(a)]))")
    child_env = {k: v for k, v in __import__("os").environ.items() if k not in ("DISPLAY", "WAYLAND_DISPLAY")}
    child_env.update(HOME=str(tmp_path), XDG_RUNTIME_DIR=str(tmp_path), GDK_BACKEND="x11")
    out = subprocess.run(["xvfb-run", "-a", "-s", "-screen 0 1280x800x24 -nolisten tcp", sys.executable, "-c", code],
                         capture_output=True, text=True, timeout=60, env=child_env)
    area, (size, least) = json.loads(out.stdout.strip().splitlines()[-1])
    assert area == [1280, 800]
    assert size == [1152, 720] and least == [900, 600]


def test_quit_in_the_window_closes_the_window_too():
    """POST /api/quit in the app window stopped only the server: the window stayed, saying the
    connection was lost."""
    import threading
    import types

    closed = threading.Event()
    window = types.SimpleNamespace(destroy=closed.set)
    server = types.SimpleNamespace(should_exit=False)
    app_mod.quit_app(server, app_mod.Desktop(window))
    assert server.should_exit
    assert closed.wait(2)
    browser = types.SimpleNamespace(should_exit=False)
    app_mod.quit_app(browser, None)                # in the browser there is no window to close
    assert browser.should_exit
    app_mod.Desktop(None).close()                  # a window not made yet: nothing to close


def _start_in_browser_mode(tmp_path):
    """DA Toolkit as `datoolkit --no-open` runs it, in a process of its own with its own folders:
    (process, port, token, its runtime directory's parent)."""
    import os
    import shutil
    import socket
    import subprocess
    import sys
    import tempfile

    run = Path(tempfile.mkdtemp(prefix="dat-"))      # short: the askpass socket's path must fit
    env = {k: v for k, v in os.environ.items() if k not in ("DISPLAY", "WAYLAND_DISPLAY")}
    env.update(HOME=str(tmp_path / "home"), XDG_CONFIG_HOME=str(tmp_path / "config"), XDG_DATA_HOME=str(tmp_path / "data"),
               XDG_STATE_HOME=str(tmp_path / "state"), XDG_RUNTIME_DIR=str(run), SHELL="/bin/sh",
               PYTHON_KEYRING_BACKEND="keyring.backends.null.Keyring")
    (tmp_path / "home").mkdir()
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    proc = subprocess.Popen([sys.executable, "-m", "datoolkit", "--no-open", "--port", str(port)], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True)
    token = ""
    for line in proc.stdout:
        if "#t=" in line:
            token = line.strip().split("#t=", 1)[1]
            break
    assert token, "it didn't start"
    return proc, port, token, run, lambda: shutil.rmtree(run, ignore_errors=True)


@pytest.mark.parametrize("sig", ["SIGINT", "SIGTERM", "SIGHUP"])
def test_a_signal_in_the_browser_closes_what_datoolkit_opened(tmp_path, sig):
    """Ctrl+C became a KeyboardInterrupt in the join of the server's thread, which Python 3.12 then
    takes for ended: the process left with the engine never stopped (sessions, the guacd container,
    the askpass helper's files in the runtime directory); SIGTERM and SIGHUP had no handler."""
    import signal

    proc, port, token, run, clean = _start_in_browser_mode(tmp_path)
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", headers={"x-token": token}, timeout=10) as c:
            assert c.post("/api/case", json={"name": "s", "sensitivity": "open"}).status_code == 200
            assert c.post("/api/sessions", json={"kind": "local"}).status_code == 200
        assert [p.name for p in run.iterdir()] == [f"datoolkit-{proc.pid}"]
        proc.send_signal(getattr(signal, sig))
        assert proc.wait(15) == 0
        assert list(run.iterdir()) == [], "the runtime files are gone with it"
    finally:
        if proc.poll() is None:
            proc.kill()
        clean()


def test_quit_while_a_question_is_up_ends_the_process(tmp_path):
    """Quit while a session waited on the technician (here a WinRM listener's certificate, asked about
    the first time): the server waited for that request, and the process stayed for the question's
    five minutes."""
    import socket
    import ssl
    import threading
    import time

    from datoolkit import companion

    cert, key = companion.ensure_cert(tmp_path / "tls", "127.0.0.1")
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert, key)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(4)

    def serve():
        while True:
            try:
                conn, _ = listener.accept()
                ctx.wrap_socket(conn, server_side=True).close()
            except OSError:
                return
    threading.Thread(target=serve, daemon=True).start()
    proc, port, token, run, clean = _start_in_browser_mode(tmp_path)
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", headers={"x-token": token}, timeout=30) as c:
            c.post("/api/hosts", json={"host": {"name": "w", "kind": "winrm", "host": "127.0.0.1", "port": listener.getsockname()[1],
                                                "user": "a", "auth": "ntlm", "winrm_ssl": True, "winrm_cert_validation": False}})
            c.post("/api/case", json={"name": "q", "sensitivity": "open"})
            def open_host():
                try:
                    c.post("/api/sessions", json={"kind": "winrm", "host": "w"})
                except httpx.HTTPError:
                    pass                     # the server went with the question unanswered
            threading.Thread(target=open_host, daemon=True).start()
            for _ in range(100):
                if c.get("/api/state").json().get("prompts"):
                    break
                time.sleep(0.05)
            assert c.get("/api/state").json()["prompts"], "the certificate is asked about"
            assert c.post("/api/quit").status_code == 200
        assert proc.wait(12) == 0
        assert list(run.iterdir()) == []
    finally:
        listener.close()
        if proc.poll() is None:
            proc.kill()
        clean()


# ---------------------------------------------------------------- quitting a frozen app

FROZEN = """
import sys, time
from datoolkit import app, engine
app.START_SECONDS = 2
{patch}
app.run(sys.argv[1:])
"""


def _start_frozen(tmp_path, patch: str, wait_for_token: bool = True):
    """DA Toolkit in the browser, in a process of its own (as _start_in_browser_mode), with `patch`
    (Python run first) holding up its event loop somewhere: (process, port, token). Its runtime
    directory is removed with the test's (`frozen` below)."""
    import os
    import shutil
    import socket
    import subprocess
    import sys
    import tempfile

    run = Path(tempfile.mkdtemp(prefix="dat-"))
    _frozen_runs.append(lambda: shutil.rmtree(run, ignore_errors=True))
    environ = {k: v for k, v in os.environ.items() if k not in ("DISPLAY", "WAYLAND_DISPLAY")}
    environ.update(HOME=str(tmp_path / "home"), XDG_CONFIG_HOME=str(tmp_path / "config"), XDG_DATA_HOME=str(tmp_path / "data"),
               XDG_STATE_HOME=str(tmp_path / "state"), XDG_RUNTIME_DIR=str(run), SHELL="/bin/sh",
               PYTHON_KEYRING_BACKEND="keyring.backends.null.Keyring")
    (tmp_path / "home").mkdir(exist_ok=True)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    proc = subprocess.Popen([sys.executable, "-c", FROZEN.format(patch=patch), "--no-open", "--port", str(port)],
                            env=environ, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True)
    token = ""
    if wait_for_token:
        for line in proc.stdout:
            if "#t=" in line:
                token = line.strip().split("#t=", 1)[1]
                break
        assert token, "it didn't start"
    return proc, port, token


FREEZE_THE_LOOP = "engine.Engine.snapshot = lambda self: time.sleep(3600)"
_frozen_runs: list = []


@pytest.fixture(autouse=True)
def frozen_runs_cleaned():
    """The runtime directories of the frozen apps, which can't take theirs away themselves."""
    yield
    while _frozen_runs:
        _frozen_runs.pop()()


@pytest.mark.parametrize("signals", [1, 2])
def test_a_signal_ends_the_app_in_the_browser_even_when_its_event_loop_is_held_up(tmp_path, signals):
    """The handler only asked the server to stop, which it reads from its event loop: with the loop
    held up (a keyring that never answered, a share gone), Ctrl+C, SIGTERM and SIGHUP did nothing,
    and the app couldn't be ended but by SIGKILL. A second signal ends it at once."""
    import signal
    import threading
    import time

    proc, port, token = _start_frozen(tmp_path, FREEZE_THE_LOOP)
    try:
        def held_up():
            try:
                httpx.get(f"http://127.0.0.1:{port}/api/state", headers={"x-token": token}, timeout=60)
            except httpx.HTTPError:
                pass
        threading.Thread(target=held_up, daemon=True).start()
        time.sleep(1)
        started = time.monotonic()
        for _ in range(signals):
            proc.send_signal(signal.SIGTERM)
            time.sleep(0.2)
        proc.wait(app_mod.STOP_SECONDS + 5)
        took = time.monotonic() - started
        assert took < (app_mod.STOP_SECONDS + 3 if signals == 1 else 3), took
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(5)


def test_uvicorn_serving_on_its_thread_leaves_the_signals_to_datoolkit():
    """The quit path on Ctrl+C, SIGTERM and SIGHUP is DA Toolkit's own (stop_on_signals; the window's
    are GLib's): uvicorn runs on a thread of its own, where it takes no signal (a uvicorn Server
    installs its handlers only from the main thread, and 0.54 has no install_signal_handlers to set).
    Were a uvicorn to take them anyway, a signal would stop the server without the engine's ending
    being waited for (wait_for_server) or a second signal ending the process at once. Here a server
    serving on its thread leaves the handlers as stop_on_signals set them, and SIGTERM's ends it."""
    import signal
    import threading
    import time

    import uvicorn

    async def asgi(scope, receive, send):
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    names = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
    before = {sig: signal.getsignal(sig) for sig in names}
    server = uvicorn.Server(uvicorn.Config(asgi, host="127.0.0.1", port=0, log_level="warning", lifespan="off"))
    thread = threading.Thread(target=server.run, daemon=True)
    try:
        again = app_mod.stop_on_signals(server)
        ours = {sig: signal.getsignal(sig) for sig in names}
        thread.start()
        deadline = time.monotonic() + 10
        while not server.started and thread.is_alive() and time.monotonic() < deadline:
            thread.join(0.05)                    # until it serves: its socket listening
        assert server.started, "the server didn't start"
        assert {sig: signal.getsignal(sig) for sig in names} == ours
        ours[signal.SIGTERM](signal.SIGTERM, None)      # as the signal would
        thread.join(app_mod.STOP_SECONDS)
        assert not thread.is_alive() and server.should_exit and not again.is_set()
    finally:
        server.should_exit = server.force_exit = True
        if thread.is_alive():
            thread.join(5)
        for sig, handler in before.items():
            signal.signal(sig, handler)


def test_a_server_that_doesnt_start_is_given_up_on(tmp_path):
    """main waited for the server to say it had started, with no limit: an engine whose start was
    held up kept the app, with no window, for good."""
    proc, _, _ = _start_frozen(tmp_path, "async def start(self):\n    time.sleep(3600)\nengine.Engine.start = start",
                               wait_for_token=False)
    try:
        assert proc.wait(15) == 1
        assert "didn't start within 2 seconds" in proc.stdout.read()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(5)


def test_the_process_ends_with_work_still_running_on_its_threads():
    """Python joins every thread that isn't a daemon as it exits, asyncio.to_thread's workers among
    them, without a limit: one waiting on a share that had gone kept the app after Quit, for good."""
    import subprocess
    import sys

    program = ("import atexit, threading\nfrom datoolkit import app\n"
               "atexit.register(lambda: print('exit handlers ran', flush=True))\n"
               "threading.Thread(target=threading.Event().wait).start()\napp.leave(3)\n")
    done = subprocess.run([sys.executable, "-c", program], capture_output=True, text=True, timeout=20)
    assert done.returncode == 3 and "exit handlers ran" in done.stdout


def test_a_start_that_fails_is_said_on_the_desktop_without_waiting_for_it(tmp_path):
    """A start given up on ("didn't start within 30 seconds") was said on stderr alone: opened from the menu, DA
    Toolkit's window simply never came, and nothing said why. It is a desktop notification too, sent by gdbus, which
    isn't waited for: here a gdbus that notes what it was asked, then hangs."""
    import os
    import subprocess
    import sys
    import time

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    asked = tmp_path / "asked"
    (bin_dir / "gdbus").write_text(f"#!/bin/sh\nprintf '%s\\n' \"$@\" > {asked}\nsleep 30\n")
    (bin_dir / "gdbus").chmod(0o755)
    patch = "async def start(self):\n    time.sleep(3600)\nengine.Engine.start = start"
    environ = {k: v for k, v in os.environ.items() if k not in ("DISPLAY", "WAYLAND_DISPLAY")}
    environ.update(HOME=str(tmp_path / "home"), XDG_CONFIG_HOME=str(tmp_path / "config"),
                   XDG_DATA_HOME=str(tmp_path / "data"), XDG_STATE_HOME=str(tmp_path / "state"),
                   XDG_RUNTIME_DIR=str(tmp_path / "run"), PATH=f"{bin_dir}:{os.environ.get('PATH', '')}",
                   DISPLAY=":lab-test-display", PYTHON_KEYRING_BACKEND="keyring.backends.null.Keyring")
    for d in ("home", "run"):
        (tmp_path / d).mkdir(mode=0o700, exist_ok=True)
    started = time.monotonic()
    proc = subprocess.Popen([sys.executable, "-c", FROZEN.format(patch=patch), "--no-open", "--port", "0"],
                            env=environ, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                            start_new_session=True)
    try:
        assert proc.wait(15) == 1
        assert time.monotonic() - started < 12, "the notification isn't waited for"
        assert "didn't start within 2 seconds" in proc.stdout.read()
        for _ in range(50):
            if asked.exists() and asked.read_text():
                break
            time.sleep(0.1)
        said = asked.read_text().splitlines()
        assert "org.freedesktop.Notifications.Notify" in said
        assert "'DA Toolkit didn\\'t start'" in said
        assert any("local server didn\\'t start within 2 seconds" in line for line in said)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(5)
        subprocess.run(["pkill", "-f", f"^/bin/sh {bin_dir}/gdbus"], check=False)


def test_a_failed_start_is_told_to_the_desktop_only_where_nobody_reads_stderr(monkeypatch):
    import io

    started = []
    monkeypatch.setattr(app_mod.subprocess, "Popen", lambda argv, **kw: started.append(argv))

    class Terminal(io.StringIO):
        def isatty(self):
            return True
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.delenv("DISPLAY", raising=False)
    app_mod.tell_desktop("x")
    assert started == [], "no desktop session"
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-lab")
    monkeypatch.setattr(app_mod.sys, "stderr", Terminal())
    app_mod.tell_desktop("x")
    assert started == [], "a terminal shows it already"
    monkeypatch.setattr(app_mod.sys, "stderr", io.StringIO())
    app_mod.tell_desktop("DA Toolkit didn't start", "body")
    assert started and started[0][:2] == ["gdbus", "call"] and "'DA Toolkit didn\\'t start'" in started[0]
    parameters = started[0][started[0].index("org.freedesktop.Notifications.Notify") + 1:]
    assert len(parameters) == 8 and not [p for p in parameters if p.startswith("-")], \
        "gdbus takes an argument that starts with - for an option, and calls nothing"

    def no_gdbus(argv, **kw):
        raise FileNotFoundError("gdbus")
    monkeypatch.setattr(app_mod.subprocess, "Popen", no_gdbus)
    app_mod.tell_desktop("x")                         # nothing to send it with: stderr has it


def test_the_version_is_on_the_command_line_in_the_page_and_in_each_cases_log(capsys, tmp_path):
    """Nothing said which DA Toolkit was running: a bug report couldn't say either."""
    import json

    from datoolkit import __version__, app as app_mod
    from datoolkit.case import Case
    from datoolkit.config import Config
    from datoolkit.engine import Engine

    with pytest.raises(SystemExit) as ended:
        app_mod.main(["--version"])
    assert ended.value.code == 0 and capsys.readouterr().out.strip() == f"DA Toolkit {__version__}"
    assert Engine(Config(), lambda e: None, tmp_path / "rt").snapshot()["version"] == __version__
    c = Case.create("job", "open", root=tmp_path / "cases")
    first = json.loads((c.dir / "events.jsonl").read_text().splitlines()[0])
    assert (first["event"], first["version"]) == ("case_started", __version__)
