"""Bet sizing: fractional Kelly on the edge after fees, with hard caps.

For a contract that costs q (price + fee per contract) and pays $1 with
probability p, full Kelly stakes f* = (p - q) / (1 - q) of the bankroll. That
already varies the bet with the model's confidence (p), the odds (q) and the
payout (1 - q): a bigger edge or a better price means a bigger bet, and no
edge means no bet.

We bet a fraction of that (quarter Kelly by default) because the model's p
is an estimate. Before sizing, p is shrunk toward the market price
(`shrink`: 0 = trust the market, 1 = trust the model), since backtests showed
the market is at least as accurate as the model. Each strategy's shrink can
later be set from its own track record once there are enough settled bets.
"""

from __future__ import annotations

import math
from dataclasses import dataclass


@dataclass
class SizingRules:
    kelly_fraction: float = 0.25
    max_bet_frac: float = 0.05        # of equity, per bet
    max_game_frac: float = 0.15       # of equity, all bets on one game
    max_open_frac: float = 0.60       # of equity, all open bets together
    daily_loss_limit: float = 0.20    # stop new bets for the day after losing this share
    min_edge: float = 0.03            # expected profit per contract, after fees, in $ (3c)
    max_edge: float = 0.20            # bigger "edges" mean the model is missing news: skip
    min_price: float = 0.05           # skip longshots / near-certainties
    max_price: float = 0.95
    shrink: float = 0.5               # weight on the model vs the market mid when sizing
    # The game-winner model lost to Kalshi's price in the backtest (blend weight
    # ~0.07 vs the closing line, taker about -5% after fees), so it gets far less
    # trust: a 10% weight needs a 30c+ gap to clear a 3c edge, beyond max_edge,
    # i.e. effectively no game-winner bets until it earns more (Ben, 2026-12-04).
    shrink_game: float = 0.1

    def shrink_for(self, strategy: str | None = None, ticker: str | None = None) -> float:
        game = strategy == "game_model" or (ticker or "").startswith(("KXNBAGAME-", "KXNBASPREAD-"))
        return self.shrink_game if game else self.shrink

    def as_dict(self) -> dict:
        return dict(self.__dict__)


def shrunk_p(p_model: float, p_market: float | None, shrink: float) -> float:
    if p_market is None:
        return p_model
    return p_market + shrink * (p_model - p_market)


def kelly_fraction(p: float, cost: float) -> float:
    if cost <= 0 or cost >= 1 or p <= cost:
        return 0.0
    return (p - cost) / (1.0 - cost)


def contracts_for(stake: float, unit_cost: float) -> int:
    if unit_cost <= 0:
        return 0
    return max(int(math.floor(stake / unit_cost + 1e-9)), 0)
