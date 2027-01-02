"""Extra inputs for the player prop model, in groups that can be switched on
one at a time so each is backtested on its own (Dec 2026, Ben: "check on all
those new metrics historically ... whichever ones are actually good").

Every feature is leak-free: built only from games that finished before the
one predicted (per-entity series shifted one game, or cumulative sums minus
the current game). Small samples are shrunk toward a neutral prior.

Groups
  rotation  how the coach uses minutes: starters' share of team minutes,
            rotation size, how much starters' minutes move in blowouts and in
            close games (team-level, shrunk), the player's minutes volatility
  fouls     the player's fouls per minute and how often he reaches 5 fouls
            (foul trouble caps minutes)
  wowy      teammate-specific usage shifts ("with or without you"): for each
            rotation teammate out tonight, how this player's minutes, usage
            and per-minute stats moved in past games that teammate missed,
            shrunk hard toward zero, summed over tonight's absences
  shots     stabler shooting/opportunity measures from the box score:
            3-point attempt rate, shrunk 3P% / FT% / FG%, expected threes,
            rebound share of available misses, offensive/defensive rebound
            rates, assist share of teammates' made shots, and both teams' miss
            volume (rebound chances). True tracking data (potential assists,
            rebound chances) lives on nba.com, which this sandbox can't reach;
            these are box-score proxies for the same ideas
  refs      the referee crew's free-throw, foul and pace tendencies (each
            official shrunk toward the league, crew averaged)
  defense   the opponent's points allowed per possession and how much of its
            blocks + steals production is missing tonight
  travel    back-to-backs, games in the last 5 days, miles travelled since
            the last game, time zones crossed, altitude, for both teams
  lines     the game's win probability, blowout risk and total (sportsbook
            close in the backtest)
"""

from __future__ import annotations

import math

import numpy as np
import pandas as pd

from .data import KALSHI_CODE_TO_ESPN_ID

GROUPS = ("rotation", "fouls", "wowy", "shots", "refs", "defense", "travel", "lines")

# arena (lat, lon, standard UTC offset)
_ARENAS = {
    "ATL": (33.757, -84.396, -5), "BOS": (42.366, -71.062, -5), "NOP": (29.949, -90.082, -6),
    "CHI": (41.881, -87.674, -6), "CLE": (41.497, -81.688, -5), "DAL": (32.790, -96.810, -6),
    "DEN": (39.749, -105.008, -7), "DET": (42.341, -83.055, -5), "GSW": (37.768, -122.388, -8),
    "HOU": (29.751, -95.362, -6), "IND": (39.764, -86.156, -5), "LAC": (33.945, -118.341, -8),
    "LAL": (34.043, -118.267, -8), "MIA": (25.781, -80.188, -5), "MIL": (43.045, -87.917, -6),
    "MIN": (44.980, -93.276, -6), "BKN": (40.683, -73.976, -5), "NYK": (40.751, -73.993, -5),
    "ORL": (28.539, -81.384, -5), "PHI": (39.901, -75.172, -5), "PHX": (33.446, -112.071, -7),
    "POR": (45.532, -122.667, -8), "SAC": (38.580, -121.500, -8), "SAS": (29.427, -98.438, -6),
    "OKC": (35.463, -97.515, -6), "UTA": (40.768, -111.901, -7), "WAS": (38.898, -77.021, -5),
    "TOR": (43.643, -79.379, -5), "MEM": (35.138, -90.051, -6), "CHA": (35.225, -80.839, -5),
}
ARENA = {KALSHI_CODE_TO_ESPN_ID[k]: v for k, v in _ARENAS.items()}
ALTITUDE_TEAMS = {KALSHI_CODE_TO_ESPN_ID["DEN"], KALSHI_CODE_TO_ESPN_ID["UTA"]}

WOWY_STATS = ("points", "rebounds", "assists", "threes", "usg")


def _shift_ewm(g, col, hl):
    return g[col].transform(lambda s: s.shift(1).ewm(halflife=hl, ignore_na=True).mean())


def _miles(a, b):
    (la1, lo1, _), (la2, lo2, _) = a, b
    p1, p2 = math.radians(la1), math.radians(la2)
    dl = math.radians(lo2 - lo1)
    c = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 3958.8 * 2 * math.asin(min(1.0, math.sqrt(c)))


# ------------------------------------------------------------------ groups

def _team_games(b: pd.DataFrame) -> pd.DataFrame:
    """One row per team-game with totals from played rows."""
    pl = b[b.played]
    t = pl.groupby(["game_id", "team_id"], as_index=False).agg(
        mins=("minutes", "sum"), fga=("fga", "sum"), fgm=("fgm", "sum"), fta=("fta", "sum"),
        tov=("tov", "sum"), pts=("points", "sum"), pf=("pf", "sum"), oreb=("oreb", "sum"),
        n_rot=("minutes", lambda m: float((m >= 10).sum())),
        start_min=("minutes", lambda m: float(m[pl.loc[m.index, "starter"]].sum())))
    meta = b.drop_duplicates(["game_id", "team_id"])[
        ["game_id", "team_id", "opponent_team_id", "tip_utc", "is_home", "team_score",
         "opponent_team_score"] + (["upcoming"] if "upcoming" in b else [])]
    t = meta.merge(t, on=["game_id", "team_id"], how="left")
    t["poss"] = t.fga - t.oreb.fillna(0) + t.tov + 0.44 * t.fta
    opp = t[["game_id", "team_id", "pts", "poss", "fga", "fgm"]].rename(
        columns={"team_id": "opponent_team_id", "pts": "opp_pts", "poss": "opp_poss",
                 "fga": "opp_fga", "fgm": "opp_fgm"})
    t = t.merge(opp, on=["game_id", "opponent_team_id"], how="left")
    t["margin"] = (pd.to_numeric(t.team_score, errors="coerce")
                   - pd.to_numeric(t.opponent_team_score, errors="coerce")).abs()
    if "upcoming" in t:
        up = t.upcoming.fillna(False).astype(bool)
        t.loc[up, ["margin", "mins", "start_min", "n_rot", "pts", "poss", "opp_pts", "opp_poss",
                   "fga", "fgm", "opp_fga", "opp_fgm", "pf", "fta"]] = np.nan
    return t.sort_values(["tip_utc", "game_id"]).reset_index(drop=True)


def _rotation(b: pd.DataFrame, t: pd.DataFrame) -> pd.DataFrame:
    t = t.copy()
    g = t.groupby("team_id")
    t["start_share"] = t.start_min / t.mins.where(t.mins > 0)
    t["team_start_share"] = _shift_ewm(g, "start_share", 10)
    t["team_rot_size"] = _shift_ewm(g, "n_rot", 10)
    # Starter minutes per starter vs the team's own norm, in blowouts / close games.
    t["st_avg"] = t.start_min / 5
    t["st_norm"] = _shift_ewm(g, "st_avg", 15)
    dev = t.st_avg - t.st_norm
    for name, mask, prior in (("blowout", t.margin >= 18, 6.0), ("close", t.margin <= 5, 8.0)):
        d = dev.where(mask)
        t["_d"] = d.fillna(0.0)
        t["_n"] = d.notna().astype(float)
        g = t.groupby("team_id")
        cs = g._d.cumsum() - t._d
        cn = g._n.cumsum() - t._n
        t[f"coach_{name}_min"] = cs / (cn + prior)
    feat = t[["game_id", "team_id", "team_start_share", "team_rot_size", "coach_blowout_min",
              "coach_close_min"]]
    b = b.merge(feat, on=["game_id", "team_id"], how="left")
    b = b.sort_values(["athlete_id", "tip_utc"]).reset_index(drop=True)
    pm = b.minutes.where(b.played)
    b["_pm"] = pm
    b["min_sd10"] = b.groupby("athlete_id")._pm.transform(
        lambda s: s.shift(1).rolling(10, min_periods=3).std())
    return b.drop(columns=["_pm"])


def _fouls(b: pd.DataFrame) -> pd.DataFrame:
    b = b.sort_values(["athlete_id", "tip_utc"]).reset_index(drop=True)
    g = b.groupby("athlete_id")
    b["_pf"] = b.pf.where(b.played)
    b["_pm"] = b.minutes.where(b.played)
    b["_f5"] = (b.pf >= 5).astype(float).where(b.played)
    num = g._pf.transform(lambda s: s.shift(1).ewm(halflife=15, ignore_na=True).mean())
    den = g._pm.transform(lambda s: s.shift(1).ewm(halflife=15, ignore_na=True).mean())
    b["pf_rate"] = num / den.clip(lower=1)
    b["foul5_share"] = g._f5.transform(lambda s: s.shift(1).ewm(halflife=20, ignore_na=True).mean())
    return b.drop(columns=["_pf", "_pm", "_f5"])


def _wowy(b: pd.DataFrame, *, prior_min: float = 240.0, prior_games: float = 6.0) -> pd.DataFrame:
    """With-or-without-you residuals per (player, absent teammate)."""
    b = b.copy()
    b["usg"] = b.fga + 0.44 * b.fta + b.tov
    b["_usg_rate"] = b.rate_fga_25 + 0.44 * b.rate_fta_25 + b.rate_tov_25
    rot = b.min_ewm10.fillna(0) >= 12
    absent = b[rot & ~b.played][["game_id", "team_id", "athlete_id"]].rename(columns={"athlete_id": "mate"})
    present = b[b.played & b.min_ewm10.notna()].copy()
    rcols = {"points": "rate_points_25", "rebounds": "rate_rebounds_25", "assists": "rate_assists_25",
             "threes": "rate_threes_25", "usg": "_usg_rate"}
    for s, rc in rcols.items():
        present[f"_r_{s}"] = (present[s] - present[rc].fillna(0) * present.minutes)
    present["_r_min"] = present.minutes - present.min_ewm10
    keep = ["game_id", "team_id", "athlete_id", "tip_utc", "minutes", "_r_min"] + [f"_r_{s}" for s in rcols]
    pairs = present[keep].merge(absent, on=["game_id", "team_id"])
    pairs = pairs[pairs.athlete_id != pairs.mate].sort_values(["tip_utc", "game_id"])
    g = pairs.groupby(["athlete_id", "mate"])
    cm = g.minutes.cumsum() - pairs.minutes
    cn = g.cumcount().astype(float)
    out = pairs[["game_id", "athlete_id"]].copy()
    for s in rcols:
        out[f"wowy_{s}"] = (g[f"_r_{s}"].cumsum() - pairs[f"_r_{s}"]) / (cm + prior_min)
    out["wowy_min"] = (g._r_min.cumsum() - pairs._r_min) / (cn + prior_games)
    out["wowy_n"] = cn.clip(upper=20)
    agg = out.groupby(["game_id", "athlete_id"]).agg(
        **{c: (c, "sum") for c in out.columns if c.startswith("wowy_")})
    b = b.merge(agg.reset_index(), on=["game_id", "athlete_id"], how="left")
    for c in agg.columns:
        b[c] = b[c].fillna(0.0)
    return b.drop(columns=["_usg_rate"])


def _shots(b: pd.DataFrame, t: pd.DataFrame) -> pd.DataFrame:
    t = t.copy()
    t["miss"] = t.fga - t.fgm
    t["opp_miss"] = t.opp_fga - t.opp_fgm
    g = t.groupby("team_id")
    t["team_miss_ewm"] = _shift_ewm(g, "miss", 10)
    tm = t[["game_id", "team_id", "miss", "opp_miss", "fgm", "team_miss_ewm"]]
    opp_ewm = t[["game_id", "team_id", "team_miss_ewm"]].rename(
        columns={"team_id": "opponent_team_id", "team_miss_ewm": "opp_miss_ewm"})
    b = b.merge(tm.rename(columns={"miss": "_tmiss", "opp_miss": "_omiss", "fgm": "_tfgm"}),
                on=["game_id", "team_id"], how="left").merge(opp_ewm, on=["game_id", "opponent_team_id"], how="left")
    b = b.sort_values(["athlete_id", "tip_utc"]).reset_index(drop=True)
    g = b.groupby("athlete_id")
    on = b.minutes / 48
    b["_chances"] = ((b._tmiss + b._omiss) * on).where(b.played)
    b["_reb"] = b.rebounds.where(b.played)
    b["_mates_fgm"] = ((b._tfgm - b.fgm) * on).where(b.played)
    b["_ast"] = b.assists.where(b.played)
    b["reb_share"] = (g._reb.transform(lambda s: s.shift(1).ewm(halflife=15, ignore_na=True).mean())
                      / g._chances.transform(lambda s: s.shift(1).ewm(halflife=15, ignore_na=True).mean()).clip(lower=0.5))
    b["ast_share"] = (g._ast.transform(lambda s: s.shift(1).ewm(halflife=15, ignore_na=True).mean())
                      / g._mates_fgm.transform(lambda s: s.shift(1).ewm(halflife=15, ignore_na=True).mean()).clip(lower=0.5))
    # shrunk shooting percentages from career-to-date attempts
    for made, att, prior_p, prior_n, name in (("threes", "fg3a", 0.355, 250.0, "p3"),
                                              ("ftm", "fta", 0.77, 100.0, "pft"),
                                              ("fgm", "fga", 0.46, 200.0, "pfg")):
        mk = b[made].where(b.played, 0.0)
        at = b[att].where(b.played, 0.0)
        cmk = mk.groupby(b.athlete_id).cumsum() - mk
        cat = at.groupby(b.athlete_id).cumsum() - at
        b[f"{name}_shrunk"] = (cmk + prior_p * prior_n) / (cat + prior_n)
    b["exp3_rate"] = b.rate_fg3a_25 * b.p3_shrunk
    b = b.drop(columns=[c for c in b.columns if c.startswith("_")])
    return b


def _refs(b: pd.DataFrame, t: pd.DataFrame, officials: pd.DataFrame | None,
          prior_games: float = 40.0) -> pd.DataFrame:
    cols = ["ref_fta", "ref_pf", "ref_pace", "ref_known"]
    if officials is None or officials.empty:
        for c in cols:
            b[c] = np.nan
        b["ref_known"] = 0.0
        return b
    gm = t.groupby("game_id").agg(tip_utc=("tip_utc", "first"), fta=("fta", "sum"),
                                  pf=("pf", "sum"), poss=("poss", "sum")).reset_index()
    gm = gm.sort_values("tip_utc").reset_index(drop=True)
    for c in ("fta", "pf", "poss"):
        lg = gm[c].shift(1).ewm(halflife=400, ignore_na=True).mean()
        gm[f"_res_{c}"] = gm[c] - lg
    o = officials[["game_id", "ref"]].dropna().drop_duplicates()
    o = o.merge(gm, on="game_id", how="inner").sort_values(["tip_utc", "game_id"])
    g = o.groupby("ref")
    n = g.cumcount().astype(float)
    feats = {}
    for c, name in (("fta", "ref_fta"), ("pf", "ref_pf"), ("poss", "ref_pace")):
        r = o[f"_res_{c}"].fillna(0.0)
        feats[name] = (r.groupby(o.ref).cumsum() - r) / (n + prior_games)
    o = o.assign(**feats)
    crew = o.groupby("game_id")[list(feats)].mean().reset_index()
    crew["ref_known"] = 1.0
    b = b.merge(crew, on="game_id", how="left")
    b["ref_known"] = b.ref_known.fillna(0.0)
    return b


def _defense(b: pd.DataFrame, t: pd.DataFrame) -> pd.DataFrame:
    t = t.copy()
    t["drtg"] = t.opp_pts / t.opp_poss.where(t.opp_poss > 40) * 100
    t["drtg_ewm"] = _shift_ewm(t.groupby("team_id"), "drtg", 15)
    # league norm from earlier games only (the row before may be the other
    # side of this same game, so take the value at the game's first row)
    t["lg_drtg"] = (t.drtg.shift(1).ewm(halflife=600, ignore_na=True).mean()
                    .groupby(t.game_id).transform("first"))
    d = t[["game_id", "team_id", "drtg_ewm", "lg_drtg"]].rename(columns={"team_id": "opponent_team_id"})
    b = b.merge(d, on=["game_id", "opponent_team_id"], how="left")
    b["opp_drtg_rel"] = b.drtg_ewm / b.lg_drtg
    b = b.drop(columns=["drtg_ewm", "lg_drtg"])
    rot = b.min_ewm10.fillna(0).where(b.min_ewm10 >= 12, 0.0)
    prod = rot * (b.rate_blocks_25.fillna(0) + b.rate_steals_25.fillna(0))
    b["_p"] = prod
    b["_o"] = prod * (~b.played)
    g = b.groupby(["game_id", "team_id"])
    tbl = pd.DataFrame({"game_id": b.game_id, "opponent_team_id": b.team_id,
                        "opp_miss_stocks": g._o.transform("sum") / g._p.transform("sum").clip(lower=1e-6)}
                       ).drop_duplicates(["game_id", "opponent_team_id"])
    b = b.merge(tbl, on=["game_id", "opponent_team_id"], how="left")
    return b.drop(columns=["_p", "_o"])


def _travel(b: pd.DataFrame, t: pd.DataFrame) -> pd.DataFrame:
    t = t[["game_id", "team_id", "opponent_team_id", "tip_utc", "is_home"]].copy()
    t["host"] = np.where(t.is_home == 1, t.team_id, t.opponent_team_id)
    t = t.sort_values(["team_id", "tip_utc"]).reset_index(drop=True)
    rows = []
    for _, g in t.groupby("team_id", sort=False):
        prev_host, prev_tip, tips, road = None, None, [], 0
        for r in g.itertuples(index=False):
            here = ARENA.get(r.host)
            rest = (r.tip_utc - prev_tip).total_seconds() / 86400 if prev_tip is not None else 10.0
            miles = _miles(ARENA[prev_host], here) if prev_host in ARENA and here else 0.0
            tz = (here[2] - ARENA[prev_host][2]) if prev_host in ARENA and here else 0
            n5 = sum(1 for x in tips if (r.tip_utc - x).total_seconds() < 5 * 86400)
            road = road + 1 if r.is_home == 0 else 0
            rows.append({"game_id": r.game_id, "team_id": r.team_id, "b2b": float(rest < 1.6),
                         "games_5d": float(n5), "travel_mi": miles if rest < 6 else 0.0,
                         "tz_shift": float(tz) if rest < 6 else 0.0, "road_trip": float(road),
                         "altitude": float(r.host in ALTITUDE_TEAMS and r.is_home == 0)})
            prev_host, prev_tip = r.host, r.tip_utc
            tips.append(r.tip_utc)
    tr = pd.DataFrame(rows)
    b = b.merge(tr, on=["game_id", "team_id"], how="left")
    o = tr[["game_id", "team_id", "b2b", "travel_mi", "games_5d"]].rename(
        columns={"team_id": "opponent_team_id", "b2b": "opp_b2b", "travel_mi": "opp_travel_mi",
                 "games_5d": "opp_games_5d"})
    return b.merge(o, on=["game_id", "opponent_team_id"], how="left")


def add_extra_features(b: pd.DataFrame, groups: tuple[str, ...] = GROUPS,
                       officials: pd.DataFrame | None = None,
                       everyone: pd.DataFrame | None = None) -> pd.DataFrame:
    """b = output of props.build_features (+ add_matchup_features). `everyone`:
    all player-games, when b holds only some athletes (team totals need them)."""
    b = b.copy()
    t = _team_games(b if everyone is None else everyone)
    if "rotation" in groups:
        b = _rotation(b, t)
    if "fouls" in groups:
        b = _fouls(b)
    if "wowy" in groups:
        b = _wowy(b)
    if "shots" in groups:
        b = _shots(b, t)
    if "refs" in groups:
        b = _refs(b, t, officials)
    if "defense" in groups:
        b = _defense(b, t)
    if "travel" in groups:
        b = _travel(b, t)
    return b.sort_values(["tip_utc", "game_id", "athlete_id"]).reset_index(drop=True)


# ------------------------------------------------------- feature lists

def min_features(group: str) -> list[str]:
    return {
        "rotation": ["team_start_share", "team_rot_size", "coach_blowout_min", "coach_close_min", "min_sd10"],
        "fouls": ["pf_rate", "foul5_share"],
        "wowy": ["wowy_min", "wowy_usg", "wowy_n"],
        "shots": [],
        "refs": ["ref_pf", "ref_pace", "ref_known"],
        "defense": [],
        "travel": ["b2b", "games_5d", "travel_mi", "tz_shift", "road_trip", "altitude", "opp_b2b"],
        "lines": ["team_win_p", "blowout_risk", "game_total"],
    }[group]


def stat_features(group: str, stat: str) -> list[str]:
    comps = {"points": ["points"], "rebounds": ["rebounds"], "assists": ["assists"], "threes": ["threes"],
             "steals": [], "blocks": [], "pra": ["points", "rebounds", "assists"]}[stat]
    if group == "rotation":
        return ["team_start_share", "coach_blowout_min", "min_sd10"]
    if group == "fouls":
        return ["pf_rate", "foul5_share"]
    if group == "wowy":
        return ["wowy_min", "wowy_usg", "wowy_n"] + [f"wowy_{c}" for c in comps]
    if group == "shots":
        f = []
        if stat in ("points", "pra", "threes"):
            f += ["rate_fg3a_25", "rate_fg3a_5", "p3_shrunk", "exp3_rate", "pft_shrunk", "pfg_shrunk"]
        if stat in ("rebounds", "pra"):
            f += ["reb_share", "rate_oreb_25", "rate_dreb_25", "team_miss_ewm", "opp_miss_ewm"]
        if stat in ("assists", "pra"):
            f += ["ast_share"]
        if stat in ("steals", "blocks"):
            f += ["opp_miss_ewm"]
        return f
    if group == "refs":
        return ["ref_fta", "ref_pf", "ref_pace", "ref_known"]
    if group == "defense":
        return ["opp_drtg_rel", "opp_miss_stocks"]
    if group == "travel":
        return ["b2b", "games_5d", "travel_mi", "tz_shift", "altitude", "opp_b2b", "opp_travel_mi"]
    if group == "lines":
        return ["team_win_p", "blowout_risk", "game_total"]
    raise ValueError(group)
