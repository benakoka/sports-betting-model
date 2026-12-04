"""Backfill past official injury reports, for an honest injury backtest.

The injury-aware backtests so far used who *actually* sat (perfect hindsight).
Live, the models only know what the injury report said before tip-off:
questionable players who sit, late scratches and "out" players who play are
all invisible. To measure what the injury report is really worth, we need the
report as it stood before each game. The league keeps old reports at the same
URL pattern, reachable from sbm-1 (not from the cloud sandbox).

`sbm news injury-history` fetches, for every date in a range, the report at a
few fixed ET times (default every hour from noon to 10 PM; the report keeps
every game of the day until tip, so this brackets every tip time) and writes
one row per player-status per report to a parquet file:

  report_et, game_date, game_time_et, matchup, team, player, status, reason

Older seasons publish fewer slots; each wanted time falls back to the closest
earlier report within 90 minutes.
"""

from __future__ import annotations

import logging
import time
from datetime import date, datetime, timedelta
from pathlib import Path

import httpx
import pandas as pd

from .sources.base import ET
from .sources.injury_report import report_url
from .sources.injury_report_pdf import parse_report

log = logging.getLogger(__name__)

DEFAULT_TIMES = [f"{h:02d}:00" for h in range(12, 23)]  # 12 PM .. 10 PM ET


def _slot(d: date, hhmm: str) -> datetime:
    h, m = (int(x) for x in hhmm.split(":"))
    return datetime(d.year, d.month, d.day, h, m, tzinfo=ET)


def fetch_report(client: httpx.Client, slot: datetime, *, back_min: int = 90, step_min: int = 15,
                 pause_s: float = 0.25) -> tuple[datetime, bytes] | None:
    """The newest report at or before `slot`, looking back up to `back_min`."""
    for back in range(0, back_min + 1, step_min):
        s = slot - timedelta(minutes=back)
        urls = [report_url(s)]
        if s.minute == 0:  # older reports: "Injury-Report_2024-01-05_05PM.pdf"
            urls.append(report_url(s).replace(f"_{s.strftime('%I')}_00", f"_{s.strftime('%I')}"))
        for url in urls:
            try:
                r = client.get(url, headers={"Referer": "https://www.nba.com/"})
            except httpx.HTTPError as e:
                log.info("%s: %s", url, e)
                time.sleep(2)
                continue
            time.sleep(pause_s)
            if r.status_code == 200 and r.content[:4] == b"%PDF":
                return s, r.content
    return None


def backfill(start: date, end: date, out: Path, times: list[str] | None = None,
             client: httpx.Client | None = None) -> pd.DataFrame:
    """Fetch and parse reports for every date in [start, end]; resumable: dates
    already in `out` are skipped. Returns the full table."""
    times = times or DEFAULT_TIMES
    have = pd.read_parquet(out) if out.exists() else pd.DataFrame()
    done_dates = set(have.fetch_date) if len(have) else set()
    own = client is None
    client = client or httpx.Client(timeout=30, follow_redirects=True,
                                    headers={"User-Agent": "Mozilla/5.0 (sbm injury history)"})
    frames = [have] if len(have) else []
    try:
        d = start
        while d <= end:
            key = d.isoformat()
            if key in done_dates:
                d += timedelta(days=1)
                continue
            rows, seen = [], set()
            for t in times:
                got = fetch_report(client, _slot(d, t))
                if got is None:
                    continue
                s, pdf = got
                if s in seen:
                    continue
                seen.add(s)
                try:
                    rep = parse_report(pdf)
                except Exception as e:  # a malformed PDF shouldn't stop the backfill
                    log.warning("can't parse report %s: %s", s, e)
                    continue
                for r in rep.rows:
                    rows.append({"fetch_date": key, "report_et": s.strftime("%Y-%m-%d %H:%M"),
                                 "game_date": r.game_date, "game_time_et": r.game_time_et,
                                 "matchup": r.matchup, "team": r.team or r.team_name, "player": r.player,
                                 "status": r.status or "not_submitted", "reason": r.reason})
            # an empty marker row keeps days without games from being refetched
            frames.append(pd.DataFrame(rows) if rows else pd.DataFrame([{"fetch_date": key}]))
            log.info("injury history %s: %d reports, %d rows", key, len(seen), len(rows))
            d += timedelta(days=1)
            if d.day == 1 or d > end:  # checkpoint monthly
                _save(frames, out)
    finally:
        if own:
            client.close()
    return _save(frames, out)


def _save(frames: list[pd.DataFrame], out: Path) -> pd.DataFrame:
    df = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".part")
    df.to_parquet(tmp, index=False)
    tmp.replace(out)
    return df
