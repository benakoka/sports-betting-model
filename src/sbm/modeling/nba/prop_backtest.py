"""Walk-forward backtest of the player prop model against Kalshi prices, plus
model-free checks of the prop markets themselves (spreads, calibration,
ladder consistency).

Seasons: ESPN numbering (2026 = 2025-26). Kalshi prop markets exist from
2025-11-19, so the scored period is 2025-26 (design) and 2026-27 to date
(holdout). The model is refit monthly on all player-games before the month.
"""

from __future__ import annotations

import logging

import numpy as np
import pandas as pd

from .. import metrics as M
from ..odds import logit
from . import prop_pipeline as PP

log = logging.getLogger(__name__)

DESIGN = [2026]
HOLDOUT = [2027]
TIMINGS = [180, 60, 5]  # minutes before tip


def _ll(y, p):
    return M.log_loss(np.asarray(y), np.clip(np.asarray(p, float), 1e-4, 1 - 1e-4))


def accuracy_table(rows: pd.DataFrame, cols: dict[str, str]) -> pd.DataFrame:
    """Log loss per stat and season for each probability column, on rows
    where every column is present."""
    out = []
    need = list(cols.values())
    d = rows.dropna(subset=need)
    for (stat, season), g in d.groupby(["stat", "season"]):
        r = {"stat": stat, "season": season, "n": len(g)}
        for name, c in cols.items():
            r[name] = _ll(g.y, g[c])
        out.append(r)
    for season, g in d.groupby("season"):
        r = {"stat": "ALL", "season": season, "n": len(g)}
        for name, c in cols.items():
            r[name] = _ll(g.y, g[c])
        out.append(r)
    return pd.DataFrame(out)


def paired(rows, a, b, seasons):
    d = rows[rows.season.isin(seasons)].dropna(subset=[a, b])
    if d.empty:
        return {}
    r = M.paired_logloss_diff(d.y.values, np.clip(d[a].values, 1e-4, 1 - 1e-4),
                              np.clip(d[b].values, 1e-4, 1 - 1e-4))
    r["n"] = len(d)
    return r


def blend(rows: pd.DataFrame, p_market: str, p_model: str) -> dict:
    """Fit y ~ a*logit(market) + b*logit(model) on design seasons, score on
    holdout. b ~ 0 means the model adds nothing the market lacks."""
    from sklearn.linear_model import LogisticRegression

    d = rows.dropna(subset=[p_market, p_model]).copy()
    pm_ = d[p_market].astype(float).clip(1e-4, 1 - 1e-4)
    pp_ = d[p_model].astype(float).clip(1e-4, 1 - 1e-4)
    d["_m"], d["_p"] = logit(pm_.values), logit(pp_.values)
    tr, te = d[d.season.isin(DESIGN)], d[d.season.isin(HOLDOUT)]
    if len(tr) < 500 or len(te) < 100:
        return {}
    lr = LogisticRegression(C=1e6).fit(tr[["_m", "_p"]].values, tr.y.values)
    pb = lr.predict_proba(te[["_m", "_p"]].values)[:, 1]
    lm = LogisticRegression(C=1e6).fit(tr[["_m"]].values, tr.y.values)
    pm = lm.predict_proba(te[["_m"]].values)[:, 1]
    return {"coef_market": float(lr.coef_[0][0]), "coef_model": float(lr.coef_[0][1]),
            "n_holdout": len(te), "ll_market": _ll(te.y, te[p_market]),
            "ll_market_recal": _ll(te.y, pm), "ll_blend": _ll(te.y, pb),
            "ll_model": _ll(te.y, te[p_model])}


def ladder_violations(rows: pd.DataFrame, tag: str) -> dict:
    """Same player/stat/game: YES on a higher threshold can never be worth
    more than YES on a lower one. A violation you could trade: the higher
    threshold's YES bid above the lower threshold's YES ask."""
    b, a = f"bid_{tag}", f"ask_{tag}"
    d = rows.dropna(subset=[b, a]).sort_values("threshold")
    n_pairs = n_viol = 0
    gains = []
    for _, g in d.groupby(["game_id", "athlete_id", "stat"]):
        if len(g) < 2:
            continue
        bids, asks = g[b].values, g[a].values
        for i in range(len(g) - 1):
            n_pairs += 1
            # sell YES high (receive bid_hi), buy YES low (pay ask_lo)
            edge = bids[i + 1] - asks[i]
            if edge > 0:
                n_viol += 1
                gains.append(edge)
    return {"pairs": n_pairs, "violations": n_viol,
            "avg_edge_c": float(np.mean(gains) * 100) if gains else 0.0}


def spread_table(rows: pd.DataFrame, tag: str) -> pd.DataFrame:
    b, a = f"bid_{tag}", f"ask_{tag}"
    d = rows.dropna(subset=[b, a]).copy()
    d = d[(d[b] > 0) & (d[a] < 1)]
    d["mid"] = (d[b] + d[a]) / 2
    d["spread_c"] = (d[a] - d[b]) * 100
    d["bucket"] = pd.cut(d.mid, [0, .1, .25, .4, .6, .75, .9, 1])
    t = d.groupby(["stat", "bucket"], observed=True).spread_c.agg(["size", "median", "mean"]).reset_index()
    return t


def run(rows: pd.DataFrame, candles: pd.DataFrame) -> dict:
    """rows: output of walk_forward_probs, with p_model and (if run) p_oracle."""
    res: dict = {}
    for t in TIMINGS:
        rows = PP.attach_prices(rows, candles, t)
    tags = [f"t{t}" for t in TIMINGS]
    have_oracle = "p_oracle" in rows

    # ---- 1. model alone (all rows where the player played)
    cols = {"model": "p_model"}
    if have_oracle:
        cols["model_knowing_lineups"] = "p_oracle"
    res["accuracy_all"] = accuracy_table(rows, cols)

    # ---- 2. model vs Kalshi on the same markets
    for tag in tags:
        c = {"kalshi_mid": f"mid_{tag}", "model": "p_model"}
        if have_oracle:
            c["model_knowing_lineups"] = "p_oracle"
        res[f"vs_kalshi_{tag}"] = accuracy_table(rows, c)
        res[f"paired_{tag}_design"] = paired(rows, "p_model", f"mid_{tag}", DESIGN)
        res[f"paired_{tag}_holdout"] = paired(rows, "p_model", f"mid_{tag}", HOLDOUT)
        res[f"blend_{tag}"] = blend(rows, f"mid_{tag}", "p_model")
        if have_oracle:
            res[f"blend_oracle_{tag}"] = blend(rows, f"mid_{tag}", "p_oracle")

    # ---- 3. Kalshi calibration (both settled and priced)
    d = rows.dropna(subset=["mid_t5"])
    res["calibration_kalshi_t5"] = PP.calibration(d.y, d.mid_t5)
    res["calibration_model"] = PP.calibration(rows.dropna(subset=["p_model"]).y,
                                               rows.dropna(subset=["p_model"]).p_model)
    res["spreads_t60"] = spread_table(rows, "t60")
    res["ladder_t60"] = ladder_violations(rows, "t60")
    res["ladder_t5"] = ladder_violations(rows, "t5")

    # ---- 4. betting simulations
    bets = []
    for tag, mins in zip(tags, TIMINGS):
        for seasons, label in ((DESIGN, "design"), (HOLDOUT, "holdout")):
            sub = rows[rows.season.isin(seasons)]
            for edge in (0.0, 0.05, 0.10):
                b = PP.taker_bets(sub, "p_model", tag, min_edge=edge)
                bets.append({"strategy": f"model, taker, T-{mins}m, edge>={edge:.0%}", "seasons": label,
                             **PP.summarize(b)})
            b = PP.maker_bets(sub, candles, "p_model", tag, mins, min_edge=0.03)
            bets.append({"strategy": f"model, maker at best bid, T-{mins}m, edge>=3%, fill=trade-through",
                         "seasons": label, **PP.summarize(b)})
            if have_oracle:
                b = PP.taker_bets(sub, "p_oracle", tag, min_edge=0.05)
                bets.append({"strategy": f"model knowing lineups (not live-usable), taker, T-{mins}m, edge>=5%",
                             "seasons": label, **PP.summarize(b)})
    # model-free: sell longshots (buy NO when YES ask <= 10c)
    for seasons, label in ((DESIGN, "design"), (HOLDOUT, "holdout")):
        sub = rows[rows.season.isin(seasons)].copy()
        sub["p_one"] = 0.0  # "certain NO": takes NO whenever priced in range
        lo = sub[(sub.ask_t5 <= 0.10) & (sub.ask_t5 > 0)]
        b = PP.taker_bets(lo, "p_one", "t5", min_edge=-1, min_price=0.85, max_price=0.99)
        bets.append({"strategy": "no model: buy NO when YES ask <= 10c, T-5m", "seasons": label,
                     **PP.summarize(b)})
        hi = sub[(sub.bid_t5 >= 0.90)]
        sub2 = hi.copy()
        sub2["p_one"] = 1.0
        b = PP.taker_bets(sub2, "p_one", "t5", min_edge=-1, min_price=0.85, max_price=0.99)
        bets.append({"strategy": "no model: buy YES when YES bid >= 90c, T-5m", "seasons": label,
                     **PP.summarize(b)})
    res["bets"] = pd.DataFrame(bets)
    res["rows"] = rows
    return res


def full_run(stats: list[str], *, oracle: bool = True, rps: float = 8.0) -> dict:
    """Everything `sbm model props-backtest` does: markets, prices, model
    walk-forward (pre-game and, optionally, lineup-aware), evaluation."""
    from . import prop_markets as PM
    from . import props as P

    feat, rows = PP.build_eval_rows(stats)
    mk = PM.attach_games(PM.load_prop_markets(stats), sorted(rows.season.unique().tolist()))
    candles = PM.sync_prop_candles(mk[mk.ticker.isin(set(rows.ticker))], rps=rps)
    pre = P.walk_forward_probs(feat, rows, stats)
    rows["p_model"], rows["mu"] = pre.p_model, pre.mu
    if oracle:
        orc = P.walk_forward_probs(feat, rows, stats, oracle=True)
        rows["p_oracle"] = orc.p_model
    rows = rows.dropna(subset=["p_model"])
    for c in ("p_model", "p_oracle", "mu"):
        if c in rows:
            rows[c] = rows[c].astype(float)
    res = run(rows, candles)
    res["n_markets_listed"] = len(mk)
    return res


def _md(df: pd.DataFrame, floatfmt: str = "{:.4f}") -> str:
    if df is None or len(df) == 0:
        return "_none_\n"
    cols = list(df.columns)
    lines = ["| " + " | ".join(map(str, cols)) + " |", "|" + "---|" * len(cols)]
    for r in df.itertuples(index=False):
        cells = []
        for v in r:
            if isinstance(v, float):
                cells.append("–" if np.isnan(v) else floatfmt.format(v))
            else:
                cells.append(str(v))
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines) + "\n"


def report_markdown(res: dict) -> str:
    out = ["# NBA player props: backtest output\n",
           "Seasons: 2026 = 2025-26 (design), 2027 = 2026-27 to date (holdout). Log loss, lower is "
           "better. `kalshi_mid` = mid of best bid/ask at the given time before tip, from 1-minute "
           "candles.\n"]
    out.append("## Model alone, every market whose player played\n")
    out.append(_md(res["accuracy_all"]))
    for t in TIMINGS:
        tag = f"t{t}"
        out.append(f"## Model vs Kalshi, {t} min before tip\n")
        out.append(_md(res[f"vs_kalshi_{tag}"]))
        for k in ("design", "holdout"):
            p = res.get(f"paired_{tag}_{k}") or {}
            if p:
                out.append(f"- {k}: model minus Kalshi = {p['diff']:+.4f} "
                           f"(95% CI {p['lo']:+.4f} to {p['hi']:+.4f}, n={p['n']})\n")
        for k in ("blend", "blend_oracle"):
            b = res.get(f"{k}_{tag}") or {}
            if b:
                who = "model" if k == "blend" else "lineup-aware model"
                out.append(f"- blend with {who} (fit on design, scored on holdout): weight market "
                           f"{b['coef_market']:.2f}, model {b['coef_model']:.2f}; log loss market "
                           f"{b['ll_market']:.4f}, blend {b['ll_blend']:.4f}\n")
        out.append("\n")
    out.append("## Kalshi calibration, 5 min before tip\n")
    out.append(_md(res["calibration_kalshi_t5"].astype({"bucket": str})))
    out.append("## Model calibration\n")
    out.append(_md(res["calibration_model"].astype({"bucket": str})))
    out.append("## Bid-ask spread 60 min before tip (cents)\n")
    out.append(_md(res["spreads_t60"].astype({"bucket": str}), "{:.1f}"))
    out.append("## Ladder consistency (higher threshold's YES bid above lower threshold's YES ask)\n")
    for k in ("ladder_t60", "ladder_t5"):
        v = res[k]
        out.append(f"- {k}: {v['violations']} of {v['pairs']} adjacent pairs\n")
    out.append("\n## Betting simulations (held to settlement, ROI per $ staked, after fees)\n")
    out.append("CIs are bootstrapped over markets; markets in the same game are correlated, so "
               "true uncertainty is wider.\n\n")
    b = res["bets"].copy()
    out.append(_md(b, "{:.3f}"))
    text = "".join(out)
    # blank line after headings and before tables/lists so it renders
    lines = []
    for ln in text.split("\n"):
        if lines and ln.startswith("#") and lines[-1] != "":
            lines.append("")
        if lines and (ln.startswith(("|", "- ")) and not lines[-1].startswith(("|", "- ")) and lines[-1] != ""):
            lines.append("")
        lines.append(ln)
        if ln.startswith("#"):
            lines.append("")
    return "\n".join(lines)
