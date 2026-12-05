# Should the bot cash out mid-game? (NBA, 2026-27 so far)

**Answer: no, not as a rule.** Selling a winning position at the in-game bid
before the game ends lost money against simply holding, for every exit rule
tested, on both game-winner and player-prop markets. The losses are small per
contract (1 to 3.4 cents) but consistent, and the 95% intervals exclude zero.

## What "cashing out" is on Kalshi
There is no cash-out button with a house price. Cashing out means selling the
contracts at the best bid. Compared with holding, that costs:
1. the taker fee on the sale, 0.07 x p x (1 - p) per contract (holding to
   settlement has no exit fee);
2. whatever the bid is below the true chance of winning.

So a cash-out only helps if the bid is *above* the true chance (the market
overpays us), or if cutting risk is worth more than those costs.

## Data
Kalshi 1-minute candles (best bid and ask at each minute close) for the last
3 hours before settlement of every settled market since Oct 6, 2026:
- game winners (KXNBAGAME): 782 markets, 391 games;
- player props (points, rebounds, assists, threes): 68,195 markets, 329 games, 8.5M minute rows.

Intervals are 95% bootstrap intervals clustered by game. Scripts: `research/cashout/`.

## 1) Is the in-game bid fair? (minutes with spread <= 5c)
Settle rate minus the YES bid, in cents. Positive = selling at the bid gives value away.

| bid | game winners | props |
|---|---|---|
| 0.30-0.50 | +1.6 [-1.4, +4.8] | +0.6 [-0.5, +1.6] |
| 0.70-0.80 | -0.2 [-5.1, +4.4] | +1.2 [0.0, +2.4] |
| 0.80-0.90 | +1.8 [-2.1, +5.5] | +0.9 [-0.2, +1.9] |
| 0.90-0.95 | +1.8 [-1.6, +4.6] | **+2.5 [+1.9, +3.1]** |
| 0.95-1.00 | **+1.3 [+0.9, +1.6]** | **+1.2 [+1.1, +1.2]** |

The bid is never meaningfully *above* the outcome rate. Near-certain winners
(90c+) are slightly underpriced, so locking in at 90-99c is exactly where
selling gives the most away. The usual reason to cash out ("it's going well")
is the worst time to do it.

## 2) Exit rules vs holding
Entry: buy at the ask near tip-off (15-85c, spread <= 4c; props on both YES and
NO sides). Exit: sell at the bid one minute after the rule triggers, minus the
taker fee. Cents per contract vs holding the same contract to settlement.

| rule | game winners (707 entries) | props (22,255 entries) |
|---|---|---|
| take profit at +10c | -2.2 [-3.8, -0.5] | -3.4 [-3.8, -3.0] |
| take profit at +20c | -2.4 [-4.2, -0.7] | -2.5 [-2.9, -2.2] |
| take profit at +30c | -2.4 [-4.0, -0.7] | -2.0 [-2.3, -1.7] |
| take profit at +50% | -2.6 [-4.6, -0.8] | -2.5 [-2.9, -2.1] |
| take profit at +100% (double) | -2.2 [-3.6, -0.9] | -1.8 [-2.0, -1.5] |
| lock in when bid >= 90c | -1.9 [-2.9, -0.7] | -2.1 [-2.4, -1.9] |
| lock in when bid >= 95c | -1.1 [-1.7, -0.4] | -1.5 [-1.7, -1.4] |
| stop loss at -10c | -2.1 [-3.7, -0.5] | -6.6 [-7.1, -6.2] |
| stop loss at -20c | +0.5 [-1.4, +2.2] | -6.1 [-6.7, -5.6] |

Per contract actually sold, the cost is 2-6 cents. Selling at the same-minute
bid (no lag) gives the same picture for game winners.

## 3) Does the lower risk pay for itself? (Kelly view)
Cashing out does cut swings (take-profit at +10c roughly halves the standard
deviation per contract). Measured as bankroll growth per bet:
- at 1% or 5% of bankroll per bet (the paper trader caps at 5%), every
  cash-out rule grows the bankroll *slower* than holding;
- only at 15% of bankroll in a single bet did one rule (+10c take profit on
  game winners) beat holding, and at that size the answer is to bet smaller,
  not to cash out.

## 4) "Sell when the bid is above our model's price"
Not run directly: the in-game prop model lost to Kalshi's live price in every
quarter and stat (`docs/nba_ingame_props_report.md`). When the two disagree,
Kalshi is usually the one that's right, so this rule would mostly sell on
model error. Section 1 also shows the bid is not overpriced in any band.

## When a mid-game sale *does* make sense
- **Fixing a mistake**: the reason for the bet is gone (wrong injury info, a
  player ruled out after entry). Then our fair value is below the bid and
  selling is right. This is a per-bet decision, not a profit-target rule.
- **Real overexposure**: one game ends up a large share of bankroll. Better
  handled by the existing 5%/bet and 15%/game caps at entry.
- **Selling as a maker** (resting an offer at the ask) avoids the taker fee
  and spread, but the in-game maker test showed strong adverse selection
  (fills come from better-informed traders), so it is not a free fix.

## Limits
- One season so far (Oct 6 - Dec 4, 2026); 1-minute bars, not ticks.
- Entries are generic (at the ask near tip), not the bot's model picks. The
  cash-out cost comes from fees and pricing at exit, which doesn't depend on
  why we entered, unless our entries carry an edge, which would make selling
  early even more costly (it gives the remaining edge away).
- 1-minute bid levels may be slightly optimistic for large orders (we didn't
  model book depth); that bias favors cashing out, and it still lost.
