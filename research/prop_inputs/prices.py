"""Kalshi bid/ask at T-60 and T-5 for the scored Kalshi rows -> OUTDIR/prices.parquet"""
import sys, pandas as pd
from sbm.modeling.nba import prop_markets as PM, prop_pipeline as PP
out = sys.argv[1]
rows = pd.read_parquet(f"{out}/eval_rows.parquet")
k = rows[rows.src == "kalshi"].copy()
c = PM.load_prop_candles(set(k.ticker))
for t in (60, 5):
    k = PP.attach_prices(k, c, t)
k[[c for c in k.columns if c[:4] in ("bid_", "ask_", "mid_")]].to_parquet(f"{out}/prices.parquet")
print(k[["mid_t60", "mid_t5"]].notna().groupby(k.season).mean())
