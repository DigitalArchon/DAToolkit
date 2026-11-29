"""Files the technician names, or chooses in the Save dialog, may be on a network share that has gone:
they are read and written by a Python of its own, let go of once it makes no progress for
disk.QUIET_SECONDS (disk.py). A FIFO nobody writes to stands in for a share that doesn't answer:
opening it waits, as a read of a dead share does."""

import asyncio
import os
import stat
import time

import pytest

from datoolkit import disk, tools_cache
from datoolkit.engine import UserError

from test_engine import env  # noqa: F401


@pytest.fixture
def quiet(monkeypatch):
    monkeypatch.setattr(disk, "QUIET_SECONDS", 0.5)


@pytest.fixture
def unanswering(tmp_path):
    fifo = tmp_path / "share" / "WizTree64.exe"
    fifo.parent.mkdir()
    os.mkfifo(fifo)
    return fifo


def test_a_file_is_written_whole_and_this_users_alone(tmp_path):
    path = tmp_path / "case-full-export.zip"
    disk.write_file(path, b"PK" + b"x" * (3 << 20))
    assert path.read_bytes() == b"PK" + b"x" * (3 << 20)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600 and [p.name for p in tmp_path.iterdir()] == [path.name]
    disk.write_file(path, b"again")
    assert path.read_bytes() == b"again"
    with pytest.raises(OSError, match="No such file or directory"):
        disk.write_file(tmp_path / "no such folder" / "x.zip", b"x")


def test_a_write_that_makes_no_progress_is_let_go(tmp_path, quiet, monkeypatch):
    """A Save dialog's folder on a share that had gone: the request, and Quit, waited for good."""
    monkeypatch.setattr(disk, "_WRITE", "import time\ntime.sleep(60)\n")        # takes nothing, says nothing
    started = time.monotonic()
    with pytest.raises(disk.Gone, match="didn't answer for 0.5 seconds"):
        disk.write_file(tmp_path / "x.zip", b"x" * (4 << 20))
    assert time.monotonic() - started < 5


def test_the_save_dialog_says_when_its_folder_doesnt_answer(tmp_path, quiet, monkeypatch):
    from datoolkit.app import Desktop

    class Window:
        def create_file_dialog(self, kind, directory="", save_filename=""):
            return (str(tmp_path / "chosen.zip"),)

    monkeypatch.setattr(disk, "_WRITE", "import time\ntime.sleep(60)\n")
    with pytest.raises(disk.Gone):
        Desktop(Window()).save_file("export.zip", b"PK-data")


def test_a_tool_is_copied_and_hashed_in_one_pass(tmp_path):
    src = tmp_path / "probe.sh"
    src.write_bytes(b"#!/bin/sh\necho hi\n")
    src.chmod(0o755)
    t = tools_cache.add(src, "probe", "linux", root=tmp_path / "tools")
    copy = tmp_path / "tools" / "probe.sh"
    assert copy.read_bytes() == src.read_bytes() and t.sha256 == tools_cache.sha256_of(src) and t.size == 18
    assert stat.S_IMODE(copy.stat().st_mode) == 0o755 and copy.stat().st_mtime_ns == src.stat().st_mtime_ns
    assert sorted(p.name for p in (tmp_path / "tools").iterdir()) == ["probe.sh", "tools.toml"]
    with pytest.raises(FileNotFoundError, match="is not a file"):
        tools_cache.add(tmp_path / "missing.exe", "m", "windows", root=tmp_path / "tools")
    with pytest.raises(FileNotFoundError, match="is not a file"):
        tools_cache.add(tmp_path, "dir", "windows", root=tmp_path / "tools")


def test_a_tool_on_a_share_that_doesnt_answer_is_let_go(tmp_path, quiet, unanswering):
    started = time.monotonic()
    with pytest.raises(disk.Gone, match="didn't answer for 0.5 seconds"):
        tools_cache.add(unanswering, "WizTree", "windows", root=tmp_path / "tools")
    assert time.monotonic() - started < 5
    assert [p.name for p in (tmp_path / "tools").iterdir()] == [], "nothing left of it in the cache"


async def test_adding_a_tool_never_holds_up_the_event_loop(env, tmp_path, quiet, unanswering, monkeypatch):  # noqa: F811
    """The path typed in Add tool was looked at, copied and hashed twice on the event loop."""
    engine, _, _ = env
    monkeypatch.setattr(tools_cache, "cache_dir", lambda: tmp_path / "tools")
    adding = asyncio.create_task(engine.add_tool(str(unanswering), "WizTree", "windows"))
    ticks = 0
    while not adding.done():
        await asyncio.sleep(0.05)
        ticks += 1
    assert ticks >= 5, "the loop went on meanwhile"
    with pytest.raises(UserError, match="didn't answer"):
        await adding


def test_the_tool_list_hashes_a_file_again_only_once_it_has_changed(tmp_path, monkeypatch):
    """Every list of the tools hashed every cached file again, on the event loop."""
    root = tmp_path / "tools"
    src = tmp_path / "big.bin"
    src.write_bytes(b"x" * 1000)
    tools_cache.add(src, "big", "linux", root=root)
    hashed = []
    real = tools_cache.sha256_of
    monkeypatch.setattr(tools_cache, "sha256_of", lambda path: hashed.append(path) or real(path))
    assert [t["status"] for t in tools_cache.verify(root)] == ["ok"]
    assert [t["status"] for t in tools_cache.verify(root)] == ["ok"] and hashed == []
    (root / "big.bin").write_bytes(b"tampered")
    assert tools_cache.verify(root)[0]["status"] == "HASH MISMATCH" and len(hashed) == 1
    (root / "big.bin").unlink()
    assert tools_cache.verify(root)[0]["status"] == "missing"


HANGING_STATVFS = "import os, time\nos.statvfs = lambda path: time.sleep(60)\n"


@pytest.mark.parametrize("which", ["write", "copy"])
def test_a_share_whose_client_still_answers_from_cache_is_asked_of_its_server(tmp_path, quiet, monkeypatch, which):
    """Right after a share has gone, its client answers a lookup, a stat and even a read of what it has cached, so a
    copy or a write could go a while on what is no longer there. statvfs always goes to the server, and waits while
    it is gone: here one that never answers, on a folder and a file that are there. (DA Privacy Kit's lab finding.)"""
    tool = tmp_path / "WizTree64.exe"
    tool.write_bytes(b"MZ" + b"x" * 1000)
    started = time.monotonic()
    if which == "write":
        monkeypatch.setattr(disk, "_WRITE", HANGING_STATVFS + disk._WRITE)
        with pytest.raises(disk.Gone):
            disk.write_file(tmp_path / "export.zip", b"PK-data")
        assert not (tmp_path / "export.zip").exists()
    else:
        monkeypatch.setattr(disk, "_COPY_IN", HANGING_STATVFS + disk._COPY_IN)
        (tmp_path / "tools").mkdir()
        with pytest.raises(disk.Gone):
            disk.copy_in(tool, tmp_path / "tools")
        assert list((tmp_path / "tools").iterdir()) == []
    assert time.monotonic() - started < 5
