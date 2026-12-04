"""Walk-forward evaluation. Sport-neutral.

`walk_forward` refits a model at the start of every period (default: calendar
month) using only games that finished before that period, then predicts the
period's games. Features themselves must already be leak-free (built from
earlier games only), which the feature builders guarantee.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Callable

import numpy as np
import pandas as pd

from . import metrics as M
from .odds import american_to_decimal, kalshi_fee, logit

log = logging.getLogger(__name__)


def walk_forward(df: pd.DataFrame, make_model: Callable[[], object], features: list[str],
                 target: str = "home_win", *, test_seasons: list[int],
                 min_train_season: int | None = None, period: str = "M",
                 time_col: str = "tip_utc", sample_weight: Callable | None = None) -> pd.Series:
    """Out-of-sample predicted probabilities for rows in `test_seasons`.

    make_model() must return an sklearn-style classifier (fit / predict_proba).
    """
    orig_index = df.index
    df = df.sort_values(time_col)
    preds = pd.Series(np.nan, index=df.index)
    base = df if min_train_season is None else df[df.season >= min_train_season]
    test = df[df.season.isin(test_seasons)]
    periods = test[time_col].dt.tz_convert(None).dt.to_period(period)
    for per, chunk in test.groupby(periods, sort=True):
        start = per.start_time.tz_localize("UTC")
        train = base[(base[time_col] < start) & base[target].notna()]
        train = train.dropna(subset=features)
        if len(train) < 500:
            continue
        model = make_model()
        kw = {}
        if sample_weight is not None:
            kw = _sw_kwargs(model, sample_weight(train))
        model.fit(train[features].values, train[target].values.astype(int), **kw)
        x = chunk[features]
        good = x.notna().all(axis=1)
        if good.any():
            preds.loc[x.index[good]] = model.predict_proba(x[good].values)[:, 1]
    return preds.reindex(orig_index)


def _sw_kwargs(model, w):
    # Pipelines need the step name prefix.
    if hasattr(model, "steps"):
        return {f"{model.steps[-1][0]}__sample_weight": w}
    return {"sample_weight": w}


# --------------------------------------------------------------- bet simulation

@dataclass
class BetRule:
    min_edge: float = 0.02  # required expected value per $1 staked
    max_price: float = 0.95
    min_price: float = 0.15  # longshots are a trap on Kalshi (research brief)


def sportsbook_bets(df: pd.DataFrame, p_col: str, ml_home: str, ml_away: str,
                    rule: BetRule = BetRule()) -> pd.DataFrame:
    """Flat $1 bets at American odds whenever model EV >= min_edge. At most
    one side per game. Returns one row per bet with profit."""
    rows = []
    for r in df[[p_col, ml_home, ml_away, "home_win", "game_id", "season"]].dropna().itertuples(index=False):
        p, mh, ma, hw = getattr(r, p_col), getattr(r, ml_home), getattr(r, ml_away), r.home_win
        if abs(mh) < 100 or abs(ma) < 100:
            continue
        dh, da = american_to_decimal(mh), american_to_decimal(ma)
        ev_h, ev_a = p * dh - 1, (1 - p) * da - 1
        side, ev, dec, pside = ("home", ev_h, dh, p) if ev_h >= ev_a else ("away", ev_a, da, 1 - p)
        if ev < rule.min_edge or not (rule.min_price <= 1 / dec <= rule.max_price):
            continue
        won = (hw == 1) if side == "home" else (hw == 0)
        rows.append({"game_id": r.game_id, "season": r.season, "side": side, "p": pside,
                     "price": 1 / dec, "ev": ev, "won": int(won),
                     "profit": (dec - 1) if won else -1.0})
    return pd.DataFrame(rows)


def kalshi_bets(df: pd.DataFrame, p_col: str, buy_home_col: str, buy_away_col: str,
                *, maker: bool = False, rule: BetRule = BetRule(),
                contracts_per_order: float = 100.0) -> pd.DataFrame:
    """Kalshi contracts bought at the given prices (dollars per $1 contract)
    and held to settlement. Profit is per $1 staked, after fees."""
    rows = []
    cols = [p_col, buy_home_col, buy_away_col, "home_win", "game_id", "season"]
    for r in df[cols].dropna().itertuples(index=False):
        p, ch, ca, hw = getattr(r, p_col), getattr(r, buy_home_col), getattr(r, buy_away_col), r.home_win
        best = None
        for side, pside, price in (("home", p, ch), ("away", 1 - p, ca)):
            if not (rule.min_price <= price <= rule.max_price):
                continue
            fee = kalshi_fee(price, contracts_per_order, maker=maker) / contracts_per_order
            ev = (pside - price - fee) / (price + fee)
            if best is None or ev > best[1]:
                best = (side, ev, pside, price, fee)
        if best is None or best[1] < rule.min_edge:
            continue
        side, ev, pside, price, fee = best
        won = (hw == 1) if side == "home" else (hw == 0)
        cost = price + fee
        rows.append({"game_id": r.game_id, "season": r.season, "side": side, "p": pside,
                     "price": price, "fee": fee, "ev": ev, "won": int(won),
                     "profit": ((1.0 if won else 0.0) - cost) / cost})
    return pd.DataFrame(rows)


def summarize_bets(b: pd.DataFrame) -> dict:
    if b is None or b.empty:
        return {"bets": 0}
    roi, lo, hi = M.bootstrap_mean_ci(b.profit.values)
    return {"bets": int(len(b)), "roi": roi, "roi_lo": lo, "roi_hi": hi,
            "win_rate": float(b.won.mean()), "avg_price": float(b.price.mean()),
            "avg_ev_claimed": float(b.ev.mean())}


def blend_test(df: pd.DataFrame, p_model: str, p_market: str, *, test_seasons: list[int],
               min_train_season: int | None = None) -> pd.DataFrame:
    """Does the model add information the market lacks?

    Fits outcome ~ a*logit(market) + b*logit(model) + c walk-forward. If the
    model has no extra information, b is ~0 and the blend's log loss is no
    better than the market's. Returns per-season log losses and the
    coefficients of the last fit.
    """
    from sklearn.linear_model import LogisticRegression

    d = df.copy()
    d["_lm"], d["_lp"] = logit(d[p_market]), logit(d[p_model])
    d = d.dropna(subset=["_lm", "_lp"])
    pred = walk_forward(d, lambda: LogisticRegression(C=1e6), ["_lm", "_lp"],
                        test_seasons=test_seasons, min_train_season=min_train_season)
    d["p_blend"] = pred
    rows = []
    for s, g in d[d.p_blend.notna()].groupby("season"):
        rows.append({"season": s, "n": len(g), "ll_market": M.log_loss(g.home_win, g[p_market]),
                     "ll_model": M.log_loss(g.home_win, g[p_model]),
                     "ll_blend": M.log_loss(g.home_win, g.p_blend)})
    train = d[d.season < max(test_seasons)] if min_train_season is None else d[(d.season < max(test_seasons)) & (d.season >= min_train_season)]
    lr = LogisticRegression(C=1e6).fit(train[["_lm", "_lp"]].values, train.home_win.values)
    out = pd.DataFrame(rows)
    out.attrs["coef_market"], out.attrs["coef_model"] = lr.coef_[0]
    out.attrs["intercept"] = lr.intercept_[0]
    out.attrs["p_blend"] = d["p_blend"]
    return out
