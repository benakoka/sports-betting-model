"""Score the ablation runs: log loss per season, each input's effect with a
95% interval (bootstrap over games), and blended-with-Kalshi results.

usage: analyze.py OUTDIR  -> prints markdown, writes OUTDIR/summary.json
"""
import glob, json, os, sys
import numpy as np, pandas as pd

out = sys.argv[1]
GROUPS = ["rotation", "fouls", "wowy", "shots", "refs", "defense", "travel", "lines"]
WEIGHTS = {2027: 0.5, 2026: 0.3, 2025: 0.2}  # this season counts most
rows = pd.read_parquet(f"{out}/eval_rows.parquet")
for f in sorted(glob.glob(f"{out}/p_*.parquet")):
    rows = rows.join(pd.read_parquet(f))
cfgs = [c[2:-8] for c in map(os.path.basename, sorted(glob.glob(f"{out}/p_*.parquet")))]
rows = rows.dropna(subset=cfgs)
p = rows[cfgs].clip(1e-4, 1 - 1e-4)
y = rows.y.values[:, None]
ll = -(y * np.log(p.values) + (1 - y) * np.log(1 - p.values))
L = pd.DataFrame(ll, columns=cfgs, index=rows.index)
L["season"], L["game_id"], L["stat"] = rows.season, rows.game_id, rows.stat
rng = np.random.default_rng(0)


def diff_ci(a, b, d):
    """mean(L[a]-L[b]) with a 95% bootstrap interval over games."""
    x = (d[a] - d[b]).groupby(d.game_id).agg(["sum", "size"])
    s, n = x["sum"].values, x["size"].values
    est = s.sum() / n.sum()
    idx = rng.integers(0, len(s), (400, len(s)))
    bs = s[idx].sum(1) / n[idx].sum(1)
    return est, np.percentile(bs, 2.5), np.percentile(bs, 97.5)


res = {"n": L.groupby("season").size().to_dict(), "ll": {}, "effects": {}}
for c in cfgs:
    res["ll"][c] = L.groupby("season")[c].mean().to_dict()
lines = ["| input | season | added to base (Δ log loss) | removed from all (Δ log loss) |", "|---|---|---|---|"]
for g in GROUPS:
    res["effects"][g] = {}
    for season in sorted(L.season.unique()):
        d = L[L.season == season]
        e = {}
        if f"plus_{g}" in d:
            e["plus"] = diff_ci(f"plus_{g}", "base", d)
        if f"minus_{g}" in d and "all" in d:
            e["minus"] = diff_ci("all", f"minus_{g}", d)
        res["effects"][g][int(season)] = e
        fmt = lambda t: f"{t[0]*1e4:+.1f} [{t[1]*1e4:+.1f}, {t[2]*1e4:+.1f}]" if t else "–"  # noqa: E731
        lines.append(f"| {g} | {season} | {fmt(e.get('plus'))} | {fmt(e.get('minus'))} |")
    w = {k: sum(WEIGHTS[s] * res["effects"][g][s][k][0] for s in WEIGHTS if s in res["effects"][g]
                and k in res["effects"][g][s]) for k in ("plus", "minus")}
    res["effects"][g]["weighted"] = w
print("Δ log loss x 10^4 (negative = the input helps); 95% interval over games\n")
print("\n".join(lines))
print("\nweighted (2026-27 x0.5, 2025-26 x0.3, 2024-25 x0.2):")
for g in GROUPS:
    w = res["effects"][g]["weighted"]
    print(f"  {g:<9} plus {w['plus']*1e4:+.2f}  minus {w['minus']*1e4:+.2f}")
print("\nlog loss by season:")
print(pd.DataFrame(res["ll"]).T.round(5).to_string())

# per stat this season for the main configs
main = [c for c in ("base", "all", "chosen") if c in L]
print("\n2026-27 by stat:")
print(L[L.season == 2027].groupby("stat")[main].mean().round(5).to_string())
json.dump(res, open(f"{out}/summary.json", "w"), default=float, indent=1)

# ---- against Kalshi this season: the live trader blends 30% model / 70% Kalshi (log-odds)
import os
if os.path.exists(f"{out}/prices.parquet"):
    px = pd.read_parquet(f"{out}/prices.parquet").reindex(rows.index)
    lines = []
    for tag in ("t60", "t5"):
        m = px[f"mid_{tag}"]
        ok = m.notna() & (rows.season == 2027)
        d = rows[ok]
        mm = m[ok].clip(1e-4, 1 - 1e-4)
        lg = lambda q: np.log(q / (1 - q))  # noqa: E731
        yy = d.y.values

        def LLc(q):
            q = np.clip(q, 1e-4, 1 - 1e-4)
            return -(yy * np.log(q) + (1 - yy) * np.log(1 - q))
        Lk = pd.DataFrame({"kalshi": LLc(mm.values)}, index=d.index)
        for c in cfgs:
            b = 1 / (1 + np.exp(-(0.3 * lg(d[c].clip(1e-4, 1 - 1e-4)) + 0.7 * lg(mm))))
            Lk[c] = LLc(b.values)
        Lk["game_id"] = d.game_id
        res[f"kalshi_{tag}"] = {c: float(Lk[c].mean()) for c in ["kalshi"] + cfgs}
        print(f"\n2026-27 vs Kalshi at {tag} (n={len(d)}): Kalshi alone {Lk.kalshi.mean():.5f}")
        for c in [c for c in ("base", "all", "chosen") if c in Lk]:
            e = diff_ci(c, "kalshi", Lk)
            print(f"  30/70 blend with {c:<7} {Lk[c].mean():.5f}  vs Kalshi {e[0]*1e4:+.1f} [{e[1]*1e4:+.1f}, {e[2]*1e4:+.1f}] x1e-4")
        for g in GROUPS:
            parts = []
            if f"plus_{g}" in Lk:
                e = diff_ci(f"plus_{g}", "base", Lk)
                parts.append(f"added {e[0]*1e4:+.1f} [{e[1]*1e4:+.1f}, {e[2]*1e4:+.1f}]")
            if f"minus_{g}" in Lk and "all" in Lk:
                e = diff_ci("all", f"minus_{g}", Lk)
                parts.append(f"removed-from-all {e[0]*1e4:+.1f} [{e[1]*1e4:+.1f}, {e[2]*1e4:+.1f}]")
            print(f"    {g:<9} " + "  ".join(parts))
    json.dump(res, open(f"{out}/summary.json", "w"), default=float, indent=1)
