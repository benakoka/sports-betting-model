import json
import sqlite3
import threading
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from sbm import archive, watch
from sbm.live.store import LiveStore
from sbm.news.store import NewsStore
from sbm.paper import schema

NOW = 1_796_000_000_000
MIN, HOUR = watch.MIN, watch.HOUR


@pytest.fixture()
def con(tmp_path):
    """A healthy evening: one live game, one tipping soon, everything fresh."""
    from sbm.modeling import store as mstore
    db = tmp_path / "market_data.sqlite3"
    schema.connect(str(db)).close()
    LiveStore(db).conn.close()
    NewsStore(db).conn.close()
    mstore.connect(db).close()
    c = sqlite3.connect(db, isolation_level=None)
    c.executescript(archive.MANIFEST)
    (tmp_path / "archive").mkdir()
    c.execute("INSERT INTO collector_status VALUES ('heartbeat_ms', ?, ?)", (json.dumps(NOW - 5000), NOW))
    c.execute("INSERT INTO top_of_book (venue, ticker, ts_ms) VALUES ('kalshi','A',?)", (NOW - 10_000,))
    for s in ("nba_injury_report", "nba_lineups"):
        c.execute("INSERT INTO news_sources_status (source, last_ok_ms) VALUES (?,?)", (s, NOW - MIN))
    for s in ("kalshi", "kalshi_discovery"):
        c.execute("INSERT INTO live_feed_status (source, last_ok_ms, updated_ms) VALUES (?,?,?)", (s, NOW - 1000, NOW))
    for key, start, period in (("g1", NOW - HOUR, 2), ("g2", NOW + HOUR, None)):
        c.execute("INSERT INTO live_games (sport, game_key, event_ticker, away, home, start_ms, period, updated_ms)"
                  " VALUES ('nba',?,?,'A','B',?,?,?)", (key, key, start, period, NOW))
    c.execute("INSERT INTO paper_accounts (name, start_cash, cash, status, created_ms, updated_ms)"
              " VALUES ('x',100,87.65,'running',?,?)", (NOW - HOUR, NOW - 20_000))
    c.execute("INSERT INTO model_predictions (sport, model, model_version, game_id, p_home, created_ms)"
              " VALUES ('nba','m','1','g',0.5,?)", (NOW - HOUR,))
    c.execute("INSERT INTO prop_predictions (sport, model, model_version, kalshi_ticker, stat, line, p_yes, created_ms)"
              " VALUES ('nba','m','1','T','points',20,0.5,?)", (NOW - HOUR,))
    c.execute("INSERT INTO archive_runs (started_ms, finished_ms, prune) VALUES (?,?,1)", (NOW - 9 * HOUR, NOW - 8 * HOUR))
    yield c
    c.close()


def test_healthy_evening(con, tmp_path, monkeypatch):
    monkeypatch.setattr(watch.shutil, "disk_usage", lambda p: type("D", (), dict(total=52e9, used=30e9, free=22e9)))
    res = watch.check(con, tmp_path, NOW)
    assert res["problems"] == {} and res["restart"] == []
    assert (res["games_live"], res["games_soon"]) == (1, 1)


@pytest.mark.parametrize("sql, args, problem, service", [
    ("UPDATE collector_status SET value=?", (NOW - 25 * MIN,), "logger", "sbm-logger"),
    ("UPDATE top_of_book SET ts_ms=?", (NOW - 3 * MIN,), "prices", None),
    ("UPDATE news_sources_status SET last_ok_ms=?", (NOW - HOUR,), "news", "sbm-news"),
    ("UPDATE news_sources_status SET last_ok_ms=? WHERE source='nba_injury_report'", (NOW - HOUR,), "injury_report", None),
    ("UPDATE live_feed_status SET last_ok_ms=?", (NOW - HOUR,), "game_search", "sbm-live"),
    ("UPDATE paper_accounts SET updated_ms=?", (NOW - 31 * MIN,), "paper_bot", "sbm-paper"),
    ("UPDATE paper_accounts SET status='paused'", (), "paper_paused", None),
    ("UPDATE prop_predictions SET created_ms=?", (NOW - 9 * HOUR,), "prop_model", None),
    ("UPDATE archive_runs SET error='x'", (), "cleanup", None),
    ("UPDATE archive_runs SET started_ms=?", (NOW - 31 * HOUR,), "cleanup", None),
])
def test_each_failure_is_seen(con, tmp_path, monkeypatch, sql, args, problem, service):
    monkeypatch.setattr(watch.shutil, "disk_usage", lambda p: type("D", (), dict(total=52e9, used=30e9, free=22e9)))
    con.execute(sql, args)
    res = watch.check(con, tmp_path, NOW)
    assert problem in res["problems"]
    assert res["restart"] == ([service] if service else [])


def test_full_disk_does_not_restart_the_logger(con, tmp_path, monkeypatch):
    monkeypatch.setattr(watch.shutil, "disk_usage", lambda p: type("D", (), dict(total=52e9, used=51e9, free=1e9)))
    con.execute("UPDATE collector_status SET value=?", (NOW - HOUR,))
    res = watch.check(con, tmp_path, NOW)
    assert {"disk", "logger"} <= set(res["problems"]) and res["restart"] == []


def _res(problems=(), restart=(), price=10):
    return {"problems": {p: p for p in problems}, "restart": list(restart), "games_live": 1, "games_soon": 0,
            "age_s": {"prices": price}}


def test_restart_needs_two_checks_and_is_limited():
    st, t, picks = {}, NOW, []
    for _ in range(12 * 30):  # 30 h of a service no restart can fix
        st, pick = watch.update(st, _res(["logger"], ["sbm-logger", "sbm-news"]), t)
        picks.append((t, pick))
        t += 5 * MIN
    assert picks[0][1] is None and picks[1][1] == "sbm-logger" and picks[2][1] == "sbm-news"
    times = [a for a, p in picks if p == "sbm-logger"]
    assert all(b - a >= HOUR for a, b in zip(times, times[1:]))
    assert all(sum(t0 - 24 * HOUR < x <= t0 for x in times) <= 4 for t0 in times)


def test_outages_have_start_and_end_and_gaps_are_seen():
    st, _ = watch.update({}, _res(), NOW)
    st, _ = watch.update(st, _res(["prices"], price=200), NOW + 5 * MIN)
    st, _ = watch.update(st, _res(["prices"], price=90), NOW + 10 * MIN)
    st, _ = watch.update(st, _res(), NOW + 15 * MIN)
    st, _ = watch.update(st, _res(), NOW + 75 * MIN)
    assert [(o["what"], o["start_ms"] - NOW, o["end_ms"] - NOW) for o in st["outages"]] == [
        ("prices", 5 * MIN, 15 * MIN), ("server", 15 * MIN, 75 * MIN)]
    total = {k: sum(d[k] for d in st["days"].values()) for k in ("checks", "with_problem", "prices_over_60s")}
    assert total == {"checks": 5, "with_problem": 2, "prices_over_60s": 2}


def test_ping_needs_the_pin_unless_opened_and_has_no_money(con, tmp_path, monkeypatch):
    from sbm.dashboard import server
    from sbm.dashboard.server import App, make_handler
    app = App(tmp_path / "market_data.sqlite3", sample_growth=False)
    app.auth.setup("135790")
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{httpd.server_address[1]}/api/ping"
    try:
        assert watch.dashboard_ok(httpd.server_address[1])
        monkeypatch.setattr(server, "PING_PUBLIC", False)
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(url)
        assert e.value.code == 401
        monkeypatch.setattr(server, "PING_PUBLIC", True)
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(url)
        assert e.value.code == 503
        st, _ = watch.update({}, watch.check(con, tmp_path, NOW), NOW)
        (tmp_path / watch.WATCH_FILE).write_text(json.dumps(st))
        (tmp_path / watch.REV_FILE).write_text("a" * 40 + "\n")
        body = urllib.request.urlopen(url).read().decode()
        out = json.loads(body)
        assert out["version"] == "a" * 12 and out["checked_ms"] == NOW
        assert "87.65" not in body and "cash" not in body
        assert set(out["paper"]) == {"account", "since_ms", "status", "halted", "orders_24h"}
    finally:
        httpd.shutdown()
    assert not watch.dashboard_ok(1)


def test_command_prints_only_the_service_to_restart(con, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("SBM_DB_PATH", str(tmp_path / "market_data.sqlite3"))
    monkeypatch.setattr(watch, "dashboard_ok", lambda: True)
    watch.main()  # every timestamp is long past by the real clock
    assert capsys.readouterr().out == ""
    watch.main()
    assert capsys.readouterr().out == "sbm-logger\n"
    assert watch.load(tmp_path)["restarts"][0]["service"] == "sbm-logger"
    (tmp_path / "market_data.sqlite3").write_bytes(b"not a database" * 100)
    watch.main()
    assert set(watch.load(tmp_path)["problems"]) == {"database"}
