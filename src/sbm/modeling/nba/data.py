"""NBA historical data: games, box scores, schedules and market prices.

Sources (all free, no account):

* hoopR / sportsdataverse (ESPN data republished daily on GitHub, 2002 to
  today): team box scores, player box scores, schedules (including games not
  yet played) and the raw ESPN game JSON, whose `pickcenter` block holds
  DraftKings opening and closing lines for recent seasons.
* kyleskom/NBA-Machine-Learning-Sports-Betting `Data/OddsData.sqlite`: one
  sportsbook's closing moneyline, spread and total per game, scraped from
  SportsbookReview, 2007-08 to January 2026. Provenance is a third party's
  scrape, so it is sanity-checked in `odds_quality_report` before use.
* Kalshi's public API (no key needed): every KXNBAGAME market since April 2025
  with 1-minute candles around tip-off (see `kalshi_history.py`).

Everything is cached under `data/model_cache/nba/` (git-ignored). Past seasons
are downloaded once; the current season is re-downloaded when older than
`max_age_hours`.

Season numbering follows ESPN: season 2026 = the 2025-26 season.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import httpx
import numpy as np
import pandas as pd

log = logging.getLogger(__name__)

HOOPR_DATA = "https://raw.githubusercontent.com/sportsdataverse/hoopR-nba-data/main/nba"
HOOPR_RAW = "https://raw.githubusercontent.com/sportsdataverse/hoopR-nba-raw/main/nba"
SBR_ODDS_URL = (
    "https://raw.githubusercontent.com/kyleskom/NBA-Machine-Learning-Sports-Betting/"
    "master/Data/OddsData.sqlite"
)

# ESPN team ids 1..30 are the NBA franchises (ids follow the franchise through
# relocations: 25 = Seattle SuperSonics -> Oklahoma City Thunder).
NBA_TEAM_IDS = set(range(1, 31))

# Full names used by the SportsbookReview scrape -> ESPN franchise id.
SBR_NAME_TO_ESPN_ID = {
    "Atlanta Hawks": 1, "Boston Celtics": 2, "New Orleans Pelicans": 3,
    "New Orleans Hornets": 3, "Chicago Bulls": 4, "Cleveland Cavaliers": 5,
    "Dallas Mavericks": 6, "Denver Nuggets": 7, "Detroit Pistons": 8,
    "Golden State Warriors": 9, "Houston Rockets": 10, "Indiana Pacers": 11,
    "LA Clippers": 12, "Los Angeles Clippers": 12, "Los Angeles Lakers": 13,
    "Miami Heat": 14, "Milwaukee Bucks": 15, "Minnesota Timberwolves": 16,
    "Brooklyn Nets": 17, "New Jersey Nets": 17, "New York Knicks": 18,
    "Orlando Magic": 19, "Philadelphia 76ers": 20, "Phoenix Suns": 21,
    "Portland Trail Blazers": 22, "Sacramento Kings": 23, "San Antonio Spurs": 24,
    "Oklahoma City Thunder": 25, "Seattle SuperSonics": 25, "Utah Jazz": 26,
    "Washington Wizards": 27, "Toronto Raptors": 28, "Memphis Grizzlies": 29,
    "Charlotte Bobcats": 30, "Charlotte Hornets": 30,
}

# Kalshi ticker team codes -> ESPN franchise id.
KALSHI_CODE_TO_ESPN_ID = {
    "ATL": 1, "BOS": 2, "NOP": 3, "CHI": 4, "CLE": 5, "DAL": 6, "DEN": 7,
    "DET": 8, "GSW": 9, "HOU": 10, "IND": 11, "LAC": 12, "LAL": 13, "MIA": 14,
    "MIL": 15, "MIN": 16, "BKN": 17, "NYK": 18, "ORL": 19, "PHI": 20,
    "PHX": 21, "POR": 22, "SAC": 23, "SAS": 24, "OKC": 25, "UTA": 26,
    "WAS": 27, "TOR": 28, "MEM": 29, "CHA": 30,
}


def cache_dir() -> Path:
    d = Path(os.environ.get("SBM_MODEL_CACHE", "data/model_cache")) / "nba"
    d.mkdir(parents=True, exist_ok=True)
    return d


def current_season(now: datetime | None = None) -> int:
    """ESPN season number for `now`: seasons start in October."""
    now = now or datetime.now(timezone.utc)
    return now.year + 1 if now.month >= 8 else now.year


def _client() -> httpx.Client:
    return httpx.Client(timeout=60, follow_redirects=True,
                        headers={"User-Agent": "sbm-model/0.1"})


def download(url: str, dest: Path, *, max_age_hours: float | None = None,
             client: httpx.Client | None = None) -> Path | None:
    """Download `url` to `dest` unless a fresh enough copy exists.
    Returns None on 404 (e.g. a season with no file yet)."""
    if dest.exists():
        if max_age_hours is None:
            return dest
        if time.time() - dest.stat().st_mtime < max_age_hours * 3600:
            return dest
    own = client is None
    client = client or _client()
    try:
        for attempt in range(4):
            try:
                r = client.get(url)
            except httpx.TransportError as e:
                log.warning("download %s failed (%s), retrying", url, e)
                time.sleep(2 * (attempt + 1))
                continue
            if r.status_code == 404:
                return None
            if r.status_code in (429, 500, 502, 503, 504):
                time.sleep(2 * (attempt + 1))
                continue
            r.raise_for_status()
            tmp = dest.with_suffix(dest.suffix + ".part")
            tmp.write_bytes(r.content)
            tmp.replace(dest)
            return dest
        raise RuntimeError(f"giving up on {url}")
    finally:
        if own:
            client.close()


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _season_file(kind: str, season: int, *,
                 max_age_hours: float = 6.0) -> Path | None:
    """kind: team_box | player_box | schedules."""
    cur = current_season()
    age = max_age_hours if season >= cur else None
    if kind == "schedules":
        url = f"{HOOPR_RAW}/schedules/parquet/nba_schedule_{season}.parquet"
    else:
        url = f"{HOOPR_DATA}/{kind}/parquet/{kind}_{season}.parquet"
    dest = cache_dir() / kind / f"{season}.parquet"
    dest.parent.mkdir(parents=True, exist_ok=True)
    return download(url, dest, max_age_hours=age)


# --------------------------------------------------------------------- games

TEAM_BOX_COLS = [
    "game_id", "season", "season_type", "game_date", "game_date_time", "team_id",
    "team_abbreviation", "team_display_name", "team_home_away", "team_score",
    "opponent_team_id", "opponent_team_score", "field_goals_made",
    "field_goals_attempted", "three_point_field_goals_made",
    "three_point_field_goals_attempted", "free_throws_made",
    "free_throws_attempted", "offensive_rebounds", "defensive_rebounds",
    "total_turnovers", "turnovers", "assists",
]


def espn_fill(season: int) -> tuple[pd.DataFrame, pd.DataFrame]:
    """(team_rows, player_rows) from ESPN for this season's finished games the
    hoopR mirror doesn't have yet (see espn_fill.py). Empty for past seasons or
    when ESPN can't be reached."""
    if season != current_season():
        return pd.DataFrame(), pd.DataFrame()
    try:
        from . import espn_fill as EF
        sp, tp = _season_file("schedules", season), _season_file("team_box", season)
        if sp is None:
            return pd.DataFrame(), pd.DataFrame()
        sch = pd.read_parquet(sp, columns=["game_id", "season", "season_type", "start_date", "home_id", "away_id"])
        sch["home_id"] = pd.to_numeric(sch.home_id, errors="coerce")
        sch["away_id"] = pd.to_numeric(sch.away_id, errors="coerce")
        sch = sch[sch.home_id.isin(NBA_TEAM_IDS) & sch.away_id.isin(NBA_TEAM_IDS)
                  & sch.season_type.isin([2, 3, 5])].copy()
        sch["tip_utc"] = pd.to_datetime(sch.start_date, utc=True)
        sch["game_id"] = sch.game_id.astype(int)
        have = set(pd.read_parquet(tp, columns=["game_id"]).game_id.astype(int)) if tp is not None else set()
        return EF.recent_games(season, have, sch)
    except Exception as e:  # never let the fill break the models
        log.warning("ESPN fill failed, using the mirror only: %s", e)
        return pd.DataFrame(), pd.DataFrame()


def _append_fill(df: pd.DataFrame, fill: pd.DataFrame, key: list[str]) -> pd.DataFrame:
    if fill is None or fill.empty:
        return df
    fill = fill[~fill.game_id.isin(set(df.game_id.astype(int)))]
    if fill.empty:
        return df
    return pd.concat([df, fill[[c for c in df.columns if c in fill.columns]]], ignore_index=True)


def load_team_box(seasons: list[int]) -> pd.DataFrame:
    frames = []
    for s in seasons:
        p = _season_file("team_box", s)
        if p is None:
            log.warning("no team box file for season %s", s)
            continue
        df = _append_fill(pd.read_parquet(p), espn_fill(s)[0], ["game_id", "team_id"])
        frames.append(df[[c for c in TEAM_BOX_COLS if c in df.columns]])
    tb = pd.concat(frames, ignore_index=True)
    tb = tb[tb.team_id.isin(NBA_TEAM_IDS) & tb.opponent_team_id.isin(NBA_TEAM_IDS)]
    # season_type: 2 regular season, 3 playoffs, 5 play-in. Others (1 pre-season,
    # 4 all-star) are dropped.
    tb = tb[tb.season_type.isin([2, 3, 5])]
    return tb.drop_duplicates(["game_id", "team_id"])


def load_schedule(seasons: list[int]) -> pd.DataFrame:
    frames = []
    for s in seasons:
        p = _season_file("schedules", s)
        if p is None:
            continue
        df = pd.read_parquet(p)
        t = espn_fill(s)[0]
        if not t.empty:  # games ESPN has finished but the mirror hasn't caught up on
            try:
                score = {(int(r.game_id), r.team_home_away): r.team_score for r in t.itertuples()}
                sel = df.game_id.astype(int).isin({k[0] for k in score})
                df = df.copy()
                df.loc[sel, "status_type_completed"] = True
                gid = df.loc[sel, "game_id"].astype(int)
                for side in ("home", "away"):
                    v = [score.get((g, side)) for g in gid]
                    df.loc[sel, f"{side}_score"] = [None if x is None else str(int(x)) for x in v] \
                        if df[f"{side}_score"].dtype.kind not in "fi" else v
            except Exception as e:
                log.warning("ESPN fill: couldn't mark finished games in the schedule: %s", e)
        frames.append(df[["game_id", "season", "season_type", "start_date", "neutral_site",
                          "status_type_completed", "home_id", "away_id",
                          "home_abbreviation", "away_abbreviation", "home_score",
                          "away_score", "notes_headline"]])
    sch = pd.concat(frames, ignore_index=True)
    sch["home_id"] = pd.to_numeric(sch.home_id, errors="coerce")
    sch["away_id"] = pd.to_numeric(sch.away_id, errors="coerce")
    sch = sch[sch.home_id.isin(NBA_TEAM_IDS) & sch.away_id.isin(NBA_TEAM_IDS)]
    sch = sch[sch.season_type.isin([2, 3, 5])]
    sch["tip_utc"] = pd.to_datetime(sch.start_date, utc=True)
    sch["game_id"] = sch.game_id.astype(int)
    return sch.drop_duplicates("game_id")


def load_games(seasons: list[int]) -> pd.DataFrame:
    """One row per completed game, home/away oriented, with the team box
    columns needed for possession-based ratings."""
    tb = load_team_box(seasons)
    tb = tb.copy()
    tb["tov"] = tb["total_turnovers"].where(tb["total_turnovers"].notna(), tb.get("turnovers"))
    # Possession estimate (Oliver): FGA - ORB + TOV + 0.44 * FTA
    tb["poss"] = (tb.field_goals_attempted - tb.offensive_rebounds + tb.tov
                  + 0.44 * tb.free_throws_attempted)
    keep = ["game_id", "team_id", "team_score", "poss", "field_goals_attempted",
            "three_point_field_goals_attempted", "free_throws_attempted",
            "offensive_rebounds", "defensive_rebounds", "tov"]
    home = tb[tb.team_home_away == "home"]
    away = tb[tb.team_home_away == "away"]
    meta = home[["game_id", "season", "season_type", "game_date", "game_date_time",
                 "team_id", "opponent_team_id"]].rename(
        columns={"team_id": "home_id", "opponent_team_id": "away_id"})
    g = meta.merge(home[keep].add_prefix("h_").rename(columns={"h_game_id": "game_id"}),
                   on="game_id")
    g = g.merge(away[keep].add_prefix("a_").rename(columns={"a_game_id": "game_id"}),
                on="game_id")
    g = g.drop(columns=["h_team_id", "a_team_id"])
    g = g.rename(columns={"h_team_score": "home_score", "a_team_score": "away_score"})
    g["tip_utc"] = pd.to_datetime(g.game_date_time, utc=True)
    g["date"] = pd.to_datetime(g.game_date).dt.date
    g = g.drop(columns=["game_date_time", "game_date"])
    g["home_win"] = (g.home_score > g.away_score).astype(int)
    g["margin"] = g.home_score - g.away_score
    g = g[(g.home_score > 0) & (g.away_score > 0)]

    sch = load_schedule(seasons)[["game_id", "neutral_site"]]
    g = g.merge(sch, on="game_id", how="left")
    g["neutral_site"] = g.neutral_site.fillna(False).astype(bool)
    return g.sort_values(["tip_utc", "game_id"]).reset_index(drop=True)


def load_upcoming(season: int | None = None) -> pd.DataFrame:
    """Scheduled games not yet completed in the current season."""
    season = season or current_season()
    sch = load_schedule([season])
    up = sch[~sch.status_type_completed.astype(bool)].copy()
    up["date"] = up.tip_utc.dt.tz_convert("America/New_York").dt.date
    return up.sort_values("tip_utc").reset_index(drop=True)


PLAYER_COLS = ["game_id", "season", "athlete_id", "athlete_display_name", "team_id",
               "minutes", "points", "field_goals_made", "field_goals_attempted",
               "free_throws_made", "free_throws_attempted", "offensive_rebounds",
               "defensive_rebounds", "assists", "steals", "blocks", "turnovers",
               "fouls", "plus_minus", "starter", "did_not_play"]


def load_player_box(seasons: list[int]) -> pd.DataFrame:
    frames = []
    for s in seasons:
        p = _season_file("player_box", s)
        if p is None:
            continue
        df = _append_fill(pd.read_parquet(p), espn_fill(s)[1], ["game_id", "athlete_id"])
        frames.append(df[[c for c in PLAYER_COLS if c in df.columns]])
    pb = pd.concat(frames, ignore_index=True)
    pb = pb[pb.team_id.isin(NBA_TEAM_IDS)]
    pb["minutes"] = pd.to_numeric(pb.minutes, errors="coerce").fillna(0.0)
    pb["plus_minus"] = pd.to_numeric(pb.plus_minus.astype(str).str.replace("+", "", regex=False),
                                     errors="coerce")
    return pb.drop_duplicates(["game_id", "athlete_id"])


# --------------------------------------------------------------- sportsbook odds

def load_sbr_odds(max_age_hours: float | None = 24 * 7) -> pd.DataFrame:
    """Closing lines from the SportsbookReview scrape, one row per game:
    date, home_id, away_id, ml_home, ml_away, spread_home, total."""
    path = download(SBR_ODDS_URL, cache_dir() / "sbr_odds.sqlite", max_age_hours=max_age_hours)
    con = sqlite3.connect(path)
    try:
        tables = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        # Prefer the cleaned "_new" tables; seasons after 2022-23 have one table each.
        chosen: dict[str, str] = {}
        for t in tables:
            m = re.search(r"(\d{4})-(\d{2})", t)
            if not m:
                continue
            key = m.group(0)
            if t.endswith("_new") or key not in chosen:
                if key in chosen and chosen[key].endswith("_new") and not t.endswith("_new"):
                    continue
                chosen[key] = t
        frames = []
        for key, t in sorted(chosen.items()):
            df = pd.read_sql_query(
                f'SELECT Date, Home, Away, OU, Spread, ML_Home, ML_Away FROM "{t}"', con)
            df["sbr_table"] = t
            frames.append(df)
    finally:
        con.close()
    odds = pd.concat(frames, ignore_index=True)
    odds["date"] = pd.to_datetime(odds.Date, errors="coerce").dt.date
    odds["home_id"] = odds.Home.map(SBR_NAME_TO_ESPN_ID)
    odds["away_id"] = odds.Away.map(SBR_NAME_TO_ESPN_ID)
    odds["ml_home"] = pd.to_numeric(odds.ML_Home, errors="coerce")
    odds["ml_away"] = pd.to_numeric(odds.ML_Away, errors="coerce")
    odds["total"] = pd.to_numeric(odds.OU, errors="coerce")
    # SBR "Spread" is the favourite's number as a positive value with the sign
    # oriented inconsistently between scrapes; we only use moneylines from this
    # source and keep the raw spread for reference.
    odds["spread_raw"] = pd.to_numeric(odds.Spread, errors="coerce")
    bad = odds.home_id.isna() | odds.away_id.isna() | odds.date.isna()
    if bad.any():
        log.warning("dropping %d SBR rows with unknown team or date", int(bad.sum()))
    odds = odds[~bad]
    odds = odds[["date", "home_id", "away_id", "ml_home", "ml_away", "total",
                 "spread_raw", "sbr_table"]]
    odds[["home_id", "away_id"]] = odds[["home_id", "away_id"]].astype(int)
    return odds.drop_duplicates(["date", "home_id", "away_id"], keep="last")


def _extract_json_value(text: str, key: str):
    i = text.find(f'"{key}"')
    if i < 0:
        return None
    j = text.find(":", i) + 1
    try:
        val, _ = json.JSONDecoder().raw_decode(text[j:].lstrip())
    except json.JSONDecodeError:
        return None
    return val


def _parse_pickcenter(game_id: int, pc: list) -> dict | None:
    """DraftKings (or first provider) moneyline open/close from ESPN JSON."""
    if not pc:
        return None
    pick = next((p for p in pc if "moneyline" in p), pc[0])
    out = {"game_id": game_id, "provider": pick.get("provider", {}).get("name")}
    ml = pick.get("moneyline") or {}

    def num(x):
        try:
            return float(str(x).replace("+", ""))
        except (TypeError, ValueError):
            return np.nan

    out["ml_home_close"] = num((ml.get("home", {}).get("close") or {}).get("odds"))
    out["ml_away_close"] = num((ml.get("away", {}).get("close") or {}).get("odds"))
    out["ml_home_open"] = num((ml.get("home", {}).get("open") or {}).get("odds"))
    out["ml_away_open"] = num((ml.get("away", {}).get("open") or {}).get("odds"))
    if np.isnan(out["ml_home_close"]):
        out["ml_home_close"] = num(pick.get("homeTeamOdds", {}).get("moneyLine"))
        out["ml_away_close"] = num(pick.get("awayTeamOdds", {}).get("moneyLine"))
    out["spread_home_close"] = num(pick.get("spread"))
    out["total_close"] = num(pick.get("overUnder"))
    return out


def load_espn_odds(game_ids: list[int], *, workers: int = 8) -> pd.DataFrame:
    """ESPN pickcenter lines per game, fetched with HTTP range requests (the
    block sits in the first ~60 KB of each ~400 KB game file). Cached per
    game, including misses, so re-runs only fetch new games."""
    store = cache_dir() / "espn_odds.parquet"
    have = pd.read_parquet(store) if store.exists() else pd.DataFrame(columns=["game_id"])
    todo = sorted(set(int(g) for g in game_ids) - set(have.game_id.astype(int)))
    if todo:
        log.info("fetching ESPN odds for %d games", len(todo))

        def one(gid: int) -> dict:
            url = f"{HOOPR_RAW}/json/raw/{gid}.json"
            with _client() as c:
                for attempt in range(4):
                    try:
                        r = c.get(url, headers={"Range": "bytes=0-250000"})
                    except httpx.TransportError:
                        time.sleep(1 + attempt)
                        continue
                    if r.status_code in (200, 206):
                        pc = _extract_json_value(r.text, "pickcenter")
                        parsed = _parse_pickcenter(gid, pc) if pc else None
                        return parsed or {"game_id": gid, "provider": None}
                    if r.status_code == 404:
                        return {"game_id": gid, "provider": None}
                    time.sleep(1 + attempt)
            return {"game_id": gid, "provider": "ERROR"}

        rows = []
        with ThreadPoolExecutor(workers) as ex:
            for i, row in enumerate(ex.map(one, todo)):
                rows.append(row)
                if (i + 1) % 500 == 0:
                    log.info("  %d/%d", i + 1, len(todo))
        new = pd.DataFrame(rows)
        new = new[new.provider != "ERROR"]
        have = pd.concat([have, new], ignore_index=True).drop_duplicates("game_id", keep="last")
        have.to_parquet(store, index=False)
    have["game_id"] = have.game_id.astype(int)
    return have[have.game_id.isin(set(int(g) for g in game_ids))]


def load_espn_officials(game_ids: list[int], *, workers: int = 8) -> pd.DataFrame:
    """Referee crew per game (game_id, ref, order) from the ESPN game file's
    gameInfo.officials, which sits in the first ~40 KB. Cached per game,
    misses included (a game with no officials yet is retried next time)."""
    store = cache_dir() / "espn_officials.parquet"
    have = pd.read_parquet(store) if store.exists() else pd.DataFrame(columns=["game_id", "ref", "order"])
    todo = sorted(set(int(g) for g in game_ids) - set(have.game_id.astype(int)))
    if todo:
        log.info("fetching ESPN officials for %d games", len(todo))

        def one(gid: int) -> list[dict]:
            url = f"{HOOPR_RAW}/json/raw/{gid}.json"
            with _client() as c:
                for attempt in range(4):
                    try:
                        r = c.get(url, headers={"Range": "bytes=0-120000"})
                    except httpx.TransportError:
                        time.sleep(1 + attempt)
                        continue
                    if r.status_code in (200, 206):
                        offs = _extract_json_value(r.text, "officials") or []
                        out = [{"game_id": gid, "ref": o.get("displayName") or o.get("fullName"),
                                "order": o.get("order")} for o in offs if isinstance(o, dict)]
                        return out or [{"game_id": gid, "ref": None, "order": None}]
                    if r.status_code == 404:
                        return [{"game_id": gid, "ref": None, "order": None}]
                    time.sleep(1 + attempt)
            return []

        rows = []
        with ThreadPoolExecutor(workers) as ex:
            for i, rs in enumerate(ex.map(one, todo)):
                rows += rs
                if (i + 1) % 500 == 0:
                    log.info("  %d/%d", i + 1, len(todo))
        new = pd.DataFrame(rows, columns=["game_id", "ref", "order"])
        # keep misses only for past seasons' games; recent ones may get refs later
        have = pd.concat([have, new], ignore_index=True).drop_duplicates(["game_id", "ref"], keep="last")
        have.to_parquet(store, index=False)
    have["game_id"] = have.game_id.astype(int)
    return have[have.game_id.isin(set(int(g) for g in game_ids)) & have.ref.notna()]


# --------------------------------------------------------------- Kalshi prices

_MONTHS = {m: i for i, m in enumerate(
    ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"], 1)}


def parse_kalshi_game_event(event_ticker: str) -> tuple | None:
    """'KXNBAGAME-26JUN13NYKSAS' -> (date(2026,6,13), away_id, home_id)."""
    try:
        code = event_ticker.split("-")[1]
        yy, mon, dd, teams = int(code[:2]), code[2:5], int(code[5:7]), code[7:]
        away, home = teams[:3], teams[3:6]
        from datetime import date
        d = date(2000 + yy, _MONTHS[mon], dd)
    except (IndexError, KeyError, ValueError):
        return None
    a, h = KALSHI_CODE_TO_ESPN_ID.get(away), KALSHI_CODE_TO_ESPN_ID.get(home)
    if a is None or h is None:
        return None
    return d, a, h


def kalshi_game_markets(games: pd.DataFrame, series: str = "KXNBAGAME") -> pd.DataFrame:
    """Kalshi moneyline markets joined to ESPN games. One row per market with
    game_id, the team the market pays out on (`team_id`) and `is_home`."""
    from ..kalshi_history import list_series_markets

    mk = list_series_markets(series)
    parsed = mk.event_ticker.map(parse_kalshi_game_event)
    mk = mk[parsed.notna()].copy()
    parsed = parsed[parsed.notna()]
    mk["date"] = [p[0] for p in parsed]
    mk["away_id"] = [p[1] for p in parsed]
    mk["home_id"] = [p[2] for p in parsed]
    mk["team_id"] = mk.ticker.str.split("-").str[-1].map(KALSHI_CODE_TO_ESPN_ID)
    mk = mk[mk.team_id.notna()]
    mk["team_id"] = mk.team_id.astype(int)
    mk["is_home"] = mk.team_id == mk.home_id
    lookup = {(r.date, r.home_id, r.away_id): (r.game_id, r.tip_utc)
              for r in games[["game_id", "date", "home_id", "away_id", "tip_utc"]].itertuples()}

    def match(row):
        # Kalshi dates are US dates; ESPN's can differ for late games, so try +-1 day.
        for shift in (0, -1, 1):
            hit = lookup.get((row.date + pd.Timedelta(days=shift), row.home_id, row.away_id))
            if hit:
                return hit
        return (None, pd.NaT)

    hits = [match(r) for r in mk.itertuples()]
    mk["game_id"] = [h[0] for h in hits]
    mk["tip_utc"] = pd.to_datetime([h[1] for h in hits], utc=True)
    out = mk
    return out
