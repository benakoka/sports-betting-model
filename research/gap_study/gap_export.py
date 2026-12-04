"""Read-only export for the gap study. Opens the logger DB read-only and prints
CSV-ish JSON lines to stdout: every prop prediction (all runs) joined to the
Kalshi top of book at prediction time and 5 min before tip, plus paper skips/trades.
Run on sbm-1 as user sbm from /opt/sports-betting-model with the venv python."""
import gzip, json, sqlite3, sys
con = sqlite3.connect("file:data/market_data.sqlite3?mode=ro", uri=True, timeout=60)
con.execute("PRAGMA query_only=1")
con.row_factory = sqlite3.Row
out = {"preds": [], "paper_log": [], "paper_orders": [], "tob_present": None}
out["tob_present"] = con.execute("SELECT COUNT(*) FROM top_of_book WHERE ticker LIKE 'KXNBA%' AND ticker NOT LIKE 'KXNBAGAME%' AND ts_ms > (strftime('%s','now')-86400*3)*1000").fetchone()[0]
def tob(t, ts):
    r = con.execute("SELECT ts_ms, yes_bid, yes_ask FROM top_of_book WHERE venue='kalshi' AND ticker=? AND ts_ms<=? ORDER BY ts_ms DESC LIMIT 1", (t, ts)).fetchone()
    return list(r) if r else None
rows = con.execute("SELECT * FROM prop_predictions WHERE sport='nba' ORDER BY created_ms").fetchall()
for r in rows:
    d = dict(r)
    d["tob_pred"] = tob(d["kalshi_ticker"], d["created_ms"])
    if d.get("tip_ms"):
        d["tob_t5"] = tob(d["kalshi_ticker"], d["tip_ms"] - 300_000)
    out["preds"].append(d)
out["paper_log"] = [dict(r) for r in con.execute("SELECT * FROM paper_log ORDER BY id")]
out["paper_orders"] = [dict(r) for r in con.execute("SELECT * FROM paper_orders ORDER BY id")]
for t in ("paper_trades", "paper_positions"):
    try:
        out[t] = [dict(r) for r in con.execute(f"SELECT * FROM {t}")]
    except Exception as e:
        out[t] = str(e)
out["results"] = [dict(r) for r in con.execute("SELECT ticker, status, result FROM markets WHERE ticker IN (SELECT DISTINCT kalshi_ticker FROM prop_predictions)")]
sys.stdout.buffer.write(gzip.compress(json.dumps(out, default=str).encode()))
