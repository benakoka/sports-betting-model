"""Command line entry point.

  sbm run [--duration SECONDS]   start the logger (Ctrl-C to stop)
  sbm status                     row counts and the logger's last heartbeat
  sbm markets                    markets the logger would track right now
  sbm dashboard [--host --port]  serve the phone dashboard (read-only)
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import signal
import sys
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
    return 0


if __name__ == "__main__":
    sys.exit(main())
