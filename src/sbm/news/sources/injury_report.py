"""Official NBA injury report: a new PDF every 15 minutes at a known URL.

We request the next report a second after its slot starts and retry every
couple of seconds until it appears (it usually lands ~4 s after the slot), so
a change is seen within seconds of the league publishing it. Each player's
status is diffed against the previous report; only changes become events.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta

from ...storage import now_ms
from ..models import NewsEvent
from .base import ET, Source, et_now
from .injury_report_pdf import InjuryReport, parse_report

log = logging.getLogger(__name__)

BASE_URL = "https://ak-static.cms.nba.com/referee/injury/Injury-Report_{date}_{hh}_{mm}{ampm}.pdf"
SLOT_MINUTES = 15
GIVE_UP_AFTER_S = 600  # stop retrying a slot 10 minutes in (some slots are skipped)
RETRY_S = 2.0


def slot_start(t: datetime) -> datetime:
    t = t.astimezone(ET).replace(second=0, microsecond=0)
    return t - timedelta(minutes=t.minute % SLOT_MINUTES)


def report_url(slot: datetime) -> str:
    slot = slot.astimezone(ET)
    return BASE_URL.format(date=slot.strftime("%Y-%m-%d"), hh=slot.strftime("%I"),
                           mm=slot.strftime("%M"), ampm=slot.strftime("%p"))


def tip_ms(game_date: str, game_time_et: str) -> int | None:
    """'2026-12-03', '07:30' -> epoch ms. The PDF has no AM/PM; NBA tips run
    from late morning to 10:30 PM ET, so hours 1-10 are PM and 11-12 are as is."""
    try:
        hh, mm = (int(x) for x in game_time_et.split(":"))
    except ValueError:
        return None
    if 1 <= hh <= 10:
        hh += 12
    dt = datetime.strptime(game_date, "%Y-%m-%d").replace(hour=hh % 24, minute=mm, tzinfo=ET)
    return int(dt.timestamp() * 1000)


def _items(report: InjuryReport) -> dict[str, dict]:
    out = {}
    for r in report.rows:
        if r.player:
            out[r.key] = {"status": r.status, "reason": r.reason}
        else:
            out[r.key] = {"status": "not_submitted"}
    return out


class InjuryReportSource(Source):
    name = "nba_injury_report"

    def __init__(self, store, http):
        super().__init__(store, http)
        self.done_slot: datetime | None = None
        self._delay = 0.0

    def next_delay(self) -> float:
        return self._delay

    async def poll(self) -> list[NewsEvent]:
        now = et_now()
        slot = slot_start(now)
        if self.done_slot is None:
            # Startup: seed from the newest report that exists.
            for back in range(0, 8):
                candidate = slot - timedelta(minutes=SLOT_MINUTES * back)
                events = await self._try_slot(candidate)
                if events is not None:
                    return events
            self._delay = RETRY_S * 5
            return []
        if slot <= self.done_slot:
            nxt = self.done_slot + timedelta(minutes=SLOT_MINUTES)
            self._delay = max(0.5, (nxt - now).total_seconds() + 1.0)
            return []
        events = await self._try_slot(slot)
        if events is not None:
            return events
        if (now - slot).total_seconds() > GIVE_UP_AFTER_S:
            log.warning("injury report for %s never appeared; skipping", slot)
            self.store.source_error(self.name, f"missing report {report_url(slot)}")
            self.done_slot = slot
            self._delay = 1.0
        else:
            self._delay = RETRY_S
        return []

    async def _try_slot(self, slot: datetime) -> list[NewsEvent] | None:
        url = report_url(slot)
        f = await self.fetch(url, {"Referer": "https://www.nba.com/"})
        if not f.ok:
            return None
        self.done_slot = slot
        self._delay = 0.0
        if self.unchanged(f):
            self.store.log_fetch(self.name, url, f.received_ms, f.status, f.last_modified_ms, f.hash, None, 0)
            self.store.source_ok(self.name, published_ms=f.last_modified_ms)
            return []
        report = await asyncio.to_thread(parse_report, f.body)
        events = self._events(report, f.received_ms, f.last_modified_ms or int(slot.timestamp() * 1000), url)
        self.store.log_fetch(self.name, url, f.received_ms, f.status, f.last_modified_ms, f.hash,
                             len(report.rows), len(events))
        self.store.source_ok(self.name, changed=bool(events), published_ms=f.last_modified_ms,
                             n_events=len(events))
        return events

    def _events(self, report: InjuryReport, detected: int, published: int, url: str) -> list[NewsEvent]:
        for r in report.rows:
            away, _, home = r.matchup.partition("@")
            if away and home:
                self.store.upsert_game(self.sport, r.game_date, away, home, tip_et=f"{r.game_time_et} ET",
                                       tip_ms=tip_ms(r.game_date, r.game_time_et))
        listed = report.matchups
        scope = {k for k in self.state if tuple(k.split("|")[:2]) in listed}
        baseline = self.take_baseline_flag()
        rows_by_key = {r.key: r for r in report.rows}
        events = []
        for key, old, new in self.diff(_items(report), scope):
            game_date, matchup, team, who = key.split("|", 3)
            r = rows_by_key.get(key)
            player = None if who == "__team__" else who
            if player is None:
                kind = "team_report"
                status = "not_submitted" if new else "submitted"
                headline = f"{team} injury report {'not yet submitted' if new else 'submitted'} ({matchup} {game_date})"
                detail = None
            else:
                kind = "injury"
                status = new["status"] if new else "removed"
                detail = (new or old or {}).get("reason")
                if old and new and old["status"] == new["status"]:
                    headline = f"{player} ({team}) {status}: reason updated to {detail}"
                elif old:
                    headline = f"{player} ({team}) {old['status']} -> {status}"
                    headline += f": {detail}" if new else " (no longer on the report)"
                else:
                    headline = f"{player} ({team}) listed {status}: {detail}"
            events.append(NewsEvent(
                sport=self.sport, source=self.name, kind=kind, detected_ms=detected, ts_ms=published,
                event_key=key, team=team if len(team) <= 3 else None, player=player, game_date=game_date,
                matchup=matchup, status=status, prev_status=old.get("status") if old else None,
                detail=detail, headline=headline, url=url, is_baseline=baseline,
                raw={"game_time_et": r.game_time_et} if r else {},
            ))
        return events
