"""Summarize the live gap export (checks/gap_export.json.gz). Read-only; fetches public Kalshi market results."""
import gzip, json, sys, time, urllib.request, collections
from datetime import datetime, timezone
D = json.loads(gzip.decompress(open(sys.argv[1], "rb").read()))
preds = D["preds"]
print("tob_present", D["tob_present"], "n preds", len(preds))
cr = sorted(p["created_ms"] for p in preds)
f = lambda ms: datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%m-%d %H:%MZ")
print("pred runs from", f(cr[0]), "to", f(cr[-1]), "runs", len(set(p["created_ms"] for p in preds)))
# latest prediction per ticker made before tip-5min (what the paper trader would act on)
last = {}
for p in preds:
    if p.get("tip_ms") and p["created_ms"] <= p["tip_ms"] - 300_000:
        if p["kalshi_ticker"] not in last or p["created_ms"] > last[p["kalshi_ticker"]]["created_ms"]:
            last[p["kalshi_ticker"]] = p
def mid(t):
    if not t or t[1] is None or t[2] is None: return None
    b, a = float(t[1]), float(t[2])
    if b > 1.5 or a > 1.5: b, a = b / 100, a / 100
    if not (0 < b < a < 1): return None
    return (b + a) / 2, a - b
rows = []
for t, p in last.items():
    m = mid(p.get("tob_pred")); m5 = mid(p.get("tob_t5"))
    rows.append(dict(t=t, ev=p.get("kalshi_event"), player=p.get("player"), team=p.get("team"), stat=p["stat"], line=p["line"],
                     p=p["p_yes"], mu=p.get("pred_mean"), mins=p.get("pred_minutes"), tip=p["tip_ms"], made=p["created_ms"],
                     mid_pred=m[0] if m else None, spr_pred=m[1] if m else None, mid5=m5[0] if m5 else None))
print("tickers with a pre-tip prediction", len(rows), "with quote at pred time", sum(r["mid_pred"] is not None for r in rows),
      "with quote at T-5", sum(r["mid5"] is not None for r in rows))
# outcomes from Kalshi public API, by event
API = "https://external-api.kalshi.com/trade-api/v2/markets?limit=1000&event_ticker="
res = {}
for ev in sorted({r["ev"] for r in rows if r["ev"] and r["tip"] < time.time() * 1000 - 4 * 3600_000}):
    try:
        with urllib.request.urlopen(API + ev, timeout=20) as h:
            for m in json.load(h).get("markets", []):
                res[m["ticker"]] = (m.get("result"), m.get("settlement_value_dollars") or m.get("settlement_value"), m.get("status"))
    except Exception as e:
        print("fetch fail", ev, e)
    time.sleep(0.15)
for r in rows:
    o = res.get(r["t"])
    r["y"] = None
    if o and o[0] in ("yes", "no"):
        sv = o[1]
        try: sv = float(sv)
        except Exception: sv = None
        if sv is None or sv in (0.0, 1.0, 100.0):
            r["y"] = 1 if o[0] == "yes" else 0
print("settled with clean yes/no outcome", sum(r["y"] is not None for r in rows))
B = [0, .03, .06, .10, .15, .20, .30, 1.01]
def bucket(g):
    for i in range(len(B) - 1):
        if B[i] <= g < B[i + 1]: return f"{int(B[i]*100):>2}-{int(B[i+1]*100)}c"
for key in ("mid_pred", "mid5"):
    agg = collections.defaultdict(lambda: [0, 0.0, 0, 0.0, 0.0])
    for r in rows:
        if r[key] is None: continue
        g = r["p"] - r[key]; b = bucket(abs(g)); a = agg[b]
        a[0] += 1; a[1] += abs(g)
        if r["y"] is not None:
            sy = r["y"] if g > 0 else 1 - r["y"]; sm = r[key] if g > 0 else 1 - r[key]
            a[2] += 1; a[3] += sy - sm; a[4] += abs(g)
    tot = sum(a[0] for a in agg.values())
    print(f"\n== gap buckets vs Kalshi mid at {key}: bucket n share avg_gap_c | settled n, realized_edge_c, model_gap_c")
    for b in sorted(agg):
        a = agg[b]
        print(f"{b} {a[0]:5d} {a[0]/tot:6.1%} {100*a[1]/a[0]:5.1f} | {a[2]:4d} "
              + (f"{100*a[3]/a[2]:6.1f} {100*a[4]/a[2]:6.1f}" if a[2] else ""))
# drivers: by stat, by player minutes, by team, by distance of line from projection
print("\n== |gap|>=15c at pred time by stat (n big / n)")
c = collections.Counter(); n = collections.Counter()
for r in rows:
    if r["mid_pred"] is None: continue
    n[r["stat"]] += 1; c[r["stat"]] += abs(r["p"] - r["mid_pred"]) >= .15
for s in n: print(f"  {s:9} {c[s]:4d} / {n[s]:5d}")
print("== by projected minutes")
c = collections.Counter(); n = collections.Counter()
for r in rows:
    if r["mid_pred"] is None or r["mins"] is None: continue
    k = "<15" if r["mins"] < 15 else "15-25" if r["mins"] < 25 else "25-32" if r["mins"] < 32 else "32+"
    n[k] += 1; c[k] += abs(r["p"] - r["mid_pred"]) >= .15
for s in sorted(n): print(f"  {s:6} {c[s]:4d} / {n[s]:5d}")
print("== by Kalshi mid (ladder position)")
c = collections.Counter(); n = collections.Counter()
for r in rows:
    if r["mid_pred"] is None: continue
    m = r["mid_pred"]; k = "<10c" if m < .1 else "10-25" if m < .25 else "25-75" if m < .75 else "75-90" if m < .9 else "90+"
    n[k] += 1; c[k] += abs(r["p"] - m) >= .15
for s in sorted(n): print(f"  {s:6} {c[s]:4d} / {n[s]:5d}")
print("== by team (players with >=1 big gap)")
c = collections.Counter(); n = collections.Counter()
for r in rows:
    if r["mid_pred"] is None: continue
    n[r["team"]] += 1; c[r["team"]] += abs(r["p"] - r["mid_pred"]) >= .15
for s, k in c.most_common(12): print(f"  {s} {k} / {n[s]}")
print("== players with most big gaps")
c = collections.Counter(); sgn = collections.defaultdict(float)
for r in rows:
    if r["mid_pred"] is None: continue
    g = r["p"] - r["mid_pred"]
    if abs(g) >= .15: c[(r["player"], r["team"], r["ev"])] += 1; sgn[(r["player"], r["team"], r["ev"])] += g
for k, v in c.most_common(30): print(f"  {k[0]} {k[1]} {k[2]}: {v} big, avg gap {100*sgn[k]/v:+.0f}c")
print("\n== 40 largest gaps (pred-time mid): player stat line+ p_model mid mu mins outcome made tip")
big = sorted([r for r in rows if r["mid_pred"] is not None], key=lambda r: -abs(r["p"] - r["mid_pred"]))[:40]
for r in big:
    print(f"  {r['player']} {r['team']} {r['stat']} {r['line']:.0f}+ p={r['p']:.2f} mid={r['mid_pred']:.2f} "
          f"mid5={'' if r['mid5'] is None else round(r['mid5'],2)} mu={r['mu'] and round(r['mu'],1)} mins={r['mins'] and round(r['mins'],1)} "
          f"y={r['y']} made={f(r['made'])} tip={f(r['tip'])}")
print("\n== paper log (maxedge/injury skips count)")
print(collections.Counter((l.get("level"), (l.get("message") or "")[:12]) for l in D["paper_log"]).most_common(10))
for o in D["paper_orders"]:
    print("  order", {k: o.get(k) for k in ("ticker", "side", "price", "count", "status", "reason")})
for t in D.get("paper_trades") or []:
    print("  trade", {k: t.get(k) for k in list(t)[:12]})
