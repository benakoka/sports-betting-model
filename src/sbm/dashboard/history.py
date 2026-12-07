"""Recent games for a bet's player or team: the "last 5 games" bars in the app.

Two sources, newest wins:
  * the prop model's cached season box scores (hoopR/ESPN parquet under
    data/model_cache/nba/, refreshed by the paper service's prediction runs);
    read only, never downloaded from here.
  * the live feed's Kalshi box scores (live_player_stats / live_games), which
    cover the last few nights before the parquet mirror catches up.
"""

from __future__ import annotations

import logging
import os
import re
import sqlite3
import threading
import unicodedata
from datetime import date, datetime, timezone
from pathlib import Path

from . import data

log = logging.getLogger(__name__)

# ESPN abbreviations -> Kalshi's.
ESPN_CODE = {"GS": "GSW", "NY": "NYK", "SA": "SAS", "NO": "NOP", "UTAH": "UTA", "WSH": "WAS"}
STATS = ("points", "rebounds", "assists", "threes", "steals", "blocks", "pra", "double_double", "triple_double")
_MON = {m: i for i, m in enumerate("JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split(), 1)}
_lock = threading.Lock()
_cache: dict[str, tuple[float, object]] = {}


def norm_name(name: str | None) -> str:
    """'Nikola Jokić Jr.' -> 'nikola jokic' (same rule as the prop model)."""
    s = unicodedata.normalize("NFKD", str(name or "")).encode("ascii", "ignore").decode()
    s = re.sub(r"[.'`’,-]", " ", s.lower())
    s = re.sub(r"\b(jr|sr|ii|iii|iv|v)\b", " ", s)
    return " ".join(s.split())


def cache_dir() -> Path:
    return Path(os.environ.get("SBM_MODEL_CACHE", "data/model_cache")) / "nba"


def _season(now: datetime | None = None) -> int:
    now = now or datetime.now(timezone.utc)
    return now.year + 1 if now.month >= 8 else now.year


def _parquet(kind: str):
    """This season's cached box score table, re-read only when the file changes."""
    path = cache_dir() / kind / f"{_season()}.parquet"
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return None
    with _lock:
        hit = _cache.get(kind)
        if hit and hit[0] == mtime:
            return hit[1]
    try:
        import pandas as pd

        cols = (["game_date", "athlete_display_name", "team_abbreviation", "opponent_team_abbreviation", "minutes",
                 "did_not_play", "points", "rebounds", "assists", "three_point_field_goals_made", "steals", "blocks"]
                if kind == "player_box" else
                ["game_date", "team_abbreviation", "opponent_team_abbreviation", "team_score", "opponent_team_score"])
        df = pd.read_parquet(path, columns=cols)
        if kind == "player_box":
            df = df.assign(nn=df.athlete_display_name.map(norm_name))
    except Exception as e:  # a half-written download or missing column: no history, not an error page
        log.warning("reading %s failed: %s", path, e)
        return None
    with _lock:
        _cache[kind] = (mtime, df)
    return df


def _key_date(game_key: str | None) -> str | None:
    m = re.match(r"(\d{2})([A-Z]{3})(\d{2})", game_key or "")
    if not m or m.group(2) not in _MON:
        return None
    return f"20{m.group(1)}-{_MON[m.group(2)]:02d}-{m.group(3)}"


def _code(c: str | None) -> str:
    c = (c or "").upper()
    return ESPN_CODE.get(c, c)


def stat_value(row: dict, stat: str) -> float | None:
    """One game's number for a prop stat. Doubles count the categories at 10+."""
    if stat == "pra":
        parts = [row.get("points"), row.get("rebounds"), row.get("assists")]
        return None if any(v is None for v in parts) else sum(parts)
    if stat in ("double_double", "triple_double"):
        return sum(1 for k in ("points", "rebounds", "assists", "steals", "blocks") if (row.get(k) or 0) >= 10)
    v = row.get(stat)
    return None if v is None else v


def player_games(con: sqlite3.Connection, name: str | None, player_id: str | None, stat: str,
                 n: int = 5, before: str | None = None) -> list[dict]:
    """The player's last `n` games played: [{date, opp, value}], oldest first.
    `before` (YYYY-MM-DD) keeps only games before that day."""
    if stat not in STATS:
        return []
    games: dict[str, dict] = {}
    df = _parquet("player_box")
    nn = norm_name(name)
    if df is not None and nn:
        rows = df[(df.nn == nn) & (~df.did_not_play.fillna(False).astype(bool))]
        for r in rows.to_dict("records"):
            if not r.get("minutes"):
                continue
            d = str(r["game_date"])[:10]
            row = {"points": r["points"], "rebounds": r["rebounds"], "assists": r["assists"],
                   "threes": r["three_point_field_goals_made"], "steals": r["steals"], "blocks": r["blocks"]}
            games[d] = {"date": d, "opp": _code(r["opponent_team_abbreviation"]), "row": row}
    if player_id and data.table_exists(con, "live_player_stats"):
        for r in con.execute(
                "SELECT s.*, g.status AS game_status, g.away AS g_away, g.home AS g_home FROM live_player_stats s"
                " LEFT JOIN live_games g ON g.game_key = s.game_key"
                " WHERE s.source='kalshi' AND s.player_id=?", (player_id,)):
            r = dict(r)
            if (r.get("game_status") or "") not in ("closed", "complete", "final") or not r.get("minutes"):
                continue
            d = _key_date(r["game_key"])
            if not d:
                continue
            away, home = r.get("g_away") or r["game_key"][7:10], r.get("g_home") or r["game_key"][10:13]
            team = (r.get("team") or "").upper()
            opp = home if team == away else away if team == home else ""
            games[d] = {"date": d, "opp": opp, "row": r}
    out = []
    for d in sorted(games):
        if before and d >= before:
            continue
        v = stat_value(games[d]["row"], stat)
        if v is not None:
            out.append({"date": d, "opp": games[d]["opp"], "value": float(v)})
    return out[-n:]


def player_game_value(con: sqlite3.Connection, name: str | None, player_id: str | None, stat: str,
                      day: str | None) -> float | None:
    """The player's final number for one game day (settled bets), if we have it."""
    if not day:
        return None
    g = [x for x in player_games(con, name, player_id, stat, n=400) if x["date"] == day]
    return g[-1]["value"] if g else None


def team_games(con: sqlite3.Connection, code: str | None, n: int = 5) -> list[dict]:
    """The team's last `n` results: [{date, opp, value (margin), score}], oldest first."""
    code = (code or "").upper()
    if not code:
        return []
    games: dict[str, dict] = {}
    df = _parquet("team_box")
    if df is not None:
        for r in df[df.team_abbreviation.map(_code) == code].to_dict("records"):
            if r.get("team_score") is None or r.get("opponent_team_score") is None:
                continue
            d = str(r["game_date"])[:10]
            games[d] = {"date": d, "opp": _code(r["opponent_team_abbreviation"]),
                        "value": float(r["team_score"] - r["opponent_team_score"]),
                        "score": f"{int(r['team_score'])}–{int(r['opponent_team_score'])}"}
    if data.table_exists(con, "live_games"):
        for r in con.execute("SELECT * FROM live_games WHERE (away=? OR home=?) AND status IN ('closed','complete','final')",
                             (code, code)):
            r = dict(r)
            d = _key_date(r.get("game_key"))
            if not d or r.get("away_score") is None:
                continue
            us, them = (r["home_score"], r["away_score"]) if r["home"] == code else (r["away_score"], r["home_score"])
            games[d] = {"date": d, "opp": r["away"] if r["home"] == code else r["home"],
                        "value": float(us - them), "score": f"{us}–{them}"}
    today = date.today().isoformat()
    return [games[d] for d in sorted(games) if d <= today][-n:]
