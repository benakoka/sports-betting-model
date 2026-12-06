"""Daily scorecard: is the model getting better than Kalshi, or worse?

For every market that settled, take the model's last prediction made at least
5 minutes before tip-off and Kalshi's mid price at that same moment (rebuilt
from the logged order book), and score both against the result:

  log loss   lower is better; the one number that matters for betting
  brier      squared error, easier to read
  blend      50/50 model and market in log-odds space
  gap table  per gap size (|model - Kalshi|): how much of the model's claimed
             edge turned out real. realized / claimed is the share of a gap to
             trust, i.e. what the paper trader's blend weight should be
             (docs/nba_prop_gap_study.md). 0.3 for props, 0.1 for games today.

One row per (day, market kind) goes into `model_scorecard`, so the app can
show whether each model is beating the market over time. A single day is
noise (a night of props is a few hundred correlated markets); look at the
rolling 30-day numbers before concluding anything.
"""

from __future__ import annotations

import json
import math
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

SCHEMA = """
CREATE TABLE IF NOT EXISTS model_scorecard (
    id INTEGER PRIMARY KEY,
    sport TEXT NOT NULL,
    day TEXT NOT NULL,              -- ET game date (YYYY-MM-DD)
    kind TEXT NOT NULL,             -- game | prop_points | prop_rebounds | ...
    n INTEGER NOT NULL,             -- settled markets with both a prediction and a price
    ll_model REAL, ll_market REAL, ll_blend REAL,
    brier_model REAL, brier_market REAL,
    avg_abs_gap REAL,               -- mean |model - market|
    created_ms INTEGER NOT NULL,
    UNIQUE (sport, day, kind)
);
CREATE TABLE IF NOT EXISTS model_gap_scorecard (
    id INTEGER PRIMARY KEY,
    sport TEXT NOT NULL,
    day TEXT NOT NULL,              -- ET game date
    family TEXT NOT NULL,           -- game | prop
    bucket TEXT NOT NULL,           -- |model - Kalshi| in cents: 0-3, 3-6, 6-10, 10-15, 15-20, 20+
    n INTEGER NOT NULL,
    claimed REAL NOT NULL,          -- sum of |model - Kalshi mid|
    realized REAL NOT NULL,         -- sum of (outcome - Kalshi mid) on the model's side
    created_ms INTEGER NOT NULL,
    UNIQUE (sport, day, family, bucket)
);
CREATE TABLE IF NOT EXISTS model_input_scorecard (
    id INTEGER PRIMARY KEY,
    sport TEXT NOT NULL,
    day TEXT NOT NULL,              -- ET game date
    grp TEXT NOT NULL,              -- prop model input group (props_extra.GROUPS)
    n INTEGER NOT NULL,
    ll_with REAL NOT NULL,          -- live prop model log loss (all inputs)
    ll_without REAL NOT NULL,       -- same model refit without this input
    created_ms INTEGER NOT NULL,
    UNIQUE (sport, day, grp)
);
"""

GAP_BUCKETS = ((0.0, "0-3"), (0.03, "3-6"), (0.06, "6-10"), (0.10, "10-15"), (0.15, "15-20"), (0.20, "20+"))


def gap_bucket(gap: float) -> str:
    g = abs(gap)
    label = GAP_BUCKETS[0][1]
    for lo, name in GAP_BUCKETS:
        if g >= lo - 1e-12:
            label = name
    return label

ET = ZoneInfo("America/New_York")
LEAD_MS = 5 * 60_000


@dataclass
class Scored:
    kind: str
    day: str
    p_model: float
    p_market: float
    y: int
    without: dict | None = None     # props: {input group: P(yes) without it}


def _clip(p: float) -> float:
    return min(max(p, 1e-4), 1 - 1e-4)


def _ll(p: float, y: int) -> float:
    p = _clip(p)
    return -math.log(p if y else 1 - p)


def _blend(pm: float, pk: float) -> float:
    lg = lambda p: math.log(_clip(p) / (1 - _clip(p)))  # noqa: E731
    z = 0.5 * lg(pm) + 0.5 * lg(pk)
    return 1 / (1 + math.exp(-z))


def _table_exists(con, name) -> bool:
    return con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def collect(con: sqlite3.Connection, start_ms: int, end_ms: int, md_factory=None) -> list[Scored]:
    """Settled markets with tip-off in [start_ms, end_ms)."""
    from ..paper.market import DbMarketData

    md_factory = md_factory or (lambda: DbMarketData(con))
    picks: list[tuple] = []  # (kind, ticker, p_yes, tip_ms[, p_without json])
    if _table_exists(con, "model_predictions"):
        for home_t, away_t, p_home, tip in con.execute(
                """SELECT p.kalshi_home_ticker, p.kalshi_away_ticker, p.p_home, p.tip_ms FROM model_predictions p
                   JOIN (SELECT game_id, MAX(created_ms) m FROM model_predictions
                         WHERE sport='nba' AND tip_ms>=? AND tip_ms<? AND created_ms<=tip_ms-? GROUP BY game_id) l
                     ON p.game_id=l.game_id AND p.created_ms=l.m""", (start_ms, end_ms, LEAD_MS)):
            if home_t:  # one side per game: both sides carry the same information
                picks.append(("game", home_t, float(p_home), int(tip)))
            elif away_t:
                picks.append(("game", away_t, 1 - float(p_home), int(tip)))
    if _table_exists(con, "prop_predictions"):
        has_w = any(r[1] == "p_without" for r in con.execute("PRAGMA table_info(prop_predictions)"))
        for ticker, stat, p_yes, tip, wj in con.execute(
                f"""SELECT p.kalshi_ticker, p.stat, p.p_yes, p.tip_ms, {'p.p_without' if has_w else 'NULL'}
                   FROM prop_predictions p
                   JOIN (SELECT kalshi_ticker, MAX(created_ms) m FROM prop_predictions
                         WHERE sport='nba' AND tip_ms>=? AND tip_ms<? AND created_ms<=tip_ms-?
                         GROUP BY kalshi_ticker) l
                     ON p.kalshi_ticker=l.kalshi_ticker AND p.created_ms=l.m""", (start_ms, end_ms, LEAD_MS)):
            picks.append((f"prop_{stat}", ticker, float(p_yes), int(tip), wj))

    out: list[Scored] = []
    md = md_factory()
    for kind, ticker, p, tip, *rest in picks:
        md.now_ms = int(time.time() * 1000)
        res = md.result(ticker)
        if res is None or res.result not in ("yes", "no"):
            continue  # unsettled, or settled at a fair price (player didn't play)
        md.now_ms = tip - LEAD_MS
        book = md.book(ticker)
        mid = book.mid_yes() if book is not None else None
        if mid is None or not (0 < mid < 1):
            continue
        day = datetime.fromtimestamp(tip / 1000, timezone.utc).astimezone(ET).strftime("%Y-%m-%d")
        without = None
        if rest and rest[0]:
            try:
                without = {k: float(v) for k, v in json.loads(rest[0]).items()}
            except (ValueError, TypeError, AttributeError):
                without = None
        out.append(Scored(kind, day, p, float(mid), 1 if res.result == "yes" else 0, without))
    return out


def summarize(rows: list[Scored]) -> list[dict]:
    groups: dict[tuple[str, str], list[Scored]] = {}
    for r in rows:
        groups.setdefault((r.day, r.kind), []).append(r)
    out = []
    for (day, kind), g in sorted(groups.items()):
        n = len(g)
        out.append({
            "day": day, "kind": kind, "n": n,
            "ll_model": sum(_ll(r.p_model, r.y) for r in g) / n,
            "ll_market": sum(_ll(r.p_market, r.y) for r in g) / n,
            "ll_blend": sum(_ll(_blend(r.p_model, r.p_market), r.y) for r in g) / n,
            "brier_model": sum((r.p_model - r.y) ** 2 for r in g) / n,
            "brier_market": sum((r.p_market - r.y) ** 2 for r in g) / n,
            "avg_abs_gap": sum(abs(r.p_model - r.p_market) for r in g) / n,
        })
    return out


def summarize_gaps(rows: list[Scored]) -> list[dict]:
    """Per (day, game|prop, gap bucket): claimed vs realized edge on the side
    the model likes."""
    groups: dict[tuple[str, str, str], list[float]] = {}
    for r in rows:
        gap = r.p_model - r.p_market
        if abs(gap) < 1e-9:
            continue
        fam = "game" if r.kind == "game" else "prop"
        y_side = r.y if gap > 0 else 1 - r.y
        m_side = r.p_market if gap > 0 else 1 - r.p_market
        g = groups.setdefault((r.day, fam, gap_bucket(gap)), [0, 0.0, 0.0])
        g[0] += 1
        g[1] += abs(gap)
        g[2] += y_side - m_side
    return [{"day": d, "family": f, "bucket": b, "n": v[0], "claimed": v[1], "realized": v[2]}
            for (d, f, b), v in sorted(groups.items())]


def summarize_inputs(rows: list[Scored]) -> list[dict]:
    """Per (day, input group): log loss of the live prop model vs the same
    model refit without that input, on the same settled markets.
    ll_without - ll_with > 0 means the input helped that day."""
    groups: dict[tuple[str, str], list[float]] = {}
    for r in rows:
        for g, pw in (r.without or {}).items():
            acc = groups.setdefault((r.day, g), [0, 0.0, 0.0])
            acc[0] += 1
            acc[1] += _ll(r.p_model, r.y)
            acc[2] += _ll(pw, r.y)
    return [{"day": d, "grp": g, "n": v[0], "ll_with": v[1] / v[0], "ll_without": v[2] / v[0]}
            for (d, g), v in sorted(groups.items())]


def rolling_inputs(con: sqlite3.Connection, days: int = 30) -> list[dict]:
    """Per input group over the last `days`: n-weighted log loss with and
    without it, and on how many days it helped. A negative 'gain' for weeks
    is the signal to drop an input."""
    if not _table_exists(con, "model_input_scorecard"):
        return []
    cut = (datetime.now(ET) - timedelta(days=days)).strftime("%Y-%m-%d")
    q = """SELECT grp, SUM(n), SUM(n*ll_with)/SUM(n), SUM(n*ll_without)/SUM(n), COUNT(*),
                  SUM(CASE WHEN ll_without > ll_with THEN 1 ELSE 0 END)
           FROM model_input_scorecard WHERE sport='nba' AND day>=? GROUP BY grp ORDER BY grp"""
    return [{"grp": g, "n": n, "ll_with": a, "ll_without": b, "gain": b - a, "days": d, "days_helped": h}
            for g, n, a, b, d, h in con.execute(q, (cut,)).fetchall()]


def kept_share(con: sqlite3.Connection, family: str = "prop", days: int = 30) -> dict:
    """Over the last `days`: share of the model's claimed gap that turned out
    real, overall and per bucket. Noisy until a few thousand markets."""
    if not _table_exists(con, "model_gap_scorecard"):
        return {"n": 0, "kept": None, "buckets": []}
    cut = (datetime.now(ET) - timedelta(days=days)).strftime("%Y-%m-%d")
    rows = con.execute("SELECT bucket, SUM(n), SUM(claimed), SUM(realized) FROM model_gap_scorecard"
                       " WHERE sport='nba' AND family=? AND day>=? GROUP BY bucket", (family, cut)).fetchall()
    order = {name: i for i, (_, name) in enumerate(GAP_BUCKETS)}
    buckets = sorted(({"bucket": b, "n": n, "claimed_c": 100 * c / n, "realized_c": 100 * r / n,
                       "kept": (r / c) if c else None} for b, n, c, r in rows if n),
                     key=lambda x: order.get(x["bucket"], 99))
    n = sum(x["n"] for x in buckets)
    c = sum(row[2] for row in rows)
    r = sum(row[3] for row in rows)
    return {"n": n, "kept": (r / c) if c else None, "buckets": buckets}


def run(con: sqlite3.Connection, days: int = 3, now: datetime | None = None) -> list[dict]:
    """Score the last `days` ET game days and upsert them into model_scorecard."""
    con.executescript(SCHEMA)
    now = now or datetime.now(timezone.utc)
    end = now.astimezone(ET).replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
    start = end - timedelta(days=days)
    scored = collect(con, int(start.timestamp() * 1000), int(end.timestamp() * 1000))
    rows = summarize(scored)
    ts = int(time.time() * 1000)
    with con:
        for g in summarize_gaps(scored):
            con.execute(
                """INSERT INTO model_gap_scorecard (sport, day, family, bucket, n, claimed, realized, created_ms)
                   VALUES ('nba',?,?,?,?,?,?,?) ON CONFLICT (sport, day, family, bucket) DO UPDATE SET
                   n=excluded.n, claimed=excluded.claimed, realized=excluded.realized, created_ms=excluded.created_ms""",
                (g["day"], g["family"], g["bucket"], g["n"], g["claimed"], g["realized"], ts))
        for r in summarize_inputs(scored):
            con.execute(
                """INSERT INTO model_input_scorecard (sport, day, grp, n, ll_with, ll_without, created_ms)
                   VALUES ('nba',?,?,?,?,?,?) ON CONFLICT (sport, day, grp) DO UPDATE SET n=excluded.n,
                   ll_with=excluded.ll_with, ll_without=excluded.ll_without, created_ms=excluded.created_ms""",
                (r["day"], r["grp"], r["n"], r["ll_with"], r["ll_without"], ts))
        for r in rows:
            con.execute(
                """INSERT INTO model_scorecard (sport, day, kind, n, ll_model, ll_market, ll_blend,
                   brier_model, brier_market, avg_abs_gap, created_ms) VALUES ('nba',?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT (sport, day, kind) DO UPDATE SET n=excluded.n, ll_model=excluded.ll_model,
                   ll_market=excluded.ll_market, ll_blend=excluded.ll_blend, brier_model=excluded.brier_model,
                   brier_market=excluded.brier_market, avg_abs_gap=excluded.avg_abs_gap,
                   created_ms=excluded.created_ms""",
                (r["day"], r["kind"], r["n"], r["ll_model"], r["ll_market"], r["ll_blend"],
                 r["brier_model"], r["brier_market"], r["avg_abs_gap"], ts))
    return rows


def rolling(con: sqlite3.Connection, days: int = 30) -> list[dict]:
    """n-weighted averages per kind over the last `days` scored days."""
    if not _table_exists(con, "model_scorecard"):
        return []
    cut = (datetime.now(ET) - timedelta(days=days)).strftime("%Y-%m-%d")
    q = """SELECT kind, SUM(n) n, SUM(n*ll_model)/SUM(n) ll_model, SUM(n*ll_market)/SUM(n) ll_market,
                  SUM(n*ll_blend)/SUM(n) ll_blend, COUNT(*) days
           FROM model_scorecard WHERE sport='nba' AND day>=? GROUP BY kind ORDER BY kind"""
    cols = ["kind", "n", "ll_model", "ll_market", "ll_blend", "days"]
    return [dict(zip(cols, r)) for r in con.execute(q, (cut,)).fetchall()]
