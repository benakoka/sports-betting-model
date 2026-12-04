"""Dashboard queries and HTTP server against a small synthetic database."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer

import pytest

from sbm.dashboard import data
from sbm.dashboard.server import App, client_allowed, make_handler
from sbm.models import BookSnapshot, Market, Trade
from sbm.storage import Store

NOW = datetime.now(timezone.utc)
KEY = NOW.strftime("%y%b%d").upper() + "LALBOS"


def mk(ticker, kind, series, sub, strike=None, title="Los Angeles L at Boston Winner?"):
    return Market(venue="kalshi", ticker=ticker, sport="nba", series_ticker=series,
                  event_ticker=f"{series}-{KEY}", title=title, status="active", market_kind=kind,
                  yes_sub_title=sub, strike=strike, occurrence_time=NOW + timedelta(hours=4))


def snap(ticker, bid, ask, ago_s=0):
    return BookSnapshot(venue="kalshi", ticker=ticker, ts=NOW - timedelta(seconds=ago_s),
                        yes_bids=[(bid, 100)], no_bids=[(round(1 - ask, 2), 100)], source="ws_snapshot")


@pytest.fixture()
def db(tmp_path):
    path = tmp_path / "market_data.sqlite3"
    s = Store(path)
    home, away = f"KXNBAGAME-{KEY}-BOS", f"KXNBAGAME-{KEY}-LAL"
    prop = f"KXNBAPTS-{KEY}-LBJ25"
    s.upsert_markets([
        mk(home, "game", "KXNBAGAME", "Boston"), mk(away, "game", "KXNBAGAME", "Los Angeles L"),
        mk(f"KXNBATOTAL-{KEY}-225", "total", "KXNBATOTAL", "Over 225.5", 225.5),
        mk(f"KXNBATOTAL-{KEY}-230", "total", "KXNBATOTAL", "Over 230.5", 230.5),
        mk(prop, "prop_points", "KXNBAPTS", "LeBron James: 25+", 24.5, title="LeBron James points"),
    ])
    s.insert_snapshots([snap(home, 0.60, 0.62, 600), snap(home, 0.63, 0.64), snap(away, 0.36, 0.38),
                        snap(f"KXNBATOTAL-{KEY}-225", 0.55, 0.57), snap(f"KXNBATOTAL-{KEY}-230", 0.40, 0.43),
                        snap(prop, 0.45, 0.48)])
    s.insert_trades([Trade(venue="kalshi", trade_id="t1", ticker=home, ts=NOW, yes_price=0.63,
                           count=10, taker_side="yes", raw={})])
    s.set_status(mode="stream", heartbeat_ms=data.now_ms(), started_at_ms=data.now_ms() - 3_600_000,
                 tracked_markets=5, counters={"errors": 0})
    con = s.conn
    con.executescript("""
      CREATE TABLE model_predictions (id INTEGER PRIMARY KEY, sport TEXT, model TEXT, model_version TEXT,
        game_id TEXT, tip_ms INTEGER, home_team TEXT, away_team TEXT, p_home REAL, pred_margin REAL,
        pred_total REAL, kalshi_event TEXT, kalshi_home_ticker TEXT, kalshi_away_ticker TEXT,
        features_json TEXT, created_ms INTEGER);
      CREATE TABLE prop_predictions (id INTEGER PRIMARY KEY, sport TEXT, model TEXT, model_version TEXT,
        kalshi_ticker TEXT, player TEXT, stat TEXT, line REAL, p_yes REAL, pred_mean REAL,
        tip_ms INTEGER, created_ms INTEGER);
      CREATE TABLE news_events (id INTEGER PRIMARY KEY, sport TEXT, ts_ms INTEGER, detected_ms INTEGER,
        source TEXT, team TEXT, player TEXT, kind TEXT, status TEXT, prev_status TEXT, headline TEXT,
        url TEXT, raw_json TEXT);
    """)
    t = data.now_ms()
    for created, p in ((t - 60_000, 0.55), (t, 0.70)):
        con.execute("INSERT INTO model_predictions (sport, model, model_version, game_id, tip_ms, p_home,"
                    " pred_margin, pred_total, kalshi_event, kalshi_home_ticker, kalshi_away_ticker,"
                    " features_json, created_ms) VALUES ('nba','elo','1','g1',?,?,4.5,228,?,?,?,'{}',?)",
                    (t + 3_600_000, p, f"KXNBAGAME-{KEY}", home, away, created))
    con.execute("INSERT INTO prop_predictions (sport, model, model_version, kalshi_ticker, player, stat,"
                " line, p_yes, pred_mean, created_ms) VALUES ('nba','props','1',?,?,?,24.5,0.58,27.1,?)",
                (prop, "LeBron James", "points", t))
    con.execute("INSERT INTO news_events (sport, ts_ms, detected_ms, source, team, player, kind, status,"
                " prev_status, headline, url, raw_json) VALUES ('nba',?,?,'nba_injury_report','LAL',"
                "'LeBron James','injury','questionable','available','<b>ankle</b>','javascript:x','{}')", (t, t))
    s.close()
    return path


def test_games_join_quotes_and_latest_prediction(db):
    con = data.connect_ro(db)
    games = data.games(con)
    assert len(games) == 1
    g = games[0]
    assert g["title"] == "Los Angeles L at Boston"
    home = next(m for m in g["game"] if m["yes_sub_title"] == "Boston")
    assert home["quote"]["bid"] == 0.63 and home["quote"]["ask"] == 0.64  # newest snapshot wins
    assert home["quote"]["last"] == 0.63
    assert g["total_line"]["strike"] == 225.5  # closest to 50c
    p = g["prediction"]
    assert p["p_home"] == 0.70  # newest prediction
    assert p["home_edge_at_ask"] == pytest.approx(0.06)
    assert p["away_edge_at_ask"] == pytest.approx(0.30 - 0.38)
    assert "features_json" not in p


def test_props_and_news(db):
    con = data.connect_ro(db)
    props = data.props(con)
    m = props[0]["markets"][0]
    assert m["market_kind"] == "prop_points"
    assert m["prediction"]["yes_edge_at_ask"] == pytest.approx(0.58 - 0.48)
    assert m["prediction"]["no_edge_at_ask"] == pytest.approx(0.45 - 0.58)
    news = data.news(con)
    assert news[0]["player"] == "LeBron James" and "raw_json" not in news[0]


def test_missing_optional_tables(tmp_path):
    path = tmp_path / "db.sqlite3"
    Store(path).close()
    con = data.connect_ro(path)
    assert data.games(con) == [] and data.props(con) == [] and data.news(con) == []
    h = data.health(con, path, None)
    assert any("heartbeat" in a["text"] for a in h["alerts"])


def test_health_and_growth(db):
    con = data.connect_ro(db)
    tracker = data.GrowthTracker(db)
    tracker.samples.append(data.Sample(data.now_ms() - 3_600_000, 0, 0))
    tracker.sample_once()
    h = data.health(con, db, tracker, kalshi_key_expires_ms=data.now_ms() + 3_600_000)
    assert h["logger"]["mode"] == "stream" and h["logger"]["heartbeat_age_s"] <= 5
    assert h["rows"]["book_snapshots"] == 6
    assert h["storage"]["growth"]["rows_per_minute"] > 0
    assert any("Kalshi" in a["text"] for a in h["alerts"])


def test_readonly(db):
    con = data.connect_ro(db)
    with pytest.raises(sqlite3.OperationalError):
        con.execute("DELETE FROM markets")


def test_client_allowed():
    assert client_allowed("127.0.0.1") and client_allowed("100.101.102.103")
    assert client_allowed("::ffff:100.64.0.1") and client_allowed("fd7a:115c:a1e0::1")
    assert not client_allowed("144.202.99.244") and not client_allowed("8.8.8.8")


def test_http_server(db):
    app = App(db, sample_growth=False)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        summary = json.load(urllib.request.urlopen(base + "/api/summary"))
        assert {"health", "games", "props", "news", "bot"} <= set(summary)
        html = urllib.request.urlopen(base + "/").read().decode()
        assert "SBM" in html
        hist = json.load(urllib.request.urlopen(base + f"/api/history?ticker=KXNBAGAME-{KEY}-BOS"))
        assert len(hist) == 2
        for bad in ("/../pyproject.toml", "/%2e%2e/data.py", "/api/nope"):
            with pytest.raises(urllib.error.HTTPError) as e:
                urllib.request.urlopen(base + bad)
            assert e.value.code == 404
    finally:
        httpd.shutdown()


def test_image_cache_and_fallbacks(tmp_path):
    from sbm.dashboard.teams import ImageCache, team_from_ticker

    calls = []

    def fake_fetch(url):
        calls.append(url)
        if "teamlogos" in url:
            return b"\x89PNG fake"
        raise OSError("blocked")

    cache = ImageCache(tmp_path, fetch=fake_fetch)
    assert cache.team_logo("GSW") == (b"\x89PNG fake", "image/png")
    assert calls[-1].endswith("/nba/500/gs.png")
    cache.team_logo("GSW")
    assert len(calls) == 1  # served from disk
    body, ctype = cache.player_headshot("1966", "LJ")
    assert ctype == "image/svg+xml" and b"LJ" in body
    cache.player_headshot("1966", "LJ")
    assert len(calls) == 2  # failure remembered, no refetch
    body, ctype = cache.player_headshot("../../etc", "<x>")
    assert ctype == "image/svg+xml" and b"<x>" not in body and len(calls) == 2
    assert cache.team_logo("ZZZ")[1] == "image/svg+xml"
    assert team_from_ticker("KXNBAGAME-26DEC04LALBOS-LAL")["name"] == "Lakers"


def test_games_carry_teams(db):
    g = data.games(data.connect_ro(db))[0]
    assert g["away"]["code"] == "LAL" and g["home"]["code"] == "BOS"
    assert g["game"][0]["team"]["logo"] == "/img/team/LAL.png"
