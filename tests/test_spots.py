import sqlite3

from sbm.dashboard import spots

NOW = 1_796_400_000_000
TIP = NOW + 2 * 3600_000  # inside the 3 h window


def _game(tip=TIP):
    team = lambda c: {"code": c, "name": c}  # noqa: E731
    return {"key": "26DEC04SASDAL", "state": "pre", "tip_ms": tip,
            "away": {"team": team("SAS"), "ticker": "KXNBAGAME-26DEC04SASDAL-SAS", "model": None, "chance": .7, "ask": .71},
            "home": {"team": team("DAL"), "ticker": "KXNBAGAME-26DEC04SASDAL-DAL", "model": None, "chance": .3, "ask": .31}}


def _prop(model, bid, ask, line=20, player="Julian Champagnie", pid="p1", team=None):
    return {"ticker": f"KXNBAPRA-26DEC04SASDAL-{pid}-{line}", "game_key": "26DEC04SASDAL", "stat": "pra",
            "stat_label": "PRA", "line": line, "player": player, "player_id": pid, "model": model,
            "bid": bid, "ask": ask, "photo": None, "initials": "JC", "team": team, "projection": 21.1}


def _con():
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    return con


def test_big_gap_is_flagged_not_recommended():
    # Ben's case: model 52% vs Kalshi ~28%: a 24c gap is past the bot's 20c trust limit.
    out = spots.spots(_con(), [_game()], [_prop(.52, .28, .29)], None, NOW)
    assert len(out) == 1 and out[0]["status"] == "gap" and "apart" in out[0]["reason"]


def test_real_edge_in_window_is_ready_and_ranked_first():
    out = spots.spots(_con(), [_game()], [_prop(.52, .28, .29), _prop(.60, .47, .48, line=15, player="B", pid="p2")],
                      None, NOW)
    assert [x["status"] for x in out] == ["ready", "gap"]
    # Blended .475 + .3*(.60-.475) = .5125; best is resting at the 47c bid (no maker fee on props)
    assert abs(out[0]["edge"] - 0.0425) < 1e-9


def test_one_far_rung_skips_the_whole_ladder():
    # 20+ is 24c off; 15+ looks like a 12c edge but rests on the same projection.
    out = spots.spots(_con(), [_game()], [_prop(.52, .28, .29), _prop(.60, .47, .48, line=15)], None, NOW)
    assert [x["status"] for x in out] == ["gap", "gap"]
    assert any("every line uses the same projection" in x["reason"] for x in out)


def test_team_alarm_when_many_props_are_far_off():
    team = {"code": "PHI", "name": "76ers"}
    far = [_prop(.40, .60, .62, line=10 + i, player=f"P{i}", pid=f"q{i}", team=team) for i in range(6)]  # 21c under
    ok = [_prop(.61, .47, .48, line=30 + i, player=f"R{i}", pid=f"r{i}", team=team) for i in range(14)]
    out = spots.spots(_con(), [_game()], far + ok, None, NOW, limit=50)
    assert out and all(x["status"] == "gap" for x in out)
    assert any("PHI props" in x["reason"] for x in out)
    out = spots.spots(_con(), [_game()], far[:2] + ok, None, NOW, limit=50)  # 2 of 16: under the alarm, too few markets
    assert any(x["status"] == "ready" for x in out)


def test_before_window_says_when_and_small_edges_drop():
    out = spots.spots(_con(), [_game(tip=NOW + 5 * 3600_000)], [_prop(.60, .47, .48), _prop(.50, .47, .48, line=9)],
                      None, NOW)
    assert len(out) == 1 and out[0]["status"] == "later" and "from" in out[0]["reason"]


def test_held_bets_are_marked():
    pv = {"exists": True, "account": {"settings": {"min_edge": 0.03}}, "orders": [],
          "open": [{"ticker": "KXNBAPRA-26DEC04SASDAL-p1-15", "game_key": "26DEC04SASDAL", "player_id": "p1",
                    "market_kind": "prop_pra"}]}
    out = spots.spots(_con(), [_game()], [_prop(.60, .47, .48, line=15)], pv, NOW)
    assert out[0]["status"] == "bet"
