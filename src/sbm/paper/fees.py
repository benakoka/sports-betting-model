"""Kalshi trading fees, as charged on a real order.

Fee for a fill of C contracts at price P (dollars):  rate x C x P x (1 - P),
rounded up to $0.000001 per fill; the order's fees are then rounded up to the
account's balance precision ($0.0001 for accounts opened directly with
Kalshi), with the overpayment carried across the order's fills. Net effect:
an order pays ceil_to_0.0001(sum of its fill fees). Source:
docs.kalshi.com/getting_started/fee_rounding.

Rates come from each series' `fee_type` on Kalshi's /series endpoint
(checked 2026-12-04): NBA game, spread and total markets are
"quadratic_with_maker_fees" (taker 0.07, maker 0.0175); NBA player props are
"quadratic" (taker 0.07, makers pay nothing). `fee_multiplier` scales both.
No fee is charged when a market settles.
"""

from __future__ import annotations

import math

TAKER_RATE = 0.07
MAKER_RATE = 0.0175

# Series known to charge makers (fee_type quadratic_with_maker_fees).
MAKER_FEE_SERIES = {"KXNBAGAME", "KXNBASPREAD", "KXNBATOTAL"}


def _ceil(x: float, step: float) -> float:
    return math.ceil(x / step - 1e-9) * step


def fill_fee(price: float, count: float, *, maker: bool, maker_fee_series: bool,
             multiplier: float = 1.0) -> float:
    rate = (MAKER_RATE if maker_fee_series else 0.0) if maker else TAKER_RATE
    return _ceil(rate * multiplier * count * price * (1.0 - price), 1e-6)


def order_fee(fills: list[tuple[float, float]], *, maker: bool, maker_fee_series: bool,
              multiplier: float = 1.0, precision: float = 1e-4) -> float:
    """Fee for one order made of `fills` [(price, count), ...]."""
    raw = sum(fill_fee(p, c, maker=maker, maker_fee_series=maker_fee_series, multiplier=multiplier)
              for p, c in fills)
    return round(_ceil(raw, precision), 6) if raw > 0 else 0.0


def series_of(ticker: str) -> str:
    return ticker.split("-", 1)[0]


def has_maker_fee(ticker: str) -> bool:
    return series_of(ticker) in MAKER_FEE_SERIES
