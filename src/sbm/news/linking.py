"""Link news events to the Kalshi markets they affect.

Kalshi NBA event tickers end in <yy><MON><dd><AWAY><HOME> (US Eastern date,
NBA tricodes), e.g. KXNBAGAME-26DEC03UTAPOR, KXNBAPTS-26DEC03UTAPOR. Every
market of that game (moneyline, spread, total, quarter lines, every player
prop) gets a `game` link; props whose title names the player
("Scoot Henderson: 30+ points") also get a `player` link.

Links are made when an event is recorded, and can be rebuilt with
`sbm news link` once more markets (e.g. props) have been discovered.
"""

from __future__ import annotations

from datetime import datetime

from .names import name_key
from .sources.base import ET
from .store import NewsStore

_MON = ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")


def kalshi_game_suffix(game_date: str, away: str, home: str) -> str:
    d = datetime.strptime(game_date, "%Y-%m-%d")
    return f"{d:%y}{_MON[d.month - 1]}{d:%d}{away}{home}"


def market_player_name(title: str | None) -> str | None:
    """'Scoot Henderson: 30+ points' -> 'Scoot Henderson'."""
    if not title or ":" not in title:
        return None
    return title.split(":", 1)[0].strip()


def resolve_game(store: NewsStore, ev: dict) -> tuple[str, str, str] | None:
    """(game_date, away, home) for an event row, or None."""
    if ev.get("matchup") and ev.get("game_date") and "@" in ev["matchup"]:
        away, home = ev["matchup"].split("@", 1)
        return ev["game_date"], away, home
    team = ev.get("team")
    if not team:
        return None
    if ev.get("game_date"):
        g = store.find_game(ev["sport"], ev["game_date"], team)
        return (g["game_date"], g["away"], g["home"]) if g else None
    # No date (ESPN, social): the team's next game that hadn't tipped > 3 h before the news.
    detected = ev["detected_ms"]
    day = datetime.fromtimestamp(detected / 1000, ET).strftime("%Y-%m-%d")
    row = store.conn.execute(
        "SELECT game_date, away, home FROM news_games WHERE sport=? AND (away=? OR home=?)"
        " AND game_date >= ? AND (tip_ms IS NULL OR tip_ms > ?) ORDER BY game_date, tip_ms LIMIT 1",
        (ev["sport"], team, team, day, detected - 3 * 3600 * 1000),
    ).fetchone()
    return tuple(row) if row else None


def link_event(store: NewsStore, ev: dict, venue: str = "kalshi") -> int:
    game = resolve_game(store, ev)
    if not game:
        return 0
    suffix = kalshi_game_suffix(*game)
    try:
        markets = store.conn.execute(
            "SELECT ticker, title FROM markets WHERE venue=? AND event_ticker LIKE ?",
            (venue, f"%-{suffix}"),
        ).fetchall()
    except Exception:  # markets table not created yet (logger never ran on this file)
        return 0
    pkey = name_key(ev.get("player"))
    links = []
    for ticker, title in markets:
        is_player = bool(pkey) and name_key(market_player_name(title)) == pkey
        links.append((ev["id"], venue, ticker, "player" if is_player else "game"))
    return store.insert_links(links)


def link_events(store: NewsStore, since_ms: int = 0) -> int:
    cur = store.conn.execute(
        "SELECT * FROM news_events WHERE detected_ms >= ? AND is_baseline = 0", (since_ms,)
    )
    cols = [d[0] for d in cur.description]
    return sum(link_event(store, dict(zip(cols, r))) for r in cur.fetchall())
