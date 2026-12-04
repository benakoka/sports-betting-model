"""Reporter and news-wire posts, pushed live from Bluesky's Jetstream.

Most NBA news breaks on X, whose API is paid. On Bluesky, for free:
  shamsbot.bsky.social     mirrors Shams Charania's X posts (~10 s - 3 min behind X)
  rotowirenba.bsky.social  every RotoWire NBA news item, posted the second RotoWire publishes
  nbarumorsbot / hoopsrumors  Hoops Rumors items
  mikeascotto, thesteinline, anthonyvslater, basketballtalk, keithsmithnba, barutha:
                           reporters who post their own scoops there
(activity checked 2026-12-04; add more with SBM_NEWS_BLUESKY_HANDLES).

Jetstream (Bluesky's official JSON firehose) pushes each post about a second
after it is made, filtered server-side to just these accounts, so there is
no polling delay. We keep a cursor so a reconnect replays anything missed.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import time
from urllib.parse import urlencode

import websockets

from ...storage import now_ms
from ..models import NewsEvent
from .base import Source, iso_ms

log = logging.getLogger(__name__)

DEFAULT_HANDLES = (
    "shamsbot.bsky.social",
    "rotowirenba.bsky.social",
    "nbarumorsbot.bsky.social",
    "hoopsrumors.bsky.social",
    "mikeascotto.bsky.social",
    "thesteinline.bsky.social",
    "anthonyvslater.bsky.social",
    "basketballtalk.bsky.social",
    "keithsmithnba.bsky.social",
    "barutha.bsky.social",
)
JETSTREAM_HOSTS = (
    "jetstream2.us-east.bsky.network",
    "jetstream1.us-east.bsky.network",
    "jetstream1.us-west.bsky.network",
    "jetstream2.us-west.bsky.network",
)
RESOLVE_URL = "https://public.api.bsky.app/xrpc/com.atproto.identity.resolveHandle"
CURSOR_KEY = "__cursor__"
KEEP_SEEN = 2000
REPLAY_OVERLAP_US = 5_000_000  # rewind 5 s on reconnect; duplicates are dropped

_STATUS_PATTERNS = [
    ("out", r"\b(ruled out|will not play|won't play|will miss|is out|are out|out for|out tonight|sidelined|season-ending|won't return|will not return)\b"),
    ("doubtful", r"\bdoubtful\b"),
    ("questionable", r"\b(questionable|game-time decision|gtd)\b"),
    ("available", r"\b(will play|is available|cleared to play|will return|returns tonight|upgraded to available|expected to play|plans to play|good to go)\b"),
    ("starting", r"\b(will start|to start|starting lineup|draws the start|gets the start)\b"),
]


def infer_status(text: str) -> str | None:
    """Rough status from wording. Stored with detail='inferred'."""
    t = text.lower()
    for status, pat in _STATUS_PATTERNS:
        if re.search(pat, t):
            return status
    return None


def post_text(record: dict) -> str:
    text = record.get("text") or ""
    ext = ((record.get("embed") or {}).get("external") or {})
    if ext.get("title") and ext["title"] not in text:
        text = f"{text}\n{ext['title']}".strip()
    return text


class BlueskySource(Source):
    name = "bluesky"

    def __init__(self, store, http, handles: tuple[str, ...] = DEFAULT_HANDLES):
        super().__init__(store, http)
        self.handles = handles
        self.did_to_handle: dict[str, str] = {}

    # Streaming source: the watcher calls stream() instead of poll()/next_delay().
    async def resolve(self) -> None:
        for h in self.handles:
            if h in self.did_to_handle.values():
                continue
            try:
                r = await self.http.get(RESOLVE_URL, params={"handle": h})
                if r.status_code == 200:
                    self.did_to_handle[r.json()["did"]] = h
                else:
                    self.store.source_error(self.name, f"resolve {h}: HTTP {r.status_code}")
            except Exception as exc:  # keep going with the handles we could resolve
                self.store.source_error(self.name, f"resolve {h}: {exc}")

    def stream_url(self, host: str) -> str:
        params = [("wantedCollections", "app.bsky.feed.post")]
        params += [("wantedDids", d) for d in sorted(self.did_to_handle)]
        cur = self.state.get(CURSOR_KEY, {}).get("time_us")
        if cur:
            params.append(("cursor", str(int(cur) - REPLAY_OVERLAP_US)))
        return f"wss://{host}/subscribe?{urlencode(params)}"

    def handle_message(self, raw: str | bytes, received_ms: int) -> NewsEvent | None:
        msg = json.loads(raw)
        if msg.get("time_us") and msg["time_us"] > self.state.get(CURSOR_KEY, {}).get("time_us", 0):
            self.state[CURSOR_KEY] = {"time_us": msg["time_us"]}
        commit = msg.get("commit") or {}
        if msg.get("kind") != "commit" or commit.get("operation") != "create" \
                or commit.get("collection") != "app.bsky.feed.post":
            return None
        did, rkey = msg.get("did"), commit.get("rkey")
        uri = f"at://{did}/app.bsky.feed.post/{rkey}"
        if uri in self.state:
            return None
        record = commit.get("record") or {}
        self.state[uri] = {"seen_ms": received_ms}
        self.store.save_state(self.name, {uri: self.state[uri]})
        if record.get("reply"):
            return None  # replies are conversation, not news
        text = post_text(record)
        if not text or text.startswith("\U0001F501"):  # bare "reposted" notices
            return None
        handle = self.did_to_handle.get(did, did)
        return NewsEvent(
            sport=self.sport, source=self.name, kind="social", detected_ms=received_ms,
            ts_ms=iso_ms(record.get("createdAt")), event_key=uri, status=infer_status(text),
            detail="inferred", headline=text[:500], url=f"https://bsky.app/profile/{handle}/post/{rkey}",
            raw={"handle": handle, "jetstream_time_us": msg.get("time_us")},
        )

    def _save_cursor_and_prune(self) -> None:
        if CURSOR_KEY in self.state:
            self.store.save_state(self.name, {CURSOR_KEY: self.state[CURSOR_KEY]})
        posts = [k for k in self.state if k != CURSOR_KEY]
        if len(posts) > KEEP_SEEN:
            old = sorted(posts, key=lambda k: self.state[k].get("seen_ms", 0))[: len(posts) - KEEP_SEEN]
            for k in old:
                self.state.pop(k)
            self.store.save_state(self.name, {k: None for k in old})

    async def stream(self, emit, stop: asyncio.Event) -> None:
        backoff = 2.0
        host_i = 0
        while not stop.is_set():
            await self.resolve()
            if not self.did_to_handle:
                await asyncio.sleep(60)
                continue
            host = JETSTREAM_HOSTS[host_i % len(JETSTREAM_HOSTS)]
            try:
                async with websockets.connect(self.stream_url(host), ping_interval=20, max_size=2**22) as ws:
                    log.info("bluesky: streaming %d accounts from %s", len(self.did_to_handle), host)
                    backoff = 2.0
                    last_save = time.monotonic()
                    async for raw in ws:
                        ev = self.handle_message(raw, now_ms())
                        if ev:
                            emit([ev])
                            self.store.source_ok(self.name, changed=True, published_ms=ev.ts_ms, n_events=1)
                        if time.monotonic() - last_save > 10:
                            self._save_cursor_and_prune()
                            self.store.source_ok(self.name)
                            last_save = time.monotonic()
                        if stop.is_set():
                            break
            except Exception as exc:
                log.warning("bluesky stream (%s) dropped: %s", host, exc)
                self.store.source_error(self.name, f"{host}: {type(exc).__name__}: {exc}")
                host_i += 1
                await asyncio.sleep(backoff + random.random())
                backoff = min(backoff * 2, 120.0)
            finally:
                self._save_cursor_and_prune()
