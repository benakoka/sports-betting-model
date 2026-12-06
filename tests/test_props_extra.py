import numpy as np
import pandas as pd

from sbm.modeling.nba import props as P
from sbm.modeling.nba import props_extra as X


def _box(n_games=30, seed=0):
    """Two teams (ESPN ids 1 ATL, 2 BOS) playing each other repeatedly, 9
    players each; player 105 sits every third game."""
    rng = np.random.default_rng(seed)
    rows = []
    t0 = pd.Timestamp("2026-10-20 23:30", tz="UTC")
    for g in range(n_games):
        tip = t0 + pd.Timedelta(days=2 * g + (g % 3 == 0))
        home, away = (1, 2) if g % 2 == 0 else (2, 1)
        for team, opp in ((home, away), (away, home)):
            for k in range(9):
                aid = team * 100 + k
                sits = aid == 105 and g % 3 == 0
                mins = 0.0 if sits else float(36 - 3 * k + rng.normal(0, 2))
                fga = 0.0 if sits else float(rng.poisson(mins / 3))
                fgm = float(rng.binomial(int(fga), 0.47))
                fg3a = float(rng.binomial(int(fga), 0.4))
                rows.append({
                    "game_id": 1000 + g, "season": 2027, "season_type": 2, "tip_utc": tip,
                    "athlete_id": aid, "athlete_display_name": f"P{aid}", "athlete_jersey": str(k),
                    "athlete_position_abbreviation": "G", "team_id": team, "opponent_team_id": opp,
                    "home_away": "home" if team == home else "away", "is_home": int(team == home),
                    "minutes": mins, "points": 2 * fgm, "rebounds": float(rng.poisson(mins / 6)),
                    "assists": float(rng.poisson(mins / 9)), "threes": float(rng.binomial(int(fg3a), .35)),
                    "steals": 1.0, "blocks": 0.0, "fga": fga, "fta": 2.0, "tov": 1.0, "fgm": fgm,
                    "fg3a": fg3a, "ftm": 1.0, "oreb": 1.0, "dreb": 3.0, "pf": float(rng.poisson(2)),
                    "starter": k < 5, "played": mins > 0, "team_score": 110, "opponent_team_score": 100 + g,
                })
    return pd.DataFrame(rows)


def _feat(b):
    f = P.add_matchup_features(P.build_features(b))
    return X.add_extra_features(f, X.GROUPS, officials=pd.DataFrame(
        {"game_id": b.game_id.unique(), "ref": "Ref A", "order": 1}))


def test_extra_features_never_see_the_game_they_predict():
    b = _box()
    f1 = _feat(b)
    last = b.game_id.max()
    b2 = b.copy()
    sel = b2.game_id == last
    for c in ("points", "rebounds", "assists", "fga", "fgm", "fg3a", "pf", "minutes"):
        b2.loc[sel & b2.played, c] = b2.loc[sel & b2.played, c] * 3 + 7
    b2.loc[sel, "team_score"] = 200
    f2 = _feat(b2)
    cols = [c for c in f1.columns if c.startswith(("wowy_", "coach_", "team_start", "pf_rate", "foul5",
                                                   "reb_share", "ast_share", "p3_", "exp3", "ref_",
                                                   "opp_drtg", "b2b", "travel", "tz_", "min_sd"))]
    a = f1[f1.game_id == last].set_index("athlete_id")[cols].sort_index()
    c = f2[f2.game_id == last].set_index("athlete_id")[cols].sort_index()
    pd.testing.assert_frame_equal(a, c)


def test_wowy_picks_up_a_teammate_specific_shift():
    b = _box(60)
    # player 106 scores 10 extra points whenever 105 sits
    sel = (b.athlete_id == 106) & b.game_id.isin(b[(b.athlete_id == 105) & ~b.played].game_id)
    b.loc[sel, "points"] += 10
    f = _feat(b)
    late = f[(f.athlete_id == 106) & (f.game_id == f.game_id.max() - 2)]  # a game 105 sat (g % 3 == 0)
    assert late.wowy_points.iloc[0] > 0.1
    other = f[(f.athlete_id == 104) & (f.game_id == f.game_id.max() - 2)]
    assert abs(other.wowy_points.iloc[0]) < late.wowy_points.iloc[0]


def test_travel_and_back_to_back():
    f = _feat(_box())
    r = f[f.game_id == 1002].drop_duplicates("team_id").set_index("team_id")
    # game 1002 is two days after 1001 (no b2b); ATL<->BOS is ~950 miles
    assert r.b2b.max() == 0
    assert 800 < r.travel_mi.max() < 1100
    assert set(r.tz_shift) == {0.0}
