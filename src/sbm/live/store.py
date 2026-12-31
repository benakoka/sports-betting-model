"""Live game tables, in the same SQLite file as the market data and news.

All times are Unix ms UTC. `recv_ms` is when this server first saw a value;
`src_ms` / `wall_ms` is the provider's own timestamp (whole seconds).

Tables
  live_games          one row per game: latest score, clock, status (Kalshi feed)
  live_game_updates   append-only: every change of score/clock/period/status/last play
  live_plays          append-only play-by-play, one row per (source, game, play_id)
  live_player_stats   latest box score line per (source, game, player)
  live_stat_changes   append-only: every change of a player's stat, with receive time
  live_players        Kalshi player id -> name, team, jersey, headshot URL
  live_teams          Kalshi team id -> tricode, name, logo URL
  live_prop_lines     Kalshi prop markets for each tracked game: player id, stat, line
  live_feed_status    health per source, for the dashboard
View
  live_prop_progress  each prop line with the player's current stat (Kalshi feed)

Sources: 'kalshi' (Kalshi live data / play-by-play), 'espn' (ESPN summary,
cross-check). Player ids are Kalshi's (the same id as custom_strike.basketball_player
on prop markets); ESPN rows that can't be matched by name use 'espn:<athlete id>'.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Iterable

from ..storage import now_ms, transaction
from .parse import STAT_COLUMNS, GameState, Play, PropLine

_STAT_DDL = ",\n    ".join(f"{c} INTEGER" for c in STAT_COLUMNS)

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS live_games (
    sport TEXT NOT NULL,
    game_key TEXT PRIMARY KEY,      -- Kalshi game key, e.g. 26DEC03UTAPOR
    event_ticker TEXT NOT NULL,     -- KXNBAGAME-26DEC03UTAPOR
    milestone_id TEXT,
    espn_game_id TEXT,
    title TEXT,
    away TEXT NOT NULL,             -- tricode
    home TEXT NOT NULL,
    away_team_id TEXT,
    home_team_id TEXT,
    start_ms INTEGER,               -- scheduled tip
    status TEXT,                    -- Kalshi live status: scheduled | inprogress | closed ...
    period INTEGER,
    clock TEXT,                     -- time left in period, "7:42"
    away_score INTEGER,
    home_score INTEGER,
    possession TEXT,                -- home | away
    last_play TEXT,
    provider TEXT,
    delayed INTEGER,                -- Kalshi says the feed is significantly stale
    winner_team_id TEXT,
    src_updated_ms INTEGER,
    final_ms INTEGER,               -- when we first saw a final status
    updated_ms INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_live_games_start ON live_games (sport, start_ms);

CREATE TABLE IF NOT EXISTS live_game_updates (
    id INTEGER PRIMARY KEY,
    game_key TEXT NOT NULL,
    source TEXT NOT NULL,
    recv_ms INTEGER NOT NULL,
    src_ms INTEGER,
    status TEXT,
    period INTEGER,
    clock TEXT,
    away_score INTEGER,
    home_score INTEGER,
    possession TEXT,
    last_play TEXT
);
CREATE INDEX IF NOT EXISTS idx_live_updates ON live_game_updates (game_key, recv_ms);

CREATE TABLE IF NOT EXISTS live_plays (
    source TEXT NOT NULL,
    game_key TEXT NOT NULL,
    play_id TEXT NOT NULL,
    seq INTEGER,
    period INTEGER,
    clock TEXT,
    event_type TEXT,
    team TEXT,                      -- tricode of the team the play is attributed to
    player TEXT,                    -- first named player, as printed ("T.Camara")
    description TEXT,
    away_score INTEGER,
    home_score INTEGER,
    wall_ms INTEGER,                -- provider timestamp (whole seconds)
    recv_ms INTEGER NOT NULL,       -- first seen by us
    revised_ms INTEGER,             -- last time the provider changed this play
    PRIMARY KEY (source, game_key, play_id)
);
CREATE INDEX IF NOT EXISTS idx_live_plays_recv ON live_plays (game_key, recv_ms);

CREATE TABLE IF NOT EXISTS live_player_stats (
    source TEXT NOT NULL,
    game_key TEXT NOT NULL,
    player_id TEXT NOT NULL,
    player_name TEXT,
    team TEXT,
    starter INTEGER,
    {_STAT_DDL},
    updated_ms INTEGER NOT NULL,
    PRIMARY KEY (source, game_key, player_id)
);

CREATE TABLE IF NOT EXISTS live_stat_changes (
    id INTEGER PRIMARY KEY,
    source TEXT NOT NULL,
    game_key TEXT NOT NULL,
    player_id TEXT NOT NULL,
    stat TEXT NOT NULL,
    old INTEGER,
    new INTEGER,
    recv_ms INTEGER NOT NULL,
    src_ms INTEGER
);
CREATE INDEX IF NOT EXISTS idx_live_changes ON live_stat_changes (game_key, player_id, recv_ms);

CREATE TABLE IF NOT EXISTS live_players (
    player_id TEXT PRIMARY KEY,
    name TEXT,
    first_name TEXT,
    last_name TEXT,
    team TEXT,
    team_id TEXT,
    jersey TEXT,
    image_url TEXT,
    league TEXT,
    espn_id TEXT,
    updated_ms INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS live_teams (
    team_id TEXT PRIMARY KEY,
    tricode TEXT,
    name TEXT,
    league TEXT,
    image_url TEXT,
    updated_ms INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS live_prop_lines (
    ticker TEXT PRIMARY KEY,
    game_key TEXT NOT NULL,
    event_ticker TEXT NOT NULL,
    series TEXT NOT NULL,
    stat TEXT NOT NULL,             -- points | rebounds | assists | threes | steals | blocks | pra | double_double | triple_double
    player_id TEXT,
    player_name TEXT,
    team_id TEXT,
    line INTEGER,                   -- YES if stat >= line
    title TEXT,
    status TEXT,
    updated_ms INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_live_props_game ON live_prop_lines (game_key, player_id);

CREATE TABLE IF NOT EXISTS live_feed_status (
    source TEXT PRIMARY KEY,
    last_ok_ms INTEGER,
    last_error TEXT,
    last_error_ms INTEGER,
    polls INTEGER NOT NULL DEFAULT 0,
    games_live INTEGER,
    updated_ms INTEGER NOT NULL
);

DROP VIEW IF EXISTS live_prop_progress;
CREATE VIEW live_prop_progress AS
SELECT l.ticker, l.game_key, l.series, l.stat, l.line, l.player_id,
       COALESCE(p.name, l.player_name) AS player_name, s.team, s.minutes,
       CASE l.stat
         WHEN 'points' THEN s.points WHEN 'rebounds' THEN s.rebounds
         WHEN 'assists' THEN s.assists WHEN 'threes' THEN s.threes
         WHEN 'steals' THEN s.steals WHEN 'blocks' THEN s.blocks WHEN 'pra' THEN s.pra
         WHEN 'double_double' THEN ((s.points>=10)+(s.rebounds>=10)+(s.assists>=10)+(s.steals>=10)+(s.blocks>=10)) >= 2
         WHEN 'triple_double' THEN ((s.points>=10)+(s.rebounds>=10)+(s.assists>=10)+(s.steals>=10)+(s.blocks>=10)) >= 3
       END AS current,
       g.period, g.clock, g.status AS game_status, s.updated_ms
FROM live_prop_lines l
LEFT JOIN live_player_stats s
  ON s.source = 'kalshi' AND s.game_key = l.game_key AND s.player_id = l.player_id
LEFT JOIN live_players p ON p.player_id = l.player_id
LEFT JOIN live_games g ON g.game_key = l.game_key;
"""


class LiveStore:
    def __init__(self, path: Path | str):
        path = Path(path)
        if str(path) != ":memory:":
            path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path), isolation_level=None, check_same_thread=False)
        self.conn.execute("PRAGMA busy_timeout=10000")
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        # In-memory caches so each poll only writes what changed.
        self._stats: dict[tuple, dict] = {}
        self._state: dict[tuple, tuple] = {}
        self._plays: dict[tuple, tuple] = {}
        self._load_caches()

    def close(self) -> None:
        self.conn.close()

    def _load_caches(self) -> None:
        for r in self.conn.execute("SELECT * FROM live_player_stats"):
            self._stats[(r["source"], r["game_key"], r["player_id"])] = {c: r[c] for c in STAT_COLUMNS}
        for r in self.conn.execute(
            "SELECT game_key, source, status, period, clock, away_score, home_score, possession, last_play "
            "FROM live_game_updates WHERE id IN (SELECT MAX(id) FROM live_game_updates GROUP BY game_key, source)"
        ):
            self._state[(r["source"], r["game_key"])] = tuple(r)[2:]
        for r in self.conn.execute("SELECT source, game_key, play_id, description, away_score, home_score FROM live_plays"):
            self._plays[(r[0], r[1], r[2])] = (r[3], r[4], r[5])

    # -- games ------------------------------------------------------------------

    def upsert_game(self, *, sport: str, game_key: str, event_ticker: str, away: str, home: str,
                    milestone_id: str | None = None, title: str | None = None,
                    away_team_id: str | None = None, home_team_id: str | None = None,
                    start_ms: int | None = None) -> None:
        self.conn.execute(
            """INSERT INTO live_games (sport, game_key, event_ticker, milestone_id, title, away, home,
                   away_team_id, home_team_id, start_ms, updated_ms)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(game_key) DO UPDATE SET
                 milestone_id=COALESCE(excluded.milestone_id, milestone_id),
                 title=COALESCE(excluded.title, title),
                 away_team_id=COALESCE(excluded.away_team_id, away_team_id),
                 home_team_id=COALESCE(excluded.home_team_id, home_team_id),
                 start_ms=COALESCE(excluded.start_ms, start_ms),
                 updated_ms=excluded.updated_ms""",
            (sport, game_key, event_ticker, milestone_id, title, away, home, away_team_id, home_team_id,
             start_ms, now_ms()),
        )

    def set_espn_id(self, game_key: str, espn_id: str) -> None:
        self.conn.execute("UPDATE live_games SET espn_game_id=? WHERE game_key=?", (espn_id, game_key))

    def games(self, where: str = "1=1", params: tuple = ()) -> list[dict]:
        return [dict(r) for r in self.conn.execute(f"SELECT * FROM live_games WHERE {where} ORDER BY start_ms", params)]

    def record_state(self, game_key: str, source: str, st: GameState, recv_ms: int,
                     final: bool = False) -> bool:
        """Write a game state if anything visible changed. Returns True if it did."""
        key = (source, game_key)
        tup = st.score_tuple()
        if self._state.get(key) == tup:
            return False
        # Remember the state only once it is stored: if the write fails, the next
        # poll must try again, or a missed "final" would never be written.
        with transaction(self.conn):
            self._write_state(game_key, source, tup, st, recv_ms, final)
        self._state[key] = tup
        return True

    def _write_state(self, game_key: str, source: str, tup: tuple, st: GameState, recv_ms: int,
                     final: bool) -> None:
        self.conn.execute(
            """INSERT INTO live_game_updates (game_key, source, recv_ms, src_ms, status, period, clock,
                   away_score, home_score, possession, last_play) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (game_key, source, recv_ms, st.src_updated_ms, *tup),
        )
        if source == "kalshi":
            self.conn.execute(
                """UPDATE live_games SET status=?, period=?, clock=?, away_score=?, home_score=?, possession=?,
                       last_play=?, provider=?, delayed=?, winner_team_id=?, src_updated_ms=?,
                       final_ms=CASE WHEN ? AND final_ms IS NULL THEN ? ELSE final_ms END, updated_ms=?
                   WHERE game_key=?""",
                (*tup, st.provider, int(st.delayed), st.winner, st.src_updated_ms, int(final), recv_ms,
                 recv_ms, game_key),
            )

    # -- box scores ---------------------------------------------------------------

    def record_stats(self, source: str, game_key: str, lines: dict[str, dict], recv_ms: int,
                     src_ms: int | None = None, names: dict[str, tuple] | None = None) -> int:
        """lines: player_id -> stat dict. names: player_id -> (name, team). Returns # stat changes."""
        names = names or {}
        changes = []
        upserts = []
        fresh = {}
        for pid, line in lines.items():
            key = (source, game_key, pid)
            old = self._stats.get(key)
            new = {c: line.get(c) for c in STAT_COLUMNS}
            if old == new:
                continue
            for c in STAT_COLUMNS:
                o = old.get(c) if old else None
                if new[c] != o and not (old is None and not new[c]):
                    changes.append((source, game_key, pid, c, o, new[c], recv_ms, src_ms))
            fresh[key] = new
            nm, team = names.get(pid, (None, None))
            upserts.append((source, game_key, pid, nm, team, line.get("starter"),
                            *[new[c] for c in STAT_COLUMNS], recv_ms))
        if upserts:
            cols = ", ".join(STAT_COLUMNS)
            marks = ",".join("?" * (6 + len(STAT_COLUMNS) + 1))
            sets = ", ".join(f"{c}=excluded.{c}" for c in STAT_COLUMNS)
            with transaction(self.conn):
                self.conn.executemany(
                    f"""INSERT INTO live_player_stats (source, game_key, player_id, player_name, team, starter,
                            {cols}, updated_ms) VALUES ({marks})
                        ON CONFLICT(source, game_key, player_id) DO UPDATE SET
                          player_name=COALESCE(excluded.player_name, player_name),
                          team=COALESCE(excluded.team, team),
                          starter=excluded.starter, {sets}, updated_ms=excluded.updated_ms""",
                    upserts,
                )
                self.conn.executemany(
                    """INSERT INTO live_stat_changes (source, game_key, player_id, stat, old, new, recv_ms, src_ms)
                       VALUES (?,?,?,?,?,?,?,?)""",
                    changes,
                )
        self._stats.update(fresh)
        return len(changes)

    def fill_stat_names(self, game_key: str) -> None:
        self.conn.execute(
            """UPDATE live_player_stats SET
                 player_name = COALESCE(player_name, (SELECT name FROM live_players p WHERE p.player_id = live_player_stats.player_id)),
                 team = COALESCE(team, (SELECT team FROM live_players p WHERE p.player_id = live_player_stats.player_id))
               WHERE game_key=? AND (player_name IS NULL OR team IS NULL)""",
            (game_key,),
        )

    # -- play-by-play ---------------------------------------------------------------

    def record_plays(self, source: str, game_key: str, plays: Iterable[Play], recv_ms: int,
                     team_of: dict[str, str] | None = None) -> int:
        team_of = team_of or {}
        new_rows, revised, fresh = [], [], {}
        for p in plays:
            key = (source, game_key, p.play_id)
            sig = (p.description, p.away_score, p.home_score)
            old = self._plays.get(key)
            if old == sig:
                continue
            fresh[key] = sig
            if old is None:
                new_rows.append((source, game_key, p.play_id, p.seq, p.period, p.clock, p.event_type,
                                 team_of.get(p.team_id or "", p.team_id), p.player, p.description,
                                 p.away_score, p.home_score, p.wall_ms, recv_ms))
            else:
                revised.append((p.description, p.player, p.away_score, p.home_score, p.seq, recv_ms,
                                source, game_key, p.play_id))
        if new_rows or revised:
            with transaction(self.conn):
                self.conn.executemany(
                    """INSERT OR IGNORE INTO live_plays (source, game_key, play_id, seq, period, clock, event_type,
                           team, player, description, away_score, home_score, wall_ms, recv_ms)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    new_rows,
                )
                self.conn.executemany(
                    """UPDATE live_plays SET description=?, player=?, away_score=?, home_score=?, seq=?, revised_ms=?
                       WHERE source=? AND game_key=? AND play_id=?""",
                    revised,
                )
        self._plays.update(fresh)
        return len(new_rows)

    # -- directory ------------------------------------------------------------------

    def known_players(self) -> set[str]:
        return {r[0] for r in self.conn.execute("SELECT player_id FROM live_players")}

    def known_teams(self) -> dict[str, str]:
        return {r[0]: r[1] for r in self.conn.execute("SELECT team_id, tricode FROM live_teams")}

    def upsert_player(self, player_id: str, *, name=None, first_name=None, last_name=None, team=None,
                      team_id=None, jersey=None, image_url=None, league=None, espn_id=None) -> None:
        self.conn.execute(
            """INSERT INTO live_players (player_id, name, first_name, last_name, team, team_id, jersey, image_url,
                   league, espn_id, updated_ms) VALUES (?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(player_id) DO UPDATE SET
                 name=COALESCE(excluded.name, name), first_name=COALESCE(excluded.first_name, first_name),
                 last_name=COALESCE(excluded.last_name, last_name), team=COALESCE(excluded.team, team),
                 team_id=COALESCE(excluded.team_id, team_id), jersey=COALESCE(excluded.jersey, jersey),
                 image_url=COALESCE(excluded.image_url, image_url), league=COALESCE(excluded.league, league),
                 espn_id=COALESCE(excluded.espn_id, espn_id), updated_ms=excluded.updated_ms""",
            (player_id, name, first_name, last_name, team, team_id, jersey, image_url, league, espn_id, now_ms()),
        )

    def upsert_team(self, team_id: str, *, tricode=None, name=None, league=None, image_url=None) -> None:
        self.conn.execute(
            """INSERT INTO live_teams (team_id, tricode, name, league, image_url, updated_ms) VALUES (?,?,?,?,?,?)
               ON CONFLICT(team_id) DO UPDATE SET tricode=COALESCE(excluded.tricode, tricode),
                 name=COALESCE(excluded.name, name), league=COALESCE(excluded.league, league),
                 image_url=COALESCE(excluded.image_url, image_url), updated_ms=excluded.updated_ms""",
            (team_id, tricode, name, league, image_url, now_ms()),
        )

    def upsert_props(self, game_key: str, props: Iterable[PropLine]) -> int:
        rows = [(p.ticker, game_key, p.event_ticker, p.series, p.stat, p.player_id, p.player_name, p.team_id,
                 p.line, p.title, p.status, now_ms()) for p in props]
        with transaction(self.conn):
            self.conn.executemany(
                """INSERT INTO live_prop_lines (ticker, game_key, event_ticker, series, stat, player_id, player_name,
                       team_id, line, title, status, updated_ms) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(ticker) DO UPDATE SET status=excluded.status, line=excluded.line,
                     player_name=COALESCE(excluded.player_name, player_name), updated_ms=excluded.updated_ms""",
                rows,
            )
        return len(rows)

    # -- status -----------------------------------------------------------------------

    def feed_ok(self, source: str, games_live: int | None = None) -> None:
        t = now_ms()
        self.conn.execute(
            """INSERT INTO live_feed_status (source, last_ok_ms, polls, games_live, updated_ms) VALUES (?,?,1,?,?)
               ON CONFLICT(source) DO UPDATE SET last_ok_ms=excluded.last_ok_ms, polls=polls+1,
                 games_live=COALESCE(excluded.games_live, games_live), updated_ms=excluded.updated_ms""",
            (source, t, games_live, t),
        )

    def feed_error(self, source: str, error: str) -> None:
        t = now_ms()
        self.conn.execute(
            """INSERT INTO live_feed_status (source, last_error, last_error_ms, updated_ms) VALUES (?,?,?,?)
               ON CONFLICT(source) DO UPDATE SET last_error=excluded.last_error,
                 last_error_ms=excluded.last_error_ms, updated_ms=excluded.updated_ms""",
            (source, error[:500], t, t),
        )

    def counts(self) -> dict[str, int]:
        return {t: self.conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in (
            "live_games", "live_game_updates", "live_plays", "live_player_stats", "live_stat_changes",
            "live_players", "live_teams", "live_prop_lines")}

    def feed_status(self) -> list[dict]:
        return [dict(r) for r in self.conn.execute("SELECT * FROM live_feed_status ORDER BY source")]
