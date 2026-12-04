"""Fill the gap between the hoopR mirror and last night's games.

The hoopR mirror on GitHub republishes ESPN box scores, but it lags ESPN by
one to three days. Without the missing games the models' ratings, rotations,
rest days and back-to-back flags are stale, which is exactly when a team on
the second night of a back-to-back gets mispriced.

ESPN's own summary endpoint has the same data minutes after the final buzzer.
It is reachable from sbm-1 (not from the cloud sandbox), so this module:

  1. finds this season's games that tipped over 3 hours ago and that the
     mirror doesn't have yet,
  2. fetches ESPN's summary for each (cached on disk once final),
  3. converts it to the mirror's own team_box / player_box columns (the mirror
     is built from the same JSON, so the rows line up field for field).

The loaders in data.py append these rows only for game ids the mirror lacks,
so the mirror always wins once it catches up. If ESPN can't be reached, the
fill is skipped and everything works as before.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone

import httpx
import pandas as pd

log = logging.getLogger(__name__)

SUMMARY_URL = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/summary"


def _num(v):
    try:
        return float(str(v).replace("+", "").strip())
    except (TypeError, ValueError):
        return None


def _made_att(v) -> tuple[float | None, float | None]:
    a, sep, b = str(v or "").partition("-")
    return (_num(a), _num(b)) if sep else (None, None)


def _header(data: dict) -> dict | None:
    comp = (((data.get("header") or {}).get("competitions")) or [None])[0]
    if not comp:
        return None
    st = ((comp.get("status") or {}).get("type") or {})
    teams = {}
    for c in comp.get("competitors") or []:
        teams[c.get("homeAway")] = {"id": int(c["id"]), "score": _num(c.get("score"))}
    if set(teams) != {"home", "away"}:
        return None
    season = (data.get("header") or {}).get("season") or {}
    return {"game_id": int(comp["id"]), "date": comp.get("date"), "completed": bool(st.get("completed")),
            "season": season.get("year"), "season_type": season.get("type"),
            "neutral_site": bool(comp.get("neutralSite")), "teams": teams}


def is_final(data: dict) -> bool:
    h = _header(data)
    return bool(h and h["completed"])


def team_rows(data: dict) -> list[dict]:
    """Rows in hoopR team_box columns (the ones load_team_box uses)."""
    h = _header(data)
    if not h:
        return []
    tip = pd.Timestamp(h["date"]).tz_convert("America/New_York")  # as the mirror stores it
    side_of = {v["id"]: k for k, v in h["teams"].items()}
    out = []
    for t in (data.get("boxscore") or {}).get("teams") or []:
        tid = int((t.get("team") or {}).get("id"))
        side = side_of.get(tid)
        if side is None:
            continue
        other = "away" if side == "home" else "home"
        s = {x.get("name"): x.get("displayValue") for x in t.get("statistics") or []}
        fgm, fga = _made_att(s.get("fieldGoalsMade-fieldGoalsAttempted"))
        tpm, tpa = _made_att(s.get("threePointFieldGoalsMade-threePointFieldGoalsAttempted"))
        ftm, fta = _made_att(s.get("freeThrowsMade-freeThrowsAttempted"))
        out.append({
            "game_id": h["game_id"], "season": h["season"], "season_type": h["season_type"],
            "game_date": tip.date(), "game_date_time": tip,
            "team_id": tid, "team_abbreviation": (t.get("team") or {}).get("abbreviation"),
            "team_display_name": (t.get("team") or {}).get("displayName"),
            "team_home_away": side, "team_score": h["teams"][side]["score"],
            "opponent_team_id": h["teams"][other]["id"], "opponent_team_score": h["teams"][other]["score"],
            "field_goals_made": fgm, "field_goals_attempted": fga,
            "three_point_field_goals_made": tpm, "three_point_field_goals_attempted": tpa,
            "free_throws_made": ftm, "free_throws_attempted": fta,
            "offensive_rebounds": _num(s.get("offensiveRebounds")),
            "defensive_rebounds": _num(s.get("defensiveRebounds")),
            "total_turnovers": _num(s.get("totalTurnovers")), "turnovers": _num(s.get("turnovers")),
            "assists": _num(s.get("assists")),
        })
    return out


_PLAYER_KEYS = {"minutes": "minutes", "points": "points", "rebounds": "rebounds", "assists": "assists",
                "turnovers": "turnovers", "steals": "steals", "blocks": "blocks",
                "offensiveRebounds": "offensive_rebounds", "defensiveRebounds": "defensive_rebounds",
                "fouls": "fouls", "plusMinus": "plus_minus"}


def player_rows(data: dict) -> list[dict]:
    """Rows in hoopR player_box columns (the ones the models use), including
    players who didn't play (did_not_play / active flags as ESPN gives them)."""
    h = _header(data)
    if not h:
        return []
    tip = pd.Timestamp(h["date"]).tz_convert("America/New_York")  # as the mirror stores it
    side_of = {v["id"]: k for k, v in h["teams"].items()}
    out = []
    for blk in (data.get("boxscore") or {}).get("players") or []:
        tid = int((blk.get("team") or {}).get("id"))
        side = side_of.get(tid)
        if side is None:
            continue
        other = "away" if side == "home" else "home"
        for s in blk.get("statistics") or []:
            keys = s.get("keys") or []
            for a in s.get("athletes") or []:
                ath = a.get("athlete") or {}
                d = dict(zip(keys, a.get("stats") or []))
                row = {
                    "game_id": h["game_id"], "season": h["season"], "season_type": h["season_type"],
                    "game_date": tip.date(), "game_date_time": tip,
                    "athlete_id": int(ath["id"]), "athlete_display_name": ath.get("displayName"),
                    "athlete_jersey": ath.get("jersey"),
                    "athlete_position_abbreviation": (ath.get("position") or {}).get("abbreviation"),
                    "team_id": tid, "opponent_team_id": h["teams"][other]["id"], "home_away": side,
                    "team_score": h["teams"][side]["score"], "opponent_team_score": h["teams"][other]["score"],
                    "starter": bool(a.get("starter")), "did_not_play": bool(a.get("didNotPlay")),
                    "active": bool(a.get("active")), "ejected": bool(a.get("ejected")),
                    "reason": a.get("reason"),
                }
                for k, col in _PLAYER_KEYS.items():
                    row[col] = _num(d.get(k)) if d else None
                for k, (mc, ac) in {
                    "fieldGoalsMade-fieldGoalsAttempted": ("field_goals_made", "field_goals_attempted"),
                    "threePointFieldGoalsMade-threePointFieldGoalsAttempted":
                        ("three_point_field_goals_made", "three_point_field_goals_attempted"),
                    "freeThrowsMade-freeThrowsAttempted": ("free_throws_made", "free_throws_attempted"),
                }.items():
                    row[mc], row[ac] = _made_att(d.get(k)) if d else (None, None)
                out.append(row)
    return out


# ----------------------------------------------------------------- fetching

def _cache_dir():
    from .data import cache_dir
    d = cache_dir() / "espn_fill"
    d.mkdir(parents=True, exist_ok=True)
    return d


def fetch_summary(game_id: int, client: httpx.Client) -> dict | None:
    """Final games are cached forever; anything else is refetched next time."""
    path = _cache_dir() / f"{game_id}.json"
    if path.exists():
        try:
            return json.loads(path.read_text())
        except ValueError:
            path.unlink(missing_ok=True)
    try:
        r = client.get(SUMMARY_URL, params={"event": game_id})
    except httpx.HTTPError as e:
        log.info("ESPN summary %s unreachable: %s", game_id, e)
        return None
    if r.status_code != 200:
        log.info("ESPN summary %s: HTTP %s", game_id, r.status_code)
        return None
    data = r.json()
    if is_final(data):
        tmp = path.with_suffix(".part")
        tmp.write_text(json.dumps(data))
        tmp.replace(path)
    return data


_memo: dict = {}


def recent_games(season: int, have_ids: set[int], schedule: pd.DataFrame,
                 now: datetime | None = None) -> tuple[pd.DataFrame, pd.DataFrame]:
    """(team_rows, player_rows) for this season's finished games missing from
    the mirror. Empty frames when disabled (SBM_ESPN_FILL=0), when ESPN can't be
    reached, or when nothing is missing."""
    empty = (pd.DataFrame(), pd.DataFrame())
    if os.environ.get("SBM_ESPN_FILL", "1") == "0":
        return empty
    now = pd.Timestamp(now or datetime.now(timezone.utc))
    sch = schedule[(schedule.season == season) & (schedule.tip_utc < now - pd.Timedelta(hours=3))
                   & (schedule.tip_utc > now - pd.Timedelta(days=14))]
    todo = sorted(set(sch.game_id.astype(int)) - have_ids)
    if not todo:
        return empty
    key = (season, tuple(todo))
    if key in _memo:
        return _memo[key]
    teams, players, ok = [], [], 0
    with httpx.Client(timeout=20, follow_redirects=True, headers={"User-Agent": "sbm-model/0.1"}) as c:
        for gid in todo:
            data = fetch_summary(gid, c)
            if data is None:
                if ok == 0:  # first one failed: ESPN unreachable from here, don't hammer it
                    log.info("ESPN fill skipped (can't reach ESPN); models use the mirror only")
                    break
                continue
            if not is_final(data):
                continue
            t, p = team_rows(data), player_rows(data)
            if len(t) == 2 and p:
                teams += t
                players += p
                ok += 1
    if ok:
        log.info("ESPN fill: %d finished games the mirror doesn't have yet", ok)
    res = (pd.DataFrame(teams), pd.DataFrame(players))
    _memo[key] = res
    return res
