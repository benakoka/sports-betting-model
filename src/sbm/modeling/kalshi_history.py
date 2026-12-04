"""Kalshi price history for game markets, from the public API (no key).

Kalshi keeps settled markets older than its "historical cutoff" under
/historical/...; newer ones under the normal /series/... routes. Candle
payloads differ slightly between the two (`close` vs `close_dollars`), which
`_candle_rows` smooths over.

For each market we store:
  * 1-minute candles over the `minute_window_h` hours before a reference time
    (tip-off): enough to read the pre-game price and simulate resting orders.
  * hourly candles from the market's open to the reference time: the price
    path over the days before the game.

Output is one parquet of candles plus one of market metadata, cached under
data/model_cache/kalshi/. Re-runs only fetch markets not yet stored.
"""

from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path

import httpx
import pandas as pd

log = logging.getLogger(__name__)

BASE = "https://external-api.kalshi.com/trade-api/v2"


def cache_dir() -> Path:
    d = Path(os.environ.get("SBM_MODEL_CACHE", "data/model_cache")) / "kalshi"
    d.mkdir(parents=True, exist_ok=True)
    return d


class _Api:
    """Tiny rate-limited GET helper with 429 backoff."""

    def __init__(self, rps: float = 4.0):
        self.c = httpx.Client(timeout=30, headers={"User-Agent": "sbm-model/0.1"})
        self.min_gap = 1.0 / rps
        self.last = 0.0

    def get(self, path: str, params: dict | None = None) -> dict | None:
        for attempt in range(8):
            wait = self.min_gap - (time.monotonic() - self.last)
            if wait > 0:
                time.sleep(wait)
            self.last = time.monotonic()
            try:
                r = self.c.get(f"{BASE}/{path}", params=params)
            except httpx.TransportError as e:
                log.warning("kalshi %s: %s", path, e)
                time.sleep(2 ** min(attempt, 5))
                continue
            if r.status_code == 404:
                return None
            if r.status_code == 429 or r.status_code >= 500:
                time.sleep(min(30, 1.5 * 2 ** attempt))
                continue
            r.raise_for_status()
            return r.json()
        raise RuntimeError(f"kalshi GET {path} kept failing")


def list_series_markets(series: str, api: _Api | None = None) -> pd.DataFrame:
    """Every market in a series: historical (settled before the cutoff) and
    current. `source` says which route serves its candles."""
    api = api or _Api()
    rows = []
    for route in ("historical/markets", "markets"):
        cursor = None
        while True:
            params = {"series_ticker": series, "limit": 1000}
            if cursor:
                params["cursor"] = cursor
            d = api.get(route, params) or {}
            ms = d.get("markets", [])
            for m in ms:
                m["source"] = "historical" if route.startswith("historical") else "live"
            rows += ms
            cursor = d.get("cursor")
            if not cursor or not ms:
                break
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    df = df.drop_duplicates("ticker", keep="first")
    for col in ("open_time", "close_time", "occurrence_datetime", "settlement_ts"):
        if col in df:
            df[col] = pd.to_datetime(df[col], utc=True, format="ISO8601", errors="coerce")
    df["series_ticker"] = series
    return df


def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def _candle_rows(ticker: str, period: int, candles: list[dict]) -> list[dict]:
    out = []
    for c in candles:
        def g(block, field):
            b = c.get(block) or {}
            return _f(b.get(field, b.get(f"{field}_dollars")))

        out.append({
            "ticker": ticker,
            "period_min": period,
            "ts": int(c["end_period_ts"]),
            "yes_bid": g("yes_bid", "close"),
            "yes_ask": g("yes_ask", "close"),
            "price_close": g("price", "close"),
            "price_low": g("price", "low"),
            "price_high": g("price", "high"),
            "price_mean": g("price", "mean"),
            "volume": _f(c.get("volume", c.get("volume_fp"))),
            "open_interest": _f(c.get("open_interest", c.get("open_interest_fp"))),
        })
    return out


def fetch_candles(api: _Api, market: dict, ref_ts: int, *, minute_window_h: float = 3.0,
                  after_min: int = 2) -> list[dict]:
    ticker = market["ticker"]
    if market["source"] == "historical":
        path = f"historical/markets/{ticker}/candlesticks"
    else:
        path = f"series/{market['series_ticker']}/markets/{ticker}/candlesticks"
    rows: list[dict] = []
    start_1m = ref_ts - int(minute_window_h * 3600)
    d = api.get(path, {"start_ts": start_1m, "end_ts": ref_ts + after_min * 60,
                       "period_interval": 1})
    rows += _candle_rows(ticker, 1, (d or {}).get("candlesticks", []))
    open_ts = int(pd.Timestamp(market["open_time"]).timestamp()) if pd.notna(market.get("open_time")) else ref_ts - 7 * 86400
    d = api.get(path, {"start_ts": open_ts, "end_ts": ref_ts, "period_interval": 60})
    rows += _candle_rows(ticker, 60, (d or {}).get("candlesticks", []))
    return rows


def sync_candles(markets: pd.DataFrame, ref_times: dict[str, pd.Timestamp], *,
                 rps: float = 4.0, minute_window_h: float = 3.0,
                 progress_every: int = 200) -> pd.DataFrame:
    """Fetch candles for every market in `markets` that has a reference time
    (tip-off) and is not cached yet. Only settled markets are cached; open
    ones are always re-fetched."""
    store = cache_dir() / "candles.parquet"
    have = pd.read_parquet(store) if store.exists() else pd.DataFrame(columns=["ticker"])
    done_file = cache_dir() / "candles_done.json"
    done = set(json.loads(done_file.read_text())) if done_file.exists() else set()
    api = _Api(rps)
    todo = [m for m in markets.to_dict("records")
            if m["ticker"] in ref_times and m["ticker"] not in done]
    log.info("kalshi candles: %d markets to fetch (%d cached)", len(todo), len(done))
    new_rows: list[dict] = []
    fetched: list[str] = []

    def flush():
        nonlocal have, new_rows, fetched
        if not new_rows and not fetched:
            return
        new = pd.DataFrame(new_rows)
        if len(new):
            have = have[~have.ticker.isin(set(new.ticker))] if len(have) else have
            have = pd.concat([have, new], ignore_index=True)
        have.to_parquet(store, index=False)
        done.update(t for t in fetched if t in finalized)
        done_file.write_text(json.dumps(sorted(done)))
        new_rows, fetched = [], []

    finalized = set(markets.loc[markets.status.isin(["finalized", "settled", "determined"]), "ticker"])
    for i, m in enumerate(todo):
        ref = int(pd.Timestamp(ref_times[m["ticker"]]).timestamp())
        new_rows += fetch_candles(api, m, ref, minute_window_h=minute_window_h)
        fetched.append(m["ticker"])
        if (i + 1) % progress_every == 0:
            log.info("  %d/%d", i + 1, len(todo))
            flush()
    flush()
    return have
