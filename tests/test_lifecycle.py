"""End to end: one game from pregame to final through the real paper engine
and the real phone-app payload (/api/app), the way the server runs them."""

import json

import pytest

from sbm.dashboard import data as dash_data
from sbm.dashboard.server import App
from sbm.live import store as live_store
from sbm.paper.engine import EngineConfig, PaperEngine
from sbm.paper.market import DbMarketData

from test_paper import AWAY, EV, HOME, T0, TIP, _db, _snap
from sbm.paper.sizing import SizingRules

# These tests exercise order/fill/settle mechanics on a game market, so the
# game model gets the same trust as props here (live default is 0.1).
MECH_RULES = SizingRules(shrink_game=0.5)

KEY = EV.split("-", 1)[1]  # 26DEC04SASDAL


def _live(con, status, ts, away=0, home=0, period=None, clock=None, final_ms=None):
    con.execute("INSERT OR REPLACE INTO live_games (sport, game_key, event_ticker, away, home, start_ms, status,"
                " period, clock, away_score, home_score, final_ms, updated_ms)"
                " VALUES ('nba',?,?,'SAS','DAL',?,?,?,?,?,?,?,?)",
                (KEY, EV, TIP, status, period, clock, away, home, final_ms, ts))


def _app(tmp_path, monkeypatch, now):
    monkeypatch.setattr(dash_data, "now_ms", lambda: now)
    app = App(tmp_path / "db.sqlite3", sample_growth=False)
    return json.loads(json.dumps(app.route("/api/app", {}), default=str))


def test_game_pregame_live_final(tmp_path, monkeypatch):
    con = _db(tmp_path)
    con.executescript(live_store.SCHEMA)
    eng = PaperEngine(con, DbMarketData(con), EngineConfig(strategies=("game_model",), rules=MECH_RULES))

    # Pregame: the model likes DAL at 45% vs a 32c ask, so it buys DAL YES.
    _live(con, "scheduled", T0)
    eng.step(T0)
    con.commit()
    v = _app(tmp_path, monkeypatch, T0 + 5_000)
    g = next(x for x in v["games"] if x["key"] == KEY)
    assert g["state"] == "pre" and g["home"]["team"]["code"] == "DAL"
    p = v["paper"]
    assert p["account"]["status"] == "running" and len(p["open"]) == 1
    bet = p["open"][0]
    assert bet["title"] == "Mavericks to win" and bet["game_state"] == "pre"
    assert bet["game_label"] and "Spurs" in bet["game_label"]
    cost = bet["cost"] + (bet["fees"] or 0)
    assert p["account"]["cash"] == pytest.approx(100 - cost, abs=0.01)
    assert p["account"]["equity"] <= 100  # bought at the ask, marked at the bid

    # Live: DAL up 10 in Q3, its price jumps to 60/62. No new bets after tip.
    t_live = TIP + 80 * 60_000
    _live(con, "inprogress", t_live, away=60, home=70, period=3, clock="5:10")
    _snap(con, HOME, t_live - 1000, [[0.60, 500]], [[0.38, 500]])
    _snap(con, AWAY, t_live - 1000, [[0.38, 500]], [[0.60, 500]])
    eng.step(t_live)
    con.commit()
    v = _app(tmp_path, monkeypatch, t_live + 5_000)
    g = next(x for x in v["games"] if x["key"] == KEY)
    assert g["state"] == "live" and g["score"] == {"away": 60, "home": 70}
    p = v["paper"]
    assert len(p["open"]) == 1 and p["open"][0]["game_state"] == "live"
    assert p["open"][0]["mark_price"] == pytest.approx(0.60)
    assert p["open"][0]["unrealized"] > 0 and p["account"]["pnl"] > 0
    assert con.execute("SELECT COUNT(*) FROM paper_positions").fetchone()[0] == 1
    assert not v["health"]["alerts"] or all("Paper bot" not in a["text"] for a in v["health"]["alerts"])

    # Final: DAL wins, Kalshi settles YES; the bet pays $1 a contract.
    t_end = TIP + 3 * 3600_000
    _live(con, "closed", t_end, away=101, home=110, period=4, clock="0:00", final_ms=t_end)
    con.execute("INSERT INTO lifecycle (venue, ticker, ts_ms, event_type, raw_json) VALUES"
                " ('kalshi',?,?,'determined',?)", (HOME, t_end + 60_000,
                                                   json.dumps({"result": "yes", "settlement_value": "1.0000"})))
    eng.step(t_end + 120_000)
    con.commit()
    v = _app(tmp_path, monkeypatch, t_end + 125_000)
    g = next(x for x in v["games"] if x["key"] == KEY)
    assert g["state"] == "final"
    p = v["paper"]
    assert p["open"] == [] and len(p["settled"]) == 1
    s = p["settled"][0]
    assert s["title"] == "Mavericks to win" and s["status"] == "settled" and s["pnl"] > 0
    assert p["stats"]["wins"] == 1 and p["stats"]["losses"] == 0 and p["stats"]["win_rate"] == 1
    # With nothing open, equity is just cash, and P&L is the settled profit.
    assert p["account"]["equity"] == pytest.approx(p["account"]["cash"], abs=0.01)
    assert p["account"]["pnl"] == pytest.approx(s["pnl"], abs=0.01)
    assert p["account"]["realized_pnl"] == pytest.approx(s["pnl"], abs=0.01)


def test_losing_bet_counts_as_lost(tmp_path, monkeypatch):
    con = _db(tmp_path)
    con.executescript(live_store.SCHEMA)
    eng = PaperEngine(con, DbMarketData(con), EngineConfig(strategies=("game_model",), rules=MECH_RULES))
    eng.step(T0)
    t_end = TIP + 3 * 3600_000
    _live(con, "closed", t_end, away=115, home=100, period=4, clock="0:00", final_ms=t_end)
    con.execute("INSERT INTO lifecycle (venue, ticker, ts_ms, event_type, raw_json) VALUES"
                " ('kalshi',?,?,'determined',?)", (HOME, t_end, json.dumps({"result": "no"})))
    eng.step(t_end + 60_000)
    con.commit()
    p = _app(tmp_path, monkeypatch, t_end + 65_000)["paper"]
    s = p["settled"][0]
    assert s["settle_value"] == 0 and s["payout"] == 0
    assert s["pnl"] == pytest.approx(-(s["avg_price"] * s["count"] + s["fees"]), abs=1e-6)
    assert (p["stats"]["wins"], p["stats"]["losses"]) == (0, 1)
    assert p["account"]["equity"] == pytest.approx(100 + s["pnl"], abs=0.01)


def test_settled_bets_group_by_game_day_not_settle_time():
    from sbm.dashboard.paper import game_day
    # A late tip on Dec 4 (PT) that settles after midnight still belongs to Dec 4.
    late_tip = 1796443200000  # 2026-12-04 7:00 PM PT
    assert game_day("26DEC04SASDAL", late_tip) == "2026-12-04"
    assert game_day("26DEC04SASDAL") == "2026-12-04"
    assert game_day(None) is None
