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
    tok = app.auth.setup("135790")
    opener = urllib.request.build_opener()
    opener.addheaders = [("Cookie", f"sbm_session={tok}")]
    urllib.request.install_opener(opener)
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
        urllib.request.install_opener(None)
        httpd.shutdown()


def _post(url, body, headers=None):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, json.load(r), r.headers.get("Set-Cookie")
    except urllib.error.HTTPError as e:
        return e.code, json.load(e), None


def test_pin_lock_over_http(db):
    app = App(db, sample_growth=False)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        # Locked: data and images refused, home page is the PIN screen, icons still public.
        for path in ("/api/app", "/api/summary", "/img/team/BOS.png", "/app.js"):
            with pytest.raises(urllib.error.HTTPError) as e:
                urllib.request.urlopen(base + path)
            assert e.value.code == 401
        assert "Enter PIN" in urllib.request.urlopen(base + "/").read().decode()
        assert urllib.request.urlopen(base + "/icon-192.png").status == 200
        assert json.load(urllib.request.urlopen(base + "/api/auth"))["has_pin"] is False
        # Setup refused through Funnel, rejects bad PINs, works once.
        assert _post(base + "/api/setup", {"pin": "123456"}, {"Tailscale-Funnel-Request": "?1"})[0] == 403
        assert _post(base + "/api/setup", {"pin": "1234"})[0] == 400
        code, _, cookie = _post(base + "/api/setup", {"pin": "246810"})
        assert code == 200 and "HttpOnly" in cookie and "Secure" in cookie and "SameSite=Strict" in cookie
        assert _post(base + "/api/setup", {"pin": "111111"})[0] == 409
        # Login: wrong PIN counts down, right PIN gives a working cookie.
        code, body, _ = _post(base + "/api/login", {"pin": "000000"})
        assert code == 401 and body["tries_left"] == 4
        code, _, cookie = _post(base + "/api/login", {"pin": "246810"})
        tok = cookie.split(";")[0]
        req = urllib.request.Request(base + "/api/app", headers={"Cookie": tok})
        assert "games" in json.load(urllib.request.urlopen(req))
        # Logout kills the session.
        _post(base + "/api/logout", {}, {"Cookie": tok})
        with pytest.raises(urllib.error.HTTPError):
            urllib.request.urlopen(urllib.request.Request(base + "/api/app", headers={"Cookie": tok}))
    finally:
        httpd.shutdown()


def test_pin_lockout_and_persistence(tmp_path):
    from sbm.dashboard.auth import PinAuth
    now = [1000.0]
    a = PinAuth(tmp_path / "auth.json", clock=lambda: now[0])
    tok = a.setup("482916")
    assert a.check(tok) and not a.check("nope")
    for _ in range(5):
        assert a.login("000000")[0] is None
    st = a.status()
    assert st["locked_for_s"] == 900
    assert a.login("482916")[0] is None          # right PIN refused while locked
    now[0] += 901
    for _ in range(5):
        a.login("000000")
    assert a.status()["locked_for_s"] == 1800     # second lockout doubles
    now[0] += 1801
    assert a.login("482916")[0]
    # Survives a restart; sessions expire after 90 days.
    b = PinAuth(tmp_path / "auth.json", clock=lambda: now[0])
    assert b.has_pin and b.check(tok)
    now[0] += 91 * 86400
    assert not b.check(tok)
    assert oct((tmp_path / "auth.json").stat().st_mode & 0o777) == "0o600"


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


def test_live_board_props_and_game_detail(db):
    from sbm.dashboard import live_view
    from sbm.live.store import LiveStore

    ls = LiveStore(db)
    t = data.now_ms()
    c = ls.conn
    c.execute("INSERT INTO live_games (sport, game_key, event_ticker, away, home, start_ms, status, period,"
              " clock, away_score, home_score, updated_ms) VALUES ('nba',?,?, 'LAL','BOS',?, 'inprogress', 3,"
              " '4:12', 70, 75, ?)", (KEY, f"KXNBAGAME-{KEY}", t - 3_600_000, t))
    c.execute("INSERT INTO live_player_stats (source, game_key, player_id, player_name, team, starter, points,"
              " rebounds, assists, threes, threes_att, steals, blocks, turnovers, fouls, fgm, fga, ftm, minutes,"
              " pra, updated_ms) VALUES ('kalshi',?,'p1','LeBron James','LAL',1,22,7,5,2,4,1,0,2,1,8,15,4,30,34,?)",
              (KEY, t))
    c.execute("INSERT INTO live_prop_lines (ticker, game_key, event_ticker, series, stat, player_id, player_name,"
              " line, updated_ms) VALUES ('KXNBAREB-X-LBJ-9',?,?,'KXNBAREB','rebounds','p1','LeBron James',9,?)",
              (KEY, f"KXNBAREB-{KEY}", t))
    c.execute("INSERT INTO live_plays (source, game_key, play_id, seq, period, clock, event_type, team, player,"
              " description, away_score, home_score, recv_ms) VALUES ('kalshi',?,'a',1,3,'4:20','threepointmade',"
              "'LAL','L.James','L.James makes a three-point shot (A.Reaves assists).',70,75,?)", (KEY, t))
    ls.conn.close()

    con = data.connect_ro(db)
    g = next(x for x in live_view.board(con) if x["key"] == KEY)
    assert g["state"] == "live" and g["score"] == {"away": 70, "home": 75}
    assert g["home"]["chance"] == pytest.approx(0.635) and g["home"]["team"]["name"] == "Celtics"
    prices = live_view.PropPrices(db, fetch=lambda url: {"markets": []})
    prices.markets["KXNBAREB-X-LBJ-9"] = {"ticker": "KXNBAREB-X-LBJ-9", "game_key": KEY, "series": "KXNBAREB",
        "stat": "rebounds", "line": 9, "player_id": "p1", "player_name": "LeBron James", "team_id": None,
        "bid": 0.40, "ask": 0.44, "last": 0.42, "status": "active", "ts_ms": t}
    p = next(x for x in live_view.props(con, prices) if x["ticker"] == "KXNBAREB-X-LBJ-9")
    assert p["current"] == 7 and p["hit"] is False and p["chance"] == pytest.approx(0.42)
    assert p["team"]["code"] == "LAL" and p["game_state"] == "live"
    det = live_view.game_detail(con, KEY)
    assert det["totals"]["LAL"]["fga"] == 15 and det["plays"][0]["player_id"] == "p1"


def test_demo_db_and_paper_view(tmp_path):
    from sbm.dashboard import demo, live_view, paper

    built = demo.build(tmp_path / "market_data.sqlite3")
    assert len(built["prices"]) > 100
    con = data.connect_ro(tmp_path / "market_data.sqlite3")
    try:
        games = live_view.board(con)
        assert {g["state"] for g in games} == {"pre", "live", "final"}
        v = paper.view(con, tmp_path, games)
    finally:
        con.close()
    a = v["account"]
    assert v["exists"] and a["status"] == "running" and a["start_cash"] == 100
    assert v["stats"]["open"] == 4 and v["stats"]["settled"] == 4
    assert a["equity"] == round(a["cash"] + a["open_value"], 2)
    assert a["pnl"] == round(a["equity"] - 100, 2)
    assert all(p["title"].endswith("to win") for p in v["settled"])  # team names, not codes
    assert not any(p["title"].startswith(("CLE ", "MIA ", "NYK ")) for p in v["settled"])
    assert v["equity"] and v["log"]
    # no paper tables at all -> exists False, not an error
    empty = data.connect_ro(_empty_db(tmp_path / "e.sqlite3"))
    try:
        assert paper.view(empty, tmp_path, [])["exists"] is False
    finally:
        empty.close()


def _empty_db(path):
    sqlite3.connect(path).close()
    return path


def test_paper_control_over_http(tmp_path):
    from sbm.dashboard import demo, paper

    demo.build(tmp_path / "market_data.sqlite3")
    app = App(tmp_path / "market_data.sqlite3", sample_growth=False)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        assert _post(base + "/api/paper", {"action": "pause"})[0] == 401  # needs the PIN
        tok = f"sbm_session={app.auth.setup('112233')}"
        code, body, _ = _post(base + "/api/paper", {"action": "pause"}, {"Cookie": tok})
        assert code == 200 and body["control"]["status"] == "paused"
        ctl = paper.read_control(tmp_path)
        assert ctl["status"] == "paused" and ctl["account_id"] == 1
        app_view = json.load(urllib.request.urlopen(urllib.request.Request(base + "/api/app", headers={"Cookie": tok})))
        assert app_view["paper"]["account"]["pending"] == "paused"
        assert _post(base + "/api/paper", {"action": "nuke"}, {"Cookie": tok})[0] == 400
        code, body, _ = _post(base + "/api/paper", {"action": "reset", "start_cash": 100}, {"Cookie": tok})
        assert code == 200 and paper.read_control(tmp_path)["reset"] is True
    finally:
        httpd.shutdown()


def test_board_postponed_and_stale_games(tmp_path):
    from sbm.dashboard import demo, live_view

    db = tmp_path / "market_data.sqlite3"
    demo.build(db)
    con = sqlite3.connect(db)
    key = con.execute("SELECT game_key FROM live_games WHERE status='scheduled' LIMIT 1").fetchone()[0]
    con.execute("UPDATE live_games SET status='postponed' WHERE game_key=?", (key,))
    # a game only the logger knows about, tipped two days ago: dropped, not shown as upcoming
    gone = next(k for (k,) in con.execute("SELECT game_key FROM live_games WHERE status='closed'"))
    con.execute("DELETE FROM live_games WHERE game_key=?", (gone,))
    con.commit()
    con.close()
    ro = data.connect_ro(db)
    try:
        games = {g["key"]: g for g in live_view.board(ro)}
    finally:
        ro.close()
    assert games[key]["state"] == "off"
    assert gone not in games
    assert list(games.values())[-1]["state"] == "off"  # sorted last


def test_gzip_json(db):
    import gzip as gz
    app = App(db, sample_growth=False)
    tok = app.auth.setup("135790")
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{httpd.server_address[1]}/api/app",
                                     headers={"Cookie": f"sbm_session={tok}", "Accept-Encoding": "gzip"})
        with urllib.request.urlopen(req) as r:
            assert r.headers.get("Content-Encoding") == "gzip"
            assert "games" in json.loads(gz.decompress(r.read()))
    finally:
        httpd.shutdown()


def test_prop_cards_always_have_name_and_photo(tmp_path):
    """Double-double markets have no "Name:" prefix, and players the live feed hasn't
    looked up yet still get a name and Kalshi headshot (no "Unknown player")."""
    import sqlite3

    from sbm.dashboard import data as dash_data
    from sbm.dashboard import live_view
    from sbm.live import store

    db = tmp_path / "db.sqlite3"
    con = sqlite3.connect(db)
    con.executescript(store.SCHEMA)
    con.close()
    pid = "b269496a-6cdf-466d-aa1a-c648b20591ae"

    def fetch(url):
        if "/structured_targets/" in url:
            return {"structured_target": {"name": "Victor Wembanyama", "details": {
                "image_url": "https://assets.kalshi.com/structured_targets/NBA_SAS_VWEMBANYAMA1.webp"}}}
        cs = {"basketball_player": pid, "basketball_team": "t1"}
        if "KXNBA2D-" in url:
            return {"markets": [{"ticker": "KXNBA2D-26DEC04SASDAL-SASVWEMBANYAMA1-1", "custom_strike": cs,
                                 "title": "Victor Wembanyama: Double Double", "yes_sub_title": "Victor Wembanyama",
                                 "yes_bid_dollars": "0.6", "yes_ask_dollars": "0.62"}]}
        if "KXNBAPTS-" in url:
            return {"markets": [{"ticker": "KXNBAPTS-26DEC04SASDAL-SASVWEMBANYAMA1-20", "custom_strike": cs,
                                 "title": "Victor Wembanyama: 20+ points", "yes_sub_title": "Victor Wembanyama: 20+",
                                 "floor_strike": 19.5, "yes_bid_dollars": "0.88", "yes_ask_dollars": "0.89"}]}
        return {"markets": []}

    prices = live_view.PropPrices(db, min_gap_s=0, fetch=fetch)
    prices.refresh_game("26DEC04SASDAL")
    ro = dash_data.connect_ro(db)
    try:
        rows = live_view.props(ro, prices)
        assert {r["stat"] for r in rows} == {"double_double", "points"}
        assert all(r["player"] == "Victor Wembanyama" and r["photo"] for r in rows)
        assert live_view.player_image_url(ro, pid, prices).endswith("VWEMBANYAMA1.webp")
    finally:
        ro.close()


def test_player_photos_survive_restart_and_load_on_demand(tmp_path):
    """Regression guard: photos vanished after every deploy because player lookups
    lived only in memory. Lookups are saved to disk, every card with a player id
    gets a photo URL, and the image route asks Kalshi itself if nobody has yet."""
    import sqlite3

    from sbm.dashboard import data as dash_data
    from sbm.dashboard import live_view
    from sbm.dashboard.teams import image_type
    from sbm.live import store

    db = tmp_path / "db.sqlite3"
    con = sqlite3.connect(db)
    con.executescript(store.SCHEMA)
    con.close()
    pid, pid2 = "b269496a-6cdf-466d-aa1a-c648b20591ae", "21e37a74-41d2-4c09-9f05-9b20a14ba88b"
    webp = b"RIFF\x10\x00\x00\x00WEBPVP8 " + b"\x00" * 20
    calls = []

    def kalshi(url):
        calls.append(url)
        p = url.rsplit("/", 1)[-1]
        return {"structured_target": {"name": "Player " + p[:4], "details": {
            "image_url": f"https://assets.kalshi.com/structured_targets/NBA_X_{p[:4]}.webp"}}}

    a = live_view.PropPrices(db, min_gap_s=0, fetch=kalshi)
    assert a.lookup_player(pid)["image_url"].endswith(".webp")
    assert (tmp_path / "player_lookups.json").exists()

    def down(url):
        raise OSError("Kalshi unreachable")

    b = live_view.PropPrices(db, min_gap_s=0, fetch=down)  # a restart, with Kalshi down
    b.markets["T1"] = {"ticker": "T1", "game_key": "26DEC04SASDAL", "series": "KXNBAPTS", "stat": "points",
                       "player_id": pid, "team_id": None, "player_name": None, "line": 20,
                       "bid": .5, "ask": .52, "last": None, "status": "active", "title": "", "ts_ms": 1}
    ro = dash_data.connect_ro(db)
    try:
        rows = live_view.props(ro, b)
        assert rows and all(r["player"] and r["photo"] for r in rows)
    finally:
        ro.close()

    app = App(db, sample_growth=False)
    app.prices._fetch = kalshi
    app.images._fetch = lambda url: webp
    body, ctype = app.image("player", pid2, "VE")  # never looked up before: fetched on demand
    assert image_type(body) == "image/webp" and ctype == "image/webp"
    assert any(pid2 in c for c in calls)


def test_app_answers_from_cache_and_rebuilds(db):
    app = App(db, sample_growth=False)
    app._app_cached = True
    first = app.route("/api/app", {})
    assert app.route("/api/app", {}) is first  # served from the cache
    app.refresh_app()
    assert app.route("/api/app", {}) is not first
    second = app.route("/api/app", {})
    app._app_cache = (0.0, second)  # old copies are still served at once
    assert app.route("/api/app", {}) is second
