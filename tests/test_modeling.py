from datetime import date, datetime, timedelta, timezone

import pytest

np = pytest.importorskip("numpy")
pd = pytest.importorskip("pandas")
pytest.importorskip("sklearn")

from sbm.modeling import backtest as B
from sbm.modeling import metrics as M
from sbm.modeling.odds import (american_to_prob, devig_american, kalshi_ev_per_contract,
                               kalshi_fee)
from sbm.modeling.ratings import DecayedRidge, Elo
from sbm.modeling.nba import data as D
from sbm.modeling.nba import features as Fm


def test_american_odds_and_devig():
    assert american_to_prob(-110) == pytest.approx(0.5238, abs=1e-4)
    assert american_to_prob(+150) == pytest.approx(0.4)
    ph, pa, vig = devig_american(-110, -110)
    assert ph == pytest.approx(0.5) and pa == pytest.approx(0.5)
    assert vig == pytest.approx(0.0476, abs=1e-4)
    ph, pa, _ = devig_american(-200, +170)
    assert ph + pa == pytest.approx(1.0) and ph > 0.6


def test_kalshi_fee_matches_published_formula():
    # 100 contracts at 50c: 0.07 * 100 * 0.25 = $1.75
    assert kalshi_fee(0.50, 100) == pytest.approx(1.75)
    # rounds up to the next cent
    assert kalshi_fee(0.50, 1) == pytest.approx(0.02)
    assert kalshi_fee(0.50, 100, maker=True) == pytest.approx(0.44)  # 0.4375 -> 0.44
    assert kalshi_fee(0.50, 100, maker=True, fee_series=False) == 0.0
    # Fair price buys lose exactly the fee
    assert kalshi_ev_per_contract(0.5, 0.5) == pytest.approx(-0.0175)


def test_elo_zero_sum_and_home_edge():
    e = Elo()
    diff, p = e.pregame(1, 2)
    assert diff == pytest.approx(100.0) and p > 0.6
    e.update(1, 2, margin=10)
    assert e.get(1) + e.get(2) == pytest.approx(2 * e.mean)
    assert e.get(1) > e.mean


def test_ridge_recovers_known_strengths():
    rng = np.random.default_rng(0)
    true = np.zeros(31)
    true[1:] = rng.normal(0, 5, 30)
    rr = DecayedRidge(tau=1e9, l2=0.1, window_days=10_000)
    for day in range(300):
        h, a = rng.choice(np.arange(1, 31), 2, replace=False)
        margin = 3 + true[h] - true[a] + rng.normal(0, 2)
        hp = 110 + margin / 2
        rr.add_game(day, 2020, int(h), int(a), hp, hp - margin, 100.0)
    rr.fit(301, 2020)
    est = np.array([rr.pregame(t, 1)["net_home"] for t in range(1, 31)])
    assert np.corrcoef(est, true[1:])[0, 1] > 0.95


def _toy_games(n_days=60, seed=1):
    rng = np.random.default_rng(seed)
    rows = []
    start = datetime(2020, 11, 1, 0, tzinfo=timezone.utc)
    gid = 1
    for d in range(n_days):
        teams = rng.permutation(np.arange(1, 31))
        for i in range(0, 10, 2):
            h, a = int(teams[i]), int(teams[i + 1])
            hs, as_ = int(rng.integers(90, 130)), int(rng.integers(90, 130))
            if hs == as_:
                hs += 1
            tip = start + timedelta(days=d)
            rows.append(dict(game_id=gid, season=2021, season_type=2, home_id=h, away_id=a,
                             home_score=hs, away_score=as_, h_poss=100.0, a_poss=100.0,
                             tip_utc=pd.Timestamp(tip), date=tip.date(), neutral_site=False,
                             home_win=int(hs > as_), margin=hs - as_))
            gid += 1
    return pd.DataFrame(rows)


def test_features_do_not_see_own_or_future_results():
    g = _toy_games()
    f1 = Fm.build_features(g)
    g2 = g.copy()
    cutoff = g2.date.iloc[len(g2) // 2]
    later = g2.date >= cutoff
    g2.loc[later, "home_score"] = 200  # rewrite every result from the cutoff on
    g2.loc[later, "home_win"] = 1
    f2 = Fm.build_features(g2)
    cols = ["elo_diff", "rr_pred_margin", "rest_diff"]
    on_or_before = f1.date <= cutoff
    pd.testing.assert_frame_equal(f1.loc[on_or_before, cols].reset_index(drop=True),
                                  f2.loc[on_or_before, cols].reset_index(drop=True))
    assert not np.allclose(f1.loc[~on_or_before, "elo_diff"], f2.loc[~on_or_before, "elo_diff"])


def test_walk_forward_only_trains_on_the_past():
    seen_max = []

    class Spy:
        def fit(self, X, y, **kw):
            seen_max.append(X[:, 1].max())
            return self

        def predict_proba(self, X):
            return np.column_stack([np.full(len(X), 0.5), np.full(len(X), 0.5)])

    n = 3000
    tip = pd.date_range("2018-10-01", periods=n, freq="8h", tz="UTC")
    df = pd.DataFrame({"tip_utc": tip, "season": tip.year + (tip.month >= 8),
                       "x": np.zeros(n), "t": tip.astype("int64") // 10**9,
                       "home_win": np.arange(n) % 2})
    B.walk_forward(df, Spy, ["x", "t"], test_seasons=[2021])
    first_test = df[df.season == 2021].tip_utc.min()
    assert seen_max and seen_max[0] < first_test.timestamp()


def test_parse_kalshi_event():
    d, away, home = D.parse_kalshi_game_event("KXNBAGAME-26JUN13NYKSAS")
    assert d == date(2026, 6, 13)
    assert away == D.KALSHI_CODE_TO_ESPN_ID["NYK"] and home == D.KALSHI_CODE_TO_ESPN_ID["SAS"]
    assert D.parse_kalshi_game_event("KXNBAGAME-25OCT17GUALIO") is None


def test_metrics():
    y = np.array([1, 0, 1, 0])
    assert M.log_loss(y, np.full(4, 0.5)) == pytest.approx(np.log(2))
    assert M.brier(y, y) == 0.0


def test_kalshi_bets_account_for_fees():
    df = pd.DataFrame({"game_id": [1], "season": [2026], "home_win": [1], "p": [0.55],
                       "buy_h": [0.54], "buy_a": [0.47]})
    # 1c edge is eaten by the ~1.75c taker fee -> no bet
    assert B.kalshi_bets(df, "p", "buy_h", "buy_a", rule=B.BetRule(min_edge=0.0)).empty
    df["p"] = 0.60
    bets = B.kalshi_bets(df, "p", "buy_h", "buy_a", rule=B.BetRule(min_edge=0.0))
    assert len(bets) == 1 and bets.side.iloc[0] == "home"
    assert bets.profit.iloc[0] == pytest.approx((1 - 0.54 - bets.fee.iloc[0]) / (0.54 + bets.fee.iloc[0]))


def _walk_games(n_days=40):
    rng = np.random.default_rng(3)
    games, box = [], []
    for day in range(n_days):
        teams = rng.permutation(np.arange(1, 9))
        for k in range(2):
            h, a = int(teams[2 * k]), int(teams[2 * k + 1])
            gid = day * 10 + k
            tip = pd.Timestamp("2026-11-01", tz="UTC") + pd.Timedelta(days=day)
            games.append({"game_id": gid, "season": 2027, "season_type": 2, "home_id": h, "away_id": a,
                          "tip_utc": tip, "date": tip.date(), "neutral_site": False,
                          "home_score": float(rng.integers(95, 130)), "away_score": float(rng.integers(95, 130)),
                          "h_poss": 99.0, "a_poss": 99.0})
            for t in (h, a):
                for p in range(8):
                    row = {c: float(rng.integers(0, 9)) for c in Fm._BOX_COLS}
                    row.update(game_id=gid, team_id=t, athlete_id=t * 100 + p, did_not_play=p == day % 8,
                               minutes=float(rng.integers(5, 38)))
                    box.append(row)
    g = pd.DataFrame(games)
    up = g[g.date == g.date.max()]
    return g[g.date < g.date.max()].reset_index(drop=True), pd.DataFrame(box), up


def test_saved_walk_gives_the_same_features(tmp_path, monkeypatch):
    g, box, up = _walk_games()
    box_done = box[box.game_id.isin(g.game_id)]
    wf = tmp_path / "walk.pkl"
    sits = {(int(up.game_id.iloc[0]), int(up.home_id.iloc[0])): {int(up.home_id.iloc[0]) * 100 + 1}}

    def same(games, pb):
        full = Fm.build_features(games, pb, up, expected_sits=sits)
        pd.testing.assert_frame_equal(Fm.build_features(games, pb, up, expected_sits=sits, walk_file=wf),
                                      full, rtol=0, atol=1e-9)

    early = g[g.date < g.date.iloc[40]]
    same(early, box_done)  # no file yet
    first = wf.read_bytes()
    same(g, box_done)  # continues from the older file and moves it forward
    assert wf.read_bytes() != first
    days = []
    real = DecayedRidge.fit
    monkeypatch.setattr(DecayedRidge, "fit", lambda self, d, s: days.append(d) or real(self, d, s))
    Fm.build_features(g, box_done, up, walk_file=wf)
    assert len(days) <= Fm.RESUME_DAYS + 2  # only the last week is walked again
    # A corrected old score or box score, or a damaged file, starts over.
    g2 = g.copy()
    g2.loc[5, "home_score"] += 7
    same(g2, box_done)
    b2 = box_done.copy()
    b2.loc[b2.index[20], "points"] += 9
    same(g2, b2)
    wf.write_bytes(b"junk")
    same(g, box_done)


def test_saved_walk_never_passes_a_game_without_a_result(tmp_path):
    g, box, up = _walk_games()
    wf = tmp_path / "walk.pkl"
    late = g[g.game_id == 200]  # an old game whose result never arrived
    done = g[g.game_id != 200]
    both = pd.concat([late, up])
    want = Fm.build_features(done, box, both)
    for _ in range(2):
        pd.testing.assert_frame_equal(Fm.build_features(done, box, both, walk_file=wf), want, rtol=0, atol=1e-9)
