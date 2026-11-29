"""Work that can wait, kept off the event loop that serves the window, the terminals and the
phone: the keyring, files that may be on a share that has gone, programs that may not answer.

asyncio.to_thread would do it on the loop's default executor, whose workers Python joins as it
exits, without a limit (and asyncio.run's shutdown waits up to five minutes for them): one
stuck on a dead share or a keyring that never answers kept the process from ending after Quit.
Here the work runs on a daemon thread of its own, which ends with the process; whoever awaits
it can stop waiting (a deadline, a cancel), and what the thread brings back after that is
dropped, never used."""

from __future__ import annotations

import asyncio
import threading
import time
from collections import deque
from typing import Any, Callable


class TimedOut(Exception):
    """The work didn't finish in the time it was given; it was let go."""


async def on_own_thread(fn: Callable[..., Any], *args, seconds: float | None = None,
                        name: str = "datoolkit-work") -> Any:
    """fn(*args) on a daemon thread of its own, awaited without holding up the event loop: what it
    returns, or what it raised (an Exception; anything else ends the thread and is not waited
    for). With `seconds`, TimedOut once that much time has gone. Cancelled, or timed out, the
    thread is left to finish on its own and its result is dropped."""
    loop = asyncio.get_running_loop()
    done: asyncio.Future = loop.create_future()

    def settle(ok: bool, value) -> None:
        if done.done():
            return                       # the caller has gone on without it
        if ok:
            done.set_result(value)
        else:
            done.set_exception(value)

    def run() -> None:
        try:
            ok, value = True, fn(*args)
        except Exception as e:  # noqa: BLE001 - handed to the caller
            ok, value = False, e
        try:
            loop.call_soon_threadsafe(settle, ok, value)
        except RuntimeError:
            pass                         # the loop has closed: nobody to hand it to

    threading.Thread(target=run, name=name, daemon=True).start()
    if seconds is None:
        return await done
    try:
        return await asyncio.wait_for(done, seconds)
    except asyncio.TimeoutError:
        raise TimedOut(f"it didn't finish within {seconds:g} seconds") from None


class LatestWriter:
    """Writes of a file that is written again and again (a case's state.json after every change),
    done on a daemon thread of their own, one at a time; of those waiting, only the newest is
    done (each is the whole file as it is now). The caller waits a short while for its write, so
    on a disk that answers it is done when the call returns, as a write made in place is; past
    that, and without waiting at all while a write before it is still at it after that long (a
    folder on a share that has gone), it goes on, and the write is done when the folder answers."""

    def __init__(self, name: str = "datoolkit-writer"):
        self._name = name
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._next: tuple[Callable[[], None], threading.Event] | None = None
        self._since: float | None = None       # when the write under way began
        self._thread: threading.Thread | None = None

    def submit(self, write: Callable[[], None], wait: float) -> bool:
        """`write` (which says its own errors) on the writer's thread; whether it was done within
        `wait` seconds. A write still waiting its turn is dropped for this one."""
        done = threading.Event()
        with self._lock:
            stuck = self._since is not None and time.monotonic() - self._since > wait
            if self._next is not None:
                self._next[1].set()             # dropped for this newer one, which writes the same file
            self._next = (write, done)
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._run, name=self._name, daemon=True)
                self._thread.start()
            self._wake.set()
        return False if stuck else done.wait(wait)

    def idle(self, timeout: float) -> bool:
        """Wait up to `timeout` for the writes handed to it to be done; whether they are."""
        end = time.monotonic() + timeout
        while True:
            with self._lock:
                if self._next is None and self._since is None:
                    return True
            if time.monotonic() >= end:
                return False
            time.sleep(0.01)

    def _run(self) -> None:
        while True:
            self._wake.wait()
            with self._lock:
                self._wake.clear()
                job, self._next = self._next, None
                if job is None:
                    continue
                self._since = time.monotonic()
            try:
                job[0]()
            except Exception:  # noqa: BLE001 - a write says its own errors
                pass
            finally:
                with self._lock:
                    self._since = None
                job[1].set()


class InOrder:
    """Writes that must each be made, in the order they were handed over (a case's events.jsonl
    and requests.jsonl, appended to after every step; a terminal's transcript, after every bit of
    output), done on a daemon thread of their own, so that a folder on a share that has gone holds
    up that thread and nothing else. The caller waits a short while for its own write, so on a
    disk that answers it is done, and its error raised, when the call returns, as a write made in
    place is; past that, and without waiting at all while a write before it has been at it for
    longer than that (a folder that stopped answering), it goes on, and the write is made when the
    folder answers. Writes waiting meanwhile are kept, up to `max_pending` bytes of them; those
    past that are dropped (`dropped` counts them), so output that keeps coming doesn't fill the
    memory. The first error of a write nobody waited for any more is kept in `late_error`."""

    # a thread with nothing to write for this long ends
    IDLE_SECONDS = 30.0

    def __init__(self, name: str = "datoolkit-in-order", max_pending: int = 16 << 20):
        self._name = name
        self._max = max_pending
        self._lock = threading.Lock()
        self._jobs: deque = deque()
        self._wake = threading.Event()
        self._since: float | None = None       # when the write under way began
        self._pending = 0                       # bytes waiting their turn
        self._thread: threading.Thread | None = None
        self.dropped = 0
        self.late_error: Exception | None = None

    def do(self, write: Callable[[], None], wait: float, size: int = 0) -> bool:
        """`write` on the thread, after those handed over before it; whether it was done within
        `wait` seconds (what it raised is raised here then)."""
        done = threading.Event()
        said: dict = {"waiting": True}
        with self._lock:
            stuck = self._since is not None and time.monotonic() - self._since > wait
            if stuck and self._pending + size > self._max:
                self.dropped += 1
                return False
            self._jobs.append((write, done, said, size))
            self._pending += size
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._run, name=self._name, daemon=True)
                self._thread.start()
            self._wake.set()
        in_time = not stuck and done.wait(wait)
        with self._lock:
            if "error" in said:         # done, if only just
                in_time = True
            said["waiting"] = in_time
            error = said.get("error")
        if in_time and error is not None:
            raise error
        return in_time

    def stuck(self, seconds: float) -> bool:
        """Whether the write under way has been at it for longer than `seconds`."""
        with self._lock:
            return self._since is not None and time.monotonic() - self._since > seconds

    def idle(self, timeout: float) -> bool:
        """Wait up to `timeout` for the writes handed over to be done; whether they are."""
        end = time.monotonic() + timeout
        while True:
            with self._lock:
                if not self._jobs and self._since is None:
                    return True
            if time.monotonic() >= end:
                return False
            time.sleep(0.01)

    def _run(self) -> None:
        while True:
            woke = self._wake.wait(self.IDLE_SECONDS)
            with self._lock:
                if not self._jobs:
                    self._wake.clear()
                    if not woke:            # nothing for a while: the thread ends (do starts another)
                        self._thread = None
                        return
                    continue
                write, done, said, size = self._jobs.popleft()
                self._since = time.monotonic()
            error = None
            try:
                write()
            except Exception as e:  # noqa: BLE001 - handed to its caller, or kept
                error = e
            with self._lock:
                self._since = None
                self._pending -= size
                said["error"] = error
                if error is not None and not said["waiting"] and self.late_error is None:
                    self.late_error = error
            done.set()
