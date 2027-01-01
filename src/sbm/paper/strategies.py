"""Where bets come from. Each strategy turns stored model predictions into
candidates: "this side of this market is worth p". The engine then checks
each candidate against the live order book, fees and the risk rules.

  game_model   pre-game moneyline model (model_predictions, PR 3)
  prop_model   pre-game player prop model (prop_predictions, PR 7)

Both only bet before tip-off: their predictions don't know the score, so once
a game starts they stop placing orders and resting orders are pulled.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass


@dataclass
class Candidate:
    strategy: str
    ticker: str
    side: str                 # yes | no
    p_model: float            # model probability that `side` wins
    tip_ms: int
    event_ticker: str
    game_key: str
    market_kind: str
    group: str                # one position per group (a game, or a player's stat line)
    title: str | None = None
    player_id: str | None = None
    player_name: str | None = None
    team: str | None = None   # player's team (props), for the team gap alarm
    note: str = ""            # extra plain-English context for the reason line
    pred_ms: int = 0          # when the prediction run started (it read the news as of then)


@dataclass
class Window:
    open_before_ms: int = 3 * 3600_000   # start betting 3 h before tip-off
    close_before_ms: int = 2 * 60_000    # last order 2 min before tip-off
    max_pred_age_ms: int = 12 * 3600_000  # ignore predictions older than this


def game_key_of(event_ticker: str | None) -> str:
    if not event_ticker or "-" not in event_ticker:
        return ""
    return event_ticker.split("-", 1)[1]


def _table_exists(con: sqlite3.Connection, name: str) -> bool:
    return con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def game_model(con: sqlite3.Connection, now_ms: int, w: Window) -> list[Candidate]:
    if not _table_exists(con, "model_predictions"):
        return []
    rows = con.execute(
        """SELECT p.* FROM model_predictions p
           JOIN (SELECT game_id, MAX(created_ms) AS m FROM model_predictions
                 WHERE sport='nba' AND created_ms<=? AND created_ms>=? GROUP BY game_id) l
             ON p.game_id=l.game_id AND p.created_ms=l.m
           WHERE p.sport='nba' AND p.tip_ms>? AND p.tip_ms<=?""",
        (now_ms, now_ms - w.max_pred_age_ms, now_ms + w.close_before_ms, now_ms + w.open_before_ms),
    ).fetchall()
    out: list[Candidate] = []
    for r in rows:
        r = dict(r)
        ev = r.get("kalshi_event")
        home_t, away_t = r.get("kalshi_home_ticker"), r.get("kalshi_away_ticker")
        if not ev and r.get("home_team") and r.get("away_team"):
            continue  # not mapped to Kalshi
        ph = float(r["p_home"])
        gk = game_key_of(ev)
        home, away = r.get("home_team") or "home", r.get("away_team") or "away"
        note_h = f"Model gives {home} {ph:.0%} to beat {away}"
        for ticker, p_yes, team in ((home_t, ph, home), (away_t, 1 - ph, away)):
            if not ticker:
                continue
            for side, p in (("yes", p_yes), ("no", 1 - p_yes)):
                out.append(Candidate("game_model", ticker, side, p, int(r["tip_ms"]), ev, gk, "game",
                                     group=f"game:{ev}", note=note_h, pred_ms=int(r["created_ms"])))
    return out


def prop_model(con: sqlite3.Connection, now_ms: int, w: Window) -> list[Candidate]:
    if not _table_exists(con, "prop_predictions"):
        return []
    rows = con.execute(
        """SELECT p.* FROM prop_predictions p
           JOIN (SELECT kalshi_ticker, MAX(created_ms) AS m FROM prop_predictions
                 WHERE sport='nba' AND created_ms<=? AND created_ms>=? GROUP BY kalshi_ticker) l
             ON p.kalshi_ticker=l.kalshi_ticker AND p.created_ms=l.m
           WHERE p.sport='nba' AND p.tip_ms>? AND p.tip_ms<=?""",
        (now_ms, now_ms - w.max_pred_age_ms, now_ms + w.close_before_ms, now_ms + w.open_before_ms),
    ).fetchall()
    out: list[Candidate] = []
    for r in rows:
        r = dict(r)
        stat = r["stat"]
        line = int(round(r["line"]))
        name = r.get("player") or "player"
        ev = r.get("kalshi_event") or r["kalshi_ticker"].rsplit("-", 2)[0]
        title = f"{name} {line}+ {_stat_word(stat)}"
        proj = f"Model projects {name} for {r['pred_mean']:.1f} {_stat_word(stat)}" if r.get("pred_mean") is not None else ""
        p_yes = float(r["p_yes"])
        for side, p in (("yes", p_yes), ("no", 1 - p_yes)):
            out.append(Candidate(
                "prop_model", r["kalshi_ticker"], side, p, int(r["tip_ms"]), ev, game_key_of(ev),
                f"prop_{stat}", group=f"prop:{game_key_of(ev)}:{r.get('player_id') or name}:{stat}",
                title=title, player_id=r.get("player_id"), player_name=name, team=r.get("team"), note=proj,
                pred_ms=int(r["created_ms"])))
    return out


_MONTHS = {m: i for i, m in enumerate(
    ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"], 1)}
NEWS_SOURCES = ("nba_lineups", "nba_injury_report")


def game_of_key(game_key: str | None) -> tuple[str, str] | None:
    """'26DEC04SASDAL' -> ('2026-12-04', 'SAS@DAL'): the ET game date and the
    matchup as the news watcher writes them (Kalshi codes are nba.com's)."""
    try:
        yy, mon, dd, teams = int(game_key[:2]), _MONTHS[game_key[2:5]], int(game_key[5:7]), game_key[7:]
    except (TypeError, KeyError, ValueError, IndexError):
        return None
    if len(teams) != 6:
        return None
    return f"{2000 + yy:04d}-{mon:02d}-{dd:02d}", f"{teams[:3]}@{teams[3:]}"


def latest_news_ms(con: sqlite3.Connection, game_key: str | None, now_ms: int) -> int | None:
    """When the injury report or nba.com lineups last changed for this game.

    A prediction made before this moment didn't see the change: on Dec 4 the
    bot bet Harper 10+ points NO 22 s before nba.com moved him from the bench
    to the starting five (he scored 31). Position-only lineup edits and the
    watcher's first read (baseline) don't count."""
    g = game_of_key(game_key)
    if not g or not _table_exists(con, "news_events"):
        return None
    row = con.execute(
        f"SELECT MAX(detected_ms) FROM news_events WHERE sport='nba' AND is_baseline=0"
        f" AND source IN ({','.join('?' * len(NEWS_SOURCES))}) AND game_date=? AND matchup=?"
        " AND detected_ms<=? AND headline NOT LIKE '%, position %'",
        (*NEWS_SOURCES, g[0], g[1], now_ms)).fetchone()
    return int(row[0]) if row and row[0] is not None else None


REPORT_SLOT_MS = 15 * 60_000     # the league publishes an injury report every 15 min, on the quarter hour
REPORT_LEAD_MS = 2 * 60_000      # no new bets this close to the next one
REPORT_LATE_MS = 5 * 60_000      # a slot with nothing after this was skipped by the league
LINEUPS_STALE_MS = 3 * 60_000    # the lineup page is read every ~10 s on game days


def news_feed_hold(con: sqlite3.Connection, now_ms: int) -> tuple[bool, str] | None:
    """Why new bets should wait on the news feeds right now, or None.

    Returns (blind, reason). Blind means the bot has really lost sight of the
    news, so waiting bids should be pulled too; otherwise a report is just
    about to land (or landing) and only new bets wait. Live only: the status
    table holds the latest state, not history, so a replay can't use it."""
    if not _table_exists(con, "news_sources_status"):
        return True, "the injury news watcher has never run"
    ok = dict(con.execute("SELECT source, COALESCE(last_ok_ms, 0) FROM news_sources_status"))
    # ET is whole hours from UTC, so quarter hours line up
    slot = now_ms - now_ms % REPORT_SLOT_MS
    report, lineups = ok.get("nba_injury_report", 0), ok.get("nba_lineups", 0)
    if report < slot - REPORT_SLOT_MS:
        return True, "the official injury report hasn't been read for over 15 minutes"
    if now_ms - lineups > LINEUPS_STALE_MS:
        return True, "nba.com's lineups haven't been read for over 3 minutes"
    if report < slot and now_ms - slot < REPORT_LATE_MS:
        return False, "a new official injury report is due and hasn't been read yet"
    if slot + REPORT_SLOT_MS - now_ms <= REPORT_LEAD_MS:
        return False, "the next official injury report is less than 2 minutes away"
    return None


def lineups_known(con: sqlite3.Connection, game_key: str | None, now_ms: int) -> bool:
    """Has nba.com posted a starting five (expected or confirmed) for both
    teams? The prop model was trained on who actually started; fed only the
    injury report and last game's starters it did worse than ignoring
    injuries (log loss +0.005 in 2026-27, docs/nba_injury_report_backtest.md),
    and better than Kalshi once the starters were right."""
    g = game_of_key(game_key)
    if not g or not _table_exists(con, "news_events"):
        return False
    rows = con.execute(
        """SELECT e.team, SUM(e.status='starting'), SUM(e.status='bench' AND e.prev_status='starting')
           FROM news_events e
           JOIN (SELECT event_key, MAX(id) AS id FROM news_events
                 WHERE sport='nba' AND source='nba_lineups' AND game_date=? AND matchup=? AND detected_ms<=?
                 GROUP BY event_key) l ON e.id=l.id
           GROUP BY e.team""", (g[0], g[1], now_ms)).fetchall()
    # At "confirmed" nba.com first benches everyone, then posts the starters
    # ~30 min later: keep the expected five through that gap (availability.blank_fix).
    return sum(1 for _, st, demoted in rows if (st or 0) >= 5 or (not st and (demoted or 0) >= 5)) >= 2


def _stat_word(stat: str) -> str:
    return {"points": "points", "rebounds": "rebounds", "assists": "assists", "threes": "threes",
            "pra": "pts+reb+ast", "steals": "steals", "blocks": "blocks"}.get(stat, stat)


STRATEGIES = {"game_model": game_model, "prop_model": prop_model}

STRATEGY_LABELS = {
    "game_model": "Game winner model",
    "prop_model": "Player prop model",
    "prop_model_learn": "Learning bets: props (tiny, smaller edges)",
    "game_model_learn": "Learning bets: games (tiny, smaller edges)",
}


def injured(con: sqlite3.Connection, player_name: str | None, now_ms: int, hours: float = 18) -> str | None:
    """Latest injury/lineup status for a player from the news watcher, if it
    says they may not play. The prop model doesn't read injury news, so a
    big "edge" on a player who is out is a trap, not an edge."""
    if not player_name or not _table_exists(con, "news_events"):
        return None
    # Baseline rows (the watcher's first read of the injury report) count too:
    # a player listed out before we started watching is still out.
    row = con.execute(
        "SELECT status FROM news_events WHERE player=? AND kind IN ('injury','lineup')"
        " AND detected_ms<=? AND detected_ms>=? ORDER BY detected_ms DESC LIMIT 1",
        (player_name, now_ms, now_ms - int(hours * 3600_000))).fetchone()
    if not row or not row[0]:
        return None
    st = str(row[0]).lower()
    if any(k in st for k in ("out", "doubtful", "questionable", "game time", "gtd", "inactive", "suspend")):
        return st
    return None
