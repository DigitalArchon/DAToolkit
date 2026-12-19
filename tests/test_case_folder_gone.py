"""What the technician asks of a case's folder (start, open, edit or delete a case, move a client's cases,
attach a photo, read a command's output back, save, list, compare or delete a baseline) is done off the
event loop, given CASE_ACTION_SECONDS: a folder on a share that has gone answers nothing, and until Dec 2026
each of these waited for it on the loop, freezing the window, every terminal and the phone with it. Here
the folder "answers" only once the test lets it; the page is told within the limit, the loop never stops,
and what the folder does once it answers is not used."""

import asyncio
import base64
import json
import threading
import time
from pathlib import Path

import httpx
import pytest

from datoolkit import config as config_mod
from datoolkit import engine as engine_mod
from datoolkit.case import Case
from datoolkit.server.app import create_app

from test_engine import env  # noqa: F401
from test_images import jpeg_with_everything

LIMIT = 0.4           # CASE_ACTION_SECONDS in these tests
ANSWERS_AFTER = 3.0   # when the folder answers, if nothing else lets it go first


def _stuck_until(gate: threading.Event, real, when=lambda *a, **k: True):
    """`real` as it is on a share that has gone: it waits for `gate` first (when `when` says so)."""
    def stuck(*args, **kwargs):
        if when(*args, **kwargs):
            gate.wait(ANSWERS_AFTER + 5)
        return real(*args, **kwargs)
    return stuck


async def _asked(engine, method, path, body, gate):
    """The route called while the folder doesn't answer: (its response, how long it took, how often the
    event loop ran meanwhile)."""
    app = create_app("main", lambda emit: engine)
    app.state.engine = engine
    ticks = 0

    async def tick():
        nonlocal ticks
        while True:
            await asyncio.sleep(0.01)
            ticks += 1
    ticker = asyncio.create_task(tick())
    answers = threading.Timer(ANSWERS_AFTER, gate.set)
    answers.start()
    started = time.monotonic()
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            r = await c.request(method, path, json=body, headers={"x-token": "main"})
    finally:
        took = time.monotonic() - started
        ticker.cancel()
        answers.cancel()
        gate.set()
    return r, took, ticks


@pytest.fixture
def stuck(env, monkeypatch):  # noqa: F811
    engine, fake, _ = env
    monkeypatch.setattr(engine_mod, "CASE_ACTION_SECONDS", LIMIT, raising=False)
    monkeypatch.setattr(engine_mod, "CASE_READ_SECONDS", LIMIT)
    return engine, fake, monkeypatch, threading.Event()


def _two_cases(engine):
    engine.add_client("Acme")
    engine.new_case("left", "open", client="Acme")
    left = engine.case
    engine.new_case("open now", "open")
    assert left.state_writer.idle(5)
    return left


def _baseline_session(engine):
    engine.open_session("local")
    sid = engine.sessions.roster()[0]["id"]
    for p in engine.queue_recipe("baseline-linux", sid):
        engine.update_item(p.num, status="ran")
    return sid


def _new_case(engine, mp, gate):
    mp.setattr(Case, "create", classmethod(_stuck_until(gate, Case.create.__func__)))
    before = engine.case.id
    return "POST", "/api/case", {"name": "x", "sensitivity": "open"}, lambda: engine.case.id == before


def _open_case(engine, mp, gate):
    left = _two_cases(engine)
    mp.setattr(Case, "load", classmethod(_stuck_until(gate, Case.load.__func__)))

    def nothing_used():                 # not opened, and let go of once the folder answers
        if engine.case.name != "open now":
            return False
        other = Case(name="", sensitivity="open", id=left.id, dir=left.dir)
        try:
            other.lock()
        except Case.InUse:
            return False
        other.unlock()
        return True
    return "POST", "/api/case/open", {"id": left.id}, nothing_used


def _edit_case(engine, mp, gate):
    left = _two_cases(engine)
    mp.setattr(Case, "load", classmethod(_stuck_until(gate, Case.load.__func__)))
    return "POST", "/api/case/edit", {"id": left.id, "name": "renamed"}, \
        lambda: Case.load(left.id).name == "left"


def _delete_cases(engine, mp, gate):
    from datoolkit import case as case_mod

    left = _two_cases(engine)
    mp.setattr(case_mod, "_lock_dir", _stuck_until(gate, case_mod._lock_dir, lambda d: Path(d) == left.dir))
    return "POST", "/api/cases/delete", {"ids": [left.id]}, lambda: left.dir.is_dir()


def _rename_client(engine, mp, gate):
    left = _two_cases(engine)
    mp.setattr(Case, "list_all", staticmethod(_stuck_until(gate, Case.list_all)))
    return "POST", "/api/clients/Acme", {"name": "Acme Pty Ltd"}, \
        lambda: engine.cfg.clients == ["Acme"] and Case.load(left.id).client == "Acme"


def _send_photo(engine, mp, gate):
    engine.select_model("Fake", "anthropic/claude-opus-5.5")
    mp.setattr(config_mod, "write_atomic", _stuck_until(gate, config_mod.write_atomic,
                                                         lambda path, *a, **k: Path(path).name.startswith("img-")))
    photo = "data:image/jpeg;base64," + base64.b64encode(jpeg_with_everything()).decode()
    return "POST", "/api/send", {"message": "what is this", "images": [photo]}, \
        lambda: not engine.chat and not engine.busy


def _capture(engine, mp, gate):
    engine.open_session("local")
    sid = engine.sessions.roster()[0]["id"]
    p = engine.queue.add("c1", [{"session_id": sid, "command": "uptime", "risk": "read_only"}])[0]
    p.capture_start = 0
    mp.setattr(Case, "transcript_file", _stuck_until(gate, Case.transcript_file))
    return "GET", f"/api/queue/{p.num}/capture", None, lambda: True


def _save_baseline(engine, mp, gate):
    sid = _baseline_session(engine)
    mp.setattr(engine_mod, "private_dir", _stuck_until(gate, engine_mod.private_dir))
    return "POST", "/api/baselines/save", {"session_id": sid}, \
        lambda: not (config_mod.data_dir() / "baselines").exists() or not any((config_mod.data_dir() / "baselines").rglob("*.json"))


def _with_a_baseline(engine, mp, gate):
    sid = _baseline_session(engine)
    engine.capture = lambda num: {"text": "line", "source": "transcript"}     # this one baseline's output
    saved = engine.save_baseline(sid)
    del engine.capture
    real = Path.glob
    mp.setattr(Path, "glob", _stuck_until(gate, real, lambda self, *a, **k: "baselines" in str(self)))
    return sid, saved


def _list_baselines(engine, mp, gate):
    _with_a_baseline(engine, mp, gate)
    return "GET", "/api/baselines", None, lambda: True


def _diff_baseline(engine, mp, gate):
    sid, _ = _with_a_baseline(engine, mp, gate)
    return "POST", "/api/baselines/diff", {"session_id": sid}, lambda: True


def _delete_baseline(engine, mp, gate):
    _, saved = _with_a_baseline(engine, mp, gate)
    real = Path.is_file
    mp.setattr(Path, "is_file", _stuck_until(gate, real, lambda self, *a, **k: "baselines" in str(self)))
    return "POST", "/api/baselines/delete", {"path": saved["path"]}, lambda: Path(saved["path"]).exists()


async def _compact_apply(engine, mp, gate, fake):
    from test_compact import _three_exchanges
    from test_research import say

    await _three_exchanges(engine, fake)
    fake.responses.append(say("Summary."))
    await engine.compact_preview(1)
    before = list(engine.conv)
    mp.setattr(config_mod, "write_atomic", _stuck_until(gate, config_mod.write_atomic,
                                                         lambda path, *a, **k: "before-compact" in Path(path).name))
    return "POST", "/api/context/compact/apply", {"summary": "Summary."}, \
        lambda: engine.conv == before and not engine.compactions


async def _compact_undo(engine, mp, gate, fake):
    from test_compact import _three_exchanges
    from test_research import say

    await _three_exchanges(engine, fake)
    fake.responses.append(say("Summary."))
    await engine.compact_preview(1)
    engine.compact_apply("Summary.")
    mp.setattr(Path, "read_text", _stuck_until(gate, Path.read_text, lambda self, *a, **k: "before-compact" in self.name))
    return "POST", "/api/context/compact/undo", None, lambda: len(engine.compactions) == 1


def _transcript(engine, mp, gate, fake):
    engine.open_session("local")
    sid = engine.sessions.roster()[0]["id"]
    mp.setattr(Case, "transcript_file", _stuck_until(gate, Case.transcript_file))
    return "GET", f"/api/case/transcript?sid={sid}", None, lambda: True


def _write_up(engine, mp, gate, fake):
    engine.select_model("Fake", "anthropic/claude-opus-5.5")
    engine.conv.append({"role": "user", "content": "web01 is slow"})

    async def complete(client, prov, model, messages, replies=None):
        return "SUMMARY"
    engine._complete = complete
    mp.setattr(config_mod, "write_atomic", _stuck_until(gate, config_mod.write_atomic,
                                                         lambda path, *a, **k: Path(path).name == "ticket-summary.md"))
    return "POST", "/api/export/summary", None, \
        lambda: "ticket_summary" not in [json.loads(line)["event"] for line in
                                         (engine.case.dir / "events.jsonl").read_text().splitlines()]


_WITH_FAKE = (_compact_apply, _compact_undo, _transcript, _write_up)


@pytest.mark.parametrize("action", [_new_case, _open_case, _edit_case, _delete_cases, _rename_client, _send_photo,
                                    _capture, _save_baseline, _list_baselines, _diff_baseline, _delete_baseline,
                                    _compact_apply, _compact_undo, _transcript, _write_up],
                         ids=lambda f: f.__name__.strip("_"))
async def test_a_case_folder_that_doesnt_answer_doesnt_stop_the_window(stuck, action):
    engine, fake, mp, gate = stuck
    engine.new_case("open now", "open")
    asked = action(engine, mp, gate, fake) if action in _WITH_FAKE else action(engine, mp, gate)
    method, path, body, nothing_used = (await asked) if asyncio.iscoroutine(asked) else asked
    r, took, ticks = await _asked(engine, method, path, body, gate)
    assert took < ANSWERS_AFTER - 1, f"the page waited {took:.1f} s for the folder"
    assert ticks >= 10, "the event loop stood still while the folder didn't answer"
    said = r.json().get("error", "") if r.status_code != 200 else str(r.json().get("errors", ""))
    assert "didn't answer within" in said, (r.status_code, r.text)
    await asyncio.sleep(0.3)            # the folder has answered: what it did then is not used
    for _ in range(100):
        if nothing_used():
            break
        await asyncio.sleep(0.05)
    assert nothing_used()


async def test_a_session_opens_in_a_case_whose_folder_doesnt_answer(env, monkeypatch):  # noqa: F811
    """Opening a session looked in the case folder for transcripts of ids used before, on the event loop: a
    folder that didn't answer held the window up for as long, on a hard NFS mount for good."""
    import os

    engine, _, _ = env
    engine.new_case("open now", "open")
    folder = str(engine.case.dir)
    gate = threading.Event()
    stuck = lambda path, *a, **k: str(path).startswith(folder)  # noqa: E731
    monkeypatch.setattr(Path, "exists", _stuck_until(gate, Path.exists, lambda self, *a, **k: stuck(self)))
    monkeypatch.setattr(os, "listdir", _stuck_until(gate, os.listdir, lambda path=".", *a, **k: stuck(path)))
    answers = threading.Timer(ANSWERS_AFTER, gate.set)
    answers.start()
    try:
        started = time.monotonic()
        sid = engine.open_session("local")["id"]
        took = time.monotonic() - started
    finally:
        answers.cancel()
        gate.set()
    assert took < ANSWERS_AFTER - 1, f"opening the session waited {took:.1f} s for the folder"
    engine.close_session(sid)


async def test_a_requests_photos_are_named_in_its_log_without_waiting_on_a_folder_that_doesnt_answer(env, monkeypatch):  # noqa: F811
    """The request log names each photo by its file in the case, found by reading every photo of the case, on the
    event loop as the request was logged: a folder that didn't answer held the turn and the window up for good."""
    engine, _, _ = env
    engine.new_case("open now", "open")
    (engine.case.dir / "img-1.png").write_bytes(b"an earlier photo")
    folder = str(engine.case.dir)
    gate = threading.Event()
    monkeypatch.setattr(Path, "glob", _stuck_until(gate, Path.glob, lambda self, *a, **k: str(self).startswith(folder)))
    answers = threading.Timer(ANSWERS_AFTER, gate.set)
    answers.start()
    try:
        started = time.monotonic()
        name = engine._image_name("data:image/png;base64," + base64.b64encode(b"an earlier photo").decode())
        took = time.monotonic() - started
    finally:
        answers.cancel()
        gate.set()
    assert took < ANSWERS_AFTER - 1, f"logging the request waited {took:.1f} s for the folder"
    assert name == "image"                  # not known yet: named once the folder answers
    assert engine._image_name("data:image/png;base64," + base64.b64encode(b"an earlier photo").decode()) == "img-1.png"


async def test_an_images_description_is_kept_without_waiting_on_a_folder_that_doesnt_answer(stuck):
    """The vision helper's description of a photo was written into the case folder on the event loop."""
    from test_models import _png, _text_model_with_helper

    engine, fake, mp, gate = stuck
    _text_model_with_helper(engine)
    engine.save_settings({"vision_model": "Fake|anthropic/claude-opus-5.5"})
    fake.completions.append("Menu: 0) Logout  8) Shell.")
    mp.setattr(config_mod, "write_atomic", _stuck_until(gate, config_mod.write_atomic,
                                                         lambda path, *a, **k: Path(path).name == "image-descriptions.json"))
    ticks = 0

    async def tick():
        nonlocal ticks
        while True:
            await asyncio.sleep(0.01)
            ticks += 1
    ticker = asyncio.create_task(tick())
    answers = threading.Timer(ANSWERS_AFTER, gate.set)
    answers.start()
    try:
        started = time.monotonic()
        desc = await engine._describe_image("img-1.png", _png(), "")
        took = time.monotonic() - started
    finally:
        ticker.cancel()
        answers.cancel()
        gate.set()
    assert "8) Shell" in desc["text"] and engine._img_desc["img-1.png"] is desc     # described, and kept here
    assert took < ANSWERS_AFTER - 1 and ticks >= 10


async def _drafts_asked(engine, calls, gate):
    """Each (method, path, body) of `calls` asked in turn of the page's routes while the folder doesn't answer:
    [(status, json)], how long they took in all, how often the event loop ran meanwhile."""
    app = create_app("main", lambda emit: engine)
    app.state.engine = engine
    ticks, out = 0, []

    async def tick():
        nonlocal ticks
        while True:
            await asyncio.sleep(0.01)
            ticks += 1
    ticker = asyncio.create_task(tick())
    answers = threading.Timer(ANSWERS_AFTER, gate.set)
    answers.start()
    started = time.monotonic()
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            for method, path, body in calls:
                r = await c.request(method, path, json=body, headers={"x-token": "main"})
                out.append((r.status_code, r.json()))
    finally:
        took = time.monotonic() - started
        ticker.cancel()
        answers.cancel()
    return out, took, ticks


async def test_a_draft_not_read_in_time_leaves_the_chat_box_as_it_is(stuck):
    """The chat box's draft was read with no limit (asyncio.to_thread): a case folder that didn't answer held the
    page's switch of case for as long."""
    engine, _, mp, gate = stuck
    engine.new_case("open now", "open")
    engine.save_draft(engine.case.id, "half a message", [])
    mp.setattr(Path, "read_text", _stuck_until(gate, Path.read_text, lambda self, *a, **k: self.name == "draft.json"))
    try:
        out, took, ticks = await _drafts_asked(engine, [("GET", f"/api/draft?case_id={engine.case.id}", None)], gate)
    finally:
        gate.set()
    assert took < ANSWERS_AFTER - 1 and ticks >= 10, (took, ticks)
    assert out == [(200, {"text": "", "images": [], "unread": True})]       # nothing alarming: the box is left alone


async def test_a_draft_saved_while_the_folder_doesnt_answer_is_let_go_and_never_lands_over_a_newer_one(stuck):
    """A draft's save was waited for with no limit (asyncio.to_thread), and each waited on a thread of its own: the
    page waited for a folder that didn't answer, and a save that landed late could be an older one."""
    engine, _, mp, gate = stuck
    mp.setattr(type(engine), "DRAFT_SAVE_SECONDS", 0.3, raising=False)
    engine.new_case("open now", "open")
    cid = engine.case.id
    from datoolkit import case as case_mod

    mp.setattr(case_mod, "write_atomic", _stuck_until(gate, case_mod.write_atomic,
                                                       lambda path, *a, **k: Path(path).name == "draft.json"))
    saves = [("POST", "/api/draft", {"case_id": cid, "text": text, "images": []})
             for text in ("first words", "first words and more", "the whole message")]
    out, took, ticks = await _drafts_asked(engine, saves, gate)
    assert took < ANSWERS_AFTER - 1 and ticks >= 10, (took, ticks)
    assert all(status == 200 for status, _ in out)
    gate.set()                           # the folder answers: what was waiting is written, in order
    draft = engine.case.dir / "draft.json"
    for _ in range(200):
        if draft.exists() and "whole" in draft.read_text():
            break
        await asyncio.sleep(0.02)
    await asyncio.sleep(0.3)
    assert json.loads(draft.read_text())["text"] == "the whole message"
    assert (await engine.read_draft(cid))["text"] == "the whole message"
