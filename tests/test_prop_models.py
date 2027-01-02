"""The live prop run reuses saved models and computes features only for tonight's players."""

import numpy as np
import pandas as pd
import pytest

from sbm.modeling.nba import prop_pipeline as PP
from sbm.modeling.nba import props as P

NIGHT = pd.Timestamp("2027-01-02 18:00", tz="America/Los_Angeles")


def _box(n_games=40, seed=1):
    """Four teams of nine players; players sit at random."""
    rng = np.random.default_rng(seed)
    rows = []
    for g in range(n_games):
        teams = [(1, 2), (3, 4), (1, 3), (2, 4)][g % 4]
        tip = pd.Timestamp("2026-10-20", tz="UTC") + pd.Timedelta(days=g)
        for team, opp in (teams, teams[::-1]):
            for i in range(9):
                played = rng.random() > 0.15
                row = {"game_id": g, "season": 2027, "season_type": 2, "tip_utc": tip, "game_date_time": tip,
                       "athlete_id": team * 100 + i, "athlete_display_name": f"P{team}{i}", "athlete_jersey": str(i),
                       "athlete_position_abbreviation": "GFC"[i % 3], "team_id": team, "opponent_team_id": opp,
                       "home_away": "home" if team == teams[0] else "away", "is_home": int(team == teams[0]),
                       "starter": i < 5, "played": played, "minutes": float(rng.integers(12, 38)) if played else 0.0,
                       "team_score": 110, "opponent_team_score": 104, "reason": None}
                for s in P.BASE_STATS:
                    row[s] = float(rng.integers(0, 12)) if played else 0.0
                rows.append(row)
    return pd.DataFrame(rows)


def test_features_for_tonights_players_only_are_identical():
    box = _box()
    games = pd.DataFrame([{"game_id": 999, "season": 2027, "home_id": 1, "away_id": 2,
                           "tip_utc": pd.Timestamp("2026-12-15", tz="UTC")}])
    up = PP.upcoming_player_rows(box, games)
    box["upcoming"] = False
    allrows = pd.concat([box, up], ignore_index=True)
    allrows["played"] = allrows.played.astype(bool)
    for c in ["minutes"] + P.BASE_STATS:
        allrows[c] = allrows[c].fillna(0.0)
    out = []
    for only in (None, set(up.athlete_id)):
        f = PP._live_features(allrows, PP.LIVE_EXTRA, only)
        out.append(f[f.upcoming.astype(bool)].sort_values("athlete_id").reset_index(drop=True))
    assert len(out[0]) == 18
    pd.testing.assert_frame_equal(out[0], out[1], check_exact=False, rtol=1e-9)


@pytest.fixture()
def saved(tmp_path, monkeypatch):
    monkeypatch.setenv("SBM_MODEL_CACHE", str(tmp_path))
    fits = []

    class Fake:
        def __init__(self, *a, **k):
            pass

        def fit(self, hist):
            fits.append(1)
            return None

    monkeypatch.setattr(P, "PropModel", Fake)
    PP.fit_models(None, ["points"], ("wowy",), ("cfg",), ("old",), NIGHT, True)
    assert len(fits) == 2  # the model and the one without "wowy"


def test_saved_models_are_reused_until_the_overnight_refit(saved):
    def ok(config=("cfg",), sig=("old",), hours=0.0):
        return PP.load_models(config, sig, NIGHT + pd.Timedelta(hours=hours)) is not None

    assert ok()
    assert ok(sig=("new",), hours=3)           # a game just finished: wait for the night
    assert not ok(sig=("new",), hours=8)       # 2 AM Pacific with new results: refit
    assert ok(hours=8)                         # nothing new: no refit
    assert not ok(sig=("new",), hours=49)      # never more than two days behind
    assert not ok(config=("other version",))


def test_unreadable_saved_models_mean_a_refit(saved, tmp_path):
    (tmp_path / "nba" / PP.MODEL_FILE).write_bytes(b"broken")
    assert PP.load_models(("cfg",), ("old",), NIGHT) is None
