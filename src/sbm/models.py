"""Venue-neutral data types.

Every venue adapter converts its own payloads into these types, so storage,
backtests and the future dashboard never need to know which venue a row came
from beyond the `venue` field.

Price convention: every price is the probability price of the YES outcome in
dollars (0.0 to 1.0). A book is stored as two lists of resting bids:
`yes_bids` (people buying YES) and `no_bids` (people buying NO). A NO bid at
price p is the same as a YES ask at 1 - p.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

# (price_in_dollars, size_in_contracts)
Level = tuple[float, float]


@dataclass(slots=True)
class Market:
    venue: str
    ticker: str
    sport: str
    series_ticker: str
    event_ticker: str
    title: str
    status: str
    market_kind: str  # e.g. "game", "spread", "total"
    yes_sub_title: str = ""
    no_sub_title: str = ""
    strike: float | None = None
    open_time: datetime | None = None
    close_time: datetime | None = None
    occurrence_time: datetime | None = None  # scheduled game time where known
    expected_expiration_time: datetime | None = None
    result: str = ""
    raw: dict = field(default_factory=dict)


@dataclass(slots=True)
class BookSnapshot:
    venue: str
    ticker: str
    ts: datetime
    yes_bids: list[Level]  # sorted best (highest price) first
    no_bids: list[Level]  # sorted best (highest price) first
    source: Literal["rest", "ws_snapshot", "ws_book"]
    seq: int | None = None

    @property
    def best_yes_bid(self) -> float | None:
        return self.yes_bids[0][0] if self.yes_bids else None

    @property
    def best_yes_ask(self) -> float | None:
        return round(1.0 - self.no_bids[0][0], 4) if self.no_bids else None


@dataclass(slots=True)
class BookDelta:
    venue: str
    ticker: str
    ts: datetime
    side: Literal["yes", "no"]
    price: float
    delta: float  # change in resting size at that price (negative = removed)
    seq: int | None = None


@dataclass(slots=True)
class Trade:
    venue: str
    trade_id: str
    ticker: str
    ts: datetime
    yes_price: float
    count: float
    taker_side: str  # "yes" or "no": which outcome the aggressor bought
    raw: dict = field(default_factory=dict)


@dataclass(slots=True)
class TopOfBook:
    """Venue ticker update (best prices, last trade, volume)."""

    venue: str
    ticker: str
    ts: datetime
    yes_bid: float | None
    yes_ask: float | None
    last_price: float | None
    volume: float | None
    open_interest: float | None
    raw: dict = field(default_factory=dict)


@dataclass(slots=True)
class LifecycleEvent:
    venue: str
    ticker: str
    ts: datetime
    event_type: str
    raw: dict = field(default_factory=dict)
