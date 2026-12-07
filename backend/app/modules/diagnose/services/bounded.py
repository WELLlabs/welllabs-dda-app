"""Run blocking work in a thread under a concurrency cap that actually holds.

The old pattern::

    async with sem:
        await asyncio.wait_for(asyncio.to_thread(fn), timeout)

releases *sem* when the timeout fires (or the request is abandoned) while the
thread keeps running. Under load every timed-out / abandoned tile, clip or
analysis kept burning RAM and CPU while new work was admitted on top of it —
on beta (2 GB, no swap) that snowballed until the box froze.

``run_bounded`` keeps the slot until the thread really finishes, and skips the
work entirely if the client has already gone (tab closed, navigated away,
MapLibre cancelled the tile).
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any, TypeVar

from starlette.requests import Request

T = TypeVar("T")


class ClientGone(Exception):
    """The client disconnected before the work started — nothing to do."""


def _release_when_done(sem: asyncio.Semaphore):
    def _cb(task: asyncio.Future) -> None:
        sem.release()
        # Consume the result so an abandoned (timed-out) task never logs
        # "exception was never retrieved".
        if not task.cancelled():
            task.exception()

    return _cb


async def run_bounded(
    sem: asyncio.Semaphore,
    fn: Callable[..., T],
    *args: Any,
    timeout: float | None = None,
    request: Request | None = None,
) -> T:
    """Run ``fn(*args)`` in a thread while holding a *sem* slot until it ends.

    Raises ``ClientGone`` if *request* disconnected while waiting for a slot, and
    ``asyncio.TimeoutError`` if *timeout* elapses (the thread keeps its slot until
    it completes, so abandoned work can never exceed the cap).
    """
    await sem.acquire()
    try:
        if request is not None and await request.is_disconnected():
            raise ClientGone()
        task = asyncio.ensure_future(asyncio.to_thread(fn, *args))
    except BaseException:
        sem.release()
        raise
    task.add_done_callback(_release_when_done(sem))
    # shield: a timeout / request cancellation must not try to cancel the thread
    # future (impossible) — the done-callback owns the slot release.
    if timeout is None:
        return await asyncio.shield(task)
    return await asyncio.wait_for(asyncio.shield(task), timeout)


__all__ = ["ClientGone", "run_bounded"]
