"""Paper-trading view for the phone app.

The paper engine (`sbm paper run`, service sbm-paper) owns these tables in the
shared database; the dashboard only reads them:

  paper_accounts   id, name, start_cash, cash, status running|paused|archived,
                   realized_pnl, fees_paid, halt_reason, settings_json, created_ms, updated_ms
  paper_positions  id, account_id, ticker, event_ticker, game_key, market_kind, strategy,
                   order_type, player_id, player_name, title, side, count, avg_price, model_p,
                   opened_ms, status open|settled|closed, mark_price, closed_ms, payout,
                   pnl, result, fees
  paper_trades     id, account_id, ts_ms, ticker, ..., side, action, count, price, fee,
                   model_p, market_p, edge, strategy, order_type, reason
  paper_equity     account_id, ts_ms, cash, positions_value, equity
  paper_log        id, account_id, ts_ms, level info|skip|warn, strategy, ticker, message

The one thing the dashboard writes is data/paper_control.json, which the
engine re-reads every cycle: {"account_id", "status": "paused"|"running"} to
pause or resume, or {"reset": true, "start_cash": 100} to start a fresh account.
Every table is optional so the app works before the engine exists.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import re
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from . import data, history
from .teams import team_info

log = logging.getLogger(__name__)

CONTROL_FILE = "paper_control.json"
COMMANDS_FILE = "paper_commands.json"  # Bet now / Veto on a waiting order (sbm.paper.engine)
STRATEGY_LABEL = {"game_model": "Game winner model", "prop_model": "Player prop model",
                  "inprop_model": "In-game prop model",
                  "prop_model_learn": "Learning bets: props (tiny, smaller edges)",
                  "game_model_learn": "Learning bets: games (tiny, smaller edges)"}


def _rows(con: sqlite3.Connection, sql: str, params: tuple = ()) -> list[dict]:
    return [dict(r) for r in con.execute(sql, params)]


def _cols(con: sqlite3.Connection, table: str) -> set[str]:
    return data.columns(con, table) if data.table_exists(con, table) else set()


def _account(con: sqlite3.Connection) -> dict | None:
    cols = _cols(con, "paper_accounts")
    if not cols:
        return None
    where = "WHERE COALESCE(status, '') != 'archived'" if "status" in cols else ""
    rows = _rows(con, f"SELECT * FROM paper_accounts {where} ORDER BY id DESC LIMIT 1")
    return rows[0] if rows else None


_MON = {m: i for i, m in enumerate("JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split(), 1)}


def game_day(game_key: str | None, tip_ms: int | None = None) -> str | None:
    """The calendar day a game was played (YYYY-MM-DD, California time): from its
    tip-off when known, else the date Kalshi puts in the key (26DEC04LALBOS)."""
    if tip_ms:
        return datetime.fromtimestamp(tip_ms / 1000, ZoneInfo("America/Los_Angeles")).strftime("%Y-%m-%d")
    m = re.match(r"(\d{2})([A-Z]{3})(\d{2})", game_key or "")
    if m and m.group(2) in _MON:
        return f"20{m.group(1)}-{_MON[m.group(2)]:02d}-{m.group(3)}"
    return None


def _decorate(p: dict, games: dict[str, dict]) -> dict:
    """Add what the UI needs to draw a bet: picture, game state, plain title."""
    g = games.get(p.get("game_key") or "") or {}
    out = dict(p)
    out["strategy_label"] = STRATEGY_LABEL.get(p.get("strategy") or "", p.get("strategy") or "")
    out["game_state"] = g.get("state")
    out["game_label"] = None
    if g:
        a, h = g["away"]["team"], g["home"]["team"]
        out["game_label"] = f"{a.get('name', a.get('code'))} at {h.get('name', h.get('code'))}"
        out["score"] = g.get("score")
        out["period"], out["clock"], out["tip_ms"] = g.get("period"), g.get("clock"), g.get("tip_ms")
    out["game_day"] = game_day(p.get("game_key"), g.get("tip_ms"))
    # A game bet's ticker ends in the team it backs; a prop shows the player.
    team = None
    tk = p.get("ticker") or ""
    if (p.get("market_kind") or "").startswith("game") or tk.startswith("KXNBAGAME-"):
        team = team_info(tk.rsplit("-", 1)[-1])
    out["team"] = team
    pid, name = p.get("player_id"), p.get("player_name")
    out["photo"] = (f"/img/player/{pid}.png?i={''.join(w[0] for w in (name or '').split()[:2]).upper()}"
                    if pid else None)
    out["initials"] = "".join(w[0] for w in (name or "").replace(".", " ").split()[:2]).upper()
    if team and (p.get("market_kind") or "game").startswith("game"):
        # "Cavaliers to win" reads better than the engine's "CLE to win".
        out["title"] = f"{team['name']} to win" if (p.get("side") or "yes") == "yes" else f"{team['name']} to lose"
    if not out.get("title"):
        out["title"] = name or (team or {}).get("name") or tk
    return out


_SHORT = {"points": "pts", "rebounds": "reb", "assists": "ast", "threes": "3PM", "steals": "stl", "blocks": "blk",
          "pra": "PRA"}


def prop_stat(p: dict) -> str | None:
    """'prop_points' -> 'points'; None for game markets."""
    k = (p.get("market_kind") or "")
    return k[5:] if k.startswith("prop_") else None


def prop_line(con: sqlite3.Connection, p: dict) -> float | None:
    """The number a prop needs (25 for '25+ points'): the live feed's line, else the title's."""
    if data.table_exists(con, "live_prop_lines"):
        r = con.execute("SELECT line FROM live_prop_lines WHERE ticker=?", (p.get("ticker"),)).fetchone()
        if r and r[0] is not None:
            return float(r[0])
    m = re.search(r"(\d+(?:\.\d+)?)\+", p.get("title") or "")
    return float(m.group(1)) if m else None


def _num(v: float) -> str:
    return str(int(v)) if float(v).is_integer() else f"{v:g}"


def outcome(con: sqlite3.Connection, p: dict) -> dict | None:
    """How a settled bet's stat actually finished, win or lose: 'Had 7 reb · needed 8+'."""
    stat, no = prop_stat(p), (p.get("side") or "yes") == "no"
    if stat is None:
        sc, team = p.get("score") or {}, (p.get("team") or {}).get("code")
        a, h = (p.get("game_key") or "")[7:10], (p.get("game_key") or "")[10:13]
        if team and sc.get("away") is not None and sc.get("home") is not None:
            us, them = (sc["home"], sc["away"]) if team == h else (sc["away"], sc["home"])
            m = us - them
            return {"value": m, "text": f"Final {us}–{them} · {(p.get('team') or {}).get('name', team)} "
                                        f"{'won' if m > 0 else 'lost'} by {abs(m)}"}
        return None
    val = None
    if data.table_exists(con, "live_prop_progress"):
        r = con.execute("SELECT current FROM live_prop_progress WHERE ticker=?", (p.get("ticker"),)).fetchone()
        val = r[0] if r and r[0] is not None else None
    if stat in ("double_double", "triple_double"):
        label = stat.replace("_", "-")
        if val is None:
            return None
        return {"value": val, "text": f"{'Had' if val else 'No'} {label}"}
    if val is None:
        val = history.player_game_value(con, p.get("player_name"), p.get("player_id"), stat, p.get("game_day"))
    if val is None:
        return None
    line = prop_line(con, p)
    need = "" if line is None else (f" · needed under {_num(line)}" if no else f" · needed {_num(line)}+")
    return {"value": val, "line": line, "text": f"Had {_num(val)} {_SHORT.get(stat, stat)}{need}"}


CALLS_FILE = "provisional_calls.json"  # what the app called from the box score, to check against Kalshi


def final_call(con: sqlite3.Connection, p: dict, g: dict | None) -> bool | None:
    """Did this open bet win, by the final score or box score? None until the game
    is final or when we can't tell. Kalshi's settlement is still the real answer."""
    if not g or g.get("state") != "final":
        return None
    yes = None
    stat = prop_stat(p)
    if stat is None:
        team, sc = (p.get("team") or {}).get("code"), g.get("score") or {}
        if not team or sc.get("away") is None or sc.get("home") is None or sc["away"] == sc["home"]:
            return None
        us, them = (sc["home"], sc["away"]) if team == g["home"]["team"]["code"] else (sc["away"], sc["home"])
        yes = us > them
    elif data.table_exists(con, "live_prop_progress"):
        r = con.execute("SELECT current, line FROM live_prop_progress WHERE ticker=?", (p.get("ticker"),)).fetchone()
        if r is None or r[0] is None:
            return None
        if stat in ("double_double", "triple_double"):
            yes = bool(r[0])
        elif r[1] is not None:
            yes = r[0] >= r[1]
    if yes is None:
        return None
    return (not yes) if (p.get("side") or "yes") == "no" else yes


def _calls(data_dir: Path, update: dict | None = None) -> dict:
    path = Path(data_dir) / CALLS_FILE
    try:
        calls = json.loads(path.read_text())
    except (OSError, ValueError):
        calls = {}
    if update:
        new = {k: v for k, v in update.items() if calls.get(k) != v}
        if new:
            calls.update(new)
            calls = dict(list(calls.items())[-500:])
            try:
                tmp = path.with_suffix(".tmp3")
                tmp.write_text(json.dumps(calls))
                os.replace(tmp, path)
            except OSError:
                log.warning("couldn't save provisional calls")
    return calls


def view(con: sqlite3.Connection, data_dir: Path, games: list[dict] | None = None) -> dict:
    """Everything the Bets tab shows, in one payload."""
    acct = _account(con)
    control = read_control(data_dir)
    if not acct:
        return {"exists": False, "control": control}
    aid = acct["id"]
    by_key = {g["key"]: g for g in (games or [])}

    positions: list[dict] = []
    if _cols(con, "paper_positions"):
        positions = _rows(con, "SELECT * FROM paper_positions WHERE account_id=? ORDER BY COALESCE(closed_ms, opened_ms) DESC", (aid,))
    open_ = [_decorate(p, by_key) for p in positions if (p.get("status") or "open") == "open"]
    done = [_decorate(p, by_key) for p in positions if (p.get("status") or "open") != "open"]

    for p in done[:100]:
        try:
            p["outcome"] = outcome(con, p)
        except Exception:  # a missing table or odd row must not break the Bets tab
            log.exception("settled outcome for %s failed", p.get("ticker"))
            p["outcome"] = None

    for p in open_:
        mark = p.get("mark_price")
        cost = (p.get("avg_price") or 0) * (p.get("count") or 0)
        p["cost"] = round(cost, 2)
        p["value"] = round(mark * (p.get("count") or 0), 2) if mark is not None else None
        p["unrealized"] = round(p["value"] - cost - (p.get("fees") or 0), 2) if p["value"] is not None else None
        p["to_win"] = round((1 - (p.get("avg_price") or 0)) * (p.get("count") or 0), 2)

    # Ben (Dec 7): once the final score / box score decides a bet, show it as settled
    # and count it in the totals right away, marked "waiting for Kalshi". Display only:
    # the bot keeps sizing on the cash Kalshi has actually paid.
    prov, new_calls, adj = [], {}, 0.0
    for p in list(open_):
        try:
            w = final_call(con, p, by_key.get(p.get("game_key") or ""))
        except Exception:
            log.exception("final call for %s failed", p.get("ticker"))
            w = None
        if w is None:
            continue
        n, fees = p.get("count") or 0, p.get("fees") or 0
        payout = float(n) if w else 0.0
        q = dict(p, status="settled", provisional=True, settle_value=1.0 if w else 0.0, payout=payout,
                 pnl=round(payout - p["cost"] - fees, 6), closed_ms=p.get("mark_ms") or data.now_ms())
        q["outcome"] = outcome(con, q)
        prov.append(q)
        open_.remove(p)
        new_calls[str(p["id"])] = bool(w)
        adj += payout - (p["value"] if p["value"] is not None else p["cost"])
    calls = _calls(data_dir, new_calls)
    mismatches = []
    for p in done[:100]:
        c = calls.get(str(p.get("id")))
        if c is not None and p.get("status") == "settled" and p.get("settle_value") in (0, 1, 0.0, 1.0) \
                and bool(p["settle_value"]) != c:
            p["mismatch"] = True
            if (p.get("closed_ms") or 0) > data.now_ms() - 86400_000:
                mismatches.append(p)
    done = sorted(prov, key=lambda x: -(x.get("closed_ms") or 0)) + done

    equity: list[list] = []
    if _cols(con, "paper_equity"):
        pts = con.execute("SELECT ts_ms, equity FROM paper_equity WHERE account_id=? ORDER BY ts_ms", (aid,)).fetchall()
        step = max(1, len(pts) // 240)  # at most ~240 points for the chart
        equity = [[r[0], round(r[1], 2)] for r in pts[::step]]
        if pts and (not equity or equity[-1][0] != pts[-1][0]):
            equity.append([pts[-1][0], round(pts[-1][1], 2)])

    # For the stat pop-ups: cash and bets-if-sold-now over time (the last day at
    # 5-minute steps, all time at up to ~300 points), every settled bet, every fee.
    series: dict[str, list] = {"day": [], "all": []}
    if _cols(con, "paper_equity"):
        rows = con.execute("SELECT ts_ms, cash, positions_value FROM paper_equity WHERE account_id=? ORDER BY ts_ms",
                           (aid,)).fetchall()
        cut = (rows[-1][0] - 86400_000) if rows else 0
        last = None
        for r in rows:
            if r[0] >= cut and (last is None or r[0] - last >= 300_000):
                series["day"].append([r[0], round(r[1], 2), round(r[2], 2)])
                last = r[0]
        step = max(1, len(rows) // 300)
        series["all"] = [[r[0], round(r[1], 2), round(r[2], 2)] for r in rows[::step]]
        if rows:
            tail = [rows[-1][0], round(rows[-1][1], 2), round(rows[-1][2], 2)]
            for k in series:
                if not series[k] or series[k][-1][0] != tail[0]:
                    series[k].append(tail)
    closed = [[p.get("closed_ms") or p.get("opened_ms") or 0, 1 if _won(p) else -1 if _lost(p) else 0,
               round(p.get("pnl") or 0, 4), round((p.get("avg_price") or 0) * (p.get("count") or 0), 4)]
              for p in done]
    closed.sort()
    fee_events = sorted([p.get("opened_ms") or 0, round(p.get("fees") or 0, 4)] for p in positions if p.get("fees"))

    trades: list[dict] = []
    if _cols(con, "paper_trades"):
        trades = [_decorate(t, by_key) for t in _rows(
            con, "SELECT * FROM paper_trades WHERE account_id=? ORDER BY ts_ms DESC LIMIT 100", (aid,))]

    # Resting (maker) orders: cash is set aside for them until they fill or expire.
    orders: list[dict] = []
    if _cols(con, "paper_orders"):
        orders = [_decorate(o, by_key) for o in _rows(
            con, "SELECT * FROM paper_orders WHERE account_id=? AND status='resting' ORDER BY ts_ms DESC LIMIT 50", (aid,))]
        for o in orders:
            o["left"] = max(0, (o.get("count") or 0) - (o.get("filled") or 0))
            o["reserved"] = round(o["left"] * (o.get("price") or 0), 2)

    log: list[dict] = []
    if _cols(con, "paper_log"):
        log = _rows(con, "SELECT * FROM paper_log WHERE account_id=? ORDER BY ts_ms DESC, id DESC LIMIT 60", (aid,))

    open_value = sum((p["value"] if p["value"] is not None else p["cost"]) for p in open_)
    reserved = round(sum(o["reserved"] for o in orders), 2)
    cash = acct.get("cash") or 0
    # The engine's own equity snapshot is authoritative (it knows whether cash
    # already excludes money held for resting orders); fall back to our sum.
    eq = round(cash + open_value + reserved, 2)
    if equity and acct.get("updated_ms") and equity[-1][0] >= (acct["updated_ms"] - 5 * 60_000):
        eq = equity[-1][1]
    # Bets decided by the box score: count their payout now instead of their bid.
    eq = round(eq + adj, 2)
    if equity and adj:
        equity[-1] = [equity[-1][0], round(equity[-1][1] + adj, 2)]
    pending_pay = round(sum(p["payout"] for p in prov), 2)
    cash = cash + pending_pay
    start = acct.get("start_cash") or 0
    wins = sum(1 for p in done if _won(p))
    losses = sum(1 for p in done if _lost(p))
    staked = sum((p.get("avg_price") or 0) * (p.get("count") or 0) for p in done)
    realized = acct.get("realized_pnl")
    if realized is None:
        realized = round(sum(p.get("pnl") or 0 for p in done if not p.get("provisional")), 2)
    realized += sum(p["pnl"] for p in prov)
    settings = None
    try:
        settings = json.loads(acct.get("settings_json") or "null")
    except (TypeError, ValueError):
        settings = None

    status = acct.get("status") or "running"
    # The engine applies a pause on its next cycle; show the request at once.
    pending = None
    if control and control.get("updated_ms", 0) > (acct.get("updated_ms") or 0):
        if control.get("reset"):
            pending = "reset"
        elif control.get("status") in ("paused", "running") and control["status"] != status:
            pending = control["status"]

    return {
        "exists": True,
        "account": {
            "id": aid, "name": acct.get("name"), "status": status, "pending": pending,
            "halt_reason": acct.get("halt_reason"), "activity": acct.get("activity"), "start_cash": start, "cash": round(cash, 2),
            "equity": eq, "pnl": round(eq - start, 2), "pnl_pct": round((eq - start) / start, 4) if start else None,
            "realized_pnl": round(realized, 2), "fees_paid": round(acct.get("fees_paid") or 0, 2),
            "open_value": round(open_value, 2), "reserved": reserved, "pending_pay": pending_pay,
            "mismatches": [{"title": m.get("title"), "ticker": m.get("ticker")} for m in mismatches], "created_ms": acct.get("created_ms"),
            "updated_ms": acct.get("updated_ms"), "settings": settings,
        },
        "stats": {
            "open": len(open_), "settled": len(done), "wins": wins, "losses": losses,
            "win_rate": round(wins / (wins + losses), 3) if wins + losses else None,
            "roi": round(sum(p.get("pnl") or 0 for p in done) / staked, 4) if staked else None,
            "by_strategy": _by_strategy(done),
        },
        "equity": equity, "series": series, "closed": closed, "fee_events": fee_events, "open": open_, "orders": orders, "settled": done[:100], "trades": trades, "log": log,
        "control": control,
    }


def alerts(v: dict, now: int) -> list[dict]:
    """Problems worth turning the status pill yellow for."""
    a = v.get("account") if v.get("exists") else None
    if not a or a["status"] != "running" or not a.get("updated_ms"):
        return []
    out = [{"level": "warn", "text": f"Kalshi settled {m['title'] or m['ticker']} differently from the box score "
                                     "the app used. The Settled list now shows Kalshi's result."}
           for m in a.get("mismatches") or []]
    mins = (now - a["updated_ms"]) / 60_000
    if mins > 10:
        out.append({"level": "warn", "text": f"Paper bot hasn't updated in {mins:.0f} min."})
    return out


def _won(p: dict) -> bool:
    """Kalshi's result decides (settle_value: what our side paid per contract);
    a bet sold early counts by its profit."""
    sv = p.get("settle_value")
    return sv >= 1 if sv is not None and p.get("status") == "settled" else (p.get("pnl") or 0) > 0


def _lost(p: dict) -> bool:
    sv = p.get("settle_value")
    return sv <= 0 if sv is not None and p.get("status") == "settled" else (p.get("pnl") or 0) < 0


def _by_strategy(done: list[dict]) -> list[dict]:
    out: dict[str, dict] = {}
    for p in done:
        s = out.setdefault(p.get("strategy") or "other", {"strategy": p.get("strategy") or "other",
                                                            "label": p.get("strategy_label") or "Other",
                                                            "bets": 0, "pnl": 0.0, "wins": 0})
        s["bets"] += 1
        s["pnl"] = round(s["pnl"] + (p.get("pnl") or 0), 2)
        s["wins"] += 1 if _won(p) else 0
    return sorted(out.values(), key=lambda s: -s["bets"])


def read_control(data_dir: Path) -> dict | None:
    try:
        return json.loads((Path(data_dir) / CONTROL_FILE).read_text())
    except (OSError, ValueError):
        return None


def write_control(data_dir: Path, action: str, account_id: int | None, start_cash: float = 100.0) -> dict:
    """Pause, resume or reset; the engine picks it up on its next cycle."""
    now = data.now_ms()
    if action in ("pause", "resume"):
        body = {"account_id": account_id, "status": "paused" if action == "pause" else "running",
                "updated_ms": now}
    elif action == "reset":
        if not (1 <= start_cash <= 100_000):
            raise ValueError("start_cash out of range")
        body = {"account_id": account_id, "reset": True, "start_cash": float(start_cash), "updated_ms": now}
    else:
        raise ValueError("unknown action")
    path = Path(data_dir) / CONTROL_FILE
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(body))
    os.replace(tmp, path)
    return body


def read_commands(data_dir: Path) -> list[dict]:
    try:
        body = json.loads((Path(data_dir) / COMMANDS_FILE).read_text())
        return [c for c in body.get("commands", []) if isinstance(c, dict)]
    except (OSError, ValueError, AttributeError):
        return []


def write_command(data_dir: Path, action: str, item_id) -> dict:
    """Queue "take" (buy now at Kalshi's ask) or "veto" (cancel, never bet this
    market again) for a waiting order, or "sell" (cash out now at the bid) for an
    open bet. The engine runs it on its next cycle and ignores commands for
    orders or bets that are no longer waiting or open."""
    if action not in ("take", "veto", "sell"):
        raise ValueError("unknown action")
    iid = int(item_id)
    now = data.now_ms()
    cmd = {"id": f"{now}-{iid}-{action}", "action": action, "ms": now,
           ("position_id" if action == "sell" else "order_id"): iid}
    cmds = [c for c in read_commands(data_dir) if now - int(c.get("ms") or 0) < 86400_000][-49:] + [cmd]
    path = Path(data_dir) / COMMANDS_FILE
    tmp = path.with_suffix(".tmp2")
    tmp.write_text(json.dumps({"commands": cmds}))
    os.replace(tmp, path)
    return cmd
