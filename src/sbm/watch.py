"""Server-side watchdog: `python -m sbm.watch`, every 5 min from sbm-watch.timer.

systemd saying "active" has not meant "working" here (loops died or hung while
the process stayed up), so this goes by the age of the data each service
writes. It
  1. saves the result to data/watch.json, which the dashboard serves at
     /api/ping so a check from outside needs no ssh (and no PIN if Ben
     allows it: PING_PUBLIC in dashboard/server.py),
  2. keeps a history of problems with start and end times, so days with an
     outage can be flagged when the paper results are read,
  3. prints the one service that should be restarted, if any. The caller
     (deploy/sbm-watch.sh, root) does the restart.

/api/ping may be public: nothing here may contain money, bets or account details.
Standard library only, so it stays cheap on the one-CPU server.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

PT = ZoneInfo("America/Los_Angeles")
MIN = 60_000
HOUR = 60 * MIN
WATCH_FILE = "watch.json"
REV_FILE = "deployed_rev"       # written by deploy/setup_server.sh

GAP_MS = 20 * MIN               # no check for this long: the server itself was down
KEEP_MS = 30 * 24 * HOUR
MIN_FREE_BYTES = 3 * 10**9      # sbm-diskguard stops the logger on purpose at 1.5 GB
RESTART_GAP_MS = HOUR
RESTARTS_PER_DAY = 4
# Restart only what has been stale this long, on two checks in a row. Far above
# what a busy night or a deploy causes, because a restart isn't free either.
RESTART_AFTER_MS = {"sbm-logger": 20 * MIN, "sbm-news": 45 * MIN, "sbm-live": 45 * MIN, "sbm-paper": 30 * MIN}


def _one(con: sqlite3.Connection, sql: str, args: tuple = ()):
    """First column of the first row; None if there's no row or no such table yet."""
    try:
        row = con.execute(sql, args).fetchone()
    except sqlite3.OperationalError as e:
        if "no such" in str(e):
            return None
        raise
    return row[0] if row else None


def dashboard_ok(port: int | None = None) -> bool:
    port = port or int(os.environ.get("SBM_DASH_PORT") or 8080)
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f"http://127.0.0.1:{port}/api/auth", timeout=20) as r:
            return r.status == 200
    except OSError:
        return False


def check(con: sqlite3.Connection, data_dir: Path, now: int, dashboard: bool = True) -> dict:
    """Ages in ms (None = never), the problems they amount to, and the services behind them."""
    hb = _one(con, "SELECT value FROM collector_status WHERE key='heartbeat_ms'")
    news = {}
    try:
        news = dict(con.execute("SELECT source, last_ok_ms FROM news_sources_status"))
    except sqlite3.OperationalError as e:
        if "no such" not in str(e):
            raise
    feed = {s: _one(con, "SELECT last_ok_ms FROM live_feed_status WHERE source=?", (s,))
            for s in ("kalshi", "kalshi_discovery")}
    live = _one(con, "SELECT COUNT(*) FROM live_games WHERE period>=1 AND final_ms IS NULL"
                     " AND start_ms BETWEEN ? AND ?", (now - 5 * HOUR, now)) or 0
    soon = _one(con, "SELECT COUNT(*) FROM live_games WHERE final_ms IS NULL AND start_ms BETWEEN ? AND ?",
                (now, now + 3 * HOUR)) or 0
    acct = None
    try:
        acct = con.execute("SELECT id, status, updated_ms, halt_reason, created_ms FROM paper_accounts"
                           " WHERE status!='archived' ORDER BY id DESC LIMIT 1").fetchone()
    except sqlite3.OperationalError as e:
        if "no such" not in str(e):
            raise
    last = {
        "logger": int(float(hb)) if hb else None,
        "prices": _one(con, "SELECT ts_ms FROM top_of_book ORDER BY id DESC LIMIT 1"),
        "news": max((v for v in news.values() if v), default=None),
        "injury_report": news.get("nba_injury_report"),
        "lineups": news.get("nba_lineups"),
        "scores": feed["kalshi"],
        "game_search": feed["kalshi_discovery"],
        "paper_bot": acct[2] if acct else None,
        "game_model": _one(con, "SELECT created_ms FROM model_predictions ORDER BY id DESC LIMIT 1"),
        "prop_model": _one(con, "SELECT created_ms FROM prop_predictions ORDER BY id DESC LIMIT 1"),
    }
    age = {k: (max(0, now - v) if v else None) for k, v in last.items()}
    problems: dict[str, str] = {}

    def stale(key: str, limit: int, text: str) -> None:
        if age[key] is None or age[key] > limit:
            problems[key] = text

    stale("logger", 5 * MIN, "The price logger stopped checking in.")
    stale("prices", 2 * MIN if live or soon else HOUR, "Saved prices are behind.")
    stale("news", 30 * MIN, "All injury and lineup news stopped.")
    stale("injury_report", 50 * MIN, "The official injury report hasn't been read.")
    stale("lineups", 15 * MIN, "The nba.com lineups haven't been read.")
    stale("game_search", 20 * MIN, "The score feed stopped looking for games.")
    if live:
        stale("scores", 5 * MIN, "Live scores stopped.")
    stale("paper_bot", 15 * MIN, "The paper bot stopped updating.")
    if soon:  # the bot ignores predictions older than 12 h
        stale("game_model", 8 * HOUR, "Game predictions are old.")
        stale("prop_model", 8 * HOUR, "Player prop predictions are old.")
    if acct and acct[1] != "running":
        problems["paper_paused"] = "The paper bot is paused."
    if not dashboard:
        problems["dashboard"] = "The app doesn't answer."

    du = shutil.disk_usage(data_dir)
    if du.free < 5 * 10**9:
        problems["disk"] = "The main disk is nearly full."
    if not (data_dir / "archive").is_dir():  # a link to the second disk
        problems["storage"] = "The archive storage isn't reachable."
    run = None
    try:
        run = con.execute("SELECT started_ms, finished_ms, error FROM archive_runs ORDER BY id DESC LIMIT 1").fetchone()
    except sqlite3.OperationalError as e:
        if "no such" not in str(e):
            raise
    if not run or now - run[0] > 30 * HOUR:
        problems["cleanup"] = "The nightly cleanup hasn't run."
    elif run[2]:
        problems["cleanup"] = "The last nightly cleanup failed."
    elif not run[1] and now - run[0] > 15 * HOUR:
        problems["cleanup"] = "The nightly cleanup never finished."

    orders = _one(con, "SELECT COUNT(*) FROM paper_orders WHERE account_id=? AND ts_ms>?",
                  (acct[0], now - 24 * HOUR)) if acct else None
    source = {"sbm-logger": "logger", "sbm-news": "news", "sbm-live": "game_search", "sbm-paper": "paper_bot"}
    restart = [s for s, k in source.items()
               if age[k] is not None and age[k] > RESTART_AFTER_MS[s]
               and not (s == "sbm-logger" and du.free < MIN_FREE_BYTES)]
    if not dashboard:
        restart.append("sbm-dashboard")
    return {
        "age_s": {k: None if v is None else round(v / 1000) for k, v in age.items()},
        "games_live": live, "games_soon": soon, "problems": problems, "restart": restart,
        "disk_free_gb": round(du.free / 1e9, 1), "disk_used_pct": round(100 * du.used / du.total, 1),
        "cleanup": {"started_ms": run[0], "finished_ms": run[1], "ok": bool(run[1] and not run[2])} if run else None,
        "paper": {"account": acct[0], "since_ms": acct[4], "status": acct[1], "halted": bool(acct[3]),
                  "orders_24h": orders} if acct else None,
    }


def update(prev: dict, res: dict, now: int) -> tuple[dict, str | None]:
    """Fold one check into the saved state; returns it and the service to restart."""
    outages = [o for o in prev.get("outages") or [] if (o["end_ms"] or now) > now - KEEP_MS]
    last = prev.get("checked_ms")
    if last and now - last > GAP_MS:
        outages.append({"what": "server", "text": "The server or its health check was down.",
                        "start_ms": last, "end_ms": now})
    open_ = {o["what"]: o for o in outages if o["end_ms"] is None}
    for what, o in open_.items():
        if what not in res["problems"]:
            o["end_ms"] = now
    for what, text in res["problems"].items():
        if what not in open_:
            outages.append({"what": what, "text": text, "start_ms": now, "end_ms": None})

    days = dict(prev.get("days") or {})
    day = datetime.fromtimestamp(now / 1000, PT).strftime("%Y-%m-%d")
    d = {"checks": 0, "with_problem": 0, "game_checks": 0, "prices_over_60s": 0, "worst_price_s": 0,
         **days.get(day, {})}
    d["checks"] += 1
    d["with_problem"] += bool(res["problems"])
    if res["games_live"] or res["games_soon"]:
        price = res["age_s"]["prices"]
        d["game_checks"] += 1
        d["prices_over_60s"] += price is None or price > 60
        d["worst_price_s"] = max(d["worst_price_s"], price or 0)
    days[day] = d
    days = dict(sorted(days.items())[-30:])

    restarts = [r for r in prev.get("restarts") or [] if r["ms"] > now - KEEP_MS]
    pick = None
    for svc in res["restart"]:
        mine = [r["ms"] for r in restarts if r["service"] == svc]
        if (svc in (prev.get("restart") or []) and not any(t > now - RESTART_GAP_MS for t in mine)
                and sum(t > now - 24 * HOUR for t in mine) < RESTARTS_PER_DAY):
            pick = svc  # one at a time: on a starved CPU restarting everything makes it worse
            restarts.append({"service": svc, "ms": now})
            break
    return {"checked_ms": now, **res, "outages": outages[-300:], "restarts": restarts[-100:], "days": days}, pick


def load(data_dir: Path) -> dict:
    try:
        out = json.loads((Path(data_dir) / WATCH_FILE).read_text())
        return out if isinstance(out, dict) else {}
    except (OSError, ValueError):
        return {}


def ping(data_dir: Path) -> dict | None:
    """What /api/ping answers: the last check and the history."""
    out = load(data_dir)
    if not out:
        return None
    try:
        out["version"] = (Path(data_dir) / REV_FILE).read_text().strip()[:12] or None
    except OSError:
        out["version"] = None
    return {"now_ms": int(time.time() * 1000), **out}


def _unreadable() -> dict:
    return {"age_s": {"prices": None}, "games_live": 0, "games_soon": 0, "restart": [],
            "problems": {"database": "The database can't be read."}}


def main() -> None:
    from .config import Settings

    db = Settings.from_env().db_path  # also loads .env (SBM_DASH_PORT)
    now = int(time.time() * 1000)
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10)
        try:
            res = check(con, db.parent, now, dashboard_ok())
        finally:
            con.close()
    except sqlite3.Error as e:
        print(f"database: {e}", file=sys.stderr)
        res = _unreadable()
    state, pick = update(load(db.parent), res, now)
    tmp = db.parent / (WATCH_FILE + ".tmp")
    tmp.write_text(json.dumps(state))
    tmp.replace(db.parent / WATCH_FILE)
    for what, text in res["problems"].items():
        print(f"{what}: {text}", file=sys.stderr)
    if pick:
        print(pick)


if __name__ == "__main__":
    main()
