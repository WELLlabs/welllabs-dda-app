"""Run the atlas PDF build in a short-lived child process.

Why: the build peaks at several hundred MB (rasters, matplotlib images that
PdfPages holds until close). Inside a uvicorn worker that memory is never
returned to the OS, and on small hosts (beta: 2 GB, no swap) the kernel
OOM-killed the whole worker — dropping the SSE export ("Stream ended
unexpectedly") and every other in-flight request (nginx upstream errors).

In a child process, memory is fully released when the build ends, and an OOM
kill takes down only the export, which is reported as a clear error.
"""

from __future__ import annotations

import fcntl
import logging
import multiprocessing as mp
import os
import queue as queue_mod
import threading
import signal
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

# One atlas build per host at a time (across uvicorn workers).
_LOCK_PATH = Path(tempfile.gettempdir()) / "welllabs-atlas-export.lock"
# Hard cap so a wedged build cannot hold the lock forever.
EXPORT_TIMEOUT_S = 20 * 60
# Kill the child (clean error) before it can push a small host into swapless
# thrashing. Nal Sarovar peaks ~750 MB; beta has ~800 MB free beside 2 workers.
EXPORT_MAX_RSS_MB = int(os.environ.get("ATLAS_EXPORT_MAX_RSS_MB", "900"))
# Don't start a build that can't fit: wait (briefly) for this much MemAvailable.
EXPORT_MIN_AVAILABLE_MB = int(os.environ.get("ATLAS_EXPORT_MIN_AVAILABLE_MB", "700"))
_MEMORY_WAIT_S = 60.0


def _mem_available_mb() -> float | None:
    """Host MemAvailable in MB (Linux); None where unavailable."""
    try:
        with open("/proc/meminfo") as fh:
            for line in fh:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) / 1024.0
    except OSError:
        return None
    return None


class ExportCancelled(Exception):
    """The client went away; the child was stopped."""


def _child(project: dict, zones: list, hypotheses: list, output_path: str, q) -> None:
    """Child entry point (spawned — fresh interpreter, no inherited threads/GDAL state)."""
    # If the host still runs out of memory, the kernel should kill this export —
    # not an API worker or Postgres.
    try:
        with open("/proc/self/oom_score_adj", "w") as fh:
            fh.write("1000")
    except OSError:
        pass
    try:
        from app.modules.diagnose.services.diagnosis_atlas import build_atlas_pdf
        from app.modules.diagnose.services.package_progress import PackageProgress

        progress = PackageProgress(on_event=lambda pct, msg: q.put(("progress", pct, msg)))
        build_atlas_pdf(
            project=project,
            observation_zones=zones,
            hypotheses=hypotheses,
            output_path=output_path,
            progress=progress,
        )
        q.put(("done", None, None))
    except Exception as exc:  # reported to the parent; never raise out of the child
        log.exception("atlas build failed")
        q.put(("error", None, f"{type(exc).__name__}: {exc}"))


def build_atlas_pdf_isolated(
    *,
    project: dict,
    observation_zones: list[dict],
    hypotheses: list[dict],
    output_path: str | Path,
    on_progress: Callable[[int, str], None] | None = None,
    timeout_s: float = EXPORT_TIMEOUT_S,
    cancel: threading.Event | None = None,
) -> Path:
    """Blocking: build the atlas in a child process, relaying progress events.

    Set *cancel* (e.g. when the browser tab closes) to stop waiting / kill the child;
    raises ExportCancelled then. Raises RuntimeError with a user-facing message on failure.
    """
    out = Path(output_path)
    cancel = cancel or threading.Event()
    _LOCK_PATH.touch(exist_ok=True)
    with open(_LOCK_PATH, "r+") as lock_fh:
        told = False
        while True:
            try:
                fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if not told and on_progress:
                    on_progress(2, "Waiting for another PDF export to finish…")
                    told = True
                if cancel.wait(1.0):
                    raise ExportCancelled()
        try:
            _wait_for_memory(on_progress, cancel)
            return _run_child(
                project, observation_zones, hypotheses, out, on_progress, timeout_s, cancel
            )
        finally:
            fcntl.flock(lock_fh, fcntl.LOCK_UN)


def _wait_for_memory(
    on_progress: Callable[[int, str], None] | None, cancel: threading.Event
) -> None:
    """Hold off up to a minute while the host is short on memory (e.g. a tile
    burst), instead of starting a build the kernel will kill halfway through.
    Proceeds afterwards regardless — the RSS watchdog still guards the build."""
    import time

    deadline = time.monotonic() + _MEMORY_WAIT_S
    told = False
    while True:
        avail = _mem_available_mb()
        if avail is None or avail >= EXPORT_MIN_AVAILABLE_MB or time.monotonic() > deadline:
            return
        if not told and on_progress:
            on_progress(3, "Waiting for server memory to free up…")
            told = True
        if cancel.wait(2.0):
            raise ExportCancelled()


def _rss_mb(pid: int) -> float | None:
    """Resident memory of *pid* in MB (Linux /proc); None where unavailable."""
    try:
        with open(f"/proc/{pid}/status") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) / 1024.0
    except OSError:
        return None
    return None


def _run_child(
    project: dict,
    zones: list,
    hypotheses: list,
    out: Path,
    on_progress: Callable[[int, str], None] | None,
    timeout_s: float,
    cancel: threading.Event,
) -> Path:
    import time

    ctx = mp.get_context("spawn")
    q = ctx.Queue()
    proc = ctx.Process(
        target=_child,
        args=(project, zones, hypotheses, str(out), q),
        name="atlas-export",
        daemon=True,
    )
    proc.start()
    deadline = time.monotonic() + timeout_s
    result: tuple[str, Any, Any] | None = None
    try:
        while True:
            if cancel.is_set():
                log.info("atlas export cancelled by client; stopping child %s", proc.pid)
                raise ExportCancelled()
            rss = _rss_mb(proc.pid) if proc.pid else None
            if rss is not None and rss > EXPORT_MAX_RSS_MB:
                log.warning("atlas export child at %.0f MB > %d MB cap; stopping", rss, EXPORT_MAX_RSS_MB)
                raise RuntimeError(
                    "PDF export needed more memory than this server allows and was stopped "
                    "to keep the site up. Try again later, or ask an admin to raise the limit."
                )
            try:
                kind, pct, msg = q.get(timeout=0.5)
            except queue_mod.Empty:
                if not proc.is_alive():
                    # Drain anything flushed just before exit.
                    try:
                        kind, pct, msg = q.get(timeout=1.0)
                    except queue_mod.Empty:
                        break
                elif time.monotonic() > deadline:
                    raise RuntimeError(
                        f"PDF export timed out after {int(timeout_s // 60)} minutes"
                    )
                else:
                    continue
            if kind == "progress":
                if on_progress:
                    on_progress(int(pct), str(msg))
                continue
            result = (kind, pct, msg)
            break
    finally:
        if proc.is_alive() and result is not None and result[0] == "done":
            proc.join(timeout=5)  # finished normally — let it exit cleanly
        if proc.is_alive():
            proc.kill()  # cancelled / over memory cap / timed out / errored
            proc.join(timeout=5)
        q.close()

    if result and result[0] == "done":
        return out
    if result and result[0] == "error":
        raise RuntimeError(result[2])
    code = proc.exitcode
    if code is not None and code < 0 and -code == signal.SIGKILL:
        raise RuntimeError(
            "PDF export ran out of memory on the server. Try again in a minute; "
            "if it keeps failing, the watershed may be too large for this server."
        )
    raise RuntimeError(f"PDF export process exited unexpectedly (code {code})")


__all__ = ["build_atlas_pdf_isolated", "ExportCancelled", "EXPORT_TIMEOUT_S", "EXPORT_MAX_RSS_MB"]
