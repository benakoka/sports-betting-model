"""`sbm paper ...` subcommands."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path


def _ms(s: str) -> int:
    return int(datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(timezone.utc).timestamp() * 1000)


def add_parser(sub) -> None:
    p = sub.add_parser("paper", help="paper trading with fake money (no real orders)")
    ps = p.add_subparsers(dest="paper_cmd", required=True)
    r = ps.add_parser("run", help="run the paper trader against live data")
    r.add_argument("--cycle", type=float, default=20.0, help="seconds between cycles")
    r.add_argument("--duration", type=float, default=None)
    r.add_argument("--no-refresh", action="store_true", help="don't re-run the prediction models")
    r.add_argument("--start-cash", type=float, default=100.0, help="cash for a new account")
    rp = ps.add_parser("replay", help="replay logged data through the engine (use a DB copy)")
    rp.add_argument("--db", required=True)
    rp.add_argument("--start", required=True, help="ISO time, e.g. 2026-12-04T03:40Z")
    rp.add_argument("--end", required=True)
    rp.add_argument("--step", type=float, default=30.0)
    rp.add_argument("--open-hours", type=float, default=3.0, help="start betting this long before tip")
    ps.add_parser("status", help="account summary")
    rs = ps.add_parser("reset", help="archive the account and start a fresh one on the next cycle")
    rs.add_argument("--cash", type=float, default=100.0)
    pa = ps.add_parser("pause", help="stop placing new bets")
    ps.add_parser("resume", help="start placing bets again")
    _ = pa


def run(args, settings) -> int:
    import time

    from . import replay as R
    from . import schema, service

    control = Path(settings.db_path).parent / "paper_control.json"
    if args.paper_cmd == "run":
        service.run(settings, cycle_s=args.cycle, duration=args.duration, refresh=not args.no_refresh,
                    start_cash=args.start_cash)
    elif args.paper_cmd == "replay":
        from .engine import EngineConfig
        from .strategies import Window

        cfg = EngineConfig(window=Window(open_before_ms=int(args.open_hours * 3600_000)))
        res = R.replay(args.db, _ms(args.start), _ms(args.end), step_s=args.step, cfg=cfg)
        print(json.dumps(res, indent=2, default=str))
    elif args.paper_cmd == "status":
        con = schema.connect(str(settings.db_path))
        print(json.dumps(R.summary(con), indent=2, default=str))
        for row in con.execute("SELECT ts_ms, level, message FROM paper_log ORDER BY id DESC LIMIT 15"):
            print(datetime.fromtimestamp(row[0] / 1000).strftime("%m-%d %H:%M"), row[1], row[2])
    else:
        ts = int(time.time() * 1000)
        if args.paper_cmd == "reset":
            body = {"reset": True, "start_cash": args.cash, "updated_ms": ts}
        else:
            body = {"status": "paused" if args.paper_cmd == "pause" else "running", "updated_ms": ts}
        control.parent.mkdir(parents=True, exist_ok=True)
        control.write_text(json.dumps(body))
        print(f"wrote {control}: {body}")
    return 0
