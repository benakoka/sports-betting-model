"""Tag free-text news (Bluesky posts, RSS items) with the player and team
it is about, using names seen in the structured sources in the last week."""

from __future__ import annotations

import re
import time

from .names import name_key
from .store import NewsStore
from .teams import NBA_TEAMS

REFRESH_S = 600


class PlayerIndex:
    def __init__(self, players: list[tuple[str, str | None]]):
        self.full: dict[str, tuple[str, str | None]] = {}
        last: dict[str, list[tuple[str, str | None]]] = {}
        for name, team in players:
            k = name_key(name)
            if not k:
                continue
            self.full[k] = (name, team)
            last.setdefault(k.split()[-1], []).append((name, team))
        # a bare last name counts only if exactly one known player has it
        self.last = {k: v[0] for k, v in last.items() if len({n for n, _ in v}) == 1 and len(k) >= 5}
        self._full_sorted = sorted(self.full.items(), key=lambda kv: -len(kv[0]))

    def match(self, text: str) -> tuple[str | None, str | None]:
        t = f" {name_key(text)} "
        for k, (name, team) in self._full_sorted:
            if f" {k} " in t:
                return name, team
        for k, (name, team) in self.last.items():
            if f" {k} " in t:
                return name, team
        return None, None


def match_team(text: str) -> str | None:
    for tri, (_city, nick, _aliases) in NBA_TEAMS.items():
        if re.search(rf"\b{re.escape(nick)}\b", text):
            return tri
    return None


class Tagger:
    def __init__(self, store: NewsStore):
        self.store = store
        self._index: PlayerIndex | None = None
        self._built = 0.0

    def index(self) -> PlayerIndex:
        if self._index is None or time.monotonic() - self._built > REFRESH_S:
            since = int((time.time() - 7 * 86400) * 1000)
            rows = self.store.conn.execute(
                "SELECT player, team FROM news_events WHERE player IS NOT NULL AND team IS NOT NULL"
                " AND detected_ms > ? AND source IN ('nba_lineups', 'nba_injury_report', 'rotowire', 'espn_injuries')"
                " GROUP BY player, team", (since,),
            ).fetchall()
            self._index = PlayerIndex(rows)
            self._built = time.monotonic()
        return self._index

    def tag(self, ev) -> None:
        if ev.player and ev.team:
            return
        text = ev.headline or ""
        if not ev.player:
            player, team = self.index().match(text)
            ev.player = player
            ev.team = ev.team or team
        if not ev.team:
            ev.team = match_team(text)
