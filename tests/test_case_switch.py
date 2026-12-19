"""A case left (another started or opened) while its folder is slow to take its last state: that
state is still written, and no other DA Toolkit can open the case until it is. Until Dec 2026 one
writer served every case: the next case's first save dropped the last save of the case before it,
and the case was let go of a second after it was left whatever its write was doing, so another
DA Toolkit could open it, change it, and have that change undone by the first one's delayed write."""

import asyncio
import json
import threading
import time

import pytest

from datoolkit import engine as engine_mod
from datoolkit.case import Case
from datoolkit.engine import UserError

from test_engine import env  # noqa: F401


@pytest.fixture
def stalled(monkeypatch):
    """`stalled(case)`: that case's state.json writes wait in the folder until the Event returned is set,
    as on a share that is slow to answer; other cases' writes go through."""
    monkeypatch.setattr(engine_mod, "PERSIST_WAIT_SECONDS", 0.2)
    real = Case.write_state
    held: dict = {}

    def write_state(self, raw, messages):
        gate = held.get(str(self.dir))
        if gate is not None:
            gate.wait(30)
        real(self, raw, messages)
    monkeypatch.setattr(Case, "write_state", write_state)
    gates = []

    def stall(case):
        gate = held[str(case.dir)] = threading.Event()
        gates.append(gate)
        return gate
    yield stall
    for gate in gates:
        gate.set()


def _hypotheses_on_disk(case):
    try:
        return json.loads((case.dir / "state.json").read_text())["hypotheses"]
    except (OSError, ValueError):
        return None


async def _until(check, seconds=5.0):
    """Wait, the event loop running, until check() is true; whether it became so."""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if check():
            return True
        await asyncio.sleep(0.02)
    return bool(check())


async def test_the_last_save_of_a_case_left_while_its_folder_is_slow_is_still_written(env, stalled):  # noqa: F811
    engine, _, _ = env
    engine.new_case("A", "open")
    a = engine.case
    gate = stalled(a)
    engine.hypotheses = [{"id": "H1", "text": "disk full", "status": "open"}]
    engine._persist()                    # stuck in A's folder
    engine.hypotheses = [{"id": "H1", "text": "disk full", "status": "open", "tech_mark": "pinned"}]
    engine._persist()                    # A's last change: waits its turn
    engine.new_case("B", "open")         # B's first save
    gate.set()
    assert await _until(lambda: (_hypotheses_on_disk(a) or [{}])[0].get("tech_mark") == "pinned"), \
        "the pinned hypothesis, A's last change, was dropped for B's first save"
    assert await _until(lambda: _hypotheses_on_disk(engine.case) == [])


async def test_a_case_left_while_its_folder_is_slow_is_held_until_its_last_state_is_written(env, stalled):  # noqa: F811
    engine, _, events = env
    engine.new_case("A", "open")
    a = engine.case
    engine.hypotheses = [{"id": "H1", "text": "disk full", "status": "open", "tech_mark": "pinned"}]
    engine._persist()
    gate = stalled(a)
    engine.hypotheses = [{"id": "H1", "text": "disk full", "status": "open", "tech_mark": "ruled_out"}]
    engine._persist()                    # A's last change, stuck in its folder
    engine.new_case("B", "open")
    await asyncio.sleep(0.5)             # longer than the second A was given until Dec 2026
    assert any("can't be opened, here or in another DA Toolkit" in e.get("text", "")
               for e in events if e["type"] == "toast")
    other = Case.load(a.id)              # another DA Toolkit, as it opens the case
    with pytest.raises(Case.InUse):
        other.lock()
    for refused in (lambda: engine.open_case(a.id), lambda: engine.edit_case(a.id, "renamed")):
        with pytest.raises(UserError, match="last changes are still being written to its folder"):
            refused()
    assert engine.delete_cases([a.id])["deleted"] == []
    gate.set()
    # written, then let go of: the other DA Toolkit opens it, and what it saves stays
    assert await _until(lambda: (_hypotheses_on_disk(a) or [{}])[0].get("tech_mark") == "ruled_out")
    assert await _until(lambda: a.id not in engine._lingering)
    other.lock()
    other.save_state([], [], [], [{"id": "H1", "text": "disk full", "status": "ruled_out", "tech_mark": "ruled_out"}])
    other.unlock()
    await asyncio.sleep(0.3)
    assert _hypotheses_on_disk(a)[0]["status"] == "ruled_out"
    assert any("answered: its last changes are saved" in e.get("text", "") for e in events if e["type"] == "toast")
    engine.open_case(a.id)               # and this one may open it again
    assert engine.hypotheses[0]["status"] == "ruled_out"


async def test_quitting_with_a_save_still_waiting_lets_the_case_go_only_once_it_is_written(env, stalled):  # noqa: F811
    engine, _, _ = env
    engine.new_case("A", "open")
    a = engine.case
    gate = stalled(a)
    engine.hypotheses = [{"id": "H1", "text": "last words", "status": "open"}]
    engine._persist()
    started = time.monotonic()
    await engine.stop()                  # given 3 seconds to write it, then Quit goes on
    assert time.monotonic() - started < 5
    other = Case.load(a.id)
    with pytest.raises(Case.InUse):      # not let go of while the write may still land
        other.lock()
    gate.set()
    assert await _until(lambda: _hypotheses_on_disk(a) == [{"id": "H1", "text": "last words", "status": "open"}])
    assert await _until(lambda: a.id not in engine._lingering)
    other.lock()
    other.unlock()


def test_a_write_waiting_for_one_file_is_dropped_only_for_a_newer_one_of_the_same_file(tmp_path):
    from datoolkit.offloop import LatestWriter

    writer, went, gate, under_way = LatestWriter(), [], threading.Event(), threading.Event()
    writer.submit(lambda: (under_way.set(), gate.wait(10), went.append("first")), 0)
    assert under_way.wait(5)
    writer.submit(lambda: went.append("second"), 0)          # kept: a job is handed over after it
    writer.after(lambda: went.append("patch"))               # never dropped
    writer.submit(lambda: went.append("third"), 0)
    writer.submit(lambda: went.append("fourth"), 0)          # the third dropped for it
    called = []
    assert writer.when_idle(lambda: called.append(list(went)))
    gate.set()
    assert writer.idle(5)
    assert went == ["first", "second", "patch", "fourth"]
    assert called == [["first", "second", "patch", "fourth"]]
    assert writer.when_idle(lambda: None) is False           # idle now: nothing to wait for


async def test_a_signature_check_ending_while_a_case_left_is_still_being_written_lands_after_that_write(
        env, stalled):  # noqa: F811
    """The check of a TEE reply ends after its case was left, and the case's last state is still waiting for its
    folder: the result is put on the entry after that state is written, not before it (which the write would undo)
    nor in place of it."""
    from test_case_bound import _tee_turn_held, drained

    engine, fake, _ = env
    gate, case_a, index = await _tee_turn_held(engine, fake)
    folder = stalled(case_a)
    engine.hypotheses = [{"id": "H1", "text": "VPN gateway", "status": "open", "tech_mark": "pinned"}]
    engine._persist()                    # A's last change, stuck in its folder
    engine.new_case("Case B", "open")
    gate.set()                           # the check ends: A is still being written
    await drained(engine)
    folder.set()
    assert await _until(lambda: case_a.id not in engine._lingering)
    saved = json.loads((case_a.dir / "state.json").read_text(encoding="utf-8"))
    assert saved["chat"][index]["tee_signature"] == "verified"
    assert saved["hypotheses"][0]["tech_mark"] == "pinned"


def test_a_case_made_here_and_loaded_again_share_one_writer_when_the_cases_folder_is_linked(tmp_path):
    """The case folder linked elsewhere (a share, as on the lab machines): the Case started here and one loaded
    again for the same folder named it two ways, and had a writer each, so the state written by one could land
    after a newer one written by the other."""
    real = tmp_path / "share"
    real.mkdir()
    (tmp_path / "cases").symlink_to(real)
    made = Case.create("job", "open", root=tmp_path / "cases")
    again = Case.load(made.id, root=tmp_path / "cases")
    assert made.dir == again.dir and made.state_writer is again.state_writer
