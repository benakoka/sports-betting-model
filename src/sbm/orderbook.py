"""In-memory order book rebuilt from a snapshot plus deltas.

Used in streaming mode to write periodic full-book checkpoints, and later by
the backtester to replay `book_snapshots` + `book_deltas` from storage.
"""

from __future__ import annotations

from datetime import datetime

from .models import BookDelta, BookSnapshot


class LocalBook:
    def __init__(self, venue: str, ticker: str):
        self.venue = venue
        self.ticker = ticker
        self.yes: dict[float, float] = {}
        self.no: dict[float, float] = {}
        self.ready = False  # True once a snapshot has been applied
        self.last_ts: datetime | None = None
        self.last_seq: int | None = None

    def apply_snapshot(self, snap: BookSnapshot) -> None:
        self.yes = {p: q for p, q in snap.yes_bids}
        self.no = {p: q for p, q in snap.no_bids}
        self.ready = True
        self.last_ts, self.last_seq = snap.ts, snap.seq

    def apply_delta(self, d: BookDelta) -> None:
        side = self.yes if d.side == "yes" else self.no
        size = round(side.get(d.price, 0.0) + d.delta, 2)
        if size <= 0:
            side.pop(d.price, None)
        else:
            side[d.price] = size
        self.last_ts, self.last_seq = d.ts, d.seq

    def snapshot(self, ts: datetime, source: str = "ws_book") -> BookSnapshot:
        return BookSnapshot(
            venue=self.venue,
            ticker=self.ticker,
            ts=ts,
            yes_bids=sorted(self.yes.items(), key=lambda lv: lv[0], reverse=True),
            no_bids=sorted(self.no.items(), key=lambda lv: lv[0], reverse=True),
            source=source,  # type: ignore[arg-type]
            seq=self.last_seq,
        )
