"""News tables, in the same SQLite file as the market data.

Tables
  news_events          append-only; one row per change seen in a source
  news_fetches         one row each time a source's content changed (or
                       failed), with the server receive time and the source's
                       Last-Modified, so source latency can be measured
  news_state           last known value per (source, key), so a restart
                       doesn't re-announce everything as new
  news_sources_status  health per source, for the dashboard
  news_games           NBA games seen in any source (game id, date, teams, tip)
  news_market_links    which Kalshi markets each news event is about
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Iterable

from ..storage import now_ms, transaction
from .models import NewsEvent

SCHEMA = """
CREATE TABLE IF NOT EXISTS news_events (
    id INTEGER PRIMARY KEY,
    sport TEXT NOT NULL,
    ts_ms INTEGER,                 -- published time per the source (NULL if unknown)
    detected_ms INTEGER NOT NULL,  -- when the watcher first saw it
    source TEXT NOT NULL,
    team TEXT,
    player TEXT,
    kind TEXT NOT NULL,
    status TEXT,
    headline TEXT NOT NULL,
    url TEXT,
    prev_status TEXT,
    detail TEXT,
    player_id TEXT,
    game_id TEXT,
    game_date TEXT,
    matchup TEXT,
    event_key TEXT NOT NULL,
    is_baseline INTEGER NOT NULL DEFAULT 0,
    raw_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_news_detected ON news_events (sport, detected_ms);
CREATE INDEX IF NOT EXISTS idx_news_player ON news_events (player, detected_ms);
CREATE INDEX IF NOT EXISTS idx_news_game ON news_events (game_date, team);

CREATE TABLE IF NOT EXISTS news_fetches (
    id INTEGER PRIMARY KEY,
    source TEXT NOT NULL,
    url TEXT NOT NULL,
    fetched_ms INTEGER NOT NULL,
    http_status INTEGER,
    last_modified_ms INTEGER,
    content_hash TEXT,
    n_items INTEGER,
    n_events INTEGER,
    error TEXT
);
CREATE INDEX IF NOT EXISTS idx_news_fetches ON news_fetches (source, fetched_ms);

CREATE TABLE IF NOT EXISTS news_state (
    source TEXT NOT NULL,
    key TEXT NOT NULL,
    value TEXT NOT NULL,
    updated_ms INTEGER NOT NULL,
    PRIMARY KEY (source, key)
);

CREATE TABLE IF NOT EXISTS news_sources_status (
    source TEXT PRIMARY KEY,
    last_ok_ms INTEGER,
    last_change_ms INTEGER,
    last_published_ms INTEGER,
    last_error TEXT,
    last_error_ms INTEGER,
    events_total INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS news_games (
    sport TEXT NOT NULL,
    game_date TEXT NOT NULL,       -- YYYY-MM-DD US Eastern
    away TEXT NOT NULL,
    home TEXT NOT NULL,
    game_id TEXT,
    tip_et TEXT,                   -- "07:30 PM" style, as printed by the source
    tip_ms INTEGER,
    status TEXT,
    updated_ms INTEGER NOT NULL,
    PRIMARY KEY (sport, game_date, away, home)
);

CREATE TABLE IF NOT EXISTS news_market_links (
    news_id INTEGER NOT NULL,
    venue TEXT NOT NULL,
    ticker TEXT NOT NULL,
    link_type TEXT NOT NULL,       -- game (any market on the game) | player (a prop on this player)
    PRIMARY KEY (news_id, venue, ticker)
);
CREATE INDEX IF NOT EXISTS idx_news_links_ticker ON news_market_links (venue, ticker);
"""

_EVENT_COLS = (
    "sport", "ts_ms", "detected_ms", "source", "team", "player", "kind", "status", "headline", "url",
    "prev_status", "detail", "player_id", "game_id", "game_date", "matchup", "event_key",
    "is_baseline", "raw_json",
)


class NewsStore:
    def __init__(self, path: Path | str):
        path = Path(path)
        if str(path) != ":memory:":
            path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path), isolation_level=None, check_same_thread=False)
        # The market logger writes to the same file from another process.
        self.conn.execute("PRAGMA busy_timeout=10000")
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.executescript(SCHEMA)

    def close(self) -> None:
        self.conn.close()

    # -- events ---------------------------------------------------------------

    def insert_events(self, events: Iterable[NewsEvent]) -> list[int]:
        ids = []
        with transaction(self.conn):
            for e in events:
                row = (
                    e.sport, e.ts_ms, e.detected_ms, e.source, e.team, e.player, e.kind, e.status,
                    e.headline, e.url, e.prev_status, e.detail, e.player_id, e.game_id, e.game_date,
                    e.matchup, e.event_key, int(e.is_baseline), json.dumps(e.raw) if e.raw else None,
                )
                cur = self.conn.execute(
                    f"INSERT INTO news_events ({','.join(_EVENT_COLS)}) VALUES ({','.join('?' * len(_EVENT_COLS))})",
                    row,
                )
                ids.append(cur.lastrowid)
        return ids

    def recent_events(self, limit: int = 50, include_baseline: bool = False) -> list[dict]:
        where = "" if include_baseline else "WHERE is_baseline = 0"
        cur = self.conn.execute(
            f"SELECT * FROM news_events {where} ORDER BY detected_ms DESC, id DESC LIMIT ?", (limit,)
        )
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]

    # -- fetch log and health -------------------------------------------------

    def log_fetch(self, source: str, url: str, fetched_ms: int, http_status: int | None,
                  last_modified_ms: int | None = None, content_hash: str | None = None,
                  n_items: int | None = None, n_events: int | None = None, error: str | None = None) -> None:
        with transaction(self.conn):
            self.conn.execute(
                "INSERT INTO news_fetches (source, url, fetched_ms, http_status, last_modified_ms,"
                " content_hash, n_items, n_events, error) VALUES (?,?,?,?,?,?,?,?,?)",
                (source, url, fetched_ms, http_status, last_modified_ms, content_hash, n_items, n_events, error),
            )

    def source_ok(self, source: str, changed: bool = False, published_ms: int | None = None,
                  n_events: int = 0) -> None:
        ts = now_ms()
        with transaction(self.conn):
            self.conn.execute(
                "INSERT INTO news_sources_status (source, last_ok_ms, last_change_ms, last_published_ms,"
                " events_total) VALUES (?,?,?,?,?) ON CONFLICT (source) DO UPDATE SET"
                " last_ok_ms=excluded.last_ok_ms,"
                " last_change_ms=COALESCE(excluded.last_change_ms, last_change_ms),"
                " last_published_ms=COALESCE(excluded.last_published_ms, last_published_ms),"
                " events_total=events_total + excluded.events_total",
                (source, ts, ts if changed else None, published_ms, n_events),
            )

    def source_error(self, source: str, error: str) -> None:
        ts = now_ms()
        with transaction(self.conn):
            self.conn.execute(
                "INSERT INTO news_sources_status (source, last_error, last_error_ms) VALUES (?,?,?)"
                " ON CONFLICT (source) DO UPDATE SET last_error=excluded.last_error,"
                " last_error_ms=excluded.last_error_ms",
                (source, error[:500], ts),
            )

    def sources_status(self) -> list[dict]:
        cur = self.conn.execute("SELECT * FROM news_sources_status ORDER BY source")
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]

    # -- state ----------------------------------------------------------------

    def load_state(self, source: str) -> dict[str, dict]:
        return {
            k: json.loads(v)
            for k, v in self.conn.execute("SELECT key, value FROM news_state WHERE source=?", (source,))
        }

    def save_state(self, source: str, changes: dict[str, dict | None]) -> None:
        ts = now_ms()
        with transaction(self.conn):
            for k, v in changes.items():
                if v is None:
                    self.conn.execute("DELETE FROM news_state WHERE source=? AND key=?", (source, k))
                else:
                    self.conn.execute(
                        "INSERT INTO news_state VALUES (?,?,?,?) ON CONFLICT (source, key) DO UPDATE"
                        " SET value=excluded.value, updated_ms=excluded.updated_ms",
                        (source, k, json.dumps(v, sort_keys=True), ts),
                    )

    # -- games ----------------------------------------------------------------

    def upsert_game(self, sport: str, game_date: str, away: str, home: str, *, game_id: str | None = None,
                    tip_et: str | None = None, tip_ms: int | None = None, status: str | None = None) -> None:
        with transaction(self.conn):
            self.conn.execute(
                "INSERT INTO news_games VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT (sport, game_date, away, home)"
                " DO UPDATE SET game_id=COALESCE(excluded.game_id, game_id),"
                " tip_et=COALESCE(excluded.tip_et, tip_et), tip_ms=COALESCE(excluded.tip_ms, tip_ms),"
                " status=COALESCE(excluded.status, status), updated_ms=excluded.updated_ms",
                (sport, game_date, away, home, game_id, tip_et, tip_ms, status, now_ms()),
            )

    def games_on(self, sport: str, game_date: str) -> list[dict]:
        cur = self.conn.execute("SELECT * FROM news_games WHERE sport=? AND game_date=?", (sport, game_date))
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]

    def find_game(self, sport: str, game_date: str, team: str) -> dict | None:
        cur = self.conn.execute(
            "SELECT * FROM news_games WHERE sport=? AND game_date=? AND (away=? OR home=?)",
            (sport, game_date, team, team),
        )
        row = cur.fetchone()
        return dict(zip([d[0] for d in cur.description], row)) if row else None

    # -- market links ---------------------------------------------------------

    def insert_links(self, links: Iterable[tuple[int, str, str, str]]) -> int:
        rows = list(links)
        with transaction(self.conn):
            self.conn.executemany("INSERT OR IGNORE INTO news_market_links VALUES (?,?,?,?)", rows)
        return len(rows)

    def counts(self) -> dict[str, int]:
        return {
            t: self.conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            for t in ("news_events", "news_fetches", "news_games", "news_market_links")
        }
