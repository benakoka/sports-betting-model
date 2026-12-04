"""Venue interface.

The logger (and later the strategy and order code) only talks to this
interface. Kalshi is the first implementation; if California blocks Kalshi
sports, another venue gets its own adapter and nothing else changes.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from datetime import datetime

from ..models import BookDelta, BookSnapshot, LifecycleEvent, Market, TopOfBook, Trade
from ..sports import Sport

StreamEvent = BookSnapshot | BookDelta | Trade | TopOfBook | LifecycleEvent


class Venue(ABC):
    name: str

    @abstractmethod
    async def discover_markets(self, sport: Sport) -> list[Market]:
        """All currently open markets for this sport that the venue lists."""

    @abstractmethod
    async def get_orderbook(self, ticker: str) -> BookSnapshot:
        """Full-depth order book via request/response."""

    @abstractmethod
    async def get_trades(self, ticker: str | None, since: datetime | None) -> list[Trade]:
        """Public trades since `since`, for one market or (ticker=None) for
        the whole venue. Polling the venue-wide feed and filtering is far
        cheaper than one request per market."""

    @property
    @abstractmethod
    def can_stream(self) -> bool:
        """True when real-time streaming is available (e.g. credentials set)."""

    @abstractmethod
    def stream(self, tickers: set[str]) -> "MarketStream":
        """Open a real-time stream for `tickers`."""

    async def close(self) -> None:  # pragma: no cover - default no-op
        return None


class MarketStream(ABC):
    """A live connection. Yields normalized events; supports changing the set
    of subscribed markets without reconnecting."""

    @abstractmethod
    def __aiter__(self) -> AsyncIterator[StreamEvent]: ...

    @abstractmethod
    async def add_markets(self, tickers: set[str]) -> None: ...

    @abstractmethod
    async def remove_markets(self, tickers: set[str]) -> None: ...

    @abstractmethod
    async def close(self) -> None: ...
