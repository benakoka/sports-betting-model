"""Market data for the paper trader.

Everything the engine needs from Kalshi goes through `MarketData`:

  book(ticker)            full order book right now: YES bids and NO bids
  trades(ticker, a, b)    public trades printed in (a, b], for maker fills
  result(ticker)          how the market settled, once it has
  market(ticker)          title, event, kind, tip-off time

`DbMarketData` reads the logger's tables as of a clock time, so the same
engine runs live (clock = now) or over a replay of logged data (clock = any
past moment, never looking ahead). `LiveMarketData` adds Kalshi's public REST
API on top for anything the logger doesn't have (e.g. prop books when props
aren't logged) and for settlements; it never uses an API key and never sends
an order.

Kalshi books hold bids only. Buying YES lifts NO bids: a NO bid at 0.45 is a
YES offer at 0.55. Prices are dollars, sizes are contracts (Kalshi now
reports fractional sizes; we trade whole contracts).
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from dataclasses import dataclass, field

log = logging.getLogger(__name__)

KALSHI_REST = "https://external-api.kalshi.com/trade-api/v2"
STALE_BOOK_MS = 10 * 60 * 1000  # no snapshot or delta in 10 min: don't trust the book
# Websocket books: the logger re-saves a quiet book every minute (same seq, fresh
# ts_ms), so a frozen feed still looks fresh. A trade always moves the book, so a
# trade printed this long after the book's last real change means it's frozen.
FROZEN_BOOK_MS = 2 * 60 * 1000
FROZEN_GRACE_MS = 30 * 1000


@dataclass
class Book:
    ticker: str
    ts_ms: int
    yes_bids: list[tuple[float, float]] = field(default_factory=list)  # best (highest) first
    no_bids: list[tuple[float, float]] = field(default_factory=list)

    def bids(self, side: str) -> list[tuple[float, float]]:
        return self.yes_bids if side == "yes" else self.no_bids

    def asks(self, side: str) -> list[tuple[float, float]]:
        """Offers to buy `side`, cheapest first: the other side's bids, flipped."""
        other = self.no_bids if side == "yes" else self.yes_bids
        return [(round(1.0 - p, 4), q) for p, q in other]

    def best_bid(self, side: str) -> float | None:
        b = self.bids(side)
        return b[0][0] if b else None

    def best_ask(self, side: str) -> float | None:
        a = self.asks(side)
        return a[0][0] if a else None

    def mid_yes(self) -> float | None:
        bid, ask = self.best_bid("yes"), self.best_ask("yes")
        if bid is None or ask is None:
            return None
        return (bid + ask) / 2


@dataclass
class Trade:
    ts_ms: int
    yes_price: float
    count: float
    taker_side: str  # yes: taker bought YES (hit NO bids); no: taker bought NO (hit YES bids)


@dataclass
class Result:
    status: str               # determined | settled
    result: str               # yes | no | fair
    yes_value: float          # payout per YES contract (1, 0, or a fair price)
    ts_ms: int


@dataclass
class MarketInfo:
    ticker: str
    event_ticker: str
    market_kind: str
    title: str | None
    yes_sub_title: str | None
    close_ms: int | None
    occurrence_ms: int | None  # Kalshi's scheduled start (tip-off for NBA games)


def _sorted_desc(levels) -> list[tuple[float, float]]:
    out = [(round(float(p), 4), float(q)) for p, q in levels if float(q) > 0]
    return sorted(out, key=lambda lv: lv[0], reverse=True)


class DbMarketData:
    """Reads the logger's tables as of `self.now_ms`."""

    def __init__(self, con: sqlite3.Connection, venue: str = "kalshi"):
        self.con = con
        self.venue = venue
        self.now_ms = int(time.time() * 1000)
        self._info: dict[str, MarketInfo] = {}

    # -- books -------------------------------------------------------------------
    def book(self, ticker: str) -> Book | None:
        snap = self.con.execute(
            "SELECT ts_ms, seq, yes_bids_json, no_bids_json FROM book_snapshots"
            " WHERE venue=? AND ticker=? AND ts_ms<=? ORDER BY ts_ms DESC, id DESC LIMIT 1",
            (self.venue, ticker, self.now_ms)).fetchone()
        if not snap:
            return None
        ts, seq, yj, nj = snap[0], snap[1], snap[2], snap[3]
        yes = {round(p, 4): q for p, q in json.loads(yj)}
        no = {round(p, 4): q for p, q in json.loads(nj)}
        last = ts
        # Deltas after the snapshot. Within one websocket subscription seq
        # increases, so skip deltas the snapshot already includes.
        rows = self.con.execute(
            "SELECT ts_ms, seq, side, price, delta FROM book_deltas"
            " WHERE venue=? AND ticker=? AND ts_ms>=? AND ts_ms<=? ORDER BY ts_ms, id",
            (self.venue, ticker, ts, self.now_ms)).fetchall()
        for d_ts, d_seq, side, price, delta in rows:
            if seq is not None and d_seq is not None:
                if d_seq <= seq:
                    continue
            elif d_ts <= ts:
                continue
            levels = yes if side == "yes" else no
            p = round(price, 4)
            size = round(levels.get(p, 0.0) + delta, 2)
            if size <= 0:
                levels.pop(p, None)
            else:
                levels[p] = size
            last = d_ts
        if self.now_ms - last > STALE_BOOK_MS and self._has_recent_trades(ticker, last):
            return None  # the book stopped updating while the market kept trading
        if seq is not None:
            if last == ts:  # no deltas since the snapshot: it may be an old book saved again and again
                if self._frozen(ticker, seq, ts):
                    return None  # checkpoints of a frozen websocket book; the market traded since
            elif self.now_ms - last > FROZEN_BOOK_MS and self._has_recent_trades(ticker, last + FROZEN_GRACE_MS):
                return None
        return Book(ticker, last, _sorted_desc(yes.items()), _sorted_desc(no.items()))

    def _frozen(self, ticker: str, seq: int, ts: int) -> bool:
        """Was this same book (same seq) already there FROZEN_GRACE_MS before the
        market's latest trade, and for over FROZEN_BOOK_MS? Two one-row lookups:
        this runs for every quiet book on every cycle."""
        t = self.con.execute(
            "SELECT ts_ms FROM trades WHERE venue=? AND ticker=? AND ts_ms<=? ORDER BY ts_ms DESC LIMIT 1",
            (self.venue, ticker, self.now_ms)).fetchone()
        if t is None:
            return False
        before = min(t[0] - FROZEN_GRACE_MS, self.now_ms - FROZEN_BOOK_MS, ts + 1)
        row = self.con.execute(
            "SELECT seq FROM book_snapshots WHERE venue=? AND ticker=? AND ts_ms<? AND ts_ms>=?"
            " ORDER BY ts_ms DESC, id DESC LIMIT 1",
            (self.venue, ticker, before, ts - 86_400_000)).fetchone()
        return row is not None and row[0] == seq

    def fresh_book(self, ticker: str) -> Book | None:
        """The book to trust right before betting; live, this asks Kalshi directly."""
        return self.book(ticker)

    def _has_recent_trades(self, ticker: str, since_ms: int) -> bool:
        return self.con.execute(
            "SELECT 1 FROM trades WHERE venue=? AND ticker=? AND ts_ms>? AND ts_ms<=? LIMIT 1",
            (self.venue, ticker, since_ms, self.now_ms)).fetchone() is not None

    def quote(self, ticker: str) -> tuple[float | None, float | None] | None:
        """(best YES bid, best YES ask) for a cheap first screen; None if unknown."""
        row = self.con.execute(
            "SELECT best_yes_bid, best_yes_ask, ts_ms FROM book_snapshots WHERE venue=? AND ticker=?"
            " AND ts_ms<=? ORDER BY ts_ms DESC, id DESC LIMIT 1", (self.venue, ticker, self.now_ms)).fetchone()
        if not row or self.now_ms - row[2] > 5 * 60_000:
            return None  # too old to screen on; the caller reads the full book
        return row[0], row[1]

    # -- trades ------------------------------------------------------------------
    def trades(self, ticker: str, after_ms: int, until_ms: int | None = None) -> list[Trade]:
        until = min(until_ms or self.now_ms, self.now_ms)
        rows = self.con.execute(
            "SELECT ts_ms, yes_price, count, taker_side FROM trades"
            " WHERE venue=? AND ticker=? AND ts_ms>? AND ts_ms<=? ORDER BY ts_ms",
            (self.venue, ticker, after_ms, until)).fetchall()
        return [Trade(r[0], r[1], r[2], r[3] or "") for r in rows]

    # -- results -----------------------------------------------------------------
    def result(self, ticker: str) -> Result | None:
        rows = self.con.execute(
            "SELECT ts_ms, event_type, raw_json FROM lifecycle WHERE venue=? AND ticker=?"
            " AND event_type IN ('determined','settled') AND ts_ms<=? ORDER BY ts_ms DESC",
            (self.venue, ticker, self.now_ms)).fetchall()
        for ts, et, raw in rows:
            r = _result_from(json.loads(raw or "{}"), ts, et)
            if r:
                return r
        row = self.con.execute(
            "SELECT result, raw_json, updated_ms FROM markets WHERE venue=? AND ticker=?",
            (self.venue, ticker)).fetchone()
        if row and row[0] and row[2] <= self.now_ms:
            r = _result_from(json.loads(row[1] or "{}") | {"result": row[0]}, row[2], "settled")
            if r:
                return r
        return None

    # -- market info -------------------------------------------------------------
    def market(self, ticker: str) -> MarketInfo | None:
        if ticker in self._info:
            return self._info[ticker]
        row = self.con.execute(
            "SELECT ticker, event_ticker, market_kind, title, yes_sub_title, close_time_ms,"
            " occurrence_time_ms FROM markets WHERE venue=? AND ticker=?",
            (self.venue, ticker)).fetchone()
        if not row:
            return None
        info = MarketInfo(*row)
        self._info[ticker] = info
        return info

    def game_markets(self, event_ticker: str) -> list[str]:
        return [r[0] for r in self.con.execute(
            "SELECT ticker FROM markets WHERE venue=? AND event_ticker=? ORDER BY ticker",
            (self.venue, event_ticker))]


def _result_from(raw: dict, ts_ms: int, event_type: str) -> Result | None:
    res = (raw.get("result") or "").lower()
    val = raw.get("settlement_value_dollars", raw.get("settlement_value"))
    try:
        v = float(val) if val not in (None, "") else None
    except (TypeError, ValueError):
        v = None
    if v is not None and v > 1.0:  # old cents field
        v = v / 100.0
    if res == "yes":
        return Result(event_type, "yes", 1.0 if v is None else v, ts_ms)
    if res == "no":
        return Result(event_type, "no", 0.0 if v is None else v, ts_ms)
    if res in ("scalar", "fair", "void") or (not res and v is not None and event_type == "settled"):
        if v is None:
            return None
        return Result(event_type, "fair", v, ts_ms)
    return None


class LiveMarketData(DbMarketData):
    """Live: logged data first, Kalshi's public REST API as fallback. Read-only,
    no API key. Rate-limited to a few requests a second."""

    # Ask Kalshi's REST API for an open bet's result at most this often (Ben, Dec 7:
    # was 120 s; settled bets should show up quickly). One small GET per open bet.
    result_recheck_s = 30.0

    def __init__(self, con: sqlite3.Connection, venue: str = "kalshi", rps: float = 3.0):
        super().__init__(con, venue)
        import httpx

        self.http = httpx.Client(timeout=15, headers={"User-Agent": "sbm-paper/0.1"})
        self.min_gap = 1.0 / rps
        self._last_req = 0.0
        self._lock = threading.Lock()
        self._book_cache: dict[str, tuple[float, Book]] = {}
        self._result_checked: dict[str, float] = {}
        self._rest_markets: dict[str, dict] = {}
        self._quotes: dict[str, tuple[float | None, float | None]] = {}
        self._quotes_ts: dict[str, float] = {}
        self._cooldown_until = 0.0
        self._fresh_down_until = 0.0

    def _get(self, path: str, params: dict | None = None, timeout: float = 15.0) -> dict | None:
        if time.monotonic() < self._cooldown_until:
            return None  # rate-limited recently: let Kalshi breathe, use what we have
        with self._lock:
            wait = self.min_gap - (time.monotonic() - self._last_req)
            if wait > 0:
                time.sleep(wait)
            self._last_req = time.monotonic()
        try:
            r = self.http.get(f"{KALSHI_REST}{path}", params=params, timeout=timeout)
        except Exception as e:  # network trouble: treat as no data this cycle
            log.warning("kalshi GET %s failed: %s", path, e)
            return None
        if r.status_code == 429:
            self._cooldown_until = time.monotonic() + 10
            log.warning("kalshi rate limit on %s; pausing REST calls for 10 s", path)
            return None
        if r.status_code != 200:
            log.warning("kalshi GET %s -> %s", path, r.status_code)
            return None
        return r.json()

    def book(self, ticker: str) -> Book | None:
        b = super().book(ticker)
        if b is not None and self.now_ms - b.ts_ms < 120_000:
            return b
        if b is not None and self._logger_alive() and not self._has_recent_trades(ticker, b.ts_ms):
            return b  # quiet market and the logger is up: the logged book is still right
        hit = self._book_cache.get(ticker)
        if hit and time.monotonic() - hit[0] < 15:
            return hit[1]
        return self._rest_book(ticker) or b

    def fresh_book(self, ticker: str) -> Book | None:
        """Straight from Kalshi (at most 15 s old). The logged feed can run minutes
        behind when the server is busy. None if Kalshi doesn't answer: don't bet."""
        hit = self._book_cache.get(ticker)
        if hit and time.monotonic() - hit[0] < 15:
            return hit[1]
        if time.monotonic() < self._fresh_down_until:
            return None
        book = self._rest_book(ticker, timeout=4.0)
        if book is None:  # one slow answer must not turn into one per bet and stall the cycle
            self._fresh_down_until = time.monotonic() + 30
        return book

    def _rest_book(self, ticker: str, timeout: float = 15.0) -> Book | None:
        d = self._get(f"/markets/{ticker}/orderbook", {"depth": 0}, timeout=timeout)
        if not d:
            return None
        ob = d.get("orderbook_fp") or {}
        book = Book(ticker, int(time.time() * 1000),
                    _sorted_desc(ob.get("yes_dollars") or []), _sorted_desc(ob.get("no_dollars") or []))
        self._book_cache[ticker] = (time.monotonic(), book)
        return book

    def _logger_alive(self) -> bool:
        """The logger's heartbeat is recent, so its books are current."""
        if getattr(self, "_alive_at", None) == self.now_ms:
            return self._alive
        try:
            row = self.con.execute("SELECT MAX(updated_ms) FROM collector_status").fetchone()
            self._alive = bool(row and row[0] and self.now_ms - row[0] < 180_000)
        except sqlite3.OperationalError:
            self._alive = False
        self._alive_at = self.now_ms
        return self._alive

    def quote(self, ticker: str) -> tuple[float | None, float | None] | None:
        if not self._logger_alive():
            q = None
        else:
            q = super().quote(ticker)
        if q is not None:
            return q
        series = ticker.split("-", 1)[0]
        if time.monotonic() - self._quotes_ts.get(series, -1e9) > 30:
            self._quotes_ts[series] = time.monotonic()
            cursor = None
            for _ in range(20):
                params = {"series_ticker": series, "status": "open", "limit": 1000}
                if cursor:
                    params["cursor"] = cursor
                d = self._get("/markets", params)
                if not d:
                    break
                for m in d.get("markets", []):
                    self._rest_markets[m["ticker"]] = m
                    self._quotes[m["ticker"]] = (_fnum(m.get("yes_bid_dollars")), _fnum(m.get("yes_ask_dollars")))
                cursor = d.get("cursor")
                if not cursor or not d.get("markets"):
                    break
        return self._quotes.get(ticker)

    def trades(self, ticker: str, after_ms: int, until_ms: int | None = None) -> list[Trade]:
        logged = super().trades(ticker, after_ms, until_ms)
        if logged or self._is_logged(ticker):
            return logged
        d = self._get("/markets/trades", {"ticker": ticker, "min_ts": after_ms // 1000, "limit": 1000})
        out = []
        for t in (d or {}).get("trades", []):
            ts = _iso_ms(t.get("created_time"))
            if ts is None or ts <= after_ms:
                continue
            out.append(Trade(ts, float(t["yes_price_dollars"]), float(t["count_fp"]), t.get("taker_side") or ""))
        return sorted(out, key=lambda t: t.ts_ms)

    def _is_logged(self, ticker: str) -> bool:
        return self.con.execute("SELECT 1 FROM markets WHERE venue=? AND ticker=?",
                                (self.venue, ticker)).fetchone() is not None

    def result(self, ticker: str) -> Result | None:
        r = super().result(ticker)
        if r:
            return r
        last = self._result_checked.get(ticker, 0)
        if time.monotonic() - last < self.result_recheck_s:
            return None
        self._result_checked[ticker] = time.monotonic()
        d = self._get(f"/markets/{ticker}")
        m = (d or {}).get("market") or {}
        if m.get("status") in ("determined", "settled", "finalized") and m.get("result"):
            return _result_from(m, int(time.time() * 1000),
                                "settled" if m.get("status") != "determined" else "determined")
        return None

    def market(self, ticker: str) -> MarketInfo | None:
        info = super().market(ticker)
        if info:
            return info
        if ticker in self._rest_markets:
            m = self._rest_markets[ticker]
        else:
            d = self._get(f"/markets/{ticker}")
            m = (d or {}).get("market")
            if not m:
                return None
            self._rest_markets[ticker] = m
        from ..live.parse import prop_stat_for_series
        series = ticker.split("-", 1)[0]
        stat = prop_stat_for_series(series)
        kind = f"prop_{stat}" if stat else ("game" if series.endswith("GAME") else series)
        info = MarketInfo(ticker, m.get("event_ticker", ""), kind, m.get("title"), m.get("yes_sub_title"),
                          _iso_ms(m.get("close_time")), _iso_ms(m.get("occurrence_datetime")))
        self._info[ticker] = info
        return info


def _fnum(v) -> float | None:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if x > 0 else None


def _iso_ms(v: str | None) -> int | None:
    if not v:
        return None
    from datetime import datetime

    try:
        return int(datetime.fromisoformat(v.replace("Z", "+00:00")).timestamp() * 1000)
    except ValueError:
        return None
