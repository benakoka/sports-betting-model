"""ESPN injuries feed (site.api.espn.com). Each entry carries its own
published time (`date`) and a short news blurb, so it doubles as a news feed:
a new blurb or a new status for a player becomes an event."""

from __future__ import annotations

import json

from ..models import NewsEvent
from ..teams import team_tricode
from .base import Source, iso_ms

URL = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/injuries"
DELAY_S = 30.0


class EspnInjuriesSource(Source):
    name = "espn_injuries"

    def next_delay(self) -> float:
        return DELAY_S

    async def poll(self) -> list[NewsEvent]:
        f = await self.fetch(URL)
        if not f.ok:
            raise RuntimeError(f"HTTP {f.status}")
        if self.unchanged(f):
            self.store.source_ok(self.name)
            return []
        data = json.loads(f.body)
        items, meta = {}, {}
        for team_block in data.get("injuries", []):
            team = team_tricode(team_block.get("displayName"))
            for inj in team_block.get("injuries", []):
                ath = inj.get("athlete", {})
                key = str(inj.get("id") or ath.get("displayName"))
                items[key] = {"status": (inj.get("status") or "").lower(), "date": inj.get("date")}
                meta[key] = (inj, ath, team)
        baseline = self.take_baseline_flag()
        events = []
        for key, old, new in self.diff(items):
            if new is None:
                continue  # ESPN drops healthy players silently; the official report covers removals
            inj, ath, team = meta[key]
            name = ath.get("displayName")
            short = inj.get("shortComment") or ""
            events.append(NewsEvent(
                sport=self.sport, source=self.name, kind="injury", detected_ms=f.received_ms,
                ts_ms=iso_ms(inj.get("date")), event_key=key, team=team, player=name,
                status=new["status"], prev_status=old["status"] if old else None,
                detail=short, headline=f"{name} ({team}) {new['status']}: {short}"[:500],
                url=next((lk.get("href") for lk in ath.get("links", []) if "playercard" in lk.get("rel", [])), None),
                is_baseline=baseline, raw={"longComment": inj.get("longComment")},
            ))
        n = sum(len(t.get("injuries", [])) for t in data.get("injuries", []))
        self.store.log_fetch(self.name, URL, f.received_ms, f.status, None, f.hash, n, len(events))
        self.store.source_ok(self.name, changed=bool(events), n_events=len(events))
        return events
