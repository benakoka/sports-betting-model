"""ESPN game summary: an independent box score and play-by-play to cross-check
Kalshi's feed (Kalshi settles player props on ESPN / the league's numbers).

site.api.espn.com is reachable from sbm-1 (the news watcher uses it) but not
from the cloud sandbox, so the parsers are tested on archived summary JSON
(hoopR-nba-raw stores ESPN summary responses verbatim).
"""

from __future__ import annotations

from datetime import datetime

from ..news.names import name_key
from ..news.teams import team_tricode
from .parse import Play, player_line

SCOREBOARD_URL = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard"
SUMMARY_URL = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/summary"

# ESPN box score keys -> Kalshi player_stats keys (so player_line() normalises both).
_BOX_KEYS = {
    "minutes": "minutes",
    "points": "points",
    "rebounds": "rebounds",
    "assists": "assists",
    "turnovers": "turnovers",
    "steals": "steals",
    "blocks": "blocks",
    "fouls": "personal_fouls",
}


def _int(v) -> int:
    try:
        return int(str(v).strip() or 0)
    except ValueError:
        return 0


def _made_att(v) -> tuple[int, int]:
    a, _, b = str(v or "0-0").partition("-")
    return _int(a), _int(b)


def scoreboard_games(data: dict) -> dict[tuple[str, str], str]:
    """(away tricode, home tricode) -> ESPN event id."""
    out = {}
    for ev in data.get("events") or []:
        comp = (ev.get("competitions") or [{}])[0]
        side = {}
        for c in comp.get("competitors") or []:
            side[c.get("homeAway")] = team_tricode((c.get("team") or {}).get("abbreviation"))
        if side.get("away") and side.get("home"):
            out[(side["away"], side["home"])] = str(ev.get("id"))
    return out


def summary_state(data: dict) -> dict:
    comp = (((data.get("header") or {}).get("competitions")) or [{}])[0]
    st = comp.get("status") or {}
    scores = {}
    for c in comp.get("competitors") or []:
        scores[c.get("homeAway")] = _int(c.get("score"))
    return {
        "status": ((st.get("type") or {}).get("state")),  # pre | in | post
        "period": st.get("period"),
        "clock": st.get("displayClock"),
        "away_score": scores.get("away"),
        "home_score": scores.get("home"),
    }


def summary_box(data: dict) -> list[dict]:
    """One dict per player who has a stat line: espn_id, name, short_name, team, starter, line."""
    out = []
    for team_block in (data.get("boxscore") or {}).get("players") or []:
        team = team_tricode((team_block.get("team") or {}).get("abbreviation"))
        for s in team_block.get("statistics") or []:
            keys = s.get("keys") or []
            for a in s.get("athletes") or []:
                stats = a.get("stats") or []
                if not stats or a.get("didNotPlay"):
                    continue
                d = dict(zip(keys, stats))
                raw = {k2: _int(d.get(k1)) for k1, k2 in _BOX_KEYS.items()}
                raw["field_goals_made"], raw["field_goals_attempted"] = _made_att(
                    d.get("fieldGoalsMade-fieldGoalsAttempted"))
                raw["three_points_made"], raw["three_points_attempted"] = _made_att(
                    d.get("threePointFieldGoalsMade-threePointFieldGoalsAttempted"))
                raw["free_throws_made"], _ = _made_att(d.get("freeThrowsMade-freeThrowsAttempted"))
                raw["starter"] = bool(a.get("starter"))
                ath = a.get("athlete") or {}
                out.append({
                    "espn_id": str(ath.get("id")),
                    "name": ath.get("displayName"),
                    "team": team,
                    "line": player_line(raw),
                })
    return out


def _iso_ms(v: str | None) -> int | None:
    if not v:
        return None
    try:
        return int(datetime.fromisoformat(v.replace("Z", "+00:00")).timestamp() * 1000)
    except ValueError:
        return None


def summary_plays(data: dict, team_by_espn_id: dict[str, str] | None = None) -> list[Play]:
    team_by_espn_id = team_by_espn_id or {}
    out = []
    for p in data.get("plays") or []:
        if p.get("id") is None:
            continue
        tid = str((p.get("team") or {}).get("id") or "")
        out.append(Play(
            play_id=str(p["id"]),
            seq=_int(p.get("sequenceNumber")),
            period=(p.get("period") or {}).get("number"),
            clock=(p.get("clock") or {}).get("displayValue"),
            event_type=(p.get("type") or {}).get("text", "").replace("\n", " ") or None,
            team_id=team_by_espn_id.get(tid, tid or None),
            description=(p.get("text") or "").replace("\n", " ") or None,
            away_score=p.get("awayScore"),
            home_score=p.get("homeScore"),
            wall_ms=_iso_ms(p.get("wallclock")),
            player=None,
        ))
    return out


def espn_team_ids(data: dict) -> dict[str, str]:
    out = {}
    for t in (data.get("boxscore") or {}).get("teams") or []:
        team = t.get("team") or {}
        tri = team_tricode(team.get("abbreviation"))
        if team.get("id") and tri:
            out[str(team["id"])] = tri
    return out


def match_players(espn_rows: list[dict], kalshi_names: dict[str, tuple[str, str | None]]) -> dict[str, str]:
    """espn_id -> Kalshi player id, by normalised name (team must agree when known)."""
    by_key: dict[str, list[tuple[str, str | None]]] = {}
    for pid, (nm, team) in kalshi_names.items():
        by_key.setdefault(name_key(nm), []).append((pid, team))
    out = {}
    for r in espn_rows:
        cands = by_key.get(name_key(r["name"])) or []
        if len(cands) > 1:
            cands = [c for c in cands if c[1] in (None, r["team"])]
        if len(cands) == 1:
            out[r["espn_id"]] = cands[0][0]
    return out
