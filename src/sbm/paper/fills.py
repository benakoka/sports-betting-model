"""Fill simulation that mirrors Kalshi's matching engine.

Taker: an order to buy `count` contracts of `side` with limit `limit` walks
the offers (the other side's bids, flipped) from the cheapest up, taking what
is displayed at each level, exactly like a real limit order that crosses.
Whatever doesn't fill is cancelled (immediate-or-cancel), so a taker order
never rests.

Maker: a resting bid at price b joins the back of the queue at b. The queue
ahead of us is what the book showed at b when we placed it. Kalshi matches
by price, then time, so we fill only when
  * a trade prints at a price worse than b for the seller (it traded through
    our level, so everything at b, including us, was taken), or
  * trades at exactly b exceed the queue ahead of us.
Cancellations ahead of us are ignored (they'd move us up), which makes the
simulation a little pessimistic, never optimistic.
"""

from __future__ import annotations

from dataclasses import dataclass

from .market import Book, Trade

EPS = 1e-9


@dataclass
class TakerFill:
    count: int
    levels: list[tuple[float, int]]  # (price, contracts)

    @property
    def avg_price(self) -> float:
        return sum(p * c for p, c in self.levels) / self.count if self.count else 0.0

    @property
    def cost(self) -> float:
        return sum(p * c for p, c in self.levels)


def taker_fill(book: Book, side: str, count: int, limit: float) -> TakerFill:
    left = count
    levels: list[tuple[float, int]] = []
    for price, size in book.asks(side):
        if price > limit + EPS or left <= 0:
            break
        take = min(left, int(size + EPS))  # whole contracts only
        if take <= 0:
            continue
        levels.append((price, take))
        left -= take
    return TakerFill(count - left, levels)


def maker_queue_ahead(book: Book, side: str, price: float) -> float:
    for p, q in book.bids(side):
        if abs(p - price) < EPS:
            return q
    return 0.0


def maker_progress(side: str, price: float, queue_ahead: float, remaining: int,
                   trades: list[Trade]) -> tuple[int, float, int | None]:
    """Run the trade tape against a resting bid. Returns (newly filled
    contracts, queue ahead after these trades, ts of the last fill)."""
    filled = 0
    last_fill = None
    for t in trades:
        if remaining - filled <= 0:
            break
        # Price the seller got, in our side's terms, and whether the taker sold into our side.
        if side == "yes":
            hits_us = t.taker_side == "no"
            px = t.yes_price
        else:
            hits_us = t.taker_side == "yes"
            px = round(1.0 - t.yes_price, 4)
        if not hits_us:
            continue
        if px < price - EPS:
            # Traded through our level: Kalshi fills best prices first, so every
            # bid at our price, us included, was taken before this print.
            filled = remaining
            queue_ahead = 0.0
            last_fill = t.ts_ms
        elif abs(px - price) < EPS:
            if queue_ahead >= t.count:
                queue_ahead -= t.count
                continue
            spill = t.count - max(queue_ahead, 0.0)
            queue_ahead = 0.0
            n = min(remaining - filled, int(spill + EPS))
            if n > 0:
                filled += n
                last_fill = t.ts_ms
    return filled, queue_ahead, last_fill
