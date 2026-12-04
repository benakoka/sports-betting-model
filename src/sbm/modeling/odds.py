"""Price conversions, de-vigging and venue fees.

Everything here is sport-neutral. Probabilities are floats in (0, 1).
"""

from __future__ import annotations

import math

import numpy as np


def american_to_decimal(odds: float) -> float:
    """American odds (-150, +130) to decimal odds (1.667, 2.30)."""
    odds = float(odds)
    if odds >= 100:
        return 1.0 + odds / 100.0
    if odds <= -100:
        return 1.0 + 100.0 / -odds
    raise ValueError(f"not valid American odds: {odds}")


def american_to_prob(odds: float) -> float:
    """Implied probability including the book's margin."""
    return 1.0 / american_to_decimal(odds)


def devig_pair(p_a: float, p_b: float, method: str = "multiplicative") -> tuple[float, float]:
    """Remove the margin from a two-way market.

    multiplicative: scale both so they sum to 1 (the standard choice).
    power: find k with p_a**k + p_b**k = 1. Puts more of the margin on the
      longshot, which matches the favourite-longshot bias better.
    """
    total = p_a + p_b
    if method == "multiplicative":
        return p_a / total, p_b / total
    if method == "power":
        lo, hi = 0.5, 3.0
        for _ in range(60):
            k = (lo + hi) / 2
            s = p_a**k + p_b**k
            if s > 1:
                lo = k
            else:
                hi = k
        k = (lo + hi) / 2
        return p_a**k, p_b**k
    raise ValueError(method)


def devig_american(odds_a: float, odds_b: float, method: str = "multiplicative") -> tuple[float, float, float]:
    """Returns (fair_p_a, fair_p_b, overround). Overround 0.045 = 4.5% hold."""
    pa, pb = american_to_prob(odds_a), american_to_prob(odds_b)
    fa, fb = devig_pair(pa, pb, method)
    return fa, fb, pa + pb - 1.0


def logit(p):
    p = np.clip(p, 1e-6, 1 - 1e-6)
    return np.log(p / (1 - p))


def expit(x):
    return 1.0 / (1.0 + np.exp(-x))


# ---------------------------------------------------------------- Kalshi fees
# Kalshi trading fee per order: ceil_to_cent(rate * C * P * (1 - P)), where C is
# contracts and P the price in dollars. Taker rate 0.07 on every market. Maker
# rate 0.0175 only on "fee series" (NBA/NFL/MLB/CFB game markets are on that
# list as of Dec 2026), 0 elsewhere. No fee when a contract settles.
KALSHI_TAKER_RATE = 0.07
KALSHI_MAKER_RATE_FEE_SERIES = 0.0175


def kalshi_fee(price: float, contracts: float = 1.0, *, maker: bool = False,
               fee_series: bool = True, round_up: bool = True) -> float:
    """Fee in dollars for one order of `contracts` at `price`."""
    rate = (KALSHI_MAKER_RATE_FEE_SERIES if fee_series else 0.0) if maker else KALSHI_TAKER_RATE
    raw = rate * contracts * price * (1.0 - price)
    if not round_up:
        return raw
    return math.ceil(raw * 100 - 1e-9) / 100.0


def kalshi_ev_per_contract(p_true: float, price: float, *, maker: bool = False,
                           contracts_per_order: float = 100.0) -> float:
    """Expected profit in dollars per YES contract bought at `price` and held
    to settlement, after fees (fee rounding spread over a typical order size)."""
    fee = kalshi_fee(price, contracts_per_order, maker=maker) / contracts_per_order
    return p_true - price - fee
