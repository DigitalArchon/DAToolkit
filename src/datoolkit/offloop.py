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
