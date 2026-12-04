"""In-game player prop model.

From ESPN play-by-play (hoopR mirror) we rebuild, at fixed points of game
time, every player's running totals (points, rebounds, assists, threes,
fouls), minutes played so far, whether he's on the floor, and the score.
The model predicts the *rest of the game* for each stat:

    remaining ~ NegBin(mean = f(pre-game rates, minutes so far, time left,
                                 fouls, on court, score margin, ...))

and P(final >= N) = P(remaining >= N - current). Trained on seasons before
the ones it's scored on, so the backtest never sees its own games.

Each snapshot carries the wall-clock time of the last play at or before it,
so it can be lined up with Kalshi's 1-minute in-game candles.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

import numpy as np
import pandas as pd

from .data import download
from .props import nb_sf

log = logging.getLogger(__name__)

PBP_URL = "https://raw.githubusercontent.com/sportsdataverse/hoopR-nba-data/main/nba/pbp/parquet/play_by_play_{season}.parquet"
PBP_COLS = ["game_id", "season", "season_type", "period", "end_quarter_seconds_remaining", "wallclock",
            "type_text", "text", "scoring_play", "score_value", "athlete_id_1", "athlete_id_2",
            "team_id", "home_team_id", "away_team_id", "home_score", "away_score", "sequence_number"]
INGAME_STATS = ("points", "rebounds", "assists", "threes")
REG_SECONDS = 2880


def load_pbp(seasons: list[int]) -> pd.DataFrame:
    d = Path(os.environ.get("SBM_MODEL_CACHE", "data/model_cache")) / "nba" / "pbp"
    d.mkdir(parents=True, exist_ok=True)
    frames = []
    for s in seasons:
        path = download(PBP_URL.format(season=s), d / f"{s}.parquet", max_age_hours=12)
        if path is None:
            continue
        df = pd.read_parquet(path, columns=PBP_COLS)
        frames.append(df[df.season_type.isin([2, 3, 5])])
    pbp = pd.concat(frames, ignore_index=True)
    pbp["sequence_number"] = pd.to_numeric(pbp.sequence_number, errors="coerce")
    q = pbp.end_quarter_seconds_remaining.astype(float)
    per = pbp.period.astype(int)
    pbp["elapsed"] = np.where(per <= 4, (per - 1) * 720 + (720 - q),
                              REG_SECONDS + (per - 5) * 300 + (300 - q))
    wall = pd.to_datetime(pbp.wallclock, utc=True, errors="coerce")
    # seconds since epoch, independent of pandas' datetime resolution
    pbp["wall_ts"] = (wall - pd.Timestamp("1970-01-01", tz="UTC")).dt.total_seconds()
    return pbp.sort_values(["game_id", "elapsed", "sequence_number"]).reset_index(drop=True)


def _event_flags(g: pd.DataFrame) -> pd.DataFrame:
    t = g.type_text.fillna("")
    f = pd.DataFrame(index=g.index)
    scoring = g.scoring_play.fillna(False).astype(bool)
    f["pts"] = np.where(scoring, g.score_value.fillna(0), 0)
    f["three"] = (scoring & (g.score_value == 3)).astype(int)
    f["ast"] = (scoring & g.text.fillna("").str.contains("assist") & g.athlete_id_2.notna()).astype(int)
    f["reb"] = (t.str.contains("Rebound") & g.athlete_id_1.notna()).astype(int)
    f["foul"] = (t.str.contains("Foul") & ~t.str.contains("Turnover") & ~t.str.contains("Technical")
                 & g.athlete_id_1.notna()).astype(int)
    f["sub"] = (t == "Substitution")
    return f


def game_snapshots(g: pd.DataFrame, starters: dict[int, set], players: dict[int, set],
                   step: int = 180) -> pd.DataFrame:
    """Per player state at elapsed = step, 2*step, ... (regulation only).
    starters/players: team_id -> athlete ids (from the box score)."""
    f = _event_flags(g)
    on: dict[int, set] = {tm: set(s) for tm, s in starters.items()}
    team_of = {a: tm for tm, ps in players.items() for a in ps}
    cum = {a: dict(points=0.0, rebounds=0, assists=0, threes=0, fouls=0, mins=0.0) for a in team_of}
    last_t = 0.0
    snaps = list(range(step, REG_SECONDS + 1, step))
    si = 0
    out = []
    home, away = int(g.home_team_id.iloc[0]), int(g.away_team_id.iloc[0])
    hs = as_ = 0
    wall = int(g.wall_ts.iloc[0]) if len(g) else 0

    def advance(to_t):
        nonlocal last_t
        dt = (to_t - last_t) / 60.0
        if dt > 0:
            for tm, ps in on.items():
                for a in ps:
                    if a in cum:
                        cum[a]["mins"] += dt
        last_t = to_t

    def emit(t):
        for a, c in cum.items():
            tm = team_of[a]
            margin = (hs - as_) if tm == home else (as_ - hs)
            out.append((a, tm, t, wall, c["points"], c["rebounds"], c["assists"], c["threes"],
                        c["fouls"], c["mins"], int(a in on.get(tm, ())), margin))

    for r, fl in zip(g.itertuples(index=False), f.itertuples(index=False)):
        t = float(r.elapsed)
        while si < len(snaps) and snaps[si] <= t:
            advance(snaps[si])
            emit(snaps[si])
            si += 1
        advance(t)
        if not np.isnan(r.wall_ts):
            wall = int(r.wall_ts)
        hs, as_ = r.home_score, r.away_score
        a1 = int(r.athlete_id_1) if pd.notna(r.athlete_id_1) else None
        a2 = int(r.athlete_id_2) if pd.notna(r.athlete_id_2) else None
        if fl.sub and a1 in team_of and a2 in team_of:
            tm = team_of[a1]
            on.setdefault(tm, set()).discard(a2)
            on[tm].add(a1)
            continue
        if a1 in cum:
            # a player who records an event is on the floor
            on.setdefault(team_of[a1], set()).add(a1)
            c = cum[a1]
            c["points"] += fl.pts
            c["threes"] += fl.three
            c["rebounds"] += fl.reb
            c["fouls"] += fl.foul
        if fl.ast and a2 in cum:
            cum[a2]["assists"] += 1
    while si < len(snaps):
        advance(snaps[si])
        emit(snaps[si])
        si += 1
    return pd.DataFrame(out, columns=["athlete_id", "team_id", "elapsed", "wall_ts", "cur_points",
                                      "cur_rebounds", "cur_assists", "cur_threes", "fouls",
                                      "mins_so_far", "on_court", "margin"])


def build_snapshots(pbp: pd.DataFrame, box: pd.DataFrame, step: int = 180) -> pd.DataFrame:
    played = box[box.played]
    starters = played[played.starter].groupby(["game_id", "team_id"]).athlete_id.apply(set)
    players = played.groupby(["game_id", "team_id"]).athlete_id.apply(set)
    out = []
    games = set(pbp.game_id.unique()) & set(played.game_id.unique())
    for i, (gid, g) in enumerate(pbp[pbp.game_id.isin(games)].groupby("game_id", sort=False)):
        teams = players.loc[gid].to_dict() if gid in players.index.get_level_values(0) else {}
        st = starters.loc[gid].to_dict() if gid in starters.index.get_level_values(0) else {}
        s = game_snapshots(g, {int(k): v for k, v in st.items()}, {int(k): v for k, v in teams.items()}, step)
        s["game_id"] = gid
        out.append(s)
        if (i + 1) % 1000 == 0:
            log.info("snapshots: %d games", i + 1)
    return pd.concat(out, ignore_index=True)


# -------------------------------------------------------------------- model

PRE_FEATURES = ["min_ewm10", "min_ewm3", "start_ewm", "pace_index", "is_home"]


def stat_cur(df: pd.DataFrame, stat: str) -> pd.Series:
    if stat == "pra":
        return df.cur_points + df.cur_rebounds + df.cur_assists
    return df[f"cur_{stat}"]


def features(stat: str) -> list[str]:
    base = ["rebounds", "assists", "points"] if stat == "pra" else [stat]
    pre = [f"rate_{b}_{h}" for b in base for h in (5, 25)] + [f"opp_factor_{b}" for b in base]
    return PRE_FEATURES + pre + ["elapsed", "mins_so_far", "on_court", "fouls", "margin",
                                 "abs_margin", "cur_stat", "cur_rate", "min_share_so_far"]


def prepare(snap: pd.DataFrame, feat: pd.DataFrame, stat: str) -> pd.DataFrame:
    cols = ["game_id", "athlete_id", "season", "tip_utc"] + PRE_FEATURES + [
        c for c in feat.columns if c.startswith(("rate_", "opp_factor_"))] + ["points", "rebounds",
                                                                              "assists", "threes"]
    d = snap.merge(feat[[c for c in dict.fromkeys(cols) if c in feat.columns]],
                   on=["game_id", "athlete_id"], how="inner")
    d["cur_stat"] = stat_cur(d, stat)
    final = (d.points + d.rebounds + d.assists) if stat == "pra" else d[stat]
    d["remaining"] = (final - d.cur_stat).clip(lower=0)
    d["final"] = final
    d["abs_margin"] = d.margin.abs()
    d["cur_rate"] = d.cur_stat / d.mins_so_far.clip(lower=1)
    d["min_share_so_far"] = d.mins_so_far / (d.elapsed / 60).clip(lower=1)
    return d


class InGameModel:
    def __init__(self, stat: str, seed: int = 0):
        self.stat = stat
        self.seed = seed

    def fit(self, d: pd.DataFrame) -> "InGameModel":
        from sklearn.ensemble import HistGradientBoostingRegressor

        X = d[features(self.stat)].values
        y = d.remaining.values
        self.m = HistGradientBoostingRegressor(loss="poisson", max_iter=300, learning_rate=0.06,
                                               max_leaf_nodes=63, min_samples_leaf=200,
                                               random_state=self.seed).fit(X, y)
        mu = self.m.predict(X)
        A = np.vstack([mu, mu ** 2]).T
        a, b = np.linalg.lstsq(A, (y - mu) ** 2, rcond=None)[0]
        self.disp = (max(a, 1.0), max(b, 1e-4))
        return self

    def predict_mean(self, d: pd.DataFrame) -> np.ndarray:
        return self.m.predict(d[features(self.stat)].values)

    def prob_at_least(self, d: pd.DataFrame, threshold) -> np.ndarray:
        need = np.asarray(threshold, float) - d.cur_stat.values
        mu = self.predict_mean(d)
        p = nb_sf(mu, np.maximum(need, 0), *self.disp)
        return np.where(need <= 0, 1.0, p)
