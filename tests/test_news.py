import json
import sqlite3
from datetime import datetime
from pathlib import Path

import httpx
import pytest

from sbm.news.impact import event_impact
from sbm.news.linking import kalshi_game_suffix, link_events
from sbm.news.models import NewsEvent
from sbm.news.names import last_first_to_display, name_key
from sbm.news.sources import injury_report as ir
from sbm.news.sources.base import ET
from sbm.news.sources.bluesky import BlueskySource, infer_status
from sbm.news.sources.rotowire import RotowireSource
from sbm.news.sources.rss import RssSource
from sbm.news.tagging import PlayerIndex, Tagger
from sbm.news.impact import source_race
from sbm.news.sources.espn import EspnInjuriesSource
from sbm.news.sources.injury_report_pdf import parse_report
from sbm.news.sources.lineups import LineupsSource
from sbm.news.store import NewsStore
from sbm.news.teams import team_tricode
from sbm.news.watcher import NewsWatcher
from sbm.storage import Store

FIX = Path(__file__).parent / "fixtures" / "news"
EVENING = (FIX / "Injury-Report_2026-12-03_06_45PM.pdf").read_bytes()
MORNING = (FIX / "Injury-Report_2026-12-03_11_00AM.pdf").read_bytes()


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "t.sqlite3"
    Store(path).close()  # market tables, as the logger creates them
    store = NewsStore(path)
    yield store
    store.close()


def mock_http(routes):
    """routes: url -> (status, body_bytes, headers) or a callable(request) -> response."""
    def handler(request):
        r = routes.get(str(request.url))
        if callable(r):
            return r(request)
        if r is None:
            return httpx.Response(404)
        status, body, headers = r
        return httpx.Response(status, content=body, headers=headers)
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


# -- helpers ------------------------------------------------------------------

def test_names_and_teams():
    assert last_first_to_display("Udeh Jr., Ernest") == "Ernest Udeh Jr."
    assert name_key("Nikola Jović") == name_key("Nikola Jovic")
    assert name_key("Ernest Udeh Jr.") == "ernest udeh"
    assert team_tricode("WashingtonWizards") == "WAS"
    assert team_tricode("LA Clippers") == "LAC"
    assert team_tricode("Philadelphia 76ers") == "PHI"
    assert team_tricode("GS") == "GSW"


def test_report_slots():
    t = datetime(2026, 12, 3, 18, 52, 10, tzinfo=ET)
    assert ir.slot_start(t) == datetime(2026, 12, 3, 18, 45, tzinfo=ET)
    assert ir.report_url(ir.slot_start(t)).endswith("Injury-Report_2026-12-03_06_45PM.pdf")
    assert ir.report_url(datetime(2026, 12, 4, 0, 0, tzinfo=ET)).endswith("2026-12-04_12_00AM.pdf")
    assert ir.tip_ms("2026-12-03", "07:30") == int(datetime(2026, 12, 3, 19, 30, tzinfo=ET).timestamp() * 1000)
    assert ir.tip_ms("2026-12-03", "12:00") == int(datetime(2026, 12, 3, 12, 0, tzinfo=ET).timestamp() * 1000)


# -- injury report ------------------------------------------------------------

def test_parse_evening_report():
    r = parse_report(EVENING)
    assert r.report_time == datetime(2026, 12, 3, 18, 45)
    assert len(r.rows) == 48  # every status word in the PDF
    assert all(x.team for x in r.rows)
    by = {x.player: x for x in r.rows}
    # wrapped reason above and below the row
    assert by["Jamir Watkins"].reason == "Injury/Illness - Left ACL Repair / Surgery"
    # block fields carried across a page break
    assert by["Jaylin Sellers"].team == "CHI" and by["Jaylin Sellers"].matchup == "CLE@CHI"
    assert by["Marcus Sasser"].status == "doubtful" and by["Marcus Sasser"].game_date == "2026-12-04"
    assert by["James Harden"].status == "questionable"
    assert by["Ernest Udeh Jr."].team == "CLE"


def test_parse_not_yet_submitted():
    r = parse_report(MORNING)
    pending = [x for x in r.rows if x.player is None]
    assert {x.team for x in pending} == {"PHI", "ATL", "SAS", "DAL"}
    assert all(x.reason == "NOT YET SUBMITTED" for x in pending)


def test_injury_report_diff(db):
    src = ir.InjuryReportSource(db, http=None)
    first = src._events(parse_report(MORNING), 1_000, 900, "u1")
    assert first and all(e.is_baseline for e in first)
    second = src._events(parse_report(EVENING), 2_000, 1_900, "u2")
    assert second and not any(e.is_baseline for e in second)
    kinds = {(e.kind, e.team, e.status) for e in second}
    # teams that had not submitted now have
    assert ("team_report", "PHI", "submitted") in kinds
    for e in second:
        assert e.detected_ms == 2_000 and e.ts_ms == 1_900
        if e.kind == "injury" and e.prev_status:
            assert e.prev_status != e.status or "reason" in e.headline
    # no change -> no events
    assert src._events(parse_report(EVENING), 3_000, 2_900, "u3") == []
    # games were registered with tip times
    games = {(g["away"], g["home"]) for g in db.games_on("nba", "2026-12-03")}
    assert ("WAS", "MIA") in games
    # restart keeps state: nothing new, and no baseline
    src2 = ir.InjuryReportSource(db, http=None)
    assert src2._events(parse_report(EVENING), 4_000, 3_900, "u4") == []


async def test_injury_report_poll_waits_for_slot(db, monkeypatch):
    now = datetime(2026, 12, 3, 18, 45, 3, tzinfo=ET)
    monkeypatch.setattr(ir, "et_now", lambda: now)
    url = ir.report_url(datetime(2026, 12, 3, 18, 45, tzinfo=ET))
    routes = {}
    async with mock_http(routes) as http:
        src = ir.InjuryReportSource(db, http)
        src.done_slot = datetime(2026, 12, 3, 18, 30, tzinfo=ET)
        assert await src.poll() == []
        assert src.next_delay() == ir.RETRY_S  # not published yet: retry soon
        routes[url] = (200, EVENING, {"last-modified": "Thu, 03 Dec 2026 23:45:04 GMT"})
        events = await src.poll()
        assert events and events[0].ts_ms == int(datetime(2026, 12, 3, 18, 45, 4, tzinfo=ET).timestamp() * 1000)
        assert src.done_slot == datetime(2026, 12, 3, 18, 45, tzinfo=ET)
        await src.poll()
        assert 14 * 60 < src.next_delay() < 15 * 60 + 2  # sleeps until the next slot
    assert db.counts()["news_fetches"] == 1


# -- lineups ------------------------------------------------------------------

def _lineups(players):
    return json.dumps({"games": [{
        "gameId": "0022600340", "gameStatus": 1, "gameStatusText": "10:00 pm ET",
        "homeTeam": {"teamId": 1, "teamAbbreviation": "POR", "players": players},
        "awayTeam": {"teamId": 2, "teamAbbreviation": "UTA", "players": []},
    }]}).encode()


def _p(pid, name, lineup="Expected", pos="", roster="Active"):
    return {"personId": pid, "playerName": name, "lineupStatus": lineup, "position": pos,
            "rosterStatus": roster, "timestamp": "2026-12-03T21:25:00"}


async def test_lineups(db, monkeypatch):
    from sbm.news.sources import lineups as lu
    monkeypatch.setattr(lu, "et_now", lambda: datetime(2026, 12, 3, 20, 0, tzinfo=ET))
    url = lu.URL.format(date="20261203")
    routes = {url: (200, _lineups([_p(1, "Scoot Henderson", pos="PG"), _p(2, "Damian Lillard")]),
                    {"last-modified": "Fri, 04 Dec 2026 01:00:00 GMT"})}
    async with mock_http(routes) as http:
        src = LineupsSource(db, http)
        first = await src.poll()
        assert len(first) == 2 and all(e.is_baseline for e in first)
        routes[url] = (200, _lineups([_p(1, "Scoot Henderson", "Confirmed", pos="PG"),
                                      _p(2, "Damian Lillard", "Confirmed", roster="Inactive")]),
                       {"last-modified": "Fri, 04 Dec 2026 02:00:00 GMT"})
        second = {e.player: e for e in await src.poll()}
        assert second["Damian Lillard"].status == "inactive" and second["Damian Lillard"].prev_status == "bench"
        assert second["Scoot Henderson"].status == "starting" and second["Scoot Henderson"].detail == "confirmed"
        assert second["Scoot Henderson"].game_id == "0022600340" and second["Scoot Henderson"].team == "POR"
        assert await src.poll() == []  # unchanged
    assert db.find_game("nba", "2026-12-03", "POR")["game_id"] == "0022600340"


# -- espn ---------------------------------------------------------------------

async def test_espn(db):
    def payload(status, date):
        return json.dumps({"injuries": [{"displayName": "Portland Trail Blazers", "injuries": [{
            "id": "9", "status": status, "date": date, "shortComment": "Lillard (calf) won't play Thursday.",
            "athlete": {"displayName": "Damian Lillard", "links": []}}]}]}).encode()
    routes = {}
    from sbm.news.sources.espn import URL
    async with mock_http(routes) as http:
        src = EspnInjuriesSource(db, http)
        routes[URL] = (200, payload("Day-To-Day", "2026-12-03T18:00Z"), {})
        assert all(e.is_baseline for e in await src.poll())
        routes[URL] = (200, payload("Out", "2026-12-03T22:10Z"), {})
        (e,) = await src.poll()
        assert (e.player, e.team, e.status, e.prev_status) == ("Damian Lillard", "POR", "out", "day-to-day")
        assert e.ts_ms == int(datetime.fromisoformat("2026-12-03T22:10+00:00").timestamp() * 1000)


# -- bluesky ------------------------------------------------------------------

def test_infer_status_and_index():
    assert infer_status("Larsson won't return Thursday") == "out"
    assert infer_status("Damian Lillard has been ruled out vs. Utah") == "out"
    assert infer_status("Harden is questionable") == "questionable"
    assert infer_status("Giannis will play tonight") == "available"
    idx = PlayerIndex([("Damian Lillard", "POR"), ("Ernest Udeh Jr.", "CLE"), ("Jaylen Brown", "PHI"),
                       ("Bruce Brown", "NOP")])
    assert idx.match("Sources: Damian Lillard will not play") == ("Damian Lillard", "POR")
    assert idx.match("Lillard is out") == ("Damian Lillard", "POR")
    assert idx.match("Brown is out") == (None, None)  # ambiguous last name


def _jet(did, rkey, text, created, reply=False, time_us=1):
    rec = {"text": text, "createdAt": created}
    if reply:
        rec["reply"] = {"parent": {}}
    return json.dumps({"did": did, "time_us": time_us, "kind": "commit", "commit": {
        "operation": "create", "collection": "app.bsky.feed.post", "rkey": rkey, "record": rec}})


def test_bluesky_jetstream_messages(db):
    src = BlueskySource(db, http=None, handles=("shamsbot.bsky.social",))
    src.did_to_handle = {"did:plc:shams": "shamsbot.bsky.social"}
    e = src.handle_message(_jet("did:plc:shams", "a2", "Damian Lillard has been ruled out tonight, sources say.",
                                "2026-12-04T01:00:00Z", time_us=1796350000000000), 1796350001000)
    assert (e.kind, e.status, e.detail) == ("social", "out", "inferred")
    assert e.url == "https://bsky.app/profile/shamsbot.bsky.social/post/a2"
    assert e.ts_ms == int(datetime.fromisoformat("2026-12-04T01:00:00+00:00").timestamp() * 1000)
    # duplicate after a reconnect replay, replies and repost notices are dropped
    assert src.handle_message(_jet("did:plc:shams", "a2", "x", "2026-12-04T01:00:00Z"), 2) is None
    assert src.handle_message(_jet("did:plc:shams", "a3", "lol", "2026-12-04T01:00:00Z", reply=True), 2) is None
    assert src.handle_message(_jet("did:plc:shams", "a4", "\U0001F501 Reposted @x", "2026-12-04T01:00:00Z"), 2) is None
    # cursor is kept and rewound a little on reconnect
    assert "cursor=1796349995000000" in src.stream_url("jetstream2.us-east.bsky.network")
    assert "wantedDids=did%3Aplc%3Ashams" in src.stream_url("h")
    src._save_cursor_and_prune()
    assert BlueskySource(db, http=None).state["__cursor__"]["time_us"] == 1796350000000000


def test_tagger(db):
    import time
    db.insert_events([NewsEvent("nba", "nba_lineups", "lineup", int(time.time() * 1000), player="Damian Lillard",
                                team="POR")])
    ev = NewsEvent("nba", "bluesky", "social", 1, headline="Portland's Damian Lillard (calf) will not play")
    Tagger(db).tag(ev)
    assert (ev.player, ev.team) == ("Damian Lillard", "POR")
    ev2 = NewsEvent("nba", "realgm", "news", 1, headline="Kings Fire Doug Christie")
    Tagger(db).tag(ev2)
    assert (ev2.player, ev2.team) == (None, "SAC")


ROTO_PAGE = (b'<html><script id="__NEXT_DATA__" type="application/json">' + json.dumps({"props": {"pageProps": {
    "latestNews": [{
        "Id": "542316", "DateTime": "2026-12-03T18:04:51-08:00", "LastEdited": None, "Priority": "2",
        "Headline": "Questionable to return vs. Washington",
        "Notes": "Larsson is questionable to return to Thursday's game against the Wizards due to a right ankle sprain.",
        "Injury": {"Status": "QUESTIONABLE", "Type": "Ankle"},
        "Player": {"FirstName": "Pelle", "LastName": "Larsson", "NBAId": "1641796", "InjuryStatus": "QUESTIONABLE",
                   "Link": "https://www.rotowire.com/basketball/player/pelle-larsson-6013"},
        "Team": {"Code": "MIA"}}]}}}).encode() + b"</script></html>")


async def test_rotowire(db):
    from sbm.news.sources.rotowire import URL
    routes = {URL: (200, ROTO_PAGE, {})}
    async with mock_http(routes) as http:
        src = RotowireSource(db, http)
        src.baseline_pending = False
        (e,) = await src.poll()
        assert (e.player, e.team, e.status, e.player_id) == ("Pelle Larsson", "MIA", "questionable", "1641796")
        assert e.ts_ms == int(datetime.fromisoformat("2026-12-03T18:04:51-08:00").timestamp() * 1000)
        assert await src.poll() == []
        routes[URL] = (200, ROTO_PAGE.replace(b'"LastEdited": null', b'"LastEdited": "2026-12-03T18:09:00-08:00"'), {})
        (edited,) = await src.poll()
        assert edited.raw["edited"] is True


RSS = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>RealGM</title>
<item><title>Doug Christie Fired As Head Coach Of Kings</title><link>https://basketball.realgm.com/wiretap/288483/x</link>
<pubDate>Thu, 03 Dec 2026 12:02:48 EST</pubDate><guid>https://basketball.realgm.com/wiretap/288483/x</guid></item>
</channel></rss>"""


async def test_rss(db):
    from sbm.news.sources.rss import REALGM_WIRETAP
    async with mock_http({REALGM_WIRETAP: (200, RSS, {})}) as http:
        src = RssSource(db, http)
        (e,) = await src.poll()
        assert e.is_baseline and e.ts_ms == int(datetime.fromisoformat("2026-12-03T12:02:48-05:00").timestamp() * 1000)
        assert await src.poll() == []


def test_source_race(db):
    t = 1_800_000_000_000
    db.insert_events([
        NewsEvent("nba", "bluesky", "social", t, player="Damian Lillard", status="out", headline="a"),
        NewsEvent("nba", "rotowire", "injury", t + 40_000, player="Damian Lillard", status="out", headline="b"),
        NewsEvent("nba", "nba_lineups", "lineup", t + 600_000, player="Damian Lillard", status="inactive", headline="c"),
        NewsEvent("nba", "rotowire", "injury", t + 5_000, player="Scoot Henderson", status="questionable", headline="d"),
    ])
    stories, summary = source_race(db.conn, 0)
    assert len(stories) == 2
    lill = next(s for s in stories if s["player"] == "Damian Lillard")
    assert lill["first_source"] == "bluesky" and lill["lags_s"] == {"bluesky": 0, "rotowire": 40, "nba_lineups": 600}
    by = {r["source"]: r for r in summary}
    assert by["rotowire"]["first"] == 1 and by["rotowire"]["stories"] == 2


# -- linking and impact ---------------------------------------------------------

def _add_markets(path):
    conn = sqlite3.connect(path)
    rows = [
        ("kalshi", "KXNBAGAME-26DEC03UTAPOR-POR", "nba", "KXNBAGAME", "KXNBAGAME-26DEC03UTAPOR", "game",
         "Utah vs Portland Winner?"),
        ("kalshi", "KXNBAPTS-26DEC03UTAPOR-PORDLILLARD0-25", "nba", "KXNBAPTS", "KXNBAPTS-26DEC03UTAPOR", "points",
         "Damian Lillard: 25+ points"),
        ("kalshi", "KXNBAPTS-26DEC03UTAPOR-PORSHENDERSON00-25", "nba", "KXNBAPTS", "KXNBAPTS-26DEC03UTAPOR",
         "points", "Scoot Henderson: 25+ points"),
        ("kalshi", "KXNBAGAME-26DEC04PHIATL-PHI", "nba", "KXNBAGAME", "KXNBAGAME-26DEC04PHIATL", "game", "x"),
    ]
    conn.executemany(
        "INSERT INTO markets (venue, ticker, sport, series_ticker, event_ticker, market_kind, title,"
        " first_seen_ms, updated_ms) VALUES (?,?,?,?,?,?,?,0,0)", rows)
    conn.commit()
    conn.close()


def test_kalshi_suffix():
    assert kalshi_game_suffix("2026-12-03", "UTA", "POR") == "26DEC03UTAPOR"


def test_linking_and_impact(db, tmp_path):
    path = tmp_path / "t.sqlite3"
    _add_markets(path)
    t0 = int(datetime(2026, 12, 3, 21, 0, tzinfo=ET).timestamp() * 1000)
    db.upsert_game("nba", "2026-12-03", "UTA", "POR", tip_ms=t0 + 3600_000)
    ids = db.insert_events([
        NewsEvent("nba", "nba_injury_report", "injury", t0 + 5_000, ts_ms=t0, player="Damian Lillard",
                  team="POR", game_date="2026-12-03", matchup="UTA@POR", status="out", headline="x"),
        NewsEvent("nba", "bluesky", "social", t0 + 2_000, ts_ms=t0, player="Damian Lillard", team="POR",
                  headline="y"),  # no game date: resolved via news_games
    ])
    assert link_events(db, 0) == 6
    links = db.conn.execute("SELECT ticker, link_type FROM news_market_links WHERE news_id=?", (ids[0],)).fetchall()
    assert ("KXNBAPTS-26DEC03UTAPOR-PORDLILLARD0-25", "player") in links
    assert ("KXNBAPTS-26DEC03UTAPOR-PORSHENDERSON00-25", "game") in links
    assert all("PHIATL" not in t for t, _ in links)

    tk = "KXNBAPTS-26DEC03UTAPOR-PORDLILLARD0-25"
    tob = [(t0 - 900_000, 0.40, 0.42), (t0 + 30_000, 0.40, 0.42), (t0 + 95_000, 0.10, 0.12),
           (t0 + 400_000, 0.02, 0.04)]
    db.conn.executemany("INSERT INTO top_of_book (venue, ticker, ts_ms, yes_bid, yes_ask) VALUES ('kalshi',?,?,?,?)",
                        [(tk, *r) for r in tob])
    (imp,) = event_impact(db.conn, ids[0], link_types=("player",))
    assert imp["mid_before"] == pytest.approx(0.41)
    assert imp["first_move_lag_s"] == 95.0  # the prop took 95 s to reprice
    assert imp["mid_1m"] == pytest.approx(0.41) and imp["mid_5m"] == pytest.approx(0.11)
    assert imp["mid_15m"] == pytest.approx(0.03)
    assert imp["detected_lag_s"] == 5.0


def test_watcher_records_and_links(db, tmp_path):
    _add_markets(tmp_path / "t.sqlite3")
    w = NewsWatcher(db, [])
    w.record([NewsEvent("nba", "nba_injury_report", "injury", 1, ts_ms=1, player="Scoot Henderson", team="POR",
                        game_date="2026-12-03", matchup="UTA@POR", status="questionable", headline="h")])
    assert db.counts()["news_market_links"] == 3
    assert db.recent_events(5)[0]["player"] == "Scoot Henderson"
