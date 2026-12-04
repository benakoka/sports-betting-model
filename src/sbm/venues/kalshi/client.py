"""Kalshi REST client (market data only; no order endpoints on purpose)."""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone

import httpx

from .auth import KalshiSigner

log = logging.getLogger(__name__)


class RateLimiter:
    """Simple async spacing limiter: at most `rate` requests per second."""

    def __init__(self, rate: float):
        self.interval = 1.0 / rate if rate > 0 else 0.0
        self._next = 0.0
        self._lock = asyncio.Lock()

    async def wait(self) -> None:
        async with self._lock:
            now = time.monotonic()
            delay = self._next - now
            if delay > 0:
                await asyncio.sleep(delay)
                now = time.monotonic()
            self._next = max(now, self._next) + self.interval


class KalshiREST:
    def __init__(self, base_url: str, signer: KalshiSigner | None, max_rps: float, timeout: float = 15.0):
        self.base_url = base_url.rstrip("/")
        # Path prefix that gets signed, e.g. /trade-api/v2
        self._path_prefix = httpx.URL(self.base_url).path
        self.signer = signer
        self.limiter = RateLimiter(max_rps)
        self.http = httpx.AsyncClient(timeout=timeout, headers={"User-Agent": "sbm-logger/0.1"})
        self.requests_made = 0

    async def close(self) -> None:
        await self.http.aclose()

    async def get(self, path: str, params: dict | None = None, *, retries: int = 5) -> dict:
        params = {k: v for k, v in (params or {}).items() if v is not None}
        backoff = 1.0
        for attempt in range(retries + 1):
            await self.limiter.wait()
            headers = self.signer.headers("GET", self._path_prefix + path) if self.signer else {}
            try:
                resp = await self.http.get(self.base_url + path, params=params, headers=headers)
            except httpx.TransportError as exc:
                if attempt == retries:
                    raise
                log.warning("GET %s failed (%s); retrying in %.0fs", path, exc, backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 60)
                continue
            self.requests_made += 1
            # Kalshi's 429 has no Retry-After header, so back off ourselves.
            if resp.status_code == 429 or resp.status_code >= 500:
                if attempt == retries:
                    resp.raise_for_status()
                log.warning("GET %s -> %s; backing off %.0fs", path, resp.status_code, backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 60)
                continue
            resp.raise_for_status()
            return resp.json()
        raise RuntimeError("unreachable")

    async def paginate(self, path: str, key: str, params: dict | None = None, max_pages: int = 50) -> list[dict]:
        params = dict(params or {})
        out: list[dict] = []
        for _ in range(max_pages):
            data = await self.get(path, params)
            out.extend(data.get(key) or [])
            cursor = data.get("cursor")
            if not cursor:
                break
            params["cursor"] = cursor
        return out

    # -- endpoints -----------------------------------------------------------

    async def markets(self, series_ticker: str, status: str = "open") -> list[dict]:
        return await self.paginate(
            "/markets", "markets", {"series_ticker": series_ticker, "status": status, "limit": 1000}
        )

    async def orderbook(self, ticker: str) -> dict:
        return await self.get(f"/markets/{ticker}/orderbook", {"depth": 0})

    async def trades(self, ticker: str | None, since: datetime | None = None, max_pages: int = 10) -> list[dict]:
        """Trades for one market, or for the whole exchange when ticker is None."""
        min_ts = int(since.astimezone(timezone.utc).timestamp()) if since else None
        return await self.paginate(
            "/markets/trades", "trades", {"ticker": ticker, "min_ts": min_ts, "limit": 1000}, max_pages
        )
