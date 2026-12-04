"""RotoWire player news, read for free from nba.com/stats/fantasynews.

nba.com licenses RotoWire's NBA news feed (the same feed OpticOdds resells)
and renders the latest ~125 items into the page's __NEXT_DATA__ JSON on every
request (the page is served uncached). Each item has RotoWire's publish time,
the NBA personId, team code and a structured injury status, so it is the best
free structured news feed we found. Every new item (or edit) is an event.
"""

from __future__ import annotations

import json
import re

from ..models import NewsEvent
from .base import Source, iso_ms

URL = "https://www.nba.com/stats/fantasynews"
DELAY_S = 20.0
KEEP_SEEN = 2000
_NEXT_DATA = re.compile(rb'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.S)


def parse_items(html: bytes) -> list[dict]:
    m = _NEXT_DATA.search(html)
    if not m:
        raise ValueError("no __NEXT_DATA__ in page (layout changed?)")
    return json.loads(m.group(1))["props"]["pageProps"].get("latestNews") or []


def item_status(item: dict) -> str | None:
    s = (item.get("Injury") or {}).get("Status") or (item.get("Player") or {}).get("InjuryStatus")
    return s.lower().replace(" ", "_") if s else None


class RotowireSource(Source):
    name = "rotowire"

    def next_delay(self) -> float:
        return DELAY_S

    async def poll(self) -> list[NewsEvent]:
        f = await self.fetch(URL, {"Accept": "text/html"})
        if not f.ok:
            raise RuntimeError(f"HTTP {f.status}")
        items = parse_items(f.body)
        baseline = self.take_baseline_flag()
        events, updates = [], {}
        for it in items:
            key = str(it.get("Id"))
            version = it.get("LastEdited") or it.get("DateTime")
            seen = self.state.get(key)
            if seen and seen.get("v") == version:
                continue
            updates[key] = {"v": version, "seen_ms": f.received_ms}
            p, t = it.get("Player") or {}, it.get("Team") or {}
            name = f"{p.get('FirstName', '')} {p.get('LastName', '')}".strip() or None
            team = t.get("Code") or t.get("NBAId")
            status = item_status(it)
            headline = f"{name}: {it.get('Headline', '')}" if name else it.get("Headline", "")
            events.append(NewsEvent(
                sport=self.sport, source=self.name, kind="injury" if status else "news",
                detected_ms=f.received_ms, ts_ms=iso_ms(version), event_key=f"rotowire:{key}",
                team=team, player=name, player_id=p.get("NBAId"), status=status,
                prev_status=None, detail=it.get("Notes"), headline=headline[:500],
                url=p.get("Link"), is_baseline=baseline,
                raw={"id": key, "priority": it.get("Priority"), "edited": bool(seen),
                     "injury": it.get("Injury"), "analysis": it.get("Analysis")},
            ))
        if updates:
            self.state.update(updates)
            self.store.save_state(self.name, updates)
            self._prune()
        self.store.log_fetch(self.name, URL, f.received_ms, f.status, None, f.hash, len(items), len(events))
        self.store.source_ok(self.name, changed=bool(events), n_events=len(events),
                             published_ms=max((e.ts_ms or 0 for e in events), default=None) or None)
        return events

    def _prune(self) -> None:
        if len(self.state) <= KEEP_SEEN:
            return
        old = sorted(self.state, key=lambda k: self.state[k].get("seen_ms", 0))[: len(self.state) - KEEP_SEEN]
        for k in old:
            self.state.pop(k)
        self.store.save_state(self.name, {k: None for k in old})
