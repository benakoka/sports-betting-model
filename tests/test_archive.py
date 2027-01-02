import time
import sqlite3
from datetime import datetime, timedelta

import pytest

pytest.importorskip("pyarrow")
import pyarrow.parquet as pq  # noqa: E402

from sbm import archive  # noqa: E402
from sbm.dashboard import data  # noqa: E402
from sbm.storage import Store  # noqa: E402

DAY = 86_400_000


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "market_data.sqlite3"
    Store(path).close()
    con = sqlite3.connect(path)
    now = archive.now_ms()
    # 5 days of deltas, snapshots and ticker rows, 200 per day, oldest first.
    for d in range(5, -1, -1):
        for i in range(200):
            ts = now - d * DAY + i * 1000
            con.execute("INSERT INTO book_deltas (venue, ticker, ts_ms, seq, side, price, delta)"
                        " VALUES ('kalshi', ?, ?, ?, 'yes', 0.45, ?)", (f"T{i % 7}", ts, i, i * 1.5))
            if i % 10 == 0:
                con.execute("INSERT INTO book_snapshots (venue, ticker, ts_ms, source, seq, best_yes_bid,"
                            " best_yes_ask, yes_bids_json, no_bids_json) VALUES ('kalshi', ?, ?, 'ws', ?, 0.4,"
                            " 0.5, '[[0.4, 10]]', '[[0.5, 3]]')", (f"T{i % 7}", ts, i))
                con.execute("INSERT INTO top_of_book (venue, ticker, ts_ms, yes_bid, yes_ask, last_price, volume,"
                            " open_interest) VALUES ('kalshi', ?, ?, 0.4, 0.5, NULL, 10, 5)", (f"T{i % 7}", ts))
    con.commit()
    con.close()
    return path


def settings(db, prune=False, hot=2):
    return archive.ArchiveSettings(db_path=db, archive_dir=db.parent / "archive",
                                   hot_days={t: hot for t in archive.TABLES}, prune=prune,
                                   chunk_rows={t: 150 for t in archive.TABLES})


def count(db, table, where="1"):
    con = sqlite3.connect(db)
    try:
        return con.execute(f"SELECT COUNT(*) FROM {table} WHERE {where}").fetchone()[0]
    finally:
        con.close()


def test_boundary_and_cutoff(db):
    s = settings(db)
    cut = archive.cutoff_ms(2)
    con = archive.connect(db)
    b = archive.boundary_id(con, "book_deltas", cut)
    assert con.execute("SELECT MAX(ts_ms) FROM book_deltas WHERE id < ?", (b,)).fetchone()[0] < cut
    assert con.execute("SELECT MIN(ts_ms) FROM book_deltas WHERE id >= ?", (b,)).fetchone()[0] >= cut
    con.close()
    assert datetime.fromtimestamp(cut / 1000, archive.PT).hour == 0
    assert s.archive_dir.name == "archive"


def test_archive_without_prune_keeps_rows(db):
    before = count(db, "book_deltas")
    old = count(db, "book_deltas", f"ts_ms < {archive.cutoff_ms(2)}")
    out = archive.run(settings(db))
    assert out["tables"]["book_deltas"]["rows_archived"] == old > 0
    assert count(db, "book_deltas") == before  # nothing deleted
    t = pq.read_table(db.parent / "archive" / "book_deltas")
    assert t.num_rows == old
    # Re-running archives nothing new.
    again = archive.run(settings(db))
    assert again["tables"]["book_deltas"]["rows_archived"] == 0
    st = archive.status(db)
    assert st["rows"] > 0 and st["rows_pruned"] == 0 and st["last_run"]["error"] is None


def test_prune_deletes_exactly_archived_rows(db):
    cut = archive.cutoff_ms(2)
    old = {t: count(db, t, f"ts_ms < {cut}") for t in archive.TABLES}
    keep = {t: count(db, t, f"ts_ms >= {cut}") for t in archive.TABLES}
    archive.run(settings(db))           # archive first (pruning off)
    out = archive.run(settings(db, prune=True))  # later Ben turns pruning on
    for t in archive.TABLES:
        assert out["tables"][t]["rows_pruned"] == old[t]
        assert count(db, t) == keep[t]
        assert pq.read_table(db.parent / "archive" / t).num_rows == old[t]
    # Values survive the round trip.
    snap = pq.read_table(db.parent / "archive" / "book_snapshots").to_pylist()[0]
    assert snap["yes_bids_json"] == "[[0.4, 10]]" and snap["best_yes_ask"] == 0.5
    st = archive.status(db)
    assert st["rows_pruned"] == st["rows"] == sum(old.values())


def test_tampered_file_is_not_pruned(db):
    archive.run(settings(db))
    con = sqlite3.connect(db)
    f = con.execute("SELECT file FROM archive_files WHERE table_name='book_deltas' ORDER BY min_id").fetchone()[0]
    con.close()
    path = db.parent / "archive" / f
    t = pq.read_table(path)
    pq.write_table(t.slice(1), path)  # a row went missing
    before = count(db, "book_deltas")
    with pytest.raises(ValueError):
        archive.run(settings(db, prune=True), tables=["book_deltas"])
    assert count(db, "book_deltas") == before
    st = archive.status(db)
    assert "checksum" in st["last_run"]["error"]


def test_dry_run_writes_nothing(db):
    out = archive.run(settings(db), dry_run=True)
    assert out["tables"]["book_deltas"]["rows_to_archive"] > 0
    assert not (db.parent / "archive").exists()


def test_files_dated_by_pacific_day(db):
    archive.run(settings(db))
    for p in (db.parent / "archive" / "book_deltas").rglob("*.parquet"):
        day = p.parent.name
        ts = pq.read_table(p).column("ts_ms").to_pylist()
        assert {datetime.fromtimestamp(x / 1000, archive.PT).date().isoformat() for x in ts} == {day}


def test_disk_estimate_uses_daily_average(tmp_path):
    db = tmp_path / "market_data.sqlite3"
    Store(db).close()
    g = data.GrowthTracker(db)
    now = data.now_ms()
    # One evening of games: +6 GB in 6 hours, nothing the rest of the day.
    g.sample_disk(now - 30 * 3_600_000, 10 * 2**30)
    g.sample_disk(now - 24 * 3_600_000, 16 * 2**30)
    g.sample_disk(now - 6 * 3_600_000, 16 * 2**30)
    g.sample_disk(now, 16 * 2**30)
    d = g.daily_growth()
    assert d["bytes_per_day"] == pytest.approx(6 * 2**30 / 30 * 24)
    # Saved across restarts.
    assert data.GrowthTracker(db).disk_samples == g.disk_samples
    # Too little history: no estimate rather than the peak rate.
    g2 = data.GrowthTracker(tmp_path / "x" / "db")
    g2.disk_samples = [[now - 3_600_000, 1], [now, 2**30]]
    assert g2.daily_growth() is None


def test_health_shows_archive(db):
    archive.run(settings(db))
    con = data.connect_ro(db)
    h = data.health(con, db, None)
    assert h["storage"]["archive"]["files"] > 0
    assert h["storage"]["days_until_full"] is None


def test_default_hot_windows(tmp_path, monkeypatch):
    for k in ("SBM_HOT_DAYS_DELTAS", "SBM_HOT_DAYS_SNAPSHOTS", "SBM_HOT_DAYS_TOB", "SBM_ARCHIVE_PRUNE"):
        monkeypatch.delenv(k, raising=False)
    s = archive.ArchiveSettings.from_env(tmp_path / "db")
    assert s.hot_days == {"book_deltas": 0, "book_snapshots": 7, "top_of_book": 14} and s.prune


def test_estimate_waits_for_two_cleanups(db):
    s = settings(db, prune=True)
    g = data.GrowthTracker(db)
    now = data.now_ms()
    # Raw growth looks scary (+6 GB in an evening), but no cleanup has run.
    g.sample_disk(now - 30 * 3_600_000, 10 * 2**30)
    g.sample_disk(now, 16 * 2**30)
    con = data.connect_ro(db)
    h = data.health(con, db, g)
    assert h["storage"]["daily_growth"]["basis"] == "before_cleanup"
    assert h["storage"]["days_until_full"] is None
    con.close()
    # Two cleanups a day apart; disk right after each: 20 GB then 20.5 GB.
    archive.run(s)
    archive.run(s)
    w = sqlite3.connect(db)
    ids = [r[0] for r in w.execute("SELECT id FROM archive_runs ORDER BY id")]
    w.execute("UPDATE archive_runs SET finished_ms=? WHERE id=?", (now - 25 * 3_600_000, ids[0]))
    w.execute("UPDATE archive_runs SET finished_ms=? WHERE id=?", (now - 3_600_000, ids[1]))
    w.commit()
    w.close()
    g.disk_samples = [[now - 25 * 3_600_000 + 60_000, 20 * 2**30], [now - 10 * 3_600_000, 27 * 2**30],
                      [now - 3_600_000 + 60_000, 20 * 2**30 + 2**29]]
    con = data.connect_ro(db)
    h = data.health(con, db, g)
    d = h["storage"]["daily_growth"]
    assert d["basis"] == "after_cleanup"
    assert d["bytes_per_day"] == pytest.approx(2**29 / (24 / 24))
    assert h["storage"]["days_until_full"] is not None
    assert h["storage"]["archive"]["cleanups_ms"]


def test_failed_cleanup_alerts(db):
    w = archive.connect(db)
    w.execute("INSERT INTO archive_runs (started_ms, finished_ms, prune, error) VALUES (?, ?, 1, 'boom')",
              (data.now_ms(), data.now_ms()))
    w.commit()
    w.close()
    con = data.connect_ro(db)
    assert any("cleanup failed" in a["text"] for a in data.health(con, db, None)["alerts"])


def test_archives_rows_after_ids_restart(db):
    # Night 1 archives and prunes everything old; then the table is emptied
    # (e.g. a long stream outage) and SQLite starts ids at 1 again.
    archive.run(settings(db, prune=True, hot=0))
    con = sqlite3.connect(db)
    con.execute("DELETE FROM book_deltas")
    old_max = con.execute("SELECT MAX(max_id) FROM archive_files WHERE table_name='book_deltas'").fetchone()[0]
    now = archive.now_ms()
    for i in range(50):
        con.execute("INSERT INTO book_deltas (venue, ticker, ts_ms, seq, side, price, delta)"
                    " VALUES ('kalshi', 'T1', ?, ?, 'yes', 0.5, 1)", (now - 2 * DAY + i * 1000, i))
    con.commit()
    assert con.execute("SELECT MAX(id) FROM book_deltas").fetchone()[0] < old_max
    con.close()
    out = archive.run(settings(db, prune=True, hot=0))
    assert out["tables"]["book_deltas"]["rows_archived"] == 50
    assert out["tables"]["book_deltas"]["rows_pruned"] == 50
    assert count(db, "book_deltas") == 0


def test_unpruned_files_still_mark_progress(db):
    first = archive.run(settings(db))  # pruning off: rows stay, files stay unpruned
    again = archive.run(settings(db))
    for t in archive.TABLES:
        assert first["tables"][t]["rows_archived"] > 0
        assert again["tables"][t]["rows_archived"] == 0


def test_prune_resumes_after_cut_off_prune(db):
    archive.run(settings(db))
    con = sqlite3.connect(db)
    f, a, b = con.execute("SELECT file, min_id, max_id FROM archive_files WHERE table_name='top_of_book'"
                          " ORDER BY min_id").fetchone()
    # An earlier prune was killed halfway through this file.
    con.execute("DELETE FROM top_of_book WHERE id >= ? AND id < ?", (a, a + (b - a) // 2))
    con.commit()
    left = con.execute("SELECT COUNT(*) FROM top_of_book WHERE id BETWEEN ? AND ?", (a, b)).fetchone()[0]
    con.execute("UPDATE top_of_book SET yes_bid=0.99 WHERE id=?", (b,))  # and one row doesn't match
    con.commit()
    with pytest.raises(ValueError):
        archive.run(settings(db, prune=True), tables=["top_of_book"])
    con.execute("UPDATE top_of_book SET yes_bid=0.4 WHERE id=?", (b,))
    con.commit()
    con.close()
    out = archive.run(settings(db, prune=True), tables=["top_of_book"])
    assert out["tables"]["top_of_book"]["rows_pruned"] >= left
    assert count(db, "top_of_book", f"id BETWEEN {a} AND {b}") == 0


def test_checkpoint_waits_while_wal_is_held_open(db, monkeypatch):
    con = sqlite3.connect(db)
    behind = iter([10**6, 0])              # frames not yet folded back: big, then none
    monkeypatch.setattr(archive, "_checkpoint_nowait", lambda c: next(behind))
    slept = []
    archive.checkpoint(con, sleep=slept.append)
    assert slept == [15]                   # paused once, then the WAL was folded back
    monkeypatch.setattr(archive, "WAL_WAIT_MAX_S", 30)
    monkeypatch.setattr(archive, "_checkpoint_nowait", lambda c: 10**6)
    with pytest.raises(RuntimeError):
        archive.checkpoint(con, sleep=lambda s: None)


def test_checkpoint_never_blocks_writers(db):
    # A reader holds an old snapshot; our checkpoint must return at once and
    # leave another connection free to write (Jan 2: TRUNCATE froze the logger).
    w = sqlite3.connect(db, timeout=0)
    w.execute("PRAGMA journal_mode=WAL")
    w.execute("CREATE TABLE IF NOT EXISTS t (x)")
    w.execute("INSERT INTO t VALUES (1)")
    w.commit()
    r = sqlite3.connect(db)
    r.execute("BEGIN")
    r.execute("SELECT COUNT(*) FROM t").fetchone()
    w.execute("INSERT INTO t VALUES (2)")
    w.commit()
    c = archive.connect(db)
    t0 = time.monotonic()
    archive._checkpoint_nowait(c)
    assert time.monotonic() - t0 < 1
    assert c.execute("PRAGMA busy_timeout").fetchone()[0] == 30000
    w.execute("INSERT INTO t VALUES (3)")   # writer not blocked
    w.commit()
    r.rollback()


def test_guard_stops_run_cleanly(db, monkeypatch):
    from datetime import datetime
    con = sqlite3.connect(db)
    monkeypatch.setenv("SBM_ARCHIVE_STOP_HOUR_PT", "12")
    archive.guard(con, now_pt=datetime(2027, 1, 1, 5, tzinfo=archive.PT))
    with pytest.raises(archive.GuardStop):
        archive.guard(con, now_pt=datetime(2027, 1, 1, 12, tzinfo=archive.PT))
    monkeypatch.delenv("SBM_ARCHIVE_STOP_HOUR_PT")
    monkeypatch.setattr(archive, "_wal_bytes", lambda c: 3 * 1024**3)
    with pytest.raises(archive.GuardStop):
        archive.guard(con)


def test_run_records_safety_stop_and_resumes(db, monkeypatch):
    monkeypatch.setenv("SBM_ARCHIVE_STOP_HOUR_PT", "0")   # always "past the stop hour"
    out = archive.run(settings(db))
    assert "stopped" in out
    con = sqlite3.connect(db)
    err, fin = con.execute("SELECT error, finished_ms FROM archive_runs ORDER BY id DESC").fetchone()
    assert err.startswith("stopped early") and fin
    monkeypatch.delenv("SBM_ARCHIVE_STOP_HOUR_PT")
    assert "stopped" not in archive.run(settings(db))


def test_stopped_run_still_prunes_what_it_archived(db, monkeypatch):
    # Prune each verified chunk right away, so a run stopped mid-table frees pages.
    s = settings(db, prune=True)
    s.chunk_rows = {t: 1 for t in archive.TABLES}
    calls = {"n": 0}
    real = archive.export_chunk

    def export_then_stop(*a, **k):
        calls["n"] += 1
        if calls["n"] > 1:
            raise archive.GuardStop("test stop")
        return real(*a, **k)

    monkeypatch.setattr(archive, "export_chunk", export_then_stop)
    out = archive.run(s)
    assert "stopped" in out
    con = sqlite3.connect(db)
    files, archived, pruned = con.execute(
        "SELECT files, rows_archived, rows_pruned FROM archive_runs ORDER BY id DESC").fetchone()
    assert files >= 1 and archived >= 1 and pruned == archived


def test_low_disk_prunes_pending_but_skips_export(db, monkeypatch):
    archive.run(settings(db))                       # archive, no prune
    monkeypatch.setattr(archive, "_free_bytes", lambda c: 2 * 1024**3)  # under 3 GB, over 1 GB
    out = archive.run(settings(db, prune=True))
    assert "stopped" not in out
    assert sum(t["rows_pruned"] for t in out["tables"].values()) > 0


def test_export_resumes_when_freed_pages_make_room(db, monkeypatch):
    # After pruning, disk free stays low (the file never shrinks) but freed pages
    # inside it are reusable, so the next run must export again, not stall.
    monkeypatch.setattr(archive, "_free_bytes", lambda c: 2 * 1024**3)
    monkeypatch.setattr(archive, "MIN_FREE_BYTES", 2 * 1024**3 + 1)   # just short on disk alone
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE IF NOT EXISTS pad (x BLOB)")
    con.executemany("INSERT INTO pad VALUES (zeroblob(4096))", [()] * 50)
    con.commit()
    con.execute("DELETE FROM pad")
    con.commit()
    assert con.execute("PRAGMA freelist_count").fetchone()[0] > 0
    out = archive.run(settings(db, prune=True))
    assert "export_skipped" not in out
    assert sum(t["files"] for t in out["tables"].values()) > 0
    out2 = archive.run(settings(db, prune=True))   # a second run in a row is fine too
    assert "stopped" not in out2
