"""Command line entry point.

  sbm run [--duration SECONDS]   start the logger (Ctrl-C to stop)
  sbm status                     row counts and the logger's last heartbeat
  sbm markets                    markets the logger would track right now
  sbm model backtest [--out DIR]  NBA walk-forward backtest + Markdown report
  sbm model predict [--days N]    NBA win probabilities for upcoming games,
                                  written to the logger database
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
        for sport in get_sports(settings.sports, settings.market_kinds):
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
    model = sub.add_parser("model", help="NBA prediction model (needs the [model] extra)")
    msub = model.add_subparsers(dest="model_cmd", required=True)
    bt = msub.add_parser("backtest", help="walk-forward backtest and report")
    bt.add_argument("--out", default="reports", help="directory for report.md / results.json")
    bt.add_argument("--no-kalshi", action="store_true", help="skip Kalshi price history")
    pr = msub.add_parser("predict", help="predict upcoming games and store them")
    pr.add_argument("--days", type=float, default=2.0, help="how far ahead to predict")
    pr.add_argument("--no-store", action="store_true", help="print only")
    pbt = msub.add_parser("props-backtest", help="player prop model: walk-forward backtest vs Kalshi")
    pbt.add_argument("--out", default="reports", help="directory for the report")
    pbt.add_argument("--stats", default="points,rebounds,assists,threes,pra")
    pbt.add_argument("--no-oracle", action="store_true", help="skip the lineup-aware comparison run")
    pbt.add_argument("--rps", type=float, default=8.0, help="Kalshi requests/s for price history")
    ppr = msub.add_parser("props-predict", help="price open Kalshi player props and store them")
    ppr.add_argument("--stats", default="points,rebounds,assists,threes,pra")
    ppr.add_argument("--days", type=float, default=2.0)
    ppr.add_argument("--no-store", action="store_true", help="print only")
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
    elif args.cmd == "model":
        from .modeling.nba.cli import run_model_command
        return run_model_command(args, settings)
    return 0


if __name__ == "__main__":
    sys.exit(main())
