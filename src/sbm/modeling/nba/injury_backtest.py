"""Honest injury backtest: the live prop model fed only what the official
injury report said before tip-off, instead of who actually sat.

Earlier backtests of the injury-aware prop model ("oracle") used perfect
hindsight for tonight's absences. Live, the model sees the injury report:
questionable players who sit, late scratches and players listed out who play
are all invisible. This module rebuilds, for every scored game, the
"tonight" features from the report as it stood `minutes_before` tip, with the
same rules the live pipeline uses (availability.team_availability and
prop_pipeline._expected_to_play), and scores four versions on the same
markets:

  no_injury   pre-game model, absences only from the last game
  report      live model, tonight from the injury report (starters = last game's)
  report_st   as report, but with the actual starters (stands in for nba.com
              lineups, which are known ~30 min before tip; hindsight on starters only)
  oracle      live model with who actually sat (upper bound)

History: `sbm news injury-history` parquet (report_et, game_date,
game_time_et, matchup, team, player, status, reason).
"""

from __future__ import annotations

import logging

import numpy as np
import pandas as pd

from . import availability as AV
from . import prop_pipeline as PP
from . import props as P

log = logging.getLogger(__name__)

ET = "America/New_York"


def report_snapshot(hist: pd.DataFrame, games: pd.DataFrame, minutes_before: float) -> pd.DataFrame:
    """For each game (game_id, home_id, away_id, tip_utc), the rows of the
    newest report published at least `minutes_before` minutes before tip, in
    read_news_status() shape: source, game_date, team, player, status, matchup."""
    from .data import KALSHI_CODE_TO_ESPN_ID

    code = {v: k for k, v in KALSHI_CODE_TO_ESPN_ID.items()}
    h = hist.dropna(subset=["report_et", "game_date", "matchup"]).copy()
    h["report_ts"] = pd.to_datetime(h.report_et).dt.tz_localize(ET)
    g = games.copy()
    g["game_date"] = g.tip_utc.dt.tz_convert(ET).dt.strftime("%Y-%m-%d")
    g["matchup"] = g.away_id.map(code) + "@" + g.home_id.map(code)
    g["cutoff"] = g.tip_utc.dt.tz_convert(ET) - pd.Timedelta(minutes=minutes_before)
    m = h.merge(g[["game_id", "game_date", "matchup", "cutoff"]], on=["game_date", "matchup"])
    m = m[m.report_ts <= m.cutoff]
    if m.empty:
        return pd.DataFrame(columns=["game_id", "source", "game_date", "team", "player", "status", "matchup"])
    last = m.groupby("game_id").report_ts.transform("max")
    m = m[m.report_ts == last].copy()
    m["source"] = "nba_injury_report"
    m["player"] = m.player.where(m.player.notna() & (m.player.astype(str) != ""), None)
    return m[["game_id", "source", "game_date", "team", "player", "status", "matchup"]]


def _rosters(box: pd.DataFrame) -> dict[tuple[int, int], pd.DataFrame]:
    """(season, team) -> everyone who appeared for the team that season or
    the season before (names only, to match the report)."""
    r = box[["season", "team_id", "athlete_id", "athlete_display_name"]].drop_duplicates(
        ["season", "team_id", "athlete_id"])
    out = {}
    for (s, t), g in r.groupby(["season", "team_id"]):
        prev = r[(r.season == s - 1) & (r.team_id == t)]
        out[(int(s), int(t))] = pd.concat([g, prev]).drop_duplicates("athlete_id")
    return out


def report_availability(hist: pd.DataFrame, box: pd.DataFrame, game_ids: set[int],
                        minutes_before: float) -> dict[tuple[int, int], AV.TeamAvailability]:
    games = (box[box.game_id.isin(game_ids)]
             .assign(home_id=lambda d: np.where(d.is_home == 1, d.team_id, d.opponent_team_id),
                     away_id=lambda d: np.where(d.is_home == 1, d.opponent_team_id, d.team_id))
             .drop_duplicates("game_id")[["game_id", "season", "home_id", "away_id", "tip_utc"]])
    snap = report_snapshot(hist, games, minutes_before)
    rosters = _rosters(box)
    out: dict = {}
    for gid, s in snap.groupby("game_id"):
        g = games[games.game_id == gid]
        season = int(g.season.iloc[0])
        ro = pd.concat([rosters.get((season, int(g.home_id.iloc[0])), pd.DataFrame()),
                        rosters.get((season, int(g.away_id.iloc[0])), pd.DataFrame())])
        out.update(AV.team_availability(s.drop(columns="game_id"), g, ro))
    log.info("injury report found for %d of %d team-games", len(out), 2 * len(games))
    return out


def report_features(feat: pd.DataFrame, avail: dict, game_ids: set[int], *,
                    actual_starters: bool = False, actual_sits: bool = False) -> pd.DataFrame:
    """feat with every "tonight" column recomputed for `game_ids` from who the
    report says will play (the live rules), instead of who actually played."""
    f = feat.copy()
    f = f.sort_values(["athlete_id", "tip_utc"])
    prev_reason = f.groupby("athlete_id").reason.shift(1) if "reason" in f else pd.Series(None, index=f.index)
    f = f.sort_index()
    prev_reason = prev_reason.sort_index()
    sel = f.game_id.isin(game_ids).values
    hat = f.played.astype(bool).values.copy()
    st = f.starter.fillna(False).astype(bool)
    starter = st.values.copy()
    order = f.sort_values(["athlete_id", "tip_utc"]).index
    last_start = st.loc[order].groupby(f.athlete_id.loc[order]).shift(1).reindex(f.index)
    last_start = last_start.fillna(False).astype(bool).values
    for i in np.flatnonzero(sel):
        r = f.iloc[i]
        if pd.isna(r.athlete_id) or pd.isna(r.team_id):
            continue
        a = avail.get((int(r.game_id), int(r.team_id)))
        row = pd.Series({"played": r.played_last == 1, "reason": prev_reason.iloc[i]})
        if not actual_sits:
            hat[i] = PP._expected_to_play(row, int(r.athlete_id), a)
        if not actual_starters:
            starter[i] = bool(last_start[i]) and hat[i]
    f["played_hat"] = hat
    f.loc[sel, "starter"] = starter[sel]
    ph = f.played_hat
    gid = f.groupby(["game_id", "team_id"]).ngroup()
    out_t = (~ph).astype(float) * f.rot_min
    f.loc[sel, "out_tonight"] = out_t[sel]
    f.loc[sel, "team_out_tonight"] = (gid.map(out_t.groupby(gid).sum()) - out_t)[sel]
    newly = ((f.played_last == 1) & ~ph).astype(float) * f.rot_min
    back = ((f.played_last == 0) & ph).astype(float) * f.rot_min
    f.loc[sel, "team_newly_out"] = (gid.map(newly.groupby(gid).sum()) - newly)[sel]
    f.loc[sel, "team_back_in"] = (gid.map(back.groupby(gid).sum()) - back)[sel]
    rot = f.min_ewm10.fillna(0).where(f.min_ewm10 >= 12, 0.0)
    opp_key = pd.MultiIndex.from_arrays([f.game_id, f.opponent_team_id])
    for s in P.MATCHUP_STATS:
        if f"tm_miss_{s}_tonight" not in f:
            continue
        prod = rot * f[f"rate_{s}_25"].fillna(0)
        o = prod * (~ph)
        tot = gid.map(prod.groupby(gid).sum()).clip(lower=1e-6)
        ot = gid.map(o.groupby(gid).sum())
        f.loc[sel, f"tm_miss_{s}_tonight"] = ((ot - o) / tot)[sel]
        team_share = (ot / tot).groupby([f.game_id, f.team_id]).first()
        f.loc[sel, f"opp_miss_{s}_tonight"] = team_share.reindex(opp_key).values[sel]
    return f.drop(columns="played_hat")


def run(stats: list[str], hist: pd.DataFrame, *, minutes_before: float = 60, rps: float = 8.0,
        seasons=(2026, 2027)) -> dict:
    from . import prop_backtest as PB
    from . import prop_markets as PM

    feat, rows = PP.build_eval_rows(stats, seasons=seasons)
    feat = P.add_matchup_features(feat)
    mk = PM.attach_games(PM.load_prop_markets(stats), sorted(rows.season.unique().tolist()))
    candles = PM.sync_prop_candles(mk[mk.ticker.isin(set(rows.ticker))], rps=rps)
    gids = set(rows.game_id.astype(int))
    avail = report_availability(hist, feat, gids, minutes_before)
    rows = rows[rows.game_id.isin({g for g, _ in avail})].copy()  # games with a report only
    m = PP.LIVE_MATCHUP
    pre = P.walk_forward_probs(feat, rows, stats)
    rows["p_no_injury"] = pre.p_model
    rows["p_oracle"] = P.walk_forward_probs(feat, rows, stats, oracle=True, matchup=m).p_model
    for name, st in (("p_report", False), ("p_report_st", True)):
        rf = report_features(feat, avail, gids, actual_starters=st)
        rows[name] = P.walk_forward_probs(feat, rows, stats, oracle=True, matchup=m, pred_feat=rf).p_model
    cols = ["p_no_injury", "p_report", "p_report_st", "p_oracle"]
    rows = rows.dropna(subset=cols)
    rows = PP.attach_prices(rows, candles, minutes_before)
    tag = f"t{int(minutes_before)}"
    priced = rows.dropna(subset=[f"mid_{tag}"])
    res = {"n_rows": len(rows), "n_priced": len(priced), "minutes_before": minutes_before,
           "team_games_with_report": len(avail)}
    res["accuracy"] = PB.accuracy_table(priced, {"kalshi": f"mid_{tag}", **{c[2:]: c for c in cols}})
    for c in cols:
        res[f"blend_{c[2:]}"] = PB.blend(priced, f"mid_{tag}", c)
        for s, lab in ((PB.DESIGN, "design"), (PB.HOLDOUT, "holdout")):
            res[f"paired_{c[2:]}_vs_kalshi_{lab}"] = PB.paired(priced, c, f"mid_{tag}", s)
        b03 = priced.assign(p_b=(0.7 * priced[f"mid_{tag}"] + 0.3 * priced[c]))
        res[f"taker_{c[2:]}_blend03"] = {lab: PP.summarize(PP.taker_bets(b03[b03.season.isin(s)], "p_b", tag,
                                                                         min_edge=0.03))
                                         for s, lab in ((PB.DESIGN, "design"), (PB.HOLDOUT, "holdout"))}
    res["rows"] = rows
    return res


def report_markdown(res: dict) -> str:
    from .prop_backtest import _md

    lines = [f"# Prop model with the real injury report (T-{res['minutes_before']:.0f} min)", "",
             f"{res['n_priced']} priced markets ({res['n_rows']} scored); "
             f"{res['team_games_with_report']} team-games had a report before the cutoff.", "",
             "## Log loss (lower is better)", "", _md(res["accuracy"]), ""]
    for k in [k for k in res if k.startswith(("blend_", "paired_", "taker_"))]:
        lines.append(f"- **{k}**: {res[k]}")
    return "\n".join(lines) + "\n"
