"""Paper trading tables, in the logger's SQLite file (data/market_data.sqlite3).

The engine is the only writer; the dashboard opens the file read-only. All
times are Unix ms UTC, prices are dollars per contract (0.55), counts are
whole contracts.

  paper_accounts   one row per account (start cash, cash, status, totals)
  paper_orders     every order: taker (filled at once) or maker (rests until
                   filled, cancelled or expired)
  paper_trades     every fill (what Kalshi would show in your trade history)
  paper_positions  one row per (account, ticker, side): open, then settled
  paper_equity     account value over time, one row per minute
  paper_log        plain-English decisions, including bets it skipped
"""

from __future__ import annotations

import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS paper_accounts (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    start_cash REAL NOT NULL,
    cash REAL NOT NULL,
    status TEXT NOT NULL,            -- running | paused | archived
    halt_reason TEXT,                -- set while the risk rules stop new bets
    activity TEXT,                   -- plain-English summary of the last cycle ("why no bets")
    realized_pnl REAL NOT NULL DEFAULT 0,
    fees_paid REAL NOT NULL DEFAULT 0,
    settings_json TEXT,
    created_ms INTEGER NOT NULL,
    updated_ms INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS paper_orders (
    id INTEGER PRIMARY KEY,
    account_id INTEGER NOT NULL,
    ts_ms INTEGER NOT NULL,          -- placed
    ticker TEXT NOT NULL,
    event_ticker TEXT,
    game_key TEXT,
    market_kind TEXT,
    title TEXT,
    player_id TEXT,
    player_name TEXT,
    side TEXT NOT NULL,              -- yes | no
    order_type TEXT NOT NULL,        -- taker | maker
    price REAL NOT NULL,             -- limit price for the chosen side
    count INTEGER NOT NULL,
    filled INTEGER NOT NULL DEFAULT 0,
    queue_ahead REAL,                -- maker: contracts ahead of us at our price
    status TEXT NOT NULL,            -- resting | filled | cancelled | expired
    status_reason TEXT,
    expires_ms INTEGER,              -- maker orders are pulled before tip-off
    last_trade_ms INTEGER,           -- maker: trade tape processed up to here
    strategy TEXT NOT NULL,
    model_p REAL,
    market_p REAL,
    edge REAL,
    reason TEXT,
    updated_ms INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_paper_orders ON paper_orders (account_id, status);

CREATE TABLE IF NOT EXISTS paper_trades (
    id INTEGER PRIMARY KEY,
    account_id INTEGER NOT NULL,
    order_id INTEGER,
    ts_ms INTEGER NOT NULL,
    ticker TEXT NOT NULL,
    event_ticker TEXT,
    game_key TEXT,                   -- Kalshi game key, e.g. 26DEC04LALBOS
    market_kind TEXT,                -- game | prop_points | ...
    title TEXT,
    player_id TEXT,
    player_name TEXT,
    side TEXT NOT NULL,              -- yes | no
    action TEXT NOT NULL,            -- buy | sell
    count INTEGER NOT NULL,
    price REAL NOT NULL,             -- average fill price, dollars per contract
    fee REAL NOT NULL,
    order_type TEXT NOT NULL,        -- taker | maker
    model_p REAL,
    market_p REAL,
    edge REAL,
    strategy TEXT NOT NULL,
    reason TEXT
);
CREATE INDEX IF NOT EXISTS idx_paper_trades ON paper_trades (account_id, ts_ms);

CREATE TABLE IF NOT EXISTS paper_positions (
    id INTEGER PRIMARY KEY,
    account_id INTEGER NOT NULL,
    ticker TEXT NOT NULL,
    event_ticker TEXT,
    game_key TEXT,
    market_kind TEXT,
    title TEXT,
    player_id TEXT,
    player_name TEXT,
    side TEXT NOT NULL,
    count INTEGER NOT NULL,
    avg_price REAL NOT NULL,
    cost REAL NOT NULL,              -- contracts x price, fees excluded
    fees REAL NOT NULL,
    strategy TEXT NOT NULL,
    model_p REAL,
    opened_ms INTEGER NOT NULL,
    tip_ms INTEGER,
    status TEXT NOT NULL,            -- open | settled | closed
    mark_price REAL,                 -- what the position would sell for now (our side's best bid)
    mark_ms INTEGER,
    result TEXT,                     -- yes | no | fair (fair-price settlement) | NULL
    settle_value REAL,               -- payout per contract for our side
    closed_ms INTEGER,
    payout REAL,
    pnl REAL                         -- payout - cost - fees
);
CREATE INDEX IF NOT EXISTS idx_paper_pos ON paper_positions (account_id, status);

CREATE TABLE IF NOT EXISTS paper_equity (
    account_id INTEGER NOT NULL,
    ts_ms INTEGER NOT NULL,
    cash REAL NOT NULL,
    positions_value REAL NOT NULL,
    equity REAL NOT NULL,
    PRIMARY KEY (account_id, ts_ms)
);

-- internal: which "group" (game, or player stat line) each order belongs to
CREATE TABLE IF NOT EXISTS paper_groups (
    order_id INTEGER PRIMARY KEY,
    account_id INTEGER NOT NULL,
    strategy TEXT NOT NULL,
    grp TEXT NOT NULL,
    ticker TEXT NOT NULL,
    tip_ms INTEGER
);

-- markets Ben vetoed in the app: the bot never bets them again
CREATE TABLE IF NOT EXISTS paper_vetoes (
    account_id INTEGER NOT NULL,
    ticker TEXT NOT NULL,
    ts_ms INTEGER NOT NULL,
    order_id INTEGER,
    PRIMARY KEY (account_id, ticker)
);

CREATE TABLE IF NOT EXISTS paper_log (
    id INTEGER PRIMARY KEY,
    account_id INTEGER,
    ts_ms INTEGER NOT NULL,
    level TEXT NOT NULL,             -- info | skip | warn
    strategy TEXT,
    ticker TEXT,
    message TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_paper_log ON paper_log (account_id, ts_ms);
"""


def connect(path: str) -> sqlite3.Connection:
    con = sqlite3.connect(str(path), timeout=30, isolation_level=None, check_same_thread=False)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA busy_timeout=30000")
    if str(path) != ":memory:":
        con.execute("PRAGMA journal_mode=WAL")
        # Like the other services: don't wait for the disk on every small commit while
        # holding the write lock. A power cut can lose the last moments, not corrupt.
        con.execute("PRAGMA synchronous=NORMAL")
    # The logger's tables too (all CREATE IF NOT EXISTS), so the engine runs
    # against a fresh database before the logger has written anything.
    from ..storage import SCHEMA as LOGGER_SCHEMA

    con.executescript(LOGGER_SCHEMA)
    con.executescript(SCHEMA)
    cols = {r[1] for r in con.execute("PRAGMA table_info(paper_accounts)")}
    if "activity" not in cols:
        con.execute("ALTER TABLE paper_accounts ADD COLUMN activity TEXT")
    return con
