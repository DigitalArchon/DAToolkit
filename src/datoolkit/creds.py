"""Secret storage in the OS keyring (Secret Service on Linux): the providers' API keys, the hosts'
passwords, and a password written into a provider's address.

A secret is written only to a keyring that keeps it safe. keyring picks the best backend it can
find, and with no Secret Service running that may be one that writes to a plain file (keyrings.alt's
PlaintextKeyring, priority below 1): set_secret refuses then, with KeyringUnavailable, instead of
writing the secret there. The backend is looked for again first, as the Secret Service may have
started since (right after login it often isn't up yet). After DA Private Coder's creds.py (Nov 2026).

A keyring that is locked asks for its password, and waits for the answer: for good when nobody is
there to give it (no prompt shown, an autologin session, a prompt nobody sees), and a Secret Service
that has hung never answers at all. So the keyring is asked on a thread of its own, one call at a
time, and a call it hasn't answered in ANSWER_SECONDS fails with NotAnswering, a KeyringUnavailable,
as a locked keyring's does: whoever asked goes on as if it were locked. While a call that went
unanswered is still waiting, the calls after it fail at once rather than wait behind it; a call
given up before it began is never made late; once the keyring answers (its password given), it is
asked again as before. Until Nov 2026 every call waited for as long as the keyring did, the event
loop that serves the window and the terminals among them. (DA Media Browser's creds.py, Nov 2026.)"""

from __future__ import annotations

import queue
import threading

import keyring
import keyring.core
from keyring.errors import NoKeyringError, PasswordDeleteError

SERVICE = "datoolkit"


# How long the keyring is given to answer a call. One that answers does so in a fraction of a second.
ANSWER_SECONDS = 2.0


class KeyringUnavailable(Exception):
    """No keyring would keep the secret safe, or the keyring refused it (locked, its prompt
    dismissed): nothing was stored. Said to the technician as it is."""


class NotAnswering(KeyringUnavailable):
    """The keyring didn't answer in ANSWER_SECONDS, or a call before this one is still waiting for it."""

    def __init__(self) -> None:
        super().__init__(f"The keyring didn't answer within {ANSWER_SECONDS:g} seconds: it may be locked, waiting "
                         "for its password. Unlock it, then try again.")


class _Call:
    def __init__(self, fn, args):
        self.fn, self.args = fn, args
        self.done = threading.Event()
        self.value = self.error = None
        self.given_up = False


_calls: queue.Queue = queue.Queue()
_lock = threading.Lock()
_asker: threading.Thread | None = None
_current: _Call | None = None
_idle = threading.Event()        # set while no call is waiting on the keyring
_idle.set()


def _ask_the_keyring() -> None:
    global _current
    while True:
        call = _calls.get()
        with _lock:
            if call.given_up:
                continue        # its caller has gone on without it: not made late
            _current = call
            _idle.clear()
        try:
            call.value = call.fn(*call.args)
        except BaseException as error:  # noqa: BLE001 - handed to the caller
            call.error = error
        with _lock:
            _current = None
            _idle.set()
        call.done.set()


def _call(fn, *args):
    """fn(*args) on the keyring's own thread; NotAnswering if it hasn't answered in ANSWER_SECONDS,
    or a call before it is still waiting."""
    global _asker
    call = _Call(fn, args)
    with _lock:
        if _current is not None and _current.given_up:
            raise NotAnswering()
        if _asker is None or not _asker.is_alive():
            _asker = threading.Thread(target=_ask_the_keyring, daemon=True, name="datoolkit-keyring")
            _asker.start()
        _calls.put(call)
    if not call.done.wait(ANSWER_SECONDS):
        with _lock:
            call.given_up = True
        if not call.done.is_set():
            raise NotAnswering()
    if call.error is not None:
        raise call.error
    return call.value


def answering() -> bool:
    """Whether the keyring would be asked now: no call it left unanswered is still waiting."""
    with _lock:
        return not (_current is not None and _current.given_up)


def wait_answering(timeout: float) -> bool:
    """Wait up to `timeout` for a call the keyring left unanswered to end (its password given, or
    refused); whether the keyring would be asked now. Blocks: never on the event loop."""
    return _idle.wait(timeout) or answering()


_said: list[str | None] = [None]        # what backend_error last found


def backend_error(wait: bool = True) -> str | None:
    """Return a human-readable problem if no usable keyring backend exists. With `wait` False
    (the window's state, made on the event loop), what it last found while another call is with
    the keyring, rather than waiting behind that call."""
    with _lock:
        busy = _current is not None
        stuck = busy and _current.given_up
    if stuck:
        return f"The keyring didn't answer within {ANSWER_SECONDS:g} seconds: it may be locked, waiting for its password."
    if busy and not wait:
        return _said[0]
    try:
        backend = _call(keyring.get_keyring)
    except NotAnswering:
        return f"The keyring didn't answer within {ANSWER_SECONDS:g} seconds: it may be locked, waiting for its password."
    except Exception as e:  # noqa: BLE001 - any backend failure is reportable
        _said[0] = f"Keyring unavailable: {e}"
        return _said[0]
    if getattr(backend, "priority", 0) < 1:
        _said[0] = (
            f"No secure keyring backend available ({type(backend).__name__}). "
            "Install and unlock a Secret Service provider such as gnome-keyring or KWallet."
        )
        return _said[0]
    _said[0] = None
    return None


def _secure_backend():
    """The keyring backend, if it keeps secrets safe (priority 1 or more); else KeyringUnavailable."""
    backend = keyring.get_keyring()
    if getattr(backend, "priority", 0) < 1:
        keyring.core.init_backend()          # the Secret Service may have started since
        backend = keyring.get_keyring()
    if getattr(backend, "priority", 0) < 1:
        raise KeyringUnavailable(
            f"No secure keyring is available ({type(backend).__name__}), so nothing was stored. Install and unlock "
            "a Secret Service provider such as GNOME Keyring or KWallet.")
    return backend


def _user(kind: str, name: str) -> str:
    return f"{kind}:{name}"


def _set(kind: str, name: str, value: str) -> None:
    backend = _secure_backend()
    try:
        backend.set_password(SERVICE, _user(kind, name), value)
    except Exception as e:  # noqa: BLE001 - locked, or its prompt dismissed: said as it is
        raise KeyringUnavailable(f"The keyring couldn't store it ({e or type(e).__name__}), so nothing was "
                                 "stored. Unlock it, then try again.") from e


def set_secret(kind: str, name: str, value: str) -> None:
    """Store a secret, only in a keyring that keeps it safe. Raises KeyringUnavailable (NotAnswering
    when the keyring didn't answer in time)."""
    _call(_set, kind, name, value)


def get_secret(kind: str, name: str) -> str | None:
    """The secret, or None. Raises the keyring's own errors, and NotAnswering."""
    return _call(keyring.get_password, SERVICE, _user(kind, name))


def probe() -> None:
    """Ask the keyring something, as a change to a secret would (a locked one prompts for its
    password then): NotAnswering if it doesn't answer in time. Any other failure is left for the
    change itself to say. Blocks for up to ANSWER_SECONDS: called off the event loop, before
    changes made on it."""
    try:
        _call(keyring.get_password, SERVICE, "probe:")
    except NotAnswering:
        raise
    except Exception:  # noqa: BLE001 - locked, none at all: the change says it as it is
        pass


def delete_secret(kind: str, name: str) -> None:
    """Remove a secret; one that isn't there is no error, and neither is having no keyring at all
    (nothing is kept in none). Raises KeyringUnavailable when the keyring couldn't be asked: it is
    locked, its unlock prompt was dismissed, the Secret Service didn't answer. Until Nov 2026 only
    "no such password" was caught, and anything else went up as the keyring's own exception from
    whatever was deleting a provider or a host, half done."""
    _call(_delete, _user(kind, name))


def _delete(user: str) -> None:
    try:
        try:
            keyring.delete_password(SERVICE, user)
        except PasswordDeleteError:
            # "no such password" from the Secret Service, and from KWallet; but KWallet says the
            # same when its unlock prompt was cancelled, so the secret is looked for: still
            # there, or not to be read, and it wasn't deleted
            if keyring.get_password(SERVICE, user) is not None:
                raise
    except NoKeyringError:
        return
    except Exception as e:  # noqa: BLE001 - locked, dismissed, no answer: said as it is
        raise KeyringUnavailable(f"The keyring couldn't remove it ({e or type(e).__name__}), so nothing was "
                                 "changed. Unlock it, then try again.") from e


def has_secret(kind: str, name: str) -> bool:
    return get_secret(kind, name) is not None
