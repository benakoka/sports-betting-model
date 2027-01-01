"""Read-only queries behind the dashboard.

Everything here reads the shared SQLite file the logger, the models and the
news watcher write to. Tables written by other components (model_predictions,
prop_predictions, news_events, news_sources_status) may not exist yet, so
every query on them checks first and returns an empty result instead of
failing. Queries only touch indexed columns or rowid ranges, because
book_deltas grows by ~50k rows a minute during games and a full scan would
stall the page.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote

from .teams import team_from_ticker, team_info, teams_from_game_key

CORE_KINDS = ("game", "spread", "total")
ROW_TABLES = ("markets", "book_snapshots", "book_deltas", "trades", "top_of_book", "lifecycle")
LOOKBACK_MS = 8 * 3600 * 1000  # show games that started up to 8h ago
LOOKAHEAD_MS = 48 * 3600 * 1000
HEARTBEAT_STALE_MS = 90 * 1000
NEWS_STALE_MIN = 30  # every news source is checked at least every few minutes


def ago_text(minutes: float) -> str:
    return f"{minutes:.0f} min" if minutes < 120 else f"{minutes / 60:.0f} h"


def now_ms() -> int:
    return int(time.time() * 1000)


def connect_ro(db_path: Path) -> sqlite3.Connection:
    """Read-only connection. The dashboard never writes to the shared file."""
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA query_only=1")
    return con


def table_exists(con: sqlite3.Connection, name: str) -> bool:
    return con.execute(
        "SELECT 1 FROM sqlite_master WHERE type IN ('table', 'view') AND name=?", (name,)
    ).fetchone() is not None


def columns(con: sqlite3.Connection, table: str) -> set[str]:
    return {r[1] for r in con.execute(f"PRAGMA table_info({table})")}


def file_sizes(db_path: Path) -> dict[str, int]:
    out = {}
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(db_path) + suffix)
        out[suffix or "db"] = p.stat().st_size if p.exists() else 0
    return out


def total_rows(con: sqlite3.Connection) -> dict[str, int]:
    """max(rowid) per table: an O(log n) stand-in for COUNT(*). Tables are
    append-only (markets is upserted), so it matches the real count closely."""
    out = {}
    for t in ROW_TABLES:
        if table_exists(con, t):
            out[t] = con.execute(f"SELECT COALESCE(MAX(rowid), 0) FROM {t}").fetchone()[0]
    return out


# -- growth sampler --------------------------------------------------------------


@dataclass
class Sample:
    ts_ms: int
    db_bytes: int
    rows: int


@dataclass
class GrowthTracker:
    """Samples database size and row count once a minute in the background,
    for the "growing now" rate, and whole-disk use every 10 minutes, saved to
    data/disk_samples.json so restarts keep it. The "fills up in" estimate uses
    the disk's average growth over the last few days, not the in-game peak:
    games are ~6 hours a day and the nightly archive frees space."""

    db_path: Path
    interval_s: float = 60.0
    samples: deque = field(default_factory=lambda: deque(maxlen=24 * 60))
    disk_every_ms: int = 10 * 60 * 1000
    disk_keep_ms: int = 8 * 24 * 3600 * 1000
    disk_samples: list = field(default_factory=list)  # [[ts_ms, disk_used_bytes], ...]
    _stop: threading.Event = field(default_factory=threading.Event)

    def __post_init__(self) -> None:
        try:
            self.disk_samples = [[int(t), int(u)] for t, u in json.loads(self._disk_file.read_text())]
        except (OSError, ValueError, TypeError):
            self.disk_samples = []

    @property
    def _disk_file(self) -> Path:
        return self.db_path.parent / "disk_samples.json"

    def sample_once(self) -> None:
        try:
            con = connect_ro(self.db_path)
            try:
                rows = sum(total_rows(con).values())
            finally:
                con.close()
            size = sum(file_sizes(self.db_path).values())
            self.samples.append(Sample(now_ms(), size, rows))
        except sqlite3.Error:
            pass
        self.sample_disk()

    def sample_disk(self, ts: int | None = None, used: int | None = None) -> None:
        ts = ts or now_ms()
        if self.disk_samples and ts - self.disk_samples[-1][0] < self.disk_every_ms:
            return
        if used is None:
            try:
                used = shutil.disk_usage(self.db_path.parent).used
            except OSError:
                return
        self.disk_samples.append([ts, used])
        self.disk_samples = [x for x in self.disk_samples if ts - x[0] <= self.disk_keep_ms]
        try:
            tmp = self._disk_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.disk_samples))
            os.replace(tmp, self._disk_file)
        except OSError:
            pass

    def daily_growth(self, min_span_h: float = 20.0, window_days: float = 7.0) -> dict | None:
        """Average disk growth per day over up to `window_days` (needs at
        least `min_span_h` of samples, so one evening of games doesn't count
        as a whole day). Can be negative after the archive frees space."""
        if len(self.disk_samples) < 2:
            return None
        last = self.disk_samples[-1]
        first = next((x for x in self.disk_samples if last[0] - x[0] <= window_days * 86_400_000), None)
        if not first:
            return None
        span_h = (last[0] - first[0]) / 3_600_000
        if span_h < min_span_h:
            return None
        return {"window_hours": round(span_h), "bytes_per_day": (last[1] - first[1]) / span_h * 24}

    def used_at(self, ts_ms: int, within_ms: int = 45 * 60 * 1000) -> int | None:
        """Disk used at the first sample after `ts_ms` (within `within_ms`)."""
        for t, u in self.disk_samples:
            if ts_ms <= t <= ts_ms + within_ms:
                return u
        return None

    def growth_between_cleanups(self, cleanups_ms: list[int], min_gap_h: float = 20.0) -> dict | None:
        """Net disk growth per day measured right after one nightly cleanup to
        right after a later one, so the night's games and the cleanup that
        follows both count. None until there are two cleanups ~a day apart."""
        points = [(t, self.used_at(t)) for t in sorted(cleanups_ms)]
        points = [(t, u) for t, u in points if u is not None]
        if len(points) < 2:
            return None
        last = points[-1]
        older = [p for p in points[:-1] if last[0] - p[0] >= min_gap_h * 3_600_000]
        if not older:
            return None
        first = older[0]
        days = (last[0] - first[0]) / 86_400_000
        return {"window_hours": round(days * 24), "bytes_per_day": (last[1] - first[1]) / days,
                "basis": "after_cleanup"}

    def start(self) -> None:
        def loop() -> None:
            while not self._stop.is_set():
                self.sample_once()
                self._stop.wait(self.interval_s)

        threading.Thread(target=loop, name="growth-sampler", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()

    def rates(self, window_ms: int = 3600 * 1000) -> dict | None:
        """Bytes and rows per hour over the last `window_ms` (or whatever we have)."""
        if len(self.samples) < 2:
            return None
        last = self.samples[-1]
        # Newest sample at least `window_ms` old, else the oldest we have.
        first = self.samples[0]
        for s in self.samples:
            if last.ts_ms - s.ts_ms < window_ms:
                break
            first = s
        span_h = (last.ts_ms - first.ts_ms) / 3_600_000
        if span_h <= 0:
            return None
        return {
            "window_minutes": round(span_h * 60),
            "bytes_per_hour": max(0.0, (last.db_bytes - first.db_bytes) / span_h),
            "rows_per_minute": max(0.0, (last.rows - first.rows) / span_h / 60),
        }


def archive_status(db_path: Path) -> dict | None:
    try:
        from .. import archive
        return archive.status(db_path)
    except (sqlite3.Error, OSError):
        return None


# -- health ----------------------------------------------------------------------


def service_state(unit: str) -> str | None:
    """`systemctl is-active <unit>`; None where systemd isn't available."""
    if not shutil.which("systemctl"):
        return None
    try:
        r = subprocess.run(["systemctl", "is-active", unit], capture_output=True, text=True, timeout=2)
        return r.stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        return None


def health(con: sqlite3.Connection, db_path: Path, growth: GrowthTracker | None,
           kalshi_key_expires_ms: int | None = None) -> dict:
    now = now_ms()
    status: dict = {}
    if table_exists(con, "collector_status"):
        for r in con.execute("SELECT key, value FROM collector_status"):
            try:
                status[r["key"]] = json.loads(r["value"])
            except (TypeError, ValueError):
                status[r["key"]] = r["value"]

    heartbeat = status.get("heartbeat_ms")
    started = status.get("started_at_ms")
    sizes = file_sizes(db_path)
    du = shutil.disk_usage(db_path.parent)
    rates = growth.rates() if growth else None
    arch = archive_status(db_path)
    # The disk only fills if it keeps growing *after* the nightly cleanup, so
    # the estimate compares disk use right after cleanups. Before two have
    # run it shows raw growth for information but makes no estimate (the
    # percent-full alerts below still apply).
    daily = growth.growth_between_cleanups((arch or {}).get("cleanups_ms") or []) if growth else None
    if daily is None and growth:
        daily = growth.daily_growth()
        if daily:
            daily["basis"] = "before_cleanup"
    days_left = None
    if daily and daily["basis"] == "after_cleanup" and daily["bytes_per_day"] > 0:
        days_left = du.free / daily["bytes_per_day"]

    alerts: list[dict] = []
    if heartbeat is None:
        alerts.append({"level": "bad", "text": "Logger has never written a heartbeat."})
    elif now - heartbeat > HEARTBEAT_STALE_MS:
        alerts.append({"level": "bad", "text": f"The price logger hasn't checked in for {ago_text((now - heartbeat) / 60_000)}."})
    used_pct = 100 * du.used / du.total if du.total else 0
    if used_pct >= 90:
        alerts.append({"level": "bad", "text": f"Disk {used_pct:.0f}% full."})
    elif used_pct >= 75:
        alerts.append({"level": "warn", "text": f"Disk {used_pct:.0f}% full."})
    if days_left is not None and days_left < 14:
        alerts.append({"level": "bad" if days_left < 5 else "warn",
                       "text": f"Even after the nightly cleanup the disk fills in {days_left:.1f} days."})
    last_run = (arch or {}).get("last_run")
    if last_run and (last_run.get("error") or "").startswith("stopped early"):
        alerts.append({"level": "warn", "text": "The nightly storage cleanup stopped early to stay safe. It picks up again tonight."})
    elif last_run and last_run.get("error"):
        alerts.append({"level": "bad", "text": "The nightly storage cleanup failed. Nothing was deleted; it retries tonight."})
    elif last_run and now - (last_run.get("started_ms") or 0) > 36 * 3_600_000:
        alerts.append({"level": "warn", "text": "The nightly storage cleanup hasn't run in over a day."})
    if kalshi_key_expires_ms:
        hours = (kalshi_key_expires_ms - now) / 3_600_000
        if hours < 0:
            # Prices and scores still flow without it; it only blocks placing real bets, which
            # nothing does yet. So it's a note, not a reason for the status to read "Problem".
            alerts.append({"level": "info", "text": "Kalshi's location check has expired. Prices and scores still work;"
                                                    " it only needs renewing in the Kalshi app before real betting."})
        elif hours < 48:
            alerts.append({"level": "info", "text": f"Kalshi location check expires in {hours:.0f} h. Re-verify in the Kalshi app."})

    news_sources = []
    if table_exists(con, "news_sources_status"):
        news_sources = [dict(r) for r in con.execute("SELECT * FROM news_sources_status")]
        ages = {s["source"]: (now - s["last_ok_ms"]) / 60_000 for s in news_sources if s.get("last_ok_ms")}
        stale = {s: a for s, a in ages.items() if a > NEWS_STALE_MIN}
        if stale and len(stale) == len(ages):
            alerts.append({"level": "bad", "text": f"Injury and lineup news stopped updating {ago_text(min(ages.values()))} ago."})
        else:
            names = {"nba_injury_report": "The official NBA injury report", "nba_lineups": "The nba.com lineup feed"}
            alerts += [{"level": "warn", "text": f"{names[s]} hasn't been checked in {ago_text(a)}."}
                       for s, a in stale.items() if s in names]

    return {
        "now_ms": now,
        "logger": {
            "service": service_state("sbm-logger"),
            "heartbeat_ms": heartbeat,
            "heartbeat_age_s": round((now - heartbeat) / 1000) if heartbeat else None,
            "uptime_s": round((now - started) / 1000) if started else None,
            "mode": status.get("mode"),
            "venue": status.get("venue"),
            "sports": status.get("sports"),
            "tracked_markets": status.get("tracked_markets"),
            "last_event_ms": status.get("last_event_ms"),
            "counters": status.get("counters") or {},
            "ws_reconnects": status.get("ws_reconnects"),
            "ws_seq_gaps": status.get("ws_seq_gaps"),
        },
        "rows": total_rows(con),
        "storage": {
            "db_bytes": sizes["db"],
            "wal_bytes": sizes["-wal"],
            "disk_total_bytes": du.total,
            "disk_used_bytes": du.used,
            "disk_free_bytes": du.free,
            "disk_used_pct": round(used_pct, 1),
            "growth": rates,
            "daily_growth": daily,
            "days_until_full": round(days_left, 1) if days_left is not None else None,
            "archive": arch,
        },
        "news_sources": news_sources,
        "kalshi_key_expires_ms": kalshi_key_expires_ms,
        "alerts": alerts,
    }


# -- markets ---------------------------------------------------------------------


def game_key(event_ticker: str) -> str:
    """KXNBAGAME-26DEC04LALBOS and KXNBASPREAD-26DEC04LALBOS share a game key
    (26DEC04LALBOS). Prop series follow the same pattern on Kalshi."""
    return event_ticker.split("-", 1)[1] if "-" in event_ticker else event_ticker


def latest_quote(con: sqlite3.Connection, venue: str, ticker: str) -> dict:
    """Newest best bid/ask from either the ticker feed or a book checkpoint,
    plus the last trade. All lookups use the (venue, ticker, ts_ms) indexes."""
    q: dict = {"bid": None, "ask": None, "ts_ms": None, "last": None, "last_ts_ms": None,
               "volume": None}
    tob = con.execute(
        "SELECT ts_ms, yes_bid, yes_ask, last_price, volume FROM top_of_book"
        " WHERE venue=? AND ticker=? ORDER BY ts_ms DESC LIMIT 1", (venue, ticker)).fetchone()
    snap = con.execute(
        "SELECT ts_ms, best_yes_bid, best_yes_ask FROM book_snapshots"
        " WHERE venue=? AND ticker=? ORDER BY ts_ms DESC LIMIT 1", (venue, ticker)).fetchone()
    if tob and (not snap or tob["ts_ms"] >= snap["ts_ms"]):
        q.update(bid=tob["yes_bid"], ask=tob["yes_ask"], ts_ms=tob["ts_ms"], volume=tob["volume"])
    elif snap:
        q.update(bid=snap["best_yes_bid"], ask=snap["best_yes_ask"], ts_ms=snap["ts_ms"])
    if tob and tob["volume"] is not None:
        q["volume"] = tob["volume"]
    trade = con.execute(
        "SELECT ts_ms, yes_price FROM trades WHERE venue=? AND ticker=? ORDER BY ts_ms DESC LIMIT 1",
        (venue, ticker)).fetchone()
    if trade:
        q.update(last=trade["yes_price"], last_ts_ms=trade["ts_ms"])
    elif tob and tob["last_price"] is not None:
        q["last"] = tob["last_price"]
    q["mid"] = (q["bid"] + q["ask"]) / 2 if q["bid"] is not None and q["ask"] is not None else None
    return q


def _window_markets(con: sqlite3.Connection, sport: str, now: int) -> list[sqlite3.Row]:
    return con.execute(
        """SELECT venue, ticker, sport, series_ticker, event_ticker, market_kind, title,
                  yes_sub_title, no_sub_title, strike, status, result,
                  COALESCE(occurrence_time_ms, expected_expiration_time_ms) AS when_ms
           FROM markets
           WHERE sport=? AND COALESCE(occurrence_time_ms, expected_expiration_time_ms) BETWEEN ? AND ?
           ORDER BY when_ms, event_ticker, strike, ticker""",
        (sport, now - LOOKBACK_MS, now + LOOKAHEAD_MS),
    ).fetchall()


def _order_teams(key: str, game_markets: list[dict]) -> None:
    """Kalshi game keys read <date><AWAY><HOME> (26DEC04LALBOS) and each team's
    market ends in its code, so sort away first to title games "Away at Home"."""
    def pos(m: dict) -> int:
        code = m["ticker"].rsplit("-", 1)[-1]
        i = key.find(code, 7)
        return i if i >= 0 else 99
    game_markets.sort(key=pos)


def _closest_to_even(items: list[dict]) -> dict | None:
    priced = [m for m in items if m["quote"]["mid"] is not None]
    return min(priced, key=lambda m: abs(m["quote"]["mid"] - 0.5)) if priced else None


def _latest_game_predictions(con: sqlite3.Connection, sport: str, now: int) -> dict[str, dict]:
    """Newest prediction per Kalshi game event, keyed by game key."""
    if not table_exists(con, "model_predictions"):
        return {}
    rows = con.execute(
        """SELECT p.* FROM model_predictions p
           JOIN (SELECT game_id, MAX(created_ms) AS m FROM model_predictions
                 WHERE sport=? AND (tip_ms IS NULL OR tip_ms >= ?) GROUP BY game_id) x
             ON p.game_id = x.game_id AND p.created_ms = x.m
           WHERE p.sport=?""",
        (sport, now - LOOKBACK_MS, sport),
    ).fetchall()
    out = {}
    for r in rows:
        d = dict(r)
        d.pop("features_json", None)
        if d.get("kalshi_event"):
            out[game_key(d["kalshi_event"])] = d
    return out


def games(con: sqlite3.Connection, sport: str = "nba") -> list[dict]:
    """Upcoming and live games with moneyline, the spread and total lines
    nearest 50c, every strike for drill-down, and the model's view."""
    now = now_ms()
    by_game: dict[str, dict] = {}
    for r in _window_markets(con, sport, now):
        if r["market_kind"] not in CORE_KINDS:
            continue
        key = game_key(r["event_ticker"])
        g = by_game.setdefault(key, {"key": key, "when_ms": r["when_ms"], "title": None,
                                     "game": [], "spread": [], "total": []})
        m = {k: r[k] for k in ("ticker", "title", "yes_sub_title", "strike", "status", "result")}
        m["quote"] = latest_quote(con, r["venue"], r["ticker"])
        if r["market_kind"] == "game":
            m["team"] = team_from_ticker(r["ticker"])
        g[r["market_kind"]].append(m)
        if r["market_kind"] == "game":
            g["when_ms"] = r["when_ms"]

    preds = _latest_game_predictions(con, sport, now)
    out = []
    for key, g in by_game.items():
        _order_teams(key, g["game"])
        names = [m["yes_sub_title"] for m in g["game"] if m["yes_sub_title"]]
        g["title"] = " at ".join(names) if len(names) == 2 else key
        g["away"], g["home"] = teams_from_game_key(key)
        g["spread_line"] = _closest_to_even(g["spread"])
        g["total_line"] = _closest_to_even(g["total"])
        p = preds.get(key)
        if p:
            quotes = {m["ticker"]: m["quote"] for m in g["game"]}
            hq, aq = quotes.get(p.get("kalshi_home_ticker")), quotes.get(p.get("kalshi_away_ticker"))
            p["home_mid"] = hq["mid"] if hq else None
            p["away_mid"] = aq["mid"] if aq else None
            # Expected value per $1 contract if you took the ask right now (before fees).
            p["home_edge_at_ask"] = p["p_home"] - hq["ask"] if hq and hq["ask"] is not None else None
            p["away_edge_at_ask"] = (1 - p["p_home"]) - aq["ask"] if aq and aq["ask"] is not None else None
        g["prediction"] = p
        out.append(g)
    out.sort(key=lambda g: (g["when_ms"] or 0, g["key"]))
    return out


# -- player props ----------------------------------------------------------------


def _latest_prop_predictions(con: sqlite3.Connection, sport: str, now: int) -> dict[str, dict]:
    if not table_exists(con, "prop_predictions"):
        return {}
    cols = columns(con, "prop_predictions")
    if not {"kalshi_ticker", "created_ms"} <= cols:
        return {}
    if {"sport", "tip_ms"} <= cols:
        # The table keeps every prediction run ever made (~900k rows by late
        # Dec 2026) and scanning it all took 75 s on the server. Only games from
        # the last day on show in the app, so read just those, via the tip index.
        idx = con.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name='idx_prop_pred_tip'"
                          " AND tbl_name='prop_predictions'").fetchone()
        hint = " INDEXED BY idx_prop_pred_tip" if idx else ""
        cut = now - 24 * 3_600_000
        rows = con.execute(
            # CROSS JOIN keeps x (the few recent tickers) as the outer loop, so each
            # one is a single lookup in idx_prop_pred instead of a walk over p.
            f"""SELECT p.* FROM (SELECT kalshi_ticker, MAX(created_ms) AS m FROM (
                        SELECT kalshi_ticker, created_ms FROM prop_predictions{hint}
                         WHERE sport=? AND tip_ms >= ?
                        UNION ALL
                        SELECT kalshi_ticker, created_ms FROM prop_predictions{hint}
                         WHERE sport=? AND tip_ms IS NULL)
                      GROUP BY kalshi_ticker) x
                CROSS JOIN prop_predictions p
                WHERE p.sport = ? AND p.kalshi_ticker = x.kalshi_ticker AND p.created_ms = x.m""",
            (sport, cut, sport, sport),
        ).fetchall()
    else:
        sport_clause = "WHERE sport=?" if "sport" in cols else ""
        params: tuple = (sport,) if sport_clause else ()
        rows = con.execute(
            f"""SELECT p.* FROM prop_predictions p
                JOIN (SELECT kalshi_ticker, MAX(created_ms) AS m FROM prop_predictions {sport_clause}
                      GROUP BY kalshi_ticker) x
                  ON p.kalshi_ticker = x.kalshi_ticker AND p.created_ms = x.m""",
            params,
        ).fetchall()
    out = {}
    for r in rows:
        d = {k: r[k] for k in r.keys() if not k.endswith("_json")}
        out[d["kalshi_ticker"]] = d
    return out


def props(con: sqlite3.Connection, sport: str = "nba") -> list[dict]:
    """Player prop markets (any market kind other than game/spread/total),
    grouped by game, with the newest prop prediction for each ticker."""
    now = now_ms()
    preds = _latest_prop_predictions(con, sport, now)
    by_game: dict[str, dict] = {}
    for r in _window_markets(con, sport, now):
        if r["market_kind"] in CORE_KINDS:
            continue
        key = game_key(r["event_ticker"])
        if key not in by_game:
            away, home = teams_from_game_key(key)
            by_game[key] = {"key": key, "when_ms": r["when_ms"], "away": away, "home": home, "markets": []}
        g = by_game[key]
        m = {k: r[k] for k in ("ticker", "market_kind", "title", "yes_sub_title", "strike", "status")}
        m["quote"] = latest_quote(con, r["venue"], r["ticker"])
        p = preds.get(r["ticker"])
        if p:
            p_yes = p.get("p_yes")
            ask, bid = m["quote"]["ask"], m["quote"]["bid"]
            p["yes_edge_at_ask"] = p_yes - ask if p_yes is not None and ask is not None else None
            p["no_edge_at_ask"] = (1 - p_yes) - (1 - bid) if p_yes is not None and bid is not None else None
        m["prediction"] = p
        m["team"] = team_info((p or {}).get("team"))
        pid = (p or {}).get("player_id")
        if pid is not None and str(pid).isdigit():
            initials = "".join(w[0] for w in str(p.get("player") or "").split()[:2])
            m["player_photo"] = f"/img/player/{pid}.png?i={quote(initials)}"
        g["markets"].append(m)
    out = sorted(by_game.values(), key=lambda g: (g["when_ms"] or 0, g["key"]))
    return out


# -- news ------------------------------------------------------------------------


def news(con: sqlite3.Connection, sport: str = "nba", limit: int = 60) -> list[dict]:
    if not table_exists(con, "news_events"):
        return []
    cols = columns(con, "news_events")
    order = "COALESCE(detected_ms, ts_ms)" if {"detected_ms", "ts_ms"} <= cols else "rowid"
    conds, params = [], []
    if "sport" in cols:
        conds.append("sport=?")
        params.append(sport)
    if "is_baseline" in cols:  # first-run snapshot rows aren't news
        conds.append("COALESCE(is_baseline, 0)=0")
    where = ("WHERE " + " AND ".join(conds)) if conds else ""
    params = tuple(params) + (limit,)
    rows = con.execute(f"SELECT * FROM news_events {where} ORDER BY {order} DESC LIMIT ?", params)
    return [{k: r[k] for k in r.keys() if k != "raw_json"} for r in rows]


# -- price history ---------------------------------------------------------------


def history(con: sqlite3.Connection, ticker: str, hours: float = 24, points: int = 120,
            venue: str = "kalshi") -> list[list]:
    """[[ts_ms, mid], ...] from book checkpoints, thinned to about `points`."""
    since = now_ms() - int(hours * 3_600_000)
    rows = con.execute(
        "SELECT ts_ms, best_yes_bid, best_yes_ask FROM book_snapshots"
        " WHERE venue=? AND ticker=? AND ts_ms >= ? ORDER BY ts_ms", (venue, ticker, since)).fetchall()
    pts = [[r[0], (r[1] + r[2]) / 2] for r in rows if r[1] is not None and r[2] is not None]
    if len(pts) > points:
        step = len(pts) / points
        pts = [pts[int(i * step)] for i in range(points)] + [pts[-1]]
    return pts


# -- trading (placeholder until the bot exists) ---------------------------------


def bot(con: sqlite3.Connection) -> dict:
    """Positions, orders and controls arrive with the trading bot. Until then
    the dashboard shows this so the layout already has a home for them."""
    return {"exists": False, "positions": [], "orders": [], "paused": None}


def env_ms(name: str) -> int | None:
    """Read an ISO timestamp or epoch-ms value from the environment."""
    from datetime import datetime

    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    if raw.isdigit():
        return int(raw)
    try:
        return int(datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp() * 1000)
    except ValueError:
        return None
