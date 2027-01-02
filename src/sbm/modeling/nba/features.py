"""Pre-game features for every NBA game, built strictly from earlier games.

Walks the games in date order. For each date it first computes features for
all of that day's games from the current state, then updates the state with
their results, so nothing from a game (or any later game) can leak into its
own features.

Feature groups
  elo_*      margin-of-victory Elo (FiveThirtyEight style)
  rr_*       decayed ridge ratings: opponent-adjusted offense/defense per 100
             possessions, pace, and the predicted margin and total they imply
  rest_*     days since last game, back-to-backs, games in the last 7 days
  gs_*, pm_* player-based team strength from expected minutes x per-minute
             value (gs = game score, pm = plus-minus). *_full = everyone in the
             recent rotation; the availability versions are differences from it:
               *_lag  leak-free: who played in the team's previous game
               *_tip  who actually played in this game. Stands in for
                            the final injury report / starting lineups, which
                            are public shortly before tip-off. Only use it to
                            measure what injury news is worth, or live with a
                            real injury feed.
"""

from __future__ import annotations

import hashlib
import logging
import pickle
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd

from ..ratings import DecayedRidge, Elo, gamescore

log = logging.getLogger(__name__)

EPOCH = date(2000, 1, 1)


@dataclass
class FeatureConfig:
    elo_k: float = 20.0
    elo_home_adv: float = 100.0
    elo_revert: float = 0.25
    rr_tau: float = 240.0  # tuned on 2010-2017 (flat between 120 and 240)
    rr_season_carry: float = 0.6
    rr_l2: float = 2.0
    # player value: exponentially weighted with this half-life in games
    player_halflife_games: float = 40.0
    player_prior_minutes: float = 150.0  # shrink value toward replacement
    replacement_gs_per_min: float = 0.12
    rotation_games: int = 10  # a player is "in the rotation" if he played in the last N team games


@dataclass
class _Player:
    team: int = 0
    w_min: float = 0.0  # decayed sum of minutes
    w_gs: float = 0.0  # decayed sum of game score
    w_pm: float = 0.0  # decayed sum of plus-minus
    w_n: float = 0.0  # decayed count of games played
    last_team_game: int = -999  # team game index when last played


@dataclass
class _Team:
    last_day: int | None = None
    days_played: list = field(default_factory=list)
    game_index: int = 0  # number of games played (all seasons)
    season_games: int = 0
    season: int | None = None
    last_lineup: set = field(default_factory=set)


class _PlayerModel:
    """Per-player value from box scores, exponentially weighted by game.

    Two value measures per minute, both shrunk toward replacement level by
    `player_prior_minutes` of pseudo-data:
      gs: Hollinger game score per minute, minus replacement level
      pm: on-court plus-minus per minute (noisy and teammate-confounded, but
          it sees defence, which the box score mostly doesn't)
    """

    def __init__(self, cfg: FeatureConfig):
        self.cfg = cfg
        self.decay = 0.5 ** (1.0 / cfg.player_halflife_games)
        self.players: dict[int, _Player] = defaultdict(_Player)
        self.roster: dict[int, set[int]] = defaultdict(set)  # team -> player ids

    def values(self, p: _Player) -> tuple[float, float]:
        c = self.cfg
        k = c.player_prior_minutes
        gs = (p.w_gs + k * c.replacement_gs_per_min) / (p.w_min + k) - c.replacement_gs_per_min
        pm = p.w_pm / (p.w_min + 3 * k)
        return gs, pm

    def exp_minutes(self, p: _Player) -> float:
        return p.w_min / p.w_n if p.w_n > 0 else 0.0

    def strength(self, ids) -> tuple[float, float]:
        """Expected-minutes-weighted value of a set of players. Minutes are
        scaled down to 240 when they add up to more; minutes nobody covers
        count as replacement level (zero)."""
        ps = [self.players[i] for i in ids if i in self.players]
        if not ps:
            return 0.0, 0.0
        mins = np.array([self.exp_minutes(p) for p in ps])
        tot = mins.sum()
        if tot <= 0:
            return 0.0, 0.0
        mins = mins * min(1.0, 240.0 / tot)
        vals = np.array([self.values(p) for p in ps])
        return float(mins @ vals[:, 0]), float(mins @ vals[:, 1])

    def rotation(self, team: int, team_game_index: int) -> list[int]:
        k = self.cfg.rotation_games
        return [pid for pid in self.roster[team]
                if team_game_index - self.players[pid].last_team_game <= k]

    def update_game(self, team: int, team_game_index: int, rows: list[tuple]) -> None:
        """rows: (athlete_id, minutes, gamescore, plus_minus) for players who played."""
        for pid, mins, gs, pmv in rows:
            p = self.players[pid]
            if p.team != team:
                self.roster[p.team].discard(pid)
                p.team = team
                self.roster[team].add(pid)
            p.w_min = p.w_min * self.decay + mins
            p.w_gs = p.w_gs * self.decay + gs
            p.w_pm = p.w_pm * self.decay + pmv
            p.w_n = p.w_n * self.decay + 1.0
            p.last_team_game = team_game_index


_BOX_COLS = ["game_id", "team_id", "athlete_id", "minutes", "did_not_play", "plus_minus", "points",
             "field_goals_made", "field_goals_attempted", "free_throws_made", "free_throws_attempted",
             "offensive_rebounds", "defensive_rebounds", "steals", "assists", "blocks", "fouls", "turnovers"]
_GAME_COLS = ["game_id", "season", "day", "tip_utc", "home_id", "away_id", "neutral_site",
              "home_score", "away_score", "h_poss", "a_poss"]
RESUME_DAYS = 7  # re-walk the last week every time: recent box scores still get corrected


def _past_sig(g: pd.DataFrame, pb: pd.DataFrame | None, day: int, cfg: FeatureConfig) -> str:
    """Identifies everything the walk has seen before `day`, and the code that walks."""
    h = hashlib.sha256(repr((cfg, pd.__version__, np.__version__)).encode())
    from .. import ratings
    for f in (__file__, ratings.__file__):
        h.update(Path(f).read_bytes())
    past = g[g.day < day]
    h.update(pd.util.hash_pandas_object(past[_GAME_COLS], index=False).values.tobytes())
    if pb is not None:
        rows = pb.loc[pb.game_id.isin(past.game_id), _BOX_COLS]
        h.update(pd.util.hash_pandas_object(rows, index=False).values.tobytes())
    return h.hexdigest()


def _load_walk(path: Path, g, pb, latest_day: int, cfg) -> dict | None:
    """The saved walk, if nothing it was built from has changed since."""
    try:
        c = pickle.loads(path.read_bytes())
        if c["day"] <= latest_day and c["sig"] == _past_sig(g, pb, c["day"], cfg):
            return c
    except FileNotFoundError:
        pass
    except Exception as e:  # damaged or from another version: walk from the start
        log.warning("saved game features unreadable (%s); rebuilding", e)
    return None


def _save_walk(path: Path, walk: dict) -> None:
    try:
        tmp = path.with_suffix(".tmp")
        tmp.write_bytes(pickle.dumps(walk))
        tmp.replace(path)
    except OSError as e:  # a full disk must not stop the predictions
        log.warning("can't save game features (%s)", e)


def _player_rows(pb: pd.DataFrame) -> dict[tuple[int, int], list[tuple]]:
    pb = pb[(pb.minutes > 0) & (~pb.did_not_play.fillna(False).astype(bool))].copy()
    cols = ["points", "field_goals_made", "field_goals_attempted", "free_throws_made",
            "free_throws_attempted", "offensive_rebounds", "defensive_rebounds", "steals",
            "assists", "blocks", "fouls", "turnovers"]
    for c in cols:
        pb[c] = pd.to_numeric(pb[c], errors="coerce").fillna(0.0)
    pb["gs"] = gamescore(pb.points, pb.field_goals_made, pb.field_goals_attempted,
                         pb.free_throws_made, pb.free_throws_attempted, pb.offensive_rebounds,
                         pb.defensive_rebounds, pb.steals, pb.assists, pb.blocks, pb.fouls,
                         pb.turnovers)
    pb["pm"] = pd.to_numeric(pb.plus_minus, errors="coerce").fillna(0.0)
    out: dict[tuple[int, int], list[tuple]] = defaultdict(list)
    for gid, tid, aid, mins, gs, pmv in zip(pb.game_id.values, pb.team_id.values,
                                            pb.athlete_id.values, pb.minutes.values,
                                            pb.gs.values, pb.pm.values):
        out[(int(gid), int(tid))].append((int(aid), float(mins), float(gs), float(pmv)))
    return out


def build_features(games: pd.DataFrame, player_box: pd.DataFrame | None = None,
                   upcoming: pd.DataFrame | None = None,
                   cfg: FeatureConfig | None = None,
                   expected_sits: dict | None = None,
                   walk_file: Path | None = None) -> pd.DataFrame:
    """games: output of data.load_games (completed games).
    upcoming: optional data.load_upcoming() rows; they get features from the
    state after the last completed game (no result columns).
    expected_sits: {(game_id, team_id): set of athlete ids} from tonight's
    injury report (availability.py). For those upcoming team-games the *_tip
    features use the expected lineup (recent roster minus who sits) instead
    of falling back to the previous game's lineup.
    walk_file: keep the state of the walk there and continue from it next
    time instead of starting in 2007. Same result; ignored if any earlier
    game, box score, setting or this code has changed.
    Returns one row per game with features and (for completed games) results."""
    cfg = cfg or FeatureConfig()
    elo = Elo(k=cfg.elo_k, home_adv=cfg.elo_home_adv, revert=cfg.elo_revert)
    rr = DecayedRidge(tau=cfg.rr_tau, season_carry=cfg.rr_season_carry, l2=cfg.rr_l2)
    pm = _PlayerModel(cfg)
    teams: dict[int, _Team] = defaultdict(_Team)

    g = games.copy()
    g["is_upcoming"] = False
    if upcoming is not None and len(upcoming):
        u = upcoming[["game_id", "season", "season_type", "home_id", "away_id",
                      "tip_utc", "date", "neutral_site"]].copy()
        u["is_upcoming"] = True
        u = u[~u.game_id.isin(g.game_id)]
        g = pd.concat([g, u], ignore_index=True)
    g["day"] = g.date.map(lambda d: (d - EPOCH).days)
    g = g.sort_values(["day", "tip_utc", "game_id"]).reset_index(drop=True)

    feats = []
    past_feats = None
    save_day = None
    todo = g
    pb = player_box
    if walk_file is not None and len(g) and not g.is_upcoming.all():
        # Never past a game without a result: its features depend on tonight's news.
        stop = min(g.day[~g.is_upcoming].max(), g.day[g.is_upcoming].min() if g.is_upcoming.any() else np.inf)
        stop = int(g.day[g.day >= stop - RESUME_DAYS].min())
        saved = _load_walk(walk_file, g, player_box, stop, cfg)
        if saved:
            elo, rr, pm, teams = pickle.loads(saved["state"])
            past_feats = saved["feats"]
            todo = g[g.day >= saved["day"]]
            if pb is not None:
                pb = pb[pb.game_id.isin(todo.game_id)]
        if not saved or saved["day"] < stop:
            save_day = stop
    lineups = _player_rows(pb) if pb is not None else {}
    has_players = player_box is not None and len(player_box) > 0

    for day, block in todo.groupby("day", sort=True):
        if day == save_day:
            done = pd.DataFrame(feats)
            if past_feats is not None:
                done = pd.concat([past_feats, done], ignore_index=True) if len(done) else past_feats
            _save_walk(walk_file, {"day": int(day), "sig": _past_sig(g, player_box, int(day), cfg),
                                   "state": pickle.dumps((elo, rr, pm, teams)), "feats": done})
        season = int(block.season.iloc[0])
        if elo.season != season:
            elo.start_season(season)
        rr.fit(day, season)
        for r in block.itertuples(index=False):
            h, a, neutral = int(r.home_id), int(r.away_id), bool(r.neutral_site)
            th, ta = teams[h], teams[a]
            for t in (th, ta):
                if t.season != season:
                    t.season, t.season_games = season, 0
            elo_diff, elo_p = elo.pregame(h, a, neutral)
            rp = rr.pregame(h, a, neutral)
            f = {
                "game_id": int(r.game_id), "elo_diff": elo_diff, "elo_p": elo_p,
                "rr_net_home": rp["net_home"], "rr_net_away": rp["net_away"],
                "rr_net_diff": rp["net_home"] - rp["net_away"],
                "rr_pred_margin": rp["pred_margin"], "rr_pred_total": rp["pred_total"],
                "rr_pred_pace": rp["pred_pace"], "rr_hca_pts": rp["hca_pts"],
                "rr_info_home": rp["info_home"], "rr_info_away": rp["info_away"],
                "games_home": th.season_games, "games_away": ta.season_games,
            }
            for side, t in (("home", th), ("away", ta)):
                rest = (day - t.last_day) if t.last_day is not None else 10
                f[f"rest_{side}"] = min(rest, 10)
                f[f"b2b_{side}"] = int(rest == 1)
                f[f"g7_{side}"] = sum(1 for d in t.days_played[-6:] if day - d <= 7)
            f["rest_diff"] = min(f["rest_home"], 4) - min(f["rest_away"], 4)
            f["b2b_diff"] = f["b2b_home"] - f["b2b_away"]

            if has_players:
                for side, tid, t in (("home", h, th), ("away", a, ta)):
                    rot = pm.rotation(tid, t.game_index)
                    full = pm.strength(rot)
                    lag = pm.strength([p for p in rot if p in t.last_lineup]) if t.last_lineup else full
                    played = lineups.get((int(r.game_id), tid))
                    sits = (expected_sits or {}).get((int(r.game_id), tid))
                    if played:
                        tip = pm.strength([x[0] for x in played])
                    elif sits is not None:
                        recent = [p for p in pm.roster[tid]
                                  if t.game_index - pm.players[p].last_team_game <= 30]
                        tip = pm.strength([p for p in recent if p not in sits])
                    else:
                        tip = lag
                    for j, metric in enumerate(("gs", "pm")):
                        f[f"{metric}_full_{side}"] = full[j]
                        f[f"{metric}_lag_{side}"] = lag[j] - full[j]
                        f[f"{metric}_tip_{side}"] = tip[j] - full[j]
                for metric in ("gs", "pm"):
                    for kind in ("full", "lag", "tip"):
                        f[f"{metric}_{kind}_diff"] = f[f"{metric}_{kind}_home"] - f[f"{metric}_{kind}_away"]
            feats.append(f)

        # ---- update state with this day's results
        for r in block.itertuples(index=False):
            if r.is_upcoming or pd.isna(getattr(r, "home_score", np.nan)):
                continue
            h, a, neutral = int(r.home_id), int(r.away_id), bool(r.neutral_site)
            elo.update(h, a, r.home_score - r.away_score, neutral)
            poss = np.nanmean([r.h_poss, r.a_poss])
            rr.add_game(day, season, h, a, r.home_score, r.away_score, poss, neutral)
            for tid in (h, a):
                t = teams[tid]
                played = lineups.get((int(r.game_id), tid), [])
                t.game_index += 1
                if played:
                    pm.update_game(tid, t.game_index, played)
                    t.last_lineup = {x[0] for x in played}
                t.last_day = day
                t.days_played.append(day)
                t.days_played = t.days_played[-10:]
                t.season_games += 1

    F = pd.DataFrame(feats)
    if past_feats is not None:
        F = pd.concat([past_feats, F], ignore_index=True)
    return g.drop(columns=["day"]).merge(F, on="game_id", how="left")
