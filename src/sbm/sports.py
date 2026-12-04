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
            # Player props: one market per player per threshold ("Scoot
            # Henderson: 30+ points"), thresholds on a fixed ladder (5, 10,
            # 15, ... for points). If the player never takes the court the
            # market settles at a "fair price", not 0. Ordered by volume
            # (8 days to 2026-12-04: points 29.7M contracts, rebounds 11.0M,
            # assists 9.6M, threes 8.2M, PRA 2.4M, steals 0.9M, blocks 0.5M).
            MarketGroup("prop_points", "KXNBAPTS"),
            MarketGroup("prop_rebounds", "KXNBAREB"),
            MarketGroup("prop_assists", "KXNBAAST"),
            MarketGroup("prop_threes", "KXNBA3PT"),
            MarketGroup("prop_pra", "KXNBAPRA"),  # points + rebounds + assists
            MarketGroup("prop_steals", "KXNBASTL"),
            MarketGroup("prop_blocks", "KXNBABLK"),
            MarketGroup("prop_double_double", "KXNBA2D"),
            MarketGroup("prop_triple_double", "KXNBA3D"),
            # "Protected" twins of the props above (a player who plays only a
            # little gets refunded) trade 1-3% of the volume, so they aren't
            # logged. Add e.g. MarketGroup("prop_points_protected", "KXNBAPTSPROT").
        ),
    ),
    # Placeholders so the shape is clear. Tickers must be confirmed against
    # Kalshi's /series listing before enabling, never guessed.
    # "nfl": Sport("nfl", "NFL", kalshi_groups=(MarketGroup("game", "KXNFLGAME"), ...)),
}


def get_sports(codes: list[str], kinds: list[str] | None = None) -> list[Sport]:
    """`kinds` optionally limits which market groups are logged. Each entry is
    a kind ("prop_points") or a prefix ending in "*" ("prop_*")."""
    unknown = [c for c in codes if c not in SPORTS]
    if unknown:
        raise ValueError(f"Unknown sport(s): {unknown}. Known: {sorted(SPORTS)}")
    sports = [SPORTS[c] for c in codes]
    if not kinds:
        return sports
    return [
        Sport(s.code, s.name, tuple(g for g in s.kalshi_groups if kind_selected(g.kind, kinds)))
        for s in sports
    ]


def kind_selected(kind: str, kinds: list[str]) -> bool:
    for k in kinds:
        if k.endswith("*") and kind.startswith(k[:-1]):
            return True
        if kind == k:
            return True
    return False
