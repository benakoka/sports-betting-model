"""`sbm model ...` subcommands."""

from __future__ import annotations

import json
import time
from pathlib import Path

from .. import store
from ..report import report_markdown
from . import pipeline


def run_model_command(args, settings) -> int:
    if args.model_cmd == "backtest":
        ds = pipeline.build_dataset(with_kalshi=not args.no_kalshi)
        result = pipeline.backtest(ds)
        out = Path(args.out)
        out.mkdir(parents=True, exist_ok=True)
        (out / "nba_backtest.json").write_text(json.dumps(result, indent=2, default=float))
        md = report_markdown(result)
        (out / "nba_backtest.md").write_text(md)
        print(md)
        con = store.connect(settings.db_path)
        store.write_run(con, "nba", pipeline.MODEL_NAME, pipeline.MODEL_VERSION, "backtest",
                        {k: result[k] for k in ("pooled_dev", "pooled_holdout", "blend")})
        con.close()
        return 0

    started_ms = int(time.time() * 1000)  # predictions see the news as of this moment
    if args.model_cmd == "predict":
        ds = pipeline.build_dataset(seasons=None, with_kalshi=True, kalshi_prices=False,
                                    db_path=settings.db_path)
        stale = pipeline.missing_recent_results(ds)
        if stale:
            print(f"WARNING: {stale} finished games have no box score yet (the hoopR mirror lags "
                  "ESPN by about a day); ratings don't include them.")
        preds = pipeline.predict_upcoming(ds, days_ahead=args.days)
        if preds.empty:
            print("no upcoming games in the window")
            return 0
        preds["home"] = preds.home_id.map(_abbr(ds))
        preds["away"] = preds.away_id.map(_abbr(ds))
        for r in preds.itertuples():
            print(f"{r.tip_utc:%Y-%m-%d %H:%MZ}  {r.away:>4} @ {r.home:<4}  P(home) {r.p_home:.3f}  "
                  f"margin {r.pred_margin:+.1f}  lineups: {r.lineup_source:<13} "
                  f"{getattr(r, 'kalshi_event', '') or ''}")
        if not args.no_store:
            con = store.connect(settings.db_path)
            n = store.write_predictions(con, "nba", pipeline.MODEL_NAME, pipeline.MODEL_VERSION, preds,
                                        created_ms=started_ms)
            con.close()
            print(f"stored {n} predictions in {settings.db_path}")
        return 0
    if args.model_cmd == "scorecard":
        import sqlite3

        from .. import scorecard as SC

        con = sqlite3.connect(str(settings.db_path), timeout=60)
        try:
            rows = SC.run(con, days=args.days)
            for r in rows:
                print(f"{r['day']}  {r['kind']:<14} n={r['n']:<4} log loss model {r['ll_model']:.4f}  "
                      f"Kalshi {r['ll_market']:.4f}  50/50 blend {r['ll_blend']:.4f}")
            print("rolling 30 days:")
            for r in SC.rolling(con):
                verdict = "model beats Kalshi" if r["ll_model"] < r["ll_market"] else "Kalshi beats model"
                print(f"  {r['kind']:<14} n={r['n']:<5} model {r['ll_model']:.4f}  Kalshi {r['ll_market']:.4f}  "
                      f"blend {r['ll_blend']:.4f}  ({verdict})")
            inputs = SC.rolling_inputs(con)
            if inputs:
                print("prop model inputs, last 30 days (gain > 0 = the input made predictions better):")
                for r in inputs:
                    print(f"  {r['grp']:<9} n={r['n']:<5} with {r['ll_with']:.4f}  without {r['ll_without']:.4f}  "
                          f"gain {r['gain'] * 1e4:+.1f}e-4  helped on {r['days_helped']}/{r['days']} days")
            from ...paper.sizing import SizingRules

            rules = SizingRules()
            for fam, weight in (("prop", rules.shrink), ("game", rules.shrink_game)):
                k = SC.kept_share(con, fam)
                if not k["n"]:
                    continue
                print(f"{fam} gaps, last 30 days: {k['kept']:.0%} of the model's claimed edge was real "
                      f"(n={k['n']}; the paper trader trusts the model {weight:.0%})")
                for b in k["buckets"]:
                    kept = "–" if b["kept"] is None else f"{b['kept']:.0%}"
                    print(f"  gap {b['bucket']:>5}c  n={b['n']:<5} claimed {b['claimed_c']:5.1f}c  "
                          f"real {b['realized_c']:5.1f}c  kept {kept}")
        finally:
            con.close()
        return 0
    if args.model_cmd == "props-backtest":
        from . import prop_backtest as PB

        stats = [x.strip() for x in args.stats.split(",") if x.strip()]
        res = PB.full_run(stats, oracle=not args.no_oracle, rps=args.rps)
        out = Path(args.out)
        out.mkdir(parents=True, exist_ok=True)
        md = PB.report_markdown(res)
        (out / "nba_props_backtest.md").write_text(md)
        print(md)
        return 0

    if args.model_cmd == "injury-backtest":
        import pandas as pd

        from . import injury_backtest as IB

        stats = [x.strip() for x in args.stats.split(",") if x.strip()]
        res = IB.run(stats, pd.read_parquet(args.history), minutes_before=args.minutes_before, rps=args.rps)
        out = Path(args.out)
        out.mkdir(parents=True, exist_ok=True)
        md = IB.report_markdown(res)
        (out / f"nba_injury_backtest_t{int(args.minutes_before)}.md").write_text(md)
        res["rows"].to_parquet(out / f"nba_injury_backtest_t{int(args.minutes_before)}_rows.parquet")
        print(md)
        return 0

    if args.model_cmd == "props-predict":
        from . import prop_pipeline as PP
        from .props import MODEL_NAME as PROP_MODEL, MODEL_VERSION as PROP_VERSION

        stats = [x.strip() for x in args.stats.split(",") if x.strip()]
        preds = PP.predict_open_props(stats, days_ahead=args.days, db_path=settings.db_path)
        if preds.empty:
            print("no open prop markets for upcoming games")
            return 0
        for r in preds.sort_values(["tip_utc", "ticker"]).itertuples():
            print(f"{r.tip_utc:%Y-%m-%d %H:%MZ}  {r.player_name:<24} {r.stat:<8} {int(r.threshold):>3}+  "
                  f"proj {r.mu:5.1f} in {r.min_pred:4.1f} min  P(yes) {r.p_yes:.3f}  {r.ticker}"
                  + (f"  [out: {r.teammates_out}]" if r.teammates_out else ""))
        if not args.no_store:
            con = store.connect(settings.db_path)
            n = store.write_prop_predictions(con, "nba", PROP_MODEL, PROP_VERSION, preds,
                                             created_ms=started_ms)
            con.close()
            print(f"stored {n} prop predictions in {settings.db_path}")
        return 0
    return 1


def _abbr(ds) -> dict:
    from .data import KALSHI_CODE_TO_ESPN_ID
    return {v: k for k, v in KALSHI_CODE_TO_ESPN_ID.items()}
