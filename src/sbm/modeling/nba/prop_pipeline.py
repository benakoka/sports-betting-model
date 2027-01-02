"""Glue for the player prop model: Kalshi markets -> players -> features ->
walk-forward probabilities -> comparison with Kalshi prices and betting
simulations.
"""

from __future__ import annotations

import logging
import re

import numpy as np
import pandas as pd

from .. import metrics as M
from ..odds import kalshi_fee, logit
from . import prop_markets as PM
from . import props as P

log = logging.getLogger(__name__)


def match_players(mk: pd.DataFrame, feat: pd.DataFrame) -> pd.DataFrame:
    """Add athlete_id to each market by (game, team, name); fall back to
    (game, team, jersey) from the ticker's player code ('WASADAVIS23')."""
    f = feat[["game_id", "team_id", "athlete_id", "athlete_display_name", "athlete_jersey"]].copy()
    f["nn"] = f.athlete_display_name.map(PM.norm_name)
    f["last"] = f.nn.str.split().str[-1]
    f["jersey"] = f.athlete_jersey.astype(str).str.extract(r"(\d+)")[0]
    by_name = {(r.game_id, r.team_id, r.nn): r.athlete_id for r in f.itertuples()}
    by_jersey = {(r.game_id, r.team_id, r.jersey): r.athlete_id for r in f.itertuples() if r.jersey}
    by_last = {}
    for r in f.itertuples():
        by_last.setdefault((r.game_id, r.team_id, r.last), []).append(r.athlete_id)

    out = mk.copy()
    nn = out.player_name.map(PM.norm_name)
    jersey = out.player_code.str.extract(r"(\d+)$")[0]
    ids = []
    for gid, tid, n, j in zip(out.game_id, out.team_id, nn, jersey):
        a = by_name.get((gid, tid, n))
        if a is None and isinstance(j, str):
            a = by_jersey.get((gid, tid, j))
        if a is None and isinstance(n, str) and n:
            c = by_last.get((gid, tid, n.split()[-1]), [])
            a = c[0] if len(c) == 1 else None
        ids.append(a)
    out["athlete_id"] = ids
    return out


def build_eval_rows(stats: list[str], seasons=(2026, 2027)) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Returns (feat, rows). rows = one per Kalshi prop market whose player
    played, with outcome y (1 = YES won) and the realised stat."""
    box = P.add_missing_absences(P.load_box(list(range(2019, max(seasons) + 1))))
    feat = P.build_features(box)
    mk = PM.load_prop_markets(stats)
    mk = PM.attach_games(mk, list(seasons))
    mk = mk[mk.game_id.notna()].copy()
    mk["game_id"] = mk.game_id.astype(int)
    mk = match_players(mk, feat)
    n0 = len(mk)
    mk = mk[mk.athlete_id.notna()].copy()
    log.info("matched %d of %d prop markets to a player", len(mk), n0)
    mk["athlete_id"] = mk.athlete_id.astype(feat.athlete_id.dtype)
    cols = ["game_id", "athlete_id", "season", "played", "minutes"] + list(
        {c for s in stats for c in P.STAT_COLS[s]})
    mk = mk.merge(feat[cols], on=["game_id", "athlete_id"], how="left")
    mk["actual"] = np.nan
    for s in stats:
        sel = mk.stat == s
        mk.loc[sel, "actual"] = P.stat_value(mk[sel], s)
    mk["y"] = mk.result.map({"yes": 1, "no": 0})
    # Settled at a "fair price" (player never entered) or not settled: drop.
    fair = mk.settlement_value.notna() & ~mk.settlement_value.isin([0.0, 1.0])
    mk = mk[mk.y.notna() & ~fair & (mk.played == True)].copy()  # noqa: E712
    mk["y"] = mk.y.astype(int)
    mk["box_agrees"] = (mk.actual >= mk.threshold).astype(int) == mk.y
    return feat, mk.reset_index(drop=True)


# ------------------------------------------------------------ evaluation

def attach_prices(rows: pd.DataFrame, candles: pd.DataFrame, minutes_before: float,
                  max_stale_min: float = 180) -> pd.DataFrame:
    ref = rows.drop_duplicates("ticker").set_index("ticker").tip_utc
    px = PM.price_at(candles, ref, minutes_before)
    tag = f"t{int(minutes_before)}"
    px = px[px.staleness_min <= max_stale_min]
    px = px.rename(columns={"yes_bid": f"bid_{tag}", "yes_ask": f"ask_{tag}",
                            "staleness_min": f"stale_{tag}"})
    out = rows.merge(px.astype(float), left_on="ticker", right_index=True, how="left")
    bid, ask = out[f"bid_{tag}"], out[f"ask_{tag}"]
    good = (bid > 0) & (ask < 1) & (ask > bid)
    out[f"mid_{tag}"] = ((bid + ask) / 2).where(good)
    return out


def taker_bets(df: pd.DataFrame, p_col: str, tag: str, *, min_edge: float = 0.0,
               min_price: float = 0.05, max_price: float = 0.95,
               contracts: float = 100.0) -> pd.DataFrame:
    """Buy YES at the ask or NO at 1 - bid when the model's EV per $ after
    the taker fee clears min_edge. Props are not on Kalshi's maker-fee list,
    so the taker fee is the only cost. Held to settlement."""
    rows = []
    d = df[[p_col, f"bid_{tag}", f"ask_{tag}", "y", "stat", "ticker", "season", "tip_utc"]].dropna()
    for r in d.itertuples(index=False):
        p, bid, ask, y = getattr(r, p_col), getattr(r, f"bid_{tag}"), getattr(r, f"ask_{tag}"), r.y
        best = None
        for side, ps, price in (("yes", p, ask), ("no", 1 - p, 1 - bid)):
            if not (min_price <= price <= max_price):
                continue
            fee = kalshi_fee(price, contracts) / contracts
            ev = (ps - price - fee) / (price + fee)
            if best is None or ev > best[1]:
                best = (side, ev, ps, price, fee)
        if best is None or best[1] < min_edge:
            continue
        side, ev, ps, price, fee = best
        won = y == 1 if side == "yes" else y == 0
        cost = price + fee
        rows.append({"ticker": r.ticker, "stat": r.stat, "season": r.season, "tip_utc": r.tip_utc,
                     "side": side, "p": ps, "price": price, "fee": fee, "ev": ev, "won": int(won),
                     "profit": (float(won) - cost) / cost})
    return pd.DataFrame(rows)


def maker_bets(df: pd.DataFrame, candles: pd.DataFrame, p_col: str, tag: str, minutes_before: float,
               *, min_edge: float = 0.02, min_price: float = 0.05,
               max_price: float = 0.95) -> pd.DataFrame:
    """Join the best bid on the side the
    model likes (YES bid, or NO bid = 1 - YES ask), from `minutes_before`
    until tip, no fee (props have no maker fee). Filled only if a later
    1-minute candle traded *through* our price (strict: price_low < our YES
    bid, or price_high > YES ask for a NO bid). Queue position is ignored,
    so 'strict' is the honest version."""
    c = candles[candles.period_min == 1][["ticker", "ts", "price_low", "price_high"]].dropna()
    c = c.merge(df[["ticker", "tip_utc"]].drop_duplicates("ticker"), on="ticker")
    tip = c.tip_utc.map(lambda t: int(pd.Timestamp(t).timestamp()))
    c = c[(c.ts > tip - minutes_before * 60) & (c.ts <= tip)]
    lo = c.groupby("ticker").price_low.min()
    hi = c.groupby("ticker").price_high.max()
    rows = []
    d = df[[p_col, f"bid_{tag}", f"ask_{tag}", "y", "stat", "ticker", "season", "tip_utc"]].dropna()
    for r in d.itertuples(index=False):
        p, bid, ask = getattr(r, p_col), getattr(r, f"bid_{tag}"), getattr(r, f"ask_{tag}")
        opts = []
        if min_price <= bid <= max_price:
            opts.append(("yes", p, bid, lo.get(r.ticker, np.nan) < bid))
        if min_price <= 1 - ask <= max_price:
            opts.append(("no", 1 - p, 1 - ask, hi.get(r.ticker, np.nan) > ask))
        best = max(opts, key=lambda o: (o[1] - o[2]) / o[2], default=None)
        if best is None:
            continue
        side, ps, price, filled = best
        ev = (ps - price) / price
        if ev < min_edge or not filled:
            continue
        won = r.y == 1 if side == "yes" else r.y == 0
        rows.append({"ticker": r.ticker, "stat": r.stat, "season": r.season, "tip_utc": r.tip_utc,
                     "side": side, "p": ps, "price": price, "fee": 0.0, "ev": ev, "won": int(won),
                     "profit": (float(won) - price) / price})
    return pd.DataFrame(rows)


def summarize(b: pd.DataFrame) -> dict:
    if b is None or b.empty:
        return {"bets": 0}
    roi, lo, hi = M.bootstrap_mean_ci(b.profit.values)
    return {"bets": int(len(b)), "roi": roi, "roi_lo": lo, "roi_hi": hi,
            "win_rate": float(b.won.mean()), "avg_price": float(b.price.mean()),
            "avg_ev_claimed": float(b.ev.mean())}


def calibration(y, p, edges=(0, .05, .15, .3, .45, .55, .7, .85, .95, 1)) -> pd.DataFrame:
    d = pd.DataFrame({"y": y, "p": p}).dropna()
    d["bucket"] = pd.cut(d.p, list(edges))
    return d.groupby("bucket", observed=True).agg(n=("y", "size"), avg_price=("p", "mean"),
                                                   won=("y", "mean")).reset_index()


# -------------------------------------------------------------- live predict

def open_prop_markets(stats: list[str]) -> pd.DataFrame:
    """Currently open Kalshi prop markets (public endpoint, no key)."""
    from ..kalshi_history import _Api

    api = _Api(rps=4.0)
    rows = []
    for stat in stats:
        series = PM.PROP_STATS[stat][0]
        cursor = None
        while True:
            params = {"series_ticker": series, "status": "open", "limit": 1000}
            if cursor:
                params["cursor"] = cursor
            d = api.get("markets", params) or {}
            ms = d.get("markets", [])
            for m in ms:
                m["source"] = "live"
            rows += ms
            cursor = d.get("cursor")
            if not cursor or not ms:
                break
    if not rows:
        return pd.DataFrame()
    raw = pd.DataFrame(rows)
    for col in ("open_time", "close_time"):
        raw[col] = pd.to_datetime(raw[col], utc=True, format="ISO8601", errors="coerce")
    out = []
    for stat in stats:
        series = PM.PROP_STATS[stat][0]
        sub = raw[raw.ticker.str.startswith(series + "-")].copy()
        if len(sub):
            sub["series_ticker"] = series
            out.append(PM._tidy_markets(sub, stat))
    return pd.concat(out, ignore_index=True) if out else pd.DataFrame()


def current_rosters(box: pd.DataFrame) -> pd.DataFrame:
    """Each team's roster as of its most recent game (players who played or
    sat), minus anyone who has since appeared for another team."""
    last = box.sort_values("tip_utc").groupby("team_id").game_id.last()
    r = box[box.game_id.isin(last.values) & box.team_id.isin(last.index)]
    r = r[r.game_id.values == last.reindex(r.team_id).values]
    latest_team = box.sort_values("tip_utc").groupby("athlete_id").team_id.last()
    r = r[r.team_id.values == latest_team.reindex(r.athlete_id).values]
    return r


RETURN_STATUSES = {"probable", "available", "questionable", "removed"}


def _expected_to_play(r, aid: int, a) -> bool:
    """Will this player play tonight? r = his row from the team's last game.

    Played last game: yes, unless tonight's report or lineup rules him out.
    Sat last game: the report and lineups only list injured / inactive players,
    so "not listed" does not mean "back": a healthy scratch (coach's decision)
    is never on the report and is listed as active bench. He counts as back
    only with positive evidence: starting tonight, cleared on the report
    (probable / available / questionable / dropped off it), or listed active
    tonight after an absence that wasn't a coach's decision."""
    if a is None:
        return bool(r.played)
    if aid in a.sits:
        return False
    if bool(r.played):
        return True
    if aid in a.starters or a.statuses.get(aid) in RETURN_STATUSES:
        return True
    coach = "coach" in str(getattr(r, "reason", "") or "").lower()
    return aid in a.listed and not coach


def upcoming_player_rows(box: pd.DataFrame, games: pd.DataFrame, avail: dict | None = None) -> pd.DataFrame:
    """Placeholder box rows for games not played yet: each team's roster
    from its most recent game, stats unknown (NaN). Appending these to the
    box and rebuilding features gives every player his pre-game features
    (all features are shifted, so the unknown stats are never used).

    `played` / `starter` say who is expected to play / start tonight. With
    tonight's injury report or lineup (`avail`, from availability.py) they come
    from there; without it, a player is expected to play and start exactly as
    he did in the team's last game."""
    avail = avail or {}
    rows = []
    roster = current_rosters(box)
    latest = box.sort_values("tip_utc").groupby("athlete_id").last()
    for g in games.itertuples():
        for team, opp, home in ((g.home_id, g.away_id, 1), (g.away_id, g.home_id, 0)):
            tr = roster[roster.team_id == team]
            a = avail.get((int(g.game_id), int(team)))
            # Players back from an absence aren't in the last game's box; tonight's
            # lineup listing them (starting or bench) brings them back.
            back = sorted(x for x in (a.listed if a is not None else set())
                          if x not in set(tr.athlete_id.astype(int)) and x in latest.index)
            if back:
                extra = latest.loc[back].reset_index()
                extra["team_id"] = team
                extra["played"] = True
                tr = pd.concat([tr, extra[[c for c in tr.columns if c in extra.columns]]], ignore_index=True)
            if tr.empty:
                continue
            for r in tr.itertuples():
                aid = int(r.athlete_id)
                played = _expected_to_play(r, aid, a)
                if a is not None and a.lineup_known:
                    starter = aid in a.starters
                else:
                    starter = bool(r.starter) and played
                rows.append({
                    "game_id": g.game_id, "season": g.season, "season_type": 2,
                    "game_date_time": g.tip_utc, "tip_utc": g.tip_utc,
                    "athlete_id": r.athlete_id, "athlete_display_name": r.athlete_display_name,
                    "athlete_jersey": r.athlete_jersey,
                    "athlete_position_abbreviation": r.athlete_position_abbreviation,
                    "team_id": team, "opponent_team_id": opp,
                    "home_away": "home" if home else "away", "is_home": home,
                    "starter": starter, "played": played, "upcoming": True,
                    "avail_status": (a.statuses.get(aid) if a is not None else None),
                    "avail_source": ("report" if a is not None and a.report_in else "last_game"),
                })
    up = pd.DataFrame(rows)
    for c in ["minutes"] + P.BASE_STATS:
        up[c] = np.nan
    return up


# Live prop model: knows tonight's absences (from the injury report) and how
# missing teammates' / opponents' production shifts to everyone else. In the
# 2026-27 backtest this version, blended with Kalshi's price, beat Kalshi alone
# (log loss 0.4913 vs 0.4944 at T-60 min); the version without tonight's
# absences didn't. See docs/nba_props_report.md.
LIVE_MATCHUP = ("pvd", "opp_miss", "tm_miss", "h2h")
# Extra input groups (props_extra.py) the live model uses: only the ones that
# improved log loss in the Dec 2026 walk-forward test over 2024-25, 2025-26
# and 2026-27 (docs/nba_prop_inputs_report.md).
LIVE_EXTRA: tuple[str, ...] = ("shots", "wowy")


# Refitting is most of a run's work and history only changes when games finish, so
# the fitted models are kept on disk. They are refitted overnight when there are new
# results; a day's worth of extra games barely moves a model trained on ~260k
# player-games, and the features always use the newest results either way.
REFIT_HOURS_PT = range(1, 10)
MAX_MODEL_AGE_H = 48.0
MODEL_FILE = "prop_models.pkl"


def _model_config(stats: list[str], extra: tuple[str, ...], train_from_season: int, attribution: bool) -> tuple:
    import sklearn

    return (P.MODEL_VERSION, sklearn.__version__, tuple(stats), LIVE_MATCHUP, extra, train_from_season, attribution)


def _history_sig(box: pd.DataFrame) -> tuple:
    return (len(box), str(box.tip_utc.max()), float(box.points.sum()), float(box.minutes.sum()))


def load_models(config: tuple, sig: tuple, now: pd.Timestamp) -> dict | None:
    """The saved models if they're still good to use, else None (time to refit)."""
    import pickle

    from .data import cache_dir

    try:
        c = pickle.loads((cache_dir() / MODEL_FILE).read_bytes())
        if c["config"] != config:
            return None
        age_h = (now - c["fitted"]).total_seconds() / 3600
    except Exception:  # noqa: BLE001 - missing or unreadable just means a refit
        return None
    if c["sig"] == sig:
        return c
    if age_h > MAX_MODEL_AGE_H or now.tz_convert("America/Los_Angeles").hour in REFIT_HOURS_PT:
        return None
    return c


def fit_models(hist: pd.DataFrame, stats: list[str], extra: tuple[str, ...], config: tuple, sig: tuple,
               now: pd.Timestamp, attribution: bool) -> dict:
    """The live model, plus for each live input group the same model without that
    group, so every prediction can also store "what we'd have said without it" and
    the daily scorecard can show which inputs help or hurt."""
    import pickle

    from .data import cache_dir

    out = {"config": config, "sig": sig, "fitted": now, "attr": {},
           "model": P.PropModel(stats, oracle=True, matchup=LIVE_MATCHUP, extra=extra).fit(hist)}
    if attribution:
        try:
            out["attr"] = {g: P.PropModel(stats, oracle=True, matchup=LIVE_MATCHUP,
                                          extra=tuple(x for x in extra if x != g)).fit(hist) for g in extra}
        except Exception as e:  # noqa: BLE001 - attribution must never block prices
            log.warning("attribution models failed: %s", e)
    try:
        path = cache_dir() / MODEL_FILE
        tmp = path.with_suffix(".tmp")
        tmp.write_bytes(pickle.dumps(out))
        tmp.replace(path)
    except OSError as e:
        log.warning("could not save the prop models: %s", e)
    return out


def _live_features(allrows: pd.DataFrame, extra: tuple[str, ...], only: set | None) -> pd.DataFrame:
    from . import data as D

    everyone = None if only is None else allrows
    feat = P.add_matchup_features(P.build_features(allrows, only), everyone=everyone)
    if extra:
        from . import props_extra as PX

        off = D.load_espn_officials(allrows.game_id.unique().tolist()) if "refs" in extra else None
        feat = PX.add_extra_features(feat, extra, officials=off, everyone=everyone)
    return feat


def predict_open_props(stats: list[str], *, days_ahead: float = 2.0, now: pd.Timestamp | None = None,
                       markets: pd.DataFrame | None = None, db_path=None,
                       train_from_season: int = 2021, attribution: bool = True) -> pd.DataFrame:
    """Fit on every finished player-game (or use the saved fit, see load_models)
    and price every open Kalshi prop market for games in the next `days_ahead` days. With `db_path`, tonight's
    absences come from the news tracker's injury report and lineups."""
    from . import availability as AV
    from . import data as D

    season = D.current_season()
    # Absent players get rows (ESPN omits most of them): +0.0005 ladder log
    # loss in the walk-forward test, better in 19 of 25 month x stat cells.
    box = P.add_missing_absences(P.load_box(list(range(train_from_season - 1, season + 1))))
    up_games = D.load_upcoming(season)
    now = now if now is not None else pd.Timestamp.now(tz="UTC")
    up_games = up_games[(up_games.tip_utc > now - pd.Timedelta(hours=1))
                        & (up_games.tip_utc < now + pd.Timedelta(days=days_ahead))]
    mk = open_prop_markets(stats) if markets is None else markets
    if mk.empty or up_games.empty:
        return pd.DataFrame()
    avail = AV.load_availability(db_path, up_games, AV.season_rosters(box)) if db_path else {}
    up_rows = upcoming_player_rows(box, up_games, avail)
    extra = tuple(LIVE_EXTRA)
    config = _model_config(stats, extra, train_from_season, attribution)
    sig = _history_sig(box)
    fitted = load_models(config, sig, now)
    box["upcoming"] = False
    allrows = pd.concat([box, up_rows], ignore_index=True)
    del box
    allrows["played"] = allrows.played.astype(bool)
    allrows["minutes"] = allrows.minutes.fillna(0.0)  # only feeds shifted features
    for c in P.BASE_STATS:
        allrows[c] = allrows[c].fillna(0.0)
    # Without a refit only tonight's players need features.
    only = set(up_rows.athlete_id) if fitted else None
    feat = _live_features(allrows, extra, only)
    del allrows
    fut = feat[feat.upcoming.astype(bool)].copy()
    if fitted is None:
        hist = feat[~feat.upcoming.astype(bool) & (feat.season >= train_from_season)]
        del feat
        fitted = fit_models(hist, stats, extra, config, sig, now, attribution)
        del hist
    else:
        del feat
    model, attr = fitted["model"], fitted["attr"]

    mk = PM.attach_games(mk, [season])
    mk = mk[mk.game_id.notna()].copy()
    mk["game_id"] = mk.game_id.astype(int)
    mk = match_players(mk, fut)
    mk = mk[mk.athlete_id.notna()].copy()
    # Players expected to sit get no price: a player who doesn't play settles
    # at Kalshi's "fair price", so there's nothing to bet on.
    sit = fut[~fut.played.astype(bool)]
    sitting = set(zip(sit.game_id.astype(int), sit.athlete_id.astype(int)))
    keep = [(g, a) not in sitting for g, a in zip(mk.game_id.astype(int), mk.athlete_id.astype(int))]
    mk = mk[keep].copy()
    mk["athlete_id"] = mk.athlete_id.astype(fut.athlete_id.dtype)
    X = fut.set_index(["game_id", "athlete_id"])
    out = []
    for stat in stats:
        m = mk[mk.stat == stat]
        if m.empty:
            continue
        x = X.reindex(pd.MultiIndex.from_arrays([m.game_id, m.athlete_id])).reset_index()
        ok = x.min_ewm10.notna().values
        m, x = m[ok].copy(), x[ok]
        if m.empty:
            continue
        m["mu"] = model.predict_mean(x, stat)
        m["min_pred"] = model.min_model.predict(model._prep(x)[model._min_feats()].values)
        m["p_yes"] = model.prob_at_least(m.mu.values, m.threshold.values, stat)
        if attr:
            without = {g: am.prob_at_least(am.predict_mean(x, stat), m.threshold.values, stat)
                       for g, am in attr.items()}
            m["p_without"] = [{g: round(float(v[i]), 4) for g, v in without.items()} for i in range(len(m))]
        out.append(m)
    if not out:
        return pd.DataFrame()
    res = pd.concat(out, ignore_index=True)
    # plain-English context: who on each side is expected to sit tonight
    sits = up_rows[~up_rows.played.astype(bool)]
    names = sits.groupby(["game_id", "team_id"]).athlete_display_name.agg(lambda x: ", ".join(sorted(x)))
    src = up_rows.groupby(["game_id", "team_id"]).avail_source.first()
    key = pd.MultiIndex.from_arrays([res.game_id.astype(int), res.team_id.astype(int)])
    res["teammates_out"] = names.reindex(key).fillna("").values
    res["avail_source"] = src.reindex(key).values
    return res
