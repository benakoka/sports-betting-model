"""A realistic fake database for previewing and testing the phone app.

`sbm dashboard --demo` builds one in a temp folder and serves it, so every
screen (live games, finals, upcoming games, props, news, the paper account)
can be checked without the server. Nothing here talks to Kalshi.
"""

from __future__ import annotations

import json
import random
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ..models import BookSnapshot, Market
from ..storage import Store

H = 3_600_000
ROSTERS = {
    "LAL": [("LeBron James", "F"), ("Luka Doncic", "G"), ("Austin Reaves", "G"), ("Rui Hachimura", "F"), ("Deandre Ayton", "C"), ("Marcus Smart", "G"), ("Jaxson Hayes", "C")],
    "BOS": [("Jayson Tatum", "F"), ("Jaylen Brown", "G"), ("Derrick White", "G"), ("Payton Pritchard", "G"), ("Kristaps Porzingis", "C"), ("Sam Hauser", "F"), ("Luke Kornet", "C")],
    "DEN": [("Nikola Jokic", "C"), ("Jamal Murray", "G"), ("Michael Porter Jr.", "F"), ("Aaron Gordon", "F"), ("Christian Braun", "G"), ("Russell Westbrook", "G")],
    "GSW": [("Stephen Curry", "G"), ("Jimmy Butler", "F"), ("Draymond Green", "F"), ("Brandin Podziemski", "G"), ("Jonathan Kuminga", "F"), ("Buddy Hield", "G")],
    "NYK": [("Jalen Brunson", "G"), ("Karl-Anthony Towns", "C"), ("OG Anunoby", "F"), ("Mikal Bridges", "F"), ("Josh Hart", "G"), ("Mitchell Robinson", "C")],
    "MIA": [("Bam Adebayo", "C"), ("Tyler Herro", "G"), ("Andrew Wiggins", "F"), ("Terry Rozier", "G"), ("Jaime Jaquez Jr.", "F"), ("Kel'el Ware", "C")],
    "OKC": [("Shai Gilgeous-Alexander", "G"), ("Jalen Williams", "F"), ("Chet Holmgren", "C"), ("Luguentz Dort", "G"), ("Isaiah Hartenstein", "C"), ("Alex Caruso", "G")],
    "PHX": [("Devin Booker", "G"), ("Kevin Durant", "F"), ("Bradley Beal", "G"), ("Grayson Allen", "G"), ("Nick Richards", "C"), ("Royce O'Neale", "F")],
    "MIL": [("Giannis Antetokounmpo", "F"), ("Damian Lillard", "G"), ("Brook Lopez", "C"), ("Bobby Portis", "F"), ("Kyle Kuzma", "F"), ("Gary Trent Jr.", "G")],
    "CLE": [("Donovan Mitchell", "G"), ("Darius Garland", "G"), ("Evan Mobley", "F"), ("Jarrett Allen", "C"), ("De'Andre Hunter", "F"), ("Max Strus", "G")],
    "DAL": [("Kyrie Irving", "G"), ("Anthony Davis", "F"), ("Klay Thompson", "G"), ("PJ Washington", "F"), ("Dereck Lively II", "C"), ("Naji Marshall", "F")],
    "MIN": [("Anthony Edwards", "G"), ("Julius Randle", "F"), ("Rudy Gobert", "C"), ("Mike Conley", "G"), ("Jaden McDaniels", "F"), ("Naz Reid", "C")],
}
STATS = ("points", "rebounds", "assists", "threes")
SERIES = {"points": "KXNBAPTS", "rebounds": "KXNBAREB", "assists": "KXNBAAST", "threes": "KXNBA3PT"}


def _key(ms: int, away: str, home: str) -> str:
    d = datetime.fromtimestamp(ms / 1000, timezone.utc) - timedelta(hours=5)  # Kalshi dates are ET
    return d.strftime("%y%b%d").upper() + away + home


def build(path: Path, seed: int = 7) -> dict:
    """Write the fake database. Returns {"prices": {ticker: market}} for PropPrices."""
    rnd = random.Random(seed)
    path = Path(path)
    now = int(datetime.now(timezone.utc).timestamp() * 1000)
    st = Store(path)
    con = st.conn
    from ..live.store import LiveStore
    ls = LiveStore(path)
    lc = ls.conn
    # (away, home, tip offset h, state)
    sched = [("DEN", "GSW", -26, "final"), ("NYK", "MIA", -25, "final"),
             ("LAL", "BOS", -1.6, "live"), ("OKC", "PHX", -0.7, "live"),
             ("MIL", "CLE", 2.5, "pre"), ("DAL", "MIN", 3.5, "pre"),
             ("BOS", "NYK", 26, "pre"), ("GSW", "LAL", 27, "pre"), ("MIA", "OKC", 28, "pre")]
    markets, snaps, prices = [], [], {}
    pid_n = 0
    games = []
    for away, home, off, state in sched:
        tip = now + int(off * H)
        key = _key(tip, away, home)
        games.append((key, away, home, tip, state))
        ev = f"KXNBAGAME-{key}"
        p_home = rnd.uniform(.3, .75)
        for code, p in ((away, 1 - p_home), (home, p_home)):
            t = f"{ev}-{code}"
            markets.append(Market(venue="kalshi", ticker=t, sport="nba", series_ticker="KXNBAGAME", event_ticker=ev,
                                  title=f"{away} at {home} Winner?", status="active", market_kind="game",
                                  yes_sub_title=code, occurrence_time=datetime.fromtimestamp((tip + 2.5 * H) / 1000, timezone.utc)))
            if state == "final":
                continue
            for i in range(30):
                m = min(.97, max(.03, p + rnd.uniform(-.06, .06) * (i / 30)))
                b = round(m - .01, 2)
                snaps.append(BookSnapshot(venue="kalshi", ticker=t, ts=datetime.fromtimestamp((now - (30 - i) * 20 * 60_000) / 1000, timezone.utc),
                                          yes_bids=[(b, 100)], no_bids=[(round(1 - b - .02, 2), 100)], source="ws_snapshot"))
        tot = rnd.choice([221.5, 226.5, 231.5])
        tt = f"KXNBATOTAL-{key}-{int(tot)}"
        markets.append(Market(venue="kalshi", ticker=tt, sport="nba", series_ticker="KXNBATOTAL", event_ticker=f"KXNBATOTAL-{key}",
                              title="Total points", status="active", market_kind="total", yes_sub_title=f"Over {tot} points scored",
                              strike=tot, occurrence_time=datetime.fromtimestamp((tip + 2.5 * H) / 1000, timezone.utc)))
        if state != "final":
            snaps.append(BookSnapshot(venue="kalshi", ticker=tt, ts=datetime.fromtimestamp(now / 1000, timezone.utc),
                                      yes_bids=[(.49, 100)], no_bids=[(.49, 100)], source="ws_snapshot"))
        if state == "pre":
            con.execute("CREATE TABLE IF NOT EXISTS model_predictions (id INTEGER PRIMARY KEY, sport TEXT, model TEXT, model_version TEXT,"
                        " game_id TEXT, tip_ms INTEGER, home_team TEXT, away_team TEXT, p_home REAL, pred_margin REAL, pred_total REAL,"
                        " kalshi_event TEXT, kalshi_home_ticker TEXT, kalshi_away_ticker TEXT, features_json TEXT, created_ms INTEGER)")
            con.execute("INSERT INTO model_predictions (sport, model, model_version, game_id, tip_ms, p_home, pred_margin, pred_total,"
                        " kalshi_event, kalshi_home_ticker, kalshi_away_ticker, features_json, created_ms) VALUES"
                        " ('nba','elo','1',?,?,?,3,?,?,?,?,'{}',?)",
                        (key, tip, min(.95, p_home + rnd.choice([-.07, .01, .06])), tot + 2, ev, f"{ev}-{home}", f"{ev}-{away}", now))
        # live feed
        aw = hm = None
        period = clock = None
        if state == "final":
            aw, hm, period, clock = rnd.randint(98, 124), rnd.randint(98, 124), 4, "0:00"
            if aw == hm:
                hm += 3
        elif state == "live":
            period = 3 if off < -1 else 2
            clock = "4:12" if period == 3 else "1:37"
            aw, hm = rnd.randint(55, 80), rnd.randint(55, 80)
        lc.execute("INSERT OR REPLACE INTO live_games (sport, game_key, event_ticker, away, home, start_ms, status, period, clock,"
                   " away_score, home_score, final_ms, updated_ms) VALUES ('nba',?,?,?,?,?,?,?,?,?,?,?,?)",
                   (key, ev, away, home, tip, {"final": "closed", "live": "inprogress", "pre": "scheduled"}[state],
                    period, clock, aw, hm, tip + 150 * 60_000 if state == "final" else None, now))
        frac = {"final": 1.0, "live": .6 if period == 3 else .45, "pre": 0.0}[state]
        plays_seq = 0
        for team in (away, home):
            for i, (name, pos) in enumerate(ROSTERS[team]):
                pid_n += 1
                pid = f"00000000-0000-0000-0000-{pid_n:012d}"
                lc.execute("INSERT OR REPLACE INTO live_players (player_id, name, team, updated_ms) VALUES (?,?,?,?)", (pid, name, team, now))
                star = 1.6 if i < 2 else 1.0 if i < 4 else .55
                base = {"points": 15 * star, "rebounds": (9 if pos == "C" else 5) * star ** .5, "assists": (6 if pos == "G" else 3) * star ** .5, "threes": 2 * star}
                if frac:
                    cur = {k: int(round(v * frac * rnd.uniform(.5, 1.5))) for k, v in base.items()}
                    fga = max(cur["points"] // 2, 1) + rnd.randint(0, 6)
                    lc.execute("INSERT OR REPLACE INTO live_player_stats (source, game_key, player_id, player_name, team, starter, points, rebounds,"
                               " assists, threes, threes_att, steals, blocks, turnovers, fouls, fgm, fga, ftm, minutes, pra, updated_ms)"
                               " VALUES ('kalshi',?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                               (key, pid, name, team, int(i < 5), cur["points"], cur["rebounds"], cur["assists"], cur["threes"],
                                cur["threes"] + rnd.randint(0, 4), rnd.randint(0, 2), rnd.randint(0, 2), rnd.randint(0, 3), rnd.randint(0, 4),
                                min(fga, cur["points"] // 2), fga, rnd.randint(0, 5), int(36 * star ** .3 * frac) if i < 6 else 0,
                                cur["points"] + cur["rebounds"] + cur["assists"], now))
                    if i < 4:
                        for _ in range(3):
                            plays_seq += 1
                            first, last = name.split()[0], " ".join(name.split()[1:])
                            kind = rnd.choice(["threepointmade", "twopointmade", "rebound"])
                            desc = {"threepointmade": f"{first[0]}.{last} makes a three-point jump shot ({ROSTERS[team][(i + 1) % 5][0].split()[0][0]}.{ROSTERS[team][(i + 1) % 5][0].split()[-1]} assists).",
                                    "twopointmade": f"{first[0]}.{last} makes a driving layup.",
                                    "rebound": f"{first[0]}.{last} defensive rebound."}[kind]
                            lc.execute("INSERT OR REPLACE INTO live_plays (source, game_key, play_id, seq, period, clock, event_type, team, player,"
                                       " description, away_score, home_score, recv_ms) VALUES ('kalshi',?,?,?,?,?,?,?,?,?,?,?,?)",
                                       (key, f"p{plays_seq}", plays_seq * 7 + i, min(period or 1, 1 + plays_seq % 4), f"{rnd.randint(0, 11)}:{rnd.randint(10, 59)}",
                                        kind, team, f"{first[0]}.{last}", desc, (aw or 0) - rnd.randint(0, 20), (hm or 0) - rnd.randint(0, 20), now))
                if state == "final" or i >= 5:
                    continue
                for stat in STATS:
                    proj = base[stat]
                    for line in sorted({max(1, int(proj) - 4), max(1, int(proj)), int(proj) + 4}):
                        t = f"{SERIES[stat]}-{key}-{pid_n}{stat[:1].upper()}{line}"
                        lc.execute("INSERT OR REPLACE INTO live_prop_lines (ticker, game_key, event_ticker, series, stat, player_id, player_name,"
                                   " line, updated_ms) VALUES (?,?,?,?,?,?,?,?,?)", (t, key, f"{SERIES[stat]}-{key}", SERIES[stat], stat, pid, name, line, now))
                        p = max(.03, min(.97, .5 + (proj - line) / (proj + 4) * 1.4 + rnd.uniform(-.05, .05)))
                        b = round(p - .02, 2)
                        prices[t] = {"ticker": t, "game_key": key, "series": SERIES[stat], "stat": stat, "player_id": pid, "team_id": None,
                                     "player_name": name, "line": line, "bid": b, "ask": round(b + .03, 2), "last": round(p, 2),
                                     "status": "active", "title": f"{name}: {line}+", "ts_ms": now}
    st.upsert_markets(markets)
    st.insert_snapshots(snaps)
    st.set_status(mode="stream", heartbeat_ms=now, started_at_ms=now - 20 * H, tracked_markets=len(markets), counters={"errors": 0},
                  last_event_ms=now - 2000)
    lc.execute("INSERT OR REPLACE INTO live_feed_status (source, last_ok_ms, polls, games_live, updated_ms) VALUES ('kalshi',?,1200,2,?)", (now - 3000, now))
    con.executescript("""
      CREATE TABLE IF NOT EXISTS news_events (id INTEGER PRIMARY KEY, sport TEXT, ts_ms INTEGER, detected_ms INTEGER, source TEXT, team TEXT,
        player TEXT, kind TEXT, status TEXT, prev_status TEXT, headline TEXT, url TEXT, raw_json TEXT, is_baseline INTEGER DEFAULT 0);
      CREATE TABLE IF NOT EXISTS news_sources_status (source TEXT PRIMARY KEY, last_ok_ms INTEGER, last_error TEXT, last_published_ms INTEGER,
        last_change_ms INTEGER, last_error_ms INTEGER, events_total INTEGER);""")
    for i, (team, player, status, prev, head) in enumerate([
            ("CLE", "Darius Garland", "Questionable", "Available", "Garland (toe) questionable vs. Bucks"),
            ("MIL", "Damian Lillard", "Out", "Questionable", "Lillard ruled out with calf tightness"),
            ("MIN", "Rudy Gobert", "Probable", "Questionable", "Gobert (back) upgraded to probable"),
            ("LAL", "Marcus Smart", "Out", "Out", "Smart remains out (finger)")]):
        con.execute("INSERT INTO news_events (sport, ts_ms, detected_ms, source, team, player, kind, status, prev_status, headline, url, raw_json)"
                    " VALUES ('nba',?,?,?,?,?,'injury',?,?,?,?, '{}')",
                    (now - (i * 40 + 5) * 60_000, now - (i * 40 + 4) * 60_000, "nba_injury_report", team, player, status, prev, head, "https://www.nba.com/"))
    con.execute("INSERT OR REPLACE INTO news_sources_status (source, last_ok_ms, events_total) VALUES ('nba_injury_report', ?, 4)", (now - 60_000,))
    lc.commit()
    _paper(con, games, prices, now, rnd)
    con.commit()
    lc.commit()
    st.close()
    return {"prices": prices}


def _paper(con: sqlite3.Connection, games: list, prices: dict, now: int, rnd: random.Random) -> None:
    con.executescript("""
      CREATE TABLE IF NOT EXISTS paper_accounts (id INTEGER PRIMARY KEY, name TEXT, start_cash REAL, cash REAL, status TEXT,
        realized_pnl REAL, fees_paid REAL, halt_reason TEXT, settings_json TEXT, created_ms INTEGER, updated_ms INTEGER, activity TEXT);
      CREATE TABLE IF NOT EXISTS paper_positions (id INTEGER PRIMARY KEY, account_id INTEGER, ticker TEXT, event_ticker TEXT, game_key TEXT,
        market_kind TEXT, strategy TEXT, order_type TEXT, player_id TEXT, player_name TEXT, title TEXT, side TEXT, count INTEGER,
        avg_price REAL, model_p REAL, opened_ms INTEGER, status TEXT, mark_price REAL, closed_ms INTEGER, payout REAL, pnl REAL,
        result TEXT, fees REAL);
      CREATE TABLE IF NOT EXISTS paper_trades (id INTEGER PRIMARY KEY, account_id INTEGER, ts_ms INTEGER, ticker TEXT, event_ticker TEXT,
        game_key TEXT, market_kind TEXT, player_id TEXT, player_name TEXT, side TEXT, action TEXT, count INTEGER, price REAL, fee REAL,
        model_p REAL, market_p REAL, edge REAL, strategy TEXT, order_type TEXT, reason TEXT);
      CREATE TABLE IF NOT EXISTS paper_equity (account_id INTEGER, ts_ms INTEGER, cash REAL, positions_value REAL, equity REAL);
      CREATE TABLE IF NOT EXISTS paper_log (id INTEGER PRIMARY KEY, account_id INTEGER, ts_ms INTEGER, level TEXT, strategy TEXT,
        ticker TEXT, message TEXT);""")
    start = now - 30 * H
    settings = {"max_bet_pct": 0.05, "min_edge": 0.03, "daily_loss_limit": 0.2, "strategies": ["game_model", "prop_model"],
                "manual_orders": "Bet now or Veto on a waiting order, from the app", "cash_out": "Cash out from the app"}
    cash = 100.0
    fees = 0.0
    realized = 0.0
    pos = []
    # settled bets on yesterday's finals
    for key, away, home, tip, state in games[:2]:
        for side_team, won in ((home, rnd.random() < .5), (away, rnd.random() < .5)):
            price = round(rnd.uniform(.35, .65), 2)
            n = rnd.randint(4, 8)
            fee = round(.07 * n * price * (1 - price) + .005, 2)
            pnl = round((1 - price) * n - fee if won else -price * n - fee, 2)
            realized += pnl
            fees += fee
            cash += pnl
            pos.append((f"KXNBAGAME-{key}-{side_team}", key, "game", "game_model", None, None, f"{side_team} to win", "yes", n, price,
                        price + .05, tip - 2 * H, "settled", 1.0 if won else 0.0, tip + 150 * 60_000, n if won else 0, pnl, "yes" if won else "no", fee))
    # open bets on live and upcoming games
    live_props = [p for p in prices.values() if any(g[0] == p["game_key"] and g[4] == "live" for g in games)]
    for p in rnd.sample(live_props, 3):
        price = p["ask"]
        n = rnd.randint(5, 10)
        fee = round(.07 * n * price * (1 - price) + .005, 2)
        cash -= price * n + fee
        fees += fee
        pos.append((p["ticker"], p["game_key"], "prop_" + p["stat"], "prop_model", p["player_id"], p["player_name"],
                    f"{p['player_name']} {p['line']}+ {p['stat']}", "yes", n, price, min(.97, price + .06), now - 2 * H, "open",
                    round((p["bid"] + p["ask"]) / 2, 2), None, None, None, None, fee))
    for key, away, home, tip, state in games[4:5]:
        price = .44
        cash -= price * 9 + .15
        fees += .15
        pos.append((f"KXNBAGAME-{key}-{home}", key, "game", "game_model", None, None, f"{home} to win", "yes", 9, price, .51,
                    now - 40 * 60_000, "open", .45, None, None, None, None, .15))
    con.execute("INSERT INTO paper_accounts (id, name, start_cash, cash, status, realized_pnl, fees_paid, halt_reason, settings_json,"
                " created_ms, updated_ms, activity) VALUES (1, 'Paper $100', 100, ?, 'running', ?, ?, NULL, ?, ?, ?,"
                " 'Watching 452 markets in 4 games. 2 cleared the 3c edge bar after fees; holding 4 bets.')",
                (round(cash, 2), round(realized, 2), round(fees, 2), json.dumps(settings), start, now))
    for i, p in enumerate(pos):
        con.execute("INSERT INTO paper_positions (account_id, ticker, game_key, market_kind, strategy, player_id, player_name, title, side,"
                    " count, avg_price, model_p, opened_ms, status, mark_price, closed_ms, payout, pnl, result, fees, order_type, event_ticker)"
                    " VALUES (1,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'taker',?)", (*p, p[0].rsplit("-", 1)[0]))
        con.execute("INSERT INTO paper_trades (account_id, ts_ms, ticker, game_key, market_kind, player_id, player_name, side, action, count,"
                    " price, fee, model_p, market_p, edge, strategy, order_type, reason) VALUES (1,?,?,?,?,?,?,'yes','buy',?,?,?,?,?,?,?,'taker',?)",
                    (p[11], p[0], p[1], p[2], p[4], p[5], p[8], p[9], p[18], p[10], p[9], round(p[10] - p[9], 3), p[3],
                     f"Model {round(p[10] * 100)}% vs Kalshi {round(p[9] * 100)}c"))
    final = round(cash + sum(p[13] * p[8] for p in pos if p[12] == "open"), 2)
    steps = 30 * 6
    eq = 100.0
    for i in range(steps):
        t = start + i * 10 * 60_000
        eq += rnd.uniform(-.4, .42) + (final - eq) / (steps - i)  # random walk that lands on today's value
        con.execute("INSERT INTO paper_equity VALUES (1, ?, ?, 0, ?)", (t, eq, round(eq, 2)))
    con.execute("INSERT INTO paper_equity VALUES (1, ?, ?, 0, ?)", (now, cash, final))
    con.execute("CREATE TABLE IF NOT EXISTS paper_orders (id INTEGER PRIMARY KEY, account_id INTEGER, ts_ms INTEGER, ticker TEXT, title TEXT,"
                " side TEXT, order_type TEXT, price REAL, count INTEGER, filled INTEGER, status TEXT, status_reason TEXT, expires_ms INTEGER,"
                " strategy TEXT, model_p REAL, market_p REAL, edge REAL, reason TEXT, game_key TEXT, market_kind TEXT, player_name TEXT,"
                " player_id TEXT)")
    key, away, home = games[5][0], games[5][1], games[5][2]
    con.execute("INSERT INTO paper_orders (account_id, ts_ms, ticker, title, side, order_type, price, count, filled, status, expires_ms,"
                " strategy, model_p, market_p, edge, reason, game_key, market_kind) VALUES (1,?,?,?, 'yes','maker',.31,6,2,'resting',?,"
                " 'game_model',.36,.33,.05,'Model 36% vs Kalshi 33c: bidding 31c',?,'game')",
                (now - 15 * 60_000, f"KXNBAGAME-{key}-{away}", f"{away} to win", games[5][3], key))
    # A waiting prop bid, with the player's last five games in the live feed for its bars.
    pre = [p for p in prices.values() if p["game_key"] == key and p["stat"] == "points"]
    if pre:
        p = sorted(pre, key=lambda x: x["line"])[len(pre) // 2]
        con.execute("INSERT INTO paper_orders (account_id, ts_ms, ticker, title, side, order_type, price, count, filled, status,"
                    " expires_ms, strategy, model_p, market_p, edge, reason, game_key, market_kind, player_name, player_id)"
                    " VALUES (1,?,?,?,'yes','maker',?,8,0,'resting',?,'prop_model',?,?,.04,'Model vs Kalshi',?,'prop_points',?,?)",
                    (now - 5 * 60_000, p["ticker"], f"{p['player_name']} {p['line']}+ points", max(.05, round(p["bid"], 2)),
                     games[5][3], min(.95, p["ask"] + .05), p["bid"], key, p["player_name"], p["player_id"]))
        team = next((t for t in (away, home) if any(n == p["player_name"] for n, _ in ROSTERS[t])), away)
        for d, opp in zip(range(9, 1, -2), ["BOS", "LAL", "MIA", "NYK", "PHX"]):
            k = _key(now - d * 24 * H, team, opp)
            con.execute("INSERT OR IGNORE INTO live_games (sport, game_key, event_ticker, away, home, start_ms, status, away_score,"
                        " home_score, final_ms, updated_ms) VALUES ('nba',?,?,?,?,?,'closed',?,?,?,?)",
                        (k, f"KXNBAGAME-{k}", team, opp, now - d * 24 * H, rnd.randint(95, 125), rnd.randint(95, 125),
                         now - d * 24 * H, now))
            con.execute("INSERT OR REPLACE INTO live_player_stats (source, game_key, player_id, player_name, team, points,"
                        " rebounds, assists, threes, minutes, pra, updated_ms) VALUES ('kalshi',?,?,?,?,?,5,4,2,32,?,?)",
                        (k, p["player_id"], p["player_name"], team, (pts := max(0, int(p["line"] + rnd.randint(-7, 7)))),
                         pts + 9, now))
    for i, (lvl, msg) in enumerate([
            ("info", "Bought 9 MIL/CLE home YES at 44c: model 51% vs 44c"),
            ("skip", "Skipped DAL at MIN: edge 1.2% is below 3%"),
            ("skip", "Skipped LeBron James 30+ pts: spread too wide (6c)"),
            ("warn", "Kalshi prices 40 s old for OKC at PHX; waiting"),
            ("info", "Settled DEN at GSW: +$2.31")]):
        con.execute("INSERT INTO paper_log (account_id, ts_ms, level, strategy, message) VALUES (1, ?, ?, 'game_model', ?)",
                    (now - i * 9 * 60_000, lvl, msg))
