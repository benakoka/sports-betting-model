"""`sbm model ...` subcommands."""

from __future__ import annotations

import json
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

    if args.model_cmd == "predict":
        ds = pipeline.build_dataset(seasons=None, with_kalshi=True)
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
                  f"margin {r.pred_margin:+.1f}  {getattr(r, 'kalshi_event', '') or ''}")
        if not args.no_store:
            con = store.connect(settings.db_path)
            n = store.write_predictions(con, "nba", pipeline.MODEL_NAME, pipeline.MODEL_VERSION, preds)
            con.close()
            print(f"stored {n} predictions in {settings.db_path}")
        return 0
    return 1


def _abbr(ds) -> dict:
    from .data import KALSHI_CODE_TO_ESPN_ID
    return {v: k for k, v in KALSHI_CODE_TO_ESPN_ID.items()}
