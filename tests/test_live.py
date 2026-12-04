import asyncio
import json
from pathlib import Path

import httpx
import pytest

from sbm.config import Settings
from sbm.live import espn
from sbm.live.latency import feed_lag, market_reaction
from sbm.live.parse import (actor, is_final, parse_game_ticker, parse_live, parse_pbp, parse_prop_market,
                            stat_value)
from sbm.live.service import LiveFeed
from sbm.live.store import LiveStore
from sbm.storage import Store
from sbm.venues.kalshi.client import KalshiREST

FIX = Path(__file__).parent / "fixtures" / "live"
LIVE = json.loads((FIX / "kalshi_live_UTAPOR.json").read_text())["live_data"]
PBP = json.loads((FIX / "kalshi_pbp_UTAPOR.json").read_text())
AVDIJA = "0a9e0587-c565-41cc-93bd-74e1d1b1d375"
UTA_ID = "6f60dfb1-fda1-423f-b76f-67e9d24b9644"
POR_ID = "2229b01e-68eb-46ad-adf4-71a9533c84fc"
MS_ID = "843a0cd8-55ea-599d-8b82-5d86b9d274e8"

PROP = {
    "ticker": "KXNBAREB-26DEC03UTAPOR-UTADPETERSON22-6", "event_ticker": "KXNBAREB-26DEC03UTAPOR",
    "custom_strike": {"basketball_player": "a3b4e61d-102b-460e-820a-63fcc9458650", "basketball_team": UTA_ID},
    "floor_strike": 5.5, "title": "Darryn Peterson: 6+ rebounds", "yes_sub_title": "Darryn Peterson: 6+",
    "status": "active",
}


@pytest.fixture
def store(tmp_path):
    path = tmp_path / "t.sqlite3"
    Store(path).close()
    s = LiveStore(path)
    yield s
    s.close()


def test_game_ticker():
    g = parse_game_ticker("KXNBAGAME-26DEC03UTAPOR")
    assert (g.game_key, g.away, g.home) == ("26DEC03UTAPOR", "UTA", "POR")
    assert parse_game_ticker("KXNBAGAME-26DEC03UTAPOR-POR") is None


def test_parse_live_box():
    st = parse_live(LIVE)
    assert (st.away_score, st.home_score, st.period, st.status) == (109, 118, 4, "closed")
    assert is_final(st.status)
    assert st.src_event_ms == 1796362161000
    a = st.player_stats[AVDIJA]
    assert (a["points"], a["rebounds"], a["assists"], a["threes"], a["minutes"], a["pra"]) == (27, 8, 10, 3, 33, 45)
    assert stat_value(a, "double_double") == 1 and stat_value(a, "triple_double") == 0
    # players who never checked in still get a zero line
    assert all(v["points"] >= 0 for v in st.player_stats.values())


@pytest.mark.parametrize("desc,who", [
    ("T.Camara makes a two-point shot (D.Avdija assists).", "T.Camara"),
    ("Defensive rebound by S.Cissoko.", "S.Cissoko"),
    ("Shooting foul on J.Morant.", "J.Morant"),
    ("J.Okogie turnover, stolen by S.Cissoko.", "J.Okogie"),
    ("Personal foul on J.Jackson Jr..", "J.Jackson Jr."),
    ("J.Jackson Jr. makes free throw.", "J.Jackson Jr."),
    ("UTA misses a three-point shot (blocked by D.Clingan).", None),
    ("Official timeout.", None),
    ("Team offensive rebound.", None),
])
def test_actor(desc, who):
    assert actor(desc) == who


def test_parse_pbp():
    plays = parse_pbp(PBP)
    assert len(plays) == sum(len(p["events"]) for p in PBP["pbp"]["periods"])
    seqs = [p.seq for p in plays]
    assert seqs == sorted(seqs)
    assert all(p.wall_ms and p.play_id.startswith("txodds:") for p in plays)
    assert {p.period for p in plays} == {1, 2, 3, 4}


def test_prop_market():
    p = parse_prop_market(PROP, "KXNBAREB")
    assert (p.stat, p.line, p.player_name, p.player_id) == ("rebounds", 6, "Darryn Peterson", PROP["custom_strike"]["basketball_player"])
    assert parse_prop_market(PROP, "KXNBAREBPROT").stat == "rebounds"
    dd = dict(PROP, floor_strike=None, title="Deni Avdija: Double Double", yes_sub_title="Deni Avdija: Double Double")
    assert parse_prop_market(dd, "KXNBA2D").line == 1
    assert parse_prop_market(PROP, "KXNBAGAME") is None


def test_store_dedup_and_changes(store):
    st = parse_live(LIVE)
    store.upsert_game(sport="nba", game_key="26DEC03UTAPOR", event_ticker="KXNBAGAME-26DEC03UTAPOR",
                      away="UTA", home="POR", milestone_id=MS_ID, away_team_id=UTA_ID, home_team_id=POR_ID,
                      start_ms=1)
    assert store.record_state("26DEC03UTAPOR", "kalshi", st, 1000, final=True)
    assert not store.record_state("26DEC03UTAPOR", "kalshi", st, 2000, final=True)
    g = store.games()[0]
    assert (g["away_score"], g["home_score"], g["final_ms"]) == (109, 118, 1000)

    n1 = store.record_stats("kalshi", "26DEC03UTAPOR", st.player_stats, 1000)
    assert n1 > 0
    assert store.record_stats("kalshi", "26DEC03UTAPOR", st.player_stats, 2000) == 0
    bumped = dict(st.player_stats)
    bumped[AVDIJA] = dict(bumped[AVDIJA], rebounds=9, pra=46)
    assert store.record_stats("kalshi", "26DEC03UTAPOR", bumped, 3000) == 2
    rows = store.conn.execute("SELECT stat, old, new FROM live_stat_changes WHERE recv_ms=3000 ORDER BY stat").fetchall()
    assert [tuple(r) for r in rows] == [("pra", 45, 46), ("rebounds", 8, 9)]

    # a restarted service doesn't re-log unchanged lines
    store2 = LiveStore(store.conn.execute("PRAGMA database_list").fetchone()[2])
    assert store2.record_stats("kalshi", "26DEC03UTAPOR", bumped, 4000) == 0
    store2.close()

    p = parse_prop_market(dict(PROP, custom_strike={"basketball_player": AVDIJA, "basketball_team": POR_ID},
                               floor_strike=9.5), "KXNBAREB")
    store.upsert_props("26DEC03UTAPOR", [p])
    r = store.conn.execute("SELECT current, line, period FROM live_prop_progress").fetchone()
    assert tuple(r) == (9, 10, 4)


def test_store_plays(store):
    plays = parse_pbp(PBP)
    team_of = {UTA_ID: "UTA", POR_ID: "POR"}
    assert store.record_plays("kalshi", "G", plays, 1000, team_of) == len(plays)
    assert store.record_plays("kalshi", "G", plays, 2000, team_of) == 0
    plays[0].description = "corrected"
    assert store.record_plays("kalshi", "G", plays, 3000, team_of) == 0
    r = store.conn.execute("SELECT description, recv_ms, revised_ms FROM live_plays WHERE play_id=?",
                           (plays[0].play_id,)).fetchone()
    assert tuple(r) == ("corrected", 1000, 3000)
    assert {t for (t,) in store.conn.execute("SELECT DISTINCT team FROM live_plays")} <= {"UTA", "POR", None}


def test_espn_cross_check_matches_kalshi():
    """Wolves at Blazers, 2026-12-01: ESPN and Kalshi agree except one assist
    (Kalshi settled 'Jrue Holiday 8+ assists' YES, so ESPN's 8 was right)."""
    data = json.loads((FIX / "espn_summary_401910074.json").read_text())
    kal = parse_live(json.loads((FIX / "kalshi_live_MINPOR.json").read_text())["live_data"])
    names = json.loads((FIX / "kalshi_names_MINPOR.json").read_text())
    rows = espn.summary_box(data)
    match = espn.match_players(rows, {pid: (n, None) for pid, n in names.items()})
    assert len(match) == len(rows) >= 18
    diffs = []
    for r in rows:
        k = kal.player_stats[match[r["espn_id"]]]
        for stat in ("points", "rebounds", "assists", "threes", "steals", "blocks"):
            if k[stat] != r["line"][stat]:
                diffs.append((r["name"], stat, k[stat], r["line"][stat]))
    assert diffs == [("Jrue Holiday", "assists", 7, 8)]
    s = espn.summary_state(data)
    assert (s["status"], s["away_score"], s["home_score"]) == ("post", 113, 104)
    plays = espn.summary_plays(data, espn.espn_team_ids(data))
    assert plays and plays[0].wall_ms and all("\n" not in (p.description or "") for p in plays)


def _mock_rest(handler) -> KalshiREST:
    rest = KalshiREST("https://kalshi.test/trade-api/v2", None, max_rps=1000)
    rest.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return rest


async def test_feed_poll_end_to_end(store, tmp_path):
    seen = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req.url.path)
        if req.url.path.endswith("/live_data/batch"):
            assert req.url.params.get_list("milestone_ids") == [MS_ID]
            assert req.url.params["include_player_stats"] == "true"
            return httpx.Response(200, json={"live_datas": [LIVE]})
        if req.url.path.endswith("/game_stats"):
            return httpx.Response(200, json=PBP)
        if "/structured_targets/" in req.url.path:
            return httpx.Response(200, json={"structured_target": {"name": "Some Player", "details": {"team_id": POR_ID}}})
        return httpx.Response(404, json={})

    feed = LiveFeed(Settings(db_path=tmp_path / "x"), store, rest=_mock_rest(handler),
                    http=httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(404))))
    store.upsert_game(sport="nba", game_key="26DEC03UTAPOR", event_ticker="KXNBAGAME-26DEC03UTAPOR",
                      away="UTA", home="POR", milestone_id=MS_ID, away_team_id=UTA_ID, home_team_id=POR_ID,
                      start_ms=1)
    games = feed.active_games(now=2)
    assert [g["game_key"] for g in games] == ["26DEC03UTAPOR"]
    await feed.poll_live(games)
    await asyncio.sleep(0.1)  # let the play-by-play and name lookups finish
    c = store.counts()
    assert c["live_plays"] == len(parse_pbp(PBP))
    assert c["live_player_stats"] == len(LIVE["details"]["player_stats"])
    assert store.conn.execute("SELECT COUNT(*) FROM live_player_stats WHERE player_name IS NULL").fetchone()[0] == 0
    # second poll with the same last play id: no new play-by-play fetch
    n_pbp = sum(p.endswith("/game_stats") for p in seen)
    await feed.poll_live(games)
    await asyncio.sleep(0.05)
    assert sum(p.endswith("/game_stats") for p in seen) == n_pbp == 1
    # a game that went final over 45 minutes ago is no longer polled
    final_ms = store.games()[0]["final_ms"]
    assert feed.active_games(now=final_ms + 46 * 60_000) == []
    await feed.close()


def test_latency_reports(store):
    conn = store.conn
    store.upsert_game(sport="nba", game_key="G", event_ticker="KXNBAGAME-G", away="UTA", home="POR",
                      milestone_id="m", start_ms=1_000_000)
    base = 1_000_000
    conn.execute("INSERT INTO live_plays (source, game_key, play_id, seq, event_type, away_score, home_score, wall_ms, recv_ms) "
                 "VALUES ('kalshi','G','p0',0,'opentip',0,0,?,?)", (base, base))
    for i in range(1, 11):
        wall = base + i * 60_000
        conn.execute("INSERT INTO live_plays (source, game_key, play_id, seq, event_type, away_score, home_score, wall_ms, recv_ms) "
                     "VALUES ('kalshi','G',?,?,'twopointmade',0,?,?,?)", (f"p{i}", i, 2 * i, wall, wall + 3000))
        # home scores; price jumps 1 s after the provider timestamp, before we receive it
        conn.executemany("INSERT INTO trades (venue, trade_id, ticker, ts_ms, yes_price, count) VALUES ('kalshi',?,?,?,?,1)",
                         [(f"t{i}{j}", "KXNBAGAME-G-POR", wall + off, 0.40 + 0.01 * (i - 1) + (0.01 if off > 0 else 0))
                          for j, off in enumerate(range(-20_000, 30_001, 500))])
    lag = feed_lag(conn, 0)
    assert lag["n"] == 10 and lag["median"] == 3.0
    mr = market_reaction(conn, 0)
    assert mr["n"] == 10
    assert mr["received"][0] == pytest.approx(1.0)
    assert mr["provider"][-1] == pytest.approx(0.0)
