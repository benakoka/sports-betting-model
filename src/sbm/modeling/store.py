"""Model outputs in the same SQLite file the logger writes.

The future bot and dashboard read predictions next to live order books, so
predictions live in the logger's database (data/market_data.sqlite3), in two
tables of their own:

  model_predictions  one row per (model, game, created time): probability,
                     predicted margin/total, the Kalshi tickers it maps to,
                     and the features used (JSON) for auditing
  model_runs         one row per training/backtest run: metrics summary JSON

Rows are append-only, so the dashboard can show how a forecast moved.
"""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

import pandas as pd

SCHEMA = """
CREATE TABLE IF NOT EXISTS model_predictions (
    id INTEGER PRIMARY KEY,
    sport TEXT NOT NULL,
    model TEXT NOT NULL,
    model_version TEXT NOT NULL,
    game_id TEXT NOT NULL,          -- source game id (ESPN for NBA)
    tip_ms INTEGER,
    home_team TEXT,
    away_team TEXT,
    p_home REAL NOT NULL,           -- probability the home team wins
    pred_margin REAL,               -- home minus away points
    pred_total REAL,
    kalshi_event TEXT,              -- e.g. KXNBAGAME-26DEC04LALBOS
    kalshi_home_ticker TEXT,
    kalshi_away_ticker TEXT,
    features_json TEXT,
    created_ms INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pred_game ON model_predictions (sport, game_id, created_ms);
CREATE INDEX IF NOT EXISTS idx_pred_tip ON model_predictions (sport, tip_ms);

CREATE TABLE IF NOT EXISTS prop_predictions (
    id INTEGER PRIMARY KEY,
    sport TEXT NOT NULL,
    model TEXT NOT NULL,
    model_version TEXT NOT NULL,
    kalshi_ticker TEXT NOT NULL,    -- e.g. KXNBAPTS-26DEC04SASDAL-DALMCHRISTIE00-15
    kalshi_event TEXT,
    game_id TEXT,                   -- ESPN game id
    player TEXT,                    -- display name
    player_id TEXT,                 -- ESPN athlete id
    team TEXT,
    stat TEXT NOT NULL,             -- points | rebounds | assists | threes | pra | ...
    line REAL NOT NULL,             -- YES wins if stat >= line (Kalshi's "N+")
    p_yes REAL NOT NULL,            -- probability the YES side wins
    pred_mean REAL,                 -- projected stat
    pred_minutes REAL,
    tip_ms INTEGER,
    created_ms INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_prop_pred ON prop_predictions (sport, kalshi_ticker, created_ms);
CREATE INDEX IF NOT EXISTS idx_prop_pred_tip ON prop_predictions (sport, tip_ms);

CREATE TABLE IF NOT EXISTS model_runs (
    id INTEGER PRIMARY KEY,
    sport TEXT NOT NULL,
    model TEXT NOT NULL,
    model_version TEXT NOT NULL,
    kind TEXT NOT NULL,             -- backtest | train | predict
    summary_json TEXT NOT NULL,
    created_ms INTEGER NOT NULL
);
"""


def connect(db_path: str | Path) -> sqlite3.Connection:
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db_path, timeout=30)
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(SCHEMA)
    _migrate(con)
    return con


def _migrate(con: sqlite3.Connection) -> None:
    """Columns added after the table was first created."""
    cols = {r[1] for r in con.execute("PRAGMA table_info(prop_predictions)")}
    if "p_without" not in cols:
        # JSON {input group: P(yes) from the model refit without it}, for the
        # per-input daily scorecard (scorecard.py)
        con.execute("ALTER TABLE prop_predictions ADD COLUMN p_without TEXT")
        con.commit()


def write_predictions(con: sqlite3.Connection, sport: str, model: str, version: str,
                      preds: pd.DataFrame, created_ms: int | None = None) -> int:
    """preds columns: game_id, tip_utc, home, away, p_home, pred_margin,
    pred_total, kalshi_event, kalshi_home_ticker, kalshi_away_ticker, features (dict)."""
    # created_ms = when the run started reading its inputs (the paper trader
    # compares it with the latest lineup/injury news); defaults to now.
    now = created_ms or int(time.time() * 1000)
    rows = []
    for r in preds.to_dict("records"):
        tip = r.get("tip_utc")
        rows.append((
            sport, model, version, str(r["game_id"]),
            int(pd.Timestamp(tip).timestamp() * 1000) if tip is not None and pd.notna(tip) else None,
            r.get("home"), r.get("away"), float(r["p_home"]),
            _num(r.get("pred_margin")), _num(r.get("pred_total")),
            r.get("kalshi_event"), r.get("kalshi_home_ticker"), r.get("kalshi_away_ticker"),
            json.dumps(r.get("features") or {}, default=float), now,
        ))
    con.executemany(
        "INSERT INTO model_predictions (sport, model, model_version, game_id, tip_ms, home_team,"
        " away_team, p_home, pred_margin, pred_total, kalshi_event, kalshi_home_ticker,"
        " kalshi_away_ticker, features_json, created_ms) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        rows)
    con.commit()
    return len(rows)


def _without_json(v) -> str | None:
    if isinstance(v, dict) and v:
        return json.dumps(v, separators=(",", ":"))
    return None


def write_prop_predictions(con: sqlite3.Connection, sport: str, model: str, version: str,
                           preds: pd.DataFrame, created_ms: int | None = None) -> int:
    """preds columns: ticker, event_ticker, game_id, player_name, athlete_id,
    team_code, stat, threshold, p_yes, mu, min_pred, tip_utc. Append-only."""
    # created_ms = when the run started reading its inputs (the paper trader
    # compares it with the latest lineup/injury news); defaults to now.
    now = created_ms or int(time.time() * 1000)
    rows = []
    for r in preds.to_dict("records"):
        tip = r.get("tip_utc")
        rows.append((
            sport, model, version, r["ticker"], r.get("event_ticker"),
            None if r.get("game_id") is None or pd.isna(r.get("game_id")) else str(int(r["game_id"])),
            r.get("player_name"),
            None if r.get("athlete_id") is None or pd.isna(r.get("athlete_id")) else str(int(r["athlete_id"])),
            r.get("team_code"), r["stat"], float(r["threshold"]), float(r["p_yes"]),
            _num(r.get("mu")), _num(r.get("min_pred")),
            int(pd.Timestamp(tip).timestamp() * 1000) if tip is not None and pd.notna(tip) else None,
            now,
            _without_json(r.get("p_without")),
        ))
    con.executemany(
        "INSERT INTO prop_predictions (sport, model, model_version, kalshi_ticker, kalshi_event,"
        " game_id, player, player_id, team, stat, line, p_yes, pred_mean, pred_minutes, tip_ms,"
        " created_ms, p_without) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    con.commit()
    return len(rows)


def write_run(con: sqlite3.Connection, sport: str, model: str, version: str, kind: str,
              summary: dict) -> None:
    con.execute(
        "INSERT INTO model_runs (sport, model, model_version, kind, summary_json, created_ms)"
        " VALUES (?,?,?,?,?,?)",
        (sport, model, version, kind, json.dumps(summary, default=float), int(time.time() * 1000)))
    con.commit()


def latest_predictions(con: sqlite3.Connection, sport: str, model: str | None = None) -> pd.DataFrame:
    q = """SELECT p.* FROM model_predictions p
           JOIN (SELECT model, game_id, MAX(created_ms) AS m FROM model_predictions
                 WHERE sport = ? GROUP BY model, game_id) l
             ON p.model = l.model AND p.game_id = l.game_id AND p.created_ms = l.m
           WHERE p.sport = ?"""
    args: list = [sport, sport]
    if model:
        q += " AND p.model = ?"
        args.append(model)
    return pd.read_sql_query(q + " ORDER BY p.tip_ms", con, params=args)


def _num(x):
    try:
        return None if x is None or pd.isna(x) else float(x)
    except TypeError:
        return None
