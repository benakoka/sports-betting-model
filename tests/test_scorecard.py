import json
import math
from datetime import datetime, timezone

import pytest

from sbm.modeling import scorecard as SC
from tests.test_paper import AWAY, EV, HOME, T0, TIP, _db, _snap


def test_scorecard_scores_model_and_market_at_tip(tmp_path):
    con = _db(tmp_path)  # model says DAL 45%; book DAL 30/32 -> mid 31%
    # a later prediction made inside the last 5 minutes must be ignored
    con.execute("INSERT INTO model_predictions (sport, model, model_version, game_id, tip_ms, home_team,"
                " away_team, p_home, kalshi_event, kalshi_home_ticker, kalshi_away_ticker, created_ms)"
                " VALUES ('nba','m','t','1',?,'DAL','SAS',0.99,?,?,?,?)", (TIP, EV, HOME, AWAY, TIP - 60_000))
    # the book moves after tip: must not be used
    _snap(con, HOME, TIP + 60_000, [[0.90, 5]], [[0.05, 5]])
    con.execute("INSERT INTO lifecycle (venue, ticker, ts_ms, event_type, raw_json) VALUES "
                "('kalshi',?,?,'determined',?)", (HOME, TIP + 3 * 3600_000, json.dumps({"result": "yes"})))
    con.commit()
    now = datetime.fromtimestamp((TIP + 6 * 3600_000) / 1000, timezone.utc)
    rows = SC.run(con, days=2, now=now)
    assert len(rows) == 1
    r = rows[0]
    assert r["kind"] == "game" and r["n"] == 1 and r["day"] == "2026-12-04"
    assert r["ll_model"] == pytest.approx(-math.log(0.45))
    assert r["ll_market"] == pytest.approx(-math.log(0.31))
    assert r["ll_market"] > r["ll_blend"] > r["ll_model"]
    # idempotent upsert
    SC.run(con, days=2, now=now)
    assert con.execute("SELECT COUNT(*) FROM model_scorecard").fetchone()[0] == 1
    roll = SC.rolling(con, days=10000)
    assert roll[0]["kind"] == "game" and roll[0]["n"] == 1


def test_unsettled_markets_are_skipped(tmp_path):
    con = _db(tmp_path)
    now = datetime.fromtimestamp((T0 + 10 * 3600_000) / 1000, timezone.utc)
    assert SC.run(con, days=2, now=now) == []


def test_gap_scorecard_records_claimed_vs_realized(tmp_path):
    con = _db(tmp_path)  # model 45% DAL vs mid 31%: 14c gap, model likes DAL
    con.execute("INSERT INTO lifecycle (venue, ticker, ts_ms, event_type, raw_json) VALUES "
                "('kalshi',?,?,'determined',?)", (HOME, TIP + 3 * 3600_000, json.dumps({"result": "yes"})))
    con.commit()
    now = datetime.fromtimestamp((TIP + 6 * 3600_000) / 1000, timezone.utc)
    SC.run(con, days=2, now=now)
    r = con.execute("SELECT family, bucket, n, claimed, realized FROM model_gap_scorecard").fetchall()
    assert len(r) == 1
    fam, bucket, n, claimed, realized = r[0]
    assert (fam, bucket, n) == ("game", "10-15", 1)
    assert claimed == pytest.approx(0.14) and realized == pytest.approx(1 - 0.31)
    SC.run(con, days=2, now=now)  # idempotent
    assert con.execute("SELECT COUNT(*) FROM model_gap_scorecard").fetchone()[0] == 1
    assert SC.gap_bucket(0.2) == "20+" and SC.gap_bucket(-0.031) == "3-6" and SC.gap_bucket(0.0) == "0-3"


def test_input_attribution_scored_per_group():
    rows = [SC.Scored("prop_points", "2026-12-05", 0.7, 0.6, 1, {"wowy": 0.6, "travel": 0.72}),
            SC.Scored("prop_points", "2026-12-05", 0.3, 0.4, 0, {"wowy": 0.4, "travel": 0.28}),
            SC.Scored("prop_points", "2026-12-05", 0.5, 0.5, 1, None)]
    out = {r["grp"]: r for r in SC.summarize_inputs(rows)}
    assert out["wowy"]["n"] == 2
    assert out["wowy"]["ll_without"] > out["wowy"]["ll_with"]      # wowy helped
    assert out["travel"]["ll_without"] < out["travel"]["ll_with"]  # travel hurt
