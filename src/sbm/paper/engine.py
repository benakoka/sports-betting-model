"""The paper trading engine. One `step(now_ms)` is one cycle:

  1. apply the control file (pause / resume / start a fresh account) and the
     app's commands on waiting orders (bet now at the ask, or veto)
  2. settle positions whose markets have a result
  3. run the trade tape against resting maker orders; pull stale ones
  4. mark open positions at what they'd sell for now (our side's best bid)
  5. risk rules: daily loss limit, minimum bankroll
  6. if running: turn strategy candidates into orders
  7. record equity (once a minute)

Money is tracked like a Kalshi account: buying costs price x contracts plus
the fee, a settled contract pays $1 (or Kalshi's fair price if the market is
voided), and nothing is charged at settlement. Resting orders reserve their
cost from available cash, the way Kalshi holds buying power.
"""

from __future__ import annotations

import dataclasses

import json
import logging
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Callable
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from . import fees as F
from . import strategies as S
from .fills import maker_progress, maker_queue_ahead, taker_fill
from .market import Book, DbMarketData
from .sizing import SizingRules, contracts_for, kelly_fraction, shrunk_p

log = logging.getLogger(__name__)
PT = ZoneInfo("America/Los_Angeles")
TICK = 0.01


@dataclass
class EngineConfig:
    start_cash: float = 100.0
    strategies: tuple[str, ...] = ("game_model", "prop_model")
    rules: SizingRules = field(default_factory=SizingRules)
    window: S.Window = field(default_factory=S.Window)
    maker_expire_before_ms: int = 60_000   # pull resting orders 1 min before tip
    control_path: Path | None = None
    commands_path: Path | None = None      # app's "Bet now" / "Veto" on waiting orders
    command_max_age_ms: int = 600_000      # ignore commands older than this (e.g. after downtime)
    equity_every_ms: int = 60_000
    skip_log_every_ms: int = 3600_000      # repeat the same "skipped" note at most hourly
    news_feed_check: bool = False          # live: hold bets when the news feeds are behind or a report is due
    # Live: the real time. A cycle can take minutes on a busy server, so the time it
    # started is too old for the last checks before a bet. None (replay): cycle time.
    clock: Callable[[], int] | None = None
    props_need_lineups: bool = True        # bet props only once nba.com lists both starting fives

    def settings_json(self) -> str:
        d = self.rules.as_dict()
        d.update({"strategies": list(self.strategies),
                  "bet_window": f"{self.window.open_before_ms // 3600_000} h to "
                                f"{self.window.close_before_ms // 60_000} min before tip-off",
                  "order_types": "taker (fills at once at Kalshi's displayed offers) or maker "
                                 "(rests at the best bid, fills only when the real trade tape reaches it)",
                  "manual_orders": "Bet now (buy at Kalshi's ask) or Veto (cancel, never bet that market "
                                   "again) on a waiting order, from the app",
                  "cash_out": "Cash out an open bet from the app at Kalshi's current bid (taker fee); "
                              "the bot then leaves that market alone",
                  "fees": "Kalshi's: taker 0.07*C*P*(1-P); maker 0.0175*C*P*(1-P) on game markets, 0 on props"})
        return json.dumps(d)


def now_ms() -> int:
    return int(time.time() * 1000)


class PaperEngine:
    def __init__(self, con: sqlite3.Connection, md: DbMarketData, cfg: EngineConfig | None = None):
        from .schema import SCHEMA

        self.con = con
        self.con.row_factory = sqlite3.Row
        self.con.executescript(SCHEMA)
        self.md = md
        self.cfg = cfg or EngineConfig()
        self._last_equity_ms = 0
        self._skip_seen: dict[tuple, int] = {}
        self._day_start: tuple[str, float] | None = None
        self._depth = 0
        self._done_cmds: set[str] = set()

    @contextmanager
    def _tx(self):
        """Short write transaction. Never held across network calls: the logger
        writes to the same file thousands of times a minute."""
        if self._depth == 0:
            self.con.execute("BEGIN IMMEDIATE")
        self._depth += 1
        try:
            yield
        except BaseException:
            self._depth -= 1
            if self._depth == 0:
                self.con.execute("ROLLBACK")
            raise
        self._depth -= 1
        if self._depth == 0:
            self.con.execute("COMMIT")

    # ------------------------------------------------------------------ account
    def account(self) -> sqlite3.Row:
        row = self.con.execute(
            "SELECT * FROM paper_accounts WHERE status!='archived' ORDER BY id DESC LIMIT 1").fetchone()
        if row:
            cur = self.cfg.settings_json()
            if row["settings_json"] != cur:  # rules changed by a deploy: show (and use) the new ones
                with self._tx():
                    self.con.execute("UPDATE paper_accounts SET settings_json=? WHERE id=?", (cur, row["id"]))
                row = self.con.execute("SELECT * FROM paper_accounts WHERE id=?", (row["id"],)).fetchone()
            return row
        return self._new_account(self.cfg.start_cash, self.md.now_ms)

    def _new_account(self, cash: float, ts: int) -> sqlite3.Row:
        with self._tx():
            return self._new_account_writes(cash, ts)

    def _new_account_writes(self, cash: float, ts: int) -> sqlite3.Row:
        cur = self.con.execute(
            "INSERT INTO paper_accounts (name, start_cash, cash, status, settings_json, created_ms, updated_ms)"
            " VALUES (?,?,?,?,?,?,?)",
            (f"Paper ${cash:,.0f}", cash, cash, "running", self.cfg.settings_json(), ts, ts))
        aid = cur.lastrowid
        self._log(aid, ts, "info", None, None,
                  f"Started a paper account with ${cash:,.2f} of fake money. Bets use Kalshi's real "
                  "prices and fees, but no real orders are sent.")
        self._last_equity_ms = 0
        self._day_start = None
        return self.con.execute("SELECT * FROM paper_accounts WHERE id=?", (aid,)).fetchone()

    def apply_control(self, ts: int) -> None:
        path = self.cfg.control_path
        if not path or not path.exists():
            return
        try:
            ctl = json.loads(path.read_text())
        except (OSError, ValueError):
            return
        acct = self.account()
        upd = int(ctl.get("updated_ms") or 0)
        if ctl.get("reset") and upd > acct["created_ms"]:
            cash = float(ctl.get("start_cash") or self.cfg.start_cash)
            if cash <= 0:
                cash = self.cfg.start_cash
            self._archive(acct, ts)
            self._new_account(cash, max(ts, upd))
            return
        status = ctl.get("status")
        if status in ("running", "paused") and (ctl.get("account_id") in (None, acct["id"])):
            if status != acct["status"]:
                self.con.execute("UPDATE paper_accounts SET status=?, updated_ms=? WHERE id=?",
                                 (status, ts, acct["id"]))
                self._log(acct["id"], ts, "info", None, None,
                          "Paused: no new bets. Open bets still settle." if status == "paused"
                          else "Resumed: placing bets again.")
                if status == "paused":
                    self._cancel_resting(acct["id"], ts, "paused")

    # ------------------------------------------------------------------ app commands
    def apply_commands(self, aid: int, ts: int) -> None:
        """Run "take" / "veto" commands the app queued for waiting orders. Each runs
        once; a command for an order that is no longer waiting does nothing."""
        path = self.cfg.commands_path
        if not path or not path.exists():
            return
        try:
            cmds = json.loads(path.read_text()).get("commands") or []
        except (OSError, ValueError, AttributeError):
            return
        for c in cmds:
            cid = str(c.get("id") or "")
            if not cid or cid in self._done_cmds:
                continue
            self._done_cmds.add(cid)
            if ts - int(c.get("ms") or 0) > self.cfg.command_max_age_ms:
                continue
            if c.get("action") == "sell":
                try:
                    p = self.con.execute("SELECT * FROM paper_positions WHERE id=? AND account_id=? AND status='open'",
                                         (int(c.get("position_id")), aid)).fetchone()
                    if p is not None:
                        self.sell_position(p, ts)
                except (TypeError, ValueError):
                    pass
                except Exception:  # one bad command must not stop the trader
                    log.exception("app command %s failed", cid)
                continue
            try:
                o = self.con.execute("SELECT * FROM paper_orders WHERE id=? AND account_id=? AND status='resting'",
                                     (int(c.get("order_id")), aid)).fetchone()
            except (TypeError, ValueError):
                continue
            if o is None:
                continue
            try:
                if c.get("action") == "veto":
                    self.veto_order(o, ts)
                elif c.get("action") == "take":
                    self.take_order(o, ts)
            except Exception:  # one bad command must not stop the trader
                log.exception("app command %s failed", cid)

    def sell_position(self, p: sqlite3.Row, ts: int) -> int:
        """Cash out an open bet now: sell into Kalshi's real bids for our side (taker
        fee), at most 2c below the best bid. Whatever the bids can't absorb stays
        open. The bot won't buy that market again. Returns contracts sold."""
        aid, side, tk = p["account_id"], p["side"], p["ticker"]
        book = self.md.book(tk)
        bids = book.bids(side) if book else []
        label = p["title"] or tk
        if not bids:
            with self._tx():
                self._log(aid, ts, "warn", p["strategy"], tk, f"Couldn't cash out {label}: nobody is bidding for it on "
                                                               "Kalshi right now. The bet is still open.")
            return 0
        floor = bids[0][0] - 2 * TICK
        left, levels = p["count"], []
        for price, size in bids:
            if price < floor - 1e-9 or left <= 0:
                break
            take = min(left, int(size + 1e-9))
            if take > 0:
                levels.append((price, take))
                left -= take
        n = p["count"] - left
        if n < 1:
            with self._tx():
                self._log(aid, ts, "warn", p["strategy"], tk, f"Couldn't cash out {label}: not enough bids near the "
                                                               "best price. The bet is still open.")
            return 0
        gross = sum(pr * q for pr, q in levels)
        fee = F.order_fee(levels, maker=False, maker_fee_series=F.has_maker_fee(tk))
        frac = n / p["count"]
        cost, buy_fees = p["cost"] * frac, p["fees"] * frac
        pnl = round(gross - fee - cost - buy_fees, 6)
        avg = gross / n
        with self._tx():
            if n == p["count"]:
                pid = p["id"]
                self.con.execute(
                    "UPDATE paper_positions SET status='closed', result='sold', closed_ms=?, payout=?, pnl=?, fees=fees+?,"
                    " mark_price=?, mark_ms=? WHERE id=?", (ts, round(gross, 6), pnl, fee, avg, ts, pid))
            else:  # partial: the sold part becomes its own closed row, the rest stays open
                self.con.execute(
                    "UPDATE paper_positions SET count=count-?, cost=cost-?, fees=fees-? WHERE id=?",
                    (n, cost, buy_fees, p["id"]))
                cols = [r[1] for r in self.con.execute("PRAGMA table_info(paper_positions)") if r[1] != "id"]
                row = {k: p[k] for k in cols}
                row.update(count=n, cost=cost, fees=buy_fees + fee, status="closed", result="sold", closed_ms=ts,
                           payout=round(gross, 6), pnl=pnl, mark_price=avg, mark_ms=ts)
                self.con.execute(f"INSERT INTO paper_positions ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                                 [row[k] for k in cols])
            self.con.execute("UPDATE paper_accounts SET cash=cash+?, realized_pnl=realized_pnl+?, fees_paid=fees_paid+?"
                             " WHERE id=?", (gross - fee, pnl, fee, aid))
            self.con.execute(
                "INSERT INTO paper_trades (account_id, order_id, ts_ms, ticker, event_ticker, game_key, market_kind, title,"
                " player_id, player_name, side, action, count, price, fee, order_type, model_p, strategy, reason)"
                " VALUES (?,NULL,?,?,?,?,?,?,?,?,?,'sell',?,?,?,'taker',?,?,?)",
                (aid, ts, tk, p["event_ticker"], p["game_key"], p["market_kind"], p["title"], p["player_id"],
                 p["player_name"], side, n, round(avg, 6), fee, p["model_p"], p["strategy"], "cashed out from the app"))
            self.con.execute("INSERT OR IGNORE INTO paper_vetoes (account_id, ticker, ts_ms, order_id) VALUES (?,?,?,NULL)",
                             (aid, tk, ts))
            self._log(aid, ts, "info", p["strategy"], tk,
                      f"Cashed out {n} x {label} {side.upper()} at {avg * 100:.1f}c from the app: ${gross:,.2f} minus "
                      f"${fee:,.2f} fee, {'+' if pnl >= 0 else '-'}${abs(pnl):,.2f} overall"
                      + (f"; {left} still open (no more bids nearby)." if left else "."))
        return n

    def veto_order(self, o: sqlite3.Row, ts: int) -> None:
        with self._tx():
            self._close_order(o, ts, "cancelled", "vetoed in the app; the bot won't bet this market again")
            self.con.execute("INSERT OR IGNORE INTO paper_vetoes (account_id, ticker, ts_ms, order_id) VALUES (?,?,?,?)",
                             (o["account_id"], o["ticker"], ts, o["id"]))

    def take_order(self, o: sqlite3.Row, ts: int) -> int:
        """Buy a waiting order's remaining contracts now at Kalshi's real offers (taker
        fee), up to 2c above the best ask and what cash allows. Returns contracts bought."""
        aid, side, tk = o["account_id"], o["side"], o["ticker"]
        left = o["count"] - o["filled"]
        book = self.md.book(tk)
        ask = book.best_ask(side) if book else None
        label = o["title"] or tk
        if ask is None or left < 1:
            with self._tx():
                self._log(aid, ts, "warn", o["strategy"], tk,
                          f"Couldn't bet {label} now: nobody is offering it on Kalshi. Still waiting at "
                          f"{o['price'] * 100:.0f}c.")
            return 0
        maker_series = F.has_maker_fee(tk)
        acct = self.con.execute("SELECT cash FROM paper_accounts WHERE id=?", (aid,)).fetchone()
        mine = left * o["price"] + F.order_fee([(o["price"], left)], maker=True, maker_fee_series=maker_series)
        free = acct["cash"] - (self._reserved(aid) - mine)
        unit = ask + 2 * TICK + F.order_fee([(ask, 10)], maker=False, maker_fee_series=maker_series) / 10
        n = min(left, int(free // unit)) if unit > 0 else 0
        fill = taker_fill(book, side, n, ask + 2 * TICK) if n >= 1 else None
        if not fill or fill.count < 1:
            with self._tx():
                self._log(aid, ts, "warn", o["strategy"], tk,
                          f"Couldn't bet {label} now: not enough cash for one contract at {ask * 100:.0f}c.")
            return 0
        fee = F.order_fee(fill.levels, maker=False, maker_fee_series=maker_series)
        with self._tx():
            self.con.execute("UPDATE paper_orders SET filled=?, status='filled', status_reason=?, updated_ms=?"
                             " WHERE id=?", (o["filled"] + fill.count,
                                             "bet now from the app at Kalshi's ask" +
                                             (f" ({left - fill.count} not bought)" if fill.count < left else ""),
                                             ts, o["id"]))
            self._record_fill(o, fill.count, fill.levels, fee, ts, "taker")
        return fill.count

    def _archive(self, acct: sqlite3.Row, ts: int) -> None:
        aid = acct["id"]
        self._cancel_resting(aid, ts, "account reset")
        self.con.execute("UPDATE paper_accounts SET status='archived', updated_ms=? WHERE id=?", (ts, aid))
        self._log(aid, ts, "info", None, None, "Account archived; a fresh one replaces it.")

    # ------------------------------------------------------------------ cycle
    def step(self, ts: int | None = None) -> None:
        ts = ts if ts is not None else now_ms()
        self.md.now_ms = ts
        with self._tx():
            self.apply_control(ts)
        acct = self.account()
        aid = acct["id"]
        self.apply_commands(aid, ts)
        self.settle(aid, ts)
        self._expire_settled_orders(aid, ts)
        self.work_resting(aid, ts)
        pos_value = self.mark(aid, ts)
        acct = self.account()
        equity = acct["cash"] + pos_value
        halt = self.risk_check(acct, equity, ts)
        if acct["status"] != "running":
            self._activity(aid, "Paused: not placing new bets. Open bets still settle.")
        elif halt:
            self._activity(aid, halt)
        else:
            self.decide(acct, equity, ts)
        acct = self.account()
        pos_value = self._positions_value(aid)
        with self._tx():
            self.con.execute("UPDATE paper_accounts SET updated_ms=? WHERE id=?", (ts, aid))
            if ts - self._last_equity_ms >= self.cfg.equity_every_ms:
                self.con.execute(
                    "INSERT OR REPLACE INTO paper_equity VALUES (?,?,?,?,?)",
                    (aid, ts, round(acct["cash"], 6), round(pos_value, 6),
                     round(acct["cash"] + pos_value, 6)))
        if ts - self._last_equity_ms >= self.cfg.equity_every_ms:
            self._last_equity_ms = ts

    # ------------------------------------------------------------------ settle
    def settle(self, aid: int, ts: int) -> None:
        for p in self.con.execute(
                "SELECT * FROM paper_positions WHERE account_id=? AND status='open'", (aid,)).fetchall():
            r = self.md.result(p["ticker"])
            if not r:
                continue
            value = r.yes_value if p["side"] == "yes" else 1.0 - r.yes_value
            payout = round(p["count"] * value, 6)
            pnl = round(payout - p["cost"] - p["fees"], 6)
            label = p["title"] or p["ticker"]
            outcome = ("won" if value == 1 else "lost" if value == 0 else f"settled at {value:.2f}")
            with self._tx():
                self._settle_one(aid, p, r, value, payout, pnl, ts, label, outcome)

    def _settle_one(self, aid, p, r, value, payout, pnl, ts, label, outcome) -> None:
        self.con.execute(
            "UPDATE paper_positions SET status='settled', result=?, settle_value=?, closed_ms=?,"
            " payout=?, pnl=?, mark_price=?, mark_ms=? WHERE id=? AND status='open'",
            (r.result, value, ts, payout, pnl, value, ts, p["id"]))
        self.con.execute(
            "UPDATE paper_accounts SET cash=cash+?, realized_pnl=realized_pnl+? WHERE id=?",
            (payout, pnl, aid))
        self._log(aid, ts, "info", p["strategy"], p["ticker"],
                  f"{label} ({p['side'].upper()}) {outcome}: {p['count']} contracts paid "
                  f"${payout:,.2f}, {'+' if pnl >= 0 else '-'}${abs(pnl):,.2f} after fees.")

    def _expire_settled_orders(self, aid: int, ts: int) -> None:
        # Resting orders on markets that are over can't fill any more.
        for o in self.con.execute(
                "SELECT * FROM paper_orders WHERE account_id=? AND status='resting'", (aid,)).fetchall():
            if self.md.result(o["ticker"]):
                self._close_order(o, ts, "expired", "market settled")

    # ------------------------------------------------------------------ resting orders
    def work_resting(self, aid: int, ts: int) -> None:
        for o in self.con.execute(
                "SELECT * FROM paper_orders WHERE account_id=? AND status='resting' ORDER BY id", (aid,)).fetchall():
            ts = self._tick(ts)
            hold = self._feed_hold(ts)
            trades = self.md.trades(o["ticker"], o["last_trade_ms"] or o["ts_ms"], ts)
            if o["expires_ms"]:  # the bid is gone at its expiry, even if this cycle runs late (never in-game)
                trades = [t for t in trades if t.ts_ms <= o["expires_ms"]]
            remaining = o["count"] - o["filled"]
            n, q, last_fill = maker_progress(o["side"], o["price"], o["queue_ahead"] or 0.0, remaining, trades)
            last_seen = trades[-1].ts_ms if trades else (o["last_trade_ms"] or o["ts_ms"])
            self.con.execute("UPDATE paper_orders SET queue_ahead=?, last_trade_ms=?, updated_ms=? WHERE id=?",
                             (q, last_seen, ts, o["id"]))
            if n > 0:
                fee = F.order_fee([(o["price"], n)], maker=True, maker_fee_series=F.has_maker_fee(o["ticker"]))
                filled = o["filled"] + n
                st = "filled" if filled >= o["count"] else "resting"
                with self._tx():
                    self._record_fill(o, n, [(o["price"], n)], fee, last_fill or ts, "maker")
                    self.con.execute("UPDATE paper_orders SET filled=?, status=?, updated_ms=? WHERE id=?",
                                     (filled, st, ts, o["id"]))
                if st == "filled":
                    continue
            o = self.con.execute("SELECT * FROM paper_orders WHERE id=?", (o["id"],)).fetchone()
            if o["expires_ms"] and ts >= o["expires_ms"]:
                self._close_order(o, ts, "expired", "pulled before tip-off")
                continue
            if hold and hold[0]:
                self._close_order(o, ts, "cancelled", f"pulled for safety: {hold[1]}")
                continue
            n = self._news_ms(o["game_key"], ts)
            if n is not None and n > o["ts_ms"]:
                self._close_order(o, ts, "cancelled",
                                  "the lineup or injury report changed after this bid; will re-price")
                continue
            book = self.md.book(o["ticker"])
            if book is None:
                continue
            best = book.best_bid(o["side"])
            p_mkt = _side_mid(book, o["side"])
            p_eff = shrunk_p(o["model_p"], p_mkt, self.cfg.rules.shrink_for(o["strategy"], o["ticker"]))
            mfee = F.order_fee([(o["price"], 1)], maker=True, maker_fee_series=F.has_maker_fee(o["ticker"]))
            keep_bar = (self.cfg.rules.learn_min_edge - 0.01 if str(o["strategy"]).endswith("_learn")
                        else self.cfg.rules.min_edge / 2)
            if p_eff - o["price"] - mfee < keep_bar:
                self._close_order(o, ts, "cancelled", "the market moved and the edge is gone")
            elif best is not None and best >= o["price"] + 2 * TICK - 1e-9:
                self._close_order(o, ts, "cancelled", "outbid; will re-bid at the new best price")

    def _close_order(self, o: sqlite3.Row, ts: int, status: str, why: str) -> None:
        self.con.execute("UPDATE paper_orders SET status=?, status_reason=?, updated_ms=? WHERE id=?",
                         (status, why, ts, o["id"]))
        unfilled = o["count"] - o["filled"]
        if unfilled > 0 and status != "filled":
            self._log(o["account_id"], ts, "info", o["strategy"], o["ticker"],
                      f"Order {'cancelled' if status == 'cancelled' else 'expired'} "
                      f"({unfilled} of {o['count']} unfilled) on {o['title'] or o['ticker']}: {why}.")

    def _cancel_resting(self, aid: int, ts: int, why: str) -> None:
        for o in self.con.execute(
                "SELECT * FROM paper_orders WHERE account_id=? AND status='resting'", (aid,)).fetchall():
            self._close_order(o, ts, "cancelled", why)

    # ------------------------------------------------------------------ marks
    def mark(self, aid: int, ts: int) -> float:
        total = 0.0
        marks = []
        for p in self.con.execute(
                "SELECT * FROM paper_positions WHERE account_id=? AND status='open'", (aid,)).fetchall():
            book = self.md.book(p["ticker"])
            mark = book.best_bid(p["side"]) if book else None
            if mark is None:
                mark = p["mark_price"] if p["mark_price"] is not None else p["avg_price"]
                if book is not None:
                    mark = 0.0  # nobody bids for our side: it can't be sold right now
            marks.append((mark, ts, p["id"]))
            total += p["count"] * mark
        if marks:  # prices are read first: one short write, not a commit per bet
            with self._tx():
                self.con.executemany("UPDATE paper_positions SET mark_price=?, mark_ms=? WHERE id=?", marks)
        return total

    def _positions_value(self, aid: int) -> float:
        row = self.con.execute(
            "SELECT COALESCE(SUM(count * COALESCE(mark_price, avg_price)), 0) FROM paper_positions"
            " WHERE account_id=? AND status='open'", (aid,)).fetchone()
        return float(row[0])

    # ------------------------------------------------------------------ risk
    def risk_check(self, acct: sqlite3.Row, equity: float, ts: int) -> str | None:
        day = datetime.fromtimestamp(ts / 1000, PT).strftime("%Y-%m-%d")
        if not self._day_start or self._day_start[0] != day:
            midnight = datetime.fromtimestamp(ts / 1000, PT).replace(hour=0, minute=0, second=0, microsecond=0)
            row = self.con.execute(
                "SELECT equity FROM paper_equity WHERE account_id=? AND ts_ms>=? ORDER BY ts_ms LIMIT 1",
                (acct["id"], int(midnight.timestamp() * 1000))).fetchone()
            self._day_start = (day, float(row[0]) if row else equity)
        start = self._day_start[1]
        halt = None
        if equity < start * (1 - self.cfg.rules.daily_loss_limit):
            tomorrow = (datetime.fromtimestamp(ts / 1000, PT) + timedelta(days=1)).strftime("%a %b %-d")
            halt = (f"Daily loss limit: down {1 - equity / start:.0%} today (limit "
                    f"{self.cfg.rules.daily_loss_limit:.0%}). New bets resume {tomorrow}.")
        elif equity < 2.0:
            halt = "Bankroll below $2: too small to bet. Start a fresh account to keep testing."
        if halt != acct["halt_reason"]:
            self.con.execute("UPDATE paper_accounts SET halt_reason=? WHERE id=?", (halt, acct["id"]))
            if halt:
                self._log(acct["id"], ts, "warn", None, None, halt)
                self._cancel_resting(acct["id"], ts, "risk limit")
        return halt

    # ------------------------------------------------------------------ decide
    def candidates(self, ts: int) -> list[S.Candidate]:
        out: list[S.Candidate] = []
        for name in self.cfg.strategies:
            fn = S.STRATEGIES.get(name)
            if fn:
                out += fn(self.con, ts, self.cfg.window)
        return out

    def _tick(self, ts: int) -> int:
        """The time right now, also for the market data (never before `ts`)."""
        if self.cfg.clock is None:
            return ts
        self.md.now_ms = max(ts, self.cfg.clock())
        return self.md.now_ms

    def _still_ok(self, c: S.Candidate, ts: int) -> bool:
        """The pre-bet checks again, at the moment of the bet: tip-off still ahead,
        no report due or feed gone quiet, no news since the projection."""
        if c.tip_ms - ts < self.cfg.window.close_before_ms or self._feed_hold(ts):
            return False
        n = self._news_ms(c.game_key, ts)
        return n is None or c.pred_ms >= n

    def _feed_hold(self, ts: int) -> tuple[bool, str] | None:
        if not self.cfg.news_feed_check:
            return None
        try:
            return S.news_feed_hold(self.con, ts)
        except sqlite3.Error:  # can't tell: no new bets this cycle, keep the waiting ones
            log.exception("reading news feed status failed")
            return False, "the news feed status can't be read"

    def decide(self, acct: sqlite3.Row, equity: float, ts: int) -> None:
        aid = acct["id"]
        hold = self._feed_hold(ts)
        if hold:
            cands = self.candidates(ts)
            self._activity(aid, f"Waiting to place new bets: {hold[1]}." if cands
                           else self._summary(cands, [], 0, 0, ts))
            return
        busy_tickers = {r[0] for r in self.con.execute(
            "SELECT ticker FROM paper_positions WHERE account_id=? AND status='open'"
            " UNION SELECT ticker FROM paper_orders WHERE account_id=? AND status='resting'"
            " UNION SELECT ticker FROM paper_vetoes WHERE account_id=?", (aid, aid, aid))}
        taken_groups = set(self._groups_in_use(aid))
        placed = capped = 0

        # Evaluate every candidate, then place the best ones first.
        scored = []
        cands = self.candidates(ts)
        blocked = (self._gap_screen(cands, aid, ts) | self._news_screen(cands, aid, ts)
                   | self._lineup_screen(cands, aid, ts))
        held = set()
        for c in cands:
            if c.ticker in busy_tickers or f"{c.strategy}|{c.group}" in taken_groups:
                held.add(c.group)
                continue
            if c.group in blocked:
                continue
            try:
                ev = self._evaluate(c, aid, ts)
            except Exception:  # one bad market must not stop the rest
                log.exception("evaluating %s %s failed", c.ticker, c.side)
                continue
            if ev:
                scored.append(ev)
        scored.sort(key=lambda e: e["edge"], reverse=True)
        main = [e for e in scored if not e.get("learn")]
        learn = [e for e in scored if e.get("learn")]
        for e in main:
            c = e["cand"]
            if f"{c.strategy}|{c.group}" in taken_groups or c.ticker in busy_tickers:
                continue
            if self._place(acct, equity, e, ts):
                placed += 1
                taken_groups.add(f"{c.strategy}|{c.group}")
                busy_tickers.add(c.ticker)
                acct = self.account()
            else:
                capped += 1
        learned = 0
        for e in learn:
            c = e["cand"]
            lc = dataclasses.replace(c, strategy=f"{c.strategy}_learn")
            if (f"{c.strategy}|{c.group}" in taken_groups or f"{lc.strategy}|{c.group}" in taken_groups
                    or c.ticker in busy_tickers):
                continue
            if self._place(acct, equity, {**e, "cand": lc}, ts):
                learned += 1
                taken_groups.add(f"{lc.strategy}|{c.group}")
                busy_tickers.add(c.ticker)
                acct = self.account()
        summary = self._summary(cands, main, placed, capped, ts, len(held))
        if learned:
            summary += f" Placed {learned} tiny learning bet{'s' if learned != 1 else ''} on smaller edges."
        self._activity(aid, summary)

    def _news_ms(self, game_key: str | None, ts: int) -> int | None:
        try:
            return S.latest_news_ms(self.con, game_key, ts)
        except sqlite3.Error:
            log.exception("reading lineup/injury news for %s failed", game_key)
            return None

    def _news_screen(self, cands: list[S.Candidate], aid: int, ts: int) -> set[str]:
        """Groups whose prediction is older than the game's latest lineup or
        injury-report change. The predictions refresh within about a minute
        of news (service.PredictionRefresher), so this only holds bets until
        the model has caught up."""
        news: dict[str, int | None] = {}
        blocked: set[str] = set()
        for c in cands:
            if c.game_key not in news:
                news[c.game_key] = self._news_ms(c.game_key, ts)
            n = news[c.game_key]
            if n is None or c.pred_ms >= n:
                continue
            blocked.add(c.group)
            key = ("news-hold", c.strategy, c.game_key, n)
            if key not in self._skip_seen:
                self._skip_seen[key] = ts
                at = datetime.fromtimestamp(n / 1000, PT).strftime("%-I:%M:%S %p PT")
                self._log(aid, ts, "skip", c.strategy, None,
                          f"Holding {c.game_key} bets: the lineup or injury report changed at {at}, after the "
                          "model's last projection. Re-pricing now; bets resume once the model has seen it.")
        return blocked

    def _lineup_screen(self, cands: list[S.Candidate], aid: int, ts: int) -> set[str]:
        """Prop groups of games whose starting fives aren't posted yet."""
        if not self.cfg.props_need_lineups:
            return set()
        known: dict[str, bool] = {}
        blocked: set[str] = set()
        for c in cands:
            if c.strategy != "prop_model":
                continue
            if c.game_key not in known:
                try:
                    known[c.game_key] = S.lineups_known(self.con, c.game_key, ts)
                except sqlite3.Error:
                    log.exception("reading lineups for %s failed", c.game_key)
                    known[c.game_key] = False
                if not known[c.game_key]:
                    key = ("no-lineups", c.game_key)
                    last = self._skip_seen.get(key)
                    if last is None or ts - last >= self.cfg.skip_log_every_ms:
                        self._skip_seen[key] = ts
                        self._log(aid, ts, "skip", "prop_model", None,
                                  f"Waiting on {c.game_key} props: nba.com hasn't posted both starting fives. "
                                  "Without them the prop model tested worse than ignoring injuries.")
            if not known[c.game_key]:
                blocked.add(c.group)
        return blocked

    def _gap_screen(self, cands: list[S.Candidate], aid: int, ts: int) -> set[str]:
        """Prop groups (one player's stat line) not to bet this cycle.

        A big model-vs-Kalshi gap on props is usually a wrong player projection
        (minutes, role, a stale box score), not a mispriced rung, and every rung
        of the ladder rests on that projection. So:
          * ladder check: one rung more than max_edge off skips the whole line;
          * team alarm: if too many of a team's markets are far off, its inputs
            are probably broken tonight, so skip all of that team's props.
        Uses the cheap top-of-book quote; markets without a fresh quote don't count."""
        rules = self.cfg.rules
        worst: dict[str, tuple[float, S.Candidate]] = {}
        team_n: dict[tuple[str, str], int] = {}
        team_big: dict[tuple[str, str], int] = {}
        team_groups: dict[tuple[str, str], set[str]] = {}
        seen: set[str] = set()
        for c in cands:
            if c.strategy != "prop_model" or c.ticker in seen:
                continue
            seen.add(c.ticker)
            q = self.md.quote(c.ticker)
            if not q or q[0] is None or q[1] is None or not (0 < q[0] < q[1] < 1):
                continue
            p_yes = c.p_model if c.side == "yes" else 1 - c.p_model
            gap = p_yes - (q[0] + q[1]) / 2
            if c.group not in worst or abs(gap) > abs(worst[c.group][0]):
                worst[c.group] = (gap, c)
            if c.team:
                k = (c.game_key, c.team)
                team_n[k] = team_n.get(k, 0) + 1
                team_big[k] = team_big.get(k, 0) + (abs(gap) >= rules.team_gap_level)
                team_groups.setdefault(k, set()).add(c.group)
        blocked: set[str] = set()
        for k, n in team_n.items():
            share = team_big[k] / n
            if n >= rules.team_gap_min_markets and share > rules.team_gap_alarm:
                blocked |= team_groups[k]
                key = ("team-alarm", k)
                last = self._skip_seen.get(key)
                if last is None or ts - last >= self.cfg.skip_log_every_ms:
                    self._skip_seen[key] = ts
                    self._log(aid, ts, "warn", "prop_model", None,
                              f"Not betting {k[1]} props in {k[0]}: {share:.0%} of their {n} prop markets are "
                              f"{rules.team_gap_level * 100:.0f}c+ away from Kalshi (normal is about 5%). That "
                              "usually means tonight's inputs for this team are wrong (minutes, roster, injuries).")
        for grp, (gap, c) in worst.items():
            if abs(gap) > rules.max_edge and grp not in blocked:
                blocked.add(grp)
                p_yes = c.p_model if c.side == "yes" else 1 - c.p_model
                self._skip(aid, ts, c, "ladder",
                           f"Skipped all of {c.player_name or 'this player'}'s {c.market_kind.replace('prop_', '')} "
                           f"lines: on {c.title} the model says {p_yes:.0%} vs Kalshi "
                           f"{(p_yes - gap) * 100:.0f}c, a {abs(gap) * 100:.0f}c gap. Every rung uses the same "
                           "projection, so it's probably a model input error, not an edge.")
        return blocked

    def _summary(self, cands, scored, placed, capped, ts, held: int = 0) -> str:
        rules = self.cfg.rules
        if not cands:
            nxt = self._next_tip(ts)
            when = (" Next tip-off " + datetime.fromtimestamp(nxt / 1000, PT).strftime("%a %-I:%M %p PT") + "."
                    if nxt else "")
            return (f"No games in the betting window right now (bets go in from "
                    f"{self.cfg.window.open_before_ms / 3600_000:.0f} h to "
                    f"{self.cfg.window.close_before_ms // 60_000} min before tip-off).{when}")
        markets = len({c.ticker for c in cands})
        games = len({c.game_key for c in cands})
        msg = (f"Watching {markets} markets in {games} game{'s' if games != 1 else ''}. "
               f"{len({e['cand'].ticker for e in scored})} cleared the {rules.min_edge * 100:.0f}c edge bar after fees")
        if placed:
            msg += f"; placed {placed} new order{'s' if placed != 1 else ''}"
        if capped:
            msg += f"; {capped} skipped because the bet-size limits were full"
        msg += "."
        if held:
            msg += f" Already holding or bidding on {held} of them (one bet per game or player stat line)."
        if not scored and not held:
            msg += " No bets is the normal result when the model agrees with Kalshi."
        return msg

    def _next_tip(self, ts: int) -> int | None:
        best = None
        for q in ("SELECT MIN(tip_ms) FROM model_predictions WHERE tip_ms>?",
                  "SELECT MIN(tip_ms) FROM prop_predictions WHERE tip_ms>?",
                  "SELECT MIN(start_ms) FROM live_games WHERE start_ms>?"):
            try:
                v = self.con.execute(q, (ts,)).fetchone()[0]
            except sqlite3.OperationalError:
                continue
            if v and (best is None or v < best):
                best = v
        return best

    def _activity(self, aid: int, text: str) -> None:
        self.con.execute("UPDATE paper_accounts SET activity=? WHERE id=?", (text, aid))

    def _groups_in_use(self, aid: int) -> list[str]:
        """A group (a game, or one player's stat line) is in use while one of its
        orders is resting or its position is open: one bet per group, so the
        bot never stacks both sides of a game or several rungs of a ladder."""
        return [f"{r[0]}|{r[1]}" for r in self.con.execute(
            "SELECT g.strategy, g.grp FROM paper_groups g JOIN paper_orders o ON o.id=g.order_id"
            " WHERE g.account_id=? AND (o.status='resting' OR EXISTS (SELECT 1 FROM paper_positions p"
            " WHERE p.account_id=g.account_id AND p.ticker=o.ticker AND p.status='open'))", (aid,))]

    def _evaluate(self, c: S.Candidate, aid: int, ts: int, book: Book | None = None) -> dict | None:
        rules = self.cfg.rules
        # Learning bets are for props only: Ben switched the game model effectively off.
        learnable = rules.learn and c.strategy == "prop_model"
        bar = min(rules.min_edge, rules.learn_min_edge) if learnable else rules.min_edge
        if c.strategy == "prop_model":
            st = S.injured(self.con, c.player_name, ts)
            if st:
                self._skip(aid, ts, c, "injury", f"Skipped {c.title}: {c.player_name} is listed {st}; "
                                                 "the prop model doesn't know that.")
                return None
        # Cheap screen on best bid/ask first, so we only pull full books for
        # markets where the model could clear the edge bar at all.
        q = self.md.quote(c.ticker) if book is None else None
        if q is not None:
            yb, ya = q
            bid_side = yb if c.side == "yes" else (None if ya is None else round(1 - ya, 4))
            if bid_side is not None and c.p_model - bid_side < bar:
                return None
        book = book or self.md.book(c.ticker)
        if book is None:
            return None
        mid_side = _side_mid(book, c.side)
        if mid_side is None:
            return None
        ask = book.best_ask(c.side)
        bid = book.best_bid(c.side)
        maker_series = F.has_maker_fee(c.ticker)
        raw_gap = c.p_model - mid_side
        if abs(raw_gap) > rules.max_edge:
            if raw_gap > 0:
                self._skip(aid, ts, c, "maxedge",
                           f"Skipped {self._label(c)} {c.side.upper()}: model {c.p_model:.0%} vs Kalshi "
                           f"{mid_side * 100:.0f}c is too big a gap to trust (usually a model input error "
                           "or news the model hasn't seen).")
            return None
        p_eff = shrunk_p(c.p_model, mid_side, rules.shrink_for(c.strategy, c.ticker))
        best = None
        if ask is not None and rules.min_price <= ask <= rules.max_price:
            fee1 = F.order_fee([(ask, 10)], maker=False, maker_fee_series=maker_series) / 10
            edge = p_eff - ask - fee1
            if edge >= bar:
                best = {"type": "taker", "price": ask, "fee1": fee1, "edge": edge}
        if (best is None or best["edge"] < rules.min_edge) and bid is not None:
            price = round(bid + TICK, 2) if ask is not None and bid + TICK < ask - 1e-9 else bid
            if rules.min_price <= price <= rules.max_price:
                fee1 = F.order_fee([(price, 10)], maker=True, maker_fee_series=maker_series) / 10
                edge = p_eff - price - fee1
                if edge >= bar and (best is None or edge > best["edge"]):
                    best = {"type": "maker", "price": price, "fee1": fee1, "edge": edge}
        if best is None:
            return None
        best["learn"] = best["edge"] < rules.min_edge
        best.update({"cand": c, "book": book, "p_eff": p_eff, "mid": mid_side})
        return best

    def _place(self, acct: sqlite3.Row, equity: float, e: dict, ts: int) -> bool:
        c: S.Candidate = e["cand"]
        rules = self.cfg.rules
        aid = acct["id"]
        price, fee1 = e["price"], e["fee1"]
        unit = price + fee1
        if e.get("learn"):
            learn_open = self.con.execute(
                "SELECT COALESCE(SUM(cost + fees), 0) FROM paper_positions WHERE account_id=? AND status='open'"
                " AND strategy LIKE '%\\_learn' ESCAPE '\\'", (aid,)).fetchone()[0]
            if learn_open + unit > rules.learn_max_open_frac * equity:
                return False
            stake = max(rules.learn_stake, unit)
        else:
            f = kelly_fraction(e["p_eff"], unit) * rules.kelly_fraction
            stake = min(f, rules.max_bet_frac) * equity
        game_open = self._exposure(aid, game_key=c.game_key)
        all_open = self._exposure(aid)
        reserved = self._reserved(aid)
        stake = min(stake, rules.max_game_frac * equity - game_open,
                    rules.max_open_frac * equity - all_open, acct["cash"] - reserved)
        n = contracts_for(stake, unit)
        label = self._label(c)
        if n < 1 and e.get("learn"):
            return False
        if n < 1:
            cap = ("one-game limit" if rules.max_game_frac * equity - game_open < unit else
                   "total open-bet limit" if rules.max_open_frac * equity - all_open < unit else
                   "available cash" if acct["cash"] - reserved < unit else "Kelly size")
            if cap != "Kelly size":
                return False  # counted in the cycle summary instead of one line per market
            self._skip(aid, ts, c, "size",
                       f"Skipped {label} {c.side.upper()} at {price * 100:.0f}c: edge "
                       f"{e['edge'] * 100:.1f}c but the {cap} leaves less than one contract.")
            return False
        if not e.get("confirmed"):
            # Check the price with Kalshi itself before betting: the logged feed can lag.
            book = self.md.fresh_book(c.ticker)
            base = dataclasses.replace(c, strategy=c.strategy.removesuffix("_learn"))
            e2 = self._evaluate(base, aid, ts, book) if book else None
            if e2 is None or bool(e2["learn"]) != bool(e.get("learn")):
                return False
            return self._place(acct, equity, {**e2, "cand": c, "confirmed": True}, ts)
        ts = self._tick(ts)
        if not self._still_ok(c, ts):
            return False
        meta = {"group": c.group, "tip_ms": c.tip_ms}
        title = c.title or self._title(c)
        reason = (("Learning bet (tiny, tracked separately): edge below the normal bar. " if e.get("learn") else "")
                  + f"{c.note + '. ' if c.note else ''}Model {c.p_model:.0%} "
                  f"(sized at {e['p_eff']:.0%} after blending with the market) vs Kalshi "
                  f"{price * 100:.0f}c for {c.side.upper()}; expected +{e['edge'] * 100:.1f}c per "
                  f"contract after fees.")
        if e["type"] == "taker":
            bar = rules.learn_min_edge if e.get("learn") else rules.min_edge
            limit = e["p_eff"] - bar - fee1  # every level we take must still clear the edge bar
            fill = taker_fill(e["book"], c.side, n, limit)
            if fill.count < 1:
                return False
            fee = F.order_fee(fill.levels, maker=False, maker_fee_series=F.has_maker_fee(c.ticker))
            with self._tx():
                self._taker_writes(aid, ts, c, title, limit, n, fill, fee, e, reason, meta)
            return True
        # maker
        q = maker_queue_ahead(e["book"], c.side, price)
        expires = c.tip_ms - self.cfg.maker_expire_before_ms
        with self._tx():
            self._insert_order(aid, ts, c, title, "maker", price, n, 0, q, "resting", expires, e, reason, meta)
            self._log(aid, ts, "info", c.strategy, c.ticker,
                      f"Bid {n} x {label} {c.side.upper()} at {price * 100:.0f}c (resting; "
                      f"{q:,.0f} contracts ahead in line). {reason}")
        return True

    def _taker_writes(self, aid, ts, c, title, limit, n, fill, fee, e, reason, meta) -> None:
        oid = self._insert_order(aid, ts, c, title, "taker", round(limit, 4), n, fill.count, None,
                                 "filled", None, e, reason, meta)
        o = self.con.execute("SELECT * FROM paper_orders WHERE id=?", (oid,)).fetchone()
        self.con.execute("UPDATE paper_orders SET price=? WHERE id=?", (round(fill.avg_price, 6), oid))
        o = self.con.execute("SELECT * FROM paper_orders WHERE id=?", (oid,)).fetchone()
        self._record_fill(o, fill.count, fill.levels, fee, ts, "taker")
        if fill.count < n:
            self.con.execute("UPDATE paper_orders SET status_reason=? WHERE id=?",
                             (f"partly filled: only {fill.count} offered at or under the limit", oid))

    def _insert_order(self, aid, ts, c, title, otype, price, count, filled, queue, status, expires, e,
                      reason, meta) -> int:
        cur = self.con.execute(
            "INSERT INTO paper_orders (account_id, ts_ms, ticker, event_ticker, game_key, market_kind, title,"
            " player_id, player_name, side, order_type, price, count, filled, queue_ahead, status,"
            " expires_ms, last_trade_ms, strategy, model_p, market_p, edge, reason, updated_ms)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (aid, ts, c.ticker, c.event_ticker, c.game_key, c.market_kind, title, c.player_id,
             c.player_name, c.side, otype, price, count, filled, queue, status, expires, ts, c.strategy,
             round(c.p_model, 4), round(e["mid"], 4), round(e["edge"], 4), reason, ts))
        self.con.execute(
            "INSERT INTO paper_groups (account_id, strategy, grp, ticker, order_id, tip_ms)"
            " VALUES (?,?,?,?,?,?)", (aid, c.strategy, meta["group"], c.ticker, cur.lastrowid, c.tip_ms))
        return cur.lastrowid

    def _record_fill(self, o: sqlite3.Row, n: int, levels: list[tuple[float, int]], fee: float, ts: int,
                     otype: str) -> None:
        cost = sum(p * c for p, c in levels)
        avg = cost / n
        aid = o["account_id"]
        self.con.execute(
            "INSERT INTO paper_trades (account_id, order_id, ts_ms, ticker, event_ticker, game_key, market_kind,"
            " title, player_id, player_name, side, action, count, price, fee, order_type, model_p, market_p,"
            " edge, strategy, reason) VALUES (?,?,?,?,?,?,?,?,?,?,?,'buy',?,?,?,?,?,?,?,?,?)",
            (aid, o["id"], ts, o["ticker"], o["event_ticker"], o["game_key"], o["market_kind"], o["title"],
             o["player_id"], o["player_name"], o["side"], n, round(avg, 6), fee, otype, o["model_p"],
             o["market_p"], o["edge"], o["strategy"], o["reason"]))
        pos = self.con.execute(
            "SELECT * FROM paper_positions WHERE account_id=? AND ticker=? AND side=? AND status='open'",
            (aid, o["ticker"], o["side"])).fetchone()
        tip = self.con.execute("SELECT tip_ms FROM paper_groups WHERE order_id=?", (o["id"],)).fetchone()
        if pos:
            cnt = pos["count"] + n
            self.con.execute(
                "UPDATE paper_positions SET count=?, avg_price=?, cost=cost+?, fees=fees+? WHERE id=?",
                (cnt, round((pos["cost"] + cost) / cnt, 6), cost, fee, pos["id"]))
        else:
            self.con.execute(
                "INSERT INTO paper_positions (account_id, ticker, event_ticker, game_key, market_kind, title,"
                " player_id, player_name, side, count, avg_price, cost, fees, strategy, model_p, opened_ms,"
                " tip_ms, status, mark_price, mark_ms) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'open',?,?)",
                (aid, o["ticker"], o["event_ticker"], o["game_key"], o["market_kind"], o["title"],
                 o["player_id"], o["player_name"], o["side"], n, round(avg, 6), cost, fee, o["strategy"],
                 o["model_p"], ts, tip[0] if tip else None, avg, ts))
        self.con.execute("UPDATE paper_accounts SET cash=cash-?, fees_paid=fees_paid+? WHERE id=?",
                         (cost + fee, fee, aid))
        how = "bought" if otype == "taker" else "resting bid filled:"
        self._log(aid, ts, "info", o["strategy"], o["ticker"],
                  f"{how.capitalize()} {n} x {o['title'] or o['ticker']} {o['side'].upper()} at "
                  f"{avg * 100:.1f}c (${cost:,.2f} + ${fee:,.2f} fee). {o['reason'] or ''}".strip())

    def _exposure(self, aid: int, game_key: str | None = None) -> float:
        q = ("SELECT COALESCE(SUM(cost + fees), 0) FROM paper_positions WHERE account_id=? AND status='open'")
        args: list = [aid]
        if game_key is not None:
            q += " AND game_key=?"
            args.append(game_key)
        held = float(self.con.execute(q, args).fetchone()[0])
        q2 = ("SELECT COALESCE(SUM((count - filled) * price), 0) FROM paper_orders"
              " WHERE account_id=? AND status='resting'")
        args2: list = [aid]
        if game_key is not None:
            q2 += " AND game_key=?"
            args2.append(game_key)
        return held + float(self.con.execute(q2, args2).fetchone()[0])

    def _reserved(self, aid: int) -> float:
        """Cash held for resting orders (cost plus the maker fee they'd pay)."""
        rows = self.con.execute(
            "SELECT ticker, price, count - filled FROM paper_orders WHERE account_id=? AND status='resting'",
            (aid,)).fetchall()
        return sum(r[2] * r[1] + F.order_fee([(r[1], r[2])], maker=True, maker_fee_series=F.has_maker_fee(r[0]))
                   for r in rows)

    # ------------------------------------------------------------------ helpers
    def _title(self, c: S.Candidate) -> str:
        info = self.md.market(c.ticker)
        if info and info.title:
            return info.title
        return c.ticker

    def _label(self, c: S.Candidate) -> str:
        return c.title or self._title(c)

    def _skip(self, aid: int, ts: int, c: S.Candidate, kind: str, msg: str) -> None:
        key = (c.ticker, c.side, kind)
        last = self._skip_seen.get(key)
        if last is not None and ts - last < self.cfg.skip_log_every_ms:
            return
        self._skip_seen[key] = ts
        self._log(aid, ts, "skip", c.strategy, c.ticker, msg)

    def _log(self, aid, ts, level, strategy, ticker, msg) -> None:
        self.con.execute(
            "INSERT INTO paper_log (account_id, ts_ms, level, strategy, ticker, message) VALUES (?,?,?,?,?,?)",
            (aid, ts, level, strategy, ticker, msg))
        log.info("[paper] %s", msg)


def _side_mid(book: Book, side: str) -> float | None:
    m = book.mid_yes()
    if m is None:
        return None
    return m if side == "yes" else 1.0 - m
