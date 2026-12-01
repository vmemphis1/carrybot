"""Command-line interface.

  carrybot run          live PAPER trading on public market data (simulation only)
  carrybot status       status view from the running bot's latest snapshot
  carrybot report       write the daily HTML/markdown report now
  carrybot reset-kill   clear a fired kill switch after reviewing it
  carrybot doctor       check connectivity to every public endpoint/stream used
  carrybot endpoints    print the public-endpoint allowlist
  carrybot backtest     historical sanity check (60/40 split, same cost model)
  carrybot study        ideas 1 and 2 across symbols: in-sample selection, one out-of-sample run each
  carrybot monitor      read-only funding monitor: alerts when the carry would clearly beat AUD cash
  carrybot portfolio    rules-based ASX ETF portfolio: backtest, paper trading, status (never live orders)
"""

from __future__ import annotations

import argparse
import asyncio
import signal
import sys
import time
from pathlib import Path

from carrybot.config import Config, load_config

DEFAULT_CONFIG = "config.yaml"
STATUS_STALE_FACTOR = 3  # snapshot older than 3 write intervals => bot not running


def _cfg(args: argparse.Namespace) -> Config:
    return load_config(args.config, getattr(args, "profile", None))


LIVE_SYMBOLS = ("BTCUSDT",)  # the live paper bot is built and tested for the brief's BTC carry only


def live_refusals(cfg: Config) -> list[str]:
    """Settings that exist for backtests/studies only and must not reach the live paper bot."""
    out = []
    b = cfg.exchange.binance
    if b.spot_symbol not in LIVE_SYMBOLS or b.perp_symbol not in LIVE_SYMBOLS:
        out.append(f"live paper trading is built for {', '.join(LIVE_SYMBOLS)} only (got {b.spot_symbol}/{b.perp_symbol}); "
                   "other symbols are research-only via `carrybot study`")
    if cfg.programme.idle_capital != "usdt":
        out.append("programme.idle_capital 'aud' is modelled in backtests only (the live bot keeps idle capital in USDT)")
    if cfg.execution.perp_order_type != "taker":
        out.append("execution.perp_order_type 'maker_hedge' is modelled in backtests only (the live simulator crosses the book)")
    return out


def cmd_run(args: argparse.Namespace) -> int:
    from carrybot.engine.factory import build_live_engine, setup_logging

    cfg = _cfg(args)
    refusals = live_refusals(cfg)
    if refusals:
        for r in refusals:
            print(f"refusing to start: {r}", file=sys.stderr)
        return 2
    setup_logging(cfg)
    print("carrybot: PAPER TRADING ONLY. No orders are ever sent. Public market data only.", flush=True)
    engine, http, db = build_live_engine(cfg)

    async def main() -> None:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, engine.stop)
            except NotImplementedError:  # Windows
                pass
        try:
            await engine.run()
        finally:
            await http.aclose()
            db.close()

    asyncio.run(main())
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    from carrybot.reports.status import render_status
    from carrybot.storage.db import Database
    from carrybot.timeutil import fmt_duration, local_ms

    cfg = _cfg(args)
    if not Path(cfg.programme.db_path).exists():
        print(f"No state at {cfg.programme.db_path}. Start the bot with `carrybot run`.")
        return 1
    db = Database(cfg.programme.db_path)
    while True:
        snap = db.get_kv("status")
        if not snap:
            print("No status snapshot yet (the bot writes one every few seconds once data is live).")
        else:
            age_s = (local_ms() - (db.kv_updated_ms("status") or 0)) / 1000
            if age_s > STATUS_STALE_FACTOR * cfg.reports.status_write_interval_s:
                print(f"WARNING: the bot does not appear to be running (last snapshot {fmt_duration(age_s)} ago).")
            print(render_status(snap, cfg))
        if not args.watch:
            return 0
        time.sleep(args.watch)
        print("\033[2J\033[H", end="")


def cmd_report(args: argparse.Namespace) -> int:
    from carrybot.reports.daily import write_daily_report
    from carrybot.storage.db import Database
    from carrybot.timeutil import local_ms

    cfg = _cfg(args)
    db = Database(cfg.programme.db_path)
    path = write_daily_report(db, cfg, now_ms=local_ms(), out_dir=args.out)
    print(f"wrote {path} (and {path.with_suffix('.md').name})")
    return 0


def cmd_reset_kill(args: argparse.Namespace) -> int:
    from carrybot.sim.risk import RiskState, reset_kill
    from carrybot.storage.db import Database
    from carrybot.timeutil import local_ms

    cfg = _cfg(args)
    db = Database(cfg.programme.db_path)
    state = RiskState.from_dict(db.get_kv("risk_state"))
    if not state.halted:
        print("Kill switch is not active; nothing to reset.")
        return 0
    print(f"Kill switch fired: {state.halt_reason}")
    if state.flatten_pending:
        print("The position has not been flattened yet (waiting for fresh data). Resetting anyway would leave it open.")
        if not args.force:
            print("Re-run with --force if you really want that.")
            return 2
    reset_kill(state)
    with db.tx():
        db.set_kv("risk_state", state.to_dict())
        db.add_event({"ts_ms": local_ms(), "kind": "kill_reset", "level": "WARNING", "message": f"kill switch reset: {args.reason}", "data": {}})
    print("Kill switch reset (logged). Restart `carrybot run` if it is not running; it picks up the new state on start.")
    return 0


def cmd_endpoints(args: argparse.Namespace) -> int:
    from carrybot.net.guard import PUBLIC_STREAM, REST_ALLOWLIST, WS_ALLOWED

    print("REST (GET only, public market data):")
    for r in REST_ALLOWLIST:
        print(f"  https://{r.host}{r.path}{'*' if r.prefix else ''}   params: {sorted(r.params) or '-'}")
    print("WebSocket hosts and paths:")
    for host, prefixes in WS_ALLOWED.items():
        print(f"  wss://{host}  {', '.join(prefixes)}")
    print(f"Stream names must match: {PUBLIC_STREAM.pattern}")
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    from carrybot.doctor import run_doctor

    return asyncio.run(run_doctor(_cfg(args)))


def cmd_backtest(args: argparse.Namespace) -> int:
    from carrybot.backtest.runner import run_backtest_cli

    return run_backtest_cli(_cfg(args), args)


def cmd_portfolio(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    if args.pcmd == "backtest":
        from carrybot.portfolio.backtest import run_portfolio_backtest_cli

        return run_portfolio_backtest_cli(cfg, args)
    from carrybot.portfolio import paper

    return paper.run_paper_cli(cfg, args) if args.pcmd == "paper" else paper.run_status_cli(cfg, args)


def cmd_monitor(args: argparse.Namespace) -> int:
    from carrybot.monitor import run_monitor_cli

    return run_monitor_cli(load_config(args.config), args)


def cmd_study(args: argparse.Namespace) -> int:
    from carrybot.backtest.study import run_study_cli

    return run_study_cli(load_config(args.config), args)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="carrybot", description="Paper-trading delta-neutral BTC funding carry (simulation only).")
    p.add_argument("--config", default=DEFAULT_CONFIG, help="path to config.yaml (default: ./config.yaml)")
    p.add_argument("--profile", default=None, help="apply a per-symbol profile from config.yaml `profiles` (e.g. ETH) to backtest/report commands")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run", help="live paper trading on public market data").set_defaults(func=cmd_run)
    s = sub.add_parser("status", help="show the status view")
    s.add_argument("--watch", type=float, default=0, help="refresh every N seconds")
    s.set_defaults(func=cmd_status)
    r = sub.add_parser("report", help="write the daily report now")
    r.add_argument("--out", default=None, help="output directory (default: reports.dir)")
    r.set_defaults(func=cmd_report)
    k = sub.add_parser("reset-kill", help="clear a fired kill switch after review")
    k.add_argument("--reason", required=True, help="why it is safe to resume (logged)")
    k.add_argument("--force", action="store_true", help="reset even if the position is not flat yet")
    k.set_defaults(func=cmd_reset_kill)
    sub.add_parser("doctor", help="check public endpoint/stream connectivity").set_defaults(func=cmd_doctor)
    sub.add_parser("endpoints", help="print the public-endpoint allowlist").set_defaults(func=cmd_endpoints)
    b = sub.add_parser("backtest", help="historical sanity check with a 60/40 in/out-of-sample split")
    b.add_argument("--start", default=None, help="first month YYYY-MM (default: backtest.start_month)")
    b.add_argument("--end", default=None, help="last month YYYY-MM (default: backtest.end_month / latest)")
    b.add_argument("--sweep", action="store_true", help="IN-SAMPLE ONLY parameter grid (never touches the hold-out)")
    b.add_argument("--in-sample-only", action="store_true", help="run the in-sample period only")
    b.add_argument("--out", default=None, help="report directory (default: reports.dir)")
    b.set_defaults(func=cmd_backtest)
    st = sub.add_parser("study", help="ideas 1 and 2 across symbols: in-sample selection, then ONE out-of-sample run per symbol/module")
    st.add_argument("--symbols", default=None, help="comma-separated profiles (default: study.symbols)")
    st.add_argument("--modules", default=None, help="comma-separated: carry,basis (default: study.modules)")
    st.add_argument("--in-sample-only", action="store_true", help="sweep and select in-sample, never touch the hold-out")
    st.add_argument("--out", default=None, help="report directory (default: reports.dir)")
    st.set_defaults(func=cmd_study)
    mo = sub.add_parser("monitor", help="read-only funding monitor (BTC/ETH/SOL carry and quarterlies) with sustained alerts")
    mo.add_argument("--once", action="store_true", help="poll once, print, record, and exit (for cron / Task Scheduler)")
    mo.add_argument("--summary", action="store_true", help="summarise the recorded history (monitor.summary_days) and exit")
    mo.set_defaults(func=cmd_monitor)
    po = sub.add_parser("portfolio", help="rules-based ASX ETF portfolio (research backtest + paper trading; never live orders)")
    psub = po.add_subparsers(dest="pcmd", required=True)
    pb = psub.add_parser("backtest", help="in-sample selection, then ONE out-of-sample run, and a report")
    pb.add_argument("--in-sample-only", action="store_true", help="sweep and select in-sample; never touch the hold-out")
    pb.add_argument("--offline", action="store_true", help="use cached downloads only")
    pb.add_argument("--out", default=None, help="report directory (default: reports.dir)")
    pp = psub.add_parser("paper", help="one paper-trading step on live prices (run daily, e.g. from cron)")
    pp.add_argument("--dry-run", action="store_true", help="show what it would do without recording anything")
    psub.add_parser("status", help="paper portfolio: holdings, value vs cash, drawdown, trend signals")
    po.set_defaults(func=cmd_portfolio)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
