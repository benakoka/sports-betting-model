"""Kalshi websocket stream.

Kalshi requires a signed handshake even for public channels, so this only
runs when API credentials are configured.

One connection carries four subscriptions:
  orderbook_delta  full book snapshot per market, then every change
  trade            every public trade
  ticker           best bid/ask, last price, volume
  market_lifecycle_v2  opened/closed/settled (cannot be filtered by market)

Sequence numbers are per subscription. A gap on the order book subscription
means we missed a change for some market, so we ask for fresh snapshots of
every subscribed market (`update_subscription` with `get_snapshot`). On
disconnect we reconnect with backoff and re-subscribe, which also re-sends
snapshots.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
from collections.abc import AsyncIterator

import websockets

from ..base import MarketStream, StreamEvent
from . import parse
from .auth import KalshiSigner

log = logging.getLogger(__name__)

WS_PATH = "/trade-api/ws/v2"
MARKET_CHANNELS = ("orderbook_delta", "trade", "ticker")


class KalshiStream(MarketStream):
    def __init__(self, url: str, signer: KalshiSigner, tickers: set[str]):
        self.url = url
        self.signer = signer
        self.tickers = set(tickers)
        self._ids = itertools.count(1)
        self._ws: websockets.ClientConnection | None = None
        self._sids: dict[str, int] = {}  # channel -> sid
        self._last_seq: dict[int, int] = {}  # sid -> last seq
        self._closed = False
        self.reconnects = 0
        self.gaps = 0

    # -- control ------------------------------------------------------------

    async def _send(self, cmd: str, params: dict) -> None:
        if self._ws is None:
            return
        await self._ws.send(json.dumps({"id": next(self._ids), "cmd": cmd, "params": params}))

    async def _subscribe_all(self) -> None:
        self._sids.clear()
        self._last_seq.clear()
        if self.tickers:
            for channel in MARKET_CHANNELS:
                params = {"channels": [channel], "market_tickers": sorted(self.tickers)}
                if channel == "orderbook_delta":
                    # Docs say the default will flip to true later; pin it so
                    # NO-side prices are always in NO terms like the REST book.
                    params["use_yes_price"] = False
                await self._send("subscribe", params)
        await self._send("subscribe", {"channels": ["market_lifecycle_v2"]})

    async def _update(self, action: str, tickers: set[str]) -> None:
        for channel in MARKET_CHANNELS:
            sid = self._sids.get(channel)
            if sid is not None:
                await self._send(
                    "update_subscription",
                    {"sids": [sid], "market_tickers": sorted(tickers), "action": action},
                )

    async def add_markets(self, tickers: set[str]) -> None:
        new = set(tickers) - self.tickers
        if not new:
            return
        had_any = bool(self.tickers)
        self.tickers |= new
        if had_any and self._sids:
            await self._update("add_markets", new)
        elif self._ws is not None:
            # First markets on an open connection: subscribe from scratch.
            for channel in MARKET_CHANNELS:
                params = {"channels": [channel], "market_tickers": sorted(self.tickers)}
                if channel == "orderbook_delta":
                    params["use_yes_price"] = False
                await self._send("subscribe", params)

    async def remove_markets(self, tickers: set[str]) -> None:
        gone = set(tickers) & self.tickers
        if not gone:
            return
        self.tickers -= gone
        await self._update("delete_markets", gone)

    async def resync_books(self) -> None:
        sid = self._sids.get("orderbook_delta")
        if sid is not None and self.tickers:
            await self._send(
                "update_subscription",
                {"sids": [sid], "market_tickers": sorted(self.tickers), "action": "get_snapshot"},
            )

    async def close(self) -> None:
        self._closed = True
        if self._ws is not None:
            await self._ws.close()

    # -- receive loop ---------------------------------------------------------

    def __aiter__(self) -> AsyncIterator[StreamEvent]:
        return self._run()

    async def _run(self) -> AsyncIterator[StreamEvent]:
        backoff = 1.0
        while not self._closed:
            try:
                headers = self.signer.headers("GET", WS_PATH)
                async with websockets.connect(
                    self.url, additional_headers=headers, max_size=2**26, ping_interval=None
                ) as ws:
                    # Kalshi pings us every 10s; websockets answers automatically.
                    self._ws = ws
                    await self._subscribe_all()
                    backoff = 1.0
                    async for raw in ws:
                        for event in await self._handle(json.loads(raw)):
                            yield event
            except (websockets.ConnectionClosed, OSError, websockets.InvalidStatus) as exc:
                if self._closed:
                    break
                self.reconnects += 1
                log.warning("Kalshi websocket dropped (%s); reconnecting in %.0fs", exc, backoff)
            finally:
                self._ws = None
            if not self._closed:
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 60)

    async def _handle(self, env: dict) -> list[StreamEvent]:
        mtype = env.get("type")
        if mtype == "subscribed":
            msg = env.get("msg", {})
            self._sids[msg.get("channel")] = msg.get("sid")
            return []
        if mtype == "error":
            log.error("Kalshi websocket error: %s", env.get("msg"))
            return []
        # "ok" replies to update_subscription can carry a seq too, so track
        # sequence numbers before discarding control messages.
        sid, seq = env.get("sid"), env.get("seq")
        if sid is not None and seq is not None:
            last = self._last_seq.get(sid)
            self._last_seq[sid] = seq
            if last is not None and seq != last + 1 and sid == self._sids.get("orderbook_delta"):
                self.gaps += 1
                log.warning("Order book sequence gap (%s -> %s); requesting snapshots", last, seq)
                await self.resync_books()

        if mtype in ("ok", "unsubscribed", None):
            return []
        if mtype == "orderbook_snapshot":
            return [parse.ws_snapshot(env)]
        if mtype == "orderbook_delta":
            return [parse.ws_delta(env)]
        if mtype == "trade":
            return [parse.ws_trade(env)]
        if mtype == "ticker":
            return [parse.ws_ticker(env)]
        if mtype == "market_lifecycle_v2":
            ev = parse.ws_lifecycle(env)
            return [ev] if ev else []
        return []
