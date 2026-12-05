import pandas as pd

from sbm.modeling.nba import availability as AV
from sbm.modeling.nba import injury_backtest as IB

TIP = pd.Timestamp("2026-01-10 00:30", tz="UTC")  # 7:30 PM ET Jan 9


def _feat():
    rows = []
    # team 24 (SAS) vs 6 (DAL), game 1. A: sat tonight, not on report. C: listed out but played.
    for aid, played, played_last in ((1, False, 1), (2, True, 1), (3, True, 1)):
        rows.append(dict(game_id=1, team_id=24, opponent_team_id=6, athlete_id=aid, tip_utc=TIP,
                         played=played, played_last=played_last, starter=played, rot_min=30.0,
                         min_ewm10=30.0, reason=None, rate_points_25=0.5, is_home=0,
                         tm_miss_points_tonight=0.0, opp_miss_points_tonight=0.0))
    rows.append(dict(game_id=1, team_id=6, opponent_team_id=24, athlete_id=9, tip_utc=TIP, played=True,
                     played_last=1, starter=True, rot_min=30.0, min_ewm10=30.0, reason=None,
                     rate_points_25=0.5, is_home=1, tm_miss_points_tonight=0.0, opp_miss_points_tonight=0.0))
    f = pd.DataFrame(rows)
    f["out_tonight"] = (~f.played).astype(float) * f.rot_min
    return f


def test_report_snapshot_uses_last_report_before_cutoff():
    hist = pd.DataFrame([
        dict(report_et="2026-01-09 17:00", game_date="2026-01-09", matchup="SAS@DAL", team="SAS",
             player="Player C", status="questionable"),
        dict(report_et="2026-01-09 18:00", game_date="2026-01-09", matchup="SAS@DAL", team="SAS",
             player="Player C", status="out"),
        dict(report_et="2026-01-09 19:00", game_date="2026-01-09", matchup="SAS@DAL", team="SAS",
             player="Player C", status="available"),
    ])
    games = pd.DataFrame([dict(game_id=1, home_id=6, away_id=24, tip_utc=TIP)])
    s = IB.report_snapshot(hist, games, 60)  # cutoff 6:30 PM ET
    assert s.status.tolist() == ["out"]


def test_report_features_use_report_not_hindsight():
    f = _feat()
    a = AV.TeamAvailability(report_in=True, sits={3}, statuses={3: "out"})
    rf = IB.report_features(f, {(1, 24): a}, {1})
    b = rf[rf.athlete_id == 2].iloc[0]
    # report: A (sat, unlisted) counted as playing; C (listed out) counted out
    assert b.team_out_tonight == 30.0
    assert rf[rf.athlete_id == 1].iloc[0].out_tonight == 0.0
    assert rf[rf.athlete_id == 3].iloc[0].out_tonight == 30.0
    # opponent sees SAS missing one of three equal producers
    assert abs(rf[rf.athlete_id == 9].iloc[0].opp_miss_points_tonight - 1 / 3) < 1e-9
    assert abs(b.tm_miss_points_tonight - 1 / 3) < 1e-9
    # starters fall back to last game's, if expected to play
    assert not rf[rf.athlete_id == 3].iloc[0].starter
