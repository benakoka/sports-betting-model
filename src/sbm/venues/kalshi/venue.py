"""Kalshi implementation of the Venue interface."""

from __future__ import annotations

from datetime import datetime, timezone

from ...config import Settings
from ...models import BookSnapshot, Market, Trade
from ...sports import Sport
from ..base import MarketStream, Venue
from . import parse
from .auth import KalshiSigner
from .client import KalshiREST
from .ws import KalshiStream


class KalshiVenue(Venue):
    name = "kalshi"

    def __init__(self, settings: Settings):
        self.settings = settings
        self.signer = (
            KalshiSigner.from_settings(
                settings.kalshi_api_key_id,
                settings.kalshi_private_key_path,
                settings.kalshi_private_key_pem,
            )
            if settings.has_kalshi_credentials
            else None
        )
        self.rest = KalshiREST(settings.kalshi_rest_url, self.signer, settings.max_requests_per_s)

    @property
    def can_stream(self) -> bool:
        return self.signer is not None

    async def discover_markets(self, sport: Sport) -> list[Market]:
        out: list[Market] = []
        for group in sport.kalshi_groups:
            for raw in await self.rest.markets(group.series_ticker, status="open"):
                out.append(parse.market(raw, sport, group))
        return out

    async def get_orderbook(self, ticker: str) -> BookSnapshot:
        ts = datetime.now(timezone.utc)
        return parse.rest_orderbook(ticker, await self.rest.orderbook(ticker), ts)

    async def get_trades(self, ticker: str | None, since: datetime | None) -> list[Trade]:
        return [parse.rest_trade(t) for t in await self.rest.trades(ticker, since, max_pages=20)]

    def stream(self, tickers: set[str]) -> MarketStream:
        if self.signer is None:
            raise RuntimeError("Kalshi streaming needs KALSHI_API_KEY_ID and a private key")
        return KalshiStream(self.settings.kalshi_ws_url, self.signer, tickers)

    async def close(self) -> None:
        await self.rest.close()
