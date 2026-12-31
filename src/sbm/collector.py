"""The logger: discovers markets, records books and trades, writes to SQLite.

Two modes, chosen automatically:
  stream  (API key set)  websocket: every book change, trade and ticker
                         update, plus a full-book checkpoint per market every
                         `snapshot_interval_s`.
  poll    (no API key)   REST: each tracked market's full book every
                         `poll_interval_s` (stored when it changed, or at least
                         every `snapshot_interval_s`), trades every
                         `poll_trades_interval_s`. Misses changes between polls.
"""

from __future__ import annotations

import asyncio
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from .config import Settings
from .models import BookDelta, BookSnapshot, LifecycleEvent, Market, TopOfBook, Trade
from .keepalive import keep_running
from .orderbook import LocalBook
from .sports import get_sports
from .storage import Store, transaction
from .venues.base import Venue

log = logging.getLogger(__name__)

FLUSH_INTERVAL_S = 1.0
STATUS_INTERVAL_S = 10.0
MAX_UNSAVED = 200_000  # events kept in memory while the database is locked


def is_in_window(m: Market, now: datetime, s: Settings) -> bool:
    if m.status not in ("active", "open"):
        return False
    when = m.occurrence_time or m.expected_expiration_time
    if when is None:
        return False
    return now - timedelta(hours=s.lookback_hours) <= when <= now + timedelta(hours=s.lookahead_hours)


class Collector:
    def __init__(self, settings: Settings, venue: Venue, store: Store):
        self.s = settings
        self.venue = venue
        self.store = store
        self.sports = get_sports(settings.sports, settings.market_kinds)
        self.tracked: dict[str, Market] = {}
        self.mode = "stream" if venue.can_stream else "poll"
        self.stream = None
        self.books: dict[str, LocalBook] = {}
        self._last_checkpoint: dict[str, float] = {}
        self._buf: dict[str, list] = {"snap": [], "delta": [], "trade": [], "tob": [], "life": []}
        self.counters = {"snapshots": 0, "deltas": 0, "trades": 0, "top_of_book": 0, "lifecycle": 0, "errors": 0}
        self.started = time.time()
        self.last_event_ms: int | None = None
        self.poll_cycle_s: float | None = None
        self._stop = asyncio.Event()
        # All database writes run here, one at a time. A write can wait seconds for the
        # lock; on the main thread that would stop us reading the price stream.
        self._db = ThreadPoolExecutor(1, thread_name_prefix="db")

    # -- discovery ------------------------------------------------------------

    async def discover(self) -> tuple[set[str], set[str]]:
        now = datetime.now(timezone.utc)
        found: list[Market] = []
        for sport in self.sports:
            found.extend(await self.venue.discover_markets(sport))
        await self._in_db(self.store.upsert_markets, found)
        want = {m.ticker: m for m in found if is_in_window(m, now, self.s)}
        added = set(want) - set(self.tracked)
        removed = set(self.tracked) - set(want)
        self.tracked = want
        log.info(
            "Discovery: %d open markets, tracking %d (+%d / -%d)",
            len(found), len(want), len(added), len(removed),
        )
        return added, removed

    async def discovery_loop(self) -> None:
        while not self._stop.is_set():
            await self._sleep(self.s.discovery_interval_s)
            try:
                added, removed = await self.discover()
                if self.stream is not None:
                    await self.stream.add_markets(added)
                    await self.stream.remove_markets(removed)
                for t in removed:
                    self.books.pop(t, None)
            except Exception:
                self.counters["errors"] += 1
                log.exception("Discovery failed")

    # -- buffering --------------------------------------------------------------

    def _record(self, event) -> None:
        self.last_event_ms = int(time.time() * 1000)
        if isinstance(event, BookSnapshot):
            self._buf["snap"].append(event)
        elif isinstance(event, BookDelta):
            self._buf["delta"].append(event)
        elif isinstance(event, Trade):
            self._buf["trade"].append(event)
        elif isinstance(event, TopOfBook):
            self._buf["tob"].append(event)
        elif isinstance(event, LifecycleEvent):
            self._buf["life"].append(event)

    async def _in_db(self, fn, *args):
        # Shielded so a write already handed over still happens when we're shutting down.
        return await asyncio.shield(asyncio.get_running_loop().run_in_executor(self._db, fn, *args))

    async def flush(self) -> None:
        """Write everything buffered, in one transaction. If that fails (another
        process holds the write lock), keep it all for the next try."""
        b, self._buf = self._buf, {"snap": [], "delta": [], "trade": [], "tob": [], "life": []}
        if not any(b.values()):
            return
        before = dict(self.counters)
        try:
            await self._in_db(self._save, b)
        except Exception:
            self.counters.update(before)
            unsaved = sum(len(v) for v in b.values())
            if unsaved <= MAX_UNSAVED:
                self._buf = {k: v + self._buf[k] for k, v in b.items()}
            else:
                log.error("Dropping %d unsaved events: the database has been locked too long", unsaved)
            raise

    def _save(self, b: dict[str, list]) -> None:
        with transaction(self.store.conn):
            self._write(b)

    def _write(self, b: dict[str, list]) -> None:
        if b["snap"]:
            self.counters["snapshots"] += self.store.insert_snapshots(b["snap"])
        if b["delta"]:
            self.counters["deltas"] += self.store.insert_deltas(b["delta"])
        if b["trade"]:
            self.counters["trades"] += self.store.insert_trades(b["trade"])
        if b["tob"]:
            self.counters["top_of_book"] += self.store.insert_top_of_book(b["tob"])
        if b["life"]:
            self.counters["lifecycle"] += self.store.insert_lifecycle(b["life"])

    async def flush_loop(self) -> None:
        while not self._stop.is_set():
            await self._sleep(FLUSH_INTERVAL_S)
            try:
                await self.flush()
            except Exception:
                self.counters["errors"] += 1
                log.exception("Write failed")

    async def status_loop(self) -> None:
        while not self._stop.is_set():
            try:
                await self.write_status()
            except Exception:  # e.g. database is locked: the next beat will tell
                self.counters["errors"] += 1
                log.exception("Heartbeat write failed")
            await self._sleep(STATUS_INTERVAL_S)

    async def write_status(self) -> None:
        extra = {}
        if self.stream is not None:
            extra = {"ws_reconnects": self.stream.reconnects, "ws_seq_gaps": self.stream.gaps,
                     "ws_book_stalls": getattr(self.stream, "book_stalls", 0)}
        status = dict(
            venue=self.venue.name,
            mode=self.mode,
            sports=self.s.sports,
            tracked_markets=len(self.tracked),
            started_at_ms=int(self.started * 1000),
            heartbeat_ms=int(time.time() * 1000),
            last_event_ms=self.last_event_ms,
            poll_cycle_s=self.poll_cycle_s,
            counters=dict(self.counters),
            **extra,
        )
        await self._in_db(lambda: self.store.set_status(**status))

    # -- stream mode ------------------------------------------------------------

    async def stream_loop(self) -> None:
        self.stream = self.venue.stream(set(self.tracked))
        try:
            await self._consume_stream()
        except Exception:
            self.counters["errors"] += 1
            log.exception("Stream crashed; stopping so the service manager restarts us")
            self.stop()

    async def _consume_stream(self) -> None:
        checkpoint = self.s.snapshot_interval_s
        async for ev in self.stream:
            if self._stop.is_set():
                break
            if ev.ticker not in self.tracked and not isinstance(ev, LifecycleEvent):
                continue
            if isinstance(ev, LifecycleEvent):
                # The lifecycle channel is exchange-wide; keep only our sports.
                if not self._is_ours(ev.ticker):
                    continue
            self._record(ev)
            if isinstance(ev, BookSnapshot):
                book = self.books.setdefault(ev.ticker, LocalBook(ev.venue, ev.ticker))
                book.apply_snapshot(ev)
                self._last_checkpoint[ev.ticker] = time.monotonic()
            elif isinstance(ev, BookDelta):
                book = self.books.get(ev.ticker)
                if book and book.ready:
                    book.apply_delta(ev)
                    if time.monotonic() - self._last_checkpoint.get(ev.ticker, 0) >= checkpoint:
                        self._record(book.snapshot(ev.ts))
                        self._last_checkpoint[ev.ticker] = time.monotonic()

    def _is_ours(self, ticker: str) -> bool:
        if ticker in self.tracked:
            return True
        prefixes = [g.series_ticker + "-" for sp in self.sports for g in sp.kalshi_groups]
        return any(ticker.startswith(p) for p in prefixes)

    async def checkpoint_loop(self) -> None:
        """Books that go quiet still get a checkpoint, so a backtest can find a
        recent full book for any moment without replaying from the start."""
        while not self._stop.is_set():
            await self._sleep(self.s.snapshot_interval_s)
            now = datetime.now(timezone.utc)
            mono = time.monotonic()
            for ticker, book in list(self.books.items()):
                if book.ready and mono - self._last_checkpoint.get(ticker, 0) >= self.s.snapshot_interval_s:
                    self._record(book.snapshot(now))
                    self._last_checkpoint[ticker] = mono

    # -- poll mode --------------------------------------------------------------

    async def poll_books_loop(self) -> None:
        last_books: dict[str, tuple] = {}
        while not self._stop.is_set():
            t0 = time.monotonic()
            for ticker in list(self.tracked):
                if self._stop.is_set():
                    break
                try:
                    snap = await self.venue.get_orderbook(ticker)
                except Exception:
                    self.counters["errors"] += 1
                    log.exception("Polling %s failed", ticker)
                    continue
                key = (tuple(snap.yes_bids), tuple(snap.no_bids))
                stale = time.monotonic() - self._last_checkpoint.get(ticker, 0) >= self.s.snapshot_interval_s
                if key != last_books.get(ticker) or stale:
                    self._record(snap)
                    last_books[ticker] = key
                    self._last_checkpoint[ticker] = time.monotonic()
            self.poll_cycle_s = round(time.monotonic() - t0, 1)
            await self._sleep(max(0.0, self.s.poll_interval_s - self.poll_cycle_s))

    async def poll_trades_loop(self) -> None:
        """Poll the venue-wide trade feed and keep our markets' trades. One or
        two requests per cycle instead of one per market. Older trades can be
        backfilled from Kalshi's historical endpoints, so we start from now."""
        since = datetime.now(timezone.utc) - timedelta(minutes=5)
        while not self._stop.is_set():
            try:
                trades = await self.venue.get_trades(None, since)
                for tr in trades:
                    if self._is_ours(tr.ticker):
                        self._record(tr)
                if trades:
                    # min_ts is whole seconds; overlap by a second and rely on
                    # trade_id de-duplication in storage.
                    since = max(tr.ts for tr in trades) - timedelta(seconds=1)
            except Exception:
                self.counters["errors"] += 1
                log.exception("Polling trades failed")
            await self._sleep(self.s.poll_trades_interval_s)

    # -- lifecycle ----------------------------------------------------------------

    async def _sleep(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass

    def stop(self) -> None:
        self._stop.set()

    async def run(self, duration_s: float | None = None) -> None:
        log.info("Starting collector in %s mode for %s on %s", self.mode, self.s.sports, self.venue.name)
        if self.mode == "poll":
            log.warning(
                "No Kalshi API key configured: polling REST order books every %.0fs. "
                "Set KALSHI_API_KEY_ID and KALSHI_PRIVATE_KEY_PATH to stream every change.",
                self.s.poll_interval_s,
            )
        await self.discover()
        tasks = [
            asyncio.create_task(keep_running("discovery", self.discovery_loop, self._stop)),
            asyncio.create_task(keep_running("flush", self.flush_loop, self._stop)),
            asyncio.create_task(keep_running("status", self.status_loop, self._stop)),
        ]
        if self.mode == "stream":
            tasks += [asyncio.create_task(self.stream_loop()), asyncio.create_task(keep_running("checkpoint", self.checkpoint_loop, self._stop))]
        else:
            tasks += [asyncio.create_task(keep_running("poll_books", self.poll_books_loop, self._stop)), asyncio.create_task(keep_running("poll_trades", self.poll_trades_loop, self._stop))]
        if duration_s:
            tasks.append(asyncio.create_task(self._stop_after(duration_s)))
        try:
            await self._stop.wait()
        finally:
            if self.stream is not None:
                await self.stream.close()
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await self.flush()
            await self.write_status()
            self._db.shutdown()
            await self.venue.close()

    async def _stop_after(self, seconds: float) -> None:
        await self._sleep(seconds)
        self.stop()
