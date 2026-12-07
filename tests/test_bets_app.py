"""Bets tab: the settled-bet stat line and the last-5-games bars on waiting orders."""

import json

import pytest

from sbm.dashboard import data as dash_data
from sbm.dashboard import history, paper as dash_paper
from sbm.dashboard.server import App
from sbm.live import store as live_store
from sbm.paper.engine import EngineConfig, PaperEngine
from sbm.paper.market import DbMarketData

from test_paper import AWAY, HOME, T0, _db, _snap
from test_lifecycle import KEY, MECH_RULES, _live


def _resting(tmp_path, **cfg):
    """DAL YES quoted 30/37: too wide to take, so the bot bids 31c and waits."""
    con = _db(tmp_path)
    con.executescript(live_store.SCHEMA)
    _snap(con, HOME, T0 - 30_000, [[0.30, 500]], [[0.63, 500]])
    _snap(con, AWAY, T0 - 30_000, [[0.63, 500]], [[0.30, 500]])
    eng = PaperEngine(con, DbMarketData(con), EngineConfig(strategies=("game_model",), rules=MECH_RULES, **cfg))
    eng.step(T0)
    o = con.execute("SELECT * FROM paper_orders").fetchone()
    assert o["status"] == "resting" and o["order_type"] == "maker" and o["price"] == pytest.approx(0.31)
    return con, eng, o


def test_app_shows_last_games_and_cost_now_for_waiting_orders(tmp_path, monkeypatch):
    con, eng, o = _resting(tmp_path)
    # Two finished DAL games in the live feed.
    for d, opp, us, them in (("26NOV30", "LAL", 110, 100), ("26DEC02", "BOS", 95, 99)):
        k = f"{d}DAL{opp}"
        con.execute("INSERT INTO live_games (sport, game_key, event_ticker, away, home, start_ms, status, away_score,"
                    " home_score, updated_ms) VALUES ('nba',?,?,'DAL',?,0,'closed',?,?,0)",
                    (k, f"KXNBAGAME-{k}", opp, us, them))
    con.commit()
    monkeypatch.setattr(dash_data, "now_ms", lambda: T0 + 5_000)
    v = json.loads(json.dumps(App(tmp_path / "db.sqlite3", sample_growth=False).route("/api/app", {}), default=str))
    w = v["paper"]["orders"][0]
    assert [g["value"] for g in w["hist"]["games"]] == [10.0, -4.0] and w["hist"]["kind"] == "game"
    assert w["ask_now"] == pytest.approx(0.37) and w["cost_now"] > 0.37 * w["left"]



def test_settled_prop_says_how_many_the_player_had(tmp_path):
    con = _db(tmp_path)
    con.executescript(live_store.SCHEMA)
    t = "KXNBAREB-26DEC04SASDAL-SASP1-8"
    con.execute("INSERT INTO live_prop_lines (ticker, game_key, event_ticker, series, stat, player_id, player_name,"
                " line, updated_ms) VALUES (?,?,?,?,?,?,?,?,0)",
                (t, KEY, "KXNBAREB-26DEC04SASDAL", "KXNBAREB", "rebounds", "p1", "Player One", 8))
    con.execute("INSERT INTO live_player_stats (source, game_key, player_id, player_name, team, rebounds, minutes,"
                " updated_ms) VALUES ('kalshi',?,?,?,?,?,?,0)", (KEY, "p1", "Player One", "SAS", 7, 30))
    p = {"ticker": t, "market_kind": "prop_rebounds", "side": "yes", "title": "Player One 8+ rebounds",
         "player_id": "p1", "player_name": "Player One", "game_key": KEY, "game_day": "2026-12-04"}
    assert dash_paper.outcome(con, p)["text"] == "Had 7 reb · needed 8+"
    assert dash_paper.outcome(con, {**p, "side": "no"})["text"] == "Had 7 reb · needed under 8"
    # Last-5 bars come from the live feed's box scores once the game is final.
    _live(con, "closed", T0, away=100, home=110, final_ms=T0)
    assert history.player_games(con, "Player One", "p1", "rebounds") == [{"date": "2026-12-04", "opp": "DAL",
                                                                          "value": 7.0}]
    assert history.player_games(con, "Player One", "p1", "rebounds", before="2026-12-04") == []



def test_settled_game_bet_shows_final_score(tmp_path):
    con = _db(tmp_path)
    p = {"ticker": HOME, "market_kind": "game", "side": "yes", "game_key": KEY,
         "team": {"code": "DAL", "name": "Mavericks"}, "score": {"away": 101, "home": 110}}
    assert dash_paper.outcome(con, p)["text"] == "Final 110–101 · Mavericks won by 9"
