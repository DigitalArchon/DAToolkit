"""The engine's own state: an emptied command box, a reply left at "checking", how much of a
transcript a capture reads, and how often a snapshot reads the pin store."""

import pytest

from datoolkit.config import Host
from datoolkit.engine import UserError

from test_engine import env  # noqa: F401


def _queue_one(engine, command="systemctl restart nginx"):
    engine.new_case("queue", "open")
    return engine.queue.add("c1", [{"session_id": "local", "command": command, "risk": "disruptive"}])[0]


# ---------------------------------------------------------------- an emptied command box

@pytest.mark.parametrize("emptied", ["", "   ", "\n\t ", "\u200b\u200b", " \u2060 "])
async def test_an_emptied_command_is_refused_not_taken_as_no_change(env, emptied):  # noqa: F811
    engine, _, events = env
    p = _queue_one(engine)
    events.clear()
    with pytest.raises(UserError, match=f"#{p.num}'s command is empty. To leave it out, skip the item instead"):
        engine.update_item(p.num, command=emptied)
    with pytest.raises(UserError, match="command is empty"):
        engine.update_item(p.num, command=emptied, status="ran", note="x")       # whole: no part of it applied
    assert (p.command, p.status, p.note, p.edited) == ("systemctl restart nginx", "pending", "", False)
    assert not [e for e in events if e["type"] == "queue"]
    engine.update_item(p.num, status="skipped", note="not needed")               # what the message says to do
    assert p.status == "skipped"


async def test_an_edit_and_a_status_alone_still_go_through(env):  # noqa: F811
    engine, _, _ = env
    p = _queue_one(engine)
    assert engine.update_item(p.num, command="systemctl reload nginx")["command"] == "systemctl reload nginx"
    assert engine.update_item(p.num, status="ran")["status"] == "ran"
    assert engine.update_item(p.num, note="done")["note"] == "done"


# ---------------------------------------------------------------- a reply left at "checking"

async def test_a_reply_left_checking_when_the_app_closed_is_unchecked_on_open(env):  # noqa: F811
    engine, _, _ = env
    engine.new_case("tee", "open")
    case = engine.case
    engine.chat += [{"kind": "user", "text": "hello"},
                    {"kind": "assistant", "text": "hi", "model": "TEE/glm-5.3", "tee_signature": "checking"},
                    {"kind": "assistant", "text": "again", "model": "TEE/glm-5.3", "tee_signature": "verified"}]
    engine._persist()
    engine.new_case("other", "open")                     # as after a restart: no check of it is running
    engine.open_case(case.id)
    assert [e.get("tee_signature") for e in engine.chat[:3]] == [None, "unchecked", "verified"]
    assert case.load_state()["chat"][1]["tee_signature"] == "unchecked"          # and saved so


# ---------------------------------------------------------------- capture

async def test_capture_reads_a_bounded_part_of_a_long_output_and_says_so(env, monkeypatch):  # noqa: F811
    engine, _, _ = env
    p = _queue_one(engine, "tail -f /var/log/syslog")
    monkeypatch.setattr(type(engine), "CAPTURE_MAX_BYTES", 1000)
    path = engine.case.transcript_path("local")
    path.write_bytes(b"before\n" + b"first line\n" + b"x" * 5000 + b"\nlast line\n")
    p.capture_start = len(b"before\n")
    got = engine.capture(p.num)
    assert got["truncated"] is True and got["skipped_bytes"] == 5022 - 1000
    assert got["text"].startswith("first line\nxxx") and got["text"].endswith("xxx\nlast line")
    assert "\n[... 4,022 bytes of output not read from the transcript ...]\n" in got["text"]
    assert len(got["text"]) < 1100
    # up to the next command's start, when there is one, and whole when it fits
    q = engine.queue.add("c2", [{"session_id": "local", "command": "uptime", "risk": "read_only"}])[0]
    q.capture_start = len(b"before\nfirst line\n")
    assert engine.capture(p.num) == {"text": "first line", "source": "transcript"}
    assert engine.capture(q.num)["truncated"] is True and "first line" not in engine.capture(q.num)["text"]
    monkeypatch.setattr(type(engine), "CAPTURE_MAX_BYTES", 4 * 1024 * 1024)
    assert engine.capture(q.num) == {"text": "x" * 5000 + "\nlast line", "source": "transcript"}


async def test_a_session_opened_again_gets_an_id_and_transcript_of_its_own(env):  # noqa: F811
    """A command run in a session that was then closed: the session opened in its place doesn't
    write on its transcript, so the command's captured output ends where that session ended."""
    engine, _, _ = env
    engine.new_case("again", "open")
    first = engine.open_session("local")["id"]
    p = engine.queue.add("c1", [{"session_id": first, "command": "echo hi", "risk": "read_only"}])[0]
    engine.case.transcript_path(first).write_bytes(b"$ echo hi\nhi\n")
    p.capture_start = 0
    engine.close_session(first)
    second = engine.open_session("local")["id"]
    assert second != first and engine.case.transcript_path(second) != engine.case.transcript_path(first)
    with engine.case.transcript_path(second).open("ab") as f:
        f.write(b"$ typed in the new session\n")
    assert engine.capture(p.num)["text"] == "$ echo hi\nhi"
    engine.close_session(second)


# ---------------------------------------------------------------- the pin store

async def test_a_snapshot_reads_the_pin_store_once(env, monkeypatch):  # noqa: F811
    engine, _, _ = env
    engine.cfg.hosts += [Host(f"rdp{n}", "rdp", f"10.0.0.{n}", auth="password") for n in range(1, 6)]
    engine.pins.pin("10.0.0.3", 3389, {"sha256": "AA:BB", "subject": "CN=rdp3", "issuer": "CN=rdp3", "not_after": "2030-01-01"})
    reads, real = [], type(engine.pins)._load

    def load(self):
        reads.append(1)
        return real(self)

    monkeypatch.setattr(type(engine.pins), "_load", load)
    view = engine._config_view()
    assert reads == [1]
    assert {h["name"]: h.get("pinned") for h in view["hosts"]} == {
        "web01": None, "rdp1": "", "rdp2": "", "rdp3": "AA:BB", "rdp4": "", "rdp5": ""}
    reads.clear()
    engine.cfg.hosts = [h for h in engine.cfg.hosts if h.kind != "rdp"]
    engine._config_view()
    assert reads == []                                   # no host that could have a pin: not read at all


async def test_the_case_state_is_written_off_the_event_loop_and_a_folder_that_doesnt_answer_doesnt_stop_it(
        env, monkeypatch):  # noqa: F811
    """state.json was written and flushed whole on the event loop after every change: a case folder
    that didn't answer froze the window and every terminal for good."""
    import json
    import threading
    import time

    from datoolkit import engine as engine_mod
    from datoolkit.case import Case

    engine, _, events = env
    engine.new_case("stalled", "open")
    monkeypatch.setattr(engine_mod, "PERSIST_WAIT_SECONDS", 0.2)
    answer = threading.Event()
    real = Case.write_state
    written_on = []

    def stalled(self, raw, messages):
        written_on.append(threading.current_thread())
        answer.wait(30)
        real(self, raw, messages)
    monkeypatch.setattr(Case, "write_state", stalled)
    try:
        engine.hypotheses = [{"id": "H1", "text": "first"}]
        started = time.monotonic()
        engine._persist()                                    # waited for a short while only
        assert time.monotonic() - started < 1
        assert any("isn't answering" in e.get("text", "") for e in events if e["type"] == "toast")
        for n in (2, 3):
            engine.hypotheses = [{"id": "H1", "text": f"change {n}"}]
            started = time.monotonic()
            engine._persist()                                # not waited for at all while it is stuck
            assert time.monotonic() - started < 0.1
        assert threading.current_thread() not in written_on
    finally:
        answer.set()
    assert engine._state_writer.idle(5)
    state = json.loads((engine.case.dir / "state.json").read_text())
    assert state["hypotheses"][0]["text"] == "change 3", "the newest written once the folder answers"
    assert len(written_on) == 2, "the one in between dropped for it"
