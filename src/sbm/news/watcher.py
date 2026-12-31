"""Runs every news source in its own loop and writes events to SQLite."""

from __future__ import annotations

import asyncio
import logging

import httpx

from ..keepalive import keep_running
from .linking import link_event
from .sources.base import USER_AGENT, Source
from .sources.bluesky import BlueskySource
from .sources.espn import EspnInjuriesSource
from .sources.injury_report import InjuryReportSource
from .sources.lineups import LineupsSource
from .sources.rotowire import RotowireSource
from .sources.rss import RssSource
from .store import NewsStore
from .tagging import Tagger

log = logging.getLogger(__name__)

ALL_SOURCES = ("injury_report", "lineups", "rotowire", "espn", "bluesky", "realgm")


def build_sources(store: NewsStore, http: httpx.AsyncClient, names: list[str],
                  bluesky_handles: tuple[str, ...] | None = None) -> list[Source]:
    out: list[Source] = []
    for n in names:
        if n == "injury_report":
            out.append(InjuryReportSource(store, http))
        elif n == "lineups":
            out.append(LineupsSource(store, http))
        elif n == "rotowire":
            out.append(RotowireSource(store, http))
        elif n == "realgm":
            out.append(RssSource(store, http))
        elif n == "espn":
            out.append(EspnInjuriesSource(store, http))
        elif n == "bluesky":
            out.append(BlueskySource(store, http, bluesky_handles) if bluesky_handles
                       else BlueskySource(store, http))
        else:
            raise ValueError(f"unknown news source {n!r}; known: {ALL_SOURCES}")
    return out


class NewsWatcher:
    def __init__(self, store: NewsStore, sources: list[Source]):
        self.store = store
        self.sources = sources
        self.tagger = Tagger(store)
        self._stop = asyncio.Event()
        self._unsaved: dict[str, list] = {}  # events a locked database refused; saved on the next poll

    def stop(self) -> None:
        self._stop.set()

    def record(self, events) -> None:
        if not events:
            return
        for e in events:
            if not e.player or not e.team:
                try:
                    self.tagger.tag(e)
                except Exception:
                    log.exception("tagging failed")
        ids = self.store.insert_events(events)
        for i, e in zip(ids, events):
            if not e.is_baseline:
                log.info("[%s] %s", e.source, e.headline)
                row = {"id": i, "sport": e.sport, "team": e.team, "player": e.player,
                       "game_date": e.game_date, "matchup": e.matchup, "detected_ms": e.detected_ms}
                try:
                    link_event(self.store, row)
                except Exception:  # linking must never stop the watcher
                    log.exception("linking failed for news %s", i)
        n_base = sum(e.is_baseline for e in events)
        if n_base:
            log.info("[%s] recorded %d baseline rows (first run)", events[0].source, n_base)

    def _record_or_keep(self, name: str, events) -> None:
        """A source marks events as seen before they are stored, so if storing
        them fails they must be kept here or that news is lost."""
        events = self._unsaved.pop(name, []) + list(events or [])
        try:
            self.record(events)
        except Exception:
            self._unsaved[name] = events[-2000:]
            raise

    def _note_error(self, name: str, text: str) -> None:
        try:
            self.store.source_error(name, text)
        except Exception as exc:  # the error is often the locked database itself
            log.warning("could not save %s error: %s", name, exc)

    async def _loop(self, src: Source) -> None:
        if hasattr(src, "stream"):  # push sources (Bluesky Jetstream)
            await src.stream(self.record, self._stop)
            return
        backoff = 5.0
        while not self._stop.is_set():
            try:
                self._record_or_keep(src.name, await src.poll())
                delay = src.next_delay()
                backoff = 5.0
            except Exception as exc:  # network errors, bad payloads: log and keep going
                log.warning("%s poll failed: %s", src.name, exc)
                self._note_error(src.name, f"{type(exc).__name__}: {exc}")
                delay = backoff
                backoff = min(backoff * 2, 300.0)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=max(0.2, delay))
            except asyncio.TimeoutError:
                pass

    async def run(self, duration_s: float | None = None) -> None:
        tasks = [asyncio.create_task(keep_running(s.name, lambda s=s: self._loop(s), self._stop), name=s.name) for s in self.sources]
        if duration_s:
            asyncio.get_running_loop().call_later(duration_s, self.stop)
        await self._stop.wait()
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def make_http() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        timeout=httpx.Timeout(15.0, connect=5.0),
        headers={"User-Agent": USER_AGENT, "Accept": "*/*"},
        follow_redirects=True,
    )
