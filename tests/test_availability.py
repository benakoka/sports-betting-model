import sqlite3

import pandas as pd

from sbm.modeling.nba import availability as AV
from sbm.modeling.nba import prop_pipeline as PP
from sbm.news.models import NewsEvent
from sbm.news.store import NewsStore

# MEM (29) at POR (22), 2026-12-05 ET
TIP = pd.Timestamp("2026-12-06 03:00", tz="UTC")
GAMES = pd.DataFrame({"game_id": [401], "home_id": [22], "away_id": [29], "tip_utc": [TIP], "season": [2027]})
ROSTERS = pd.DataFrame({
    "athlete_id": [1, 2, 3, 4, 5, 6, 11, 12, 13],
    "team_id": [29, 29, 29, 29, 29, 29, 22, 22, 22],
    "athlete_display_name": ["Ja Morant", "Jaren Jackson Jr.", "Desmond Bane", "Zach Edey",
                             "Santi Aldama", "Scotty Pippen Jr.", "Deni Avdija", "Scoot Henderson",
                             "Donovan Clingan"],
})


def ev(source, team, player, status, key, matchup="MEM@POR", date="2026-12-05", kind="injury"):
    return NewsEvent(sport="nba", source=source, kind=kind, detected_ms=1, team=team, player=player,
                     status=status, event_key=key, matchup=matchup, game_date=date)


def make_db(tmp_path, events):
    path = tmp_path / "sbm.db"
    st = NewsStore(path)
    st.insert_events(events)
    st.close()
    return path


def test_injury_report_and_lineups(tmp_path):
    k = "2026-12-05|MEM@POR|{}|{}"
    events = [
        ev("nba_injury_report", "POR", "Deni Avdija", "questionable", k.format("POR", "Deni Avdija")),
        ev("nba_injury_report", "POR", "Deni Avdija", "out", k.format("POR", "Deni Avdija")),  # later
        ev("nba_injury_report", "MEM", "Jaren Jackson Jr.", "doubtful", k.format("MEM", "Jaren Jackson Jr.")),
        ev("nba_injury_report", "MEM", "Zach Edey", "out", k.format("MEM", "Zach Edey")),
        ev("nba_injury_report", "MEM", "Zach Edey", "removed", k.format("MEM", "Zach Edey")),  # cleared
        ev("nba_injury_report", "MEM", "Ja Morant", "questionable", k.format("MEM", "Ja Morant")),
        ev("nba_injury_report", "MEM", "Some Two-Way", "out", k.format("MEM", "Some Two-Way")),
        ev("nba_lineups", "MEM", "Scotty Pippen Jr.", "inactive", "401|99", kind="lineup"),
        ev("nba_injury_report", "BOS", "Other Guy", "out", "2026-12-05|BOS@NYK|BOS|Other Guy",
           matchup="BOS@NYK"),
    ]
    av = AV.load_availability(make_db(tmp_path, events), GAMES, ROSTERS)
    mem, por = av[(401, 29)], av[(401, 22)]
    assert mem.report_in and por.report_in
    assert por.sits == {11}                     # latest status wins
    assert mem.sits == {2, 6}                   # doubtful + lineup inactive; Edey cleared; Ja questionable plays
    assert mem.statuses[1] == "questionable"
    assert mem.unmatched == ["Some Two-Way"]
    assert not mem.lineup_known


def test_team_not_submitted_falls_back(tmp_path):
    events = [
        ev("nba_injury_report", "MEM", None, "not_submitted", "2026-12-05|MEM@POR|MEM|__team__",
           kind="team_report"),
        ev("nba_injury_report", "POR", "Deni Avdija", "out", "2026-12-05|MEM@POR|POR|Deni Avdija"),
    ]
    av = AV.load_availability(make_db(tmp_path, events), GAMES, ROSTERS)
    assert (401, 29) not in av                  # MEM hasn't filed yet: no information
    assert av[(401, 22)].sits == {11}


def test_team_with_no_injuries_counts_as_in(tmp_path):
    events = [ev("nba_injury_report", "POR", "Deni Avdija", "out", "2026-12-05|MEM@POR|POR|Deni Avdija")]
    av = AV.load_availability(make_db(tmp_path, events), GAMES, ROSTERS)
    assert av[(401, 29)].report_in and av[(401, 29)].sits == set()


def test_starting_lineup_overrides_out(tmp_path):
    events = [ev("nba_injury_report", "POR", "Deni Avdija", "out", "2026-12-05|MEM@POR|POR|Deni Avdija")]
    events += [ev("nba_lineups", "POR", n, "starting", f"401|{i}", kind="lineup")
               for i, n in enumerate(["Deni Avdija", "Scoot Henderson", "Donovan Clingan", "A B", "C D"])]
    av = AV.load_availability(make_db(tmp_path, events), GAMES, ROSTERS)
    por = av[(401, 22)]
    assert por.sits == set() and por.starters == {11, 12, 13}


def test_no_news_tables(tmp_path):
    path = tmp_path / "empty.db"
    sqlite3.connect(path).close()
    assert AV.load_availability(path, GAMES, ROSTERS) == {}


def _box():
    rows = []
    # last MEM game: Ja sat, Jackson started; last POR game: everyone played
    for aid, tid, name, played, starter in [
        (1, 29, "Ja Morant", False, False), (2, 29, "Jaren Jackson Jr.", True, True),
        (3, 29, "Desmond Bane", True, True), (11, 22, "Deni Avdija", True, True),
        (12, 22, "Scoot Henderson", True, False),
    ]:
        rows.append({"game_id": 300 if tid == 29 else 301, "team_id": tid, "athlete_id": aid,
                     "athlete_display_name": name, "athlete_jersey": "1", "athlete_position_abbreviation": "G",
                     "tip_utc": pd.Timestamp("2026-12-03", tz="UTC"), "played": played, "starter": starter})
    return pd.DataFrame(rows)


def test_upcoming_rows_use_report():
    box = _box()
    a = AV.TeamAvailability(report_in=True, sits={2})
    up = PP.upcoming_player_rows(box, GAMES, {(401, 29): a}).set_index("athlete_id")
    # MEM has a report: Ja sat last game and nothing says he's back -> still out
    # (a healthy scratch is never on the report); Jackson (doubtful) sits
    assert not up.loc[1, "played"] and not up.loc[2, "played"] and up.loc[3, "played"]
    assert not up.loc[2, "starter"]
    # POR has no report: same as last game
    assert up.loc[11, "played"] and up.loc[11, "starter"] and up.loc[11, "avail_source"] == "last_game"


def test_upcoming_rows_without_report_repeat_last_game():
    up = PP.upcoming_player_rows(_box(), GAMES).set_index("athlete_id")
    assert not up.loc[1, "played"]  # Ja sat last game and nothing says he's back
    assert up.loc[2, "played"]


def test_returning_player_listed_in_lineup_gets_a_row():
    """A player who missed the team's last game isn't in its box score; when
    tonight's lineup lists him he must be priced and counted as playing."""
    box = _box()
    old = {"game_id": 200, "team_id": 22, "athlete_id": 13, "athlete_display_name": "Donovan Clingan",
           "athlete_jersey": "23", "athlete_position_abbreviation": "C",
           "tip_utc": pd.Timestamp("2026-11-28", tz="UTC"), "played": True, "starter": True}
    box = pd.concat([box, pd.DataFrame([old])], ignore_index=True)
    a = AV.TeamAvailability(report_in=True, lineup_known=True, starters={11, 13, 12}, listed={11, 12, 13})
    up = PP.upcoming_player_rows(box, GAMES, {(401, 22): a}).set_index("athlete_id")
    assert 13 in up.index and up.loc[13, "played"] and up.loc[13, "starter"]
    assert up.loc[13, "team_id"] == 22 and up.loc[13, "athlete_position_abbreviation"] == "C"
    # not listed tonight -> still left out
    a2 = AV.TeamAvailability(report_in=True)
    up2 = PP.upcoming_player_rows(box, GAMES, {(401, 22): a2})
    assert 13 not in set(up2.athlete_id)


def test_season_roster_matches_players_missing_from_last_box(tmp_path):
    box = pd.DataFrame({
        "athlete_id": [1, 1, 2], "team_id": [29, 29, 29], "season": [2027, 2027, 2027],
        "athlete_display_name": ["Ja Morant", "Ja Morant", "Zach Edey"],
        "tip_utc": pd.to_datetime(["2026-11-01", "2026-11-03", "2026-12-01"], utc=True)})
    r = AV.season_rosters(box)
    assert set(r.athlete_id) == {1, 2}
    events = [ev("nba_lineups", "MEM", "Ja Morant", "bench", "401|1", kind="lineup"),
              ev("nba_injury_report", "MEM", "Zach Edey", "out", "2026-12-05|MEM@POR|MEM|Zach Edey")]
    av = AV.load_availability(make_db(tmp_path, events), GAMES, r)
    assert av[(401, 29)].listed == {1} and av[(401, 29)].sits == {2}


def test_player_absent_from_last_box_sits_unless_listed():
    box = _box()
    synth = {"game_id": 301, "team_id": 22, "athlete_id": 13, "athlete_display_name": "Donovan Clingan",
             "athlete_jersey": "23", "athlete_position_abbreviation": "C",
             "tip_utc": pd.Timestamp("2026-12-03", tz="UTC"), "played": False, "starter": False, "synth": True}
    box["synth"] = False
    box = pd.concat([box, pd.DataFrame([synth])], ignore_index=True)
    # report in, he isn't on it, lineups not posted: unexplained absence last game -> still out
    up = PP.upcoming_player_rows(box, GAMES, {(401, 22): AV.TeamAvailability(report_in=True)}).set_index("athlete_id")
    assert not up.loc[13, "played"] and up.loc[11, "played"]
    # lineup lists him (bench) -> plays, even with no injury report yet
    a = AV.TeamAvailability(listed={13})
    up = PP.upcoming_player_rows(box, GAMES, {(401, 22): a}).set_index("athlete_id")
    assert up.loc[13, "played"]


def test_add_missing_absences():
    from sbm.modeling.nba import props as P
    rows = []
    for i, gid in enumerate([1, 2, 3]):
        for aid in ([10, 11] if gid != 2 else [10]):  # 11 has no row in game 2
            rows.append({"game_id": gid, "team_id": 5, "athlete_id": aid, "athlete_display_name": f"P{aid}",
                         "athlete_jersey": "1", "athlete_position_abbreviation": "G",
                         "tip_utc": pd.Timestamp("2026-11-01", tz="UTC") + pd.Timedelta(days=i),
                         "season": 2027, "season_type": 2, "opponent_team_id": 6, "home_away": "home",
                         "is_home": 1, "minutes": 20.0, "played": True, "starter": True,
                         **{c: 1.0 for c in P.BASE_STATS}})
    out = P.add_missing_absences(pd.DataFrame(rows))
    s = out[out.synth]
    assert list(zip(s.game_id, s.athlete_id)) == [(2, 11)]
    assert not s.played.iloc[0] and s.minutes.iloc[0] == 0 and s.athlete_display_name.iloc[0] == "P11"
def test_sat_last_game_needs_positive_evidence_to_return():
    box = _box()
    box["reason"] = None
    box.loc[box.athlete_id == 1, "reason"] = "COACH'S DECISION"
    rep = lambda **k: {(401, 29): AV.TeamAvailability(report_in=True, **k)}  # noqa: E731
    played = lambda av: PP.upcoming_player_rows(box, GAMES, av).set_index("athlete_id").loc[1, "played"]  # noqa: E731
    assert not played(rep())                                  # not on report: healthy scratch stays out
    assert not played(rep(listed={1}))                        # active bench after a coach's decision: still out
    assert played(rep(starters={1}, listed={1}))              # starting tonight
    assert played(rep(statuses={1: "probable"}))              # cleared on the report
    box.loc[box.athlete_id == 1, "reason"] = "LEFT ANKLE SPRAIN"
    assert played(rep(listed={1}))                            # back from injury, active tonight


def test_blank_confirmed_lineup_keeps_expected_starters():
    import pandas as pd
    from sbm.modeling.nba.availability import blank_fix
    lu = pd.DataFrame({"team": ["OKC"] * 7 + ["LAL"] * 6,
                       "status": ["bench"] * 7 + ["starting"] * 5 + ["bench"],
                       "prev_status": ["starting"] * 5 + ["bench", None] + ["bench"] * 6})
    out = blank_fix(lu)
    assert (out[out.team == "OKC"].status == "starting").sum() == 5
    assert out[out.team == "LAL"].status.tolist() == lu[lu.team == "LAL"].status.tolist()
