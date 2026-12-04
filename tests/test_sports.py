from sbm.config import Settings
from sbm.sports import get_sports, kind_selected


def test_nba_logs_props_by_default():
    kinds = {g.kind for g in get_sports(["nba"])[0].kalshi_groups}
    assert {"game", "spread", "total", "prop_points", "prop_rebounds", "prop_assists",
            "prop_threes", "prop_pra"} <= kinds


def test_market_kinds_filter():
    nba = get_sports(["nba"], ["game", "prop_*"])[0]
    kinds = [g.kind for g in nba.kalshi_groups]
    assert "game" in kinds and "prop_points" in kinds
    assert "spread" not in kinds and "total" not in kinds
    assert get_sports(["nba"], ["game"])[0].kalshi_groups[0].series_ticker == "KXNBAGAME"


def test_kind_selected():
    assert kind_selected("prop_points", ["prop_*"])
    assert not kind_selected("game", ["prop_*"])
    assert kind_selected("total", ["game", "total"])


def test_market_kinds_from_env(monkeypatch):
    monkeypatch.setenv("SBM_MARKET_KINDS", "game, prop_points")
    s = Settings.from_env(dotenv=None)
    assert s.market_kinds == ["game", "prop_points"]
