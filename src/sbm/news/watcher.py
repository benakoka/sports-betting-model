"""Runs every news source in its own loop and writes events to SQLite."""

from __future__ import annotations

import asyncio
import logging

import httpx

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

    async def _loop(self, src: Source) -> None:
        if hasattr(src, "stream"):  # push sources (Bluesky Jetstream)
            await src.stream(self.record, self._stop)
            return
        backoff = 5.0
        while not self._stop.is_set():
            try:
                self.record(await src.poll())
                delay = src.next_delay()
                backoff = 5.0
            except Exception as exc:  # network errors, bad payloads: log and keep going
                log.warning("%s poll failed: %s", src.name, exc)
                self.store.source_error(src.name, f"{type(exc).__name__}: {exc}")
                delay = backoff
                backoff = min(backoff * 2, 300.0)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=max(0.2, delay))
            except asyncio.TimeoutError:
                pass

    async def run(self, duration_s: float | None = None) -> None:
        tasks = [asyncio.create_task(self._loop(s), name=s.name) for s in self.sources]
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
