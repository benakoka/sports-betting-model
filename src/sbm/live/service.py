"""Live game feed service: `sbm live run`.

Loops
  discovery  every SBM_LIVE_DISCOVERY_S (120 s): open KXNBAGAME events -> Kalshi
             milestone ids, team logos, prop lines, player names/photos
  live       every SBM_LIVE_POLL_S (1 s) while any game is live: one
             /live_data/batch call for all live games (score, clock, box score);
             a play-by-play fetch for each game whose last play id changed
  espn       every SBM_LIVE_ESPN_S (10 s, 0 = off): ESPN summary per live game,
             stored as source 'espn' to cross-check Kalshi's numbers

  catch-up   every 10 min: results of recent games never seen finishing

A game is polled from 20 minutes before tip until 45 minutes after it goes
final (late stat corrections). No order placement anywhere in here.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from datetime import datetime, timezone

import httpx

from ..config import Settings
from ..keepalive import keep_running
from ..news.sources.base import ET, USER_AGENT
from ..storage import now_ms
from ..venues.kalshi.auth import KalshiSigner
from ..venues.kalshi.client import KalshiREST
from . import espn
from .parse import (PROP_SERIES_STAT, GameState, is_final, parse_game_ticker, parse_live, parse_pbp,
                    parse_prop_market)
from .store import LiveStore

log = logging.getLogger(__name__)

GAME_SERIES = {"nba": "KXNBAGAME"}
PRE_TIP_MS = 20 * 60_000
POST_FINAL_MS = 45 * 60_000
GIVE_UP_MS = 8 * 3600_000           # stop second-by-second polling this long after tip
CATCH_UP_MS = 14 * 86_400_000       # games we never saw finish: fetch their result for this long
CATCH_UP_S = 600
PROPS_WINDOW_MS = 4 * 3600_000      # start tracking prop lines 4 h before tip
PROPS_REFRESH_MS = 15 * 60_000


def _iso_ms(v: str | None) -> int | None:
    if not v:
        return None
    try:
        return int(datetime.fromisoformat(v.replace("Z", "+00:00")).timestamp() * 1000)
    except ValueError:
        return None


class LiveFeed:
    def __init__(self, settings: Settings, store: LiveStore, rest: KalshiREST | None = None,
                 http: httpx.AsyncClient | None = None):
        self.settings = settings
        self.store = store
        if rest is None:
            signer = (KalshiSigner.from_settings(settings.kalshi_api_key_id, settings.kalshi_private_key_path,
                                                 settings.kalshi_private_key_pem)
                      if settings.has_kalshi_credentials else None)
            rest = KalshiREST(settings.kalshi_rest_url, signer, float(os.environ.get("SBM_LIVE_MAX_RPS", 8)),
                              timeout=8.0)
        self.rest = rest
        self.http = http or httpx.AsyncClient(timeout=httpx.Timeout(10.0, connect=5.0),
                                              headers={"User-Agent": USER_AGENT}, follow_redirects=True)
        self.poll_s = float(os.environ.get("SBM_LIVE_POLL_S", 1.0))
        self.discovery_s = float(os.environ.get("SBM_LIVE_DISCOVERY_S", 120))
        self.espn_s = float(os.environ.get("SBM_LIVE_ESPN_S", 10))
        self.sports = [s for s in settings.sports if s in GAME_SERIES]
        self._stop = asyncio.Event()
        self._last_play_id: dict[str, str | None] = {}
        self._pbp_inflight: set[str] = set()
        self._props_at: dict[str, int] = {}
        self._names: dict[str, tuple[str | None, str | None]] = {}
        self._lookup_failed: set[str] = set()
        self._espn_ids: dict[str, str] = {}
        # Extra game event tickers to track even if no longer open (backfill a finished game).
        self.extra_events = [t.strip() for t in os.environ.get("SBM_LIVE_TRACK", "").split(",") if t.strip()]

    def stop(self) -> None:
        self._stop.set()

    async def close(self) -> None:
        await self.rest.close()
        await self.http.aclose()

    # -- which games are live -------------------------------------------------------

    def active_games(self, now: int | None = None) -> list[dict]:
        now = now or now_ms()
        out = []
        for g in self.store.games("milestone_id IS NOT NULL AND start_ms IS NOT NULL"):
            if g["start_ms"] - PRE_TIP_MS > now:
                continue
            if g["final_ms"] and now - g["final_ms"] > POST_FINAL_MS:
                continue
            if now - g["start_ms"] > GIVE_UP_MS:
                continue  # never saw it finish: catch_up() gets the result
            out.append(g)
        return out

    def missed_games(self, now: int | None = None) -> list[dict]:
        """Games that should be long over but were never seen finishing (this
        service, the server or the database was down at the time)."""
        now = now or now_ms()
        return self.store.games("milestone_id IS NOT NULL AND final_ms IS NULL AND start_ms BETWEEN ? AND ?"
                                " AND LOWER(COALESCE(status, '')) NOT IN ('cancelled', 'canceled')",
                                (now - CATCH_UP_MS, now - GIVE_UP_MS))

    async def catch_up(self) -> None:
        games = self.missed_games()
        if games:
            log.info("fetching results of %d games never seen finishing: %s", len(games),
                     ", ".join(g["game_key"] for g in games))
            await self._poll(games)

    # -- discovery ------------------------------------------------------------------------

    async def discover(self) -> None:
        now = now_ms()
        for sport in self.sports:
            events = await self.rest.paginate("/events", "events",
                                              {"series_ticker": GAME_SERIES[sport], "status": "open", "limit": 200})
            events += [{"event_ticker": t} for t in self.extra_events if t.startswith(GAME_SERIES[sport] + "-")]
            known = {g["game_key"]: g for g in self.store.games()}
            for ev in events:
                ref = parse_game_ticker(ev.get("event_ticker", ""), sport)
                if not ref:
                    continue
                g = known.get(ref.game_key)
                if g and g["milestone_id"]:
                    continue
                ms = await self._milestone_for(ref.event_ticker)
                if not ms:
                    self.store.upsert_game(sport=sport, game_key=ref.game_key, event_ticker=ref.event_ticker,
                                           away=ref.away, home=ref.home, title=ev.get("title"))
                    continue
                d = ms.get("details") or {}
                self.store.upsert_game(
                    sport=sport, game_key=ref.game_key, event_ticker=ref.event_ticker, away=ref.away,
                    home=ref.home, milestone_id=ms.get("id"), title=ms.get("title"),
                    away_team_id=d.get("away_team_id"), home_team_id=d.get("home_team_id"),
                    start_ms=_iso_ms(ms.get("start_date")),
                )
                for tid, tri in ((d.get("away_team_id"), ref.away), (d.get("home_team_id"), ref.home)):
                    if tid and tid not in self.store.known_teams():
                        await self._lookup_team(tid, tri)
        # Prop lines for games about to start or in progress.
        for g in self.store.games("start_ms IS NOT NULL AND final_ms IS NULL"):
            if g["start_ms"] - PROPS_WINDOW_MS > now or now - g["start_ms"] > 6 * 3600_000:
                continue
            if now - self._props_at.get(g["game_key"], 0) < PROPS_REFRESH_MS:
                continue
            await self._refresh_props(g)
            self._props_at[g["game_key"]] = now

    async def _milestone_for(self, event_ticker: str) -> dict | None:
        data = await self.rest.get("/milestones", {"related_event_ticker": event_ticker, "limit": 10})
        for m in data.get("milestones") or []:
            if (m.get("details") or {}).get("main_game_event_ticker") == event_ticker:
                return m
        ms = data.get("milestones") or []
        return ms[0] if len(ms) == 1 else None

    async def _lookup_team(self, team_id: str, tricode: str) -> None:
        try:
            st = (await self.rest.get(f"/structured_targets/{team_id}", retries=2)).get("structured_target") or {}
        except Exception as exc:
            log.debug("team lookup %s failed: %s", team_id, exc)
            st = {}
        d = st.get("details") or {}
        self.store.upsert_team(team_id, tricode=d.get("abbreviation") or tricode, name=st.get("name"),
                               league=d.get("league"), image_url=d.get("image_url"))

    async def _refresh_props(self, g: dict) -> None:
        props = []
        for series in PROP_SERIES_STAT:
            try:
                data = await self.rest.get("/markets", {"event_ticker": f"{series}-{g['game_key']}", "limit": 1000})
            except httpx.HTTPStatusError as exc:
                log.debug("props %s-%s: %s", series, g["game_key"], exc)
                continue
            for m in data.get("markets") or []:
                p = parse_prop_market(m, series)
                if p:
                    props.append(p)
        if props:
            self.store.upsert_props(g["game_key"], props)
            teams = {g["away_team_id"]: g["away"], g["home_team_id"]: g["home"]}
            for p in props:
                if p.player_id and p.player_id not in self._names:
                    self._names[p.player_id] = (p.player_name, teams.get(p.team_id))
                    self.store.upsert_player(p.player_id, name=p.player_name, team=teams.get(p.team_id),
                                             team_id=p.team_id)
            log.info("%s: %d prop lines", g["game_key"], len(props))
        await self._lookup_players({p.player_id for p in props if p.player_id}, g)

    async def _lookup_players(self, ids: set[str], g: dict) -> None:
        """Name, jersey and headshot for players we haven't seen (Kalshi structured targets)."""
        known = self.store.known_players()
        teams = {g.get("away_team_id"): g.get("away"), g.get("home_team_id"): g.get("home")}
        for pid in ids:
            if pid in self._lookup_failed:
                continue
            row = self.store.conn.execute("SELECT image_url FROM live_players WHERE player_id=?", (pid,)).fetchone()
            if pid in known and row and row[0]:
                continue
            try:
                st = (await self.rest.get(f"/structured_targets/{pid}", retries=2)).get("structured_target") or {}
            except Exception as exc:
                log.debug("player lookup %s failed: %s", pid, exc)
                self._lookup_failed.add(pid)
                continue
            d = st.get("details") or {}
            team = teams.get(d.get("team_id"))
            self.store.upsert_player(pid, name=st.get("name"), first_name=d.get("first_name"),
                                     last_name=d.get("last_name"), team=team, team_id=d.get("team_id"),
                                     jersey=d.get("jersey"), image_url=d.get("image_url"), league=d.get("league"))
            self._names[pid] = (st.get("name"), team or self._names.get(pid, (None, None))[1])

    # -- live polling -------------------------------------------------------------------------

    async def poll_live(self, games: list[dict]) -> None:
        self.store.feed_ok("kalshi", await self._poll(games))

    async def _poll(self, games: list[dict]) -> int:
        """Fetch and store the current state of these games; returns how many are live."""
        by_ms = {g["milestone_id"]: g for g in games}
        ids = list(by_ms)
        entries = []
        for i in range(0, len(ids), 100):
            data = await self.rest.get("/live_data/batch", {"milestone_ids": ids[i:i + 100],
                                                            "include_player_stats": "true"}, retries=1)
            entries.extend(data.get("live_datas") or [])
        recv = now_ms()
        n_live = 0
        for e in entries:
            g = by_ms.get(e.get("milestone_id"))
            if not g:
                continue
            st = parse_live(e)
            self._apply(g, st, recv)
            if (st.status or "").lower() not in ("scheduled", "") and not is_final(st.status):
                n_live += 1
        return n_live

    def _apply(self, g: dict, st: GameState, recv: int) -> None:
        key = g["game_key"]
        final = is_final(st.status)
        if self.store.record_state(key, "kalshi", st, recv, final=final) and final and not g["final_ms"]:
            log.info("%s final %s-%s", key, st.away_score, st.home_score)
        if st.player_stats:
            missing = [p for p in st.player_stats if p not in self._names]
            if missing:
                for pid in missing:
                    self._names[pid] = (None, None)  # queue each lookup once
                asyncio.create_task(self._lookup_and_fill(set(missing), g))
            self.store.record_stats("kalshi", key, st.player_stats, recv, st.src_updated_ms,
                                    names=self._names)
        if st.last_play_id and st.last_play_id != self._last_play_id.get(key):
            self._last_play_id[key] = st.last_play_id
            if key not in self._pbp_inflight:
                self._pbp_inflight.add(key)
                asyncio.create_task(self._fetch_pbp(g))

    async def _lookup_and_fill(self, ids: set[str], g: dict) -> None:
        try:
            await self._lookup_players(ids, g)
            self.store.fill_stat_names(g["game_key"])
        except Exception:
            log.exception("player lookup failed")

    async def _fetch_pbp(self, g: dict) -> None:
        key = g["game_key"]
        try:
            data = await self.rest.get(f"/live_data/milestone/{g['milestone_id']}/game_stats", retries=1)
            recv = now_ms()
            plays = parse_pbp(data)
            team_of = {g["away_team_id"]: g["away"], g["home_team_id"]: g["home"]}
            n = self.store.record_plays("kalshi", key, plays, recv, team_of)
            if n:
                log.debug("%s: +%d plays", key, n)
        except Exception as exc:
            log.warning("pbp %s failed: %s", key, exc)
            self._note_error("kalshi_pbp", f"{type(exc).__name__}: {exc}")
        finally:
            self._pbp_inflight.discard(key)

    # -- ESPN cross-check ------------------------------------------------------------------

    async def poll_espn(self, games: list[dict]) -> None:
        need = [g for g in games if g["game_key"] not in self._espn_ids and not g.get("espn_game_id")]
        for g in games:
            if g.get("espn_game_id"):
                self._espn_ids[g["game_key"]] = g["espn_game_id"]
        dates = {datetime.fromtimestamp(g["start_ms"] / 1000, ET).strftime("%Y%m%d") for g in need}
        for d in dates:
            r = await self.http.get(espn.SCOREBOARD_URL, params={"dates": d})
            r.raise_for_status()
            sb = espn.scoreboard_games(r.json())
            for g in need:
                eid = sb.get((g["away"], g["home"]))
                if eid:
                    self._espn_ids[g["game_key"]] = eid
                    self.store.set_espn_id(g["game_key"], eid)
        for g in games:
            eid = self._espn_ids.get(g["game_key"])
            if not eid:
                continue
            r = await self.http.get(espn.SUMMARY_URL, params={"event": eid})
            r.raise_for_status()
            recv = now_ms()
            data = r.json()
            s = espn.summary_state(data)
            st = GameState(milestone_id=g["milestone_id"], status=s["status"], period=s["period"],
                           clock=s["clock"], away_score=s["away_score"], home_score=s["home_score"],
                           possession=None, last_play=None, provider="espn", delayed=False, winner=None,
                           src_updated_ms=None, src_event_ms=None, src_score_ms=None, last_play_id=None, seq=None)
            self.store.record_state(g["game_key"], "espn", st, recv)
            rows = espn.summary_box(data)
            game_names = {pid: v for pid, v in self._names.items()
                          if v[1] in (g["away"], g["home"])}
            match = espn.match_players(rows, game_names)
            lines, names = {}, {}
            for row in rows:
                pid = match.get(row["espn_id"], f"espn:{row['espn_id']}")
                if pid in match.values():
                    self.store.upsert_player(pid, espn_id=row["espn_id"])
                lines[pid] = row["line"]
                names[pid] = (row["name"], row["team"])
            self.store.record_stats("espn", g["game_key"], lines, recv, names=names)
            self.store.record_plays("espn", g["game_key"], espn.summary_plays(data, espn.espn_team_ids(data)), recv)
        self.store.feed_ok("espn")

    # -- loops ---------------------------------------------------------------------------------

    async def _sleep(self, s: float) -> None:
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=max(0.05, s))
        except asyncio.TimeoutError:
            pass

    def _note_error(self, source: str, text: str) -> None:
        try:
            self.store.feed_error(source, text)
        except Exception as exc:  # the error is often the locked database itself
            log.warning("could not save %s error: %s", source, exc)

    async def _catch_up_loop(self) -> None:
        while not self._stop.is_set():
            try:
                await self.catch_up()
            except Exception as exc:
                log.warning("catching up on missed games failed: %s", exc)
            await self._sleep(CATCH_UP_S)

    async def _discovery_loop(self) -> None:
        while not self._stop.is_set():
            try:
                await self.discover()
                self.store.feed_ok("kalshi_discovery")
            except Exception as exc:
                log.warning("discovery failed: %s", exc)
                self._note_error("kalshi_discovery", f"{type(exc).__name__}: {exc}")
            await self._sleep(self.discovery_s)

    async def _live_loop(self) -> None:
        backoff = 1.0
        while not self._stop.is_set():
            t0 = time.monotonic()
            games = self.active_games()
            if not games:
                await self._sleep(15)
                continue
            try:
                await self.poll_live(games)
                backoff = 1.0
            except Exception as exc:
                log.warning("live poll failed: %s", exc)
                self._note_error("kalshi", f"{type(exc).__name__}: {exc}")
                await self._sleep(backoff)
                backoff = min(backoff * 2, 30)
                continue
            await self._sleep(self.poll_s - (time.monotonic() - t0))

    async def _espn_loop(self) -> None:
        backoff = self.espn_s
        while not self._stop.is_set():
            games = self.active_games()
            if not games:
                await self._sleep(30)
                continue
            try:
                await self.poll_espn(games)
                backoff = self.espn_s
            except Exception as exc:
                log.warning("espn poll failed: %s", exc)
                self._note_error("espn", f"{type(exc).__name__}: {exc}")
                backoff = min(backoff * 2, 300)
            await self._sleep(backoff)

    async def run(self, duration_s: float | None = None) -> None:
        loops = [("discovery", self._discovery_loop), ("live", self._live_loop),
                 ("catch-up", self._catch_up_loop)]
        if self.espn_s > 0:
            loops.append(("espn", self._espn_loop))
        tasks = [asyncio.create_task(keep_running(n, c, self._stop)) for n, c in loops]
        if duration_s:
            asyncio.get_running_loop().call_later(duration_s, self.stop)
        await self._stop.wait()
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def utc(ms: int | None) -> str:
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%H:%M:%SZ") if ms else "-"
