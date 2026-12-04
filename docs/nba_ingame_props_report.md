# NBA in-game player props vs Kalshi (2026-27 holdout)

**Result: no in-game edge.** A play-by-play state model (running stat, minutes,
on-court, fouls, score margin, time left plus pre-game rates), trained on
2022-23 to 2025-26 and scored on 311 games of 2026-27, is less accurate than
Kalshi's in-game mid wherever Kalshi shows a real quote.

## Setup
- Player state rebuilt from ESPN play-by-play (hoopR mirror) every 2 minutes of game clock.
  Checked against box scores on 40 games: points 98.6% exact, rebounds 97.5%,
  assists 98.6%, threes 99.9%, minutes MAE 0.44.
- Model: HistGradientBoosting (Poisson) on remaining stat, negative binomial tails.
- Price: Kalshi 1-minute candle closing at least 60 s (or 180 s) after the
  snapshot's last play. Kalshi reaches 90c a median 17 s after a crossing
  basket (75th pct 42 s), so 60 s is "after the market reacts".
- Only markets still undecided (current stat below the line).

## Log loss, tight markets only (spread <= 3c)
| stat | Kalshi | model |
|---|---|---|
| points | 0.4441 | 0.4583 |
| rebounds | 0.4314 | 0.4393 |
| assists | 0.4187 | 0.4266 |
| threes | 0.4636 | 0.4699 |

Kalshi is better in every quarter too. The model only "wins" on the raw
average because of wide-spread markets (> 8c), where the mid is not a price
anyone can trade at.

## Strategies (all lose)
- Taker on model edge (first signal per market, 3% / 8% edge): -7% to -11% ROI.
  Split by quarter and side with game-clustered CIs: every cell negative or not significant.
- Model-free "buy NO when YES is 10-50c": -5% to -11%.
- Model-priced maker quotes inside wide spreads (filled when a trade crosses
  within 5 minutes): -11% to -17%, CIs exclude zero. Strong adverse selection:
  the fills come from people who know more than the model.

## 2025-26 check (last 134 games: Apr 2026 + playoffs)
Only the newest ~15k of 77k historical markets downloaded (Kalshi's history
endpoint kept dropping the connection), so this covers the end of last season.
Spreads were much wider then (median 10-20c).
- Tight markets (spread <= 3c): model 0.4298 vs Kalshi 0.4338, a small model edge in accuracy.
- Taker on model edge, 60 s lag: -1.3% (3% edge) and +0.6% (8% edge), CIs span zero.
  At 180 s lag: -4% to -5%, CIs below zero.
- NO at the bid when YES is 10-50c: -7.2% [-9.3%, -5.0%].
So even last season, when Kalshi was softer, the model's accuracy edge did
not survive the spread and fee. This season the accuracy edge is gone too.

## Not tested
- Latency below 1 minute (we only have 1-minute candles historically). The
  live logger records ticks, so a seconds-level test is possible from now on.

Code: `src/sbm/modeling/nba/ingame.py`, `src/sbm/modeling/nba/ingame_backtest.py`.
