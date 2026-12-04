"""NBA team identifiers.

NBA tricodes are the same ones Kalshi uses in NBA event tickers (checked
against every KXNBAGAME event on 2026-12-04), so a tricode links news to
markets directly.
"""

from __future__ import annotations

import re

# tricode: (city, nickname, extra aliases)
NBA_TEAMS: dict[str, tuple[str, str, tuple[str, ...]]] = {
    "ATL": ("Atlanta", "Hawks", ()),
    "BOS": ("Boston", "Celtics", ()),
    "BKN": ("Brooklyn", "Nets", ("BRK",)),
    "CHA": ("Charlotte", "Hornets", ("CHO",)),
    "CHI": ("Chicago", "Bulls", ()),
    "CLE": ("Cleveland", "Cavaliers", ()),
    "DAL": ("Dallas", "Mavericks", ()),
    "DEN": ("Denver", "Nuggets", ()),
    "DET": ("Detroit", "Pistons", ()),
    "GSW": ("Golden State", "Warriors", ("GS",)),
    "HOU": ("Houston", "Rockets", ()),
    "IND": ("Indiana", "Pacers", ()),
    "LAC": ("LA", "Clippers", ("Los Angeles Clippers",)),
    "LAL": ("Los Angeles", "Lakers", ("LA Lakers",)),
    "MEM": ("Memphis", "Grizzlies", ()),
    "MIA": ("Miami", "Heat", ()),
    "MIL": ("Milwaukee", "Bucks", ()),
    "MIN": ("Minnesota", "Timberwolves", ()),
    "NOP": ("New Orleans", "Pelicans", ("NO",)),
    "NYK": ("New York", "Knicks", ("NY",)),
    "OKC": ("Oklahoma City", "Thunder", ()),
    "ORL": ("Orlando", "Magic", ()),
    "PHI": ("Philadelphia", "76ers", ("Sixers",)),
    "PHX": ("Phoenix", "Suns", ("PHO",)),
    "POR": ("Portland", "Trail Blazers", ()),
    "SAC": ("Sacramento", "Kings", ()),
    "SAS": ("San Antonio", "Spurs", ("SA",)),
    "TOR": ("Toronto", "Raptors", ()),
    "UTA": ("Utah", "Jazz", ("UTAH",)),
    "WAS": ("Washington", "Wizards", ("WSH",)),
}


def _key(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


_LOOKUP: dict[str, str] = {}
for _tri, (_city, _nick, _aliases) in NBA_TEAMS.items():
    for _name in (_tri, f"{_city} {_nick}", _nick, *_aliases):
        _LOOKUP[_key(_name)] = _tri


def team_tricode(name: str | None) -> str | None:
    """'Washington Wizards', 'WashingtonWizards', 'LA Clippers', 'WSH' -> tricode."""
    if not name:
        return None
    return _LOOKUP.get(_key(name))
