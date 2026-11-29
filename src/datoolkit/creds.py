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
loop that serves the window and the terminals among them. (DA Media Browser's creds.py, Nov 2026.)

A locked keyring is never asked to unlock unless the technician did something that needs a secret
(`unlock`: sending to the AI, connecting to a host, saving a password or a change in the settings).
Its unlock prompt belongs to the desktop's keyring, not to the app: it stays up after the call that
raised it was given up on, and after the app has quit, and each call that asks while the keyring
is locked queues another (KDE Wallet showed 14, one after another, after 12 starts that each read
the keys). Nor can the app take one back: the Secret Service's Prompt.Dismiss leaves KDE's dialog
up, and on GNOME Keyring 50 it closes the prompt but brings the whole keyring daemon down (an
assertion; every app's keyring is locked again). Both seen live, Nov 2026. So whether the keyring
is locked is found first, without unlocking it (the collection's Locked property, which neither
raises a prompt for), and a call that may not unlock it fails with Locked, saying so, where until
Nov 2026 the app's start and the window's look at what is stored raised a prompt each time. At
most one prompt is up at a time: while one waits for its password, the calls after it fail at
once (Unlocking, a NotAnswering)."""

from __future__ import annotations

import queue
import threading
import time

import keyring
import keyring.core
from keyring.errors import NoKeyringError, PasswordDeleteError

SERVICE = "datoolkit"


# How long the keyring is given to answer a call. One that answers does so in a fraction of a second.
ANSWER_SECONDS = 2.0

# How long whether the keyring is locked, as last found, is said again (the window's state, which asks
# for backend_error each time it changes), before it is looked at again.
LOCK_LOOK_SECONDS = 5.0

# Said when the keyring is locked and nothing the technician did needed it unlocked.
LOCKED_SAID = ("The keyring is locked, so the API keys and passwords saved in it can't be read until it is "
               "unlocked. It asks for its password when you next use one.")


class KeyringUnavailable(Exception):
    """No keyring would keep the secret safe, or the keyring refused it (locked, its prompt
    dismissed): nothing was stored. Said to the technician as it is."""


class NotAnswering(KeyringUnavailable):
    """The keyring didn't answer in ANSWER_SECONDS, or a call before this one is still waiting for it."""

    def __init__(self) -> None:
        super().__init__(f"The keyring didn't answer within {ANSWER_SECONDS:g} seconds: it may be locked, waiting "
                         "for its password. Unlock it, then try again.")


class Locked(KeyringUnavailable):
    """The keyring is locked, and the call wasn't one that may unlock it (`unlock`): no prompt for
    its password was raised, and nothing was read, stored or removed."""

    def __init__(self) -> None:
        super().__init__(LOCKED_SAID)


class Unlocking(NotAnswering):
    """The keyring was locked, and asks for its password in a prompt of its own (raised by a call
    that may unlock it) that hasn't been answered yet."""

    def __init__(self) -> None:
        KeyringUnavailable.__init__(self, "The keyring is locked and asks for its password: unlock it, then try "
                                          "again.")


class _Call:
    def __init__(self, fn, args):
        self.fn, self.args = fn, args
        self.done = threading.Event()
        self.value = self.error = None
        self.given_up = False
        self.unlocking = False          # it found the keyring locked, and asked it to unlock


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
            raise _unanswered(_current)
        if _asker is None or not _asker.is_alive():
            _asker = threading.Thread(target=_ask_the_keyring, daemon=True, name="datoolkit-keyring")
            _asker.start()
        _calls.put(call)
    if not call.done.wait(ANSWER_SECONDS):
        with _lock:
            call.given_up = True
        if not call.done.is_set():
            raise _unanswered(call)
    if call.error is not None:
        raise call.error
    return call.value


def _unanswered(call: _Call) -> NotAnswering:
    return Unlocking() if call.unlocking else NotAnswering()


# What a Secret Service collection is found to be (_state)
OPEN, LOCKED, NONE, UNKNOWN = "open", "locked", "none", "unknown"
DEFAULT_COLLECTION = "/org/freedesktop/secrets/aliases/default"
# keyring's backends that keep secrets in a Secret Service collection (KWallet's: the same wallet, which
# KDE's ksecretd serves as one)
_SECRET_SERVICE = ("keyring.backends.SecretService", "keyring.backends.libsecret", "keyring.backends.kwallet")


def _collection_of(backend) -> str | None:
    """The Secret Service collection `backend` keeps secrets in (keyring's ChainerBackend: the first of
    its backends that does), or None for one that keeps none there."""
    for one in getattr(backend, "backends", None) or [backend]:
        if type(one).__module__ in _SECRET_SERVICE:
            return getattr(one, "preferred_collection", None) or DEFAULT_COLLECTION
    return None


def _state(backend) -> str:
    """Whether the collection `backend` keeps secrets in is OPEN or LOCKED, or NONE when it isn't there
    (keyring would make one, asking for a password for it), found without unlocking it: its Locked
    property, which neither KDE Wallet nor GNOME Keyring raises a prompt for. UNKNOWN for a backend
    that keeps nothing in the Secret Service, or one that can't be asked: its own call says why."""
    path = _collection_of(backend)
    if path is None:
        return UNKNOWN
    try:
        import secretstorage
        from secretstorage.exceptions import ItemNotFoundException
    except ImportError:
        return UNKNOWN
    try:
        bus = secretstorage.dbus_init()
    except Exception:  # noqa: BLE001 - no session bus: the backend's call says so
        return UNKNOWN
    try:
        return LOCKED if secretstorage.Collection(bus, path).is_locked() else OPEN
    except ItemNotFoundException:
        return NONE
    except Exception:  # noqa: BLE001 - not there, not answering: the backend's call says so
        return UNKNOWN
    finally:
        bus.close()


_seen: list = [UNKNOWN, float("-inf")]      # what _state last found, and when


def _may_ask(unlock: bool, making: bool = False) -> str:
    """On the keyring's thread, before a call that would unlock a locked keyring (asking for its
    password): what the keyring's collection was found to be. Raises Locked when it is locked (or,
    `making` an entry, not there yet: making it asks for a password too) and the call may not unlock
    it; marks the call as unlocking when it may."""
    state = _state(keyring.get_keyring())
    _seen[:] = [state, time.monotonic()]
    if state == LOCKED or (state == NONE and making):
        if not unlock:
            raise Locked()
        with _lock:
            if _current is not None:
                _current.unlocking = True
    return state


def found_locked() -> bool:
    """Whether the keyring was found locked the last time it was looked at, or asks for its password
    now (asks nothing)."""
    with _lock:
        if _current is not None and _current.unlocking:
            return True
    return _seen[0] == LOCKED


def answering() -> bool:
    """Whether the keyring would be asked now: no call it left unanswered is still waiting."""
    with _lock:
        return not (_current is not None and _current.given_up)


def wait_answering(timeout: float) -> bool:
    """Wait up to `timeout` for a call the keyring left unanswered to end (its password given, or
    refused); whether the keyring would be asked now. Blocks: never on the event loop."""
    return _idle.wait(timeout) or answering()


_said: list[str | None] = [None]        # what backend_error last found wrong with the backend


def _look() -> str | None:
    """On the keyring's thread: what's wrong with the backend, if anything, and whether it is locked."""
    backend = keyring.get_keyring()
    if getattr(backend, "priority", 0) < 1:
        return (f"No secure keyring backend available ({type(backend).__name__}). "
                "Install and unlock a Secret Service provider such as gnome-keyring or KWallet.")
    _seen[:] = [_state(backend), time.monotonic()]
    return None


def backend_error(wait: bool = True) -> str | None:
    """Return a human-readable problem if no usable keyring backend exists, or it is locked. With
    `wait` False (the window's state, made on the event loop), what it last found while another call
    is with the keyring, rather than waiting behind that call, or when it looked less than
    LOCK_LOOK_SECONDS ago."""
    with _lock:
        busy = _current is not None
        stuck = busy and _current.given_up
        unlocking = stuck and _current.unlocking
    if stuck:
        return str(Unlocking()) if unlocking else (f"The keyring didn't answer within {ANSWER_SECONDS:g} seconds: "
                                                   "it may be locked, waiting for its password.")
    if not wait and (busy or 0 <= time.monotonic() - _seen[1] < LOCK_LOOK_SECONDS):
        return _said_now()
    try:
        _said[0] = _call(_look)
    except NotAnswering:
        return f"The keyring didn't answer within {ANSWER_SECONDS:g} seconds: it may be locked, waiting for its password."
    except Exception as e:  # noqa: BLE001 - any backend failure is reportable
        _said[0] = f"Keyring unavailable: {e}"
    return _said_now()


def _said_now() -> str | None:
    return _said[0] or (LOCKED_SAID if _seen[0] == LOCKED else None)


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


def _set(kind: str, name: str, value: str, unlock: bool) -> None:
    backend = _secure_backend()
    _may_ask(unlock, making=True)
    try:
        backend.set_password(SERVICE, _user(kind, name), value)
    except Exception as e:  # noqa: BLE001 - locked, or its prompt dismissed: said as it is
        raise KeyringUnavailable(f"The keyring couldn't store it ({e or type(e).__name__}), so nothing was "
                                 "stored. Unlock it, then try again.") from e


def set_secret(kind: str, name: str, value: str, unlock: bool = False) -> None:
    """Store a secret, only in a keyring that keeps it safe. Raises KeyringUnavailable (NotAnswering
    when the keyring didn't answer in time; Locked when it is locked and `unlock` isn't given, which
    only something the technician did may give)."""
    _call(_set, kind, name, value, unlock)


def _get(user: str, unlock: bool) -> str | None:
    if _may_ask(unlock) == NONE:
        return None                     # nowhere anything is kept yet (none is made to read from)
    return keyring.get_password(SERVICE, user)


def get_secret(kind: str, name: str, unlock: bool = False) -> str | None:
    """The secret, or None. Raises the keyring's own errors, NotAnswering, and Locked when the keyring
    is locked and `unlock` (something the technician did needs the secret) isn't given."""
    return _call(_get, _user(kind, name), unlock)


def probe() -> None:
    """Ask the keyring something, as a change to a secret would, before one the technician asked for
    (a locked one prompts for its password then): NotAnswering if it doesn't answer in time
    (Unlocking: its prompt is up). Any other failure is left for the change itself to say. Blocks
    for up to ANSWER_SECONDS: called off the event loop, before changes made on it."""
    try:
        _call(_get, "probe:", True)
    except NotAnswering:
        raise
    except Exception:  # noqa: BLE001 - locked, none at all: the change says it as it is
        pass


def delete_secret(kind: str, name: str, unlock: bool = False) -> None:
    """Remove a secret; one that isn't there is no error, and neither is having no keyring at all
    (nothing is kept in none). Raises KeyringUnavailable when the keyring couldn't be asked: it is
    locked (Locked, without `unlock`), its unlock prompt was dismissed, the Secret Service didn't
    answer. Until Nov 2026 only "no such password" was caught, and anything else went up as the
    keyring's own exception from whatever was deleting a provider or a host, half done."""
    _call(_delete, _user(kind, name), unlock)


def _delete(user: str, unlock: bool) -> None:
    try:
        if _may_ask(unlock) == NONE:
            return                      # nowhere anything is kept yet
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
    except Locked:
        raise
    except Exception as e:  # noqa: BLE001 - locked, dismissed, no answer: said as it is
        raise KeyringUnavailable(f"The keyring couldn't remove it ({e or type(e).__name__}), so nothing was "
                                 "changed. Unlock it, then try again.") from e


def has_secret(kind: str, name: str) -> bool:
    return get_secret(kind, name) is not None
