"""Command line entry point.

  sbm run [--duration SECONDS]   start the logger (Ctrl-C to stop)
  sbm status                     row counts and the logger's last heartbeat
  sbm markets                    markets the logger would track right now
  sbm dashboard [--host --port]  serve the phone dashboard (read-only)
  sbm news run [--duration S]    start the news watcher (injury report, lineups, ESPN, Bluesky)
  sbm news status                news sources' health and row counts
  sbm news recent [-n N]         latest news events
  sbm news link [--hours H]      (re)link news events to Kalshi markets
  sbm news impact [--hours H]    Kalshi mid-price moves around each news event (CSV)
  sbm news race [--hours H]      which source reported each injury/lineup change first
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import logging
import os
import signal
import sys
import time
from datetime import datetime, timezone

from .collector import Collector, is_in_window
from .config import Settings
from .sports import get_sports
from .storage import Store
from .venues.kalshi.venue import KalshiVenue


def _setup_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)


async def _run(settings: Settings, duration: float | None) -> None:
    store = Store(settings.db_path)
    collector = Collector(settings, KalshiVenue(settings), store)
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, collector.stop)
        except NotImplementedError:  # Windows
            pass
    try:
        await collector.run(duration)
    finally:
        print(json.dumps(store.counts(), indent=2))
        store.close()


async def _markets(settings: Settings) -> None:
    venue = KalshiVenue(settings)
    now = datetime.now(timezone.utc)
    try:
        for sport in get_sports(settings.sports):
            markets = await venue.discover_markets(sport)
            tracked = [m for m in markets if is_in_window(m, now, settings)]
            print(f"{sport.name}: {len(markets)} open markets, {len(tracked)} in the tracking window")
            for m in sorted(tracked, key=lambda m: (m.occurrence_time or now, m.ticker)):
                when = m.occurrence_time.strftime("%Y-%m-%d %H:%MZ") if m.occurrence_time else "?"
                print(f"  {when}  {m.market_kind:<6}  {m.ticker:<40} {m.title}")
    finally:
        await venue.close()


async def _news_run(settings: Settings, duration: float | None) -> None:
    from .news.store import NewsStore
    from .news.watcher import ALL_SOURCES, NewsWatcher, build_sources, make_http

    names = [n.strip() for n in os.environ.get("SBM_NEWS_SOURCES", ",".join(ALL_SOURCES)).split(",") if n.strip()]
    handles = tuple(h.strip() for h in os.environ.get("SBM_NEWS_BLUESKY_HANDLES", "").split(",") if h.strip())
    store = NewsStore(settings.db_path)
    async with make_http() as http:
        watcher = NewsWatcher(store, build_sources(store, http, names, handles or None))
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, watcher.stop)
            except NotImplementedError:
                pass
        logging.getLogger(__name__).info("news watcher started: %s", ", ".join(names))
        try:
            await watcher.run(duration)
        finally:
            print(json.dumps(store.counts(), indent=2))
            store.close()


def _news_cmd(args, settings: Settings) -> None:
    from .news.store import NewsStore

    store = NewsStore(settings.db_path)
    try:
        if args.news_cmd == "status":
            print(json.dumps({"rows": store.counts(), "sources": store.sources_status()}, indent=2))
        elif args.news_cmd == "recent":
            for e in reversed(store.recent_events(args.n, include_baseline=args.baseline)):
                when = datetime.fromtimestamp(e["detected_ms"] / 1000, timezone.utc).strftime("%m-%d %H:%M:%SZ")
                lag = ""
                if e["ts_ms"]:
                    lag = f" (+{(e['detected_ms'] - e['ts_ms']) / 1000:.0f}s)"
                print(f"{when}{lag:>9}  {e['source']:<17} {e['headline']}")
        elif args.news_cmd == "link":
            from .news.linking import link_events

            since = int((time.time() - args.hours * 3600) * 1000)
            print(f"{link_events(store, since)} links written")
        elif args.news_cmd == "impact":
            from .news.impact import impacts

            since = int((time.time() - args.hours * 3600) * 1000)
            rows = impacts(store.conn, since, move=args.move)
            if rows:
                w = csv.DictWriter(sys.stdout, fieldnames=list(rows[0]))
                w.writeheader()
                w.writerows(rows)
            else:
                print("no linked news events with price data in that window", file=sys.stderr)
        elif args.news_cmd == "race":
            from .news.impact import source_race

            since = int((time.time() - args.hours * 3600) * 1000)
            stories, summary = source_race(store.conn, since)
            print(f"{len(stories)} stories (player + status) in the last {args.hours:g} h\n")
            print(f"{'source':<20}{'stories':>8}{'first':>7}{'median lag':>12}")
            for r in summary:
                lag = f"{r['median_lag_s']:.0f}s" if r["median_lag_s"] is not None else "-"
                print(f"{r['source']:<20}{r['stories']:>8}{r['first']:>7}{lag:>12}")
    finally:
        store.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="sbm", description="Sports market data logger")
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser("run", help="start the logger")
    run.add_argument("--duration", type=float, default=None, help="stop after N seconds")
    sub.add_parser("status", help="show row counts and heartbeat")
    sub.add_parser("markets", help="list markets in the tracking window")
    dash = sub.add_parser("dashboard", help="serve the phone dashboard")
    dash.add_argument("--host", default=None, help="default SBM_DASH_HOST or 127.0.0.1")
    dash.add_argument("--port", type=int, default=None, help="default SBM_DASH_PORT or 8080")
    news = sub.add_parser("news", help="news watcher")
    nsub = news.add_subparsers(dest="news_cmd", required=True)
    nrun = nsub.add_parser("run", help="start the news watcher")
    nrun.add_argument("--duration", type=float, default=None)
    nsub.add_parser("status", help="sources' health and row counts")
    nrec = nsub.add_parser("recent", help="latest news events")
    nrec.add_argument("-n", type=int, default=30)
    nrec.add_argument("--baseline", action="store_true", help="include first-run baseline rows")
    nlink = nsub.add_parser("link", help="(re)link news events to Kalshi markets")
    nlink.add_argument("--hours", type=float, default=72)
    nimp = nsub.add_parser("impact", help="price moves around news events, as CSV")
    nimp.add_argument("--hours", type=float, default=24)
    nimp.add_argument("--move", type=float, default=0.02, help="mid move that counts as a reaction")
    nrace = nsub.add_parser("race", help="which source was first, per story")
    nrace.add_argument("--hours", type=float, default=168)
    args = parser.parse_args(argv)

    _setup_logging(args.verbose)
    settings = Settings.from_env()

    if args.cmd == "run":
        asyncio.run(_run(settings, args.duration))
    elif args.cmd == "status":
        store = Store(settings.db_path)
        print(json.dumps({"rows": store.counts(), "status": store.status()}, indent=2))
        store.close()
    elif args.cmd == "markets":
        asyncio.run(_markets(settings))
    elif args.cmd == "dashboard":
        import os

        from .dashboard import data as dash_data
        from .dashboard.server import serve

        serve(
            settings.db_path,
            host=args.host or os.environ.get("SBM_DASH_HOST", "127.0.0.1"),
            port=args.port or int(os.environ.get("SBM_DASH_PORT", "8080")),
            sport=settings.sports[0],
            kalshi_key_expires_ms=dash_data.env_ms("SBM_KALSHI_KEY_EXPIRES"),
        )
    elif args.cmd == "news":
        if args.news_cmd == "run":
            asyncio.run(_news_run(settings, args.duration))
        else:
            _news_cmd(args, settings)
    return 0


if __name__ == "__main__":
    sys.exit(main())
