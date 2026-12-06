# Prop model with the real pre-game injury report (Dec 5, 2026)

Earlier injury backtests gave the live prop model perfect hindsight about who sat.
This one feeds it the official NBA injury report as it stood **60 minutes before tip**.
The report history comes from `sbm news injury-history`: 279k rows, Oct 2025 to Dec 4 2026.
The test applies the same rules the live pipeline uses (`availability.team_availability`, `_expected_to_play`).
Coverage: a report was found for 2,832 of 2,836 team-games.
Run: `sbm model injury-backtest`, module `modeling/nba/injury_backtest.py`.

## Model accuracy, 155k settled prop markets (log loss, lower is better)

| version | 2025-26 | 2026-27 |
|---|---|---|
| no injury info (pre-game model) | 0.4845 | 0.5001 |
| **report only, starters = last game's** (live before nba.com lineups) | 0.4878 | 0.5051 |
| actual sits, starters = last game's | 0.4839 | 0.4987 |
| **report + actual starters** (approximates live once nba.com lineups are up) | 0.4847 | 0.4958 |
| hindsight (who actually sat and started) | 0.4806 | 0.4901 |

The paired difference from "no injury info", with 95% CI, 2026-27:
- report only: +0.0050 (+0.0040 to +0.0061), so **worse**.
- report + starters: -0.0043 (-0.0053 to -0.0032), so better.

The report alone gets 1,563 rotation player-games wrong in the "plays" direction: it says they play, but they sat (coach's decisions, late scratches).
It gets 1,920 wrong the other way: it says they sit, but they played. These are players returning after missing the last game whom the report doesn't mention.
The last-game starter guess is wrong for 3,412 of 26,720 players who played.

## Against Kalshi (180-game random sample, 18.8k priced markets, T-60, 30% model blend)

| version | blend minus Kalshi log loss, 2026-27 | taker bets, edge at least 3c, 2026-27 |
|---|---|---|
| no injury info | -0.0004 | 971 bets, ROI +0.2% |
| report only | +0.0010 | 1,077 bets, ROI -1.7% |
| report + actual starters | -0.0012 | 919 bets, ROI +15.7% (CI +1.8% to +30.6%) |
| hindsight | -0.0021 | 864 bets, ROI +12.3% |

Bets within a game are correlated, so the CIs are too narrow. Actual starters are an upper bound for nba.com's expected lineups.

## Change

The paper trader now bets props only after nba.com has posted both teams' starting fives (`EngineConfig.props_need_lineups`, `strategies.lineups_known`).
