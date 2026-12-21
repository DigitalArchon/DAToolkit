"""The environment for programs DAToolkit starts on the technician's behalf (their shell, ssh,
the file manager). When DAToolkit runs from an AppImage, the AppImage runtime adds variables
describing its own mount; they mean nothing to those programs, and another AppImage started
from a DAToolkit terminal would misread them, so they are left out. So is what the AppImage's
AppRun sets for DAToolkit's own TLS (see _set_by_apprun)."""

from __future__ import annotations

import os
import threading

# AppRun's list of what it set (see _set_by_apprun) is the AppImage's own, like the runtime's variables
APPRUN_SET = "DATOOLKIT_APPRUN_SET"
APPIMAGE_VARS = ("APPIMAGE", "APPDIR", "ARGV0", "OWD", "APPIMAGE_EXTRACT_AND_RUN", APPRUN_SET)
# The host CA bundles AppRun (packaging/appimage/AppRun) looks for, in its order: it points
# SSL_CERT_FILE at the first one there is, and REQUESTS_CA_BUNDLE at the same, when the
# technician's environment sets neither.
APPRUN_CA_BUNDLES = ("/etc/ssl/certs/ca-certificates.crt", "/etc/pki/tls/certs/ca-bundle.crt",
                     "/etc/ssl/ca-bundle.pem", "/etc/pki/tls/cert.pem", "/etc/ssl/cert.pem")
CA_VARS = ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE")
# What AppRun may set for DA Toolkit itself and name in APPRUN_SET: the TLS variables, and the folder of
# Tinfoil's V3 verifier (llm/tinfoil_direct.py verifier_folder), which means nothing to another program
APPRUN_VARS = (*CA_VARS, "DATOOLKIT_TINFOIL_V3")
# variables DAToolkit changed for itself, with their values before (None: they weren't set)
ORIGINAL: dict[str, str | None] = {}


def set_for_self(name: str, value: str) -> None:
    """Set an environment variable for DAToolkit's own process only: host_env() gives children
    the value it had before."""
    ORIGINAL.setdefault(name, os.environ.get(name))
    os.environ[name] = value


def put_back(name: str) -> None:
    """Undo `set_for_self`: the variable as it was before, for this process too."""
    if name not in ORIGINAL:
        return
    value = ORIGINAL.pop(name)
    if value is None:
        os.environ.pop(name, None)
    else:
        os.environ[name] = value


# webbrowser.open as it was, once browsers_get_the_original_environment put open_url in its place
_REAL_OPEN = None
_BROWSER_LOCK = threading.Lock()


def _set(values: dict[str, str | None]) -> None:
    for name, value in values.items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value


def open_url(url: str, new: int = 0, autoraise: bool = True) -> bool:
    """webbrowser.open, the browser it starts given the environment as it was before DA Toolkit changed
    it for itself (set_for_self: GTK_USE_PORTAL=0, which the portal's refusal of an undumpable process
    asks for): webbrowser hands a browser the process's own environment, so it opened its file dialogs
    without the portal the desktop asked for, wherever the window's links were opened (the cross-app
    standard, Nov 2026; DA Vibe Manager's hostenv.open_url). Put back for the call alone, under a lock,
    and set again after: GTK reads GTK_USE_PORTAL once, when it first needs a dialog."""
    import webbrowser

    real = webbrowser.open if webbrowser.open is not open_url else _REAL_OPEN
    with _BROWSER_LOCK:
        mine = {name: os.environ.get(name) for name in ORIGINAL}
        _set(ORIGINAL)
        try:
            return real(url, new, autoraise)
        finally:
            _set(mine)


def browsers_get_the_original_environment() -> None:
    """Every webbrowser.open of this process (and open_new, open_new_tab, which call it) through
    open_url: the window's own (pywebview opens a link the technician clicks with it) as well as the
    app's."""
    global _REAL_OPEN
    import webbrowser

    if _REAL_OPEN is None and webbrowser.open is not open_url:
        _REAL_OPEN = webbrowser.open
        webbrowser.open = open_url


def _set_by_apprun(env) -> set[str]:
    """The TLS variables that AppRun set, which the technician's environment did not have.

    AppRun sets SSL_CERT_FILE and REQUESTS_CA_BUNDLE so that DAToolkit's own HTTP clients trust
    the host's CA store rather than the bundled one. Passed on, they changed what the
    technician's programs trust: a Python tool in a DAToolkit terminal (a cloud CLI with its own
    certificates) was pointed at the system bundle instead, and behaved unlike the same tool in
    any other terminal. AppRun only ever sets a variable that was unset or empty, so restoring
    the environment it found means leaving those out.

    An AppRun that says which it set (APPRUN_SET, the names separated by spaces) is taken at
    its word. One that doesn't is read by what it would have done: SSL_CERT_FILE naming one of
    the host bundles it picks from is its work, and REQUESTS_CA_BUNDLE equal to that too. A
    technician who had set SSL_CERT_FILE to that very file loses nothing by its absence (it is
    the system's default), and one with a bundle of their own keeps both variables."""
    if APPRUN_SET in env:
        # said by AppRun itself, however it was started: from the AppImage, or from an extracted one,
        # where the runtime's own variables (APPDIR, APPIMAGE) aren't there to go by; the V3 verifier's
        # folder too, which AppRun always sets (APPRUN_VARS)
        return set(env[APPRUN_SET].split()) & set(APPRUN_VARS)
    if not (env.get("APPDIR") or env.get("APPIMAGE")):
        return set()
    found = set()
    if env.get("SSL_CERT_FILE") in APPRUN_CA_BUNDLES:
        found.add("SSL_CERT_FILE")
        if env.get("REQUESTS_CA_BUNDLE") == env["SSL_CERT_FILE"]:
            found.add("REQUESTS_CA_BUNDLE")
    return found


def host_env(**extra: str) -> dict[str, str]:
    dropped = set(APPIMAGE_VARS) | _set_by_apprun(os.environ)
    env = {k: v for k, v in os.environ.items() if k not in dropped}
    for name, value in ORIGINAL.items():
        if value is None:
            env.pop(name, None)
        else:
            env[name] = value
    env.update(extra)
    return env


def own_tls_env() -> dict[str, str]:
    """The TLS variables DAToolkit itself runs with, for a helper of its own that makes TLS
    connections with DAToolkit's Python (the WinRM console): host_env() takes AppRun's out, and
    without them the bundled CA list would be used in place of the host's."""
    return {name: os.environ[name] for name in CA_VARS if os.environ.get(name)}
