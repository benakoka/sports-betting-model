"""A locked database or an outage must not silently end a background loop or lose data."""

import asyncio
import sqlite3
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest

from sbm.collector import Collector
from sbm.config import Settings
from sbm.dashboard import data, live_view
from sbm.keepalive import keep_running
from sbm.live.parse import GameState
from sbm.live.service import LiveFeed
from sbm.live.store import LiveStore
from sbm.models import BookDelta
from sbm.news.store import NewsStore
from sbm.news.watcher import NewsWatcher
from sbm.storage import Store, now_ms, transaction

H = 3600_000


@pytest.fixture
def locked(tmp_path):
    """(path, take the write lock, release it)"""
    path = tmp_path / "m.sqlite3"
    Store(path).close()
    other = sqlite3.connect(path, isolation_level=None)
    yield path, lambda: other.execute("BEGIN IMMEDIATE"), lambda: other.execute("ROLLBACK")
    other.close()


def _state(status, period=4, clock="0:00", away=100, home=90):
    return GameState(milestone_id="m", status=status, period=period, clock=clock, away_score=away, home_score=home,
                     possession=None, last_play=None, provider="x", delayed=False, winner=None, src_updated_ms=None,
                     src_event_ms=None, src_score_ms=None, last_play_id=None, seq=None)


def test_transaction_is_all_or_nothing(tmp_path):
    s = Store(tmp_path / "a.sqlite3")
    with pytest.raises(RuntimeError):
        with transaction(s.conn):
            s.set_status(a=1)
            raise RuntimeError
    assert s.status() == {} and not s.conn.in_transaction


async def test_keep_running_restarts_a_crashed_loop():
    stop, runs = asyncio.Event(), []

    async def loop():
        runs.append(1)
        if len(runs) < 3:
            raise sqlite3.OperationalError("database is locked")
        stop.set()

    await asyncio.wait_for(keep_running("x", loop, stop, retry_s=0.01), 2)
    assert len(runs) == 3


class _Venue:
    name, can_stream = "kalshi", False


async def test_logger_survives_a_locked_database(locked, monkeypatch):
    path, lock, unlock = locked
    monkeypatch.setattr("sbm.collector.STATUS_INTERVAL_S", 0.02)
    store = Store(path)
    store.conn.execute("PRAGMA busy_timeout=1")
    c = Collector(Settings(db_path=path), _Venue(), store)
    lock()
    beat = asyncio.create_task(c.status_loop())
    for i in range(3):
        c._record(BookDelta(venue="kalshi", ticker="T", ts=datetime.now(timezone.utc), seq=i, side="yes",
                            price=0.5, delta=1.0))
    with pytest.raises(sqlite3.OperationalError):
        await c.flush()
    await asyncio.sleep(0.05)
    unlock()
    c._record(BookDelta(venue="kalshi", ticker="T", ts=datetime.now(timezone.utc), seq=3, side="yes",
                            price=0.5, delta=1.0))
    await c.flush()
    await asyncio.sleep(0.05)
    c.stop()
    await beat
    assert [r[0] for r in store.conn.execute("SELECT seq FROM book_deltas ORDER BY id")] == [0, 1, 2, 3]
    assert c.counters["deltas"] == 4
    assert store.status()["heartbeat_ms"]


async def test_news_events_are_kept_while_locked(tmp_path, monkeypatch):
    store = NewsStore(tmp_path / "n.sqlite3")
    saved, fail = [], [True]
    w = NewsWatcher(store, [])

    def record(events):
        if events and fail[0]:
            raise sqlite3.OperationalError("database is locked")
        saved.extend(events)

    monkeypatch.setattr(w, "record", record)
    with pytest.raises(sqlite3.OperationalError):
        w._record_or_keep("s", ["a"])
    monkeypatch.setattr(store, "source_error", lambda *a: (_ for _ in ()).throw(sqlite3.OperationalError("locked")))
    w._note_error("s", "x")  # must not raise
    fail[0] = False
    w._record_or_keep("s", ["b"])
    assert saved == ["a", "b"]


def test_a_final_that_failed_to_save_is_saved_next_time(locked):
    path, lock, unlock = locked
    s = LiveStore(path)
    s.conn.execute("PRAGMA busy_timeout=1")
    s.upsert_game(sport="nba", game_key="G", event_ticker="E", away="A", home="B", milestone_id="m", start_ms=1)
    lock()
    with pytest.raises(sqlite3.OperationalError):
        s.record_state("G", "kalshi", _state("closed"), 5, final=True)
    unlock()
    assert s.record_state("G", "kalshi", _state("closed"), 6, final=True)
    assert s.games()[0]["final_ms"] == 6


async def test_missed_game_is_not_live_and_gets_its_result(tmp_path):
    path = tmp_path / "m.sqlite3"
    Store(path).close()
    s, now = LiveStore(path), now_ms()
    for key, start in (("26DEC29LACIND", now - 40 * H), ("26DEC31SASCHA", now - H), ("26DEC01OLDOLD", now - 20 * 24 * H)):
        s.upsert_game(sport="nba", game_key=key, event_ticker=f"KXNBAGAME-{key}", away=key[7:10], home=key[10:],
                      milestone_id=key, start_ms=start)
        s.record_state(key, "kalshi", _state("inprogress", 1, "4:23", 14, 21), now)
    con = data.connect_ro(path)
    board = {g["key"]: g["state"] for g in live_view.board(con)}
    assert board == {"26DEC31SASCHA": "live"}
    cards = live_view.board(con)
    s.record_state("26DEC31SASCHA", "kalshi", _state("inprogress", 2, "1:00", 40, 41), now)
    assert live_view.with_fresh_scores(con, cards)[0]["score"] == {"away": 40, "home": 41}
    assert cards[0]["score"] == {"away": 14, "home": 21}  # the cached copy is left alone

    def handler(req):
        assert req.url.params.get_list("milestone_ids") == ["26DEC29LACIND"]
        return httpx.Response(200, json={"live_datas": [{"milestone_id": "26DEC29LACIND", "details": {
            "status": "closed", "period": 4, "away_points": 118, "home_points": 120}}]})

    from sbm.venues.kalshi.client import KalshiREST
    rest = KalshiREST("https://k.test", None, 1000)
    rest.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    feed = LiveFeed(Settings(db_path=path), s, rest=rest)
    await feed.catch_up()
    g = next(g for g in live_view.board(con) if g["key"] == "26DEC29LACIND")
    assert g["state"] == "final" and g["score"] == {"away": 118, "home": 120}
    assert feed.missed_games() == []
    con.close()
    await feed.close()


def test_stale_feeds_raise_alerts(tmp_path):
    path = tmp_path / "m.sqlite3"
    Store(path).close()
    n, now = NewsStore(path), now_ms()
    for src in ("nba_injury_report", "nba_lineups"):
        n.source_ok(src)
    n.conn.execute("UPDATE news_sources_status SET last_ok_ms=?", (now - 8 * H,))
    con = data.connect_ro(path)
    texts = [a["text"] for a in data.health(con, path, None)["alerts"]]
    assert any("lineup news stopped updating 8 h ago" in t for t in texts)
    n.source_ok("nba_lineups")
    texts = [a["text"] for a in data.health(con, path, None)["alerts"]]
    assert any(t.startswith("The official NBA injury report hasn't") for t in texts)
    a = data.health(con, path, None, kalshi_key_expires_ms=now - H)["alerts"]
    assert [x["level"] for x in a if "location check" in x["text"]] == ["info"]
    feeds = [{"source": "kalshi", "last_ok_ms": now - 10 * 60_000}, {"source": "kalshi_discovery", "last_ok_ms": now - 2 * H}]
    assert [x["level"] for x in live_view.feed_alerts(feeds, True, now)] == ["bad", "warn"]
    con.close()


@pytest.mark.parametrize("files,expect", [
    ("src/sbm/live/service.py", "sbm-live"),
    ("src/sbm/collector.py tests/x.py docs/a.md README.md", "sbm-logger"),
    ("src/sbm/paper/engine.py", "sbm-paper sbm-dashboard"),
    ("src/sbm/storage.py src/sbm/dashboard/data.py", "sbm-logger sbm-live sbm-news sbm-dashboard"),
    ("src/sbm/venues/kalshi/ws.py", "sbm-logger"),
    ("src/sbm/config.py", "sbm-logger sbm-news sbm-live sbm-dashboard sbm-paper"),
    ("tests/x.py", ""),
])
def test_deploy_restarts_only_what_changed(files, expect):
    text = (Path(__file__).parent.parent / "deploy" / "setup_server.sh").read_text()
    block = text[text.index("  # Restart only the services"):text.index('fi\necho "changed files:')]
    out = subprocess.run(["bash", "-c", f"set -euo pipefail\nchanged=$1\n{block}\necho $RESTART", "_",
                          files.replace(" ", "\n")], capture_output=True, text=True, check=True).stdout
    assert out.strip() == expect


def test_app_shows_the_last_copy_after_a_restart(tmp_path, monkeypatch):
    from sbm.dashboard.server import App
    path = tmp_path / "m.sqlite3"
    Store(path).close()
    first = App(path, sample_growth=False)
    first._app_cached = True
    built = first.refresh_app()
    again = App(path, sample_growth=False)
    monkeypatch.setattr(again, "refresh_app", lambda: pytest.fail("a request must not wait for a build"))
    again._app_cached = True
    again._load_app_cache()
    assert again.cached_app()["now_ms"] == built["now_ms"]
    monkeypatch.setattr(data, "now_ms", lambda: built["now_ms"] + 2 * H)
    old = App(path, sample_growth=False)
    old._load_app_cache()
    assert old._app_cache is None


async def test_price_stream_keeps_reading_while_a_save_is_slow(tmp_path, monkeypatch):
    """Kalshi drops the book feed if we stop reading, so a slow save must not stop us."""
    import json
    import time

    import websockets

    from sbm.venues.kalshi import ws as kws

    n, sent_in = 5000, []

    async def server(conn):
        t = time.monotonic()
        for i in range(n):
            await conn.send(json.dumps({"type": "orderbook_delta", "sid": 1, "seq": i + 1, "msg": {
                "market_ticker": "T", "side": "yes", "price_dollars": "0.50", "delta_fp": "1.00",
                "ts_ms": 1798744000000 + i, "pad": "x" * 400}}))
        sent_in.append(time.monotonic() - t)
        await conn.wait_closed()

    class Signer:
        def headers(self, *a):
            return {}

    class Venue(_Venue):
        can_stream = True

        def stream(self, tickers):
            return kws.KalshiStream(f"ws://127.0.0.1:{port}", Signer(), tickers)

    path = tmp_path / "m.sqlite3"
    store = Store(path)
    c = Collector(Settings(db_path=path), Venue(), store)
    c.tracked = {"T": None}
    slow = c._save
    monkeypatch.setattr(c, "_save", lambda b: (time.sleep(3), slow(b)))
    monkeypatch.setattr("sbm.collector.FLUSH_INTERVAL_S", 0.01)
    async with websockets.serve(server, "127.0.0.1", 0) as srv:
        port = srv.sockets[0].getsockname()[1]
        tasks = [asyncio.create_task(c.stream_loop()), asyncio.create_task(c.flush_loop())]
        for _ in range(100):
            await asyncio.sleep(0.1)
            if c.counters["deltas"] == n:
                break
        c.stop()
        await c.stream.close()
        await asyncio.wait_for(asyncio.gather(*tasks), 10)
    assert sent_in and sent_in[0] < 2.5
    assert store.conn.execute("SELECT COUNT(*) FROM book_deltas").fetchone()[0] == n
