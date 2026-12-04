"""Backtest of the in-game prop model against Kalshi's in-game prices.

For each 2-minute game-clock snapshot and each still-undecided prop market
(current stat below the threshold), compare the model's P(YES) with
Kalshi's mid from the first 1-minute candle that closes at least `lag_s`
seconds after the snapshot's last play (the earliest we could act on it).
Taker bets pay the ask/bid plus the taker fee and are held to settlement.

Season split: the model for season S is trained on seasons before S only.
"""

from __future__ import annotations

import logging

import numpy as np
import pandas as pd

from .. import metrics as M
from . import ingame as IG
from . import prop_pipeline as PP

log = logging.getLogger(__name__)


def price_after(candles: pd.DataFrame, keys: pd.DataFrame, lag_s: int, max_wait_s: int = 180) -> pd.DataFrame:
    """keys: ticker, t (unix). Returns keys + bid/ask of the first candle with
    ts >= t + lag_s (and within max_wait_s of that)."""
    c = candles[["ticker", "ts", "yes_bid", "yes_ask"]].dropna().sort_values("ts")
    k = keys.copy()
    k["want"] = (k.t + lag_s).astype("int64")
    k = k.sort_values("want")
    m = pd.merge_asof(k, c.rename(columns={"ts": "cts"}), left_on="want", right_on="cts",
                      by="ticker", direction="forward", tolerance=max_wait_s)
    return m


def evaluate(rows: pd.DataFrame, snaps: dict[int, pd.DataFrame], feat: pd.DataFrame,
             candles: pd.DataFrame, stats: list[str], eval_seasons: list[int],
             lags=(60, 180)) -> dict:
    res = {"by_time": [], "summary": [], "bets": [], "calib": None}
    allscored = []
    for season in eval_seasons:
        train_snaps = pd.concat([s for k, s in snaps.items() if k < season], ignore_index=True)
        test_snaps = snaps[season]
        for stat in stats:
            tr = IG.prepare(train_snaps, feat, stat)
            tr = tr.sample(min(len(tr), 3_000_000), random_state=0)
            model = IG.InGameModel(stat).fit(tr)
            te = IG.prepare(test_snaps, feat, stat)
            mk = rows[(rows.stat == stat) & (rows.season == season)][
                ["ticker", "game_id", "athlete_id", "threshold", "y"]]
            d = te.merge(mk, on=["game_id", "athlete_id"])
            d = d[d.cur_stat < d.threshold]  # still undecided
            if d.empty:
                continue
            d["p_model"] = model.prob_at_least(d, d.threshold.values)
            d["stat"] = stat
            d["season_eval"] = season
            for lag in lags:
                px = price_after(candles, d[["ticker"]].assign(t=d.wall_ts.values).reset_index(),
                                 lag).set_index("index")
                d[f"bid_l{lag}"] = px.yes_bid
                d[f"ask_l{lag}"] = px.yes_ask
                ok = (d[f"bid_l{lag}"] > 0) & (d[f"ask_l{lag}"] < 1) & (d[f"ask_l{lag}"] > d[f"bid_l{lag}"])
                d[f"mid_l{lag}"] = ((d[f"bid_l{lag}"] + d[f"ask_l{lag}"]) / 2).where(ok)
            allscored.append(d)
    if not allscored:
        return res
    d = pd.concat(allscored, ignore_index=True)
    d["season"] = d.season_eval
    d["quarter"] = np.minimum(4, (d.elapsed - 1) // 720 + 1).astype(int)
    for lag in lags:
        m = f"mid_l{lag}"
        q = d.dropna(subset=[m])
        q = q[(q[m] >= 0.03) & (q[m] <= 0.97)]
        for (season, stat), g in q.groupby(["season", "stat"]):
            res["summary"].append({"lag_s": lag, "season": season, "stat": stat, "n": len(g),
                                   "games": g.game_id.nunique(),
                                   "kalshi": M.log_loss(g.y.values, g[m].values),
                                   "model": M.log_loss(g.y.values, np.clip(g.p_model.values, 1e-4, 1 - 1e-4)),
                                   "spread_c": float(((g[f"ask_l{lag}"] - g[f"bid_l{lag}"]) * 100).median())})
        for (season, qtr), g in q.groupby(["season", "quarter"]):
            res["by_time"].append({"lag_s": lag, "season": season, "quarter": qtr, "n": len(g),
                                   "kalshi": M.log_loss(g.y.values, g[m].values),
                                   "model": M.log_loss(g.y.values, np.clip(g.p_model.values, 1e-4, 1 - 1e-4))})
        # one bet per market per game state is heavily correlated; take each
        # market's first qualifying snapshot only
        for season, g in q.groupby("season"):
            tag = f"l{lag}"
            gg = g.copy()
            gg["tip_utc"] = pd.Timestamp(0, tz="UTC")  # unused, but taker_bets drops NaNs
            for edge in (0.03, 0.08):
                b = PP.taker_bets(gg.sort_values("elapsed"), "p_model", tag, min_edge=edge)
                b = b.drop_duplicates("ticker") if len(b) else b
                res["bets"].append({"lag_s": lag, "season": season,
                                    "strategy": f"taker, first signal per market, edge>={edge:.0%}",
                                    **PP.summarize(b)})
    q = d.dropna(subset=["mid_l60"])
    res["calib_kalshi"] = PP.calibration(q.y, q.mid_l60)
    res["calib_model"] = PP.calibration(q.y, q.p_model)
    res["scored"] = d
    for k in ("summary", "by_time", "bets"):
        res[k] = pd.DataFrame(res[k])
    return res
