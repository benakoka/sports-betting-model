"""Team strength ratings that update game by game. Sport-neutral.

Both raters follow the same leak-free contract: `pregame(...)` reads state built
only from games that finished before the game being predicted, then
`update(...)` folds the result in. Feature builders call them in time order and
process all games of a day before updating with any of them.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np


@dataclass
class Elo:
    """Margin-of-victory Elo in the style of FiveThirtyEight's NBA Elo.

    k: update size. home_adv: Elo points for home court. revert: share of the
    gap to the mean removed at each new season (rosters change).
    """

    k: float = 20.0
    home_adv: float = 100.0
    revert: float = 0.25
    mean: float = 1505.0
    ratings: dict[int, float] = field(default_factory=dict)
    season: int | None = None

    def start_season(self, season: int) -> None:
        if self.season is not None and season != self.season:
            for t, r in self.ratings.items():
                self.ratings[t] = r + self.revert * (self.mean - r)
        self.season = season

    def get(self, team: int) -> float:
        return self.ratings.get(team, self.mean)

    def pregame(self, home: int, away: int, neutral: bool = False) -> tuple[float, float]:
        """(elo difference incl. home court, home win probability)."""
        diff = self.get(home) - self.get(away) + (0.0 if neutral else self.home_adv)
        return diff, 1.0 / (1.0 + 10 ** (-diff / 400.0))

    def update(self, home: int, away: int, margin: float, neutral: bool = False) -> None:
        diff, p = self.pregame(home, away, neutral)
        won = 1.0 if margin > 0 else 0.0
        # Winner's Elo lead shrinks the multiplier (autocorrelation fix).
        w_diff = diff if margin > 0 else -diff
        mult = ((abs(margin) + 3) ** 0.8) / (7.5 + 0.006 * w_diff)
        delta = self.k * mult * (won - p)
        self.ratings[home] = self.get(home) + delta
        self.ratings[away] = self.get(away) - delta


@dataclass
class DecayedRidge:
    """Opponent-adjusted team ratings from a time-decayed ridge regression.

    Each past game contributes one observation per team-side:
        y_home = mu + hca + off[home] - def[away]
        y_away = mu - hca + off[away] - def[home]
    where y is points per 100 possessions (def = points kept off the
    scoreboard, so higher is better). Observations are weighted by
    exp(-age_days / tau) and by `season_carry` for each season boundary
    crossed, and coefficients are shrunk toward zero (league average) by
    `l2`. Net rating = off + def. A separate pace term is fit the same way.

    Refit from scratch on each new date; ~30 teams makes that cheap.
    """

    tau: float = 240.0
    season_carry: float = 0.6
    l2: float = 2.0
    window_days: int = 400
    n_teams: int = 31  # team ids are 1..30; index 0 unused
    _rows: list = field(default_factory=list)  # (day, season, home, away, h_pts100, a_pts100, poss)
    _fit: dict | None = None

    def add_game(self, day: int, season: int, home: int, away: int,
                 home_pts: float, away_pts: float, poss: float, neutral: bool = False) -> None:
        if not poss or poss <= 0 or not np.isfinite(poss):
            return
        self._rows.append((day, season, home, away, 100.0 * home_pts / poss,
                           100.0 * away_pts / poss, poss, neutral))
        self._fit = None

    def fit(self, today: int, season: int) -> dict:
        rows = [r for r in self._rows if today - r[0] <= self.window_days and r[0] < today]
        self._rows = [r for r in self._rows if today - r[0] <= self.window_days]
        n = self.n_teams
        if not rows:
            self._fit = {"off": np.zeros(n), "def": np.zeros(n), "pace": np.zeros(n),
                         "mu": 110.0, "hca": 1.5, "mu_pace": 98.0, "n": 0,
                         "team_weight": np.zeros(n)}
            return self._fit
        arr = np.array(rows, dtype=float)
        day, seas, home, away = arr[:, 0], arr[:, 1], arr[:, 2].astype(int), arr[:, 3].astype(int)
        hp, ap, poss, neutral = arr[:, 4], arr[:, 5], arr[:, 6], arr[:, 7]
        w = np.exp(-(today - day) / self.tau) * self.season_carry ** (season - seas)

        # Scoring model: 2 obs per game. Columns: [mu, hca, off(n), def(n)]
        m = len(rows)
        X = np.zeros((2 * m, 2 + 2 * n))
        y = np.concatenate([hp, ap])
        ww = np.concatenate([w, w])
        X[:, 0] = 1.0
        X[:m, 1] = np.where(neutral > 0, 0.0, 1.0)
        X[m:, 1] = np.where(neutral > 0, 0.0, -1.0)
        idx = np.arange(m)
        X[idx, 2 + home] = 1.0
        X[idx, 2 + n + away] = -1.0
        X[m + idx, 2 + away] = 1.0
        X[m + idx, 2 + n + home] = -1.0
        pen = np.full(X.shape[1], self.l2)
        pen[:2] = 1e-6
        A = X.T @ (X * ww[:, None]) + np.diag(pen)
        b = X.T @ (ww * y)
        beta = np.linalg.solve(A, b)

        # Pace model: poss = mu_p + pace[home] + pace[away]
        Xp = np.zeros((m, 1 + n))
        Xp[:, 0] = 1.0
        Xp[idx, 1 + home] += 1.0
        Xp[idx, 1 + away] += 1.0
        penp = np.full(Xp.shape[1], self.l2)
        penp[0] = 1e-6
        bp = np.linalg.solve(Xp.T @ (Xp * w[:, None]) + np.diag(penp), Xp.T @ (w * poss))

        team_w = np.zeros(n)
        np.add.at(team_w, home, w)
        np.add.at(team_w, away, w)
        self._fit = {"mu": beta[0], "hca": beta[1], "off": beta[2:2 + n],
                     "def": beta[2 + n:], "mu_pace": bp[0], "pace": bp[1:], "n": m,
                     "team_weight": team_w}
        return self._fit

    def pregame(self, home: int, away: int, neutral: bool = False) -> dict:
        f = self._fit
        if f is None:
            raise RuntimeError("call fit(today, season) first")
        hca = 0.0 if neutral else f["hca"]
        h100 = f["mu"] + hca + f["off"][home] - f["def"][away]
        a100 = f["mu"] - hca + f["off"][away] - f["def"][home]
        pace = f["mu_pace"] + f["pace"][home] + f["pace"][away]
        return {
            "net_home": f["off"][home] + f["def"][home],
            "net_away": f["off"][away] + f["def"][away],
            "pred_margin": (h100 - a100) * pace / 100.0,
            "pred_total": (h100 + a100) * pace / 100.0,
            "pred_pace": pace,
            "hca_pts": 2 * hca * pace / 100.0,
            "info_home": f["team_weight"][home],
            "info_away": f["team_weight"][away],
        }


def gamescore(pts, fgm, fga, ftm, fta, orb, drb, stl, ast, blk, pf, tov):
    """Hollinger Game Score: a cheap box-score value per player-game."""
    return (pts + 0.4 * fgm - 0.7 * fga - 0.4 * (fta - ftm) + 0.7 * orb + 0.3 * drb
            + stl + 0.7 * ast + 0.7 * blk - 0.4 * pf - tov)


def norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))
