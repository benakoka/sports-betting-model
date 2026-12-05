import sys, json, time, threading, logging
from concurrent.futures import ThreadPoolExecutor, as_completed
import pandas as pd
sys.path.insert(0, "src")
from sbm.modeling.kalshi_history import _Api, list_series_markets, _candle_rows
logging.basicConfig(level=logging.INFO)
OUT = "data/cashout"
import os; os.makedirs(OUT, exist_ok=True)
series = sys.argv[1:]
api = _Api(rps=20)
mk = []
for s in series:
    df = list_series_markets(s, api)
    df = df[df.source == "live"]
    mk.append(df)
    print(s, len(df), flush=True)
mk = pd.concat(mk)
mk["game"] = mk.event_ticker.str.split("-").str[1]
keep = ["ticker","event_ticker","series_ticker","game","result","status","settlement_ts","close_time","occurrence_datetime","volume_fp","title","yes_sub_title","open_time"]
mk = mk[[c for c in keep if c in mk]]
mk.to_parquet(f"{OUT}/markets_{'_'.join(series)}.parquet")
games = pd.read_parquet(f"{OUT}/game_end.parquet") if os.path.exists(f"{OUT}/game_end.parquet") else None
if games is None:
    g = mk[mk.series_ticker=="KXNBAGAME"].groupby("game").settlement_ts.max().rename("end").reset_index()
    g.to_parquet(f"{OUT}/game_end.parquet"); games = g
mk = mk.merge(games, on="game")
mk = mk[mk.status.isin(["finalized","settled","determined"]) & mk.end.notna()]
print("markets to fetch", len(mk), flush=True)
lock = threading.Lock(); rows = []
jobs = []
for (s, game), g in mk.groupby(["series_ticker","game"]):
    for i in range(0, len(g), 50):
        jobs.append(g.iloc[i:i+50])
def run(g):
    e = int(g.end.iloc[0].timestamp()); s = e - 3*3600
    d = api.get("markets/candlesticks", {"market_tickers": ",".join(g.ticker), "start_ts": s, "end_ts": e+120, "period_interval": 1}) or {}
    out = []
    for m in d.get("markets", []):
        out += _candle_rows(m.get("market_ticker") or m.get("ticker"), 1, m.get("candlesticks", []))
    return out
n=0
with ThreadPoolExecutor(6) as ex:
    for f in as_completed([ex.submit(run, j) for j in jobs]):
        rows += f.result(); n+=1
        if n % 200 == 0: print(n, len(jobs), len(rows), flush=True)
pd.DataFrame(rows).to_parquet(f"{OUT}/candles_{'_'.join(series)}.parquet")
print("done", len(rows))
