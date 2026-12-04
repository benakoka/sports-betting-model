"""Player name normalisation, shared by every source and by market linking.

Sources spell names differently ("Udeh Jr., Ernest" in the NBA injury PDF,
"Ernest Udeh Jr." in lineups, "Nikola Jović" with accents). `name_key` maps
all of them to one comparable key.
"""

from __future__ import annotations

import re
import unicodedata

_SUFFIXES = {"jr", "sr", "ii", "iii", "iv", "v"}


def name_key(name: str | None) -> str:
    if not name:
        return ""
    s = unicodedata.normalize("NFKD", name)
    s = "".join(c for c in s if not unicodedata.combining(c)).lower()
    s = re.sub(r"[^a-z\s-]", "", s.replace(".", "").replace("'", ""))
    parts = [p for p in re.split(r"[\s-]+", s) if p and p not in _SUFFIXES]
    return " ".join(parts)


def last_first_to_display(raw: str) -> str:
    """'Udeh Jr., Ernest' -> 'Ernest Udeh Jr.'; already-display names pass through."""
    raw = " ".join(raw.split())
    if "," not in raw:
        return raw
    last, _, first = raw.partition(",")
    return f"{first.strip()} {last.strip()}".strip()
