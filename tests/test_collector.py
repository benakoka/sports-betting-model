from datetime import datetime, timedelta, timezone

from sbm.collector import Collector, is_in_window
from sbm.config import Settings
from sbm.models import BookSnapshot, Market, Trade
from sbm.storage import Store
from sbm.venues.base import Venue


def _market(ticker, hours_from_now, status="active", series="KXNBAGAME"):
    return Market(
        venue="fake", ticker=ticker, sport="nba", series_ticker=series, event_ticker="E",
        title=ticker, status=status, market_kind="game",
        occurrence_time=datetime.now(timezone.utc) + timedelta(hours=hours_from_now),
    )


class FakeVenue(Venue):
    name = "fake"

    def __init__(self):
        self.book_calls = 0

    async def discover_markets(self, sport):
        return [
            _market("KXNBAGAME-NOW-A", 1),
            _market("KXNBAGAME-LATER-A", 200),  # outside lookahead
            _market("KXNBAGAME-DONE-A", 1, status="settled"),
        ]

    async def get_orderbook(self, ticker):
        self.book_calls += 1
        return BookSnapshot("fake", ticker, datetime.now(timezone.utc), [(0.5, 10.0)], [(0.4, 5.0)], "rest")

    async def get_trades(self, ticker, since):
        now = datetime.now(timezone.utc)
        return [
            Trade("fake", "t1", "KXNBAGAME-NOW-A", now, 0.5, 3.0, "yes"),
            Trade("fake", "t2", "KXOTHER-ZZZ", now, 0.5, 3.0, "yes"),  # not our sport
        ]

    @property
    def can_stream(self):
        return False

    def stream(self, tickers):
        raise NotImplementedError


def test_window():
    s = Settings()
    now = datetime.now(timezone.utc)
    assert is_in_window(_market("a", 1), now, s)
    assert not is_in_window(_market("a", 100), now, s)
    assert not is_in_window(_market("a", -10), now, s)
    assert not is_in_window(_market("a", 1, status="closed"), now, s)


async def test_poll_mode_end_to_end(tmp_path):
    s = Settings(db_path=tmp_path / "db.sqlite3", poll_interval_s=0.2, poll_trades_interval_s=0.2)
    store = Store(s.db_path)
    venue = FakeVenue()
    c = Collector(s, venue, store)
    await c.run(duration_s=1.0)
    counts = store.counts()
    assert counts["markets"] == 3
    assert set(c.tracked) == {"KXNBAGAME-NOW-A"}
    # book unchanged between polls -> stored once (until snapshot_interval_s)
    assert venue.book_calls > 1 and counts["book_snapshots"] == 1
    assert counts["trades"] == 1  # de-duplicated, other sport filtered out
    status = store.status()
    assert status["mode"] == "poll" and status["tracked_markets"] == 1
    snap = store.latest_snapshot("fake", "KXNBAGAME-NOW-A")
    assert snap["best_yes_bid"] == 0.5 and snap["best_yes_ask"] == 0.6
