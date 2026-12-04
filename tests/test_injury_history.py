from datetime import date
from pathlib import Path

import pandas as pd

from sbm.news import injury_history as IH

FIX = Path(__file__).parent / "fixtures" / "news"


class _Client:
    """Serves the 11:00 AM and 6:45 PM Dec 3 fixture reports; 404 otherwise."""

    def __init__(self):
        self.urls = []

    def get(self, url, headers=None):
        self.urls.append(url)
        name = url.rsplit("/", 1)[1]

        class R:
            pass
        r = R()
        p = FIX / name
        r.status_code, r.content = (200, p.read_bytes()) if p.exists() else (404, b"")
        return r


def test_backfill_picks_latest_report_before_each_time(tmp_path, monkeypatch):
    monkeypatch.setattr(IH.time, "sleep", lambda s: None)
    c = _Client()
    out = tmp_path / "ih.parquet"
    df = IH.backfill(date(2026, 12, 3), date(2026, 12, 3), out, times=["12:00", "19:00"], client=c)
    rep = sorted(df.report_et.dropna().unique())
    # 12:00 falls back to 11:00 AM; 19:00 falls back to 6:45 PM
    assert rep == ["2026-12-03 11:00", "2026-12-03 18:45"]
    assert {"player", "status", "matchup", "team"} <= set(df.columns)
    assert df.player.notna().sum() > 10
    # resumable: a second run fetches nothing
    n = len(c.urls)
    IH.backfill(date(2026, 12, 3), date(2026, 12, 3), out, times=["12:00"], client=c)
    assert len(c.urls) == n
    assert len(pd.read_parquet(out)) == len(df)
