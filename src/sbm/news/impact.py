"""How did Kalshi prices react to each news event?

For every real (non-baseline) news event and each linked market, we take the
YES mid-price shortly before the news, at the news, and 1 / 5 / 15 minutes
later, and find when the mid first moved by at least `move` from its
pre-news level. `first_move_lag_s` is relative to the news publish time:
negative means the market moved before our source published (someone was
faster), a large positive value means Kalshi was slow to reprice, which is
the edge we are looking for.

Mids come from `top_of_book` (streaming ticker updates), falling back to
`book_snapshots`.
"""

from __future__ import annotations

import sqlite3

HORIZONS_S = (60, 300, 900)
LOOKBACK_S = 600  # search for an earlier move this far before the news


def _mid_rows(conn: sqlite3.Connection, venue: str, ticker: str, start: int, end: int) -> list[tuple[int, float]]:
    rows = conn.execute(
        "SELECT ts_ms, (yes_bid + yes_ask) / 2.0 FROM top_of_book WHERE venue=? AND ticker=?"
        " AND ts_ms BETWEEN ? AND ? AND yes_bid IS NOT NULL AND yes_ask IS NOT NULL ORDER BY ts_ms",
        (venue, ticker, start, end),
    ).fetchall()
    if rows:
        return rows
    return conn.execute(
        "SELECT ts_ms, (best_yes_bid + best_yes_ask) / 2.0 FROM book_snapshots WHERE venue=? AND ticker=?"
        " AND ts_ms BETWEEN ? AND ? AND best_yes_bid IS NOT NULL AND best_yes_ask IS NOT NULL ORDER BY ts_ms",
        (venue, ticker, start, end),
    ).fetchall()


def _mid_at(rows: list[tuple[int, float]], t: int) -> float | None:
    val = None
    for ts, mid in rows:
        if ts > t:
            break
        val = mid
    return val


def event_impact(conn: sqlite3.Connection, news_id: int, move: float = 0.02,
                 link_types: tuple[str, ...] = ("player", "game")) -> list[dict]:
    ev = conn.execute(
        "SELECT id, ts_ms, detected_ms, source, player, team, status, headline FROM news_events WHERE id=?",
        (news_id,),
    ).fetchone()
    if not ev:
        return []
    _, ts_ms, detected_ms, source, player, team, status, headline = ev
    t0 = ts_ms or detected_ms
    links = conn.execute(
        f"SELECT l.venue, l.ticker, l.link_type, m.market_kind FROM news_market_links l"
        f" LEFT JOIN markets m ON m.venue = l.venue AND m.ticker = l.ticker"
        f" WHERE l.news_id=? AND l.link_type IN ({','.join('?' * len(link_types))})",
        (news_id, *link_types),
    ).fetchall()
    out = []
    for venue, ticker, link_type, kind in links:
        start = t0 - LOOKBACK_S * 1000 - 3600 * 1000  # need a level from before the lookback window
        rows = _mid_rows(conn, venue, ticker, start, t0 + max(HORIZONS_S) * 1000)
        if not rows:
            continue
        base_t = t0 - LOOKBACK_S * 1000
        base = _mid_at(rows, base_t)
        first_move = None
        if base is not None:
            for ts, mid in rows:
                if ts > base_t and abs(mid - base) >= move:
                    first_move = ts
                    break
        rec = {
            "news_id": news_id, "source": source, "player": player, "team": team, "status": status,
            "headline": headline, "ticker": ticker, "link_type": link_type, "market_kind": kind,
            "news_ts_ms": t0, "detected_lag_s": (detected_ms - t0) / 1000 if ts_ms else None,
            "mid_before": base, "mid_at_news": _mid_at(rows, t0),
            "first_move_lag_s": (first_move - t0) / 1000 if first_move else None,
        }
        for h in HORIZONS_S:
            rec[f"mid_{h // 60}m"] = _mid_at(rows, t0 + h * 1000)
        out.append(rec)
    return out


def impacts(conn: sqlite3.Connection, since_ms: int, kinds: tuple[str, ...] = ("injury", "lineup", "social"),
            move: float = 0.02) -> list[dict]:
    ids = [r[0] for r in conn.execute(
        f"SELECT id FROM news_events WHERE is_baseline = 0 AND detected_ms >= ?"
        f" AND kind IN ({','.join('?' * len(kinds))}) ORDER BY detected_ms",
        (since_ms, *kinds),
    )]
    out = []
    for i in ids:
        out.extend(event_impact(conn, i, move))
    return out


# -- which source was first? ----------------------------------------------------

_NORMAL = {
    "inactive": "out", "out": "out", "doubtful": "doubtful", "questionable": "questionable",
    "day-to-day": "questionable", "game_time_decision": "questionable", "probable": "available",
    "available": "available", "starting": "starting",
}


def source_race(conn: sqlite3.Connection, since_ms: int, window_s: int = 6 * 3600) -> tuple[list[dict], list[dict]]:
    """Group the same news (player + status) across sources and measure who saw it first.

    Returns (stories, per_source_summary). A story is every event for one
    player with the same normalised status within `window_s` of the first.
    Lags are on our own receive clock (detected_ms), which is what matters
    for trading.
    """
    from statistics import median

    from .names import name_key

    rows = conn.execute(
        "SELECT source, player, status, detected_ms, ts_ms, headline FROM news_events"
        " WHERE is_baseline = 0 AND player IS NOT NULL AND status IS NOT NULL AND detected_ms >= ?"
        " ORDER BY detected_ms",
        (since_ms,),
    ).fetchall()
    open_stories: dict[tuple[str, str], dict] = {}
    stories: list[dict] = []
    for source, player, status, detected, ts, headline in rows:
        norm = _NORMAL.get(status)
        if not norm:
            continue
        key = (name_key(player), norm)
        st = open_stories.get(key)
        if st is None or detected - st["first_detected_ms"] > window_s * 1000:
            st = {"player": player, "status": norm, "first_source": source, "first_detected_ms": detected,
                  "first_headline": headline, "lags_s": {source: 0.0}}
            open_stories[key] = st
            stories.append(st)
        elif source not in st["lags_s"]:
            st["lags_s"][source] = (detected - st["first_detected_ms"]) / 1000
    summary = []
    sources = sorted({s for st in stories for s in st["lags_s"]})
    for s in sources:
        lags = [st["lags_s"][s] for st in stories if s in st["lags_s"]]
        summary.append({
            "source": s, "stories": len(lags),
            "first": sum(1 for st in stories if st["first_source"] == s),
            "median_lag_s": median(lags) if lags else None,
        })
    return stories, summary
