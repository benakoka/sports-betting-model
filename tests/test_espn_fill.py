"""ESPN gap fill: summary JSON -> hoopR mirror rows. Fixture is ESPN's summary
for 401910068 (IND 124 at CHA 107, 2026-12-01), as archived by hoopR-nba-raw;
the expected values were checked against the mirror's own parquet rows."""
import json
from pathlib import Path

import pandas as pd

from sbm.modeling.nba import data as D
from sbm.modeling.nba import espn_fill as E

FIX = Path(__file__).parent / "fixtures" / "espn_summary_401910068.json"


def _data():
    return json.loads(FIX.read_text())


def test_team_rows_match_mirror():
    t = pd.DataFrame(E.team_rows(_data())).set_index("team_home_away")
    assert t.loc["home", "team_id"] == 5 and t.loc["away", "team_id"] == 11
    assert t.loc["home", "team_score"] == 107 and t.loc["away", "team_score"] == 124
    assert t.loc["home", "opponent_team_id"] == 11
    for c in ["field_goals_attempted", "offensive_rebounds", "total_turnovers", "free_throws_attempted"]:
        assert t[c].notna().all()


def test_player_rows_match_mirror():
    p = pd.DataFrame(E.player_rows(_data()))
    assert len(p) == 23
    siakam = p[p.athlete_display_name == "Pascal Siakam"].iloc[0]
    assert (siakam.minutes, siakam.points, siakam.rebounds, siakam.starter) == (33, 38, 2, True)
    dnp = p[p.did_not_play]
    assert len(dnp) and dnp.minutes.isna().all()
    assert str(p.game_date_time.dt.tz) == "America/New_York"


class _Client:
    def __init__(self, *a, **k):
        self.calls = 0

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def get(self, url, params=None):
        self.calls += 1
        class R:
            status_code = 200
            def json(_self):
                return _data()
        return R()


def test_recent_games_fills_only_missing(tmp_path, monkeypatch):
    monkeypatch.setenv("SBM_MODEL_CACHE", str(tmp_path))
    monkeypatch.setattr(E.httpx, "Client", _Client)
    E._memo.clear()
    sch = pd.DataFrame({"game_id": [401910068, 1], "season": [2027, 2027],
                        "tip_utc": pd.to_datetime(["2026-12-02 00:00", "2026-12-01 00:00"], utc=True)})
    now = pd.Timestamp("2026-12-03 12:00", tz="UTC")
    t, p = E.recent_games(2027, {1}, sch, now=now)
    assert len(t) == 2 and len(p) == 23
    assert (tmp_path / "nba" / "espn_fill" / "401910068.json").exists()  # final -> cached
    E._memo.clear()
    t, p = E.recent_games(2027, {1, 401910068}, sch, now=now)
    assert t.empty and p.empty


def test_append_fill_never_duplicates_mirror_rows():
    mirror = pd.DataFrame({"game_id": [7, 7], "team_id": [1, 2], "x": [1, 2]})
    fill = pd.DataFrame({"game_id": [7, 8], "team_id": [1, 3], "x": [9, 9], "extra": [0, 0]})
    out = D._append_fill(mirror, fill, ["game_id", "team_id"])
    assert list(out.game_id) == [7, 7, 8] and "extra" not in out


def test_disabled_by_env(monkeypatch):
    monkeypatch.setenv("SBM_ESPN_FILL", "0")
    t, p = E.recent_games(2027, set(), pd.DataFrame({"game_id": [1], "season": [2027],
                                                       "tip_utc": [pd.Timestamp("2026-12-01", tz="UTC")]}))
    assert t.empty and p.empty
