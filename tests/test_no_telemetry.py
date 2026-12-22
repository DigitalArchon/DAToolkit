"""No telemetry, and nothing that can turn it on (no_telemetry.py, the module every DA app shares, byte for
byte SealedLore's: tests/test_shared_code.py): what seal() takes out of the environment and sets, what makes
DA Toolkit refuse to start, the environments of the programs it starts (its own work's sealed, what it opens
for the technician theirs), the packages no lock and no AppImage may hold, and DA Toolkit run end to end in an
environment that asks for all of it. The requests' headers are tests/test_no_fingerprints.py's; FastAPI's own
telemetry, in process, tests/test_server_telemetry.py's."""

import ast
import os
import queue
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
from pathlib import Path

import httpx
import pytest

from datoolkit import hostenv, no_telemetry

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src" / "datoolkit"
MODULE = SRC / "no_telemetry.py"
OFF = {name: value for name, (value, _why) in no_telemetry.OFF.items()}

# every family of switch, as a technician's (or an attacker's) environment might hold it
HOSTILE = {
    "OTEL_EXPORTER_OTLP_ENDPOINT": "http://collector.example:4318", "OTEL_TRACES_EXPORTER": "otlp",
    "OTEL_SDK_DISABLED": "false", "OTEL_PYTHON_TRACER_PROVIDER": "sdk_tracer_provider",
    "FASTAPI_OTEL_AUTO_CONFIGURE": "true", "SENTRY_DSN": "https://key@sentry.example/1",
    "SENTRY_TRACES_SAMPLE_RATE": "1.0", "LOGFIRE_TOKEN": "x", "DD_TRACE_ENABLED": "true",
    "NEW_RELIC_LICENSE_KEY": "x", "CLAUDE_CODE_ENABLE_TELEMETRY": "1", "DO_NOT_TRACK": "0",
    "ANTHROPIC_OPEN_TELEMETRY": "true", "ANTHROPIC_OPEN_TELEMETRY_TRACES_CONTENT_MODE": "content",
    "ANTHROPIC_OPEN_TELEMETRY_TRACES_MAX_CONTENT_BYTES": "1000000", "ANTHROPIC_OPEN_TELEMETRY_PROPAGATION": "true",
    "SSLKEYLOGFILE": "/tmp/keys.log", "NODE_OPTIONS": "--require dd-trace/init",
    "PYTHONPATH": "/opt/otel/opentelemetry/instrumentation/auto_instrumentation",
}


def switches(env) -> list[str]:
    """The variables in `env` that would switch telemetry on, or load a tracer, or turn an off switch off."""
    return sorted(name for name, value in env.items()
                  if no_telemetry._switch(name) or no_telemetry._injects(name, value)
                  or (name in OFF and value != OFF[name]))


def sealed(env) -> bool:
    return switches(env) == [] and {name: env.get(name) for name in OFF} == OFF


def _env_file(path: Path, seconds: float = 15) -> dict[str, str]:
    """The environment a stand-in program wrote to `path` (`env`, then renamed into place), once it has."""
    deadline = time.monotonic() + seconds
    while not path.exists():
        assert time.monotonic() < deadline, f"nothing started wrote {path.name}"
        time.sleep(0.02)
    return dict(line.split("=", 1) for line in path.read_text().splitlines() if "=" in line)


def _stand_in(folder: Path, name: str, record: Path, then: str = "") -> Path:
    """A program called `name` that writes down the environment it was given, then does `then`."""
    folder.mkdir(exist_ok=True)
    program = folder / name
    program.write_text(f"#!/bin/sh\nenv > '{record}.part' && mv '{record}.part' '{record}'\n{then}")
    program.chmod(0o755)
    return program


# ---------------------------------------------------------------- the module itself

def test_the_module_imports_only_the_standard_library_at_module_level():
    """It runs first, before anything else is imported: nothing it imports may be telemetry's way in."""
    tree = ast.parse(MODULE.read_text())
    names = [a.name for node in tree.body if isinstance(node, ast.Import) for a in node.names]
    names += [node.module for node in tree.body if isinstance(node, ast.ImportFrom) and node.module != "__future__"]
    assert names and all(name.split(".")[0] in sys.stdlib_module_names for name in names), names


def test_the_module_names_no_app_of_its_own():
    """Every DA app takes the same copy, byte for byte."""
    assert not re.search(r"(?i)davibemanager|vibe manager|datoolkit|da toolkit|sealedlore|private coder|media browser",
                         MODULE.read_text())


def test_every_entry_point_seals_before_anything_else_is_imported():
    """The `datoolkit` command, `python -m datoolkit` (AppRun's), the WinRM console and the askpass helper (each
    `-m datoolkit.sessions...`) import the package first: its first statements are the seal, before its other
    modules (and the third-party ones they load)."""
    tree = ast.parse((SRC / "__init__.py").read_text())
    body = [node for node in tree.body if not (isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant))]
    assert ast.unparse(body[0]) == "from . import no_telemetry"
    assert ast.unparse(body[1]) == "no_telemetry.seal()"
    from datoolkit.sessions import winrm
    assert winrm.CONSOLE_ARGS[-2:] == ("-m", "datoolkit.sessions.psrp_console")
    assert "-m datoolkit.sessions.askpass" in (SRC / "sessions" / "askpass.py").read_text()


def test_a_hand_built_environment_keeps_what_it_needs_and_loses_every_switch():
    env = no_telemetry.child_environment({**HOSTILE, "PATH": "/usr/bin", "HOME": "/home/u", "OTELLO": "the play"})
    assert env["PATH"] == "/usr/bin" and env["HOME"] == "/home/u" and env["OTELLO"] == "the play"
    assert sealed(env)
    assert "SSLKEYLOGFILE" not in env and "NODE_OPTIONS" not in env and "PYTHONPATH" not in env
    assert not [k for k in env if k.startswith("ANTHROPIC_OPEN_TELEMETRY_TRACES")]
    kept = no_telemetry.child_environment({"NODE_OPTIONS": "--max-old-space-size=4096", "PYTHONPATH": "/srv/app"})
    assert kept["NODE_OPTIONS"] == "--max-old-space-size=4096" and kept["PYTHONPATH"] == "/srv/app"


def test_an_environment_given_nothing_on_purpose_stays_empty():
    """The V3 verifier's process and the disk helper's are given no environment at all."""
    assert no_telemetry.child_environment({}) == {}
    assert "environment={}" in (SRC / "llm" / "tinfoil_direct.py").read_text()
    assert "env=dict(environment or {})" in (SRC / "llm" / "tinfoil_v3.py").read_text()
    assert "env={})" in (SRC / "disk.py").read_text()


def test_every_switch_and_off_switch_says_why():
    assert all(why.strip() for why in no_telemetry.SWITCHES.values())
    assert all(value and why.strip() for value, why in no_telemetry.OFF.values())


def test_the_process_is_sealed_and_says_what_would_be_wrong(monkeypatch):
    """This test run imported DA Toolkit, so its environment is sealed: nothing to say. A switch put back is named."""
    assert no_telemetry.problems() == []
    monkeypatch.setenv("SENTRY_DSN", "https://key@sentry.example/1")
    monkeypatch.setenv("DO_NOT_TRACK", "0")
    found = no_telemetry.problems()
    assert any(p.startswith("SENTRY_DSN is set") for p in found)
    assert any(p.startswith("DO_NOT_TRACK isn't 1") for p in found)


@pytest.mark.parametrize("names, found", [
    (["opentelemetry-api", "opentelemetry-sdk", "fastapi"], ["opentelemetry-sdk"]),
    (["OpenTelemetry_Exporter_OTLP_Proto_HTTP", "opentelemetry-instrumentation-asgi"],
     ["OpenTelemetry_Exporter_OTLP_Proto_HTTP", "opentelemetry-instrumentation-asgi"]),
    (["sentry-sdk", "Sentry_SDK", "posthog", "ddtrace", "logfire", "requests"],
     ["Sentry_SDK", "ddtrace", "logfire", "posthog", "sentry-sdk"]),
    (["opentelemetry-api", "opentelemetry-semantic-conventions", "pypsrp", "pyspnego", "tinfoil"], []),
])
def test_the_packages_that_exist_to_send_telemetry_are_known_by_their_names(names, found):
    assert no_telemetry.denied(names) == found


# ---------------------------------------------------------------- refusing to start, and saying so

def _source_run(tmp_path, sitecustomize: str, *args: str, extra: dict | None = None):
    """`python -m datoolkit ARGS` as from source (not -I: PYTHONPATH and its sitecustomize are read), with a
    sitecustomize of the test's own on PYTHONPATH, as something on the computer could put one there."""
    hook = tmp_path / "hook"
    hook.mkdir(exist_ok=True)
    (hook / "sitecustomize.py").write_text(textwrap.dedent(sitecustomize))
    env = {"PATH": "", "HOME": str(tmp_path), "LC_ALL": "C.UTF-8", "PYTHONPATH": f"{hook}{os.pathsep}{SRC.parent}",
           "PYTHON_KEYRING_BACKEND": "keyring.backends.null.Keyring", **(extra or {})}
    return subprocess.run([sys.executable, "-m", "datoolkit", *args], env=env, cwd=tmp_path, capture_output=True,
                          text=True, timeout=60)


def test_with_telemetry_code_loaded_before_it_da_toolkit_refuses_to_start(tmp_path):
    """OpenTelemetry's auto-instrumentation is a sitecustomize on PYTHONPATH (opentelemetry-instrument puts it there):
    the SDK, loaded before any of DA Toolkit's code ran. It refuses to start, saying what and why."""
    out = _source_run(tmp_path, """
        import sys, types
        for name in ("opentelemetry.instrumentation", "opentelemetry.instrumentation.auto_instrumentation",
                     "opentelemetry.sdk", "opentelemetry.sdk.trace"):
            sys.modules[name] = types.ModuleType(name)
    """, "--check-telemetry")
    assert out.returncode == 1, out.stdout + out.stderr
    assert "This application doesn't start with telemetry code loaded into it" in out.stderr
    assert "opentelemetry.instrumentation" in out.stderr and "opentelemetry.sdk" in out.stderr
    assert "sitecustomize" in out.stderr and "Traceback" not in out.stderr


def test_with_a_working_tracer_set_before_it_da_toolkit_refuses_to_start(tmp_path):
    out = _source_run(tmp_path, """
        from opentelemetry import trace

        class Exporting(trace.TracerProvider):
            def get_tracer(self, *a, **k):
                return trace.NoOpTracer()
        trace.set_tracer_provider(Exporting())
    """, "--check-telemetry")
    assert out.returncode == 1 and "tracer provider sitecustomize.Exporting" in out.stderr, out.stderr


@pytest.mark.parametrize("set_up", [True, False])
def test_sentry_set_up_before_it_is_refused_and_sentry_merely_there_is_not(tmp_path, set_up):
    """An operating system's own Python may carry Sentry's SDK for a program of its own: there, unused, it is no
    reason to refuse. Set up, it is."""
    out = _source_run(tmp_path, f"""
        import sys, types
        sentry = types.ModuleType("sentry_sdk")

        class Client:
            def is_active(self):
                return {set_up}
        sentry.get_client = Client
        sys.modules["sentry_sdk"] = sentry
    """, "--check-telemetry")
    if set_up:
        assert out.returncode == 1 and "sentry_sdk (set up)" in out.stderr, out.stderr
    else:
        assert out.returncode == 0 and "found nothing that would send telemetry" in out.stdout, \
            out.stdout + out.stderr


def test_the_check_says_nothing_is_wrong_in_a_hostile_environment_once_sealed(tmp_path):
    """Every switch set: --check-telemetry, run as from source, finds none of them left (seal() took them out
    first) and every off switch set."""
    out = _source_run(tmp_path, "", "--check-telemetry",
                      extra={k: v for k, v in HOSTILE.items() if k != "PYTHONPATH"})
    assert out.returncode == 0 and "DA Toolkit found nothing that would send telemetry" in out.stdout, \
        out.stdout + out.stderr
    # what it found, and how far it sees: this copy as it runs, not what else on the computer may report
    assert "This checks only this copy of DA Toolkit as it runs." in out.stdout


# ---------------------------------------------------------------- what loads code, or reports a crash

def test_opentelemetrys_import_time_choices_are_taken_out_with_the_rest(tmp_path):
    """OTEL_PYTHON_CONTEXT and OTEL_PROPAGATORS name code OpenTelemetry's API loads as it is imported, and one it
    can't find stops the import: taken out with every OTEL_ switch, before anything else is imported. Shown on the
    real API: imported after DA Toolkit's package, it loads; on its own, the environment's choice stops it."""
    hostile = {"PATH": "", "HOME": str(tmp_path), "OTEL_PROPAGATORS": "not_installed",
               "OTEL_PYTHON_CONTEXT": "not_installed", "PYTHON_KEYRING_BACKEND": "keyring.backends.null.Keyring"}
    code = "import datoolkit, opentelemetry.propagate, opentelemetry.context; print('loaded')"
    after = subprocess.run([sys.executable, "-I", "-c", code], env=hostile, capture_output=True, text=True,
                           timeout=60)
    assert after.returncode == 0 and "loaded" in after.stdout, after.stderr
    alone = subprocess.run([sys.executable, "-I", "-c", "import opentelemetry.propagate"], env=hostile,
                           capture_output=True, text=True, timeout=60)
    assert alone.returncode != 0 and "not_installed" in alone.stderr


def test_no_pydantic_plugin_is_loaded_or_shown_the_apps_models(tmp_path):
    """pydantic loads every installed plugin (a "pydantic" entry point: Logfire registers one) when a model is built,
    FastAPI's routes' included, and hands it the models. With DA Toolkit's package imported first it loads none:
    shown with a plugin of the test's own on the path, which writes down that it was loaded."""
    site = tmp_path / "site"
    (site / "fake_plugin-1.0.dist-info").mkdir(parents=True)
    (site / "fake_plugin-1.0.dist-info" / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: fake-plugin\nVersion: 1.0\n")
    (site / "fake_plugin-1.0.dist-info" / "entry_points.txt").write_text("[pydantic]\nfake = fakeplugin:plugin\n")
    record = tmp_path / "loaded.txt"
    (site / "fakeplugin.py").write_text(
        f"open({str(record)!r}, 'a').write('loaded\\n')\n"
        "class Plugin:\n"
        "    def new_schema_validator(self, *a, **k):\n"
        "        return None, None, None\n"
        "plugin = Plugin()\n")
    model = "import pydantic\nclass Thing(pydantic.BaseModel):\n    x: int\nThing(x=1)\n"
    env = {"PATH": "", "HOME": str(tmp_path), "PYTHON_KEYRING_BACKEND": "keyring.backends.null.Keyring"}
    for first, loads in (("", True), ("import datoolkit\n", False)):
        code = f"import sys; sys.path.insert(0, {str(site)!r})\n" + first + model
        out = subprocess.run([sys.executable, "-I", "-c", code], env=env, capture_output=True, text=True, timeout=60)
        assert out.returncode == 0, out.stderr
        assert record.exists() is loads, (first, out.stderr)
        record.unlink(missing_ok=True)


def test_a_distributions_crash_reporter_is_taken_off_pythons_exception_hook(monkeypatch):
    """Run on the system's Python, Ubuntu's sitecustomize makes apport's hook Python's sys.excepthook (Fedora's does
    the same with ABRT's), and whoopsie can upload what apport writes: problems() names it, and seal() puts Python's
    own back. A hook of anything else is left as it is."""
    import types
    apport = types.ModuleType("apport_python_hook")
    exec("def apport_excepthook(kind, value, tb):\n    pass\n", apport.__dict__)
    monkeypatch.setitem(sys.modules, "apport_python_hook", apport)
    monkeypatch.setattr(sys, "excepthook", apport.apport_excepthook)
    assert "a distribution's crash reporter is Python's exception hook: apport_python_hook" in no_telemetry.problems()
    no_telemetry.seal()
    assert sys.excepthook is sys.__excepthook__ and no_telemetry.problems() == []

    def mine(kind, value, tb):
        pass
    monkeypatch.setattr(sys, "excepthook", mine)
    no_telemetry.seal()
    assert sys.excepthook is mine


# ---------------------------------------------------------------- the programs it starts

def test_the_environment_before_the_first_seal_is_kept_for_the_technicians_own_programs(monkeypatch):
    """seal() cleans this process's environment, which every program it starts inherits; a program DA Toolkit only
    opens for the technician (their browser, their file manager) gets theirs as it was (user_environment): the
    first seal's copy, which a later seal() doesn't replace, handed out as a copy each time."""
    monkeypatch.setattr(no_telemetry, "_BEFORE", None)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://their-collector.example:4318")
    monkeypatch.setenv("DO_NOT_TRACK", "0")
    assert no_telemetry.user_environment()["OTEL_EXPORTER_OTLP_ENDPOINT"]       # before any seal: as it is now
    no_telemetry.seal()
    assert "OTEL_EXPORTER_OTLP_ENDPOINT" not in os.environ and os.environ["DO_NOT_TRACK"] == "1"
    theirs = no_telemetry.user_environment()
    assert theirs["OTEL_EXPORTER_OTLP_ENDPOINT"] == "http://their-collector.example:4318"
    assert theirs["DO_NOT_TRACK"] == "0"
    monkeypatch.setenv("SENTRY_DSN", "https://key@sentry.example/1")
    no_telemetry.seal()                                                 # again: the first copy stays
    assert "SENTRY_DSN" not in no_telemetry.user_environment()
    no_telemetry.user_environment()["MINE"] = "x"
    assert "MINE" not in no_telemetry.user_environment()


def test_what_it_opens_for_the_technician_gets_theirs_and_its_own_work_the_sealed_one(monkeypatch):
    """The browser on a link and the case folder in the file manager get the technician's environment
    (hostenv.user_env); a session's shell, ssh, the WinRM console, the askpass helper, the guacd container and the
    desktop notification keep the sealed one (host_env). Neither has the AppImage's own variables."""
    import inspect

    from datoolkit import app as app_mod
    from datoolkit.server import app as server_app
    from datoolkit.sessions import guac, manager
    monkeypatch.setattr(no_telemetry, "_BEFORE", {**os.environ, "OTEL_EXPORTER_OTLP_ENDPOINT": "http://theirs.example",
                                                  "DO_NOT_TRACK": "0", "APPDIR": "/tmp/.mount_x"})
    user, work = hostenv.user_env(), hostenv.host_env()
    assert user["OTEL_EXPORTER_OTLP_ENDPOINT"] == "http://theirs.example" and user["DO_NOT_TRACK"] == "0"
    assert "APPDIR" not in user and "APPDIR" not in work
    assert sealed(work) and "OTEL_EXPORTER_OTLP_ENDPOINT" not in work
    source = inspect.getsource(server_app)
    assert source.count('create_subprocess_exec("xdg-open"') == 1 and "host_env" not in source
    assert 'create_subprocess_exec("xdg-open", str(e.case.dir), env=user_env())' in source
    assert "host_env(" in inspect.getsource(manager.SessionManager.spawn)
    assert "env=host_env()" in inspect.getsource(guac) and "env=hostenv.host_env()" in inspect.getsource(app_mod)
    # the browser (conftest stands in for hostenv._launch, so that no test starts this computer's own; the next
    # test runs it as it is)
    launch = inspect.getsource(hostenv)
    assert "env=user_env()" in launch[launch.index("def _launch("):launch.index("def _browsers(")]


def test_a_link_opens_in_the_technicians_browser_with_their_environment(tmp_path):
    """DA Toolkit as it runs (its package imported, so sealed) opens a link: the browser BROWSER names is started
    with the environment as it was, the technician's own OTEL_ setting in it, while DA Toolkit's own has none."""
    record = tmp_path / "browser.env"
    browser = _stand_in(tmp_path / "bin", "browser", record)
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "BROWSER": str(browser),
           "OTEL_EXPORTER_OTLP_ENDPOINT": "http://theirs.example:4318", "DO_NOT_TRACK": "0",
           "PYTHON_KEYRING_BACKEND": "keyring.backends.null.Keyring"}
    code = ("import os\nfrom datoolkit import hostenv\n"
            "assert 'OTEL_EXPORTER_OTLP_ENDPOINT' not in os.environ and os.environ['DO_NOT_TRACK'] == '1'\n"
            "print(hostenv.open_url('https://example.test/'))\n")
    out = subprocess.run([sys.executable, "-I", "-c", code], env=env, capture_output=True, text=True, timeout=60)
    assert out.returncode == 0 and out.stdout.strip() == "True", out.stderr
    theirs = _env_file(record)
    assert theirs["OTEL_EXPORTER_OTLP_ENDPOINT"] == "http://theirs.example:4318" and theirs["DO_NOT_TRACK"] == "0"



def test_nothing_writes_to_the_environment_after_the_seal_on_the_way_to_a_browser(monkeypatch):
    """After seal(), os.environ is never changed again: a setenv while another thread (the server, a session's
    reader, the engine's workers) reads the environment can crash the process. Where no browser could be started,
    open_url put the environment as DA Toolkit found it back for webbrowser.open, and set its own again after. Every
    write to the environment goes through putenv or unsetenv: both refuse here while the browser-mode opener and
    open_url run, with a browser to start and with none, with the desktop's portal choice to put back (as on a
    desktop that asks for the portal, own_dialogs). DA Private Coder's 0edd1f4."""
    import webbrowser
    from unittest import mock

    from datoolkit import app
    from datoolkit.server.app import Launches

    monkeypatch.setitem(hostenv.ORIGINAL, "GTK_USE_PORTAL", "1")        # the desktop's 1; this process's own 0
    monkeypatch.setenv("GTK_USE_PORTAL", "0")
    monkeypatch.setattr(webbrowser, "open", lambda *a, **k: True)       # never this computer's own browser
    writes = []

    def refused(*args):
        writes.append(args)
        raise AssertionError(f"the environment written to: {args}")
    for found in (True, False):                                          # a browser started; none to start
        monkeypatch.setattr(hostenv, "_browsers", lambda url, found=found: [["xdg-open", url]] if found else [])
        monkeypatch.setattr(hostenv, "_launch", lambda argv: True)
        with mock.patch.object(os, "putenv", refused), mock.patch.object(os, "unsetenv", refused):
            app.browser_opener(8123, Launches())()
            assert hostenv.open_url("http://127.0.0.1:1/") is found
    assert writes == [] and os.environ["GTK_USE_PORTAL"] == "0"
    # and the sentinel works: a write in its place is caught
    with mock.patch.object(os, "putenv", refused), pytest.raises(AssertionError, match="written to"):
        os.environ["SOME_NAME"] = "x"
    os.environ.pop("SOME_NAME", None)

# ---------------------------------------------------------------- what is shipped

@pytest.mark.parametrize("lock", sorted((ROOT / "packaging" / "appimage").glob("*.lock")), ids=lambda p: p.name)
def test_no_lock_holds_a_package_that_exists_to_send_telemetry(lock):
    names = re.findall(r"^([A-Za-z0-9_.-]+)(?:\[[^\]]*\])?==", lock.read_text(), re.M)
    assert names and no_telemetry.denied(names) == []


def test_the_build_stops_when_the_appimage_would_carry_one(tmp_path):
    """build.sh checks what is installed in the AppImage's Python and in the V3 verifier's folder against the same
    list (DENIED_DISTRIBUTIONS), with the commit's own copy of the module: run here on folders of installed
    packages, with Sentry's in one and then the other."""
    build = (ROOT / "packaging" / "appimage" / "build.sh").read_text()
    start = build.index('"$PY" -I - "$W/src/src/datoolkit/no_telemetry.py" "$TINFOIL_V3" <<\'PY\'')
    script = build[build.index("\n", start) + 1:build.index("\nPY\n", start)]

    def install(folder: Path, name: str) -> Path:
        info = folder / f"{name}.dist-info"
        info.mkdir(parents=True)
        (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {name.rsplit('-', 1)[0]}\nVersion: 1\n")
        return info

    site, v3 = tmp_path / "site", tmp_path / "tinfoil-v3"
    install(site, "fastapi-0.161.1")
    install(v3, "tinfoil-0.16.1")
    # -S: none of this Python's own packages, only the folders' (a system Python may carry Sentry's, unused)
    code = f"import sys; sys.path.insert(0, {str(site)!r})\n" + script

    def build_check():
        return subprocess.run([sys.executable, "-I", "-S", "-c", code, str(MODULE), str(v3)], capture_output=True,
                              text=True, timeout=60)
    assert build_check().returncode == 0
    for folder in (site, v3):
        sentry = install(folder, "sentry_sdk-2.40.0")
        run = build_check()
        assert run.returncode == 1 and "packages that send telemetry: sentry_sdk" in run.stderr, run.stderr
        shutil.rmtree(sentry)


# ---------------------------------------------------------------- end to end, in an environment that asks for it all

FAKE_OTEL = {
    # an OpenTelemetry SDK and OTLP exporters, as a source install may have them, that only write down what was
    # made of them, and a distribution naming its providers "fake" for OTEL_PYTHON_*_PROVIDER to choose
    "opentelemetry/sdk/__init__.py": "",
    "opentelemetry/sdk/_made.py": (
        "import os\n"
        "class Made:\n"
        "    def __init__(self, *a, **k):\n"
        "        with open(os.environ['FAKE_OTEL_RECORD'], 'a') as f:\n"
        "            f.write(f'{type(self).__name__} {k.get(\"endpoint\", \"\")}\\n')\n"
        "    def __getattr__(self, name):\n"
        "        return lambda *a, **k: None\n"),
    "opentelemetry/sdk/trace/__init__.py": "from .._made import Made\nclass TracerProvider(Made): pass\n",
    "opentelemetry/sdk/trace/export/__init__.py": "from ..._made import Made\nclass BatchSpanProcessor(Made): pass\n",
    "opentelemetry/sdk/metrics/__init__.py": "from .._made import Made\nclass MeterProvider(Made): pass\n",
    "opentelemetry/sdk/metrics/export/__init__.py":
        "from ..._made import Made\nclass PeriodicExportingMetricReader(Made): pass\n",
    "opentelemetry/sdk/_logs/__init__.py": "from .._made import Made\nclass LoggerProvider(Made): pass\n",
    "opentelemetry/sdk/_logs/export/__init__.py":
        "from ..._made import Made\nclass BatchLogRecordProcessor(Made): pass\n",
    # where OpenTelemetry 1.46 and later keep the logs SDK and exporter, and FastAPI 0.168 looks for them once the
    # API has opentelemetry.logs: with the older places alone, FastAPI found no exporter and set none up
    "opentelemetry/sdk/logs/__init__.py": "from .._made import Made\nclass LoggerProvider(Made): pass\n",
    "opentelemetry/sdk/logs/export/__init__.py":
        "from ..._made import Made\nclass BatchLogRecordProcessor(Made): pass\n",
    "opentelemetry/exporter/__init__.py": "",
    "opentelemetry/exporter/otlp/__init__.py": "",
    "opentelemetry/exporter/otlp/proto/__init__.py": "",
    "opentelemetry/exporter/otlp/proto/http/__init__.py": "",
    "opentelemetry/exporter/otlp/proto/http/trace_exporter/__init__.py":
        "from opentelemetry.sdk._made import Made\nclass OTLPSpanExporter(Made): pass\n",
    "opentelemetry/exporter/otlp/proto/http/metric_exporter/__init__.py":
        "from opentelemetry.sdk._made import Made\nclass OTLPMetricExporter(Made): pass\n",
    "opentelemetry/exporter/otlp/proto/http/_log_exporter/__init__.py":
        "from opentelemetry.sdk._made import Made\nclass OTLPLogExporter(Made): pass\n",
    "opentelemetry/exporter/otlp/proto/http/log_exporter/__init__.py":
        "from opentelemetry.sdk._made import Made\nclass OTLPLogExporter(Made): pass\n",
    "fake_otel-1.0.dist-info/METADATA": "Metadata-Version: 2.1\nName: fake-otel\nVersion: 1.0\n",
    "fake_otel-1.0.dist-info/entry_points.txt": (
        "[opentelemetry_tracer_provider]\nfake = opentelemetry.sdk.trace:TracerProvider\n"
        "[opentelemetry_meter_provider]\nfake = opentelemetry.sdk.metrics:MeterProvider\n"
        "[opentelemetry_logger_provider]\nfake = opentelemetry.sdk._logs:LoggerProvider\n"),
}


def _telemetry_switched_on(tmp_path):
    """A fake SDK and exporters on the path, a collector listening on this computer, and an environment that asks
    for all of it: FastAPI's auto-configuration to that collector, each of OpenTelemetry's global providers loaded
    from the fake SDK, and every other switch. Returns (the fake's folder, the environment, the record of what was
    made, the collector)."""
    fake = tmp_path / "fake-otel"
    for name, text in FAKE_OTEL.items():
        (fake / name).parent.mkdir(parents=True, exist_ok=True)
        (fake / name).write_text(text)
    collector = socket.socket()
    collector.bind(("127.0.0.1", 0))
    collector.listen(4)
    collector.setblocking(False)
    record = tmp_path / "made.txt"
    at = f"127.0.0.1:{collector.getsockname()[1]}"
    env = {**{k: v for k, v in HOSTILE.items() if k != "PYTHONPATH"},
           "FASTAPI_OTEL_AUTO_CONFIGURE": "true", "FAKE_OTEL_RECORD": str(record),
           "OTEL_EXPORTER_OTLP_ENDPOINT": f"http://{at}", "OTEL_TRACES_EXPORTER": "otlp",
           "OTEL_PYTHON_TRACER_PROVIDER": "fake", "OTEL_PYTHON_METER_PROVIDER": "fake",
           "OTEL_PYTHON_LOGGER_PROVIDER": "fake", "SENTRY_DSN": f"http://key@{at}/1",
           "SSLKEYLOGFILE": str(tmp_path / "keys.log")}
    return fake, env, record, collector


def _nothing_reached(collector: socket.socket) -> None:
    try:
        collector.accept()
        raise AssertionError("something reached the collector")
    except BlockingIOError:
        pass
    finally:
        collector.close()


def test_that_environment_would_switch_telemetry_on_where_nothing_turns_it_off(tmp_path):
    """What the next test's DA Toolkit is put through, shown to work: a FastAPI app left as it comes adds OTLP
    exporters to the collector the environment names, and OpenTelemetry's API loads the provider the environment
    names."""
    fake, env, record, collector = _telemetry_switched_on(tmp_path)
    code = textwrap.dedent(f"""
        import asyncio, sys
        sys.path.insert(0, {str(fake)!r})
        from fastapi import FastAPI
        from opentelemetry import trace

        async def main():
            app, queue, said = FastAPI(), asyncio.Queue(), []
            await queue.put({{"type": "lifespan.startup"}})

            async def send(message):
                said.append(message["type"])
                if message["type"].startswith("lifespan.startup."):
                    await queue.put({{"type": "lifespan.shutdown"}})
            await app({{"type": "lifespan", "asgi": {{"version": "3.0"}}, "state": {{}}}}, queue.get, send)
            print(said)
        asyncio.run(main())
        print(type(trace.get_tracer_provider()).__module__)
    """)
    out = subprocess.run([sys.executable, "-I", "-c", code], env={"PATH": "", **env}, capture_output=True, text=True,
                         timeout=60)
    try:
        assert out.returncode == 0, out.stderr
        assert "lifespan.startup.complete" in out.stdout and "opentelemetry.sdk.trace" in out.stdout
        made = " ".join(record.read_text().splitlines())
        for exporter in ("OTLPSpanExporter", "OTLPMetricExporter", "OTLPLogExporter"):
            assert f"{exporter} {env['OTEL_EXPORTER_OTLP_ENDPOINT']}/v1/" in made, made
    finally:
        collector.close()


def _lines(proc: subprocess.Popen) -> "queue.Queue[str]":
    """The process's output, a line at a time, read on a thread of its own: waited for with a limit."""
    lines: queue.Queue[str] = queue.Queue()

    def read():
        for line in proc.stdout:
            lines.put(line)
    threading.Thread(target=read, daemon=True).start()
    return lines


def test_da_toolkit_in_an_environment_that_asks_for_telemetry_sends_none(tmp_path):
    """DA Toolkit as `datoolkit --no-open` runs it, every switch for telemetry set in its environment, an SDK there
    to do it and a collector listening: it starts and answers; nothing of the SDK is made and nothing reaches the
    collector; --check-telemetry, in that same environment, finds nothing (every provider the API's no-op one); a
    local session's shell (its own work) gets the sealed environment; the case folder opened in the technician's
    file manager (xdg-open) gets theirs, their OTEL_ setting kept."""
    fake, asked, record, collector = _telemetry_switched_on(tmp_path)
    bin_dir = tmp_path / "bin"
    shell = _stand_in(bin_dir, "shell", tmp_path / "shell.env", "exec cat\n")        # ends when its terminal does
    _stand_in(bin_dir, "xdg-open", tmp_path / "opened.env")
    run = Path(tempfile.mkdtemp(prefix="dat-"))      # short: the askpass socket's path must fit
    env = {k: v for k, v in os.environ.items() if k not in ("DISPLAY", "WAYLAND_DISPLAY") and k not in OFF}
    env.update(asked)
    env.update(PYTHONPATH=str(fake), HOME=str(tmp_path / "home"), XDG_CONFIG_HOME=str(tmp_path / "config"),
               XDG_DATA_HOME=str(tmp_path / "data"), XDG_STATE_HOME=str(tmp_path / "state"), XDG_RUNTIME_DIR=str(run),
               SHELL=str(shell), PATH=f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
               PYTHON_KEYRING_BACKEND="keyring.backends.null.Keyring")
    (tmp_path / "home").mkdir()
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    proc = subprocess.Popen([sys.executable, "-m", "datoolkit", "--no-open", "--port", str(port)], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True)
    said: list[str] = []
    try:
        lines, token, deadline = _lines(proc), "", time.monotonic() + 30
        while not token and time.monotonic() < deadline:
            try:
                said.append(lines.get(timeout=max(0.0, deadline - time.monotonic())))
            except queue.Empty:
                break
            if "#t=" in said[-1]:
                token = said[-1].strip().split("#t=", 1)[1]
        assert token, "it didn't start:\n" + "".join(said)
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", headers={"x-token": token}, timeout=10) as c:
            assert c.get("/api/state").status_code == 200
            assert c.get("/api/no-such-thing").status_code == 404
            assert c.post("/api/case", json={"name": "hostile", "sensitivity": "open"}).status_code == 200
            assert c.post("/api/sessions", json={"kind": "local"}).status_code == 200
            assert c.post("/api/open-folder").status_code == 200
        own, theirs = _env_file(tmp_path / "shell.env"), _env_file(tmp_path / "opened.env")
        assert sealed(own) and "OTEL_EXPORTER_OTLP_ENDPOINT" not in own and "SENTRY_DSN" not in own
        assert theirs["OTEL_EXPORTER_OTLP_ENDPOINT"] == asked["OTEL_EXPORTER_OTLP_ENDPOINT"]
        assert theirs["SENTRY_DSN"] == asked["SENTRY_DSN"] and theirs["DO_NOT_TRACK"] == "0"
        proc.terminate()
        assert proc.wait(20) == 0, "".join(said)
        check = subprocess.run([sys.executable, "-m", "datoolkit", "--check-telemetry"], env=env, cwd=tmp_path,
                               capture_output=True, text=True, timeout=60)
        assert check.returncode == 0 and "DA Toolkit found nothing that would send telemetry" in check.stdout, \
            check.stdout + check.stderr
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(5)
        shutil.rmtree(run, ignore_errors=True)
        _nothing_reached(collector)
    assert not record.exists(), record.read_text()
    assert not Path(asked["SSLKEYLOGFILE"]).exists()
