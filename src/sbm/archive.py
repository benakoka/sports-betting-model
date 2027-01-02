"""Move old order book rows out of SQLite into compressed Parquet files.

Why: in stream mode the logger writes ~50k `book_deltas` rows a minute during
games, and the 55 GB server disk would fill in days. Order book history can't
be fetched again later, so nothing is ever dropped: rows older than a "hot"
window are copied to zstd-compressed Parquet under `data/archive/`, the file is
read back and compared value-for-value with SQLite, and only then (and only if
pruning is switched on) are those rows deleted from SQLite.

SQLite reuses the freed pages, so after the first prune the database file
stops growing and disk use grows only by the compressed archive (roughly a
tenth of the raw size).

Layout: data/archive/<table>/<YYYY-MM-DD>/<table>-<first id>-<last id>.parquet,
dated in Pacific time by each row's ts_ms. Every file is listed in the
`archive_files` table (rows, id range, sha256, when pruned).

Reading it back: `pandas.read_parquet("data/archive/book_deltas")` or any
Parquet reader; columns are exactly the SQLite table's.
"""

from __future__ import annotations

import hashlib
import logging
import os
import sqlite3
import shutil
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

log = logging.getLogger(__name__)

PT = ZoneInfo("America/Los_Angeles")

# table -> (columns in order, arrow type names). Only append-only tables with an
# integer `id` rowid that grows with time.
TABLES: dict[str, list[tuple[str, str]]] = {
    "book_deltas": [("id", "int64"), ("venue", "string"), ("ticker", "string"), ("ts_ms", "int64"),
                    ("seq", "int64"), ("side", "string"), ("price", "float64"), ("delta", "float64")],
    "book_snapshots": [("id", "int64"), ("venue", "string"), ("ticker", "string"), ("ts_ms", "int64"),
                       ("source", "string"), ("seq", "int64"), ("best_yes_bid", "float64"),
                       ("best_yes_ask", "float64"), ("yes_bids_json", "string"), ("no_bids_json", "string")],
    "top_of_book": [("id", "int64"), ("venue", "string"), ("ticker", "string"), ("ts_ms", "int64"),
                    ("yes_bid", "float64"), ("yes_ask", "float64"), ("last_price", "float64"),
                    ("volume", "float64"), ("open_interest", "float64")],
}

# Deleting archived rows from SQLite is what actually frees space. On since
# Ben OK'd it 2026-12-04; rows are deleted only after their file verifies.
DEFAULT_PRUNE = True

DEFAULT_CHUNK_ROWS = {"book_deltas": 100_000, "book_snapshots": 10_000, "top_of_book": 100_000}

MANIFEST = """
CREATE TABLE IF NOT EXISTS archive_files (
    table_name TEXT NOT NULL,
    file TEXT NOT NULL,             -- relative to the archive dir
    min_id INTEGER NOT NULL,
    max_id INTEGER NOT NULL,
    rows INTEGER NOT NULL,
    min_ts_ms INTEGER,
    max_ts_ms INTEGER,
    bytes INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    created_ms INTEGER NOT NULL,
    pruned_ms INTEGER,              -- set once the rows are deleted from SQLite
    PRIMARY KEY (table_name, file)
);
CREATE INDEX IF NOT EXISTS idx_archive_files_range ON archive_files (table_name, max_id);
CREATE TABLE IF NOT EXISTS archive_runs (
    id INTEGER PRIMARY KEY,
    started_ms INTEGER NOT NULL,
    finished_ms INTEGER,
    prune INTEGER NOT NULL,
    files INTEGER NOT NULL DEFAULT 0,
    rows_archived INTEGER NOT NULL DEFAULT 0,
    rows_pruned INTEGER NOT NULL DEFAULT 0,
    error TEXT
);
"""


@dataclass(slots=True)
class ArchiveSettings:
    db_path: Path
    archive_dir: Path
    # Whole Pacific days kept in SQLite before today (0 = only today). Deltas
    # are only needed to rebuild a live book from the latest per-minute
    # snapshot, so last night's go at 4:15 AM; a game night writes 7+ GB of
    # them. Snapshots back the app's charts (up to 7 days); the ticker feed
    # backs `sbm news impact` (1-2 weeks).
    hot_days: dict[str, int]
    prune: bool = False
    # Rows read into memory at once, per table (the server has 2 GB shared
    # with the paper trader; snapshot rows carry whole ladders as JSON).
    chunk_rows: dict[str, int] | None = None
    delete_batch: int = 5_000  # small write transactions: the paper trader writes too
    compression_level: int = 9

    @classmethod
    def from_env(cls, db_path: Path) -> "ArchiveSettings":
        env = os.environ
        return cls(
            db_path=Path(db_path),
            archive_dir=Path(env.get("SBM_ARCHIVE_DIR") or Path(db_path).parent / "archive"),
            hot_days={
                "book_deltas": int(env.get("SBM_HOT_DAYS_DELTAS", 0)),
                "book_snapshots": int(env.get("SBM_HOT_DAYS_SNAPSHOTS", 7)),
                "top_of_book": int(env.get("SBM_HOT_DAYS_TOB", 14)),
            },
            prune=env.get("SBM_ARCHIVE_PRUNE", "1" if DEFAULT_PRUNE else "0").lower() in ("1", "true", "yes"),
        )


def now_ms() -> int:
    return int(time.time() * 1000)


def pt_midnight_ms(d: date) -> int:
    return int(datetime(d.year, d.month, d.day, tzinfo=PT).timestamp() * 1000)


def cutoff_ms(hot_days: int, now: int | None = None) -> int:
    """Start of the Pacific day `hot_days` before today: rows older than this go."""
    today = datetime.fromtimestamp((now or now_ms()) / 1000, PT).date()
    return pt_midnight_ms(today - timedelta(days=hot_days))


def connect(db_path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(db_path, timeout=30)
    con.execute("PRAGMA busy_timeout=30000")
    con.executescript(MANIFEST)
    return con


WAL_SOFT_LIMIT = 256 * 1024 * 1024   # above this, stop writing until the WAL resets
WAL_WAIT_MAX_S = 3 * 3600            # give up waiting (the run resumes next night)
WAL_HARD_LIMIT = 2 * 1024**3         # stop outright past this
MIN_FREE_BYTES = 3 * 1024**3         # stop exporting if the database's disk gets this low
MIN_FREE_PRUNE = 1 * 1024**3         # pruning frees pages, so it may go on lower (WAL limits still hold)


def _wal_bytes(con: sqlite3.Connection) -> int:
    path = con.execute("PRAGMA database_list").fetchone()[2]
    try:
        return os.path.getsize(f"{path}-wal") if path else 0
    except OSError:
        return 0


def _free_bytes(con: sqlite3.Connection) -> int | None:
    path = con.execute("PRAGMA database_list").fetchone()[2]
    return shutil.disk_usage(os.path.dirname(path)).free if path else None


class GuardStop(RuntimeError):
    """A safety limit was hit; the run stops cleanly and resumes next night."""


def guard(con: sqlite3.Connection, now_pt: datetime | None = None,
          min_free: int | None = None) -> None:
    """Limits that let the nightly run go unsupervised: stop before games, and
    stop if the WAL or the disk gets near trouble. Everything done so far is
    kept; the next run picks up where this one stopped."""
    wal = _wal_bytes(con)
    if wal > WAL_HARD_LIMIT:
        raise GuardStop(f"WAL at {wal / 1e9:.1f} GB, over the 2 GB limit")
    free = _free_bytes(con)
    if free is not None:
        if free < (MIN_FREE_BYTES if min_free is None else min_free):
            raise GuardStop(f"only {free / 1e9:.1f} GB free on the database disk")
    stop = os.environ.get("SBM_ARCHIVE_STOP_HOUR_PT")  # set in sbm-archive.service
    if stop and (now_pt or datetime.now(PT)).hour >= int(stop):
        raise GuardStop(f"past {stop}:00 Pacific; stopping before games")


def checkpoint(con: sqlite3.Connection, sleep=time.sleep, min_free: int | None = None) -> None:
    """Fold the WAL back into the database, and if it has grown past
    WAL_SOFT_LIMIT, wait (doing no writes) until a checkpoint can reset it.

    While the logger writes, a long read by another process (a model refresh
    reads for minutes) stops SQLite from resetting the WAL, and our deletes then
    pile up in it at ~0.4 GB/min (Dec 29 and 31). So we only add to the WAL
    while it stays small, and pause while something else holds it open."""
    waited = 0.0
    page = con.execute("PRAGMA page_size").fetchone()[0]
    while True:
        behind = _checkpoint_nowait(con) * page
        guard(con, min_free=min_free)
        if behind <= WAL_SOFT_LIMIT:
            return
        if waited >= WAL_WAIT_MAX_S:
            raise GuardStop("WAL stayed over its limit for 3 h")
        if waited == 0:
            log.info("WAL has %.0f MB not yet folded back; another reader holds it; pausing writes", behind / 1e6)
        sleep(15)
        waited += 15


def _checkpoint_nowait(con: sqlite3.Connection) -> int:
    """Checkpoint without ever blocking the logger; return the WAL frames still
    not folded into the database.

    TRUNCATE/RESTART take the writer lock and hold it while they wait for
    readers (up to busy_timeout), which froze the logger's writes on Jan 2. So:
    PASSIVE (never blocks), then TRUNCATE only with a zero busy timeout, which
    shrinks the file when no one is reading and otherwise gives up at once."""
    try:
        busy, frames, done = con.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
    except sqlite3.Error as e:
        log.debug("passive checkpoint failed: %s", e)
        return 1 << 30
    if frames <= 0:
        return 0
    if done >= frames:
        timeout = con.execute("PRAGMA busy_timeout").fetchone()[0]
        try:
            con.execute("PRAGMA busy_timeout=0")
            con.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        except sqlite3.Error:
            pass
        finally:
            con.execute(f"PRAGMA busy_timeout={int(timeout)}")
    return max(frames - done, 0)


def boundary_id(con: sqlite3.Connection, table: str, cutoff: int) -> int | None:
    """Smallest id whose row has ts_ms >= cutoff, by binary search on the
    rowid (ids grow with time; there's no index on ts_ms alone). Rows below it
    are old enough to archive. None if the table is empty."""
    lo, hi = con.execute(f"SELECT MIN(id), MAX(id) FROM {table}").fetchone()
    if lo is None:
        return None
    hi += 1  # sentinel: "every row is older"
    while lo < hi:
        mid = (lo + hi) // 2
        row = con.execute(f"SELECT ts_ms FROM {table} WHERE id >= ? ORDER BY id LIMIT 1", (mid,)).fetchone()
        if row is None or row[0] >= cutoff:
            hi = mid
        else:
            lo = mid + 1
    return lo


def resume_id(con: sqlite3.Connection, table: str) -> int:
    """First id that still needs archiving.

    Not simply "after the highest archived id": once every row has been
    pruned, SQLite hands out ids from 1 again (no AUTOINCREMENT), so new rows
    can sit below ids archived long ago. Only files whose rows are still in
    the table (archived, not yet pruned) mark ids as done; a file counts only
    if its last row is still there with the same timestamp, so a reused id
    never hides new rows."""
    first = con.execute(f"SELECT MIN(id) FROM {table}").fetchone()[0]
    if first is None:
        return 0
    for max_id, max_ts in con.execute(
            "SELECT max_id, max_ts_ms FROM archive_files WHERE table_name=? AND pruned_ms IS NULL"
            " ORDER BY max_id DESC", (table,)).fetchall():
        row = con.execute(f"SELECT ts_ms FROM {table} WHERE id=?", (max_id,)).fetchone()
        if row is not None and row[0] == max_ts:
            return max(max_id + 1, first)
    return first


def _arrow_table(rows: list[tuple], cols: list[tuple[str, str]]):
    import pyarrow as pa

    types = {"int64": pa.int64(), "float64": pa.float64(), "string": pa.string()}
    data = {name: [r[i] for r in rows] for i, (name, _) in enumerate(cols)}
    return pa.table({name: pa.array(data[name], type=types[t]) for name, t in cols})


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _fetch(con: sqlite3.Connection, table: str, cols, lo: int, hi: int) -> list[tuple]:
    names = ", ".join(c for c, _ in cols)
    return con.execute(f"SELECT {names} FROM {table} WHERE id >= ? AND id <= ? ORDER BY id", (lo, hi)).fetchall()


def verify_file(con: sqlite3.Connection, table: str, path: Path, min_id: int, max_id: int,
                sha256: str | None = None, partial: bool = False) -> int:
    """Read the Parquet file back and compare every value with SQLite's rows
    in [min_id, max_id]. Returns the number of SQLite rows checked; raises if
    anything differs. With `partial` (pruning), SQLite may hold only some of
    the file's rows, e.g. after a prune was cut off halfway: every row still
    in SQLite must then be in the file with the same values."""
    import pyarrow.parquet as pq

    if sha256 and _sha256(path) != sha256:
        raise ValueError(f"{path}: checksum changed since it was written")
    cols = TABLES[table]
    got = pq.read_table(path).select([c for c, _ in cols])
    ids = got.column("id").to_pylist()
    if not ids or min(ids) != min_id or max(ids) != max_id:
        raise ValueError(f"{path}: id range differs from the manifest")
    want = [r for r in _fetch(con, table, cols, min_id, max_id)]
    # A chunk can span Pacific days; this file holds only some ids of the range.
    keep = set(ids)
    want = [r for r in want if r[0] in keep]
    got_rows = list(zip(*(got.column(c).to_pylist() for c, _ in cols)))
    if partial:
        by_id = {r[0]: r for r in got_rows}
        for b in want:
            if by_id.get(b[0]) != tuple(b):
                raise ValueError(f"{path}: row {b[0]} differs from SQLite")
        return len(want)
    if len(want) != got.num_rows:
        raise ValueError(f"{path}: {got.num_rows} rows in file, {len(want)} in SQLite")
    for a, b in zip(got_rows, want):
        if a != tuple(b):
            raise ValueError(f"{path}: row {b[0]} differs from SQLite")
    return got.num_rows


def _day_of(ts_ms: int) -> str:
    return datetime.fromtimestamp(ts_ms / 1000, PT).date().isoformat()


def export_chunk(con: sqlite3.Connection, s: ArchiveSettings, table: str, lo: int, hi: int) -> list[dict]:
    """Write rows lo..hi to one Parquet file per Pacific day, verify each one
    against SQLite and record it in the manifest. Returns manifest rows."""
    import pyarrow.parquet as pq

    cols = TABLES[table]
    rows = _fetch(con, table, cols, lo, hi)
    if not rows:
        return []
    by_day: dict[str, list[tuple]] = {}
    for r in rows:
        by_day.setdefault(_day_of(r[3]), []).append(r)
    out = []
    for day, day_rows in sorted(by_day.items()):
        a, b = day_rows[0][0], day_rows[-1][0]
        rel = Path(table) / day / f"{table}-{a}-{b}.parquet"
        path = s.archive_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".parquet.tmp")
        pq.write_table(_arrow_table(day_rows, cols), tmp, compression="zstd",
                       compression_level=s.compression_level)
        with open(tmp, "rb") as f:
            os.fsync(f.fileno())
        os.replace(tmp, path)
        digest = _sha256(path)
        verify_file(con, table, path, a, b)
        rec = {"table_name": table, "file": str(rel), "min_id": a, "max_id": b, "rows": len(day_rows),
               "min_ts_ms": min(r[3] for r in day_rows), "max_ts_ms": max(r[3] for r in day_rows),
               "bytes": path.stat().st_size, "sha256": digest, "created_ms": now_ms()}
        out.append(rec)
    # One transaction for the whole chunk: a crash halfway leaves no manifest
    # rows for it, so the next run redoes the chunk instead of skipping ids.
    con.executemany(
        "INSERT OR REPLACE INTO archive_files (table_name, file, min_id, max_id, rows, min_ts_ms, max_ts_ms,"
        " bytes, sha256, created_ms) VALUES (:table_name, :file, :min_id, :max_id, :rows, :min_ts_ms,"
        " :max_ts_ms, :bytes, :sha256, :created_ms)", out)
    con.commit()
    return out


def prune_file(con: sqlite3.Connection, s: ArchiveSettings, rec: dict) -> int:
    """Re-verify an archived file against SQLite, then delete exactly the ids
    it holds, in small transactions so the logger's writes aren't held up."""
    import pyarrow.parquet as pq

    table = rec["table_name"]
    path = s.archive_dir / rec["file"]
    # partial: an earlier prune of this file may have been cut off halfway.
    n = verify_file(con, table, path, rec["min_id"], rec["max_id"], rec["sha256"], partial=True)
    ids = sorted(pq.read_table(path, columns=["id"]).column("id").to_pylist())
    deleted = 0
    for i in range(0, len(ids), s.delete_batch):
        batch = ids[i:i + s.delete_batch]
        con.execute(f"DELETE FROM {table} WHERE id >= ? AND id <= ? AND id IN"
                    f" (SELECT value FROM json_each(?))", (batch[0], batch[-1], _json_ids(batch)))
        deleted += con.execute("SELECT changes()").fetchone()[0]
        con.commit()
        if (i // s.delete_batch) % 4 == 3:  # every 20k rows: keeps each checkpoint short
            checkpoint(con, min_free=MIN_FREE_PRUNE)
        time.sleep(0.02)
    if deleted != n:
        log.warning("%s: expected to delete %d rows, deleted %d", rec["file"], n, deleted)
    con.execute("UPDATE archive_files SET pruned_ms=? WHERE table_name=? AND file=?",
                (now_ms(), table, rec["file"]))
    con.commit()
    return deleted


def _json_ids(ids: list[int]) -> str:
    return "[" + ",".join(str(i) for i in ids) + "]"


def run(s: ArchiveSettings, tables: list[str] | None = None, dry_run: bool = False,
        now: int | None = None) -> dict:
    """One archive pass. Safe to re-run: it continues after the last archived
    id, and prunes files archived on an earlier run once pruning is on."""
    con = connect(s.db_path)
    summary: dict = {"prune": s.prune, "dry_run": dry_run, "tables": {}}
    run_id = None
    if not dry_run:
        run_id = con.execute("INSERT INTO archive_runs (started_ms, prune) VALUES (?, ?)",
                             (now_ms(), int(s.prune))).lastrowid
        con.commit()
    try:
        for table in tables or list(TABLES):
            if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                continue
            cut = cutoff_ms(s.hot_days[table], now)
            bound = boundary_id(con, table, cut)
            start = resume_id(con, table)
            t = {"cutoff": datetime.fromtimestamp(cut / 1000, PT).isoformat(), "from_id": start,
                 "to_id": (bound - 1) if bound else None, "files": 0, "rows_archived": 0, "rows_pruned": 0}
            summary["tables"][table] = t
            if dry_run:
                if bound is not None and start < bound:
                    t["rows_to_archive"] = con.execute(
                        f"SELECT COUNT(*) FROM {table} WHERE id >= ? AND id < ?", (start, bound)).fetchone()[0]
                continue

            def save_counts() -> None:
                # After every chunk, so a run that is stopped still shows what it did.
                if run_id:
                    con.execute("UPDATE archive_runs SET files=files+?, rows_archived=rows_archived+?,"
                                " rows_pruned=rows_pruned+? WHERE id=?",
                                (t["files"] - saved[0], t["rows_archived"] - saved[1],
                                 t["rows_pruned"] - saved[2], run_id))
                    con.commit()
                saved[:] = [t["files"], t["rows_archived"], t["rows_pruned"]]

            def prune_pending() -> None:
                # Prune every verified file as soon as it exists, so a run that stops
                # early (10 AM, low disk) has still freed pages for tonight's writes.
                if not s.prune or dry_run:
                    return
                pending = con.execute(
                    "SELECT table_name, file, min_id, max_id, sha256 FROM archive_files"
                    " WHERE table_name=? AND pruned_ms IS NULL ORDER BY min_id", (table,)).fetchall()
                for tn, f, a, b, sha in pending:
                    t["rows_pruned"] += prune_file(con, s, {"table_name": tn, "file": f, "min_id": a,
                                                            "max_id": b, "sha256": sha})
                    checkpoint(con, min_free=MIN_FREE_PRUNE)
                    save_counts()

            saved = [0, 0, 0]
            prune_pending()  # files left from an earlier, stopped run
            if bound is not None and start < bound:
                step = (s.chunk_rows or {}).get(table) or DEFAULT_CHUNK_ROWS[table]
                lo = start
                while lo < bound:
                    free = _free_bytes(con)
                    # Pages freed by pruning are reused before the file grows, so count them.
                    reusable = con.execute("PRAGMA freelist_count").fetchone()[0] * \
                        con.execute("PRAGMA page_size").fetchone()[0]
                    if free is not None and (free + reusable < MIN_FREE_BYTES or free < MIN_FREE_PRUNE):
                        # Exporting adds WAL; with the disk this low, only prune.
                        log.warning("%s: %.1f GB free, skipping export, pruning only", table, free / 1e9)
                        summary["export_skipped"] = f"{free / 1e9:.1f} GB free"
                        break
                    hi = min(lo + step - 1, bound - 1)
                    recs = export_chunk(con, s, table, lo, hi)
                    t["files"] += len(recs)
                    t["rows_archived"] += sum(r["rows"] for r in recs)
                    log.info("%s: archived ids %d-%d (%d files)", table, lo, hi, len(recs))
                    lo = hi + 1
                    save_counts()
                    checkpoint(con, min_free=MIN_FREE_PRUNE)
                    prune_pending()
            save_counts()
        if s.prune and not dry_run:
            # Fold the WAL back into the main file and shrink it to zero, so the
            # deletes don't leave a multi-GB -wal behind. Passive if readers block it.
            try:
                summary["wal_checkpoint"] = _checkpoint_nowait(con)
            except sqlite3.Error as e:
                summary["wal_checkpoint"] = str(e)
        if run_id:
            con.execute("UPDATE archive_runs SET finished_ms=? WHERE id=?", (now_ms(), run_id))
            con.commit()
    except GuardStop as e:
        # A safety stop, not a failure: work so far is kept and the next run resumes.
        log.warning("archive stopped early: %s", e)
        summary["stopped"] = str(e)
        if run_id:
            con.execute("UPDATE archive_runs SET error=?, finished_ms=? WHERE id=?",
                        (f"stopped early: {e}"[:500], now_ms(), run_id))
            con.commit()
    except Exception as e:
        if run_id:
            con.execute("UPDATE archive_runs SET error=?, finished_ms=? WHERE id=?", (repr(e)[:500], now_ms(), run_id))
            con.commit()
        raise
    finally:
        con.close()
    return summary


def status(db_path: Path, archive_dir: Path | None = None) -> dict:
    """What's archived, what's still waiting to be pruned, last run. Read-only."""
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
    try:
        if not con.execute("SELECT 1 FROM sqlite_master WHERE name='archive_runs'").fetchone():
            return {"files": 0, "bytes": 0, "rows": 0, "rows_pruned": 0, "last_run": None, "cleanups_ms": []}
        files, size, rows = con.execute(
            "SELECT COUNT(*), COALESCE(SUM(bytes), 0), COALESCE(SUM(rows), 0) FROM archive_files").fetchone()
        pruned = con.execute("SELECT COALESCE(SUM(rows), 0) FROM archive_files WHERE pruned_ms IS NOT NULL").fetchone()[0]
        last = con.execute("SELECT started_ms, finished_ms, prune, files, rows_archived, rows_pruned, error"
                           " FROM archive_runs ORDER BY id DESC LIMIT 1").fetchone()
        cleanups = [r[0] for r in con.execute(
            "SELECT finished_ms FROM archive_runs WHERE prune=1 AND error IS NULL AND finished_ms IS NOT NULL"
            " ORDER BY id DESC LIMIT 10")]
        return {
            "files": files, "bytes": size, "rows": rows, "rows_pruned": pruned,
            "last_run": dict(zip(("started_ms", "finished_ms", "prune", "files", "rows_archived",
                                  "rows_pruned", "error"), last)) if last else None,
            "cleanups_ms": cleanups,  # newest first: finished pruning runs
        }
    finally:
        con.close()
