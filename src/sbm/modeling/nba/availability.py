"""Who is playing tonight, from the news tracker's injury and lineup feeds.

The news watcher (``sbm news run``) stores every change it sees in
``news_events``. Two of its sources describe tonight's availability:

  nba_injury_report  the league's official injury report (every 15 min):
                     out / doubtful / questionable / probable / available,
                     plus "removed" when a player drops off the report
  nba_lineups        nba.com's daily lineups: starting / bench / inactive,
                     expected until ~30 min before tip, then confirmed

The latest event per player is his current status. This module turns that
into, per upcoming game and team, the set of our (ESPN) athlete ids expected
to sit and the expected starters, which the prop and game models then use in
place of "who played last game".

How a status maps to "plays":
  out, doubtful, inactive       -> sits (doubtful players play ~5% of the time)
  questionable                  -> plays (most do; the model can't do halves)
  probable, available, removed  -> plays
A lineup "inactive" beats the injury report (it's later and final).
"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass, field

import pandas as pd

from .data import KALSHI_CODE_TO_ESPN_ID
from .prop_markets import norm_name

log = logging.getLogger(__name__)

SITS = {"out", "doubtful", "inactive"}
SOURCES = ("nba_injury_report", "nba_lineups")


def read_news_status(con: sqlite3.Connection, game_dates: list[str]) -> pd.DataFrame:
    """Latest status per (source, player) for the given ET game dates.
    Columns: source, game_date, team, player, player_id, status, detail, detected_ms."""
    try:
        q = f"""
            SELECT e.source, e.game_date, e.team, e.player, e.player_id, e.status, e.detail,
                   e.detected_ms, e.kind, e.event_key, e.matchup, e.prev_status
            FROM news_events e
            JOIN (SELECT source, event_key, MAX(id) AS id FROM news_events
                  WHERE sport='nba' AND source IN ({','.join('?' * len(SOURCES))})
                    AND game_date IN ({','.join('?' * len(game_dates))})
                  GROUP BY source, event_key) l ON e.id = l.id"""
        df = pd.read_sql_query(q, con, params=[*SOURCES, *game_dates])
    except Exception as e:  # no news tables on this database
        log.warning("no injury/lineup news available: %s", e)
        return pd.DataFrame(columns=["source", "game_date", "team", "player", "player_id", "status",
                                     "detail", "detected_ms", "kind", "event_key", "matchup", "prev_status"])
    if df.empty:
        return df
    # injury report keys end in the team when the team column was too long; recover it
    rep = df.source == "nba_injury_report"
    df.loc[rep & df.team.isna(), "team"] = df.loc[rep & df.team.isna(), "event_key"].str.split("|").str[2]
    return df


@dataclass
class TeamAvailability:
    report_in: bool = False                      # official report submitted for this game
    lineup_known: bool = False                   # nba.com has a starting five for this team
    sits: set = field(default_factory=set)       # ESPN athlete ids expected to sit
    starters: set = field(default_factory=set)   # ESPN athlete ids expected to start
    listed: set = field(default_factory=set)     # ids nba.com lists as starting or bench tonight
    statuses: dict = field(default_factory=dict)  # athlete id -> raw status (for display)
    unmatched: list = field(default_factory=list)  # names we couldn't find on the roster


def _match(name: str, roster: pd.DataFrame) -> int | None:
    """roster: athlete_id, nname (normalised name). Exact name, then a
    unique last-name match."""
    n = norm_name(name)
    hit = roster[roster.nname == n]
    if len(hit) == 1:
        return int(hit.athlete_id.iloc[0])
    last = n.split()[-1] if n else ""
    hit = roster[roster.nname.str.split().str[-1] == last]
    if len(hit) == 1:
        return int(hit.athlete_id.iloc[0])
    return None


def team_availability(news: pd.DataFrame, games: pd.DataFrame, rosters: pd.DataFrame
                      ) -> dict[tuple[int, int], TeamAvailability]:
    """news: read_news_status() output. games: upcoming games with game_id,
    home_id, away_id, tip_utc. rosters: athlete_id, team_id, athlete_display_name
    for each team's current roster. Returns {(game_id, team_id): TeamAvailability}."""
    out: dict[tuple[int, int], TeamAvailability] = {}
    if news is None or news.empty or games.empty:
        return out
    news = news.copy()
    news["team_id"] = news.team.map(KALSHI_CODE_TO_ESPN_ID)
    news = news[news.team_id.notna()]
    news["team_id"] = news.team_id.astype(int)
    rosters = rosters.assign(nname=rosters.athlete_display_name.map(norm_name))
    code = {v: k for k, v in KALSHI_CODE_TO_ESPN_ID.items()}
    et_date = games.tip_utc.dt.tz_convert("America/New_York").dt.strftime("%Y-%m-%d")
    for g, gd in zip(games.itertuples(), et_date):
        for tid in (int(g.home_id), int(g.away_id)):
            a = TeamAvailability()
            nt = news[(news.team_id == tid) & (news.game_date == gd)]
            roster = rosters[rosters.team_id == tid]
            rep = nt[nt.source == "nba_injury_report"]
            team_rows = rep[rep.player.isna()]
            matchup = f"{code.get(int(g.away_id))}@{code.get(int(g.home_id))}"
            game_listed = ((news.source == "nba_injury_report") & (news.game_date == gd)
                           & (news.matchup == matchup)).any()
            # The game is on the report and this team isn't "not yet submitted".
            # A team with nobody injured has no player rows at all.
            a.report_in = bool(game_listed and not (team_rows.status == "not_submitted").any())
            for r in rep[rep.player.notna()].itertuples():
                aid = _match(r.player, roster)
                if aid is None:
                    a.unmatched.append(r.player)
                    continue
                a.statuses[aid] = r.status
                if r.status in SITS:
                    a.sits.add(aid)
            lu = blank_fix(nt[nt.source == "nba_lineups"])
            for r in lu[lu.player.notna()].itertuples():
                aid = _match(r.player, roster)
                if aid is None:
                    continue
                if r.status == "inactive":
                    a.sits.add(aid)
                    a.statuses[aid] = "inactive"
                elif r.status == "starting":
                    a.starters.add(aid)
                    a.listed.add(aid)
                    a.sits.discard(aid)  # in the starting five beats an older "out"
                elif r.status == "bench":
                    a.listed.add(aid)
            a.lineup_known = len(a.starters) >= 5
            if a.report_in or a.lineup_known:
                out[(int(g.game_id), tid)] = a
            if a.unmatched:
                log.info("availability: unmatched names for team %s: %s", tid, ", ".join(a.unmatched))
    return out


def blank_fix(lu: pd.DataFrame) -> pd.DataFrame:
    """nba.com's switch from "expected" to "confirmed" first lists every
    player on the bench, then posts the real starters ~30 min later (seen on
    every game Dec 4-7). For a team whose latest rows have no starter, treat
    the players just moved from starting to bench as still starting.
    lu: latest nba_lineups rows (one per player) with status, prev_status, team."""
    if lu.empty or "prev_status" not in lu:
        return lu
    lu = lu.copy()
    for team, g in lu.groupby("team"):
        if (g.status == "starting").any():
            continue
        back = g.index[(g.status == "bench") & (g.prev_status == "starting")]
        if len(back) >= 5:
            lu.loc[back, "status"] = "starting"
    return lu


def season_rosters(box: pd.DataFrame, seasons: int = 2) -> pd.DataFrame:
    """Everyone who appeared in a box score (played or not) in the last
    `seasons` seasons, on the team he appeared for most recently. Broader than
    the last game's box: injured players drop out of box scores after a game
    or two, and their names still have to match the injury report and lineups."""
    recent = box[box.season >= box.season.max() - (seasons - 1)]
    order = "tip_utc" if "tip_utc" in recent else "game_id"
    return recent.sort_values(order).groupby("athlete_id", as_index=False).last()[
        ["athlete_id", "team_id", "athlete_display_name"]]


def load_availability(db_path, games: pd.DataFrame, rosters: pd.DataFrame
                      ) -> dict[tuple[int, int], TeamAvailability]:
    """Convenience wrapper: read the news tables from the logger database."""
    if games.empty:
        return {}
    dates = sorted(set(games.tip_utc.dt.tz_convert("America/New_York").dt.strftime("%Y-%m-%d")))
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    except Exception as e:
        log.warning("can't open %s for injury news: %s", db_path, e)
        return {}
    try:
        news = read_news_status(con, dates)
    finally:
        con.close()
    av = team_availability(news, games, rosters)
    log.info("availability: injury report in for %d of %d team-games, lineups for %d",
             sum(a.report_in for a in av.values()), 2 * len(games),
             sum(a.lineup_known for a in av.values()))
    return av
