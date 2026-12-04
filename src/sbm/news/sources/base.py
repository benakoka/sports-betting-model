"""Shared plumbing for news sources: HTTP fetch with timing, and state diffing."""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo

import httpx

from ...storage import now_ms
from ..models import NewsEvent
from ..store import NewsStore

log = logging.getLogger(__name__)
ET = ZoneInfo("America/New_York")

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0 Safari/537.36"
)


def et_now() -> datetime:
    return datetime.now(ET)


def http_date_ms(value: str | None) -> int | None:
    if not value:
        return None
    try:
        return int(parsedate_to_datetime(value).timestamp() * 1000)
    except (TypeError, ValueError):
        return None


def iso_ms(value: str | None) -> int | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


@dataclass(slots=True)
class Fetched:
    url: str
    status: int
    body: bytes
    received_ms: int  # when the response finished arriving
    last_modified_ms: int | None
    last_modified: str | None = None  # raw header, for If-Modified-Since

    @property
    def ok(self) -> bool:
        return self.status == 200

    @property
    def hash(self) -> str:
        return hashlib.sha256(self.body).hexdigest()[:16]


class Source:
    """A news source. Subclasses implement `poll` and `next_delay`."""

    name = "source"
    sport = "nba"

    def __init__(self, store: NewsStore, http: httpx.AsyncClient):
        self.store = store
        self.http = http
        self.state: dict[str, dict] = store.load_state(self.name)
        # First poll after a fresh install: everything looks new, so those rows
        # are flagged is_baseline and analysis skips them.
        self.baseline_pending = not self.state
        self._last_hash: str | None = None

    async def fetch(self, url: str, headers: dict | None = None) -> Fetched:
        r = await self.http.get(url, headers=headers or {})
        lm = r.headers.get("last-modified")
        return Fetched(url, r.status_code, r.content, now_ms(), http_date_ms(lm), lm)

    def unchanged(self, f: Fetched) -> bool:
        """True if the body is byte-identical to the last one we processed."""
        h = f.hash
        if h == self._last_hash:
            return True
        self._last_hash = h
        return False

    def diff(self, current: dict[str, dict], scope: set[str] | None = None
             ) -> list[tuple[str, dict | None, dict | None]]:
        """Compare `current` items with saved state.

        Returns (key, old, new) for new and changed keys, and (key, old, None)
        for keys that vanished. `scope` limits which saved keys may be treated
        as vanished (e.g. only keys for games still listed). Saved state is
        updated; keys that vanished outside the scope are dropped silently.
        """
        changes: list[tuple[str, dict | None, dict | None]] = []
        updates: dict[str, dict | None] = {}
        for k, v in current.items():
            old = self.state.get(k)
            if old != v:
                changes.append((k, old, v))
                updates[k] = v
        for k in list(self.state):
            if k not in current:
                if scope is None or k in scope:
                    changes.append((k, self.state[k], None))
                updates[k] = None
        for k, v in updates.items():
            if v is None:
                self.state.pop(k, None)
            else:
                self.state[k] = v
        if updates:
            self.store.save_state(self.name, updates)
        return changes

    def take_baseline_flag(self) -> bool:
        flag = self.baseline_pending
        self.baseline_pending = False
        return flag

    async def poll(self) -> list[NewsEvent]:  # pragma: no cover - interface
        raise NotImplementedError

    def next_delay(self) -> float:  # pragma: no cover - interface
        raise NotImplementedError
