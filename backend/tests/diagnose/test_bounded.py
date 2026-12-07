import asyncio
import threading
import time

import pytest

from app.modules.diagnose.services.bounded import ClientGone, run_bounded


class _Req:
    def __init__(self, gone: bool):
        self._gone = gone

    async def is_disconnected(self) -> bool:
        return self._gone


def test_returns_result_and_releases_slot():
    async def main():
        sem = asyncio.Semaphore(1)
        assert await run_bounded(sem, lambda a, b: a + b, 2, 3) == 5
        await asyncio.sleep(0)  # let the done-callback run
        assert not sem.locked()

    asyncio.run(main())


def test_timeout_keeps_slot_until_thread_really_finishes():
    """The old wait_for(to_thread) pattern freed the slot on timeout while the thread
    kept running — abandoned work stacked up past the cap and froze beta."""
    release = threading.Event()

    def slow():
        release.wait(5)
        return "late"

    async def main():
        sem = asyncio.Semaphore(1)
        with pytest.raises(asyncio.TimeoutError):
            await run_bounded(sem, slow, timeout=0.05)
        # Thread still running → slot must still be taken.
        assert sem.locked()
        release.set()
        for _ in range(100):
            await asyncio.sleep(0.01)
            if not sem.locked():
                break
        assert not sem.locked()

    asyncio.run(main())


def test_client_gone_skips_work_and_frees_slot():
    ran = []

    async def main():
        sem = asyncio.Semaphore(1)
        with pytest.raises(ClientGone):
            await run_bounded(sem, lambda: ran.append(1), request=_Req(gone=True))
        assert not sem.locked()

    asyncio.run(main())
    assert ran == []


def test_cap_is_enforced_across_timeouts():
    """With cap 2, abandoning 4 slow jobs must never run more than 2 at once."""
    active = 0
    peak = 0
    lock = threading.Lock()

    def job():
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        time.sleep(0.15)
        with lock:
            active -= 1

    async def main():
        sem = asyncio.Semaphore(2)

        async def one():
            try:
                await run_bounded(sem, job, timeout=0.01)
            except asyncio.TimeoutError:
                pass

        await asyncio.gather(*(one() for _ in range(4)))
        while sem.locked() or active:
            await asyncio.sleep(0.02)

    asyncio.run(main())
    assert peak <= 2
