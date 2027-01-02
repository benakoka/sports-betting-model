"""NBA player prop projections: minutes x per-minute rates x matchup, turned
into P(stat >= N) for Kalshi's threshold markets.

Every feature for a player-game is built from games that finished earlier
(the rows are shifted by one game per player), so walk-forward evaluation
never sees the game it predicts.

Model per stat:
  1. Expected minutes (gradient boosting on recent minutes, starts, rest,
     how many rotation teammates sat out their last game).
  2. Expected stat = boosted Poisson regression on minutes projection,
     the player's recent per-minute rates (short and long memory), the
     opponent's allowance for that stat, both teams' pace and home/away.
  3. A negative binomial distribution around that mean, whose dispersion is
     fitted per stat on the training rows (variance = a*mu + b*mu^2), gives
     P(X >= N) for any threshold.

"Oracle" variant: the same model also given who actually started and how
many minutes of rotation teammates were missing that night. It is not
usable live as such; it measures how much late lineup and injury news is
worth, i.e. the most this approach could gain from a faster injury feed.
"""

from __future__ import annotations

import logging

import numpy as np
import pandas as pd
from scipy import stats as sps

from .data import NBA_TEAM_IDS, _season_file

log = logging.getLogger(__name__)

MODEL_NAME = "nba_props_nb"
MODEL_VERSION = "0.2.0"  # 0.2: + shot/rebound/assist measures and teammate with/without (Dec 2026)

# stat -> box score columns summed
STAT_COLS = {
    "points": ("points",),
    "rebounds": ("rebounds",),
    "assists": ("assists",),
    "threes": ("threes",),
    "steals": ("steals",),
    "blocks": ("blocks",),
    "pra": ("points", "rebounds", "assists"),
}
BASE_STATS = ["points", "rebounds", "assists", "threes", "steals", "blocks", "fga", "fta", "tov",
              "fgm", "fg3a", "ftm", "oreb", "dreb", "pf"]

BOX_COLS = ["game_id", "season", "season_type", "game_date_time", "athlete_id",
            "athlete_display_name", "athlete_jersey", "athlete_position_abbreviation",
            "team_id", "opponent_team_id", "home_away", "minutes", "points", "rebounds",
            "assists", "three_point_field_goals_made", "steals", "blocks",
            "field_goals_attempted", "free_throws_attempted", "turnovers", "starter",
            "field_goals_made", "three_point_field_goals_attempted", "free_throws_made",
            "offensive_rebounds", "defensive_rebounds", "fouls",
            "did_not_play", "reason", "active", "team_score", "opponent_team_score"]


def load_box(seasons: list[int]) -> pd.DataFrame:
    frames = []
    for s in seasons:
        p = _season_file("player_box", s)
        if p is None:
            continue
        from .data import _append_fill, espn_fill
        df = _append_fill(pd.read_parquet(p), espn_fill(s)[1], ["game_id", "athlete_id"])
        frames.append(df[[c for c in BOX_COLS if c in df.columns]])
    b = pd.concat(frames, ignore_index=True)
    b = b[b.team_id.isin(NBA_TEAM_IDS) & b.opponent_team_id.isin(NBA_TEAM_IDS)]
    b = b[b.season_type.isin([2, 3, 5])]
    b = b.rename(columns={"three_point_field_goals_made": "threes", "field_goals_attempted": "fga",
                          "free_throws_attempted": "fta", "turnovers": "tov",
                          "field_goals_made": "fgm", "three_point_field_goals_attempted": "fg3a",
                          "free_throws_made": "ftm", "offensive_rebounds": "oreb",
                          "defensive_rebounds": "dreb", "fouls": "pf"})
    for c in ["minutes"] + BASE_STATS:
        b[c] = pd.to_numeric(b[c], errors="coerce").fillna(0.0)
    b["tip_utc"] = pd.to_datetime(b.game_date_time, utc=True)
    b["starter"] = b.starter.fillna(False).astype(bool)
    b["played"] = b.minutes > 0
    b["is_home"] = (b.home_away == "home").astype(int)
    b = b.drop_duplicates(["game_id", "athlete_id"])
    return b.sort_values(["tip_utc", "game_id"]).reset_index(drop=True)


def add_missing_absences(b: pd.DataFrame, *, window: int = 10) -> pd.DataFrame:
    """ESPN's box score (and so the hoopR mirror) usually has no row at all
    for a player who sat with an injury: about 13 of 15 roster players appear.
    Without a row the absence is invisible, so "teammate out" features miss
    most absences, and a player's recent rates from games a star sat look like
    his normal role.

    This adds a did-not-play row (played=False, stats 0, `synth`=True) for
    every player who played for the team within its last `window` games and
    has no row in this team game, until he appears again (for any team).
    Uses only earlier games, so it never leaks the future."""
    b = b.copy()
    b["synth"] = False
    tg = (b[["game_id", "team_id", "tip_utc", "season", "season_type", "opponent_team_id",
             "home_away", "is_home"]].drop_duplicates(["game_id", "team_id"])
          .sort_values(["tip_utc", "game_id"]))
    played = b[b.played][["game_id", "team_id", "athlete_id"]]
    rows_by_tg = b.groupby(["game_id", "team_id"]).athlete_id.agg(set).to_dict()
    played_by_tg = played.groupby(["game_id", "team_id"]).athlete_id.agg(set).to_dict()
    info = b.sort_values("tip_utc").groupby("athlete_id")[
        ["athlete_display_name", "athlete_jersey", "athlete_position_abbreviation"]].last()
    last_team: dict[int, int] = {}            # athlete -> team of his latest row
    recent: dict[int, dict[int, int]] = {}     # team -> {athlete: team-game index last played}
    n_games: dict[int, int] = {}
    new_rows = []
    for r in tg.itertuples(index=False):
        key = (r.game_id, r.team_id)
        idx = n_games.get(r.team_id, 0)
        present = rows_by_tg.get(key, set())
        rec = recent.setdefault(r.team_id, {})
        for aid, last_idx in list(rec.items()):
            if idx - last_idx > window or last_team.get(aid) != r.team_id:
                rec.pop(aid)
                continue
            if aid not in present:
                new_rows.append({"game_id": r.game_id, "team_id": r.team_id, "athlete_id": aid,
                                 "tip_utc": r.tip_utc, "season": r.season, "season_type": r.season_type,
                                 "opponent_team_id": r.opponent_team_id, "home_away": r.home_away,
                                 "is_home": r.is_home})
        for aid in present:
            last_team[aid] = r.team_id
        for aid in played_by_tg.get(key, ()):
            rec[aid] = idx
        n_games[r.team_id] = idx + 1
    if not new_rows:
        return b
    add = pd.DataFrame(new_rows)
    add = add.join(info, on="athlete_id")
    add["game_date_time"] = add.tip_utc
    for c in ["minutes"] + BASE_STATS:
        add[c] = 0.0
    add["starter"] = False
    add["played"] = False
    add["did_not_play"] = True
    add["synth"] = True
    for c in ("team_score", "opponent_team_score"):
        if c in b:
            add = add.merge(b[["game_id", "team_id", c]].drop_duplicates(["game_id", "team_id"]),
                            on=["game_id", "team_id"], how="left")
    out = pd.concat([b, add[[c for c in b.columns if c in add.columns]]], ignore_index=True)
    out["synth"] = out.synth.fillna(False).astype(bool)
    # A player traded mid-week can get a synthetic row for his old team in a game
    # he actually played for the other side: keep the real row.
    out = out.sort_values("synth").drop_duplicates(["game_id", "athlete_id"], keep="first")
    return out.sort_values(["tip_utc", "game_id"]).reset_index(drop=True)


# ----------------------------------------------------------------- features

def _team_game_table(b: pd.DataFrame) -> pd.DataFrame:
    """Per team-game totals: possessions and stats, plus the opponent's."""
    t = b.groupby(["game_id", "team_id"], as_index=False).agg(
        tip_utc=("tip_utc", "first"), season=("season", "first"),
        opp_id=("opponent_team_id", "first"), mins=("minutes", "sum"),
        **{f"t_{s}": (s, "sum") for s in BASE_STATS})
    t["poss"] = t.t_fga + 0.44 * t.t_fta + t.t_tov  # ORB not in our columns; fine for a pace index
    t["poss48"] = t.poss / (t.mins.clip(lower=200) / 5) * 48
    opp = t[["game_id", "team_id"] + [f"t_{s}" for s in BASE_STATS] + ["poss48"]].rename(
        columns={"team_id": "opp_id", **{f"t_{s}": f"allowed_{s}" for s in BASE_STATS},
                 "poss48": "opp_poss48"})
    t = t.merge(opp, on=["game_id", "opp_id"], how="left")
    return t.sort_values(["tip_utc", "game_id"]).reset_index(drop=True)


def _ewm_shift(g: pd.core.groupby.DataFrameGroupBy, col: str, hl: float) -> pd.Series:
    return g[col].transform(lambda s: s.shift(1).ewm(halflife=hl, ignore_na=True).mean())


def build_features(b: pd.DataFrame, only: set | None = None) -> pd.DataFrame:
    """One row per player-game (including DNPs, flagged by `played`).

    `only`: keep just these athletes' rows once the team tables (which need
    everyone) are built. Rows of games where every listed player is in `only`
    come out exactly the same, for a fraction of the time and memory."""
    b = b.copy()
    # ---- team context (pace, what the opponent allows), leak-free
    t = _team_game_table(b)
    tg = t.groupby("team_id")
    t["pace_ewm"] = _ewm_shift(tg, "poss48", 10)
    for s in ("points", "rebounds", "assists", "threes", "steals", "blocks"):
        t[f"allow_{s}_ewm"] = _ewm_shift(tg, f"allowed_{s}", 15)
    # league average by date for normalising (expanding mean of past games)
    for s in ("points", "rebounds", "assists", "threes", "steals", "blocks"):
        lg = t[f"allowed_{s}"].shift(1).ewm(halflife=600).mean()
        t[f"lg_{s}"] = lg
        t[f"opp_factor_{s}"] = np.nan  # filled below via merge from the opponent's row
    lgpace = t.poss48.shift(1).ewm(halflife=600).mean()
    t["lg_pace"] = lgpace
    own = t[["game_id", "team_id", "pace_ewm", "lg_pace"]].rename(columns={"pace_ewm": "team_pace"})
    opp = t[["game_id", "team_id", "pace_ewm"] + [f"allow_{s}_ewm" for s in
                                                   ("points", "rebounds", "assists", "threes", "steals", "blocks")]
            + [f"lg_{s}" for s in ("points", "rebounds", "assists", "threes", "steals", "blocks")]]
    opp = opp.rename(columns={"team_id": "opponent_team_id", "pace_ewm": "opp_pace"})
    if only is not None:
        b = b[b.athlete_id.isin(only)]
    b = b.merge(own, on=["game_id", "team_id"], how="left").merge(
        opp, on=["game_id", "opponent_team_id"], how="left")
    b["pace_index"] = (b.team_pace + b.opp_pace) / (2 * b.lg_pace)
    for s in ("points", "rebounds", "assists", "threes", "steals", "blocks"):
        b[f"opp_factor_{s}"] = b[f"allow_{s}_ewm"] / b[f"lg_{s}"]

    # ---- player history (only games he played count toward rates)
    b = b.sort_values(["athlete_id", "tip_utc"]).reset_index(drop=True)
    g = b.groupby("athlete_id", sort=False)
    b["games_before"] = g.cumcount()
    b["played_before"] = g.played.transform(lambda s: s.shift(1).fillna(0).cumsum())
    pm = b.minutes.where(b.played)  # NaN on DNPs so EWMs skip them
    b["_pm"] = pm
    for hl in (3, 10):
        b[f"min_ewm{hl}"] = g._pm.transform(lambda s: s.shift(1).ewm(halflife=hl, ignore_na=True).mean())
    b["min_last"] = g._pm.transform(lambda s: s.shift(1).ffill())
    b["start_ewm"] = g.starter.transform(lambda s: s.astype(float).where(b.loc[s.index, "played"]).shift(1)
                                         .ewm(halflife=5, ignore_na=True).mean())
    b["played_last"] = g.played.transform(lambda s: s.shift(1).astype(float))
    b["dnp_streak"] = g.played.transform(
        lambda s: (~s).astype(int).groupby(s.cumsum()).cumsum().shift(1).fillna(0))
    b["days_rest"] = g.tip_utc.transform(lambda s: s.diff().dt.total_seconds() / 86400).clip(upper=10)
    b["season_games"] = b.groupby(["athlete_id", "season"]).played.transform(
        lambda s: s.shift(1).fillna(0).cumsum())

    for s in BASE_STATS:
        b[f"_{s}"] = b[s].where(b.played)
        for hl in (5, 25):
            num = g[f"_{s}"].transform(lambda x: x.shift(1).ewm(halflife=hl, ignore_na=True).mean())
            den = g._pm.transform(lambda x: x.shift(1).ewm(halflife=hl, ignore_na=True).mean())
            b[f"rate_{s}_{hl}"] = num / den.clip(lower=1)
    b = b.drop(columns=[c for c in b.columns if c.startswith("_")])

    # ---- teammates: rotation minutes missing (pre-game view: who missed
    # their *previous* team game; oracle view: who sits out tonight)
    b["rot_min"] = b.min_ewm10.fillna(0).where(b.min_ewm10 >= 12, 0.0)
    tm = b.groupby(["game_id", "team_id"])
    b["team_rot_total"] = tm.rot_min.transform("sum")
    b["out_tonight"] = (~b.played).astype(float) * b.rot_min
    b["team_out_tonight"] = tm.out_tonight.transform("sum") - b.out_tonight
    b["out_lastgame"] = (b.played_last == 0).astype(float) * b.rot_min
    b["team_out_lastgame"] = tm.out_lastgame.transform("sum") - b.out_lastgame
    # Oracle-only: lineup changes since the last game (newly out / back).
    b["newly_out"] = ((b.played_last == 1) & ~b.played).astype(float) * b.rot_min
    b["back_in"] = ((b.played_last == 0) & b.played).astype(float) * b.rot_min
    b["team_newly_out"] = tm.newly_out.transform("sum") - b.newly_out
    b["team_back_in"] = tm.back_in.transform("sum") - b.back_in
    return b.sort_values(["tip_utc", "game_id", "athlete_id"]).reset_index(drop=True)


MATCHUP_STATS = ("points", "rebounds", "assists", "threes")
POS_GROUP = {"G": "G", "PG": "G", "SG": "G", "F": "F", "SF": "F", "PF": "F", "C": "C"}


def add_matchup_features(b: pd.DataFrame, *, pos_halflife: float = 25.0,
                         pos_prior_games: float = 15.0, h2h_prior_min: float = 150.0,
                         everyone: pd.DataFrame | None = None) -> pd.DataFrame:
    """Matchup / situation features, pooled so small samples don't overfit.

    pvd_{s}          Position vs defense: what this opponent allows per minute
                     in stat s to players of the same position group (G/F/C),
                     relative to the league, exponentially weighted over the
                     opponent's past games and shrunk toward 1 when it has few.
    opp_miss_{s}_*   Share of the opponent's usual production of s that is not
                     playing: `_last` = players who missed the opponent's
                     previous game (knowable pre-game), `_tonight` = players
                     who actually sat (oracle). Rebounds here = the "their big
                     is out" effect.
    tm_miss_{s}_*    Same for the player's own team, excluding himself: the
                     usage / opportunity vacuum when a teammate sits.
    h2h_{s}          The player's own history vs this opponent: per-minute
                     residual over his rate, shrunk hard toward 0.

    `everyone`: all player-games, when `b` holds only some athletes
    (build_features(only=...)); what an opponent allows needs them all.
    """
    b = b.copy()
    b["pos"] = b.athlete_position_abbreviation.map(POS_GROUP).fillna("F")

    # ---- position vs defense
    played = b[b.played] if everyone is None else everyone[everyone.played]
    if everyone is not None:
        played = played.assign(pos=played.athlete_position_abbreviation.map(POS_GROUP).fillna("F"))
    agg = played.groupby(["game_id", "opponent_team_id", "pos"], as_index=False).agg(
        tip_utc=("tip_utc", "first"), mins=("minutes", "sum"),
        **{f"s_{s}": (s, "sum") for s in MATCHUP_STATS})
    agg = agg.sort_values(["tip_utc", "game_id"])
    gd = agg.groupby(["opponent_team_id", "pos"])
    ew = lambda col: gd[col].transform(  # noqa: E731
        lambda x: x.shift(1).ewm(halflife=pos_halflife, ignore_na=True).mean())
    agg["n_prior"] = gd.cumcount()
    m_ew = ew("mins")
    lg = agg.groupby("pos")
    for s in MATCHUP_STATS:
        rate = ew(f"s_{s}") / m_ew
        lg_rate = (lg[f"s_{s}"].transform(lambda x: x.shift(1).ewm(halflife=2000).mean())
                   / lg["mins"].transform(lambda x: x.shift(1).ewm(halflife=2000).mean()))
        w = agg.n_prior / (agg.n_prior + pos_prior_games)
        agg[f"pvd_{s}"] = 1 + w * (rate / lg_rate - 1)
    b = b.merge(agg[["game_id", "opponent_team_id", "pos"] + [f"pvd_{s}" for s in MATCHUP_STATS]],
                on=["game_id", "opponent_team_id", "pos"], how="left")

    # ---- who is missing (own team and opponent), by stat
    rot = b.min_ewm10.fillna(0).where(b.min_ewm10 >= 12, 0.0)
    tm = ["game_id", "team_id"]
    for s in MATCHUP_STATS:
        prod = rot * b[f"rate_{s}_25"].fillna(0)  # usual production per game
        b["_prod"] = prod
        b["_out_t"] = prod * (~b.played)
        b["_out_l"] = prod * (b.played_last == 0)
        g = b.groupby(tm)
        tot = g._prod.transform("sum").clip(lower=1e-6)
        out_t = g._out_t.transform("sum")
        out_l = g._out_l.transform("sum")
        b[f"tm_miss_{s}_tonight"] = (out_t - b._out_t) / tot
        b[f"tm_miss_{s}_last"] = (out_l - b._out_l) / tot
        team_tbl = pd.DataFrame({"game_id": b.game_id, "opponent_team_id": b.team_id,
                                 f"opp_miss_{s}_tonight": out_t / tot,
                                 f"opp_miss_{s}_last": out_l / tot}).drop_duplicates(
            ["game_id", "opponent_team_id"])
        b = b.merge(team_tbl, on=["game_id", "opponent_team_id"], how="left")
    b = b.drop(columns=["_prod", "_out_t", "_out_l"])

    # ---- player vs this opponent (shrunk per-minute residual)
    b = b.sort_values(["athlete_id", "tip_utc"]).reset_index(drop=True)
    for s in MATCHUP_STATS:
        resid = (b[s] - b[f"rate_{s}_25"] * b.minutes).where(b.played & b[f"rate_{s}_25"].notna(), 0.0)
        mins = b.minutes.where(b.played & b[f"rate_{s}_25"].notna(), 0.0)
        g = pd.DataFrame({"a": b.athlete_id, "o": b.opponent_team_id, "r": resid, "m": mins}).groupby(["a", "o"])
        cr = g.r.cumsum() - resid
        cm = g.m.cumsum() - mins
        b[f"h2h_{s}"] = cr / (cm + h2h_prior_min)
    return b.sort_values(["tip_utc", "game_id", "athlete_id"]).reset_index(drop=True)


def matchup_feature_names(stat: str, group: str, oracle: bool) -> list[str]:
    cols = [c for c in STAT_COLS[stat] if c in MATCHUP_STATS]
    when = "tonight" if oracle else "last"
    if group == "pvd":
        return [f"pvd_{c}" for c in cols]
    if group == "opp_miss":
        return [f"opp_miss_{c}_{when}" for c in cols]
    if group == "tm_miss":
        return [f"tm_miss_{c}_{when}" for c in cols]
    if group == "h2h":
        return [f"h2h_{c}" for c in cols]
    raise ValueError(group)


def add_game_lines(feat: pd.DataFrame) -> pd.DataFrame:
    """Sportsbook closing win probability and total per game (SBR scrape to
    Jan 2026, ESPN/DraftKings after), as player features: the player's
    team's win probability (blowouts cut starters' minutes) and the game
    total (pace, scoring environment). Closing lines are set near tip-off,
    so these are fair for a T-5 minute comparison and slightly optimistic
    for earlier ones."""
    from . import data as D
    from .markets import sportsbook_lines

    seasons = sorted(feat.season.unique().tolist())
    games = D.load_games(seasons)
    sbr = D.load_sbr_odds()
    espn = D.load_espn_odds(games[games.season >= 2026].game_id.tolist())
    lines = sportsbook_lines(games, sbr, espn)
    lines = lines.merge(games[["game_id", "home_id"]], on="game_id")
    tot = lines.get("total_close_dk")
    lines["game_total"] = (tot if tot is not None else np.nan)
    lines["game_total"] = lines.game_total.where(lines.game_total.between(150, 300), lines.total_sbr)
    lines["game_total"] = lines.game_total.where(lines.game_total.between(150, 300))
    out = feat.merge(lines[["game_id", "home_id", "p_book_close", "game_total"]], on="game_id", how="left")
    out["team_win_p"] = np.where(out.team_id == out.home_id, out.p_book_close, 1 - out.p_book_close)
    out["blowout_risk"] = (out.team_win_p - 0.5).abs()
    return out.drop(columns=["home_id", "p_book_close"])


def stat_value(df: pd.DataFrame, stat: str) -> pd.Series:
    return sum(df[c] for c in STAT_COLS[stat])


def rate_features(stat: str) -> list[str]:
    cols = STAT_COLS[stat]
    feats = []
    for c in cols:
        feats += [f"rate_{c}_5", f"rate_{c}_25"]
    if stat in ("points", "pra", "threes"):
        feats += ["rate_fga_25", "rate_fta_25"]
    for c in cols:
        feats.append(f"opp_factor_{c}")
    return feats


MIN_FEATURES = ["min_ewm3", "min_ewm10", "min_last", "start_ewm", "played_last", "dnp_streak",
                "days_rest", "team_out_lastgame", "team_rot_total", "season_games", "is_home",
                "pace_index"]
LINE_FEATURES = ["team_win_p", "blowout_risk", "game_total"]
ORACLE_EXTRA = ["starter_f", "team_out_tonight", "team_newly_out", "team_back_in"]


# -------------------------------------------------------------------- model

def _dedupe(cols: list[str]) -> list[str]:
    return list(dict.fromkeys(cols))


class PropModel:
    """Minutes model + per-stat mean models + NB dispersion."""

    def __init__(self, stats: list[str], oracle: bool = False, lines: bool = False,
                 matchup: tuple[str, ...] = (), extra: tuple[str, ...] = (), seed: int = 0):
        self.stats = stats
        self.extra = tuple(extra)
        self.oracle = oracle
        self.lines = lines
        self.matchup = matchup
        self.seed = seed
        self.min_model = None
        self.mean_models: dict = {}
        self.disp: dict[str, tuple[float, float]] = {}

    def _min_feats(self):
        extra = []
        if "tm_miss" in self.matchup or "opp_miss" in self.matchup:
            # missing teammates change minutes too
            extra = matchup_feature_names("pra", "tm_miss", self.oracle)
        from .props_extra import min_features
        ex = [f for g in self.extra for f in min_features(g)]
        return _dedupe(MIN_FEATURES + (ORACLE_EXTRA if self.oracle else []) + (
            LINE_FEATURES if self.lines else []) + extra + ex)

    def _stat_feats(self, stat):
        mf = [f for g in self.matchup for f in matchup_feature_names(stat, g, self.oracle)]
        from .props_extra import stat_features
        ex = [f for g in self.extra for f in stat_features(g, stat)]
        return _dedupe(["min_pred"] + rate_features(stat) + ["pace_index", "is_home", "start_ewm"] + (
            ORACLE_EXTRA if self.oracle else []) + (LINE_FEATURES if self.lines else []) + mf + ex)

    @staticmethod
    def _prep(df):
        df = df.copy()
        df["starter_f"] = df.starter.astype(float)
        return df

    def fit(self, train: pd.DataFrame) -> "PropModel":
        from sklearn.ensemble import HistGradientBoostingRegressor

        tr = self._prep(train[train.played & (train.played_before >= 3)])
        self.min_model = HistGradientBoostingRegressor(
            max_iter=200, learning_rate=0.05, max_leaf_nodes=31, min_samples_leaf=100,
            random_state=self.seed)
        self.min_model.fit(tr[self._min_feats()].values, tr.minutes.values)
        tr["min_pred"] = self.min_model.predict(tr[self._min_feats()].values)
        for stat in self.stats:
            y = stat_value(tr, stat).values
            m = HistGradientBoostingRegressor(
                loss="poisson", max_iter=250, learning_rate=0.05, max_leaf_nodes=31,
                min_samples_leaf=100, random_state=self.seed)
            X = tr[self._stat_feats(stat)].values
            m.fit(X, y)
            self.mean_models[stat] = m
            mu = m.predict(X)
            # variance = a*mu + b*mu^2 (least squares on squared residuals)
            r2 = (y - mu) ** 2
            A = np.vstack([mu, mu ** 2]).T
            a, bcoef = np.linalg.lstsq(A, r2, rcond=None)[0]
            self.disp[stat] = (max(a, 1.0), max(bcoef, 1e-4))
        return self

    def predict_mean(self, df: pd.DataFrame, stat: str) -> np.ndarray:
        d = self._prep(df)
        d["min_pred"] = self.min_model.predict(d[self._min_feats()].values)
        return self.mean_models[stat].predict(d[self._stat_feats(stat)].values)

    def prob_at_least(self, mu: np.ndarray, n: np.ndarray, stat: str) -> np.ndarray:
        return nb_sf(mu, n, *self.disp[stat])


def nb_sf(mu, n, a, b) -> np.ndarray:
    """P(X >= n) for a count with mean mu and variance a*mu + b*mu^2,
    as a negative binomial (Poisson when the variance doesn't exceed mu)."""
    mu = np.asarray(mu, float).clip(1e-3)
    n = np.asarray(n, float)
    var = a * mu + b * mu ** 2
    out = np.empty_like(mu)
    over = var > mu * 1.0001
    p = mu[over] / var[over]
    r = mu[over] * p / (1 - p)
    out[over] = sps.nbinom.sf(n[over] - 1, r, p)
    out[~over] = sps.poisson.sf(n[~over] - 1, mu[~over])
    return out.clip(1e-4, 1 - 1e-4)


def walk_forward_probs(feat: pd.DataFrame, rows: pd.DataFrame, stats: list[str], *,
                       oracle: bool = False, lines: bool = False, matchup: tuple[str, ...] = (),
                       extra: tuple[str, ...] = (), seed: int = 0,
                       train_from_season: int = 2019,
                       period: str = "M", pred_feat: pd.DataFrame | None = None) -> pd.DataFrame:
    """For each month covered by `rows` (player-game-threshold rows with
    columns athlete_id, game_id, stat, threshold, tip_utc), fit on all
    player-games before that month and predict. Returns rows with mu and
    p_model added. `pred_feat` (default `feat`) supplies the features used to
    predict, e.g. tonight's absences as the injury report saw them."""
    rows = rows.copy()
    rows["mu"] = np.nan
    rows["p_model"] = np.nan
    key = (feat if pred_feat is None else pred_feat).set_index(["game_id", "athlete_id"])
    per = rows.tip_utc.dt.tz_convert(None).dt.to_period(period)
    for p, chunk in rows.groupby(per, sort=True):
        start = p.start_time.tz_localize("UTC")
        train = feat[(feat.tip_utc < start) & (feat.season >= train_from_season)]
        log.info("props %s: fit on %d player-games (oracle=%s), predict %d rows",
                 p, len(train), oracle, len(chunk))
        model = PropModel(stats, oracle=oracle, lines=lines, matchup=matchup, extra=extra, seed=seed).fit(train)
        idx = pd.MultiIndex.from_arrays([chunk.game_id, chunk.athlete_id])
        X = key.reindex(idx)
        ok = X.min_ewm10.notna().values
        for stat in stats:
            sel = ok & (chunk.stat.values == stat)
            if not sel.any():
                continue
            mu = model.predict_mean(X[sel].reset_index(), stat)
            rows.loc[chunk.index[sel], "mu"] = mu
            rows.loc[chunk.index[sel], "p_model"] = model.prob_at_least(
                mu, chunk.threshold.values[sel], stat)
    return rows
