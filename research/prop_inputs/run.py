"""Walk-forward ablation: base live prop model vs base + each input group,
and everything vs everything-minus-each. Monthly refit on all earlier games.

usage: run.py OUTDIR config_name [groups,comma,separated]
writes OUTDIR/p_<config>.parquet (row index -> p)
"""
import logging, sys, time
import numpy as np, pandas as pd
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
from sbm.modeling.nba import props as P
from sbm.modeling.nba.prop_pipeline import LIVE_MATCHUP

out, name = sys.argv[1], sys.argv[2]
groups = tuple(g for g in (sys.argv[3] if len(sys.argv) > 3 else "").split(",") if g)
feat = pd.read_parquet(f"{out}/feat.parquet")
rows = pd.read_parquet(f"{out}/eval_rows.parquet")
t = time.time()
res = P.walk_forward_probs(feat, rows, sorted(rows.stat.unique()), oracle=True, matchup=LIVE_MATCHUP,
                           extra=groups, train_from_season=2021,
                           seed=int(__import__("os").environ.get("SEED", "0")))
res[["p_model"]].rename(columns={"p_model": name}).to_parquet(f"{out}/p_{name}.parquet")
logging.info("%s done in %.0fs", name, time.time() - t)
