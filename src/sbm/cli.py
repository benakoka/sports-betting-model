"""Command line entry point.

  sbm run [--duration SECONDS]   start the logger (Ctrl-C to stop)
  sbm status                     row counts and the logger's last heartbeat
  sbm markets                    markets the logger would track right now
  sbm model backtest [--out DIR]  NBA walk-forward backtest + Markdown report
  sbm model predict [--days N]    NBA win probabilities for upcoming games,
                                  written to the logger database
  sbm dashboard [--host --port]  serve the phone dashboard (read-only)
  sbm paper run                  paper trader: fake money, real Kalshi prices and fees
  sbm paper status|pause|resume|reset [--cash N]
  sbm paper replay --db COPY --start T --end T   run the paper trader over logged data
  sbm news run [--duration S]    start the news watcher (injury report, lineups, ESPN, Bluesky)
  sbm news status                news sources' health and row counts
  sbm news recent [-n N]         latest news events
  sbm news link [--hours H]      (re)link news events to Kalshi markets
  sbm news impact [--hours H]    Kalshi mid-price moves around each news event (CSV)
  sbm news race [--hours H]      which source reported each injury/lineup change first
  sbm live run [--duration S]    start the live game feed (scores, box scores, play-by-play)
  sbm live status                live feed health and row counts
  sbm live games                 tracked games with score and clock
  sbm live box GAME [--source S] player box score, e.g. sbm live box 26DEC03UTAPOR
  sbm live props GAME            each prop line with the player's current stat
  sbm live latency [--hours H]   feed lag and how fast Kalshi prices react to baskets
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
        for sport in get_sports(settings.sports, settings.market_kinds):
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
    if args.news_cmd == "injury-history":  # no database needed
        from datetime import date as _date
        from pathlib import Path as _Path

        from .news.injury_history import backfill

        df = backfill(_date.fromisoformat(args.start), _date.fromisoformat(args.end), _Path(args.out))
        print(f"{len(df)} rows in {args.out}")
        return 0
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


async def _live_run(settings: Settings, duration: float | None) -> None:
    from .live.service import LiveFeed
    from .live.store import LiveStore

    store = LiveStore(settings.db_path)
    feed = LiveFeed(settings, store)
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, feed.stop)
        except NotImplementedError:
            pass
    logging.getLogger(__name__).info("live feed started (sports: %s)", ", ".join(feed.sports))
    try:
        await feed.run(duration)
    finally:
        await feed.close()
        print(json.dumps(store.counts(), indent=2))
        store.close()


def _live_cmd(args, settings: Settings) -> None:
    from .live.store import LiveStore

    store = LiveStore(settings.db_path)
    conn = store.conn
    try:
        if args.live_cmd == "status":
            print(json.dumps({"rows": store.counts(), "feeds": store.feed_status()}, indent=2))
        elif args.live_cmd == "games":
            for g in store.games():
                tip = datetime.fromtimestamp(g["start_ms"] / 1000, timezone.utc).strftime("%m-%d %H:%MZ") if g["start_ms"] else "?"
                score = f"{g['away_score']}-{g['home_score']}" if g["away_score"] is not None else ""
                q = f"Q{g['period']} {g['clock']}" if g["period"] else ""
                print(f"{tip}  {g['game_key']:<16} {g['away']} @ {g['home']}  {g['status'] or '-':<11} {score:>8}  {q}")
        elif args.live_cmd == "box":
            rows = conn.execute(
                "SELECT * FROM live_player_stats WHERE game_key=? AND source=? ORDER BY team, starter DESC, points DESC",
                (args.game, args.source)).fetchall()
            print(f"{'player':<26}{'tm':<5}{'min':>4}{'pts':>5}{'reb':>5}{'ast':>5}{'3pm':>5}{'stl':>5}{'blk':>5}{'to':>4}{'pf':>4}")
            for r in rows:
                print(f"{(r['player_name'] or r['player_id'])[:25]:<26}{r['team'] or '':<5}{r['minutes']:>4}{r['points']:>5}"
                      f"{r['rebounds']:>5}{r['assists']:>5}{r['threes']:>5}{r['steals']:>5}{r['blocks']:>5}"
                      f"{r['turnovers']:>4}{r['fouls']:>4}")
        elif args.live_cmd == "props":
            for r in conn.execute("SELECT * FROM live_prop_progress WHERE game_key=? ORDER BY player_name, stat, line",
                                  (args.game,)):
                cur = r["current"] if r["current"] is not None else "-"
                print(f"{(r['player_name'] or '?')[:24]:<25}{r['stat']:<14}{r['line']:>3}+  now {cur}")
        elif args.live_cmd == "latency":
            from .live.latency import espn_vs_kalshi, feed_lag, market_reaction

            since = int((time.time() - args.hours * 3600) * 1000)
            print("Feed lag, our receive time minus provider play time (s):")
            print("  " + json.dumps(feed_lag(conn, since), default=lambda x: round(x, 2)))
            print("ESPN minus Kalshi, first time each score appeared (s):")
            print("  " + json.dumps(espn_vs_kalshi(conn, since), default=lambda x: round(x, 2)))
            mr = market_reaction(conn, since)
            print(f"Moneyline reaction to made baskets (n={mr['n']}), share of the 30 s move done by offset:")
            if mr["n"]:
                print(f"  average move {mr['move_cents']:.2f}c")
                for name in ("provider", "received"):
                    print(f"  vs {name:<9}" + " ".join(f"{k:+d}s:{v * 100:.0f}%" for k, v in mr[name].items()))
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
    arc = sub.add_parser("archive", help="move old order book rows to compressed Parquet files")
    asub = arc.add_subparsers(dest="archive_cmd", required=True)
    arun = asub.add_parser("run", help="archive rows older than the hot window (prunes only if SBM_ARCHIVE_PRUNE=1 or --prune)")
    arun.add_argument("--dry-run", action="store_true", help="only count what would be archived")
    arun.add_argument("--prune", action="store_true", help="delete archived rows from SQLite after verifying the files")
    arun.add_argument("--table", action="append", help="limit to these tables")
    asub.add_parser("status", help="archived files, rows, last run")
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
    ibt = msub.add_parser("injury-backtest", help="prop model fed the real pre-game injury report vs hindsight")
    ibt.add_argument("--history", default="data/injury_history.parquet", help="`sbm news injury-history` output")
    ibt.add_argument("--minutes-before", type=float, default=60.0)
    ibt.add_argument("--stats", default="points,rebounds,assists,threes,pra")
    ibt.add_argument("--out", default="reports")
    ibt.add_argument("--rps", type=float, default=8.0)
    ppr = msub.add_parser("props-predict", help="price open Kalshi player props and store them")
    ppr.add_argument("--stats", default="points,rebounds,assists,threes,pra")
    ppr.add_argument("--days", type=float, default=2.0)
    ppr.add_argument("--no-store", action="store_true", help="print only")
    sc = msub.add_parser("scorecard", help="score settled predictions vs Kalshi's price, store daily rows")
    sc.add_argument("--days", type=int, default=3, help="ET game days to (re)score")
    from .paper.cli import add_parser as _paper_parser
    _paper_parser(sub)
    dash = sub.add_parser("dashboard", help="serve the phone dashboard")
    dash.add_argument("--host", default=None, help="default SBM_DASH_HOST or 127.0.0.1")
    dash.add_argument("--port", type=int, default=None, help="default SBM_DASH_PORT or 8080")
    dash.add_argument("--demo", action="store_true", help="serve a fake database (PIN 123456) to preview the app")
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
    nih = nsub.add_parser("injury-history", help="backfill past official injury reports to parquet")
    nih.add_argument("--start", required=True, help="YYYY-MM-DD")
    nih.add_argument("--end", required=True, help="YYYY-MM-DD")
    nih.add_argument("--out", default="data/injury_history.parquet")
    live = sub.add_parser("live", help="live game feed")
    lsub = live.add_subparsers(dest="live_cmd", required=True)
    lrun = lsub.add_parser("run", help="start the live game feed")
    lrun.add_argument("--duration", type=float, default=None)
    lrun.add_argument("--track", action="append", default=[],
                      help="also track this game event ticker (e.g. a game that just ended)")
    lsub.add_parser("status", help="feed health and row counts")
    lsub.add_parser("games", help="tracked games")
    lbox = lsub.add_parser("box", help="player box score for a game")
    lbox.add_argument("game")
    lbox.add_argument("--source", default="kalshi", choices=["kalshi", "espn"])
    lprops = lsub.add_parser("props", help="prop lines vs current stats for a game")
    lprops.add_argument("game")
    llat = lsub.add_parser("latency", help="feed lag and market reaction")
    llat.add_argument("--hours", type=float, default=24)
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
    elif args.cmd == "archive":
        from . import archive

        if args.archive_cmd == "run":
            a = archive.ArchiveSettings.from_env(settings.db_path)
            if args.prune:
                a.prune = True
            print(json.dumps(archive.run(a, tables=args.table, dry_run=args.dry_run), indent=2, default=str))
        else:
            print(json.dumps(archive.status(settings.db_path), indent=2))
    elif args.cmd == "model":
        from .modeling.nba.cli import run_model_command
        return run_model_command(args, settings)
    elif args.cmd == "paper":
        from .paper.cli import run as paper_run
        return paper_run(args, settings)
    elif args.cmd == "dashboard":
        from .dashboard import data as dash_data
        from .dashboard.server import serve, serve_demo

        if args.demo:
            serve_demo(host=args.host or "127.0.0.1", port=args.port or 8080)
            return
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
    elif args.cmd == "live":
        if args.live_cmd == "run":
            if args.track:
                os.environ["SBM_LIVE_TRACK"] = ",".join(args.track)
            asyncio.run(_live_run(settings, args.duration))
        else:
            _live_cmd(args, settings)
    return 0


if __name__ == "__main__":
    sys.exit(main())
