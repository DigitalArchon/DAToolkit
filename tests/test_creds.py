"""Secrets go only to a keyring that keeps them safe (creds.py): with none running, keyring may
pick one that writes to a plain file, and the API keys and the hosts' passwords were written
there. After DA Private Coder's creds._backend (Nov 2026). Nothing here touches the real keyring:
conftest's MemoryKeyring, or one standing in for a plaintext or a locked one."""

import asyncio
import threading
import time

import keyring
import keyring.core
import pytest
from keyring.backend import KeyringBackend

from datoolkit import creds
from datoolkit.config import Config
from datoolkit.engine import Engine, UserError


class PlaintextKeyring(KeyringBackend):
    """What keyrings.alt's PlaintextKeyring is: a file anyone with the disk can read."""
    priority = 0.5

    def __init__(self):
        super().__init__()
        self.written = {}

    def get_password(self, service, username):
        return self.written.get((service, username))

    def set_password(self, service, username, password):
        self.written[(service, username)] = password

    def delete_password(self, service, username):
        self.written.pop((service, username), None)


class LockedKeyring(PlaintextKeyring):
    priority = 1

    def set_password(self, service, username, password):
        raise keyring.errors.KeyringLocked("the collection is locked")


@pytest.fixture
def plaintext(monkeypatch):
    backend = PlaintextKeyring()
    old = keyring.get_keyring()
    keyring.set_keyring(backend)
    looked = []
    monkeypatch.setattr(keyring.core, "init_backend", lambda *a: looked.append(1))   # never the real one
    yield backend, looked
    keyring.set_keyring(old)


def test_a_keyring_that_writes_a_plain_file_is_refused(plaintext):
    backend, looked = plaintext
    with pytest.raises(creds.KeyringUnavailable, match="No secure keyring is available.*nothing was stored"):
        creds.set_secret("provider", "NanoGPT", "sk-secret")
    assert backend.written == {} and looked == [1]          # looked for again first: one may have started


def test_a_locked_keyring_says_so_and_stores_nothing():
    backend = LockedKeyring()
    old = keyring.get_keyring()
    keyring.set_keyring(backend)
    try:
        with pytest.raises(creds.KeyringUnavailable, match="couldn't store it.*locked"):
            creds.set_secret("host", "dc01", "hunter2")
    finally:
        keyring.set_keyring(old)


async def test_settings_save_nothing_when_the_keyring_would_not_keep_it(plaintext, tmp_path):
    backend, _ = plaintext
    engine = Engine(Config(), lambda e: None, tmp_path / "rt", save_config=lambda c: None)
    with pytest.raises(UserError, match="Provider not saved. No secure keyring"):
        engine.save_provider({"name": "NanoGPT", "base_url": "https://nano-gpt.com/api/v1"}, "sk-secret")
    with pytest.raises(UserError, match="Provider not saved. No secure keyring"):
        engine.save_provider({"name": "Mine", "base_url": "https://bob:hunter2@llm.example/v1"})
    with pytest.raises(UserError, match="Host not saved. No secure keyring"):
        engine.save_host({"name": "dc01", "kind": "ssh", "host": "dc01.lan", "auth": "password"}, "hunter2")
    assert engine.cfg.providers == [] and engine.cfg.hosts == [] and backend.written == {}
    engine.save_provider({"name": "Local", "base_url": "http://localhost:11434/v1"})     # nothing secret: saved
    assert [p.name for p in engine.cfg.providers] == ["Local"]


async def test_a_password_ticked_to_be_saved_is_used_even_when_it_cannot_be(plaintext, tmp_path):
    backend, _ = plaintext
    events = []
    engine = Engine(Config(), events.append, tmp_path / "rt", save_config=lambda c: None)
    asking = asyncio.create_task(engine.ask_user("s1", "Password:", secret=True, can_save=True, host_name="dc01"))
    for _ in range(100):
        if engine._prompts:
            break
        await asyncio.sleep(0.01)
    engine.answer_prompt(next(iter(engine._prompts)), "hunter2", save=True)
    assert await asking == "hunter2"
    # it is saved once the connection it was typed for has authenticated: here, the remote desktop is there
    from datoolkit.sessions.manager import RdpSession
    engine.rdp_connected(RdpSession(id="s1", name="dc01", params={}, host_name="dc01"), None)
    while engine._background:            # saved off the event loop
        await asyncio.gather(*list(engine._background), return_exceptions=True)
    assert backend.written == {}
    assert any(e.get("type") == "toast" and "password for dc01 wasn't saved" in e.get("text", "") for e in events)


# ---------------------------------------------------------------- removing a secret

class Relocked(KeyringBackend):
    """A keyring that held secrets and is locked now, its unlock prompt dismissed: what keyring's
    Secret Service backend raises then (KeyringLocked, or InitError when the service doesn't
    answer), and KWallet's (PasswordDeleteError "Cancelled by user" for a delete)."""
    priority = 1

    def __init__(self, error=keyring.errors.KeyringLocked("Failed to unlock the collection!"), on_delete=None):
        super().__init__()
        self.store = {}
        self.error, self.on_delete = error, on_delete or error
        self.locked = False

    def get_password(self, service, username):
        if self.locked:
            raise self.error
        return self.store.get((service, username))

    def set_password(self, service, username, password):
        if self.locked:
            raise self.error
        self.store[(service, username)] = password

    def delete_password(self, service, username):
        if self.locked:
            raise self.on_delete
        if (service, username) not in self.store:
            raise keyring.errors.PasswordDeleteError("No such password!")
        del self.store[(service, username)]


@pytest.fixture(params=["locked", "no answer", "kwallet cancelled"])
def relocked(request):
    backend = {"locked": Relocked(),
               "no answer": Relocked(keyring.errors.InitError("Failed to create the collection")),
               "kwallet cancelled": Relocked(on_delete=keyring.errors.PasswordDeleteError("Cancelled by user"))}[request.param]
    old = keyring.get_keyring()
    keyring.set_keyring(backend)
    yield backend
    keyring.set_keyring(old)


def test_a_secret_that_isnt_there_is_no_error_and_one_that_cant_be_removed_is(relocked):
    creds.set_secret("host", "dc01", "hunter2")
    creds.delete_secret("host", "never-saved")                   # not there: nothing to do
    relocked.locked = True
    with pytest.raises(creds.KeyringUnavailable, match="couldn't remove it.*nothing was changed"):
        creds.delete_secret("host", "dc01")
    relocked.locked = False
    assert creds.get_secret("host", "dc01") == "hunter2"
    creds.delete_secret("host", "dc01")
    assert creds.get_secret("host", "dc01") is None


def test_with_no_keyring_at_all_there_is_nothing_to_remove():
    from keyring.backends.fail import Keyring as NoKeyring
    old = keyring.get_keyring()
    keyring.set_keyring(NoKeyring())
    try:
        creds.delete_secret("provider", "Local")                 # a local model server never had a key
    finally:
        keyring.set_keyring(old)


async def test_deleting_with_a_locked_keyring_changes_nothing(relocked, tmp_path):
    from datoolkit.config import Host, Provider
    cfg = Config(providers=[Provider("Mine", "https://llm.example/v1"), Provider("Other", "https://other.example/v1")],
                 hosts=[Host(name="dc01", kind="ssh", host="10.99.0.9", auth="password")],
                 active_provider="Mine", active_model="m1")
    creds.set_secret("provider", "Mine", "sk-mine")
    creds.set_secret("host", "dc01", "hunter2")
    saved, events = [], []
    engine = Engine(cfg, events.append, tmp_path / "rt", save_config=lambda c: saved.append(c.to_dict()))
    before = cfg.to_dict()
    relocked.locked = True
    with pytest.raises(UserError, match="Provider not deleted. The keyring couldn't remove it"):
        engine.delete_provider("Mine")
    with pytest.raises(UserError, match="Host not deleted. The keyring couldn't remove it"):
        engine.delete_host("dc01")
    with pytest.raises(UserError, match="password for dc01 wasn't forgotten. The keyring couldn't remove it"):
        engine.forget_host_password("dc01")
    # a rename moves the secret to the new name: reading it, or removing the old one, can fail too
    with pytest.raises(UserError, match="Provider not saved. The keyring"):
        engine.save_provider({"name": "Mine 2", "base_url": "https://llm.example/v1"}, original_name="Mine")
    with pytest.raises(UserError, match="Host not saved. The keyring"):
        engine.save_host({"name": "dc02", "kind": "ssh", "host": "10.99.0.9", "auth": "password"}, original_name="dc01")
    assert engine.cfg.to_dict() == before and saved == []        # memory and config.toml as they were
    assert not [e for e in events if e["type"] == "state"]
    assert relocked.store == {("datoolkit", "provider:Mine"): "sk-mine", ("datoolkit", "host:dc01"): "hunter2"}
    relocked.locked = False                                      # unlocked: the same clicks go through
    engine.delete_provider("Mine")
    engine.delete_host("dc01")
    assert [p.name for p in engine.cfg.providers] == ["Other"] and engine.cfg.hosts == [] and relocked.store == {}
    assert saved[-1]["providers"][0]["name"] == "Other" and saved[-1]["hosts"] == []


# ---------------------------------------------------------------- a keyring that doesn't answer

class Unanswering(KeyringBackend):
    """A keyring that waits for its password with nobody there to give it (a locked collection whose
    prompt nobody sees), or a Secret Service that has hung: each call waits until `answer` is set."""
    priority = 1

    def __init__(self):
        super().__init__()
        self.store, self.asked = {}, []
        self.answer = threading.Event()

    def get_password(self, service, username):
        self.asked.append(("get", username))
        self.answer.wait(30)
        return self.store.get((service, username))

    def set_password(self, service, username, password):
        self.asked.append(("set", username))
        self.answer.wait(30)
        self.store[(service, username)] = password

    def delete_password(self, service, username):
        self.asked.append(("delete", username))
        self.answer.wait(30)
        self.store.pop((service, username), None)


@pytest.fixture
def unanswering(monkeypatch):
    backend = Unanswering()
    old = keyring.get_keyring()
    keyring.set_keyring(backend)
    monkeypatch.setattr(creds, "ANSWER_SECONDS", 0.3)
    try:
        yield backend
    finally:
        backend.answer.set()
        assert creds.wait_answering(5), "the keyring's thread is free again for the tests after this one"
        keyring.set_keyring(old)


def test_a_keyring_that_doesnt_answer_is_given_up_on_and_not_waited_behind(unanswering):
    """Every call waited for as long as the keyring did: for good, on the event loop too."""
    started = time.monotonic()
    with pytest.raises(creds.NotAnswering, match="didn't answer within 0.3 seconds.*locked"):
        creds.get_secret("provider", "NanoGPT")
    assert time.monotonic() - started < 2
    assert isinstance(creds.NotAnswering(), creds.KeyringUnavailable), "taken as a locked keyring is"
    started = time.monotonic()
    for call in (lambda: creds.set_secret("host", "dc01", "hunter2"), lambda: creds.delete_secret("host", "dc01"),
                 lambda: creds.has_secret("host", "dc01"), creds.probe):
        with pytest.raises(creds.NotAnswering):
            call()
    assert time.monotonic() - started < 0.2, "while the first still waits, the rest fail at once"
    assert "didn't answer" in creds.backend_error()
    assert unanswering.asked == [("get", "provider:NanoGPT")] and not creds.answering()
    unanswering.answer.set()                           # its password given: asked again as before
    assert creds.wait_answering(5) and creds.answering()
    unanswering.store[("datoolkit", "provider:NanoGPT")] = "sk-x"
    assert creds.get_secret("provider", "NanoGPT") == "sk-x"


def test_a_call_given_up_before_the_keyring_got_to_it_is_never_made(unanswering):
    first = threading.Thread(target=lambda: pytest.raises(creds.NotAnswering, creds.get_secret, "provider", "A"))
    first.start()
    while not unanswering.asked:
        time.sleep(0.01)
    # queued behind the first while it waits, and given up on too
    with pytest.raises(creds.NotAnswering):
        creds.set_secret("provider", "B", "sk-late")
    first.join()
    unanswering.answer.set()
    assert creds.wait_answering(5)
    time.sleep(0.1)
    assert unanswering.asked == [("get", "provider:A")] and unanswering.store == {}, "not stored late"


def test_the_windows_state_doesnt_wait_behind_a_keyring_call_under_way(unanswering, monkeypatch):
    """The window's state asked for the keyring's backend on the event loop, behind whatever call
    was with the keyring then (the start's own lookups among them)."""
    monkeypatch.setattr(creds, "ANSWER_SECONDS", 1.5)
    monkeypatch.setattr(creds, "_said", [None])        # a keyring found fine the last time it was asked
    asking = threading.Thread(target=lambda: pytest.raises(creds.NotAnswering, creds.get_secret, "provider", "A"))
    asking.start()
    while not unanswering.asked:
        time.sleep(0.01)
    started = time.monotonic()
    assert creds.backend_error(wait=False) is None, "what it last found"
    assert time.monotonic() - started < 0.1
    asking.join()
    assert "didn't answer" in creds.backend_error(wait=False)


async def test_the_window_isnt_held_up_by_a_keyring_that_doesnt_answer(unanswering, tmp_path):
    """The window's state (and each event socket's first message) asked the keyring about every
    provider and host, on the event loop, every time: a keyring that never answered froze it all."""
    from datoolkit.config import Host, Provider
    cfg = Config(providers=[Provider(f"P{i}", f"https://p{i}.example/v1") for i in range(4)],
                 hosts=[Host(name=f"h{i}", kind="ssh", host=f"h{i}.lan") for i in range(4)])
    engine = Engine(cfg, lambda e: None, tmp_path / "rt", save_config=lambda c: None)
    started = time.monotonic()
    view = engine.snapshot()
    assert time.monotonic() - started < 2, "one call waited for, ANSWER_SECONDS, the rest at once"
    assert not any(p["has_key"] for p in view["config"]["providers"])
    assert "didn't answer" in engine.snapshot()["keyring_error"], "the banner says so while it waits"
    unanswering.answer.set()                           # answering again, but the failure is kept a while
    assert creds.wait_answering(5)
    asked = len(unanswering.asked)
    engine.snapshot()
    assert len(unanswering.asked) == asked, "not asked again at each refresh"
    # a change to the settings asks the keyring off the loop first, and says it at once when it doesn't answer
    unanswering.answer.clear()
    with pytest.raises(UserError, match="Nothing was changed. The keyring didn't answer"):
        await asyncio.wait_for(engine.keyring_ready(), 2)
    with pytest.raises(UserError, match="Provider not saved. The keyring didn't answer"):
        engine.save_provider({"name": "P9", "base_url": "https://p9.example/v1"}, "sk-new")
    assert [p.name for p in engine.cfg.providers] == [f"P{i}" for i in range(4)]


async def test_an_ai_request_reads_its_key_off_the_event_loop(tmp_path, memory_keyring):
    """Every AI request asked the keyring for the provider's key on the event loop."""
    from datoolkit.config import Provider
    cfg = Config(providers=[Provider("P", "https://p.example/v1")])
    engine = Engine(cfg, lambda e: None, tmp_path / "rt", save_config=lambda c: None)
    creds.set_secret("provider", "P", "sk-p")
    loop_thread = threading.current_thread()
    asked_on = []
    real = memory_keyring.get_password
    memory_keyring.get_password = lambda s, u: asked_on.append(threading.current_thread()) or real(s, u)
    await engine._key_off_loop(cfg.providers[0])
    assert engine._client(cfg.providers[0])._client.api_key == "sk-p"
    assert asked_on and loop_thread not in asked_on


async def test_a_password_accepted_by_its_host_is_saved_off_the_event_loop(tmp_path, memory_keyring):
    engine = Engine(Config(), lambda e: None, tmp_path / "rt", save_config=lambda c: None)
    loop_thread = threading.current_thread()
    stored_on = []
    real = memory_keyring.set_password
    memory_keyring.set_password = lambda s, u, p: stored_on.append(threading.current_thread()) or real(s, u, p)
    engine.sessions.unsaved["s1"] = ("dc01", "hunter2")
    engine._password_accepted("s1")                    # as a terminal's reader calls it, on the loop
    while engine._background:
        await asyncio.gather(*list(engine._background), return_exceptions=True)
    assert creds.get_secret("host", "dc01") == "hunter2" and stored_on and loop_thread not in stored_on


async def test_what_the_keyring_holds_is_learned_off_the_event_loop_as_the_app_starts(tmp_path, memory_keyring):
    """So the window's first state asks the keyring nothing on the loop."""
    from datoolkit.config import Host, Provider
    cfg = Config(providers=[Provider("P", "https://p.example/v1"), Provider("Q", "https://q.example/v1")],
                 hosts=[Host(name="h", kind="ssh", host="h.lan")])
    creds.set_secret("provider", "P", "sk-p")
    creds.set_secret("host", "h", "pw")
    engine = Engine(cfg, lambda e: None, tmp_path / "rt", save_config=lambda c: None)
    await engine._warm_secrets()

    def not_on_the_loop(*a):
        raise AssertionError("asked on the event loop")
    memory_keyring.get_password = not_on_the_loop
    view = engine.snapshot()["config"]
    assert [p["has_key"] for p in view["providers"]] == [True, False] and view["hosts"][0]["has_password"]
