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
import queue as queue_mod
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


def _child(project: dict, zones: list, hypotheses: list, output_path: str, q) -> None:
    """Child entry point (spawned — fresh interpreter, no inherited threads/GDAL state)."""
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
) -> Path:
    """Blocking: build the atlas in a child process, relaying progress events.

    Raises RuntimeError with a user-facing message on failure.
    """
    out = Path(output_path)
    _LOCK_PATH.touch(exist_ok=True)
    with open(_LOCK_PATH, "r+") as lock_fh:
        try:
            fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if on_progress:
                on_progress(2, "Waiting for another PDF export to finish…")
            fcntl.flock(lock_fh, fcntl.LOCK_EX)
        try:
            return _run_child(project, observation_zones, hypotheses, out, on_progress, timeout_s)
        finally:
            fcntl.flock(lock_fh, fcntl.LOCK_UN)


def _run_child(
    project: dict,
    zones: list,
    hypotheses: list,
    out: Path,
    on_progress: Callable[[int, str], None] | None,
    timeout_s: float,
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
            try:
                kind, pct, msg = q.get(timeout=1.0)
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
        if proc.is_alive():
            proc.join(timeout=5)
        if proc.is_alive():
            proc.kill()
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


__all__ = ["build_atlas_pdf_isolated", "EXPORT_TIMEOUT_S"]
