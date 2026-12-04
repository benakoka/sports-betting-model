"""How late is our live feed, and has the market already moved when we see a play?

`sbm live latency` prints three things for games in a time window:

1. Feed lag: our receive time minus the provider's play timestamp (Kalshi
   play-by-play `wall_clock`, whole seconds, so lags are good to about 1 s).
2. ESPN vs Kalshi: for each score both feeds reported, how much later ESPN
   showed it (ESPN is polled every ~10 s, so this includes polling delay).
3. Market reaction: for every made basket, the average move of the home
   team's moneyline (last trade price, signed toward the scoring team) at
   offsets around (a) the provider timestamp and (b) our receive time, as a
   share of the move 30 s later. If the curve is near 100% at 0 s on our
   receive time, the market has already priced the basket before we see it.
"""

from __future__ import annotations

import bisect
import sqlite3
import statistics

SCORING = ("threepointmade", "twopointmade", "freethrowmade")
OFFSETS = (-5, -3, -2, -1, 0, 1, 2, 3, 5, 10)


def _q(xs: list[float], q: float) -> float:
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(q * len(xs)))]


def feed_lag(conn: sqlite3.Connection, since_ms: int) -> dict:
    lags: list[float] = []
    for (gk,) in conn.execute("SELECT DISTINCT game_key FROM live_plays WHERE source='kalshi' AND recv_ms>=?",
                              (since_ms,)):
        first = conn.execute("SELECT MIN(recv_ms) FROM live_plays WHERE source='kalshi' AND game_key=?",
                             (gk,)).fetchone()[0]
        for recv, wall in conn.execute(
                "SELECT recv_ms, wall_ms FROM live_plays WHERE source='kalshi' AND game_key=? AND wall_ms IS NOT NULL "
                "AND recv_ms > ? AND recv_ms >= ?", (gk, first + 5000, since_ms)):
            lag = (recv - wall) / 1000
            if -5 < lag < 600:  # drop backfill after restarts and clock junk
                lags.append(lag)
    if not lags:
        return {"n": 0}
    return {"n": len(lags), "p10": _q(lags, .1), "median": statistics.median(lags), "p90": _q(lags, .9),
            "share_under_2s": sum(x < 2 for x in lags) / len(lags)}


def espn_vs_kalshi(conn: sqlite3.Connection, since_ms: int) -> dict:
    first: dict[tuple, dict[str, int]] = {}
    for gk, src, recv, a, h in conn.execute(
            "SELECT game_key, source, recv_ms, away_score, home_score FROM live_game_updates WHERE recv_ms>=? "
            "AND away_score IS NOT NULL ORDER BY recv_ms", (since_ms,)):
        first.setdefault((gk, a, h), {}).setdefault(src, recv)
    diffs = [(v["espn"] - v["kalshi"]) / 1000 for v in first.values() if "espn" in v and "kalshi" in v]
    if not diffs:
        return {"n": 0}
    return {"n": len(diffs), "median": statistics.median(diffs), "p10": _q(diffs, .1), "p90": _q(diffs, .9),
            "share_espn_first": sum(d < 0 for d in diffs) / len(diffs)}


def market_reaction(conn: sqlite3.Connection, since_ms: int) -> dict:
    curves = {"provider": {k: [] for k in OFFSETS}, "received": {k: [] for k in OFFSETS}}
    finals: list[float] = []
    n = 0
    for g in conn.execute("SELECT game_key, event_ticker, home FROM live_games WHERE start_ms>=? - 6*3600000",
                          (since_ms,)).fetchall():
        gk, ev, home = g
        rows = conn.execute("SELECT ts_ms, yes_price FROM trades WHERE venue='kalshi' AND ticker=? ORDER BY ts_ms",
                            (f"{ev}-{home}",)).fetchall()
        if len(rows) < 50:
            continue
        ts = [r[0] for r in rows]
        px = [r[1] for r in rows]

        def at(t):
            i = bisect.bisect_right(ts, t) - 1
            return px[i] if i >= 0 else None

        prev = None
        for recv, wall, a, h, et in conn.execute(
                "SELECT recv_ms, wall_ms, away_score, home_score, event_type FROM live_plays "
                "WHERE source='kalshi' AND game_key=? AND recv_ms>=? ORDER BY seq", (gk, since_ms)):
            if a is None or h is None:
                continue
            if prev and et in SCORING and (a, h) != prev and wall:
                sign = 1 if (h - prev[1]) > (a - prev[0]) else -1
                base = at(wall - 10_000)
                end = at(max(wall, recv) + 30_000)
                if base is not None and end is not None and 0.1 < base < 0.9:
                    move = sign * (end - base)
                    finals.append(move)
                    n += 1
                    for name, anchor in (("provider", wall), ("received", recv)):
                        for k in OFFSETS:
                            p = at(anchor + k * 1000)
                            curves[name][k].append(sign * (p - base) if p is not None else 0.0)
            prev = (a, h)
    if not n:
        return {"n": 0}
    total = statistics.mean(finals)
    out = {"n": n, "move_cents": total * 100}
    for name, c in curves.items():
        out[name] = {k: (statistics.mean(v) / total if total else None) for k, v in c.items()}
    return out
