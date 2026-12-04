"""Reporter posts via Bluesky's free public API.

Most NBA news breaks on X first. X's API is paid, so for now we follow
Bluesky accounts that mirror reporters (shamsbot.bsky.social reposts Shams
Charania's X posts within ~0-4 minutes). Each new post becomes a `social`
event; we try to tag the player and team it is about and guess the status
from the wording (marked detail='inferred'), which a human or a later model
should confirm.
"""

from __future__ import annotations

import json
import re
import time

from ..models import NewsEvent
from ..names import name_key
from ..teams import NBA_TEAMS
from .base import Source, iso_ms

FEED_URL = "https://public.api.bsky.app/xrpc/app.bsky.feed.getAuthorFeed?actor={actor}&limit=25&filter=posts_no_replies"
DEFAULT_HANDLES = ("shamsbot.bsky.social",)
DELAY_S = 15.0
KEEP_SEEN = 1000  # remembered post ids; feeds return the newest 25 per account

_STATUS_PATTERNS = [
    ("out", r"\b(ruled out|will not play|won't play|will miss|is out|are out|out for|out tonight|sidelined|season-ending)\b"),
    ("doubtful", r"\bdoubtful\b"),
    ("questionable", r"\b(questionable|game-time decision|gtd)\b"),
    ("available", r"\b(will play|is available|cleared to play|will return|returns tonight|upgraded to available|expected to play)\b"),
    ("starting", r"\b(will start|to start|starting)\b"),
]


def infer_status(text: str) -> str | None:
    t = text.lower()
    for status, pat in _STATUS_PATTERNS:
        if re.search(pat, t):
            return status
    return None


class PlayerIndex:
    """Players seen recently in other sources, for tagging free-text posts."""

    def __init__(self, players: list[tuple[str, str | None]]):
        self.full: dict[str, tuple[str, str | None]] = {}
        last: dict[str, list[tuple[str, str | None]]] = {}
        for name, team in players:
            k = name_key(name)
            if not k:
                continue
            self.full[k] = (name, team)
            last.setdefault(k.split()[-1], []).append((name, team))
        self.last = {k: v[0] for k, v in last.items() if len({n for n, _ in v}) == 1 and len(k) >= 5}

    def match(self, text: str) -> tuple[str | None, str | None]:
        t = f" {name_key(text)} "
        for k, (name, team) in sorted(self.full.items(), key=lambda kv: -len(kv[0])):
            if f" {k} " in t:
                return name, team
        for k, (name, team) in self.last.items():
            if f" {k} " in t:
                return name, team
        return None, None


def match_team(text: str) -> str | None:
    for tri, (city, nick, _aliases) in NBA_TEAMS.items():
        if re.search(rf"\b{re.escape(nick)}\b", text):
            return tri
    return None


class BlueskySource(Source):
    name = "bluesky"

    def __init__(self, store, http, handles: tuple[str, ...] = DEFAULT_HANDLES):
        super().__init__(store, http)
        self.handles = handles

    def next_delay(self) -> float:
        return DELAY_S

    def _player_index(self) -> PlayerIndex:
        since = int((time.time() - 7 * 86400) * 1000)
        rows = self.store.conn.execute(
            "SELECT DISTINCT player, team FROM news_events WHERE player IS NOT NULL AND detected_ms > ?"
            " AND source != ?", (since, self.name),
        ).fetchall()
        return PlayerIndex(rows)

    async def poll(self) -> list[NewsEvent]:
        events: list[NewsEvent] = []
        baseline = self.take_baseline_flag()
        index = None
        for handle in self.handles:
            url = FEED_URL.format(actor=handle)
            f = await self.fetch(url)
            if not f.ok:
                self.store.source_error(self.name, f"{handle}: HTTP {f.status}")
                continue
            feed = json.loads(f.body).get("feed", [])
            new_posts = [it["post"] for it in feed if it.get("post", {}).get("uri") not in self.state]
            if not new_posts:
                continue
            index = index or self._player_index()
            updates = {}
            for post in new_posts:
                rec = post.get("record", {})
                text = rec.get("text", "")
                updates[post["uri"]] = {"seen_ms": f.received_ms}
                if not text or text.startswith("\U0001F501"):  # bare repost notice
                    continue
                player, team = index.match(text)
                team = team or match_team(text)
                rkey = post["uri"].rsplit("/", 1)[-1]
                events.append(NewsEvent(
                    sport=self.sport, source=self.name, kind="social", detected_ms=f.received_ms,
                    ts_ms=iso_ms(rec.get("createdAt")), event_key=post["uri"], team=team, player=player,
                    status=infer_status(text), detail="inferred", headline=text[:500],
                    url=f"https://bsky.app/profile/{handle}/post/{rkey}", is_baseline=baseline,
                    raw={"handle": handle, "indexed_at": post.get("indexedAt")},
                ))
            self.state.update(updates)
            self.store.save_state(self.name, updates)
            self.store.log_fetch(self.name, url, f.received_ms, f.status, None, f.hash, len(feed),
                                 len(new_posts))
        self._prune()
        self.store.source_ok(self.name, changed=bool(events), n_events=len(events))
        return events

    def _prune(self) -> None:
        if len(self.state) <= KEEP_SEEN:
            return
        by_age = sorted(self.state, key=lambda k: self.state[k].get("seen_ms", 0))
        old = by_age[: len(self.state) - KEEP_SEEN]
        if old:
            for k in old:
                self.state.pop(k)
            self.store.save_state(self.name, {k: None for k in old})
