"""Convert Kalshi JSON payloads to venue-neutral models.

Pure functions so they're easy to test against recorded payloads. Field names
follow the post-April-2026 API: prices are dollar strings (`*_dollars`) and
sizes are fixed-point strings (`*_fp`); integer-cent fields no longer exist.
"""

from __future__ import annotations

from datetime import datetime, timezone

from ...models import BookDelta, BookSnapshot, Level, LifecycleEvent, Market, TopOfBook, Trade
from ...sports import MarketGroup, Sport

VENUE = "kalshi"


def _f(value) -> float | None:
    if value is None or value == "":
        return None
    return float(value)


def _dt(value) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def _ms(value) -> datetime | None:
    if value is None:
        return None
    return datetime.fromtimestamp(int(value) / 1000, tz=timezone.utc)


def _levels(raw: list | None) -> list[Level]:
    """Kalshi lists each side's bids ascending (best last). We store best first
    and drop zero-size levels."""
    levels = [(float(p), float(q)) for p, q in (raw or []) if float(q) > 0]
    levels.sort(key=lambda lv: lv[0], reverse=True)
    return levels


def market(raw: dict, sport: Sport, group: MarketGroup) -> Market:
    return Market(
        venue=VENUE,
        ticker=raw["ticker"],
        sport=sport.code,
        series_ticker=group.series_ticker,
        event_ticker=raw.get("event_ticker", ""),
        title=raw.get("title", ""),
        status=raw.get("status", ""),
        market_kind=group.kind,
        yes_sub_title=raw.get("yes_sub_title", ""),
        no_sub_title=raw.get("no_sub_title", ""),
        strike=_f(raw.get("floor_strike")),
        open_time=_dt(raw.get("open_time")),
        close_time=_dt(raw.get("close_time")),
        occurrence_time=_dt(raw.get("occurrence_datetime")),
        expected_expiration_time=_dt(raw.get("expected_expiration_time")),
        result=raw.get("result", "") or "",
        raw=raw,
    )


def rest_orderbook(ticker: str, payload: dict, ts: datetime) -> BookSnapshot:
    book = payload.get("orderbook_fp") or {}
    return BookSnapshot(
        venue=VENUE,
        ticker=ticker,
        ts=ts,
        yes_bids=_levels(book.get("yes_dollars")),
        no_bids=_levels(book.get("no_dollars")),
        source="rest",
    )


def rest_trade(raw: dict) -> Trade:
    return Trade(
        venue=VENUE,
        trade_id=raw["trade_id"],
        ticker=raw["ticker"],
        ts=_dt(raw["created_time"]),
        yes_price=float(raw["yes_price_dollars"]),
        count=float(raw["count_fp"]),
        taker_side=raw.get("taker_outcome_side") or raw.get("taker_side", ""),
        raw=raw,
    )


# --- websocket ---------------------------------------------------------------


def _ws_ts(envelope: dict, msg: dict) -> datetime:
    ts = _ms(msg.get("ts_ms")) or _ms(envelope.get("sending_ts_ms"))
    return ts or datetime.now(timezone.utc)


def ws_snapshot(envelope: dict) -> BookSnapshot:
    msg = envelope["msg"]
    return BookSnapshot(
        venue=VENUE,
        ticker=msg["market_ticker"],
        ts=_ws_ts(envelope, msg),
        yes_bids=_levels(msg.get("yes_dollars_fp")),
        no_bids=_levels(msg.get("no_dollars_fp")),
        source="ws_snapshot",
        seq=envelope.get("seq"),
    )


def ws_delta(envelope: dict) -> BookDelta:
    msg = envelope["msg"]
    return BookDelta(
        venue=VENUE,
        ticker=msg["market_ticker"],
        ts=_ws_ts(envelope, msg),
        side=msg["side"],
        price=float(msg["price_dollars"]),
        delta=float(msg["delta_fp"]),
        seq=envelope.get("seq"),
    )


def ws_trade(envelope: dict) -> Trade:
    msg = envelope["msg"]
    return Trade(
        venue=VENUE,
        trade_id=msg["trade_id"],
        ticker=msg["market_ticker"],
        ts=_ws_ts(envelope, msg),
        yes_price=float(msg["yes_price_dollars"]),
        count=float(msg["count_fp"]),
        taker_side=msg.get("taker_outcome_side") or msg.get("taker_side", ""),
        raw=msg,
    )


def ws_ticker(envelope: dict) -> TopOfBook:
    msg = envelope["msg"]
    return TopOfBook(
        venue=VENUE,
        ticker=msg["market_ticker"],
        ts=_ws_ts(envelope, msg),
        yes_bid=_f(msg.get("yes_bid_dollars")),
        yes_ask=_f(msg.get("yes_ask_dollars")),
        last_price=_f(msg.get("price_dollars")),
        volume=_f(msg.get("volume_fp")),
        open_interest=_f(msg.get("open_interest_fp")),
        raw=msg,
    )


def ws_lifecycle(envelope: dict) -> LifecycleEvent | None:
    msg = envelope["msg"]
    if "market_ticker" not in msg:
        return None
    return LifecycleEvent(
        venue=VENUE,
        ticker=msg["market_ticker"],
        ts=_ws_ts(envelope, msg),
        event_type=msg.get("event_type", ""),
        raw=msg,
    )
