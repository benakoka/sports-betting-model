"""nba.com starting lineups (the data behind nba.com/players/todays-lineups).

One JSON file per day lists every player on both rosters with
`lineupStatus` (Expected, then Confirmed), `position` (set only for the five
starters) and `rosterStatus` (Active / Inactive). We poll it with
If-Modified-Since every few seconds on game days and record each change:
a projected starter, a confirmed starter, a player moved to the bench or
ruled inactive.
"""

from __future__ import annotations

import json
import logging
from datetime import timedelta

from ..models import NewsEvent
from .base import Source, et_now

log = logging.getLogger(__name__)

URL = "https://stats.nba.com/js/data/leaders/00_daily_lineups_{date}.json"
ACTIVE_DELAY_S = 10.0  # some game today not finished
IDLE_DELAY_S = 300.0


def player_status(p: dict) -> str:
    if (p.get("rosterStatus") or "").lower() != "active":
        return "inactive"
    return "starting" if p.get("position") else "bench"


class LineupsSource(Source):
    name = "nba_lineups"

    def __init__(self, store, http):
        super().__init__(store, http)
        self._lm: dict[str, str] = {}  # url -> Last-Modified header to send back
        self._delay = ACTIVE_DELAY_S

    def next_delay(self) -> float:
        return self._delay

    async def poll(self) -> list[NewsEvent]:
        # Before 6 AM ET keep watching yesterday's file: late West Coast games.
        day = (et_now() - timedelta(hours=6)).strftime("%Y%m%d")
        url = URL.format(date=day)
        headers = {"Referer": "https://www.nba.com/", "Origin": "https://www.nba.com"}
        if url in self._lm:
            headers["If-Modified-Since"] = self._lm[url]
        f = await self.fetch(url, headers)
        if f.status == 304:
            self.store.source_ok(self.name)
            return []
        if f.status in (403, 404):
            # No file yet for this date (off day, or the league hasn't posted it).
            self._delay = IDLE_DELAY_S
            self.store.source_ok(self.name)
            return []
        if not f.ok:
            raise RuntimeError(f"HTTP {f.status}")
        if f.last_modified:
            self._lm = {url: f.last_modified}
        if self.unchanged(f):
            self.store.source_ok(self.name, published_ms=f.last_modified_ms)
            return []
        data = json.loads(f.body)
        events = self._events(data, day, f)
        self.store.log_fetch(self.name, url, f.received_ms, f.status, f.last_modified_ms, f.hash,
                             sum(len(g.get(s, {}).get("players") or []) for g in data.get("games", [])
                                 for s in ("homeTeam", "awayTeam")),
                             len(events))
        self.store.source_ok(self.name, changed=bool(events), published_ms=f.last_modified_ms,
                             n_events=len(events))
        live = any(g.get("gameStatus") != 3 for g in data.get("games", []))
        self._delay = ACTIVE_DELAY_S if live else IDLE_DELAY_S
        return events

    def _events(self, data: dict, day: str, f) -> list[NewsEvent]:
        game_date = f"{day[:4]}-{day[4:6]}-{day[6:]}"
        items: dict[str, dict] = {}
        meta: dict[str, tuple[dict, str, str, str]] = {}
        for g in data.get("games", []):
            home = g.get("homeTeam", {}).get("teamAbbreviation")
            away = g.get("awayTeam", {}).get("teamAbbreviation")
            if home and away:
                self.store.upsert_game(self.sport, game_date, away, home, game_id=g.get("gameId"),
                                       status=str(g.get("gameStatus")))
            for side in ("awayTeam", "homeTeam"):
                team = g.get(side, {}).get("teamAbbreviation")
                for p in g.get(side, {}).get("players") or []:
                    key = f"{g.get('gameId')}|{p.get('personId')}"
                    items[key] = {
                        "status": player_status(p),
                        "lineup": (p.get("lineupStatus") or "").lower(),
                        "position": p.get("position") or "",
                    }
                    meta[key] = (p, team, f"{away}@{home}", str(g.get("gameStatus")))
        # Only players of games still in today's file can "disappear".
        game_ids = {k.split("|")[0] for k in items}
        scope = {k for k in self.state if k.split("|")[0] in game_ids}
        baseline = self.take_baseline_flag()
        events = []
        for key, old, new in self.diff(items, scope):
            if new is None:
                continue  # dropped from the file; not meaningful on its own
            p, team, matchup, game_status = meta[key]
            name = p.get("playerName") or f"{p.get('firstName', '')} {p.get('lastName', '')}".strip()
            if old and old["status"] == new["status"]:
                if old["lineup"] != new["lineup"]:
                    headline = f"{name} ({team}) {new['status']} now {new['lineup']}"
                else:
                    headline = f"{name} ({team}) {new['status']}, position {new['position'] or '-'}"
            elif old:
                headline = f"{name} ({team}) {old['status']} -> {new['status']} ({new['lineup']})"
            else:
                headline = f"{name} ({team}) {new['status']} ({new['lineup']})"
            events.append(NewsEvent(
                sport=self.sport, source=self.name, kind="lineup", detected_ms=f.received_ms,
                ts_ms=f.last_modified_ms, event_key=key, team=team, player=name,
                player_id=str(p.get("personId")), game_id=key.split("|")[0], game_date=game_date,
                matchup=matchup, status=new["status"], prev_status=old["status"] if old else None,
                detail=new["lineup"], headline=headline, url="https://www.nba.com/players/todays-lineups",
                is_baseline=baseline,
                raw={"position": new["position"], "source_timestamp": p.get("timestamp"),
                     "game_status": game_status},
            ))
        return events
