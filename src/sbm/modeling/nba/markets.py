"""Market prices per NBA game, lined up with ESPN game ids.

Sportsbook lines: SportsbookReview scrape (2007-08 to Jan 2026) and ESPN's
DraftKings open/close (most of 2025-26 onward). Kalshi: pre-game prices read
from 1-minute candles of both team markets.

On Kalshi each team has its own market, so backing the home team can be done
two ways: buy YES on the home market at its ask, or buy NO on the away market
at 1 - (away YES bid). We take whichever is cheaper, and likewise for the
away team.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from ..odds import devig_american


def _devig_cols(df: pd.DataFrame, home: str, away: str, prefix: str) -> pd.DataFrame:
    ok = df[home].abs().ge(100) & df[away].abs().ge(100)
    p = np.full(len(df), np.nan)
    vig = np.full(len(df), np.nan)
    for i, (a, b) in enumerate(zip(df[home].values, df[away].values)):
        if ok.iloc[i]:
            p[i], _, vig[i] = devig_american(a, b)
    bad = (vig < 0) | (vig > 0.10)  # broken rows in the scrape
    p[bad] = np.nan
    df[f"p_{prefix}"] = p
    df[f"vig_{prefix}"] = vig
    return df


def sportsbook_lines(games: pd.DataFrame, sbr: pd.DataFrame, espn: pd.DataFrame | None) -> pd.DataFrame:
    """Columns: p_sbr (de-vigged SBR close), p_dk_close, p_dk_open, and
    p_book_close = DraftKings close where available, else SBR."""
    g = games[["game_id", "date", "home_id", "away_id"]].copy()
    s = sbr.rename(columns={"ml_home": "ml_home_sbr", "ml_away": "ml_away_sbr", "total": "total_sbr"})
    s = s[["date", "home_id", "away_id", "ml_home_sbr", "ml_away_sbr", "total_sbr"]]
    out = g.merge(s, on=["date", "home_id", "away_id"], how="left")
    # A few SBR rows carry the previous calendar day (late games); fill those.
    miss = out.ml_home_sbr.isna()
    if miss.any():
        s2 = s.copy()
        s2["date"] = s2.date.map(lambda d: d + pd.Timedelta(days=1))
        alt = out.loc[miss, ["date", "home_id", "away_id"]].merge(s2, on=["date", "home_id", "away_id"], how="left")
        for c in ("ml_home_sbr", "ml_away_sbr", "total_sbr"):
            out.loc[miss, c] = alt[c].values
    out = _devig_cols(out, "ml_home_sbr", "ml_away_sbr", "sbr")
    if espn is not None and len(espn):
        e = espn[["game_id", "ml_home_close", "ml_away_close", "ml_home_open", "ml_away_open",
                  "spread_home_close", "total_close"]].rename(columns=lambda c: c if c == "game_id" else f"{c}_dk")
        out = out.merge(e, on="game_id", how="left")
        out = _devig_cols(out, "ml_home_close_dk", "ml_away_close_dk", "dk_close")
        out = _devig_cols(out, "ml_home_open_dk", "ml_away_open_dk", "dk_open")
        out["p_book_close"] = out.p_dk_close.fillna(out.p_sbr)
        out["ml_home_close"] = out.ml_home_close_dk.where(out.p_dk_close.notna(), out.ml_home_sbr)
        out["ml_away_close"] = out.ml_away_close_dk.where(out.p_dk_close.notna(), out.ml_away_sbr)
    else:
        out["p_book_close"] = out.p_sbr
        out["ml_home_close"], out["ml_away_close"] = out.ml_home_sbr, out.ml_away_sbr
    bad = out.p_book_close.isna()
    out.loc[bad, ["ml_home_close", "ml_away_close"]] = np.nan
    return out.drop(columns=["date", "home_id", "away_id"])


def _quote_at(c1: pd.DataFrame, ts: int) -> pd.DataFrame:
    """Last 1-minute candle per ticker ending at or before ts."""
    c = c1[c1.ts <= ts]
    return c.sort_values("ts").groupby("ticker").tail(1).set_index("ticker")


def kalshi_prices(km: pd.DataFrame, candles: pd.DataFrame,
                  offsets_min: tuple[int, ...] = (5, 60, 180)) -> pd.DataFrame:
    """One row per game: for each offset (minutes before tip),
    k{o}_buy_home / k{o}_buy_away (cheapest way to back each team, dollars),
    k{o}_mid_home (mid price of home winning), k{o}_spread, plus maker fill
    simulation for a bid posted at the offset and left until tip."""
    km = km[km.game_id.notna()].copy()
    km["game_id"] = km.game_id.astype(int)
    c1 = candles[candles.period_min == 1]
    groups = {t: d.sort_values("ts") for t, d in c1.groupby("ticker")}
    rows = []
    for gid, mk in km.groupby("game_id"):
        if len(mk) != 2:
            continue
        h = mk[mk.is_home]
        a = mk[~mk.is_home]
        if h.empty or a.empty:
            continue
        th, ta = h.ticker.iloc[0], a.ticker.iloc[0]
        if th not in groups or ta not in groups:
            continue
        tip = int(pd.Timestamp(h.tip_utc.iloc[0]).timestamp())
        ch, ca = groups[th], groups[ta]
        row = {"game_id": gid, "k_ticker_home": th, "k_ticker_away": ta,
               "k_result_home": 1 if h.result.iloc[0] == "yes" else (0 if h.result.iloc[0] == "no" else np.nan)}
        for o in offsets_min:
            ts = tip - 60 * o
            qh, qa = ch[ch.ts <= ts].tail(1), ca[ca.ts <= ts].tail(1)
            if qh.empty or qa.empty or ts - qh.ts.iloc[0] > 1800:
                continue
            hb, hk = qh.yes_bid.iloc[0], qh.yes_ask.iloc[0]
            ab, ak = qa.yes_bid.iloc[0], qa.yes_ask.iloc[0]
            if any(pd.isna(v) for v in (hb, hk, ab, ak)) or hk <= 0 or ak <= 0:
                continue
            buy_h = min(hk, 1 - ab)
            buy_a = min(ak, 1 - hb)
            # Best resting bid for backing each side (YES bid on own market or
            # NO bid on the other one), i.e. where a maker joins the queue.
            bid_h = max(hb, 1 - ak)
            bid_a = max(ab, 1 - hk)
            row[f"k{o}_buy_home"], row[f"k{o}_buy_away"] = buy_h, buy_a
            row[f"k{o}_bid_home"], row[f"k{o}_bid_away"] = bid_h, bid_a
            row[f"k{o}_mid_home"] = ((hb + hk) / 2 + 1 - (ab + ak) / 2) / 2
            row[f"k{o}_spread"] = buy_h - bid_h
            # Maker fill: a bid at bid_h posted at ts fills before tip if the
            # home market later trades below it (strict = conservative, we
            # were at the back of the queue) or at it (optimistic).
            later_h = ch[(ch.ts > ts) & (ch.ts <= tip)]
            later_a = ca[(ca.ts > ts) & (ca.ts <= tip)]
            low_h = later_h.price_low.min() if len(later_h) else np.nan
            high_a = later_a.price_high.max() if len(later_a) else np.nan
            low_a = later_a.price_low.min() if len(later_a) else np.nan
            high_h = later_h.price_high.max() if len(later_h) else np.nan
            # Backing home fills if home YES trades below our bid, or away YES
            # trades above 1 - our bid (someone bought away from our NO bid).
            row[f"k{o}_fill_home_strict"] = int((low_h < bid_h - 1e-9) or (high_a > 1 - bid_h + 1e-9))
            row[f"k{o}_fill_home_touch"] = int((low_h <= bid_h + 1e-9) or (high_a >= 1 - bid_h - 1e-9))
            row[f"k{o}_fill_away_strict"] = int((low_a < bid_a - 1e-9) or (high_h > 1 - bid_a + 1e-9))
            row[f"k{o}_fill_away_touch"] = int((low_a <= bid_a + 1e-9) or (high_h >= 1 - bid_a - 1e-9))
        # Volume traded in the last 3 hours before tip, both markets (contracts)
        row["k_volume_3h"] = float(ch[ch.ts <= tip].volume.sum() + ca[ca.ts <= tip].volume.sum())
        rows.append(row)
    return pd.DataFrame(rows)
