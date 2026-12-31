"""SQLite storage.

One file in WAL mode, so a future API or dashboard can read it while the
logger writes. Every table carries `venue` so a second venue slots in without
schema changes. Timestamps are Unix milliseconds (UTC) for easy range queries.

Tables
  markets          one row per market, upserted on each discovery pass
  book_snapshots   full order book (all levels) at a point in time
  book_deltas      every incremental book change (streaming mode only)
  trades           every public trade, de-duplicated by trade_id
  top_of_book      venue ticker updates: best bid/ask, last price, volume
  lifecycle        market opened / closed / settled events
  collector_status heartbeat and counters, for a health panel on the dashboard
"""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Iterable, Iterator

from .models import BookDelta, BookSnapshot, LifecycleEvent, Market, TopOfBook, Trade

SCHEMA = """
CREATE TABLE IF NOT EXISTS markets (
    venue TEXT NOT NULL,
    ticker TEXT NOT NULL,
    sport TEXT NOT NULL,
    series_ticker TEXT NOT NULL,
    event_ticker TEXT NOT NULL,
    market_kind TEXT NOT NULL,
    title TEXT,
    yes_sub_title TEXT,
    no_sub_title TEXT,
    strike REAL,
    status TEXT,
    result TEXT,
    open_time_ms INTEGER,
    close_time_ms INTEGER,
    occurrence_time_ms INTEGER,
    expected_expiration_time_ms INTEGER,
    raw_json TEXT,
    first_seen_ms INTEGER NOT NULL,
    updated_ms INTEGER NOT NULL,
    PRIMARY KEY (venue, ticker)
);
CREATE INDEX IF NOT EXISTS idx_markets_event ON markets (venue, event_ticker);
CREATE INDEX IF NOT EXISTS idx_markets_sport_time ON markets (sport, occurrence_time_ms);

CREATE TABLE IF NOT EXISTS book_snapshots (
    id INTEGER PRIMARY KEY,
    venue TEXT NOT NULL,
    ticker TEXT NOT NULL,
    ts_ms INTEGER NOT NULL,
    source TEXT NOT NULL,          -- rest | ws_snapshot | ws_book
    seq INTEGER,
    best_yes_bid REAL,
    best_yes_ask REAL,
    yes_bids_json TEXT NOT NULL,   -- [[price, size], ...] best first
    no_bids_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_snap_ticker_ts ON book_snapshots (venue, ticker, ts_ms);

CREATE TABLE IF NOT EXISTS book_deltas (
    id INTEGER PRIMARY KEY,
    venue TEXT NOT NULL,
    ticker TEXT NOT NULL,
    ts_ms INTEGER NOT NULL,
    seq INTEGER,
    side TEXT NOT NULL,            -- yes | no (which bid ladder changed)
    price REAL NOT NULL,
    delta REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_delta_ticker_ts ON book_deltas (venue, ticker, ts_ms);

CREATE TABLE IF NOT EXISTS trades (
    venue TEXT NOT NULL,
    trade_id TEXT NOT NULL,
    ticker TEXT NOT NULL,
    ts_ms INTEGER NOT NULL,
    yes_price REAL NOT NULL,
    count REAL NOT NULL,
    taker_side TEXT,
    raw_json TEXT,
    PRIMARY KEY (venue, trade_id)
);
CREATE INDEX IF NOT EXISTS idx_trades_ticker_ts ON trades (venue, ticker, ts_ms);

CREATE TABLE IF NOT EXISTS top_of_book (
    id INTEGER PRIMARY KEY,
    venue TEXT NOT NULL,
    ticker TEXT NOT NULL,
    ts_ms INTEGER NOT NULL,
    yes_bid REAL,
    yes_ask REAL,
    last_price REAL,
    volume REAL,
    open_interest REAL
);
CREATE INDEX IF NOT EXISTS idx_tob_ticker_ts ON top_of_book (venue, ticker, ts_ms);

CREATE TABLE IF NOT EXISTS lifecycle (
    id INTEGER PRIMARY KEY,
    venue TEXT NOT NULL,
    ticker TEXT NOT NULL,
    ts_ms INTEGER NOT NULL,
    event_type TEXT NOT NULL,
    raw_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_lifecycle_ticker ON lifecycle (venue, ticker, ts_ms);

CREATE TABLE IF NOT EXISTS collector_status (
    key TEXT PRIMARY KEY,
    value TEXT,
    updated_ms INTEGER NOT NULL
);
"""


def to_ms(dt: datetime | None) -> int | None:
    return int(dt.timestamp() * 1000) if dt else None


def now_ms() -> int:
    return int(time.time() * 1000)


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[None]:
    """One write transaction, all or nothing. Our connections are in autocommit
    mode, where `with conn:` does NOT open a transaction: every row of an
    executemany commits by itself, which wrote ~12x the WAL and took ~5x the CPU.
    Nested use joins the outer transaction."""
    if conn.in_transaction:
        yield
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


class Store:
    """Thin synchronous wrapper. The logger is a single asyncio process, so
    one connection is enough; writes are small and batched per commit."""

    def __init__(self, path: Path | str):
        path = Path(path)
        if str(path) != ":memory:":
            path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path), isolation_level=None, check_same_thread=False)
        # The news watcher (sbm news run) writes to the same file from another process.
        self.conn.execute("PRAGMA busy_timeout=10000")
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.executescript(SCHEMA)

    def close(self) -> None:
        self.conn.close()

    # -- writes ---------------------------------------------------------------

    def upsert_markets(self, markets: Iterable[Market]) -> None:
        ts = now_ms()
        rows = [
            (
                m.venue, m.ticker, m.sport, m.series_ticker, m.event_ticker, m.market_kind,
                m.title, m.yes_sub_title, m.no_sub_title, m.strike, m.status, m.result,
                to_ms(m.open_time), to_ms(m.close_time), to_ms(m.occurrence_time),
                to_ms(m.expected_expiration_time), json.dumps(m.raw), ts, ts,
            )
            for m in markets
        ]
        with transaction(self.conn):
            self.conn.executemany(
                """
                INSERT INTO markets VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT (venue, ticker) DO UPDATE SET
                    title=excluded.title, yes_sub_title=excluded.yes_sub_title,
                    no_sub_title=excluded.no_sub_title, strike=excluded.strike,
                    status=excluded.status, result=excluded.result,
                    open_time_ms=excluded.open_time_ms, close_time_ms=excluded.close_time_ms,
                    occurrence_time_ms=excluded.occurrence_time_ms,
                    expected_expiration_time_ms=excluded.expected_expiration_time_ms,
                    raw_json=excluded.raw_json, updated_ms=excluded.updated_ms
                """,
                rows,
            )

    def insert_snapshots(self, snaps: Iterable[BookSnapshot]) -> int:
        rows = [
            (
                s.venue, s.ticker, to_ms(s.ts), s.source, s.seq, s.best_yes_bid, s.best_yes_ask,
                json.dumps(s.yes_bids), json.dumps(s.no_bids),
            )
            for s in snaps
        ]
        with transaction(self.conn):
            self.conn.executemany(
                "INSERT INTO book_snapshots (venue, ticker, ts_ms, source, seq, best_yes_bid,"
                " best_yes_ask, yes_bids_json, no_bids_json) VALUES (?,?,?,?,?,?,?,?,?)",
                rows,
            )
        return len(rows)

    def insert_deltas(self, deltas: Iterable[BookDelta]) -> int:
        rows = [(d.venue, d.ticker, to_ms(d.ts), d.seq, d.side, d.price, d.delta) for d in deltas]
        with transaction(self.conn):
            self.conn.executemany(
                "INSERT INTO book_deltas (venue, ticker, ts_ms, seq, side, price, delta)"
                " VALUES (?,?,?,?,?,?,?)",
                rows,
            )
        return len(rows)

    def insert_trades(self, trades: Iterable[Trade]) -> int:
        rows = [
            (t.venue, t.trade_id, t.ticker, to_ms(t.ts), t.yes_price, t.count, t.taker_side,
             json.dumps(t.raw))
            for t in trades
        ]
        with transaction(self.conn):
            cur = self.conn.executemany(
                "INSERT OR IGNORE INTO trades VALUES (?,?,?,?,?,?,?,?)", rows
            )
        return cur.rowcount if cur.rowcount is not None else 0

    def insert_top_of_book(self, items: Iterable[TopOfBook]) -> int:
        rows = [
            (t.venue, t.ticker, to_ms(t.ts), t.yes_bid, t.yes_ask, t.last_price, t.volume,
             t.open_interest)
            for t in items
        ]
        with transaction(self.conn):
            self.conn.executemany(
                "INSERT INTO top_of_book (venue, ticker, ts_ms, yes_bid, yes_ask, last_price,"
                " volume, open_interest) VALUES (?,?,?,?,?,?,?,?)",
                rows,
            )
        return len(rows)

    def insert_lifecycle(self, events: Iterable[LifecycleEvent]) -> int:
        rows = [(e.venue, e.ticker, to_ms(e.ts), e.event_type, json.dumps(e.raw)) for e in events]
        with transaction(self.conn):
            self.conn.executemany(
                "INSERT INTO lifecycle (venue, ticker, ts_ms, event_type, raw_json) VALUES (?,?,?,?,?)",
                rows,
            )
        return len(rows)

    def set_status(self, **values: object) -> None:
        ts = now_ms()
        with transaction(self.conn):
            self.conn.executemany(
                "INSERT INTO collector_status VALUES (?,?,?) ON CONFLICT (key) DO UPDATE SET"
                " value=excluded.value, updated_ms=excluded.updated_ms",
                [(k, json.dumps(v), ts) for k, v in values.items()],
            )

    # -- reads (used by `sbm status` and tests; the dashboard will add more) ---

    def counts(self) -> dict[str, int]:
        out = {}
        for table in ("markets", "book_snapshots", "book_deltas", "trades", "top_of_book", "lifecycle"):
            out[table] = self.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        return out

    def status(self) -> dict[str, object]:
        return {
            k: json.loads(v)
            for k, v in self.conn.execute("SELECT key, value FROM collector_status").fetchall()
        }

    def latest_snapshot(self, venue: str, ticker: str) -> dict | None:
        row = self.conn.execute(
            "SELECT ts_ms, source, best_yes_bid, best_yes_ask, yes_bids_json, no_bids_json"
            " FROM book_snapshots WHERE venue=? AND ticker=? ORDER BY ts_ms DESC LIMIT 1",
            (venue, ticker),
        ).fetchone()
        if not row:
            return None
        return {
            "ts_ms": row[0], "source": row[1], "best_yes_bid": row[2], "best_yes_ask": row[3],
            "yes_bids": json.loads(row[4]), "no_bids": json.loads(row[5]),
        }
