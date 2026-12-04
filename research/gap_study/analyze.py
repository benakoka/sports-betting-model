import sys, numpy as np, pandas as pd
from sbm.modeling.odds import kalshi_fee
rows = pd.read_pickle(sys.argv[1])
P = sys.argv[2] if len(sys.argv) > 2 else "p_live"
T = sys.argv[3] if len(sys.argv) > 3 else "t60"
d = rows.dropna(subset=[P, f"mid_{T}"]).copy()
d["mid"] = d[f"mid_{T}"]; d["bid"] = d[f"bid_{T}"]; d["ask"] = d[f"ask_{T}"]
d["spread"] = d.ask - d.bid
d["p"] = d[P].clip(1e-4, 1-1e-4)
d["gap"] = d.p - d.mid
d["agap"] = d.gap.abs()
# side the model likes
yes = d.gap > 0
d["side_mid"] = np.where(yes, d.mid, 1 - d.mid)
d["side_p"] = np.where(yes, d.p, 1 - d.p)
d["side_y"] = np.where(yes, d.y, 1 - d.y)
d["side_ask"] = np.where(yes, d.ask, 1 - d.bid)
d["realized"] = d.side_y - d.side_mid          # realized edge vs mid, model's side
bins = [0, .03, .06, .10, .15, .20, .30, 1.01]
d["b"] = pd.cut(d.agap, bins, right=False)
def boot(x, n=400):
    x = np.asarray(x); 
    if len(x) < 5: return (np.nan, np.nan)
    # cluster bootstrap by game would be better; use game clusters
    return np.percentile([x[np.random.randint(0, len(x), len(x))].mean() for _ in range(n)], [2.5, 97.5])
def gboot(g, col, n=400):
    gs = g.groupby("game_id")[col].agg(["sum", "size"])
    s, c = gs["sum"].values, gs["size"].values
    if len(s) < 5: return (np.nan, np.nan)
    rng = np.random.default_rng(0)
    vals = []
    for _ in range(n):
        i = rng.integers(0, len(s), len(s)); vals.append(s[i].sum() / c[i].sum())
    return np.percentile(vals, [2.5, 97.5])
# taker ROI at ask, after fee, on the model's side (price range 5-95c)
fee = np.array([kalshi_fee(a, 100) / 100 if 0 < a < 1 else np.nan for a in d.side_ask])
d["cost"] = d.side_ask + fee
d["roi"] = (d.side_y - d.cost) / d.cost
d["tradeable"] = d.side_ask.between(0.05, 0.95)
out = []
for b, g in d.groupby("b", observed=True):
    lo, hi = gboot(g, "realized")
    t = g[g.tradeable]
    rlo, rhi = gboot(t, "roi") if len(t) else (np.nan, np.nan)
    out.append({"gap": str(b), "n": len(g), "share": len(g) / len(d), "games": g.game_id.nunique(),
                "model_gap_c": 100 * g.agap.mean(), "real_edge_c": 100 * g.realized.mean(),
                "ci_lo": 100 * lo, "ci_hi": 100 * hi, "kept_share": g.realized.mean() / g.agap.mean(),
                "taker_roi": t.roi.mean() if len(t) else np.nan, "roi_lo": rlo, "roi_hi": rhi,
                "spread_c": 100 * g.spread.mean()})
res = pd.DataFrame(out)
pd.set_option("display.width", 250); pd.set_option("display.max_columns", 30)
print(f"== {P} at {T}: {len(d)} markets, {d.game_id.nunique()} games")
print(res.round(3).to_string(index=False))
d.to_pickle(sys.argv[1].replace(".pkl", f"_{P}_{T}_gap.pkl"))
