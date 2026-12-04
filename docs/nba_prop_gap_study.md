# Big model-vs-Kalshi gaps on NBA props: are they a reason not to bet? (2026-12-04)

The paper trader blends the prop model 50/50 with Kalshi's mid, needs 3c edge
after fees, and skips any market where |model - mid| > 20c (`max_edge`), on
the theory that a gap that big means news the model hasn't seen. Ben asked
whether that's a valid reason, and whether so many big gaps mean the model is
inaccurate. This is the answer. Ben approved the recommended rule changes, and they ship in PR 21 (section 4).

## Short answer

* A hard cap is **not** justified by the backtest. When the model is fed the
  correct inputs, bigger gaps are not worse bets: a roughly constant share of
  the gap is real at every size. The tool for ordinary model error is shrinking
  toward the market, which the trader already does.
* A cap **is** a crude guard against a different kind of error: broken
  inputs. That's what tonight's big gaps mostly are. Live, they are more than
  twice as common as in the backtest and almost all point the same way. They
  trace to tonight's injury/lineup inputs, which cut starters' minutes (healthy scratches were counted as returning
  players; fixed in PR 20).
* As a guard, the per-market cap leaks. It blocks a player's 20+ rung and
  then bets his 15+ rung, which rests on the same wrong projection. 6 of the 7
  paper bets on Dec 4 were like that.

## 1. Theory (literature)

* **Optimizer's curse / winner's curse** (Smith & Winkler 2006, *Management
  Science*): when you act on the largest estimated edges, they're biased
  upward even if each estimate is unbiased. The Bayesian fix is the posterior
  mean `market + a * (model - market)`, with `a = 1/(1 + model error var / prior var)`.
  The correction grows *linearly* with the gap. So with Gaussian-like model
  error, a big gap is still a big (shrunk) edge, and a cap throws value away.
* A cap is the right shape only when errors are **heavy-tailed**, i.e. a
  mixture of ordinary noise plus occasional gross errors (missing news, a
  roster bug). Then the posterior edge rises with the gap and falls back
  toward zero for extreme gaps ("redescending" shrinkage under a heavy-tailed
  prior). Whether that's our situation is an empirical question (section 2).
* **Kelly under parameter uncertainty** (Baker & McHale 2013, *Decision
  Analysis*): plugging an estimated p into Kelly over-bets. Shrinking the
  stake improves out-of-sample growth. Quarter Kelly plus the 0.5 blend
  already does this. The blend weight should come from data.
* Practitioners (e.g. tabacof, "How I lost 1000€ betting on CS:GO") make the
  same point: an overconfident model bets most exactly where it is most wrong.
  Market prices are the anchor, and a model earns weight only through a
  measured track record.

## 2. Backtest: 2026-27 season to date, 311 games, ~76k markets at T-60

Two model versions, refit monthly, walk-forward:
* `p_live` is the live injury-aware model (oracle lineup features + pvd/opp_miss/tm_miss/h2h).
  It is fed *who actually played*, so it's an optimistic upper bound for live.
* `p_pre` gets no tonight info; its lineup is the last game's. This is the pessimistic bound.

"Kept" = realized edge / claimed gap, on the model's side, vs Kalshi mid.
95% CIs are bootstrapped over games.

| gap | share | p_live claimed | p_live realized (CI) | kept | p_pre kept |
|---|---|---|---|---|---|
| 0-3c | 43% | 1.4c | 0.9c (0.5-1.2) | 0.61 | 0.36 |
| 3-6c | 26% | 4.4c | 2.2c (1.6-2.9) | 0.51 | 0.22 |
| 6-10c | 17% | 7.7c | 3.2c (2.3-4.1) | 0.41 | 0.15 |
| 10-15c | 8.4% | 12.1c | 5.2c (3.5-6.9) | 0.43 | 0.13 |
| 15-20c | 3.0% | 17.1c | 8.4c (6.1-10.7) | 0.49 | 0.17 |
| 20-30c | 1.7% | 23.6c | 10.3c (6.1-14.4) | 0.44 | 0.17 |
| 30c+ | 0.3% | 35.9c | 23.3c (14-32) | 0.65 | 0.36 |

* **No redescending.** Realized edge rises with the gap and keeps a
  roughly constant share, ~45% with lineups and ~15% without. That matches a
  linear blend at weight ~0.45 (with lineups) or ~0.15 (without). It does not
  match a cap.
* Decomposition of big (15c+) `p_live` gaps: when the gap comes from lineup
  information alone (no-lineup model within 10c of market), 72% of it is real
  (13.4c of 18.6c). When the no-lineup model is also far off, 40% is real
  (8.6c of 21.2c). Tonight's information is where the value is.
* Paper-trader rules simulated (taker, 3c min edge after fee, one bet per
  player-stat, T-60, ROI per $):

| model | blend | cap | bets | ROI (95% CI) |
|---|---|---|---|---|
| p_live | 0.5 | none | 3886 | +9.2% (+4.1, +14.2) |
| p_live | 0.5 | 20c | 3706 | +9.6% (+4.6, +15.2) |
| p_live | 0.5 | 15c | 2982 | +5.3% (-1.0, +11.5) |
| p_live | 0.5 | 20c whole ladder | 3118 | +9.0% (+3.7, +14.7) |
| p_live | 0.3 | none | 973 | +12.9% (+0.6, +24.5) |
| p_pre | 0.5 | 20c | 3390 | -5.4% (-11.2, -0.5) |
| p_pre | 0.3 | none | 846 | -4.0% (-15.9, +7.8) |

  The cap barely matters to ROI. What matters is whether tonight's lineup
  inputs are right. With them right, the model has an edge (upper bound).
  Without them, it loses ~5%. Real live sits somewhere in between, and we
  don't know where yet.

## 3. Live: Dec 4 slate (PHI@ATL, SAS@DAL), 484 markets

Exported read-only from sbm-1 (`research/gap_study/gap_export.py`, summarized by `live_gap.py`).

| | 10c+ | 15c+ | 20c+ |
|---|---|---|---|
| backtest p_live | 13.4% | 5.0% | 2.0% |
| live Dec 4 | 29% | 11% | 4.8% |

* The big gaps are one-sided (model below market) and clustered on PHI and
  ATL players: Barlow, Maxey, Jalen Johnson, Embiid, Alexander-Walker, Daniels.
* The same model run in the cloud *without* the injury/lineup inputs
  agrees with Kalshi. Examples (live vs no-report): Maxey 20.6 pts / 31.7 min
  vs 25.9 / 36.1; Jalen Johnson 19.1 / 30.9 vs 22.0 / 35.4; Barlow 5.3 / 15.2
  vs 9.8 / 25.7; Embiid reb 7.9 vs 9.5.
* Root cause (confirmed on the server by the audit thread, fixed in PR 20):
  `upcoming_player_rows` treated every player who sat the team's last game and
  wasn't on tonight's injury report as "back" (healthy scratches such as
  Rupert, Love, Landale, Finney-Smith). That inflated `team_back_in` to 30-39
  minutes and cut the starters' minutes by 4-5. After the fix: Maxey 35.5 min
  / 25.1 pts, Jalen Johnson 34.9 / 22.9, in line with Kalshi. (My
  sensitivity test (`sens.py`) first pointed at the starter flag, because
  `starter=False` gave similar numbers. That guess was wrong: `a.starters` did
  contain the stars, and the test varied `team_back_in` only up to 60 min of
  one-off values, not the live feature combination.)
* Champagnie (SAS, +21-23c) is a different bug: Wembanyama is missing from the
  last SAS box score the roster comes from, so the model prices Champagnie's
  Wemby-out role (audit thread's absence fix).
* 67% of big-gap markets are on ladders with 2+ big rungs. A big gap is
  usually a wrong *player projection*, not a mispriced rung.

## 4. Recommendations

Model and data fixes (root causes):
1. Healthy scratches counted as returning players (above). This was the biggest single source of tonight's gaps. Fixed in PR 20.
2. Players who sat are missing from box scores, so training and live rosters
   never see teammate absences properly. PR 20 adds synthetic DNP rows.
3. hoopR lags ~3 days. PR 20 fills recent finished games from ESPN.

Trading rules (Ben approved 2026-12-04; applied in PR 21):
1. Replace the per-market cap with a **per-player-stat projection check**.
   Compare the model's projected mean with the mean implied by Kalshi's
   ladder. If they differ by more than ~1.5 SD of the stat, skip the whole
   ladder and log it as "projection disagrees with market, check inputs".
2. **Pipeline health alarm**: if a game's or team's share of 15c+ gaps is
   well above the backtest norm (~5%), stop betting that team's props and alert.
3. **Blend weight 0.3 instead of 0.5** until live data says otherwise. 0.5
   (~0.45 kept) is only right with perfect lineup inputs, and without them it's ~0.15.
4. **Score it nightly**: bucket each settled market by gap and record kept
   share and ROI. Then set the blend weight from the live track record with a
   prior centred on 0.3 (Baker & McHale). This is the "learns every day" piece.

## Reproduce

`python research/gap_study/build.py 2027` (≈15 min: 84k markets, candles
cached), then `analyze.py rows_2027.pkl p_live t60`, `sim.py`, `diag.py`.
`sens.py` runs tonight's no-report projections and the starter test.
