"""`sbm paper replay`: run the engine over logged data, clock step by clock
step, as if it had been live. The engine only ever sees data stamped at or
before its clock, so a replay can't peek at the future. Use a copy of the
database: the replay writes paper_* rows into it."""

from __future__ import annotations

import sqlite3
from dataclasses import replace

from . import schema
from .engine import EngineConfig, PaperEngine
from .market import DbMarketData


def replay(db_path: str, start_ms: int, end_ms: int, *, step_s: float = 30.0,
           cfg: EngineConfig | None = None, fresh: bool = True) -> dict:
    con = schema.connect(db_path)
    if fresh:
        for t in ("paper_accounts", "paper_orders", "paper_trades", "paper_positions", "paper_equity",
                  "paper_log", "paper_groups"):
            con.execute(f"DELETE FROM {t}")
    md = DbMarketData(con)
    eng = PaperEngine(con, md, cfg or EngineConfig())
    t = start_ms
    while t <= end_ms:
        eng.step(t)
        t += int(step_s * 1000)
    return summary(con)


def summary(con: sqlite3.Connection) -> dict:
    con.row_factory = sqlite3.Row
    acct = con.execute("SELECT * FROM paper_accounts WHERE status!='archived' ORDER BY id DESC LIMIT 1").fetchone()
    if not acct:
        return {}
    aid = acct["id"]
    pos_val = con.execute("SELECT COALESCE(SUM(count*COALESCE(mark_price,avg_price)),0) FROM paper_positions"
                          " WHERE account_id=? AND status='open'", (aid,)).fetchone()[0]
    by = [dict(r) for r in con.execute(
        "SELECT strategy, COUNT(*) AS bets, SUM(status='settled') AS settled,"
        " SUM(CASE WHEN status='settled' AND pnl>0 THEN 1 ELSE 0 END) AS won,"
        " ROUND(SUM(cost+fees),2) AS staked, ROUND(SUM(fees),4) AS fees,"
        " ROUND(SUM(CASE WHEN status='settled' THEN pnl ELSE 0 END),2) AS realized"
        " FROM paper_positions WHERE account_id=? GROUP BY strategy", (aid,))]
    orders = [dict(r) for r in con.execute(
        "SELECT order_type, status, COUNT(*) n, SUM(filled) filled FROM paper_orders WHERE account_id=?"
        " GROUP BY 1,2", (aid,))]
    return {"account": dict(acct), "positions_value": round(pos_val, 4),
            "equity": round(acct["cash"] + pos_val, 4), "by_strategy": by, "orders": orders}
