"""Bet now / Veto on a waiting order from the app (sbm.paper.engine.apply_commands)."""

import pytest

from sbm.dashboard import data as dash_data
from sbm.dashboard import paper as dash_paper
from sbm.paper import fees as F

from test_bets_app import _resting as _resting_base
from test_paper import HOME, T0


def _resting(tmp_path):
    return _resting_base(tmp_path, commands_path=tmp_path / "paper_commands.json")


def test_bet_now_buys_at_the_ask_with_taker_fee(tmp_path, monkeypatch):
    con, eng, o = _resting(tmp_path)
    cash0 = con.execute("SELECT cash FROM paper_accounts").fetchone()[0]
    monkeypatch.setattr(dash_data, "now_ms", lambda: T0 + 5_000)
    dash_paper.write_command(tmp_path, "take", o["id"])
    eng.step(T0 + 10_000)
    o2 = con.execute("SELECT * FROM paper_orders WHERE id=?", (o["id"],)).fetchone()
    assert o2["status"] == "filled" and "bet now from the app" in o2["status_reason"]
    p = con.execute("SELECT * FROM paper_positions").fetchone()
    assert p["count"] == o["count"] and p["avg_price"] == pytest.approx(0.37)
    fee = F.order_fee([(0.37, p["count"])], maker=False, maker_fee_series=True)
    assert p["fees"] == pytest.approx(fee)
    assert con.execute("SELECT cash FROM paper_accounts").fetchone()[0] == pytest.approx(cash0 - 0.37 * p["count"] - fee)
    eng.step(T0 + 20_000)  # the same command never runs twice
    assert con.execute("SELECT COUNT(*) FROM paper_trades").fetchone()[0] == 1



def test_veto_cancels_and_the_bot_never_bets_that_market_again(tmp_path, monkeypatch):
    con, eng, o = _resting(tmp_path)
    monkeypatch.setattr(dash_data, "now_ms", lambda: T0 + 5_000)
    dash_paper.write_command(tmp_path, "veto", o["id"])
    eng.step(T0 + 10_000)
    assert con.execute("SELECT status FROM paper_orders WHERE id=?", (o["id"],)).fetchone()[0] == "cancelled"
    eng.step(T0 + 30_000)
    eng.step(T0 + 60_000)
    assert con.execute("SELECT COUNT(*) FROM paper_orders WHERE ticker=?", (HOME,)).fetchone()[0] == 1
    assert con.execute("SELECT COUNT(*) FROM paper_positions").fetchone()[0] == 0



def test_stale_commands_are_ignored(tmp_path, monkeypatch):
    con, eng, o = _resting(tmp_path)
    monkeypatch.setattr(dash_data, "now_ms", lambda: T0 - 3600_000)
    dash_paper.write_command(tmp_path, "veto", o["id"])
    eng.step(T0 + 10_000)
    assert con.execute("SELECT status FROM paper_orders WHERE id=?", (o["id"],)).fetchone()[0] == "resting"


def test_settings_tell_the_app_bet_now_works(tmp_path):
    con, eng, o = _resting(tmp_path)
    import json
    assert "manual_orders" in json.loads(con.execute("SELECT settings_json FROM paper_accounts").fetchone()[0])


def _held(tmp_path):
    """DAL YES bought at the ask (32c), then the price jumps to 60/62."""
    from sbm.paper.engine import EngineConfig, PaperEngine
    from sbm.paper.market import DbMarketData
    from test_lifecycle import MECH_RULES
    from test_paper import AWAY, _db, _snap
    con = _db(tmp_path)
    eng = PaperEngine(con, DbMarketData(con), EngineConfig(strategies=("game_model",), rules=MECH_RULES,
                                                           commands_path=tmp_path / "paper_commands.json"))
    eng.step(T0)
    p = con.execute("SELECT * FROM paper_positions").fetchone()
    assert p["status"] == "open"
    _snap(con, HOME, T0 + 1000, [[0.60, 500]], [[0.38, 500]])
    _snap(con, AWAY, T0 + 1000, [[0.38, 500]], [[0.60, 500]])
    return con, eng, p


def test_cash_out_sells_at_the_bid_with_taker_fee_and_blocks_rebuying(tmp_path, monkeypatch):
    con, eng, p = _held(tmp_path)
    a0 = con.execute("SELECT cash, realized_pnl FROM paper_accounts").fetchone()
    monkeypatch.setattr(dash_data, "now_ms", lambda: T0 + 5_000)
    dash_paper.write_command(tmp_path, "sell", p["id"])
    eng.md.now_ms = T0 + 10_000
    eng.apply_commands(p["account_id"], T0 + 10_000)
    q = con.execute("SELECT * FROM paper_positions WHERE id=?", (p["id"],)).fetchone()
    fee = F.order_fee([(0.60, p["count"])], maker=False, maker_fee_series=True)
    assert q["status"] == "closed" and q["result"] == "sold" and q["payout"] == pytest.approx(0.60 * p["count"])
    assert q["pnl"] == pytest.approx(0.60 * p["count"] - fee - p["cost"] - p["fees"])
    a = con.execute("SELECT cash, realized_pnl FROM paper_accounts").fetchone()
    assert a["cash"] == pytest.approx(a0["cash"] + 0.60 * p["count"] - fee)
    assert a["realized_pnl"] == pytest.approx(a0["realized_pnl"] + q["pnl"])
    assert con.execute("SELECT action FROM paper_trades ORDER BY id DESC").fetchone()[0] == "sell"
    eng.step(T0 + 60_000)  # the model still likes DAL, but the bot leaves it alone now
    assert con.execute("SELECT COUNT(*) FROM paper_positions WHERE ticker=?", (HOME,)).fetchone()[0] == 1
    assert con.execute("SELECT COUNT(*) FROM paper_orders WHERE ticker=? AND status='resting'", (HOME,)).fetchone()[0] == 0


def test_cash_out_sells_only_what_the_bids_take(tmp_path, monkeypatch):
    from test_paper import _snap
    con, eng, p = _held(tmp_path)
    _snap(con, HOME, T0 + 2000, [[0.60, 2], [0.50, 500]], [[0.38, 500]])
    monkeypatch.setattr(dash_data, "now_ms", lambda: T0 + 5_000)
    dash_paper.write_command(tmp_path, "sell", p["id"])
    eng.step(T0 + 10_000)
    rows = con.execute("SELECT status, count FROM paper_positions ORDER BY id").fetchall()
    assert [tuple(r) for r in rows] == [("open", p["count"] - 2), ("closed", 2)]


def test_app_shows_cash_out_value(tmp_path, monkeypatch):
    import json
    from sbm.dashboard.server import App
    con, eng, p = _held(tmp_path)
    con.commit()
    monkeypatch.setattr(dash_data, "now_ms", lambda: T0 + 5_000)
    v = json.loads(json.dumps(App(tmp_path / "db.sqlite3", sample_growth=False).route("/api/app", {}), default=str))
    b = v["paper"]["open"][0]
    fee = F.order_fee([(0.60, p["count"])], maker=False, maker_fee_series=True)
    assert b["sell_now"]["net"] == pytest.approx(round(0.60 * p["count"] - fee, 2))
    assert b["hold_value"] == pytest.approx(round(0.61 * p["count"], 2))
    assert "cash_out" in v["paper"]["account"]["settings"]
