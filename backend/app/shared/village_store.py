"""On-disk SQLite village lookup shared by every API worker.

Why: the national lookup (~842k villages) used to live in each uvicorn worker as
Python dicts — ~740 MB per worker, loaded at boot and never freed, although it
is only needed while picking a location for a new project. On a 2 GB host that
left no room for PDF exports.

Here the lookup is one SQLite file under ``packages_dir`` (persists across
deploys). Workers keep only a tiny per-connection page cache; the OS page cache
holds hot pages once for all processes and gives them back under memory
pressure (e.g. during a PDF export).
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import re
import sqlite3
import threading
import time
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 1
_JUNK_STATES = {"0", "0.0", "nan", "none"}
_NUMERIC_RE = re.compile(r"-?\d+(\.\d+)?")
# Upper bound for prefix ranges: sorts after every valid UTF-8 character.
_MAX_CHAR = "\U0010ffff"
_INSERT_BATCH = 5000


def state_text_and_key(raw: Any) -> tuple[str | None, str | None]:
    """Usable state label + lowercase key, or (None, None) for census-code junk."""
    if not raw:
        return None, None
    text = str(raw).strip()
    if not text or text.lower() in _JUNK_STATES or _NUMERIC_RE.fullmatch(text):
        return None, None
    return text, text.lower()


def iter_jsonl_records(path: Path) -> Iterator[dict]:
    """Stream lookup rows from the prebuilt JSONL (never holds the file in memory)."""
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            row = json.loads(line)
            name = str(row.get("name") or "").strip()
            vid = str(row.get("id") or "").strip()
            if not name or not vid:
                continue
            rec = {
                "id": vid,
                "name": name,
                "district": row.get("district") or None,
                "state": row.get("state") or None,
            }
            if row.get("lng") is not None and row.get("lat") is not None:
                rec["lng"] = float(row["lng"])
                rec["lat"] = float(row["lat"])
            yield rec


def build_village_db(records: Iterable[dict], db_path: Path, *, source: str = "") -> dict:
    """Write *records* to a fresh SQLite file at *db_path* (atomic replace).

    Streams rows in batches, so peak memory stays small regardless of row count.
    Returns summary stats (rows, coverage, state count).
    """
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = db_path.with_name(f"{db_path.name}.tmp-{os.getpid()}-{threading.get_ident()}")
    tmp.unlink(missing_ok=True)
    t0 = time.time()
    conn = sqlite3.connect(str(tmp))
    try:
        conn.execute("PRAGMA journal_mode=OFF")
        conn.execute("PRAGMA synchronous=OFF")
        conn.execute(
            """CREATE TABLE villages (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                name_l TEXT NOT NULL,
                district TEXT,
                state TEXT,
                state_t TEXT,
                state_k TEXT,
                district_k TEXT,
                lng REAL,
                lat REAL
            )"""
        )
        conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")

        states: set[str] = set()
        districts_by_state: dict[str, set[str]] = {}
        state_rows: dict[str, int] = {}
        state_with_c: dict[str, int] = {}
        rows = with_c = 0
        batch: list[tuple] = []

        def flush() -> None:
            if batch:
                conn.executemany(
                    "INSERT OR REPLACE INTO villages VALUES (?,?,?,?,?,?,?,?,?,?)", batch
                )
                batch.clear()

        for rec in records:
            name = str(rec["name"])
            district = rec.get("district") or None
            state_t, state_k = state_text_and_key(rec.get("state"))
            district_k = str(district).lower() if (district and state_k) else None
            lng = rec.get("lng")
            lat = rec.get("lat")
            has_c = lng is not None and lat is not None
            batch.append(
                (
                    str(rec["id"]),
                    name,
                    name.lower(),
                    district,
                    rec.get("state") or None,
                    state_t,
                    state_k,
                    district_k,
                    float(lng) if has_c else None,
                    float(lat) if has_c else None,
                )
            )
            rows += 1
            with_c += has_c
            if state_k:
                states.add(state_t)
                state_rows[state_k] = state_rows.get(state_k, 0) + 1
                state_with_c[state_k] = state_with_c.get(state_k, 0) + has_c
                if district:
                    districts_by_state.setdefault(state_k, set()).add(district)
            if len(batch) >= _INSERT_BATCH:
                flush()
        flush()

        conn.execute("CREATE INDEX ix_villages_name ON villages(name_l)")
        conn.execute("CREATE INDEX ix_villages_sd ON villages(state_k, district_k, name_l)")
        meta = {
            "schema_version": SCHEMA_VERSION,
            "source": source,
            "built_at": int(time.time()),
            "rows": rows,
            "coverage": (with_c / rows) if rows else 0.0,
            "states": sorted(states, key=str.lower),
            "districts_by_state": {
                s: sorted(ds, key=str.lower) for s, ds in districts_by_state.items()
            },
            "state_coverage": {
                s: (state_with_c[s] / n) if n else 0.0 for s, n in state_rows.items()
            },
        }
        conn.executemany(
            "INSERT INTO meta VALUES (?, ?)", [(k, json.dumps(v)) for k, v in meta.items()]
        )
        conn.commit()
    except BaseException:
        conn.close()
        tmp.unlink(missing_ok=True)
        raise
    conn.close()
    os.replace(tmp, db_path)
    logger.info(
        "Built village lookup DB %s (%s rows, %.0f%% centroids) in %.1fs",
        db_path.name,
        meta["rows"],
        100 * meta["coverage"],
        time.time() - t0,
    )
    return {k: meta[k] for k in ("rows", "coverage")} | {"states": len(meta["states"])}


def read_meta(db_path: Path) -> dict | None:
    """Meta of an existing DB, or None if missing / unreadable / old schema."""
    if not Path(db_path).is_file():
        return None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10)
        try:
            rows = conn.execute("SELECT key, value FROM meta").fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return None
    meta = {k: json.loads(v) for k, v in rows}
    if meta.get("schema_version") != SCHEMA_VERSION:
        return None
    return meta


class build_lock:
    """Cross-process lock so only one worker builds/replaces the DB at a time."""

    def __init__(self, db_path: Path):
        self._path = Path(db_path).with_name(Path(db_path).name + ".lock")
        self._fh = None

    def __enter__(self):
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = open(self._path, "a+")
        fcntl.flock(self._fh, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        fcntl.flock(self._fh, fcntl.LOCK_UN)
        self._fh.close()


def _row_dict(row: sqlite3.Row) -> dict:
    out = {
        "id": row["id"],
        "name": row["name"],
        "name_l": row["name_l"],
        "district": row["district"],
        "state": row["state"],
    }
    if row["lng"] is not None and row["lat"] is not None:
        out["lng"] = row["lng"]
        out["lat"] = row["lat"]
    return out


class VillageStore:
    """Read access (plus rare centroid updates) to one village lookup DB file."""

    def __init__(self, db_path: Path):
        self.path = Path(db_path)
        self._local = threading.local()
        self._meta: dict | None = None
        self._meta_stamp: tuple | None = None
        self._meta_lock = threading.Lock()
        self._write_lock = threading.Lock()

    # ── connections ────────────────────────────────────────────────────────
    def _stamp(self) -> tuple:
        st = os.stat(self.path)
        return (st.st_ino, st.st_mtime_ns)

    def _conn(self) -> sqlite3.Connection:
        """Per-thread connection; reopened if the file was replaced or updated."""
        stamp = self._stamp()
        conn = getattr(self._local, "conn", None)
        if conn is None or getattr(self._local, "stamp", None) != (stamp[0],):
            if conn is not None:
                conn.close()
            conn = sqlite3.connect(str(self.path), timeout=15, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            # Tiny private cache (1 MB); hot pages live in the shared OS page cache.
            conn.execute("PRAGMA cache_size=-1024")
            # No mmap: mapped pages count toward the process RSS / OOM score.
            conn.execute("PRAGMA mmap_size=0")
            self._local.conn = conn
            self._local.stamp = (stamp[0],)
        return conn

    @property
    def meta(self) -> dict:
        stamp = self._stamp()
        with self._meta_lock:
            if self._meta is None or self._meta_stamp != (stamp[0],):
                rows = self._conn().execute("SELECT key, value FROM meta").fetchall()
                self._meta = {r["key"]: json.loads(r["value"]) for r in rows}
                self._meta_stamp = (stamp[0],)
            return self._meta

    # ── queries ────────────────────────────────────────────────────────────
    def record_by_id(self, village_id: str) -> dict | None:
        row = self._conn().execute(
            "SELECT * FROM villages WHERE id = ?", (str(village_id).strip(),)
        ).fetchone()
        return _row_dict(row) if row else None

    def search(self, q_lower: str, limit: int) -> list[dict]:
        """Prefix matches first, then substring matches — same order as before."""
        conn = self._conn()
        cols = "id, name, district, state"
        starts = conn.execute(
            f"SELECT {cols} FROM villages WHERE name_l >= ? AND name_l < ? "
            "ORDER BY name_l LIMIT ?",
            (q_lower, q_lower + _MAX_CHAR, limit),
        ).fetchall()
        hits = [dict(r) for r in starts]
        if len(hits) >= limit:
            return hits
        first = q_lower[0]
        # Substring pool = names sharing the first letter (legacy behaviour);
        # the whole table only if no name starts with it.
        has_pool = conn.execute(
            "SELECT 1 FROM villages WHERE name_l >= ? AND name_l < ? LIMIT 1",
            (first, first + _MAX_CHAR),
        ).fetchone()
        if has_pool:
            sql = (
                f"SELECT {cols} FROM villages WHERE name_l >= ? AND name_l < ? "
                "AND instr(name_l, ?) > 1 ORDER BY name_l LIMIT ?"
            )
            params: tuple = (first, first + _MAX_CHAR, q_lower, limit - len(hits))
        else:
            sql = f"SELECT {cols} FROM villages WHERE instr(name_l, ?) > 1 ORDER BY name_l LIMIT ?"
            params = (q_lower, limit - len(hits))
        hits.extend(dict(r) for r in conn.execute(sql, params).fetchall())
        return hits

    def states(self) -> list[str]:
        return list(self.meta.get("states") or [])

    def districts(self, state_key: str) -> list[str]:
        return list((self.meta.get("districts_by_state") or {}).get(state_key, []))

    def has_bucket(self, state_key: str, district_key: str) -> bool:
        return any(str(d).lower() == district_key for d in self.districts(state_key))

    def bucket_rows(self, state_key: str, district_key: str) -> list[dict]:
        rows = self._conn().execute(
            "SELECT id, name, district, state_t AS state FROM villages "
            "WHERE state_k = ? AND district_k = ? ORDER BY name_l",
            (state_key, district_key),
        ).fetchall()
        return [dict(r) for r in rows]

    def state_coverage(self, state_key: str) -> float | None:
        cov = (self.meta.get("state_coverage") or {}).get(state_key)
        return None if cov is None else float(cov)

    # ── rare writes (centroid enrichment for low-coverage states) ──────────
    def update_centroids(self, updates: list[tuple[float, float, str]]) -> int:
        """Apply (lng, lat, id) updates in one short transaction."""
        if not updates:
            return 0
        with self._write_lock:
            conn = sqlite3.connect(str(self.path), timeout=30)
            try:
                conn.executemany("UPDATE villages SET lng = ?, lat = ? WHERE id = ?", updates)
                conn.commit()
            finally:
                conn.close()
        return len(updates)


__all__ = [
    "SCHEMA_VERSION",
    "VillageStore",
    "build_lock",
    "build_village_db",
    "iter_jsonl_records",
    "read_meta",
    "state_text_and_key",
]
