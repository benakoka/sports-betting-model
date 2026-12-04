"""Build per-market rows (2026-27 season, optionally 2025-26) with
pre-game model p (no lineup), live-style model p (oracle+matchup), Kalshi prices at T-180/60/5."""
import logging, sys, pandas as pd
from sbm.modeling.nba import prop_pipeline as PP, prop_markets as PM, props as P
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
seasons = [int(s) for s in sys.argv[1].split(",")]
stats = ["points","rebounds","assists","threes","pra","steals","blocks"]
feat, rows = PP.build_eval_rows(stats, seasons=tuple([2026, 2027]))
rows = rows[rows.season.isin(seasons)].copy()
feat = P.add_matchup_features(feat)
rows.to_pickle(f"/home/user/gapwork/rows_raw_{sys.argv[1]}.pkl")
mk = PM.attach_games(PM.load_prop_markets(stats), sorted(rows.season.unique().tolist()))
candles = PM.sync_prop_candles(mk[mk.ticker.isin(set(rows.ticker))], rps=8)
pre = P.walk_forward_probs(feat, rows, stats)
rows["p_pre"], rows["mu_pre"] = pre.p_model, pre.mu
live = P.walk_forward_probs(feat, rows, stats, oracle=True, matchup=PP.LIVE_MATCHUP)
rows["p_live"], rows["mu_live"] = live.p_model, live.mu
for t in (180, 60, 5):
    rows = PP.attach_prices(rows, candles, t)
# also player context for diagnostics
keep = ["game_id","athlete_id","min_ewm10","min_ewm3","min_last","dnp_streak","played_last","starter_f",
        "team_out_tonight","team_newly_out","team_back_in","start_ewm"]
keep = [k for k in keep if k in feat.columns]
rows = rows.merge(feat[keep].drop_duplicates(["game_id","athlete_id"]), on=["game_id","athlete_id"], how="left", suffixes=("","_f"))
rows.to_pickle(f"/home/user/gapwork/rows_{sys.argv[1]}.pkl")
print("done", len(rows))
