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
