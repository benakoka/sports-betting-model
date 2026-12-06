"""Build the feature table and scored rows for the prop-input study.

rows: Kalshi prop markets 2025-26 + 2026-27 (player played, settled yes/no)
      plus synthetic Kalshi-style ladders for 2024-25 (no Kalshi props then).
Output: /tmp/work/feat.parquet, /tmp/work/eval_rows.parquet
"""
import logging, sys, time
import numpy as np, pandas as pd
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
from sbm.modeling.nba import props as P, props_extra as X, prop_pipeline as PP, data as D

OUT = sys.argv[1] if len(sys.argv) > 1 else "/tmp/work"
STATS = ["points", "rebounds", "assists", "threes", "pra", "steals", "blocks"]
LADDER = {"points": [10, 15, 20, 25, 30], "rebounds": [4, 6, 8, 10, 12], "assists": [2, 4, 6, 8, 10],
          "threes": [1, 2, 3, 4, 5], "pra": [15, 20, 25, 30, 35, 40], "steals": [1, 2, 3], "blocks": [1, 2, 3]}

t0 = time.time()
box = P.add_missing_absences(P.load_box(list(range(2020, 2028))))
feat = P.add_matchup_features(P.build_features(box))
log = logging.getLogger("build")
log.info("base features %s in %.0fs", feat.shape, time.time() - t0)
off = D.load_espn_officials(feat.game_id.unique().tolist())
feat = X.add_extra_features(feat, X.GROUPS, officials=off)
feat = P.add_game_lines(feat)
log.info("all features %s in %.0fs", feat.shape, time.time() - t0)
feat.to_parquet(f"{OUT}/feat.parquet")

k = pd.read_parquet(f"{OUT}/rows.parquet")
k = k[["ticker", "game_id", "athlete_id", "stat", "threshold", "tip_utc", "season", "y"]].copy()
k["src"] = "kalshi"
# synthetic ladders for 2024-25 on players who played >= 20 min on average (Kalshi lists ~rotation players)
f = feat[(feat.season == 2025) & feat.played & (feat.min_ewm10 >= 20) & (feat.played_before >= 10)]
syn = []
for s, th in LADDER.items():
    v = P.stat_value(f, s).values
    for n in th:
        syn.append(pd.DataFrame({"ticker": None, "game_id": f.game_id.values, "athlete_id": f.athlete_id.values,
                                 "stat": s, "threshold": float(n), "tip_utc": f.tip_utc.values,
                                 "season": 2025, "y": (v >= n).astype(int), "src": "synthetic"}))
rows = pd.concat([k] + syn, ignore_index=True)
rows["tip_utc"] = pd.to_datetime(rows.tip_utc, utc=True)
rows.to_parquet(f"{OUT}/eval_rows.parquet")
log.info("rows %s by season %s", len(rows), rows.groupby("season").size().to_dict())
