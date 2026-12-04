"""NBA end to end: data -> features -> walk-forward backtest -> report, and
live predictions for upcoming games.

    from sbm.modeling.nba import pipeline
    ds = pipeline.build_dataset()            # features + market prices, all games
    report = pipeline.backtest(ds)           # walk-forward evaluation
    preds = pipeline.predict_upcoming(ds)    # today's / upcoming games
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

import numpy as np
import pandas as pd
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

from .. import backtest as B
from .. import metrics as M
from . import data as D
from . import features as Fm
from . import markets as MK

log = logging.getLogger(__name__)

MODEL_NAME = "nba_ml_logit"
MODEL_VERSION = "0.1.0"

FIRST_SEASON = 2008  # 2007-08: first season with odds; used as rating burn-in
FIRST_TRAIN_SEASON = 2009
DEV_SEASONS = list(range(2011, 2025))  # used to make design choices
HOLDOUT_SEASONS = [2025, 2026, 2027]  # 2024-25, 2025-26, 2026-27 (to date)

# Leak-free production feature set: everything is known before tip-off without
# an injury feed. (*_lag = who played in the team's previous game.)
_BASE = ["rr_pred_margin", "elo_diff", "rest_diff", "b2b_home", "b2b_away",
         "gs_full_diff", "pm_full_diff"]
FEATURES = _BASE + ["gs_lag_diff", "pm_lag_diff"]
# Same, but with who actually played (stand-in for the final injury report).
FEATURES_TIP = _BASE + ["gs_tip_diff", "pm_tip_diff"]


def make_model():
    """Standardised logistic regression. Few, strong features and a
    calibrated output beat flexible models here (see README)."""
    return make_pipeline(StandardScaler(), LogisticRegression(C=1.0, max_iter=1000))


@dataclass
class Dataset:
    games: pd.DataFrame  # features + results + market prices, one row per game
    upcoming: pd.DataFrame
    kalshi_markets: pd.DataFrame | None = None
    sources: dict = field(default_factory=dict)


def build_dataset(seasons: list[int] | None = None, *, with_kalshi: bool = True,
                  with_espn_odds: bool = True, cfg: Fm.FeatureConfig | None = None,
                  kalshi_rps: float = 4.0, kalshi_prices: bool = True, db_path=None) -> Dataset:
    """kalshi_prices=False still maps games to Kalshi tickers (one cheap API
    listing) but skips the ~40 min price-history download that only the
    backtest needs."""
    seasons = seasons or list(range(FIRST_SEASON, D.current_season() + 1))
    games = D.load_games(seasons)
    upcoming = D.load_upcoming()
    pb = D.load_player_box(seasons)
    avail = {}
    if db_path is not None and len(upcoming):
        from . import availability as AV
        soon = upcoming[upcoming.tip_utc < pd.Timestamp.now(tz="UTC") + pd.Timedelta(days=3)]
        recent = pb[pb.season == pb.season.max()].sort_values("game_id")
        rosters = recent.groupby("athlete_id", as_index=False).last()[
            ["athlete_id", "team_id", "athlete_display_name"]]
        avail = AV.load_availability(db_path, soon, rosters)
    sits = {k: a.sits for k, a in avail.items() if a.report_in or a.lineup_known}
    feats = Fm.build_features(games, pb, upcoming, cfg, expected_sits=sits)
    feats["avail_known"] = [
        all((g, t) in sits for t in (h, a)) for g, h, a in zip(feats.game_id, feats.home_id, feats.away_id)]

    sbr = D.load_sbr_odds()
    espn = D.load_espn_odds(games[games.season >= 2026].game_id.tolist()) if with_espn_odds else None
    lines = MK.sportsbook_lines(feats, sbr, espn)
    feats = feats.merge(lines, on="game_id", how="left")

    km = None
    if with_kalshi:
        from .. import kalshi_history as KH
        allg = feats[["game_id", "date", "home_id", "away_id", "tip_utc"]]
        km = D.kalshi_game_markets(allg)
    if with_kalshi and kalshi_prices:
        done = km[km.game_id.notna() & (km.tip_utc < pd.Timestamp.now(tz="UTC"))]
        candles = KH.sync_candles(done, dict(zip(done.ticker, done.tip_utc)), rps=kalshi_rps)
        kp = MK.kalshi_prices(km, candles)
        feats = feats.merge(kp, on="game_id", how="left")

    up = feats[feats.is_upcoming].copy()
    done_games = feats[~feats.is_upcoming].copy()
    return Dataset(done_games, up, km, sources={
        "games": f"hoopR/ESPN seasons {seasons[0]}-{seasons[-1]}",
        "sbr_odds": D.SBR_ODDS_URL,
    })


# ------------------------------------------------------------------ backtest

def backtest(ds: Dataset, *, test_seasons: list[int] | None = None,
             features: list[str] | None = None) -> dict:
    """Walk-forward evaluation (monthly refits) and market comparisons.
    Returns a JSON-able dict; `report_markdown` renders it."""
    df = ds.games.copy()
    test_seasons = test_seasons or DEV_SEASONS + HOLDOUT_SEASONS
    features = features or FEATURES
    df["p_model"] = B.walk_forward(df, make_model, features, test_seasons=test_seasons,
                                   min_train_season=FIRST_TRAIN_SEASON)
    df["p_model_tip"] = B.walk_forward(df, make_model, FEATURES_TIP, test_seasons=test_seasons,
                                       min_train_season=FIRST_TRAIN_SEASON)
    out: dict = {"model": MODEL_NAME, "version": MODEL_VERSION, "features": features,
                 "dev_seasons": DEV_SEASONS, "holdout_seasons": HOLDOUT_SEASONS}

    # 1. Accuracy of forecasts by season, vs sportsbook close
    rows = []
    for s, g in df[df.p_model.notna()].groupby("season"):
        r = {"season": int(s), "n": len(g),
             "model": M.log_loss(g.home_win, g.p_model),
             "model_tip": M.log_loss(g.home_win, g.p_model_tip),
             "elo": M.log_loss(g.home_win, g.elo_p)}
        b = g[g.p_book_close.notna()]
        if len(b):
            r["n_book"] = len(b)
            r["book_close"] = M.log_loss(b.home_win, b.p_book_close)
            r["model_same_games"] = M.log_loss(b.home_win, b.p_model)
        k = g[g.k5_mid_home.notna()] if "k5_mid_home" in g else g.iloc[:0]
        if len(k):
            r["n_kalshi"] = len(k)
            r["kalshi_close"] = M.log_loss(k.home_win, k.k5_mid_home.clip(0.01, 0.99))
            r["model_kalshi_games"] = M.log_loss(k.home_win, k.p_model)
        rows.append(r)
    out["by_season"] = rows

    def pooled(seasons):
        g = df[df.season.isin(seasons) & df.p_model.notna() & df.p_book_close.notna()]
        return {"n": len(g), "model": M.summarize(g.home_win, g.p_model),
                "model_tip": M.summarize(g.home_win, g.p_model_tip),
                "book_close": M.summarize(g.home_win, g.p_book_close),
                "model_minus_book": M.paired_logloss_diff(g.home_win, g.p_model, g.p_book_close)}

    out["pooled_dev"] = pooled(DEV_SEASONS)
    out["pooled_holdout"] = pooled(HOLDOUT_SEASONS)
    out["calibration_dev"] = M.reliability_table(
        *df[df.season.isin(DEV_SEASONS) & df.p_model.notna()][["home_win", "p_model"]].values.T).to_dict("records")

    # 2. Does the model add anything to the closing line?
    bt = B.blend_test(df[df.p_book_close.notna() & df.p_model.notna()], "p_model", "p_book_close",
                      test_seasons=[s for s in test_seasons if s >= 2012], min_train_season=2011)
    out["blend"] = {"coef_market": bt.attrs["coef_market"], "coef_model": bt.attrs["coef_model"],
                    "by_season": bt.to_dict("records")}

    # 3. Betting simulations
    sims = {}
    for name, seasons in (("dev", DEV_SEASONS), ("holdout", HOLDOUT_SEASONS)):
        g = df[df.season.isin(seasons)]
        for edge in (0.02, 0.05):
            rule = B.BetRule(min_edge=edge)
            sims[f"{name} seasons, closing line, edge>={edge:.0%}"] = B.summarize_bets(
                B.sportsbook_bets(g, "p_model", "ml_home_close", "ml_away_close", rule))
        if "ml_home_open_dk" in g and g.ml_home_open_dk.notna().any():
            sims[f"{name} seasons, DraftKings opening line, edge>=2%"] = B.summarize_bets(
                B.sportsbook_bets(g, "p_model", "ml_home_open_dk", "ml_away_open_dk", B.BetRule(0.02)))
    out["sims_sportsbook"] = sims
    out["kalshi"] = kalshi_analysis(df)
    out["totals"] = totals_analysis(df, test_seasons)
    ds.games = df
    return out


def totals_analysis(df: pd.DataFrame, test_seasons: list[int]) -> dict:
    """Over/under vs the SportsbookReview closing total. Walk-forward linear
    fit of total points on the ratings' predicted total; bet over/under at
    -110 when the prediction differs from the line by >= `gap` points."""
    from sklearn.linear_model import LinearRegression

    d = df.dropna(subset=["rr_pred_total", "total_sbr"]).copy()
    d["points"] = d.home_score + d.away_score
    d = d.sort_values("tip_utc")
    d["pred_total"] = np.nan
    for s in [s for s in test_seasons if s in set(d.season)]:
        for per, chunk in d[d.season == s].groupby(d.tip_utc.dt.tz_convert(None).dt.to_period("M")):
            start = per.start_time.tz_localize("UTC")
            tr = d[(d.tip_utc < start) & (d.season >= FIRST_TRAIN_SEASON)]
            if len(tr) < 500:
                continue
            lr = LinearRegression().fit(tr[["rr_pred_total"]], tr.points)
            d.loc[chunk.index, "pred_total"] = lr.predict(chunk[["rr_pred_total"]])
    d = d.dropna(subset=["pred_total"])
    out = {"mae_model": float((d.pred_total - d.points).abs().mean()),
           "mae_line": float((d.total_sbr - d.points).abs().mean()), "n": len(d), "bets": {}}
    for gap in (3, 6, 9):
        b = d[(d.pred_total - d.total_sbr).abs() >= gap]
        b = b[b.points != b.total_sbr]
        over = b.pred_total > b.total_sbr
        won = np.where(over, b.points > b.total_sbr, b.points < b.total_sbr)
        out["bets"][f"gap{gap}"] = {"bets": len(b), "win_rate": float(won.mean()) if len(b) else None,
                                    "roi_at_-110": float((won * (100 / 110) - (~won)).mean()) if len(b) else None}
    return out


def kalshi_analysis(df: pd.DataFrame) -> dict:
    """Kalshi-specific tests on games with Kalshi prices."""
    if "k5_mid_home" not in df:
        return {}
    k = df[df.k5_mid_home.notna()].copy()
    res: dict = {"games": len(k), "seasons": sorted(int(s) for s in k.season.unique())}
    if k.empty:
        return res
    res["avg_spread_5m"] = float(k.k5_spread.mean())
    res["avg_overround_5m"] = float((k.k5_buy_home + k.k5_buy_away - 1).mean())
    kk = k[k.p_book_close.notna()]
    res["kalshi_vs_book"] = {
        "n": len(kk),
        "kalshi_mid_ll": M.log_loss(kk.home_win, kk.k5_mid_home.clip(0.01, 0.99)),
        "book_close_ll": M.log_loss(kk.home_win, kk.p_book_close),
        "model_ll": M.log_loss(kk.home_win, kk.p_model) if kk.p_model.notna().all() else None,
        "model_tip_ll": M.log_loss(kk.home_win, kk.p_model_tip) if kk.p_model_tip.notna().all() else None,
        "mean_abs_diff": float((kk.k5_mid_home - kk.p_book_close).abs().mean()),
    }
    # Favourite-longshot check: Kalshi price vs how often that side won.
    both = pd.concat([
        pd.DataFrame({"price": k.k5_mid_home, "won": k.home_win}),
        pd.DataFrame({"price": 1 - k.k5_mid_home, "won": 1 - k.home_win})])
    both["bucket"] = pd.cut(both.price, [0, .15, .3, .45, .55, .7, .85, 1.0])
    res["calibration_5m"] = [
        {"bucket": str(b), "n": int(len(g)), "avg_price": float(g.price.mean()),
         "won": float(g.won.mean())}
        for b, g in both.groupby("bucket", observed=True)]

    sims = {}
    for o in (5, 60, 180):
        if f"k{o}_buy_home" not in k:
            continue
        for edge in (0.0, 0.02, 0.05):
            bt = B.kalshi_bets(k, "p_model", f"k{o}_buy_home", f"k{o}_buy_away",
                               rule=B.BetRule(min_edge=edge))
            sims[f"model, taker, T-{o}m, edge>={edge:.0%}"] = B.summarize_bets(bt)
        mk = _maker_bets(k, "p_model", o, B.BetRule(min_edge=0.02))
        for mode, b in mk.items():
            sims[f"model, maker bid at T-{o}m, fill={mode}"] = B.summarize_bets(b)
    # Sportsbook close as the forecast, Kalshi 5 min before tip. The close is
    # taken at about tip-off, so only the T-5m version is free of look-ahead.
    for edge in (0.0, 0.02):
        bt = B.kalshi_bets(k, "p_book_close", "k5_buy_home", "k5_buy_away", rule=B.BetRule(min_edge=edge))
        sims[f"book close, taker, T-5m, edge>={edge:.0%}"] = B.summarize_bets(bt)
    res["sims"] = sims
    return res


def _maker_bets(k: pd.DataFrame, p_col: str, o: int, rule: B.BetRule) -> dict:
    """Resting bids posted at the best bid `o` minutes before tip and left
    until tip. The decision uses only what was known when posting; a bet
    counts only if the simulated order filled. `strict` = the price later
    traded through our level (we were last in the queue); `touch` = it
    traded at our level (an upper bound on fills)."""
    d = k.copy()
    d["mk_bid_home"], d["mk_bid_away"] = d[f"k{o}_bid_home"], d[f"k{o}_bid_away"]
    dec = B.kalshi_bets(d, p_col, "mk_bid_home", "mk_bid_away", maker=True, rule=rule)
    out = {}
    for mode in ("strict", "touch"):
        if dec.empty:
            out[mode] = dec
            continue
        fills = d.set_index("game_id")
        keep = [fills.at[g, f"k{o}_fill_{side}_{mode}"] == 1 for g, side in zip(dec.game_id, dec.side)]
        out[mode] = dec[keep].reset_index(drop=True)
        out[mode].attrs["decided"] = len(dec)
    return out


# --------------------------------------------------------------- predictions

def fit_production(ds: Dataset, features: list[str] | None = None):
    features = features or FEATURES
    train = ds.games[(ds.games.season >= FIRST_TRAIN_SEASON)].dropna(subset=features + ["home_win"])
    model = make_model().fit(train[features].values, train.home_win.values.astype(int))
    return model, features


def missing_recent_results(ds: Dataset) -> int:
    """Games whose tip-off was over 4 hours ago but have no result in the data."""
    now = pd.Timestamp.now(tz="UTC")
    return int((ds.upcoming.tip_utc < now - pd.Timedelta(hours=4)).sum())


def predict_upcoming(ds: Dataset, days_ahead: float = 2, now: pd.Timestamp | None = None) -> pd.DataFrame:
    """Games whose injury reports are in for both teams use the model that
    knows tonight's lineup (FEATURES_TIP); the rest use last game's lineup."""
    model, features = fit_production(ds)
    up = ds.upcoming.copy()
    now = now if now is not None else pd.Timestamp.now(tz="UTC")
    up = up[(up.tip_utc > now - pd.Timedelta(hours=1)) & (up.tip_utc < now + pd.Timedelta(days=days_ahead))]
    up = up.dropna(subset=features)
    if up.empty:
        return up
    up["p_home"] = model.predict_proba(up[features].values)[:, 1]
    up["features"] = up[features].to_dict("records")
    known = up.avail_known.fillna(False).astype(bool) if "avail_known" in up else pd.Series(False, up.index)
    if known.any():
        model_tip, feats_tip = fit_production(ds, FEATURES_TIP)
        k = known & up[feats_tip].notna().all(axis=1)
        up.loc[k, "p_home"] = model_tip.predict_proba(up.loc[k, feats_tip].values)[:, 1]
        up.loc[k, "features"] = pd.Series(up.loc[k, feats_tip].to_dict("records"), index=up.index[k])
    up["lineup_source"] = np.where(known, "injury_report", "last_game")
    up["features"] = [dict(f, lineup_source=src) for f, src in zip(up.features, up.lineup_source)]
    up["pred_margin"] = up.rr_pred_margin
    up["pred_total"] = up.rr_pred_total
    if ds.kalshi_markets is not None and len(ds.kalshi_markets):
        km = ds.kalshi_markets[ds.kalshi_markets.game_id.notna()].copy()
        km["game_id"] = km.game_id.astype(int)
        h = km[km.is_home].set_index("game_id")
        a = km[~km.is_home].set_index("game_id")
        up["kalshi_event"] = up.game_id.map(h.event_ticker)
        up["kalshi_home_ticker"] = up.game_id.map(h.ticker)
        up["kalshi_away_ticker"] = up.game_id.map(a.ticker)
    return up
