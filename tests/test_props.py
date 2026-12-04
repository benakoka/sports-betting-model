import numpy as np
import pandas as pd
from scipy import stats as sps

from sbm.modeling.nba import prop_markets as PM
from sbm.modeling.nba import prop_pipeline as PP
from sbm.modeling.nba.props import nb_sf


def test_title_parsing_both_formats():
    raw = pd.DataFrame({
        "ticker": ["KXNBAPTS-26NOV30WASCHA-WASADAVIS23-20", "KXNBAPTS-25DEC12BKNDAL-BKNMPORTER17-35"],
        "event_ticker": ["KXNBAPTS-26NOV30WASCHA", "KXNBAPTS-25DEC12BKNDAL"],
        "series_ticker": ["KXNBAPTS"] * 2,
        "title": ["Alex Davis: 20+ points", "Michael Porter Jr. records 35+ points"],
        "status": ["finalized"] * 2, "result": ["yes", "no"], "source": ["live", "historical"],
        "open_time": [pd.NaT] * 2, "close_time": [pd.NaT] * 2, "floor_strike": [19.5, 34.5],
        "volume_fp": ["10", "5"],
    })
    df = PM._tidy_markets(raw, "points")
    assert df.player_name.tolist() == ["Alex Davis", "Michael Porter Jr."]
    assert df.threshold.tolist() == [20, 35]
    assert df.team_code.tolist() == ["WAS", "BKN"]
    assert PM.norm_name("Nikola Jokić") == "nikola jokic"
    assert PM.norm_name("Michael Porter Jr.") == "michael porter"


def test_nb_sf_matches_poisson_and_is_monotone():
    mu = np.array([5.0, 5.0, 5.0])
    n = np.array([3, 5, 8])
    p = nb_sf(mu, n, 1.0, 1e-9)
    assert np.allclose(p, sps.poisson.sf(n - 1, mu), atol=1e-3)
    p2 = nb_sf(mu, n, 1.0, 0.2)  # overdispersed: fatter tails
    assert p2[2] > p[2]
    assert np.all(np.diff(p2) < 0)


def test_taker_bets_pays_fee_and_picks_side():
    df = pd.DataFrame({"p": [0.7, 0.2], "bid_t5": [0.48, 0.48], "ask_t5": [0.50, 0.50], "y": [1, 1],
                       "stat": ["points"] * 2, "ticker": ["A", "B"], "season": [2027] * 2,
                       "tip_utc": [pd.Timestamp("2026-12-01", tz="UTC")] * 2})
    b = PP.taker_bets(df, "p", "t5", min_edge=0.0)
    assert list(b.side) == ["yes", "no"]
    a = b.iloc[0]
    assert a.price == 0.5 and 0.017 < a.fee < 0.018
    assert abs(a.profit - (1 - 0.5 - a.fee) / (0.5 + a.fee)) < 1e-9
    assert b.iloc[1].won == 0
