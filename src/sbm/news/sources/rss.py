"""Generic RSS source. Default: RealGM's Wiretap, which rewrites reporter
scoops (Shams, Stein, team beat writers) into short items within ~1-2 minutes,
mostly trades, signings and longer-term injuries."""

from __future__ import annotations

import xml.etree.ElementTree as ET_XML

from ..models import NewsEvent
from .base import Source, http_date_ms

REALGM_WIRETAP = "https://basketball.realgm.com/rss/wiretap/0/0.xml"
DELAY_S = 60.0
KEEP_SEEN = 1000


def parse_rss(body: bytes) -> list[dict]:
    root = ET_XML.fromstring(body)
    out = []
    for item in root.iter("item"):
        out.append({
            "guid": (item.findtext("guid") or item.findtext("link") or "").strip(),
            "title": (item.findtext("title") or "").strip(),
            "link": (item.findtext("link") or "").strip(),
            "pubDate": item.findtext("pubDate"),
        })
    return out


class RssSource(Source):
    def __init__(self, store, http, name: str = "realgm", url: str = REALGM_WIRETAP, delay_s: float = DELAY_S):
        self.name = name
        super().__init__(store, http)
        self.url = url
        self.delay_s = delay_s

    def next_delay(self) -> float:
        return self.delay_s

    async def poll(self) -> list[NewsEvent]:
        f = await self.fetch(self.url)
        if not f.ok:
            raise RuntimeError(f"HTTP {f.status}")
        if self.unchanged(f):
            self.store.source_ok(self.name)
            return []
        items = parse_rss(f.body)
        baseline = self.take_baseline_flag()
        events, updates = [], {}
        for it in items:
            if not it["guid"] or it["guid"] in self.state:
                continue
            updates[it["guid"]] = {"seen_ms": f.received_ms}
            events.append(NewsEvent(
                sport=self.sport, source=self.name, kind="news", detected_ms=f.received_ms,
                ts_ms=http_date_ms(it["pubDate"]), event_key=it["guid"], headline=it["title"][:500],
                url=it["link"], is_baseline=baseline,
            ))
        if updates:
            self.state.update(updates)
            self.store.save_state(self.name, updates)
            if len(self.state) > KEEP_SEEN:
                old = sorted(self.state, key=lambda k: self.state[k]["seen_ms"])[: len(self.state) - KEEP_SEEN]
                for k in old:
                    self.state.pop(k)
                self.store.save_state(self.name, {k: None for k in old})
        self.store.log_fetch(self.name, self.url, f.received_ms, f.status, f.last_modified_ms, f.hash,
                             len(items), len(events))
        self.store.source_ok(self.name, changed=bool(events), n_events=len(events))
        return events
