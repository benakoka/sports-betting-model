"""Keep a service's background loops alive.

Each service (logger, news watcher, live feed) runs several loops as asyncio
tasks. An exception that escapes one ends that task for good while the process,
and systemd, still look healthy: on Dec 31 2026 a "database is locked" did that
to the logger's heartbeat and every news source for hours.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Awaitable, Callable

log = logging.getLogger(__name__)


async def keep_running(name: str, loop: Callable[[], Awaitable[None]], stop: asyncio.Event,
                       retry_s: float = 5.0) -> None:
    """Run `loop` until `stop` is set, starting it again whenever it ends early."""
    while not stop.is_set():
        try:
            await loop()
            if stop.is_set():
                return
            log.error("%s loop ended early; starting it again", name)
        except Exception:
            log.exception("%s loop crashed; starting it again in %.0f s", name, retry_s)
        try:
            await asyncio.wait_for(stop.wait(), timeout=retry_s)
        except asyncio.TimeoutError:
            pass
