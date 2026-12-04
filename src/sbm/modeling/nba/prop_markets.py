"""Kalshi NBA player prop markets and their price history.

Kalshi lists one binary market per player per threshold, e.g.
"KXNBAPTS-26NOV30WASCHA-WASADAVIS23-20" = "Alex Davis: 20+ points" (the
ticker's last part is the threshold; `floor_strike` is 19.5). Thresholds sit
on a fixed ladder (points 5, 10, 15, ...; rebounds/assists 2, 4, 6, ... or
similar) rather than at a sportsbook-style median line, so most markets are
far from 50c.

Settlement rules that matter for modelling (from the market's rules text):
* A player who is inactive, or active but never takes the court, settles at
  a "fair price" (not 0). We drop those from scoring, because the payout is
  not a win or a loss.
* Once the player enters the game, it settles on his final stat line.

Prices come from Kalshi's public candlestick endpoints:
* markets settled before Kalshi's historical cutoff: one request per market
  at /historical/markets/{ticker}/candlesticks;
* newer markets: the batch endpoint /markets/candlesticks (up to 100 tickers
  and 10,000 candles per request).
We keep 1-minute candles from `window_h` hours before tip to 2 minutes after.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pandas as pd

from ..kalshi_history import _Api, _candle_rows, cache_dir as kalshi_cache_dir, list_series_markets
from .data import KALSHI_CODE_TO_ESPN_ID, load_schedule, parse_kalshi_game_event

log = logging.getLogger(__name__)

# stat name -> (Kalshi series, box score columns summed to get the stat)
PROP_STATS: dict[str, tuple[str, tuple[str, ...]]] = {
    "points": ("KXNBAPTS", ("points",)),
    "rebounds": ("KXNBAREB", ("rebounds",)),
    "assists": ("KXNBAAST", ("assists",)),
    "threes": ("KXNBA3PT", ("threes",)),
    "pra": ("KXNBAPRA", ("points", "rebounds", "assists")),
    "steals": ("KXNBASTL", ("steals",)),
    "blocks": ("KXNBABLK", ("blocks",)),
}
SERIES_TO_STAT = {v[0]: k for k, v in PROP_STATS.items()}

# "Scoot Henderson: 30+ points" (current) or "Michael Porter Jr. records 35+
# points" (Dec 2025).
_TITLE_RE = re.compile(r"^(?P<name>.+?)(?::| records)\s*(?P<n>\d+)\+")


def norm_name(name: str) -> str:
    """'Nikola Jokić' -> 'nikola jokic'; drops suffixes and punctuation."""
    s = unicodedata.normalize("NFKD", str(name)).encode("ascii", "ignore").decode()
    s = re.sub(r"[.'`’,-]", " ", s.lower())
    s = re.sub(r"\b(jr|sr|ii|iii|iv|v)\b", " ", s)
    return " ".join(s.split())


def _cache() -> Path:
    d = kalshi_cache_dir() / "props"
    d.mkdir(parents=True, exist_ok=True)
    return d


def load_prop_markets(stats: list[str], *, refresh: bool = False) -> pd.DataFrame:
    """Every prop market for `stats` (historical + current), one row per
    market: ticker, event_ticker, stat, player_name, threshold (the "N+"),
    result, status, volume, source, date, away_id, home_id."""
    frames = []
    for stat in stats:
        series = PROP_STATS[stat][0]
        path = _cache() / f"markets_{series}.parquet"
        if path.exists() and not refresh:
            df = pd.read_parquet(path)
        else:
            raw = list_series_markets(series)
            if raw.empty:
                continue
            df = _tidy_markets(raw, stat)
            df.to_parquet(path, index=False)
        frames.append(_names(df))
    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()


def _tidy_markets(raw: pd.DataFrame, stat: str) -> pd.DataFrame:
    df = pd.DataFrame({
        "ticker": raw.ticker,
        "event_ticker": raw.event_ticker,
        "series_ticker": raw.series_ticker,
        "stat": stat,
        "title": raw.title,
        "status": raw.status,
        "result": raw.get("result", pd.Series([""] * len(raw))).fillna(""),
        "source": raw.source,
        "open_time": raw.open_time,
        "close_time": raw.close_time,
        "floor_strike": pd.to_numeric(raw.get("floor_strike"), errors="coerce"),
        "volume": pd.to_numeric(raw.get("volume_fp", raw.get("volume")), errors="coerce"),
        "settlement_value": pd.to_numeric(raw.get("settlement_value_dollars"), errors="coerce"),
        "kalshi_player_id": raw.get("custom_strike", pd.Series([None] * len(raw))).map(
            lambda c: (c or {}).get("basketball_player") if isinstance(c, dict) else None),
        "player_code": raw.ticker.str.split("-").str[2],
    })
    df = _names(df)
    df["team_code"] = df.player_code.str[:3]
    parsed = df.event_ticker.map(parse_kalshi_game_event)
    ok = parsed.notna()
    df = df[ok].copy()
    parsed = parsed[ok]
    df["date"] = [p[0] for p in parsed]
    df["away_id"] = [p[1] for p in parsed]
    df["home_id"] = [p[2] for p in parsed]
    df["team_id"] = df.team_code.map(KALSHI_CODE_TO_ESPN_ID)
    return df.reset_index(drop=True)


def _names(df: pd.DataFrame) -> pd.DataFrame:
    m = df.title.str.extract(_TITLE_RE)
    df = df.copy()
    df["player_name"] = m["name"].str.strip()
    df["threshold"] = pd.to_numeric(m["n"], errors="coerce")
    # Fall back to floor_strike if the title format ever changes.
    df["threshold"] = df.threshold.fillna(df.floor_strike + 0.5)
    return df


def attach_games(mk: pd.DataFrame, seasons: list[int]) -> pd.DataFrame:
    """Add ESPN game_id and tip_utc by (date, home, away), allowing +-1 day."""
    sch = load_schedule(seasons)
    sch["date"] = sch.tip_utc.dt.tz_convert("America/New_York").dt.date
    lookup = {(r.date, r.home_id, r.away_id): (r.game_id, r.tip_utc)
              for r in sch[["game_id", "date", "home_id", "away_id", "tip_utc"]].itertuples()}
    ev = mk[["event_ticker", "date", "home_id", "away_id"]].drop_duplicates("event_ticker")
    hits = {}
    for r in ev.itertuples():
        hit = None
        for shift in (0, -1, 1):
            hit = lookup.get((r.date + pd.Timedelta(days=shift), r.home_id, r.away_id))
            if hit:
                break
        hits[r.event_ticker] = hit or (None, pd.NaT)
    out = mk.copy()
    out["game_id"] = out.event_ticker.map(lambda e: hits[e][0])
    out["tip_utc"] = pd.to_datetime(out.event_ticker.map(lambda e: hits[e][1]), utc=True)
    return out


# ------------------------------------------------------------------ candles

class _RateLimiter:
    def __init__(self, rps: float):
        self.gap = 1.0 / rps
        self.lock = threading.Lock()
        self.next = 0.0

    def wait(self):
        with self.lock:
            now = time.monotonic()
            t = max(now, self.next)
            self.next = t + self.gap
        if t > now:
            time.sleep(t - now)


class _ThreadApi(_Api):
    """_Api with a shared, thread-safe rate limit (one httpx client per
    thread)."""

    def __init__(self, limiter: _RateLimiter):
        super().__init__(rps=1e9)
        self.limiter = limiter

    def get(self, path, params=None):
        self.limiter.wait()
        return super().get(path, params)


def sync_prop_candles(mk: pd.DataFrame, *, window_h: float = 3.0, after_min: int = 2,
                      store: str = "candles",
                      rps: float = 8.0, workers: int = 6, batch: int = 50,
                      progress_every: int = 2000) -> pd.DataFrame:
    """Fetch 1-minute candles around tip for every settled market in `mk`
    that has a tip time and isn't cached yet. Returns all cached candles for
    the tickers in `mk`."""
    # store="candles": pre-game window. store="ingame": tip to after_min
    # minutes after tip (window_h=0, after_min=180).
    store_dir = _cache() / store
    store_dir.mkdir(exist_ok=True)
    done_file = _cache() / f"{store}_done.json"
    done = set(json.loads(done_file.read_text())) if done_file.exists() else set()
    todo = mk[mk.tip_utc.notna() & ~mk.ticker.isin(done)
              & mk.status.isin(["finalized", "settled", "determined"])]
    log.info("prop candles: %d markets to fetch, %d cached", len(todo), len(done))
    limiter = _RateLimiter(rps)
    local = threading.local()

    def api() -> _ThreadApi:
        if not hasattr(local, "api"):
            local.api = _ThreadApi(limiter)
        return local.api

    def window(tip) -> tuple[int, int]:
        t = int(pd.Timestamp(tip).timestamp())
        return t - int(window_h * 3600), t + after_min * 60

    def one_hist(m) -> list[dict]:
        s, e = window(m.tip_utc)
        d = api().get(f"historical/markets/{m.ticker}/candlesticks",
                      {"start_ts": s, "end_ts": e, "period_interval": 1})
        return _candle_rows(m.ticker, 1, (d or {}).get("candlesticks", []))

    def one_batch(group: pd.DataFrame) -> list[dict]:
        # One batch per game, so every ticker shares the window.
        s, e = window(group.tip_utc.iloc[0])
        d = api().get("markets/candlesticks", {
            "market_tickers": ",".join(group.ticker), "start_ts": s, "end_ts": e,
            "period_interval": 1}) or {}
        rows = []
        for m in d.get("markets", []):
            rows += _candle_rows(m.get("market_ticker") or m.get("ticker"), 1, m.get("candlesticks", []))
        return rows

    jobs: list[tuple[str, object]] = [("h", m) for m in todo[todo.source == "historical"].itertuples()]
    live = todo[todo.source != "historical"]
    per_call = max(1, min(batch, 10000 // int(window_h * 60 + after_min + 1)))
    for _, g in live.groupby("event_ticker"):
        for i in range(0, len(g), per_call):
            jobs.append(("b", g.iloc[i:i + per_call]))

    rows: list[dict] = []
    finished: list[str] = []
    lock = threading.Lock()
    count = 0

    def flush():
        nonlocal rows, finished
        if not finished:
            return
        part = pd.DataFrame(rows, columns=["ticker", "period_min", "ts", "yes_bid", "yes_ask",
                                           "price_close", "price_low", "price_high", "price_mean",
                                           "volume", "open_interest"])
        part.to_parquet(store_dir / f"part_{int(time.time() * 1000)}.parquet", index=False)
        done.update(finished)
        if done_file.exists():  # another process may share the store
            done.update(json.loads(done_file.read_text()))
        tmp = done_file.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(sorted(done)))
        tmp.replace(done_file)
        rows, finished = [], []

    def run(job):
        kind, payload = job
        if kind == "h":
            r = one_hist(payload)
            tickers = [payload.ticker]
        else:
            r = one_batch(payload)
            tickers = list(payload.ticker)
        return r, tickers

    with ThreadPoolExecutor(workers) as ex:
        for r, tickers in ex.map(run, jobs):
            with lock:
                rows += r
                finished += tickers
                count += len(tickers)
                if len(finished) >= progress_every:
                    log.info("  prop candles %d/%d", count, len(todo))
                    flush()
    flush()
    return load_prop_candles(set(mk.ticker), store=store)


def load_prop_candles(tickers: set[str] | None = None, store: str = "candles") -> pd.DataFrame:
    parts = sorted((_cache() / store).glob("part_*.parquet"))
    if not parts:
        return pd.DataFrame()
    df = pd.concat([pd.read_parquet(p) for p in parts], ignore_index=True)
    if tickers is not None:
        df = df[df.ticker.isin(tickers)]
    return df.drop_duplicates(["ticker", "period_min", "ts"], keep="last")


def price_at(candles: pd.DataFrame, ref: pd.Series, minutes_before: float) -> pd.DataFrame:
    """Last 1-minute candle at or before (tip - minutes_before) for each
    ticker. `ref` maps ticker -> tip_utc. Returns ticker, yes_bid, yes_ask,
    staleness_min."""
    c = candles[candles.period_min == 1][["ticker", "ts", "yes_bid", "yes_ask"]].copy()
    tip_ts = ref.map(lambda t: int(pd.Timestamp(t).timestamp()))
    c["cut"] = c.ticker.map(tip_ts) - int(minutes_before * 60)
    c = c[c.ts <= c.cut].sort_values("ts")
    last = c.groupby("ticker").tail(1).set_index("ticker")
    last["staleness_min"] = (last.cut - last.ts) / 60
    return last[["yes_bid", "yes_ask", "staleness_min"]]
