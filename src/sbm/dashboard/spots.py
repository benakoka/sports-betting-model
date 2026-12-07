""""Best spots" on the Tonight tab, judged by the paper bot's own rules.

The app used to rank spots by raw model-minus-Kalshi, which put forward the
very lines the bot refuses (gaps too big to trust, injured players, games not
yet in its betting window). This scores each line the way the engine does,
using the engine's own code (sbm.paper: sizing rules, blend, Kalshi fees,
injury check), and says in plain words what the bot is doing about it.
"""

from __future__ import annotations

import re
import sqlite3
from datetime import datetime
from zoneinfo import ZoneInfo

from ..paper import fees as F
from ..paper import strategies as S
from ..paper.sizing import SizingRules, shrunk_p

PT = ZoneInfo("America/Los_Angeles")
TICK = 0.01


def _rules(settings: dict | None) -> tuple[SizingRules, S.Window]:
    """The running account's rules (the engine writes them to settings_json)."""
    r, w = SizingRules(), S.Window()
    for k, v in (settings or {}).items():
        if hasattr(r, k) and isinstance(v, (int, float)):
            setattr(r, k, float(v))
    m = re.match(r"\s*([\d.]+)\s*h to\s*(\d+)\s*min", str((settings or {}).get("bet_window") or ""))
    if m:
        w = S.Window(open_before_ms=int(float(m.group(1)) * 3600_000), close_before_ms=int(m.group(2)) * 60_000)
    return r, w


def _edge(p_model: float, bid: float | None, ask: float | None, ticker: str, rules: SizingRules) -> dict | None:
    """Best expected profit per contract after the blend and Kalshi's fee, taker
    or maker, exactly as the engine prices it. None if no usable quote."""
    if bid is None and ask is None:
        return None
    mid = (bid + ask) / 2 if bid is not None and ask is not None else (bid if bid is not None else ask)
    p_eff = shrunk_p(p_model, mid, rules.shrink_for(ticker=ticker))
    maker_series = F.has_maker_fee(ticker)
    best = None
    if ask is not None and rules.min_price <= ask <= rules.max_price:
        fee1 = F.order_fee([(ask, 10)], maker=False, maker_fee_series=maker_series) / 10
        best = {"price": ask, "edge": p_eff - ask - fee1}
    if bid is not None:
        price = round(bid + TICK, 2) if ask is not None and bid + TICK < ask - 1e-9 else bid
        if rules.min_price <= price <= rules.max_price:
            fee1 = F.order_fee([(price, 10)], maker=True, maker_fee_series=maker_series) / 10
            e = p_eff - price - fee1
            if best is None or e > best["edge"]:
                best = {"price": price, "edge": e}
    if best:
        best.update(mid=mid, gap=p_model - mid, p_eff=p_eff)
    return best


def _team_code(team) -> str | None:
    if isinstance(team, dict):
        return team.get("code")
    return team


def _prop_screens(props: list[dict], rules: SizingRules) -> tuple[dict, dict]:
    """The engine's whole-ladder check and team alarm (sbm.paper.engine._gap_screen),
    on the app's prop rows: worst gap per player stat line, and the share of each
    team's prop markets that are far from Kalshi."""
    worst: dict[tuple, float] = {}
    n: dict[tuple, int] = {}
    big: dict[tuple, int] = {}
    for p in props:
        yb, ya = p.get("bid"), p.get("ask")
        if p.get("model") is None or yb is None or ya is None or not (0 < yb < ya < 1):
            continue
        gap = p["model"] - (yb + ya) / 2
        k = (p.get("game_key"), p.get("player_id") or p.get("player"), p.get("stat"))
        if abs(gap) > abs(worst.get(k, 0.0)):
            worst[k] = gap
        tk = (p.get("game_key"), _team_code(p.get("team")))
        if tk[1]:
            n[tk] = n.get(tk, 0) + 1
            big[tk] = big.get(tk, 0) + (abs(gap) >= rules.team_gap_level)
    alarm = {k: big[k] / v for k, v in n.items()
             if v >= rules.team_gap_min_markets and big[k] / v > rules.team_gap_alarm}
    return worst, alarm


def _clock(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, PT).strftime("%-I:%M %p")


def spots(con: sqlite3.Connection, games: list[dict], props: list[dict], paper_view: dict | None,
          now: int, limit: int = 8) -> list[dict]:
    pv = paper_view if paper_view and paper_view.get("exists") else {}
    rules, window = _rules((pv.get("account") or {}).get("settings"))
    by_game = {g["key"]: g for g in games}
    mine = list(pv.get("open") or []) + list(pv.get("orders") or [])
    held_tickers = {b.get("ticker"): b for b in mine}
    held_games = {b.get("game_key") for b in mine if (b.get("market_kind") or "").startswith("game")
                  or (b.get("ticker") or "").startswith("KXNBAGAME-")}
    held_lines = {(b.get("game_key"), b.get("player_id"), (b.get("market_kind") or "").replace("prop_", ""))
                  for b in mine if b.get("player_id")}

    cands = []
    for g in games:
        if g.get("state") != "pre" or not g.get("tip_ms"):
            continue
        for k in ("away", "home"):
            s = g[k]
            if s.get("model") is None or not s.get("ticker"):
                continue
            # Game markets: one per team; buying a team's YES at its ask.
            bid, ask = s.get("bid"), s.get("ask")
            if bid is None and s.get("chance") is not None and ask is not None:
                bid = round(2 * s["chance"] - ask, 2)
            cands.append({"kind": "game", "ticker": s["ticker"], "side": "yes", "p": s["model"], "bid": bid,
                          "ask": ask, "tip": g["tip_ms"], "game_key": g["key"], "title": f"{s['team']['name']} to win",
                          "team": s["team"], "player": None})
    for p in props:
        g = by_game.get(p.get("game_key") or "")
        if p.get("model") is None or not g or g.get("state") != "pre" or not g.get("tip_ms"):
            continue
        yb, ya = p.get("bid"), p.get("ask")
        label = "double-double" if p["stat"] == "double_double" else "triple-double" if p["stat"] == "triple_double" \
            else f"{p['line']}+ {p['stat_label']}"
        under = f"under {p['line']} {p['stat_label']}" if p["stat"] not in ("double_double", "triple_double") \
            else f"no {label}"
        for side, prob, bid, ask, title in (
                ("yes", p["model"], yb, ya, f"{p['player']} {label}"),
                ("no", 1 - p["model"], None if ya is None else round(1 - ya, 2), None if yb is None else round(1 - yb, 2),
                 f"{p['player']} {under}")):
            cands.append({"kind": "prop", "ticker": p["ticker"], "side": side, "p": prob, "bid": bid, "ask": ask,
                          "tip": g["tip_ms"], "game_key": p["game_key"], "title": title, "team": p.get("team"),
                          "player": p.get("player"), "player_id": p.get("player_id"), "stat": p["stat"],
                          "photo": p.get("photo"), "initials": p.get("initials"), "projection": p.get("projection")})

    vetoed: set[str] = set()
    try:
        aid = (pv.get("account") or {}).get("id")
        vetoed = {r[0] for r in con.execute("SELECT ticker FROM paper_vetoes WHERE account_id=?", (aid,))}
    except sqlite3.Error:  # engine hasn't created the table yet
        pass
    ladder_gap, team_alarm = _prop_screens(props, rules)
    out = []
    for c in cands:
        e = _edge(c["p"], c["bid"], c["ask"], c["ticker"], rules)
        if not e or e["gap"] <= 0:
            continue
        status, reason = None, None
        opens = c["tip"] - window.open_before_ms
        line_key = (c["game_key"], c.get("player_id") or c.get("player"), c.get("stat"))
        team_key = (c["game_key"], _team_code(c.get("team")))
        if abs(e["gap"]) > rules.max_edge:
            status = "gap"
            reason = (f"Not betting: model and Kalshi are {abs(e['gap']) * 100:.0f}¢ apart, more than the "
                      f"{rules.max_edge * 100:.0f}¢ the bot trusts. Usually a model input error "
                      "(minutes, roster) rather than an edge.")
        elif c["kind"] == "prop" and team_key in team_alarm:
            status = "gap"
            reason = (f"Not betting {team_key[1]} props tonight: {team_alarm[team_key]:.0%} of them are "
                      f"{rules.team_gap_level * 100:.0f}¢+ away from Kalshi (normal is about 5%), which "
                      "usually means the model's inputs for this team are wrong.")
        elif c["kind"] == "prop" and abs(ladder_gap.get(line_key, 0.0)) > rules.max_edge:
            status = "gap"
            reason = (f"Not betting: another of {c['player']}'s lines is "
                      f"{abs(ladder_gap[line_key]) * 100:.0f}¢ away from Kalshi, and every line uses the same "
                      "projection, so the bot skips them all.")
        elif e["edge"] < rules.min_edge:
            continue  # after blending with Kalshi and fees there's no real edge: not a spot
        if status is None and c["ticker"] in vetoed:
            status, reason = "veto", "You vetoed this one, so the bot won't bet it."
        elif status is None and c["ticker"] in held_tickers:
            status, reason = "bet", "The bot has this bet."
        elif status is None and ((c["kind"] == "game" and c["game_key"] in held_games) or
                                 (c["kind"] == "prop" and (c["game_key"], c.get("player_id"), c.get("stat")) in held_lines)):
            status, reason = "held", "The bot already has a bet on this line (one per game or player stat)."
        elif status is None and c["kind"] == "prop" and (st := S.injured(con, c["player"], now)):
            status, reason = "injury", f"Not betting: {c['player']} is listed {st}; the model doesn't know that."
        elif status is None and now < opens:
            status, reason = "later", f"The bot can bet this from {_clock(opens)}."
        elif status is None and now > c["tip"] - window.close_before_ms:
            continue
        elif status is None:
            status, reason = "ready", "In the betting window: the bot should bet this on its next check."
        out.append({**c, "edge": round(e["edge"], 4), "gap": round(e["gap"], 4), "mid": e["mid"],
                    "price": e["price"], "status": status, "reason": reason})
    rank = {"bet": 0, "ready": 0, "held": 1, "later": 1, "injury": 2, "gap": 3, "veto": 3}
    out.sort(key=lambda x: (rank[x["status"]], -x["edge"]))
    return out[:limit]
