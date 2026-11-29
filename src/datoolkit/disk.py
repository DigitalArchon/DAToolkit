"""Files read or written where they may be on a network share that has gone: a file the
technician names (a tool to add to the cache), one saved through the Save dialog.

A read or a write that waits on a share whose server has gone (SMB, NFS, or FUSE: gvfs, sshfs,
rclone) waits until it answers, and a thread in such a wait can't be ended: it kept the request
waiting for good, and Quit with it. So the work is done by a Python of its own, which is killed
when it hasn't made progress for QUIET_SECONDS: a share that is there answers in a fraction of a
second, and one that hasn't answered in ten is taken for gone. Progress, not the whole time, is
what is held to that: a large file on a slow share still goes through. (After DA Media Browser's
core/disk.py, Nov 2026.)"""

from __future__ import annotations

import json
import os
import select
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from . import procs

# How long a share is given to answer before it is taken for gone.
QUIET_SECONDS = 10.0


class Gone(OSError):
    """The file's share didn't answer in QUIET_SECONDS; what was under way was let go of. `pid`: the
    Python that was doing it, killed."""

    pid = 0


# _ASK_THE_SERVER: each child first asks statvfs of the folder or file it works on. Right after a share has
# gone, its client answers a lookup, a stat and even a read of what it has cached (an NFS or SMB client does,
# for seconds to minutes), so a write or a copy could go a while on what is no longer there; statvfs always
# goes to the server, and waits while it is gone, so the watchdog lets go of the child at once (a finding of
# DA Privacy Kit's lab checks, Nov 2026). On a local disk it answers at once.

# Writes stdin to `path`, whole or not at all (as config.write_atomic: a temporary file of its own
# beside it, flushed, renamed over, the folder flushed), flushing every few megabytes so the last
# flush is short. Says {"ok": true} or {"error": "..."} as its last line.
_WRITE = r"""
import json, os, sys
path, mode = sys.argv[1], int(sys.argv[2], 8)
folder = os.path.dirname(path) or "."
tmp = os.path.join(folder, "." + os.path.basename(path) + "." + str(os.getpid()) + ".tmp")
fd = -1
try:
    os.statvfs(folder)          # asked of the server itself: see _ASK_THE_SERVER
except OSError:
    pass                        # said by the open below, as it is
try:
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    if mode != 0o600:
        os.fchmod(fd, mode)
    done, flushed = 0, 0
    while True:
        chunk = sys.stdin.buffer.read1(1 << 20)
        if not chunk:
            break
        view = memoryview(chunk)
        while view:
            view = view[os.write(fd, view):]
        done += len(chunk)
        if done - flushed >= 8 << 20:
            os.fsync(fd)
            flushed = done
    os.fsync(fd)
    os.close(fd)
    fd = -1
    os.replace(tmp, path)
    try:
        dfd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError:
        pass
    print(json.dumps({"ok": True}), flush=True)
except OSError as e:
    if fd >= 0:
        os.close(fd)
    try:
        os.unlink(tmp)
    except OSError:
        pass
    print(json.dumps({"error": (e.strerror or str(e)) + (": " + e.filename if e.filename else "")}), flush=True)
    sys.exit(1)
"""

# Copies the regular file `source` into `folder` as a temporary file of its own (its mode and times
# kept, as shutil.copy2 kept them), with its sha256, saying how far it has got as it goes. Its last
# line: {"tmp": ..., "size": ..., "sha256": ...}, or {"error": ..., "missing": bool}.
_COPY_IN = r"""
import hashlib, json, os, stat, sys
source, folder, name = sys.argv[1:4]
tmp = os.path.join(folder, "." + name + "." + str(os.getpid()) + ".tmp")
src = out = -1
try:
    os.statvfs(source)          # asked of the server itself: see _ASK_THE_SERVER
except OSError:
    pass                        # said by the open below, as it is
try:
    try:
        src = os.open(source, os.O_RDONLY | os.O_CLOEXEC)
    except FileNotFoundError:
        print(json.dumps({"error": source + " is not a file", "missing": True}), flush=True)
        sys.exit(1)
    st = os.fstat(src)
    if not stat.S_ISREG(st.st_mode):
        print(json.dumps({"error": source + " is not a file", "missing": True}), flush=True)
        sys.exit(1)
    out = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    digest, size = hashlib.sha256(), 0
    while True:
        chunk = os.read(src, 1 << 20)
        if not chunk:
            break
        digest.update(chunk)
        view = memoryview(chunk)
        while view:
            view = view[os.write(out, view):]
        size += len(chunk)
        print(size, flush=True)
    os.fchmod(out, stat.S_IMODE(st.st_mode) & 0o777)
    os.fsync(out)
    os.close(out)
    out = -1
    os.utime(tmp, ns=(st.st_atime_ns, st.st_mtime_ns))
    print(json.dumps({"tmp": tmp, "size": size, "sha256": digest.hexdigest()}), flush=True)
except OSError as e:
    for fd in (src, out):
        if fd >= 0:
            os.close(fd)
    try:
        os.unlink(tmp)
    except OSError:
        pass
    print(json.dumps({"error": (e.strerror or str(e)) + (": " + e.filename if e.filename else "")}), flush=True)
    sys.exit(1)
"""


def _child(script: str, args: list[str], feed: bytes | None = None, quiet: float | None = None,
           what: str = "the file") -> tuple[dict, int]:
    """`script` in a Python of its own, fed `feed` on its stdin: (its last line as JSON, its pid).
    Gone when it makes no progress (takes nothing of `feed`, says nothing) for `quiet` seconds:
    it is killed, and not waited for after (procs.end)."""
    quiet = QUIET_SECONDS if quiet is None else quiet
    proc = subprocess.Popen([sys.executable, "-I", "-S", "-X", "utf8", "-c", script, *args],
                            stdin=subprocess.PIPE if feed is not None else subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env={})
    out = proc.stdout.fileno()
    os.set_blocking(out, False)
    to_send = memoryview(feed) if feed is not None else None
    if proc.stdin is not None:
        os.set_blocking(proc.stdin.fileno(), False)
    said = bytearray()
    gone = Gone(f"{what} didn't answer for {quiet:g} seconds: is it on a network share that has gone?")
    gone.pid = proc.pid
    try:
        while True:
            poll = select.poll()        # not select.select: no limit on the descriptor's number
            poll.register(out, select.POLLIN)
            if proc.stdin is not None:
                poll.register(proc.stdin.fileno(), select.POLLOUT)
            events = dict(poll.poll(quiet * 1000))
            if not events:
                raise gone
            ready_out = out in events
            ready_in = proc.stdin is not None and proc.stdin.fileno() in events
            if ready_in:
                try:
                    sent = os.write(proc.stdin.fileno(), to_send[:1 << 16])
                except BrokenPipeError:
                    sent, to_send = 0, to_send[:0]      # it stopped reading: it says why below
                to_send = to_send[sent:]
                if not to_send:
                    proc.stdin.close()
                    proc.stdin = None
            if ready_out:
                chunk = os.read(out, 1 << 16)
                if not chunk:
                    break
                said += chunk
                if len(said) > 1 << 20:
                    del said[:-(1 << 16)]               # progress lines: only the last are of use
        try:
            proc.wait(quiet)
        except subprocess.TimeoutExpired:
            raise gone from None
    except BaseException:
        procs.end(proc)
        raise
    finally:
        for stream in (proc.stdin, proc.stdout):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
    lines = [line for line in bytes(said).decode("utf-8", "replace").splitlines() if line.strip()]
    try:
        last = json.loads(lines[-1]) if lines else {}
    except ValueError:
        last = {}
    if not isinstance(last, dict):
        last = {}
    return last, proc.pid


def write_file(path: Path, data: bytes, mode: int = 0o600, quiet: float | None = None) -> None:
    """`data` as the file `path`, whole or not at all (as config.write_atomic), written by a Python
    of its own: Gone when the folder stops answering for QUIET_SECONDS, OSError when it can't be
    written."""
    path = Path(path)
    found, _ = _child(_WRITE, [str(path), f"{mode:o}"], feed=bytes(data), quiet=quiet, what=f"The folder of {path.name}")
    if not found.get("ok"):
        raise OSError(found.get("error") or f"{path.name} couldn't be written")


@dataclass
class Copied:
    tmp: Path           # the copy, a temporary file in the folder it was copied into
    size: int
    sha256: str


def copy_in(source: Path, folder: Path, quiet: float | None = None) -> Copied:
    """The regular file `source` copied into `folder` (a temporary file of its own there, to be renamed
    or removed by the caller), with its size and sha256, by a Python of its own: FileNotFoundError
    when it isn't a file, Gone when its share stops answering for QUIET_SECONDS, OSError when it
    can't be read or copied."""
    source, folder = Path(source), Path(folder)
    try:
        found, pid = _child(_COPY_IN, [str(source), str(folder), source.name], quiet=quiet, what=str(source))
    except Gone as e:
        (folder / f".{source.name}.{e.pid}.tmp").unlink(missing_ok=True)     # what it had copied
        raise
    if "sha256" in found:
        return Copied(Path(found["tmp"]), int(found["size"]), str(found["sha256"]))
    # what the child left, if it was killed before it could take it away
    (folder / f".{source.name}.{pid}.tmp").unlink(missing_ok=True)
    if found.get("missing"):
        raise FileNotFoundError(found.get("error") or f"{source} is not a file")
    raise OSError(found.get("error") or f"{source} couldn't be copied")
