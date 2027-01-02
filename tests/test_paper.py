import json
import sqlite3

import pytest

from sbm.paper import fees as F
from sbm.paper import schema
from sbm.paper.engine import EngineConfig, PaperEngine
from sbm.paper.fills import maker_progress, taker_fill
from sbm.paper.market import Book, DbMarketData, Trade
from sbm.paper.sizing import kelly_fraction
from sbm.paper.sizing import SizingRules

# These tests exercise order/fill/settle mechanics on a game market, so the
# game model gets the same trust as props here (live default is 0.1).
MECH_RULES = SizingRules(shrink_game=0.5)

T0 = 1_796_400_000_000  # 2026-12-04 ~10:40 UTC
TIP = T0 + 2 * 3600_000
EV = "KXNBAGAME-26DEC04SASDAL"
HOME, AWAY = f"{EV}-DAL", f"{EV}-SAS"


def test_fees_match_kalshi_formula():
    # taker 0.07*C*P*(1-P), rounded up to $0.0001 per order
    assert F.order_fee([(0.50, 10)], maker=False, maker_fee_series=True) == pytest.approx(0.175)
    assert F.order_fee([(0.25, 6)], maker=True, maker_fee_series=True) == pytest.approx(0.0197)
    assert F.order_fee([(0.25, 6)], maker=True, maker_fee_series=False) == 0.0  # props: no maker fee
    assert F.order_fee([(0.10, 1)], maker=False, maker_fee_series=False) == pytest.approx(0.0063)
    assert F.has_maker_fee("KXNBAGAME-26DEC04SASDAL-DAL") and not F.has_maker_fee("KXNBAPTS-X-Y-10")


def test_taker_walks_offers_up_to_limit():
    b = Book("T", T0, yes_bids=[(0.40, 100)], no_bids=[(0.55, 3), (0.54, 5), (0.50, 100)])
    # YES offers: 0.45 x3, 0.46 x5, 0.50 x100
    f = taker_fill(b, "yes", 10, limit=0.46)
    assert f.levels == [(0.45, 3), (0.46, 5)] and f.count == 8
    assert taker_fill(b, "yes", 10, limit=0.44).count == 0
    f = taker_fill(b, "no", 4, limit=0.60)  # NO offers = 1 - YES bids
    assert f.levels == [(0.60, 4)]


def test_maker_fills_only_after_queue_ahead_trades():
    trades = [Trade(T0 + 1, 0.40, 30, "no"), Trade(T0 + 2, 0.40, 15, "no"), Trade(T0 + 3, 0.41, 50, "yes")]
    n, q, _ = maker_progress("yes", 0.40, 40, 10, trades)
    assert n == 5 and q == 0  # 45 traded at our price, 40 were ahead of us
    n, _, _ = maker_progress("yes", 0.40, 40, 10, [Trade(T0 + 1, 0.39, 1, "no")])
    assert n == 10  # traded through our price: whole level gone
    n, _, _ = maker_progress("no", 0.60, 0, 5, [Trade(T0 + 1, 0.40, 3, "yes")])
    assert n == 3  # YES buyer at 40c is a NO seller at 60c


def test_kelly():
    assert kelly_fraction(0.5, 0.5) == 0
    assert kelly_fraction(0.6, 0.5) == pytest.approx(0.2)


def _db(tmp_path):
    con = schema.connect(str(tmp_path / "db.sqlite3"))
    from sbm.modeling import store
    store.connect(str(tmp_path / "db.sqlite3")).close()
    now = T0 - 60_000
    for t, title in ((HOME, "Dallas wins"), (AWAY, "San Antonio wins")):
        con.execute("INSERT INTO markets VALUES ('kalshi',?,'nba','KXNBAGAME',?,'game',?,NULL,NULL,NULL,"
                    "'active','',NULL,NULL,NULL,NULL,'{}',?,?)", (t, EV, title, now, now))
    # DAL YES: bid 30 / ask 32. SAS mirrors it.
    _snap(con, HOME, now, [[0.30, 500]], [[0.68, 500]])
    _snap(con, AWAY, now, [[0.68, 500]], [[0.30, 500]])
    con.execute("INSERT INTO model_predictions (sport, model, model_version, game_id, tip_ms, home_team,"
                " away_team, p_home, kalshi_event, kalshi_home_ticker, kalshi_away_ticker, created_ms)"
                " VALUES ('nba','m','t','1',?,'DAL','SAS',?,?,?,?,?)", (TIP, 0.45, EV, HOME, AWAY, now))
    return con


def _snap(con, t, ts, yes, no):
    con.execute("INSERT INTO book_snapshots (venue, ticker, ts_ms, source, best_yes_bid, best_yes_ask,"
                " yes_bids_json, no_bids_json) VALUES ('kalshi',?,?,'rest',?,?,?,?)",
                (t, ts, yes[0][0], round(1 - no[0][0], 2), json.dumps(yes), json.dumps(no)))


def test_engine_buys_settles_and_pays(tmp_path):
    con = _db(tmp_path)
    eng = PaperEngine(con, DbMarketData(con), EngineConfig(strategies=("game_model",), rules=MECH_RULES))
    eng.step(T0)
    pos = con.execute("SELECT * FROM paper_positions").fetchall()
    assert len(pos) == 1  # one bet per game, never both sides
    p = pos[0]
    assert p["ticker"] == HOME and p["side"] == "yes" and p["avg_price"] == pytest.approx(0.32)
    acct = con.execute("SELECT * FROM paper_accounts").fetchone()
    assert acct["cash"] == pytest.approx(100 - p["cost"] - p["fees"])
    assert p["cost"] + p["fees"] <= 5.0 + 1e-9  # max 5% of bankroll per bet
    # Settles YES: pays $1 a contract, no fee at settlement.
    con.execute("INSERT INTO lifecycle (venue, ticker, ts_ms, event_type, raw_json) VALUES"
                " ('kalshi',?,?,'determined',?)", (HOME, TIP + 3 * 3600_000,
                                                   json.dumps({"result": "yes", "settlement_value": "1.0000"})))
    eng.step(TIP + 3 * 3600_000 + 1000)
    p = con.execute("SELECT * FROM paper_positions").fetchone()
    assert p["status"] == "settled" and p["payout"] == p["count"]
    assert p["pnl"] == pytest.approx(p["count"] - p["cost"] - p["fees"])
    acct = con.execute("SELECT * FROM paper_accounts").fetchone()
    assert acct["cash"] == pytest.approx(100 + p["pnl"])


def test_no_bet_without_edge_and_activity_explains(tmp_path):
    con = _db(tmp_path)
    con.execute("UPDATE model_predictions SET p_home=0.31")
    eng = PaperEngine(con, DbMarketData(con), EngineConfig(strategies=("game_model",), rules=MECH_RULES))
    eng.step(T0)
    assert con.execute("SELECT COUNT(*) FROM paper_orders").fetchone()[0] == 0
    assert "edge bar" in con.execute("SELECT activity FROM paper_accounts").fetchone()[0]


def test_no_bets_after_tipoff(tmp_path):
    con = _db(tmp_path)
    eng = PaperEngine(con, DbMarketData(con), EngineConfig(strategies=("game_model",), rules=MECH_RULES))
    eng.step(TIP + 60_000)
    assert con.execute("SELECT COUNT(*) FROM paper_orders").fetchone()[0] == 0


def test_pause_and_reset_from_control_file(tmp_path):
    con = _db(tmp_path)
    ctl = tmp_path / "paper_control.json"
    eng = PaperEngine(con, DbMarketData(con), EngineConfig(strategies=("game_model",), rules=MECH_RULES, control_path=ctl))
    ctl.write_text(json.dumps({"status": "paused", "updated_ms": T0}))
    eng.step(T0)
    assert con.execute("SELECT status FROM paper_accounts").fetchone()[0] == "paused"
    assert con.execute("SELECT COUNT(*) FROM paper_orders").fetchone()[0] == 0
    ctl.write_text(json.dumps({"reset": True, "start_cash": 250, "updated_ms": T0 + 1000}))
    eng.step(T0 + 2000)
    rows = con.execute("SELECT status, start_cash FROM paper_accounts ORDER BY id").fetchall()
    assert [tuple(r) for r in rows] == [("archived", 100.0), ("running", 250.0)]
    eng.step(T0 + 4000)  # the same reset file is not applied twice
    assert con.execute("SELECT COUNT(*) FROM paper_accounts").fetchone()[0] == 2


def test_daily_loss_limit_halts(tmp_path):
    con = _db(tmp_path)
    eng = PaperEngine(con, DbMarketData(con), EngineConfig(strategies=("game_model",), rules=MECH_RULES))
    eng.step(T0 - 30 * 60_000)  # outside the window: no bet, records day-start equity
    con.execute("UPDATE paper_accounts SET cash=70")
    eng.step(T0)
    acct = con.execute("SELECT * FROM paper_accounts").fetchone()
    assert "Daily loss limit" in acct["halt_reason"]
    assert con.execute("SELECT COUNT(*) FROM paper_orders").fetchone()[0] == 0


def test_dashboard_reads_engine_tables(tmp_path):
    """The phone app's Bets tab reads exactly what the engine writes."""
    from sbm.dashboard import data as dash_data
    from sbm.dashboard import paper as dash_paper

    con = _db(tmp_path)
    eng = PaperEngine(con, DbMarketData(con), EngineConfig(strategies=("game_model",), rules=MECH_RULES))
    eng.step(T0)
    con.commit()
    ro = dash_data.connect_ro(tmp_path / "db.sqlite3")
    try:
        v = dash_paper.view(ro, tmp_path, [])
    finally:
        ro.close()
    a = v["account"]
    assert v["exists"] and a["status"] == "running" and a["activity"]
    assert len(v["open"]) == 1 and v["open"][0]["title"] == "Mavericks to win"
    p = v["open"][0]
    assert p["cost"] == pytest.approx(p["avg_price"] * p["count"])
    assert a["cash"] == pytest.approx(100 - p["cost"] - p["fees"], abs=0.01)
    # pause through the control file the dashboard writes; the engine applies it
    dash_paper.write_control(tmp_path, "pause", a["id"])
    eng.cfg.control_path = tmp_path / "paper_control.json"
    eng.step(T0 + 20_000)
    assert con.execute("SELECT status FROM paper_accounts WHERE id=?", (a["id"],)).fetchone()[0] == "paused"


def test_game_model_gets_little_trust_by_default(tmp_path):
    con = _db(tmp_path)  # model 45% DAL vs Kalshi 31%: a 14c gap
    eng = PaperEngine(con, DbMarketData(con), EngineConfig(strategies=("game_model",)))
    eng.step(T0)
    assert con.execute("SELECT COUNT(*) FROM paper_orders").fetchone()[0] == 0
    assert SizingRules().shrink_for("prop_model", "KXNBAPTS-X-Y-10") == 0.3
    assert SizingRules().shrink_for(ticker="KXNBAGAME-26DEC04SASDAL-DAL") == 0.1


PEV = "KXNBAPRA-26DEC04SASDAL"


def _prop(con, pid, line, p_yes, bid, ask, team="SAS", ts=T0 - 60_000):
    t = f"{PEV}-{pid}-{line}"
    con.execute("INSERT INTO prop_predictions (sport, model, model_version, kalshi_ticker, kalshi_event, game_id,"
                " player, player_id, team, stat, line, p_yes, pred_mean, tip_ms, created_ms)"
                " VALUES ('nba','m','t',?,?,'1',?,?,?,'pra',?,?,20,?,?)",
                (t, PEV, f"Player {pid}", pid, team, line, p_yes, TIP, ts))
    _snap(con, t, ts, [[bid, 500]], [[round(1 - ask, 2), 500]])
    return t


def _prop_engine(tmp_path):
    con = _db(tmp_path)
    return con, PaperEngine(con, DbMarketData(con), EngineConfig(strategies=("prop_model",),
                                                                 props_need_lineups=False))


def test_prop_blend_is_0_3_and_bets_a_real_edge(tmp_path):
    con, eng = _prop_engine(tmp_path)
    t = _prop(con, "A", 15, 0.62, 0.47, 0.48)  # 14.5c gap -> .475 + .3*.145 = .5185 vs 48c ask
    eng.step(T0)
    o = con.execute("SELECT * FROM paper_orders").fetchall()
    assert len(o) == 1 and o[0]["ticker"] == t and o[0]["side"] == "yes"
    assert "sized at 52%" in o[0]["reason"]


def test_one_far_rung_skips_the_players_whole_ladder(tmp_path):
    con, eng = _prop_engine(tmp_path)
    _prop(con, "A", 15, 0.62, 0.47, 0.48)   # would be a bet on its own
    _prop(con, "A", 20, 0.52, 0.28, 0.29)   # 23.5c gap on the next rung
    _prop(con, "B", 15, 0.62, 0.47, 0.48)   # another player: unaffected
    eng.step(T0)
    o = con.execute("SELECT ticker FROM paper_orders").fetchall()
    assert [r[0] for r in o] == [f"{PEV}-B-15"]
    msgs = [r[0] for r in con.execute("SELECT message FROM paper_log WHERE level='skip'")]
    assert any("Skipped all of Player A's pra lines" in m for m in msgs)


def test_team_alarm_stops_a_teams_props(tmp_path):
    con, eng = _prop_engine(tmp_path)
    for i in range(6):   # 6 of 20 PHI markets 15c+ under Kalshi: 30% > 20% alarm
        _prop(con, f"F{i}", 10, 0.45, 0.61, 0.62, team="PHI")
    for i in range(14):
        _prop(con, f"G{i}", 15, 0.62, 0.47, 0.48, team="PHI")
    _prop(con, "S", 15, 0.62, 0.47, 0.48, team="SAS")
    eng.step(T0)
    tickers = [r[0] for r in con.execute("SELECT ticker FROM paper_orders")]
    assert tickers == [f"{PEV}-S-15"]
    warn = [r[0] for r in con.execute("SELECT message FROM paper_log WHERE level='warn'")]
    assert any("Not betting PHI props" in m for m in warn)


def test_account_shows_rules_after_a_deploy_changes_them(tmp_path):
    con, eng = _prop_engine(tmp_path)
    con.execute("INSERT INTO paper_accounts (name, start_cash, cash, status, settings_json, created_ms, updated_ms)"
                " VALUES ('old', 100, 100, 'running', ?, ?, ?)", (json.dumps({"shrink": 0.5}), T0, T0))
    a = eng.account()
    assert json.loads(a["settings_json"])["shrink"] == 0.3


def test_small_prop_edge_gets_a_tiny_learning_bet_tracked_separately(tmp_path):
    con, eng = _prop_engine(tmp_path)
    t = _prop(con, "A", 15, 0.55, 0.47, 0.48)  # .475 + .3*.075 = .4975: ~1.75c at the 48c ask, under 3c
    eng.step(T0)
    o = con.execute("SELECT * FROM paper_orders").fetchall()
    assert len(o) == 1 and o[0]["ticker"] == t and o[0]["strategy"] == "prop_model_learn"
    assert o[0]["count"] * o[0]["price"] <= 0.5 and "Learning bet" in o[0]["reason"]
    p = con.execute("SELECT strategy FROM paper_positions").fetchall()
    assert all(r[0] == "prop_model_learn" for r in p)
    assert "learning bet" in con.execute("SELECT activity FROM paper_accounts").fetchone()[0]


def test_learning_bets_respect_ladder_check_and_can_be_switched_off(tmp_path):
    con, eng = _prop_engine(tmp_path)
    _prop(con, "A", 15, 0.55, 0.47, 0.48)
    _prop(con, "A", 20, 0.52, 0.28, 0.29)   # flagged ladder: no learning bet either
    eng.step(T0)
    assert con.execute("SELECT COUNT(*) FROM paper_orders").fetchone()[0] == 0


def test_learning_off(tmp_path):
    from sbm.paper.sizing import SizingRules as R
    con = _db(tmp_path)
    eng = PaperEngine(con, DbMarketData(con), EngineConfig(strategies=("prop_model",), rules=R(learn=False)))
    _prop(con, "A", 15, 0.55, 0.47, 0.48)
    eng.step(T0)
    assert con.execute("SELECT COUNT(*) FROM paper_orders").fetchone()[0] == 0


# ---------------------------------------------------------------- late news guard

def _news(tmp_path, detected_ms, headline="Player A (SAS) Active now Starting", baseline=0,
          source="nba_lineups", matchup="SAS@DAL", game_date="2026-12-04"):
    from sbm.news.store import NewsStore
    ns = NewsStore(tmp_path / "db.sqlite3")
    ns.conn.execute(
        "INSERT INTO news_events (sport, detected_ms, source, kind, headline, event_key, is_baseline, game_date,"
        " matchup) VALUES ('nba',?,?,'lineup',?,'k',?,?,?)",
        (detected_ms, source, headline, baseline, game_date, matchup))
    ns.conn.execute("INSERT OR REPLACE INTO news_games (sport, game_date, away, home, tip_ms, updated_ms)"
                    " VALUES ('nba','2026-12-04','SAS','DAL',?,?)", (TIP, detected_ms))
    ns.conn.commit()
    ns.conn.close()


def test_game_of_key():
    from sbm.paper.strategies import game_of_key
    assert game_of_key("26DEC04SASDAL") == ("2026-12-04", "SAS@DAL")
    assert game_of_key("") is None and game_of_key("26XXX04SASDAL") is None


def test_news_after_the_projection_holds_bets_until_the_model_reprices(tmp_path):
    con, eng = _prop_engine(tmp_path)
    _prop(con, "A", 15, 0.62, 0.47, 0.48, ts=T0 - 60_000)
    _news(tmp_path, T0 - 30_000)  # lineup flip after the projection was made
    eng.step(T0)
    assert con.execute("SELECT COUNT(*) FROM paper_orders").fetchone()[0] == 0
    msgs = [r[0] for r in con.execute("SELECT message FROM paper_log WHERE level='skip'")]
    assert any("lineup or injury report changed" in m for m in msgs)
    # a fresh projection that saw the news: bets resume
    _prop(con, "A", 15, 0.62, 0.47, 0.48, ts=T0 - 10_000)
    eng.step(T0 + 20_000)
    assert con.execute("SELECT COUNT(*) FROM paper_orders").fetchone()[0] == 1


def test_baseline_position_and_other_game_news_dont_hold_bets(tmp_path):
    con, eng = _prop_engine(tmp_path)
    _prop(con, "A", 15, 0.62, 0.47, 0.48, ts=T0 - 60_000)
    _news(tmp_path, T0 - 30_000, baseline=1)
    _news(tmp_path, T0 - 30_000, headline="Player A (SAS) Active, position G")
    _news(tmp_path, T0 - 30_000, matchup="PHI@ATL")
    eng.step(T0)
    assert con.execute("SELECT COUNT(*) FROM paper_orders").fetchone()[0] == 1


def test_resting_bid_is_pulled_when_news_lands(tmp_path):
    con, eng = _prop_engine(tmp_path)
    _prop(con, "A", 15, 0.62, 0.47, 0.48)
    eng.step(T0)
    o = con.execute("SELECT * FROM paper_orders").fetchone()
    if o["status"] != "resting":
        pytest.skip("engine took liquidity here; nothing resting to pull")
    _news(tmp_path, T0 + 5_000)
    eng.step(T0 + 20_000)
    o = con.execute("SELECT status, status_reason FROM paper_orders WHERE id=?", (o["id"],)).fetchone()
    assert o["status"] == "cancelled" and "lineup or injury report" in o["status_reason"]


def test_refresher_reprices_props_on_news(tmp_path):
    import threading
    from sbm.paper.service import PredictionRefresher
    con, _ = _prop_engine(tmp_path)
    con.commit()
    r = PredictionRefresher(tmp_path / "db.sqlite3", threading.Event())
    import sbm.paper.service as svc
    real = svc.now_ms
    svc.now_ms = lambda: T0
    try:
        assert not r._news_since(T0 - 60_000)
        _news(tmp_path, T0 - 30_000)
        assert r._news_since(T0 - 60_000)
        assert not r._news_since(T0 - 10_000)
    finally:
        svc.now_ms = real


def test_refresher_runs_only_on_news_while_a_game_is_live(tmp_path, monkeypatch):
    import threading
    import sbm.paper.service as svc
    from sbm.live.store import LiveStore
    _prop_engine(tmp_path)[0].commit()
    db = tmp_path / "db.sqlite3"
    LiveStore(db).conn.close()
    con = svc.schema.connect(str(db))
    con.execute("INSERT OR REPLACE INTO live_games (sport, game_key, event_ticker, away, home, start_ms, period,"
                " status, updated_ms) VALUES ('nba','g1','e1','A','B',?,3,'inprogress',?)",
                (T0 - 3600_000, T0 - 20 * 60_000))
    monkeypatch.setattr(svc, "now_ms", lambda: T0)

    def started(news):
        r = svc.PredictionRefresher(db, threading.Event())
        ran = []
        monkeypatch.setattr(r, "_games_soon", lambda: True)
        monkeypatch.setattr(r, "_news_since", lambda since: news)
        monkeypatch.setattr(r, "_run", lambda name, cmd, timeout: ran.append(name))
        monkeypatch.setattr(r.stop, "wait", lambda s: r.stop.set())
        r.run()
        return ran

    assert started(news=False) == []
    assert started(news=True) == ["game model", "prop model"]
    con.execute("UPDATE live_games SET final_ms=? WHERE game_key='g1'", (T0,))
    assert started(news=False) == ["game model", "prop model", "scorecard"]
    # a game whose feed died an hour ago doesn't hold the schedule
    con.execute("UPDATE live_games SET final_ms=NULL, updated_ms=? WHERE game_key='g1'", (T0 - 3600_000,))
    assert started(news=False) == ["game model", "prop model", "scorecard"]


def _starters(tmp_path, team, n=5, ts=T0 - 600_000, status="starting", prev=None):
    from sbm.news.store import NewsStore
    ns = NewsStore(tmp_path / "db.sqlite3")
    for i in range(n):
        ns.conn.execute(
            "INSERT INTO news_events (sport, detected_ms, source, kind, headline, event_key, is_baseline,"
            " game_date, matchup, team, status, prev_status) VALUES ('nba',?,'nba_lineups','lineup','x',?,1,"
            "'2026-12-04','SAS@DAL',?,?,?)", (ts, f"g|{team}{i}", team, status, prev))
    ns.conn.commit()
    ns.conn.close()


def test_props_wait_for_both_starting_fives(tmp_path):
    con = _db(tmp_path)
    eng = PaperEngine(con, DbMarketData(con), EngineConfig(strategies=("prop_model",)))
    _prop(con, "A", 15, 0.62, 0.47, 0.48)
    _starters(tmp_path, "SAS")
    eng.step(T0)
    assert con.execute("SELECT COUNT(*) FROM paper_orders").fetchone()[0] == 0
    assert any("starting fives" in r[0] for r in con.execute("SELECT message FROM paper_log WHERE level='skip'"))
    _starters(tmp_path, "DAL")
    eng.step(T0 + 20_000)
    assert con.execute("SELECT COUNT(*) FROM paper_orders").fetchone()[0] == 1


def test_confirmed_blank_lineup_keeps_the_expected_five(tmp_path):
    from sbm.paper.strategies import lineups_known
    con = _db(tmp_path)
    _starters(tmp_path, "SAS")
    _starters(tmp_path, "DAL")
    _starters(tmp_path, "SAS", ts=T0 - 60_000, status="bench", prev="starting")  # nba.com's blank "confirmed"
    assert lineups_known(con, "26DEC04SASDAL", T0)
    _starters(tmp_path, "SAS", n=2, ts=T0 - 30_000, status="starting", prev="bench")  # partial: not five
    assert not lineups_known(con, "26DEC04SASDAL", T0)


def _ws_snap(con, t, ts, seq, yes, no):
    con.execute("INSERT INTO book_snapshots (venue, ticker, ts_ms, source, seq, best_yes_bid, best_yes_ask,"
                " yes_bids_json, no_bids_json) VALUES ('kalshi',?,?,'ws_book',?,?,?,?,?)",
                (t, ts, seq, yes[0][0], round(1 - no[0][0], 2), json.dumps(yes), json.dumps(no)))


def _trade(con, t, ts):
    con.execute("INSERT INTO trades (venue, ticker, ts_ms, trade_id, yes_price, count, taker_side)"
                " VALUES ('kalshi',?,?,?,0.31,5,'yes')", (t, ts, f"tr{ts}"))


def test_frozen_ws_book_is_not_trusted(tmp_path):
    con = _db(tmp_path)
    t = "KXNBAPTS-FROZEN-1"
    # Real update at T0 (seq 7), then the logger re-saves it every minute with the same seq.
    for i in range(6):
        _ws_snap(con, t, T0 + i * 60_000, 7, [[0.30, 50]], [[0.68, 50]])
    md = DbMarketData(con)
    md.now_ms = T0 + 5 * 60_000 + 1000
    assert md.book(t) is not None  # quiet market, no trades: fine
    _trade(con, t, T0 + 3 * 60_000)  # it traded, but the book never moved: feed is frozen
    assert md.book(t) is None
    # A new subscription brings a real update: trusted again.
    _ws_snap(con, t, T0 + 6 * 60_000, 1, [[0.31, 40]], [[0.68, 50]])
    md.now_ms = T0 + 6 * 60_000 + 1000
    assert md.book(t) is not None


def _feeds(con, report_ms, lineups_ms):
    from sbm.news.store import SCHEMA
    con.executescript(SCHEMA)
    for s, ms in (("nba_injury_report", report_ms), ("nba_lineups", lineups_ms)):
        con.execute("INSERT OR REPLACE INTO news_sources_status (source, last_ok_ms) VALUES (?,?)", (s, ms))
    con.commit()


def test_news_feed_hold_windows(tmp_path):
    from sbm.paper.strategies import news_feed_hold
    con = _db(tmp_path)
    M = 60_000
    slot = T0 - T0 % (15 * M)
    assert news_feed_hold(con, T0)[0] is True  # never ran
    _feeds(con, slot + 4_000, slot + 6 * M)
    assert news_feed_hold(con, slot + 6 * M) is None
    _feeds(con, slot + 4_000, slot + 14 * M)
    assert news_feed_hold(con, slot + 14 * M)[0] is False      # next report about to land
    _feeds(con, slot + 4_000, slot + 15 * M)
    assert news_feed_hold(con, slot + 15 * M + 5_000)[0] is False  # due, not read yet
    _feeds(con, slot + 4_000, slot + 21 * M)
    assert news_feed_hold(con, slot + 21 * M) is None          # the league skipped one
    _feeds(con, slot + 4_000, slot + 31 * M)
    assert news_feed_hold(con, slot + 31 * M)[0] is True       # two missed: blind
    _feeds(con, slot + 4_000, slot)
    assert news_feed_hold(con, slot + 6 * M)[0] is True        # lineups not read for 6 min


def test_blind_feed_stops_bets_and_pulls_bids_but_a_due_report_keeps_them(tmp_path):
    con, eng = _prop_engine(tmp_path)
    eng.cfg.news_feed_check = True
    M = 60_000
    slot = T0 - T0 % (15 * M)
    t = slot + 6 * M
    _prop(con, 1, 10, 0.60, 0.40, 0.50, ts=t - M)
    _feeds(con, slot + 4_000, t - 10 * M)
    eng.step(t)
    assert con.execute("SELECT COUNT(*) FROM paper_orders").fetchone()[0] == 0
    _feeds(con, slot + 4_000, t)
    eng.step(t)
    assert con.execute("SELECT status, order_type FROM paper_orders").fetchall()[0][:] == ("resting", "maker")
    _feeds(con, slot + 4_000, slot + 14 * M)
    eng.step(slot + 14 * M)
    assert con.execute("SELECT status FROM paper_orders").fetchone()[0] == "resting"
    eng.step(slot + 18 * M)
    assert con.execute("SELECT status FROM paper_orders").fetchone()[0] == "cancelled"


def test_late_cycle_never_fills_a_bid_after_it_expired(tmp_path):
    con, eng = _prop_engine(tmp_path)
    _prop(con, 1, 10, 0.60, 0.40, 0.50)
    eng.step(T0)
    o = con.execute("SELECT id, ticker, expires_ms, status FROM paper_orders").fetchone()
    assert o[3] == "resting"
    con.execute("INSERT INTO trades (venue, ticker, ts_ms, yes_price, count, taker_side, trade_id) VALUES"
                " ('kalshi',?,?,0.01,1e6,'no','late')", (o[1], o[2] + 5 * 60_000))
    eng.step(o[2] + 10 * 60_000)
    assert con.execute("SELECT status, filled FROM paper_orders").fetchone()[:] == ("expired", 0)


def test_price_is_confirmed_before_betting(tmp_path):
    con, eng = _prop_engine(tmp_path)
    _prop(con, 1, 10, 0.60, 0.40, 0.50)
    eng.md.fresh_book = lambda t: Book(t, T0, [(0.60, 100)], [(0.38, 100)])  # the market already moved
    eng.step(T0)
    assert con.execute("SELECT COUNT(*) FROM paper_orders").fetchone()[0] == 0
    eng.md.fresh_book = lambda t: None  # Kalshi didn't answer
    eng.step(T0 + 20_000)
    assert con.execute("SELECT COUNT(*) FROM paper_orders").fetchone()[0] == 0
    del eng.md.fresh_book
    eng.step(T0 + 40_000)
    assert con.execute("SELECT COUNT(*) FROM paper_orders").fetchone()[0] == 1


def test_live_fresh_book_asks_kalshi_even_when_the_logged_book_looks_fine(tmp_path):
    from sbm.paper.market import LiveMarketData
    con = _db(tmp_path)
    md = LiveMarketData(con)
    md.now_ms = T0
    md._get = lambda path, params=None, timeout=15.0: {"orderbook_fp": {"yes_dollars": [["0.40", "5"]], "no_dollars": [["0.55", "5"]]}}
    assert md.book(HOME).best_bid("yes") == 0.30
    assert md.fresh_book(HOME).best_bid("yes") == 0.40
    md._get = lambda path, params=None, timeout=15.0: None
    assert md.fresh_book(AWAY) is None
    calls = []
    md._get = lambda path, params=None, timeout=15.0: calls.append(path)
    assert md.fresh_book(AWAY) is None and calls == []  # backs off after a failure instead of waiting again


def test_slow_cycle_rechecks_the_clock_and_news_at_the_moment_of_the_bet(tmp_path):
    con, eng = _prop_engine(tmp_path)
    _prop(con, 1, 10, 0.60, 0.40, 0.50)
    n = lambda: con.execute("SELECT COUNT(*) FROM paper_orders").fetchone()[0]
    eng.cfg.clock = lambda: TIP + 60_000  # the cycle started in time but got here after tip-off
    eng.step(T0)
    assert n() == 0
    _news(tmp_path, T0 + 30_000)  # news landed after the cycle started
    eng.cfg.clock = lambda: T0 + 60_000
    eng.step(T0)
    assert n() == 0
    con.execute("DELETE FROM news_events")
    eng.step(T0)
    assert con.execute("SELECT ts_ms FROM paper_orders").fetchone()[0] == T0 + 60_000  # stamped when placed
