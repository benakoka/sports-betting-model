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
    # A gap this big between model and Kalshi is far more often a broken input
    # (stale box score, wrong roster/minutes) than a real edge. For props the
    # check covers the player's whole ladder: one rung over it skips every rung
    # of that player's stat line, since they all rest on the same projection.
    max_edge: float = 0.20
    min_price: float = 0.05           # skip longshots / near-certainties
    max_price: float = 0.95
    # Weight on the prop model vs the market mid. Backtest (docs/nba_prop_gap_study.md):
    # ~0.45 of a gap is real when tonight's lineups are known exactly, ~0.15 when
    # they aren't; live sits between, so 0.3 until live results say otherwise.
    shrink: float = 0.3
    # Team alarm: if more than this share of a team's prop markets are 15c+ off
    # Kalshi (with at least team_gap_min_markets priced), skip that team's props.
    # In the backtest a team-game tops 20% about 3% of the time; the Dec 4
    # minutes bug pushed PHI to 22%.
    team_gap_alarm: float = 0.20
    team_gap_level: float = 0.15
    team_gap_min_markets: int = 20
    # Learning bets (Ben, 2026-12-04): spots that pass every check but whose edge
    # after fees is between learn_min_edge and min_edge get a tiny fixed bet,
    # recorded under "<strategy>_learn" so the main record stays clean. They
    # exist to collect real fills and outcomes for tuning the blend and edge bar.
    learn: bool = True
    learn_min_edge: float = 0.0
    learn_stake: float = 0.25         # $ per learning bet (at least one contract)
    learn_max_open_frac: float = 0.10  # of equity, all open learning bets together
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
