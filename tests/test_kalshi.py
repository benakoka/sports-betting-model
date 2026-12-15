import base64
import json
from datetime import datetime, timezone

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, padding, rsa

from sbm.orderbook import LocalBook
from sbm.sports import SPORTS
from sbm.venues.kalshi import parse
from sbm.venues.kalshi.auth import KalshiSigner
from sbm.venues.kalshi.ws import KalshiStream

# Payloads below are trimmed copies of real responses (2026-12-04) or of the
# examples in Kalshi's websocket docs.
REST_BOOK = {
    "orderbook_fp": {
        "no_dollars": [["0.2300", "9.31"], ["0.2700", "900.58"]],
        "yes_dollars": [["0.6700", "59.21"], ["0.7100", "16.59"]],
    }
}
REST_TRADE = {
    "count_fp": "123.68",
    "created_time": "2026-12-04T02:29:49.892136Z",
    "is_block_trade": False,
    "no_price_dollars": "0.2700",
    "taker_book_side": "bid",
    "taker_outcome_side": "yes",
    "taker_side": "yes",
    "ticker": "KXNBAGAME-26DEC06LACMIN-MIN",
    "trade_id": "072ac597-9b41-8ef6-e283-b73509e9c428",
    "yes_price_dollars": "0.7300",
}
REST_MARKET = {
    "ticker": "KXNBASPREAD-26DEC03UTAPOR-UTA9",
    "event_ticker": "KXNBASPREAD-26DEC03UTAPOR",
    "title": "Utah wins by over 8.5 points",
    "status": "active",
    "floor_strike": 8.5,
    "occurrence_datetime": "2026-12-04T06:00:00Z",
    "close_time": "2026-12-06T03:00:00Z",
    "yes_sub_title": "Utah wins by over 8.5 points",
}


def test_rest_orderbook_best_first_and_ask_from_no_side():
    snap = parse.rest_orderbook("T", REST_BOOK, datetime.now(timezone.utc))
    assert snap.yes_bids[0] == (0.71, 16.59)
    assert snap.no_bids[0] == (0.27, 900.58)
    assert snap.best_yes_bid == 0.71
    assert snap.best_yes_ask == 0.73  # 1 - best NO bid


def test_empty_side_omitted():
    snap = parse.rest_orderbook("T", {"orderbook_fp": {"yes_dollars": [["0.5000", "1.00"]]}}, datetime.now(timezone.utc))
    assert snap.no_bids == [] and snap.best_yes_ask is None


def test_rest_trade():
    t = parse.rest_trade(REST_TRADE)
    assert t.yes_price == 0.73 and t.count == 123.68 and t.taker_side == "yes"
    assert t.ts.tzinfo is not None


def test_market_parse():
    nba = SPORTS["nba"]
    m = parse.market(REST_MARKET, nba, nba.kalshi_groups[1])
    assert m.market_kind == "spread" and m.strike == 8.5 and m.sport == "nba"
    assert m.occurrence_time == datetime(2026, 12, 4, 6, tzinfo=timezone.utc)


def test_local_book_snapshot_plus_deltas():
    snap_env = {
        "type": "orderbook_snapshot", "sid": 2, "seq": 2,
        "msg": {"market_ticker": "FED", "yes_dollars_fp": [["0.0800", "300.00"], ["0.2200", "333.00"]],
                "no_dollars_fp": [["0.5400", "20.00"], ["0.5600", "146.00"]]},
    }
    book = LocalBook("kalshi", "FED")
    book.apply_snapshot(parse.ws_snapshot(snap_env))
    book.apply_delta(parse.ws_delta({"type": "orderbook_delta", "sid": 2, "seq": 3, "msg": {
        "market_ticker": "FED", "price_dollars": "0.2200", "delta_fp": "-333.00", "side": "yes", "ts_ms": 1669149841000}}))
    book.apply_delta(parse.ws_delta({"type": "orderbook_delta", "sid": 2, "seq": 4, "msg": {
        "market_ticker": "FED", "price_dollars": "0.4000", "delta_fp": "10.00", "side": "no", "ts_ms": 1669149842000}}))
    out = book.snapshot(datetime.now(timezone.utc))
    assert out.yes_bids == [(0.08, 300.0)]
    assert out.no_bids == [(0.56, 146.0), (0.54, 20.0), (0.4, 10.0)]
    assert out.seq == 4


def test_ws_trade_and_ticker():
    tr = parse.ws_trade({"type": "trade", "sid": 11, "seq": 2, "msg": {
        "trade_id": "d91b", "market_ticker": "X", "yes_price_dollars": "0.3600", "no_price_dollars": "0.6400",
        "count_fp": "136.00", "taker_side": "no", "taker_outcome_side": "no", "ts_ms": 1669149841000}})
    assert tr.yes_price == 0.36 and tr.taker_side == "no"
    tob = parse.ws_ticker({"type": "ticker", "sid": 11, "msg": {
        "market_ticker": "X", "price_dollars": "0.4800", "yes_bid_dollars": "0.4500",
        "yes_ask_dollars": "0.5300", "volume_fp": "33896.00", "open_interest_fp": "20422.00", "ts_ms": 1669149841000}})
    assert (tob.yes_bid, tob.yes_ask, tob.last_price) == (0.45, 0.53, 0.48)


@pytest.mark.parametrize("kind", ["rsa", "ed25519"])
def test_signer_produces_verifiable_signature(kind):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048) if kind == "rsa" else ed25519.Ed25519PrivateKey.generate()
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    signer = KalshiSigner("key-id", pem)
    h = signer.headers("GET", "/trade-api/v2/markets?limit=5")
    msg = f"{h['KALSHI-ACCESS-TIMESTAMP']}GET/trade-api/v2/markets".encode()  # query stripped
    sig = base64.b64decode(h["KALSHI-ACCESS-SIGNATURE"])
    if kind == "rsa":
        key.public_key().verify(sig, msg, padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH), hashes.SHA256())
    else:
        key.public_key().verify(sig, msg)


class FakeWS:
    def __init__(self):
        self.sent = []

    async def send(self, data):
        self.sent.append(json.loads(data))


async def test_ws_seq_gap_requests_snapshot():
    stream = KalshiStream("wss://x", signer=None, tickers={"A", "B"})  # type: ignore[arg-type]
    stream._ws = FakeWS()
    await stream._handle({"type": "subscribed", "id": 1, "msg": {"channel": "orderbook_delta", "sid": 7}})
    base = {"market_ticker": "A", "price_dollars": "0.5000", "delta_fp": "1.00", "side": "yes"}
    await stream._handle({"type": "orderbook_delta", "sid": 7, "seq": 1, "msg": base})
    await stream._handle({"type": "orderbook_delta", "sid": 7, "seq": 2, "msg": base})
    assert stream.gaps == 0 and stream._ws.sent == []
    await stream._handle({"type": "orderbook_delta", "sid": 7, "seq": 5, "msg": base})
    assert stream.gaps == 1
    cmd = stream._ws.sent[-1]
    assert cmd["cmd"] == "update_subscription"
    assert cmd["params"] == {"sids": [7], "market_tickers": ["A", "B"], "action": "get_snapshot"}


async def test_ws_add_markets_uses_update_subscription():
    stream = KalshiStream("wss://x", signer=None, tickers={"A"})  # type: ignore[arg-type]
    stream._ws = FakeWS()
    for i, ch in enumerate(["orderbook_delta", "trade", "ticker"], start=1):
        await stream._handle({"type": "subscribed", "msg": {"channel": ch, "sid": i}})
    await stream.add_markets({"A", "C"})
    assert [c["params"]["market_tickers"] for c in stream._ws.sent] == [["C"]] * 3
    assert all(c["params"]["action"] == "add_markets" for c in stream._ws.sent)


def _trade(i):
    return {"type": "trade", "sid": 2, "msg": {"trade_id": f"t{i}", "market_ticker": "A", "yes_price_dollars": "0.5000",
                                               "count_fp": "1.00", "taker_side": "yes", "ts": 1765000000}}


async def test_ws_book_stall_detected_when_trades_flow_without_book():
    import time as _t

    from sbm.venues.kalshi import ws as wsmod

    stream = KalshiStream("wss://x", signer=None, tickers={"A"})  # type: ignore[arg-type]
    stream._ws = FakeWS()
    await stream._handle({"type": "subscribed", "msg": {"channel": "orderbook_delta", "sid": 1}})
    for i in range(wsmod.STALL_TRADES):
        await stream._handle(_trade(i))
    now = _t.monotonic()
    assert not stream.book_stalled(now)  # many trades, but not long enough yet
    assert stream.book_stalled(now + wsmod.STALL_SECONDS + 1)
    base = {"market_ticker": "A", "price_dollars": "0.5000", "delta_fp": "1.00", "side": "yes"}
    await stream._handle({"type": "orderbook_delta", "sid": 1, "seq": 1, "msg": base})
    assert not stream.book_stalled(now + wsmod.STALL_SECONDS + 1)  # a book message resets it


async def test_ws_quiet_market_is_not_a_stall():
    import time as _t

    from sbm.venues.kalshi import ws as wsmod

    stream = KalshiStream("wss://x", signer=None, tickers={"A"})  # type: ignore[arg-type]
    for i in range(3):
        await stream._handle(_trade(i))
    assert not stream.book_stalled(_t.monotonic() + 10 * wsmod.STALL_SECONDS)


async def test_ws_resubscribes_book_when_kalshi_unsubscribes_it():
    stream = KalshiStream("wss://x", signer=None, tickers={"B", "A"})  # type: ignore[arg-type]
    stream._ws = FakeWS()
    await stream._handle({"type": "subscribed", "msg": {"channel": "orderbook_delta", "sid": 4}})
    await stream._handle({"type": "subscribed", "msg": {"channel": "trade", "sid": 5}})
    await stream._handle({"type": "unsubscribed", "sid": 5})
    assert stream._ws.sent == []  # only the book subscription is watched
    await stream._handle({"type": "unsubscribed", "sid": 4})
    cmd = stream._ws.sent[-1]
    assert cmd["cmd"] == "subscribe"
    assert cmd["params"] == {"channels": ["orderbook_delta"], "market_tickers": ["A", "B"], "use_yes_price": False}
    assert "orderbook_delta" not in stream._sids


class _ScriptedWS:
    """Plays messages, then records whether the client closed it."""

    def __init__(self, msgs):
        self.msgs = [json.dumps(m) for m in msgs]
        self.sent = []
        self.closed = False

    async def send(self, data):
        self.sent.append(json.loads(data))

    async def close(self):
        self.closed = True

    def __aiter__(self):
        return self._gen()

    async def _gen(self):
        for m in self.msgs:
            if self.closed:
                return
            yield m

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


async def test_ws_reconnects_when_book_feed_dies(monkeypatch):
    from sbm.venues.kalshi import ws as wsmod

    class Signer:
        def headers(self, method, path):
            return {}

    conns = []

    def fake_connect(*a, **k):
        msgs = [{"type": "subscribed", "msg": {"channel": "orderbook_delta", "sid": 1}}]
        msgs += [_trade(i) for i in range(wsmod.STALL_TRADES + 5)]
        conns.append(_ScriptedWS(msgs))
        return conns[-1]

    monkeypatch.setattr(wsmod.websockets, "connect", fake_connect)
    monkeypatch.setattr(wsmod, "STALL_SECONDS", 0.0)

    async def no_sleep(_):
        return None

    monkeypatch.setattr(wsmod.asyncio, "sleep", no_sleep)
    stream = KalshiStream("wss://x", signer=Signer(), tickers={"A"})  # type: ignore[arg-type]
    seen = 0
    async for _ in stream:
        seen += 1
        if len(conns) == 2:
            await stream.close()
            break
    assert stream.book_stalls >= 1 and stream.reconnects >= 1
    assert conns[0].closed
    # stopped reading the dead connection right away (+1: first event of the new one)
    assert seen == wsmod.STALL_TRADES + 1
