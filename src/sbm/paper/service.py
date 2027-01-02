"""`sbm paper run`: the always-on paper trader (systemd unit sbm-paper).

Every `cycle_s` seconds it runs one engine step against the live data. In
the background it keeps the models' predictions fresh by running the same
commands a person would (`sbm model predict`, `sbm model props-predict`)
as child processes, so a crash or memory spike there can't take the trader
down.

Control: the dashboard writes data/paper_control.json
  {"account_id": 1, "status": "paused"|"running", "updated_ms": ...}
  {"reset": true, "start_cash": 100, "updated_ms": ...}
and the engine applies it on its next cycle. Bet now / Veto on a waiting order
go through data/paper_commands.json {"commands": [{"id", "order_id", "action":
"take"|"veto", "ms"}]} and cash out on an open bet as {"position_id", "action":
"sell"} (sbm.dashboard.paper.write_command).
"""

from __future__ import annotations

import logging
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import schema
from .engine import EngineConfig, PaperEngine, now_ms
from .market import LiveMarketData

log = logging.getLogger(__name__)


class PredictionRefresher(threading.Thread):
    """Re-runs the prediction commands on a schedule while games are near.
    While a game is live, only injury or lineup news starts a run."""

    def __init__(self, db_path: Path, stop: threading.Event, *, game_every_s: float = 3600,
                 props_every_s: float = 1800, lookahead_h: float = 30.0):
        super().__init__(daemon=True, name="prediction-refresh")
        self.db_path = db_path
        self.stop = stop
        self.jobs = [
            ("game model", [sys.executable, "-m", "sbm.cli", "model", "predict", "--days", "1.5"], game_every_s),
            ("prop model", [sys.executable, "-m", "sbm.cli", "model", "props-predict", "--days", "1.5"],
             props_every_s),
            # score yesterday's settled predictions against Kalshi (cheap; reruns are idempotent)
            ("scorecard", [sys.executable, "-m", "sbm.cli", "model", "scorecard", "--days", "3"], 6 * 3600),
        ]
        self.last_run: dict[str, float] = {}
        self.last_start_ms: dict[str, int] = {}  # wall clock at the start of each job's last run
        self.lookahead_h = lookahead_h
        self.news_window_ms = 4 * 3600_000  # re-price on news for games tipping within this
        self.news_min_gap_s = {"game model": 600.0, "prop model": 60.0}

    def _news_since(self, since_ms: int) -> bool:
        """Has the injury report or nba.com lineup changed since `since_ms` for
        a game that tips soon? Then the predictions the paper trader is using
        are stale and it holds those bets until a fresh run."""
        from .strategies import NEWS_SOURCES

        try:
            con = schema.connect(str(self.db_path))
            try:
                t = now_ms()
                row = con.execute(
                    f"""SELECT 1 FROM news_events e JOIN news_games g
                          ON g.sport=e.sport AND g.game_date=e.game_date AND e.matchup=g.away||'@'||g.home
                        WHERE e.sport='nba' AND e.is_baseline=0
                          AND e.source IN ({','.join('?' * len(NEWS_SOURCES))})
                          AND e.detected_ms>? AND e.headline NOT LIKE '%, position %'
                          AND g.tip_ms>? AND g.tip_ms<=? LIMIT 1""",
                    (*NEWS_SOURCES, since_ms, t, t + self.news_window_ms)).fetchone()
                return row is not None
            finally:
                con.close()
        except Exception as e:  # no news tables yet: just keep the schedule
            log.debug("news check failed: %s", e)
            return False

    def _game_live(self) -> bool:
        """Is a game being played right now? The server has one slow CPU, and a
        model run takes it from the price feed for 20-50 minutes."""
        try:
            con = schema.connect(str(self.db_path))
            try:
                t = now_ms()
                # recent updates only, so a game whose feed died can't hold the schedule
                # (45 min: the score row doesn't change during halftime)
                return con.execute(
                    """SELECT 1 FROM live_games WHERE period>=1 AND final_ms IS NULL
                       AND start_ms BETWEEN ? AND ? AND updated_ms>? LIMIT 1""",
                    (t - 5 * 3600_000, t + 1800_000, t - 45 * 60_000)).fetchone() is not None
            finally:
                con.close()
        except Exception as e:  # no live tables yet: just keep the schedule
            log.debug("live game check failed: %s", e)
            return False

    def _games_soon(self) -> bool:
        try:
            con = schema.connect(str(self.db_path))
            try:
                horizon = now_ms() + int(self.lookahead_h * 3600_000)
                for q in ("SELECT 1 FROM live_games WHERE start_ms BETWEEN ? AND ? LIMIT 1",
                          "SELECT 1 FROM markets WHERE market_kind='game' AND occurrence_time_ms BETWEEN ? AND ?"
                          " LIMIT 1"):
                    try:
                        if con.execute(q, (now_ms() - 3600_000, horizon)).fetchone():
                            return True
                    except Exception:
                        continue
                return False
            finally:
                con.close()
        except Exception:
            return True

    def run(self) -> None:
        while not self.stop.is_set():
            if self._games_soon():
                for name, cmd, every in self.jobs:
                    if self.stop.is_set():
                        break
                    since = time.monotonic() - self.last_run.get(name, -1e9)
                    # while a game is live only injury/lineup news starts a run
                    due = since >= every and not self._game_live()
                    if not due and name in self.news_min_gap_s and since >= self.news_min_gap_s[name]:
                        due = self._news_since(self.last_start_ms.get(name, 0))
                        if due:
                            log.info("lineup/injury news since the last %s run: re-pricing now", name)
                    if not due:
                        continue
                    self.last_run[name] = time.monotonic()
                    self.last_start_ms[name] = now_ms()
                    # the scorecard is optional: never let it hold up prediction refreshes
                    self._run(name, cmd, timeout=300 if name == "scorecard" else 3600)
            self.stop.wait(20)

    def _run(self, name: str, cmd: list[str], timeout: float = 3600) -> None:
        log.info("refreshing %s predictions", name)
        t = time.monotonic()
        try:
            p = subprocess.run(["nice", "-n", "10", *cmd], capture_output=True, text=True, timeout=timeout,
                               env=os.environ | {"SBM_DB_PATH": str(self.db_path)})
            tail = (p.stdout or "").strip().splitlines()[-1:] + (p.stderr or "").strip().splitlines()[-3:]
            if p.returncode == 0:
                log.info("%s predictions done in %.0fs: %s", name, time.monotonic() - t, " | ".join(tail[:1]))
            else:
                log.warning("%s predictions failed (exit %s): %s", name, p.returncode, " | ".join(tail))
        except Exception as e:  # keep trading on the last good predictions
            log.warning("%s predictions failed: %s", name, e)


def run(settings, *, cycle_s: float = 20.0, duration: float | None = None, refresh: bool = True,
        start_cash: float = 100.0) -> None:
    db_path = Path(settings.db_path)
    con = schema.connect(str(db_path))
    md = LiveMarketData(con)
    control = Path(os.environ.get("SBM_PAPER_CONTROL", db_path.parent / "paper_control.json"))
    from .strategies import Window

    open_h = float(os.environ.get("SBM_PAPER_OPEN_HOURS", "3"))  # how long before tip-off betting starts
    commands = Path(os.environ.get("SBM_PAPER_COMMANDS", db_path.parent / "paper_commands.json"))
    cfg = EngineConfig(start_cash=start_cash, control_path=control, commands_path=commands, news_feed_check=True, clock=now_ms,
                       window=Window(open_before_ms=int(open_h * 3600_000)))
    engine = PaperEngine(con, md, cfg)
    stop = threading.Event()

    def _stop(*_):
        stop.set()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    if refresh:
        PredictionRefresher(db_path, stop).start()
    t_end = time.monotonic() + duration if duration else None
    log.info("paper trader running: db=%s control=%s cycle=%ss (no real orders are ever sent)",
             db_path, control, cycle_s)
    fails = 0
    while not stop.is_set():
        t0 = time.monotonic()
        try:
            engine.step()
            fails = 0
        except Exception:
            fails += 1
            log.exception("paper cycle failed (%d in a row)", fails)
        if t_end and time.monotonic() >= t_end:
            break
        stop.wait(max(1.0, cycle_s - (time.monotonic() - t0)))
    con.close()
