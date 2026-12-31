"""Live scores, player props and their Kalshi prices for the phone app.

Reads the live feed's tables (live_games, live_prop_progress, live_players,
live_teams; see sbm.live.store) and adds Kalshi prices for every prop line.
The market logger only records game, spread and total books, so prop prices
come from a small background poller: one public, unauthenticated
`GET /markets?event_ticker=<series>-<game key>` per prop series per game,
slowly (about one call a second), only for games that haven't finished.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import threading
import time
import urllib.request
from pathlib import Path

from . import data
from .teams import NBA_TEAMS, team_info

log = logging.getLogger(__name__)

KALSHI_REST = "https://external-api.kalshi.com/trade-api/v2"
PROP_SERIES = {
    "KXNBAPTS": "points", "KXNBAREB": "rebounds", "KXNBAAST": "assists", "KXNBA3PT": "threes",
    "KXNBASTL": "steals", "KXNBABLK": "blocks", "KXNBAPRA": "pra",
    "KXNBA2D": "double_double", "KXNBA3D": "triple_double",
}
STAT_LABEL = {"points": "pts", "rebounds": "reb", "assists": "ast", "threes": "3PM", "steals": "stl",
              "blocks": "blk", "pra": "PRA", "double_double": "double-double",
              "triple_double": "triple-double"}
_PLAYER_ID = re.compile(r"^[0-9a-f-]{36}$")


def _player_name(m: dict) -> str | None:
    """"Victor Wembanyama: 20+" or, on double-double markets, just "Victor Wembanyama"."""
    for text in (m.get("yes_sub_title"), m.get("title"), m.get("no_sub_title")):
        name = (text or "").split(":")[0].strip()
        if 3 <= len(name) <= 60:
            return name
    return None


def _f(v) -> float | None:
    try:
        return float(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


class PropPrices:
    """In-memory Kalshi prices for prop markets, refreshed in the background."""

    def __init__(self, db_path: Path, cycle_s: float = 60.0, min_gap_s: float = 1.5, fetch=None):
        self.db_path = Path(db_path)
        self.cycle_s = cycle_s
        self.min_gap_s = min_gap_s
        self._fetch = fetch or self._get_json
        self.markets: dict[str, dict] = {}  # ticker -> market summary
        self.last_ok_ms: int | None = None
        self.last_error: str | None = None
        # Kalshi player id -> {"name", "image_url"} for players the live feed hasn't
        # looked up yet (it only starts 4 h before tip), so cards always have a
        # name and headshot as soon as a prop is listed.
        # Saved to disk so a restart (every deploy restarts the dashboard) doesn't
        # wipe them and leave cards without photos until the next lookup round.
        self._players_path = self.db_path.parent / "player_lookups.json"
        self.players: dict[str, dict] = self._load_players()
        self._player_failed: dict[str, float] = {}
        self._players_lock = threading.Lock()
        self._stop = threading.Event()

    @staticmethod
    def _get_json(url: str) -> dict:
        req = urllib.request.Request(url, headers={"User-Agent": "sbm-dashboard/0.1"})
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.load(r)

    def games_to_price(self) -> list[str]:
        """Game keys that haven't finished, from tip-off 30 h ahead back to 4 h ago."""
        now = data.now_ms()
        try:
            con = data.connect_ro(self.db_path)
        except sqlite3.Error:
            return []
        try:
            if not data.table_exists(con, "live_games"):
                return []
            rows = con.execute(
                "SELECT game_key FROM live_games WHERE start_ms BETWEEN ? AND ?"
                " AND COALESCE(status, '') NOT IN ('closed', 'final', 'complete') ORDER BY start_ms",
                (now - 4 * 3_600_000, now + 30 * 3_600_000)).fetchall()
            return [r[0] for r in rows]
        finally:
            con.close()

    def refresh_game(self, game_key: str) -> None:
        for series, stat in PROP_SERIES.items():
            if self._stop.is_set():
                return
            url = f"{KALSHI_REST}/markets?event_ticker={series}-{game_key}&limit=200"
            try:
                payload = self._fetch(url)
            except Exception as e:  # keep the last prices on any error
                self.last_error = f"{type(e).__name__}: {e}"
                log.info("Prop price fetch failed %s: %s", url, e)
                time.sleep(15 if "429" in str(e) else self.min_gap_s * 3)
                continue
            now = data.now_ms()
            for m in payload.get("markets", []):
                cs = m.get("custom_strike") or {}
                title = m.get("title") or ""
                name = _player_name(m)
                strike = _f(m.get("floor_strike"))
                self.markets[m["ticker"]] = {
                    "ticker": m["ticker"], "game_key": game_key, "series": series, "stat": stat,
                    "player_id": cs.get("basketball_player"), "team_id": cs.get("basketball_team"),
                    "player_name": name,
                    "line": int(strike + 0.5) if strike is not None else None,
                    "bid": _f(m.get("yes_bid_dollars")), "ask": _f(m.get("yes_ask_dollars")),
                    "last": _f(m.get("last_price_dollars")), "status": m.get("status"),
                    "title": title, "ts_ms": now,
                }
            self.last_ok_ms = now
            self.last_error = None
            time.sleep(self.min_gap_s)
        self.lookup_players(game_key)

    def _known_players(self) -> set[str]:
        """Player ids the live feed already has a headshot for."""
        try:
            con = data.connect_ro(self.db_path)
        except sqlite3.Error:
            return set()
        try:
            if not data.table_exists(con, "live_players"):
                return set()
            return {r[0] for r in con.execute(
                "SELECT player_id FROM live_players WHERE image_url IS NOT NULL AND name IS NOT NULL")}
        finally:
            con.close()

    def _load_players(self) -> dict[str, dict]:
        try:
            d = json.loads(self._players_path.read_text())
            return {k: v for k, v in d.items() if isinstance(v, dict)} if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save_players(self) -> None:
        try:
            tmp = self._players_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.players))
            tmp.replace(self._players_path)
        except OSError as e:
            log.info("Could not save player lookups: %s", e)

    def lookup_player(self, pid: str, retry_after_s: float = 600) -> dict | None:
        """Name and headshot URL for one Kalshi player id (cached, saved to disk)."""
        if pid in self.players:
            return self.players[pid]
        if not _PLAYER_ID.match(pid or "") or time.time() - self._player_failed.get(pid, 0) < retry_after_s:
            return None
        try:
            st = self._fetch(f"{KALSHI_REST}/structured_targets/{pid}").get("structured_target") or {}
        except Exception as e:
            log.info("Player lookup %s failed: %s", pid, e)
            self._player_failed[pid] = time.time()
            return None
        d = st.get("details") or {}
        name = st.get("name") or " ".join(x for x in (d.get("first_name"), d.get("last_name")) if x) or None
        info = {"name": name, "image_url": d.get("image_url")}
        with self._players_lock:
            self.players[pid] = info
            self._save_players()
        return info

    def lookup_players(self, game_key: str, limit: int = 60) -> None:
        known = self._known_players()
        ids = {m["player_id"] for m in list(self.markets.values())
               if m["game_key"] == game_key and m.get("player_id")}
        todo = [pid for pid in sorted(ids) if pid not in known and pid not in self.players]
        for pid in todo[:limit]:
            if self._stop.is_set():
                return
            ok = self.lookup_player(pid)
            time.sleep(self.min_gap_s if ok else self.min_gap_s * 3)

    def start(self) -> None:
        def loop() -> None:
            while not self._stop.is_set():
                started = time.time()
                for key in self.games_to_price():
                    self.refresh_game(key)
                self._stop.wait(max(5.0, self.cycle_s - (time.time() - started)))

        threading.Thread(target=loop, name="prop-prices", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()


# -- reads -----------------------------------------------------------------------


GAME_MAX_MS = 8 * 3_600_000  # no game runs this long after tip-off


def live_games(con: sqlite3.Connection) -> dict[str, dict]:
    if not data.table_exists(con, "live_games"):
        return {}
    cols = ("game_key", "status", "period", "clock", "away_score", "home_score", "possession",
            "last_play", "start_ms", "final_ms", "delayed", "away", "home")
    out, now = {}, data.now_ms()
    for r in con.execute(f"SELECT {', '.join(cols)} FROM live_games"):
        d = dict(zip(cols, r))
        status = (d["status"] or "").lower()
        d["state"] = ("final" if status in ("closed", "final", "complete") or d["final_ms"]
                      else "live" if status in ("inprogress", "in_progress", "live", "halftime")
                      else "off" if status in ("postponed", "cancelled", "canceled", "suspended", "forfeit")
                      else "pre")
        # Tipped off long ago but never seen finishing (the feed was down): not live and
        # not upcoming. The feed fetches the real result; until then the game is left out.
        d["lost"] = d["state"] in ("live", "pre") and bool(d["start_ms"]) and now - d["start_ms"] > GAME_MAX_MS
        if d["lost"]:
            d["state"] = "off"
        out[d["game_key"]] = d
    return out


def _images(con: sqlite3.Connection) -> tuple[dict[str, str], dict[str, dict]]:
    teams, players = {}, {}
    if data.table_exists(con, "live_teams"):
        for tid, tri in con.execute("SELECT team_id, tricode FROM live_teams"):
            teams[tid] = tri
    if data.table_exists(con, "live_players"):
        for pid, name, team, img in con.execute(
                "SELECT player_id, name, team, image_url FROM live_players"):
            players[pid] = {"name": name, "team": team, "has_img": bool(img)}
    return teams, players


def _initials(name: str | None) -> str:
    return "".join(w[0] for w in (name or "").replace(".", " ").split()[:2]).upper()


def props(con: sqlite3.Connection, prices: PropPrices | None, sport: str = "nba") -> list[dict]:
    """Every prop line we know about: from the live feed (with the player's
    current stat) and from Kalshi's prop markets (with prices)."""
    rows: dict[str, dict] = {}
    if data.table_exists(con, "live_prop_progress"):
        # Only games from the last day and a half: the view joins every prop line
        # ever listed (26k+ by late Dec 2026), which took ~6 s on the server.
        sql, args = "SELECT * FROM live_prop_progress", ()
        if data.table_exists(con, "live_games"):
            sql += (" WHERE game_key IN (SELECT game_key FROM live_games WHERE start_ms >= ?"
                    " OR start_ms IS NULL)")
            args = (data.now_ms() - 36 * 3_600_000,)
        for r in con.execute(sql, args):
            d = dict(r)
            rows[d["ticker"]] = d
    priced = prices.markets if prices else {}
    for t, m in priced.items():
        d = rows.setdefault(t, {k: m[k] for k in ("ticker", "game_key", "series", "stat", "line",
                                                    "player_id", "player_name")})
        d.update(bid=m["bid"], ask=m["ask"], last=m["last"], market_status=m["status"],
                 team_id=m["team_id"], price_ms=m["ts_ms"])

    team_by_id, players = _images(con)
    looked_up = prices.players if prices else {}
    # One name per player id from whatever has it (feed, Kalshi lookup, any market title).
    names: dict[str, str] = {}
    for d in rows.values():
        pid = d.get("player_id") or ""
        nm = (players.get(pid) or {}).get("name") or (looked_up.get(pid) or {}).get("name") or d.get("player_name")
        if pid and nm and pid not in names:
            names[pid] = nm
    preds = {}
    if data.table_exists(con, "prop_predictions"):
        preds = data._latest_prop_predictions(con, sport, data.now_ms())
    games = live_games(con)
    out = []
    for t, d in rows.items():
        if d.get("stat") not in STAT_LABEL:
            continue
        pinfo = players.get(d.get("player_id") or "", {})
        team = d.get("team") or pinfo.get("team") or team_by_id.get(d.get("team_id") or "")
        name = d.get("player_name") or pinfo.get("name") or names.get(d.get("player_id") or "")
        if not name:
            continue  # never show a nameless card
        bid, ask = d.get("bid"), d.get("ask")
        chance = (bid + ask) / 2 if bid is not None and ask is not None else d.get("last")
        g = games.get(d.get("game_key") or "", {})
        cur, line = d.get("current"), d.get("line")
        hit = None
        if cur is not None and line is not None:
            hit = bool(cur >= line) if d["stat"] not in ("double_double", "triple_double") else bool(cur)
        p = preds.get(t)
        item = {
            "ticker": t, "game_key": d.get("game_key"), "stat": d["stat"],
            "stat_label": STAT_LABEL[d["stat"]], "line": line,
            "player_id": d.get("player_id"), "player": name, "team": team_info(team),
            "photo": (f"/img/player/{d['player_id']}.png?i={_initials(name)}"
                      if d.get("player_id") else None),
            "initials": _initials(name),
            "bid": bid, "ask": ask, "chance": chance,
            "current": cur, "minutes": d.get("minutes"), "hit": hit,
            "game_state": g.get("state", "pre"), "period": g.get("period"), "clock": g.get("clock"),
            "model": p.get("p_yes") if p else None,
            "projection": p.get("pred_mean") if p else None,
        }
        if item["model"] is not None and ask is not None:
            item["edge"] = item["model"] - ask
        out.append(item)
    out.sort(key=lambda x: (x["game_key"] or "", x["player"] or "", x["stat"], x["line"] or 0))
    return out


def team_logo_url(con: sqlite3.Connection, code: str) -> str | None:
    if not data.table_exists(con, "live_teams"):
        return None
    r = con.execute("SELECT image_url FROM live_teams WHERE tricode=? AND image_url IS NOT NULL"
                    " LIMIT 1", (code.upper(),)).fetchone()
    return r[0] if r else None


def player_image_url(con: sqlite3.Connection, player_id: str, prices: PropPrices | None = None) -> str | None:
    r = None
    if data.table_exists(con, "live_players"):
        r = con.execute("SELECT image_url FROM live_players WHERE player_id=?", (player_id,)).fetchone()
    if r and r[0]:
        return r[0]
    return ((prices.players if prices else {}).get(player_id) or {}).get("image_url")


def feed_status(con: sqlite3.Connection) -> list[dict]:
    if not data.table_exists(con, "live_feed_status"):
        return []
    return [dict(r) for r in con.execute("SELECT * FROM live_feed_status")]


def feed_alerts(feeds: list[dict], live: bool, now: int) -> list[dict]:
    """The live feed can stall while its process still runs, so go by the data's age."""
    age = {f["source"]: (now - f["last_ok_ms"]) / 60_000 for f in feeds if f.get("last_ok_ms")}
    out = []
    if live and age.get("kalshi", 0) > 3:
        out.append({"level": "bad", "text": f"Live scores stopped updating {data.ago_text(age['kalshi'])} ago."})
    if age.get("kalshi_discovery", 0) > 20:
        out.append({"level": "warn", "text": "The live score feed hasn't checked for new games in "
                                             f"{data.ago_text(age['kalshi_discovery'])}."})
    return out


__all__ = ["PropPrices", "props", "live_games", "team_logo_url", "player_image_url",
           "feed_status", "NBA_TEAMS"]


def _plain_line(m: dict | None) -> dict | None:
    if not m:
        return None
    text = m.get("yes_sub_title") or m.get("title") or ""
    text = re.sub(r"wins by over (\d+)\.5 points", lambda x: f"wins by {int(x.group(1)) + 1}+", text)
    text = re.sub(r"^Over (\d+\.5) points.*", r"Over \1 total points", text)
    return {"text": text, "chance": m["quote"]["mid"], "strike": m.get("strike")}


def board(con: sqlite3.Connection, sport: str = "nba") -> list[dict]:
    """One entry per game (recent, live and upcoming), merging the live feed's
    score with the logger's Kalshi game prices and the game model."""
    now = data.now_ms()
    lg = live_games(con)
    market = {g["key"]: g for g in data.games(con, sport)}
    keys = set(market)
    for k, g in lg.items():
        if g["start_ms"] and now - 7 * 86_400_000 <= g["start_ms"] <= now + 7 * 86_400_000:
            keys.add(k)
    out = []
    for key in keys:
        live, mk = lg.get(key, {}), market.get(key, {})
        if live.get("lost"):
            continue
        codes = (live.get("away") or key[7:10], live.get("home") or key[10:13])
        sides = {}
        for side, code in zip(("away", "home"), codes):
            q = next((m["quote"] for m in mk.get("game", [])
                      if m["ticker"].rsplit("-", 1)[-1] == code), None)
            sides[side] = {"team": team_info(code) or {"code": code, "name": code, "city": "",
                                                       "logo": f"/img/team/{code}.png"},
                           "chance": q["mid"] if q else None, "ask": q["ask"] if q else None,
                           "ticker": f"KXNBAGAME-{key}-{code}"}
        pred = mk.get("prediction")
        if pred:
            sides["home"]["model"] = pred.get("p_home")
            sides["away"]["model"] = 1 - pred["p_home"] if pred.get("p_home") is not None else None
            sides["home"]["edge"] = pred.get("home_edge_at_ask")
            sides["away"]["edge"] = pred.get("away_edge_at_ask")
        tip = live.get("start_ms") or ((mk.get("when_ms") or 0) - int(2.5 * 3_600_000)) or None
        if not live and tip and tip < now - 6 * 3_600_000:
            continue  # long over, but the live feed never saw it: no score to show
        out.append({
            "key": key, "tip_ms": tip, "state": live.get("state", "pre"),
            "period": live.get("period"), "clock": live.get("clock"),
            "score": {"away": live.get("away_score"), "home": live.get("home_score")},
            "possession": live.get("possession"), "last_play": live.get("last_play"),
            "delayed": bool(live.get("delayed")),
            "away": sides["away"], "home": sides["home"],
            "spread": _plain_line(mk.get("spread_line")), "total": _plain_line(mk.get("total_line")),
            "model_total": pred.get("pred_total") if pred else None,
        })
    order = {"live": 0, "pre": 1, "final": 2, "off": 3}
    out.sort(key=lambda g: (order[g["state"]], (g["tip_ms"] or 0) * (-1 if g["state"] == "final" else 1)))
    return out


def with_fresh_scores(con: sqlite3.Connection, games: list[dict]) -> list[dict]:
    """The same game cards with the score, clock and win chances as of now. Building the
    whole app can take a minute when the server is busy; this is a few quick lookups."""
    lg, out = live_games(con), []
    for g in games:
        live = lg.get(g["key"])
        if not live or live["lost"] or g["state"] == "final" or live["state"] not in ("live", "final"):
            out.append(g)
            continue
        g = {**g, "state": live["state"], "period": live["period"], "clock": live["clock"],
             "score": {"away": live["away_score"], "home": live["home_score"]},
             "possession": live["possession"], "last_play": live["last_play"], "delayed": bool(live["delayed"])}
        if live["state"] == "live":
            for side in ("away", "home"):
                q = data.latest_quote(con, "kalshi", g[side]["ticker"])
                if q["mid"] is not None:
                    g[side] = {**g[side], "chance": q["mid"], "ask": q["ask"]}
        out.append(g)
    return out


def game_detail(con: sqlite3.Connection, key: str) -> dict:
    """Play-by-play and box score for one game (Kalshi feed)."""
    out: dict = {"key": key, "plays": [], "box": {}, "totals": {}}
    _, players = _images(con)
    if data.table_exists(con, "live_player_stats"):
        rows = [dict(r) for r in con.execute(
            "SELECT * FROM live_player_stats WHERE source='kalshi' AND game_key=?"
            " ORDER BY starter DESC, minutes DESC, points DESC", (key,))]
        for r in rows:
            pid = r["player_id"]
            r["photo"] = (f"/img/player/{pid}.png?i={_initials(r.get('player_name'))}"
                          if pid and (players.get(pid, {}).get("has_img") or _PLAYER_ID.match(pid)) else None)
            r["initials"] = _initials(r.get("player_name"))
            out["box"].setdefault(r.get("team") or "?", []).append(r)
        for team, ps in out["box"].items():
            tot = {c: sum((p.get(c) or 0) for p in ps)
                   for c in ("points", "rebounds", "assists", "steals", "blocks", "turnovers",
                             "fgm", "fga", "threes", "threes_att", "ftm")}
            out["totals"][team] = tot
    if data.table_exists(con, "live_plays"):
        cols = ("play_id", "seq", "period", "clock", "event_type", "team", "player", "description",
                "away_score", "home_score", "wall_ms")
        out["plays"] = [dict(zip(cols, r)) for r in con.execute(
            f"SELECT {', '.join(cols)} FROM live_plays WHERE source='kalshi' AND game_key=?"
            " ORDER BY seq DESC LIMIT 600", (key,))]
    # Link "T.Camara" in a play to the box score row for a photo and running total.
    index = {}
    for team, ps in out["box"].items():
        for p in ps:
            parts = (p.get("player_name") or "").split()
            if len(parts) >= 2:
                index[(team, f"{parts[0][0]}.{' '.join(parts[1:])}".lower())] = p["player_id"]
                index[(team, f"{parts[0][0]}.{parts[-1]}".lower())] = p["player_id"]
    for pl in out["plays"]:
        pl["player_id"] = index.get((pl.get("team"), (pl.get("player") or "").replace(" ", "").lower()))
    return out
