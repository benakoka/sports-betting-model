# Which new inputs help the NBA prop model? (Dec 5, 2026)

Ben asked for more inputs in the prop model, each checked on history before it
touches a bet, keeping only the ones that actually help, weighting this season most.

## Method

- Eight new input groups (code: `src/sbm/modeling/nba/props_extra.py`), all built
  only from games finished before the one predicted, small samples shrunk:
  rotation/coach minutes, fouls, teammate with/without ("wowy"), shot/rebound/assist
  measures ("shots"), referee crews, opponent defense, travel/back-to-backs, game lines.
- The live prop model (injury-aware, matchup features) is the base. Walk-forward,
  refit every month on all earlier games, scored on:
  - 2026-27 to Dec 4: 88k settled Kalshi prop markets (weight 0.5)
  - 2025-26: 88k settled Kalshi prop markets (weight 0.3)
  - 2024-25: 538k Kalshi-style ladder rungs on rotation players (no Kalshi props then, weight 0.2)
- Two tests per input: add it alone to the base, and remove it from "everything".
  Intervals are 95% bootstraps over games. Lineups are known (as live, where props
  wait for nba.com starting fives).
- Noise floor: refitting the same base with a different random seed moves log loss
  by up to 3e-4 on this season, so effects smaller than that are not real evidence.

## Results (Δ log loss × 10⁴, negative = helps)

| input | season | added to base (Δ log loss) | removed from all (Δ log loss) |
|---|---|---|---|
| rotation | 2025 | -0.5 [-2.0, +1.2] | -0.6 [-2.0, +0.9] |
| rotation | 2026 | -0.3 [-4.3, +3.4] | -3.0 [-6.6, +1.0] |
| rotation | 2027 | +0.5 [-3.8, +5.3] | +4.0 [-0.9, +8.8] |
| fouls | 2025 | -0.3 [-2.0, +1.2] | -0.2 [-1.7, +1.2] |
| fouls | 2026 | +3.1 [-0.5, +6.5] | -3.7 [-7.4, -0.4] |
| fouls | 2027 | +1.1 [-3.2, +5.8] | +1.9 [-2.4, +6.3] |
| wowy | 2025 | -3.0 [-4.7, -1.2] | -2.9 [-4.7, -1.2] |
| wowy | 2026 | -0.5 [-5.0, +4.0] | -4.8 [-9.3, -0.5] |
| wowy | 2027 | +2.0 [-2.9, +7.3] | +2.5 [-2.6, +7.4] |
| shots | 2025 | -1.3 [-2.7, +0.2] | -2.0 [-3.4, -0.3] |
| shots | 2026 | +0.8 [-4.2, +5.6] | -1.8 [-5.8, +2.8] |
| shots | 2027 | -6.3 [-12.6, +0.0] | -6.6 [-11.9, -0.9] |
| refs | 2025 | -0.6 [-1.9, +0.6] | +0.6 [-0.7, +2.1] |
| refs | 2026 | +3.1 [+0.1, +6.0] | -1.1 [-4.7, +2.4] |
| refs | 2027 | +2.4 [-0.9, +5.6] | +2.0 [-1.2, +5.9] |
| defense | 2025 | -0.1 [-0.9, +0.6] | +0.2 [-0.6, +1.1] |
| defense | 2026 | -0.5 [-2.6, +1.7] | -1.6 [-3.7, +0.6] |
| defense | 2027 | +1.0 [-1.2, +3.2] | +0.0 [-2.4, +2.2] |
| travel | 2025 | -0.2 [-1.4, +1.1] | -0.1 [-1.2, +1.2] |
| travel | 2026 | +1.1 [-1.6, +4.1] | +1.0 [-2.0, +4.1] |
| travel | 2027 | +2.1 [-1.0, +5.4] | +3.0 [-0.8, +6.7] |
| lines | 2025 | -0.3 [-1.9, +1.3] | -1.0 [-2.7, +0.9] |
| lines | 2026 | -2.1 [-6.4, +2.0] | -6.2 [-10.5, -1.9] |
| lines | 2027 | +2.7 [-1.6, +7.4] | +5.3 [+0.2, +10.2] |

weighted (2026-27 x0.5, 2025-26 x0.3, 2024-25 x0.2):

Log loss by season (lower is better):

| model | 2024-25 | 2025-26 | 2026-27 |
|---|---|---|---|
| base (live today) | 0.37137 | 0.48392 | 0.49579 |
| base, other seed | 0.37131 | 0.48411 | 0.49611 |
| + shots | 0.37124 | 0.48400 | 0.49516 |
| **+ shots + wowy (new live)** | **0.37096** | **0.48381** | **0.49496** |
| everything | 0.37075 | 0.48299 | 0.49572 |

- **Kept: shots + wowy.** Better than base in all three seasons (-4.1, -1.0, -8.3;
  this season's interval -15.9 to -1.4), and better than shots alone in all three.
  Biggest gain on threes (0.4631 → 0.4598) and assists; rebounds slightly worse.
- **Cut:** rotation, fouls, refs, defense, travel, lines. Alone each is neutral to
  slightly harmful this season and within the seed noise; "everything" helps the
  two older seasons but not this one, and blended with Kalshi it is slightly worse
  than base. Refs also has no reliable pre-game live source here.
- **Against Kalshi** (this season, 30% model / 70% Kalshi as the paper trader
  blends, T-60): base blend beats Kalshi alone by 26e-4; shots+wowy improves the
  blend by a further 0.8e-4 (interval spans zero). The gain is real on accuracy
  but small in betting terms.

## Not done / needs something else

- Sportsbook prop lines: needs a paid feed (The Odds API, $30/month tier has
  historical props). Not bought.
- True tracking stats (potential assists, rebound chances) and specific defender
  matchups need nba.com data, reachable only from the server; the "shots" group
  uses box-score proxies for the same ideas.
- Minutes-restriction news: no history to test it on.

## Live

`LIVE_EXTRA = ("shots", "wowy")` in `prop_pipeline.py`, prop model version 0.2.0.
Every prediction also stores what the model would say without each kept input
(`prop_predictions.p_without`), and the daily scorecard writes
`model_input_scorecard` (`sbm model scorecard` prints 30-day gain per input) so a
input that starts hurting shows up and can be cut.

Reproduce: `research/prop_inputs/` (build.py → run.py per config → analyze.py).
