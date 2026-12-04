"""Sport registry.

A sport is a list of market groups per venue. Adding NFL or college
basketball later means adding an entry here, nothing else. Series tickers
were checked against Kalshi's live /series listing on 2026-12-04.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class MarketGroup:
    kind: str  # venue-neutral name: "game", "spread", "total", ...
    series_ticker: str


@dataclass(frozen=True, slots=True)
class Sport:
    code: str
    name: str
    kalshi_groups: tuple[MarketGroup, ...]


SPORTS: dict[str, Sport] = {
    "nba": Sport(
        code="nba",
        name="NBA",
        kalshi_groups=(
            MarketGroup("game", "KXNBAGAME"),  # moneyline: "<team> wins"
            MarketGroup("spread", "KXNBASPREAD"),  # "<team> wins by over X.5"
            MarketGroup("total", "KXNBATOTAL"),  # "Over X.5 points scored"
        ),
    ),
    # Placeholders so the shape is clear. Tickers must be confirmed against
    # Kalshi's /series listing before enabling, never guessed.
    # "nfl": Sport("nfl", "NFL", kalshi_groups=(MarketGroup("game", "KXNFLGAME"), ...)),
}


def get_sports(codes: list[str]) -> list[Sport]:
    unknown = [c for c in codes if c not in SPORTS]
    if unknown:
        raise ValueError(f"Unknown sport(s): {unknown}. Known: {sorted(SPORTS)}")
    return [SPORTS[c] for c in codes]
