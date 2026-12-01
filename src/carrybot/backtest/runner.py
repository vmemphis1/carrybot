"""`carrybot backtest`: download (cached) history, split 60/40, run, report."""

from __future__ import annotations

import argparse
import asyncio
import itertools
import math
import multiprocessing as mp
import time
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from carrybot.backtest.data import HistoricalData, download, latest_funding_month, month_range
from carrybot.backtest.engine import BacktestSegment, SegmentResult
from carrybot.backtest.fx_history import FxSeries, fetch_btcmarkets_daily
from carrybot.backtest.predicted import reconstruct, reconstruction_accuracy
from carrybot.backtest.split import HoldoutLedger, compute_split, split_banner
from carrybot.config import Config, with_overrides
from carrybot.net.http import PublicHttpClient
from carrybot.reliability.metrics import reliability_report
from carrybot.timeutil import MS_PER_S, local_ms

SWEEP_WORKERS = 4


async def prepare(cfg: Config, start: str, end: str | None) -> tuple[list[str], FxSeries]:
    bt = cfg.backtest
    http = PublicHttpClient(cfg.feeds.rest_timeout_s * 6)
    try:
        if end is None:
            end = await latest_funding_month(http, bt.data_base_url, cfg.exchange.binance.perp_symbol, local_ms())
        months = month_range(start, end)
        t0 = time.time()
        print(f"Fetching/validating {len(months)} months of public history ({start} .. {end}) into {bt.cache_dir} ...", flush=True)
        missing = await download(http, bt.data_base_url, cfg.exchange.binance.perp_symbol, months, Path(bt.cache_dir))
        gaps = {k: v for k, v in missing.items() if v}
        print(f"  done in {time.time() - t0:.0f}s" + (f"; NOT PUBLISHED: {gaps}" if gaps else "; every archive present and checksum-verified"), flush=True)
        if bt.fx_history_source == "btcmarkets":
            first = date.fromisoformat(months[0] + "-01")
            last = datetime.now(UTC).date()
            by_day = await fetch_btcmarkets_daily(http, first, last, Path(bt.cache_dir) / "fx" / "btcmarkets_usdt_aud_daily.json")
            fx = FxSeries(by_day, None)
        else:
            fx = FxSeries(None, bt.fx_constant_aud_per_usdt)
    finally:
        await http.aclose()
    return months, fx


# ---- sweep (in-sample only) -------------------------------------------------------------------
_G: dict[str, Any] = {}


def _sweep_one(params: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    cfg = with_overrides(_G["cfg"], {"strategy": params})
    res = BacktestSegment(cfg, _G["data"], _G["pred"], _G["fx"], _G["s"], _G["e"], "in-sample").run()
    rel = reliability_report(res.db, cfg.reliability)
    return params, res.summary, {"interval_hit": rel["interval_net_held"]["summary"]["hit_rate"], "horizon_hit": rel["horizon_net"]["summary"]["hit_rate"]}


def run_sweep(cfg: Config, data, pred, fx, split) -> int:
    sw = cfg.backtest.sweep
    grid = [dict(haircut=h, entry_safety_margin=m, exit_negative_predicted_k=k)
            for h, m, k in itertools.product(sw.haircut, sw.entry_safety_margin, sw.exit_negative_predicted_k)]
    print(f"IN-SAMPLE parameter sweep: {len(grid)} combinations on {split.n_is:,} in-sample intervals. The hold-out is NOT evaluated.", flush=True)
    _G.update(cfg=cfg, data=data, pred=pred, fx=fx, s=split.is_start_idx, e=split.is_end_idx)
    ctx = mp.get_context("fork")
    with ctx.Pool(SWEEP_WORKERS) as pool:
        rows = pool.map(_sweep_one, grid)
    rows.sort(key=lambda r: r[1]["excess_vs_cash_aud"], reverse=True)
    head = f"{'haircut':>8} {'margin':>7} {'K':>3} | {'trips':>5} {'in mkt':>7} {'net AUD':>10} {'excess AUD':>11} {'ann %':>7} {'max DD':>8} | {'int hit':>7} {'hz hit':>7}"
    print(head)
    print("-" * len(head))
    for params, s, rel in rows:
        print(f"{params['haircut']:>8} {params['entry_safety_margin']:>7} {params['exit_negative_predicted_k']:>3} | {s['round_trips']:>5} "
              f"{s['time_in_market_pct']:>6.1f}% {s['net_pnl_aud_unwound']:>10.2f} {s['excess_vs_cash_aud']:>11.2f} "
              f"{s['annualised_return_aud_pct']:>6.2f}% {s['max_drawdown_strategy_aud']:>8.2f} | {_p(rel['interval_hit'])} {_p(rel['horizon_hit'])}")
    print("\nChoose parameters from these IN-SAMPLE numbers only, write them into config.yaml, then run `carrybot backtest` ONCE.")
    print("Every out-of-sample evaluation is recorded in the hold-out ledger with its parameter hash.")
    return 0


def _p(x: float) -> str:
    return "      -" if x is None or (isinstance(x, float) and math.isnan(x)) else f"{x * 100:6.1f}%"


# ---- console summary --------------------------------------------------------------------------------
def print_summary(results: list[SegmentResult], cfg: Config, acc: dict[str, Any]) -> None:
    from carrybot.timeutil import fmt_utc

    rows = [
        ("period start", lambda s: fmt_utc(s["start"])[:16]),
        ("period end", lambda s: fmt_utc(s["end"])[:16]),
        ("days", lambda s: f"{s['days']:,.0f}"),
        ("funding intervals", lambda s: f"{s['funding_intervals']:,}"),
        ("time in market", lambda s: f"{s['time_in_market_pct']:.1f}%"),
        ("round trips", lambda s: f"{s['round_trips']}"),
        ("funding received (USDT)", lambda s: f"{s['funding_usdt']:+,.2f}"),
        ("trading fees (USDT)", lambda s: f"{-s['fees_usdt']:+,.2f}"),
        ("slippage+latency (USDT)", lambda s: f"{-s['slippage_usdt']:+,.2f}"),
        ("  of which leg risk (USDT)", lambda s: f"{-s['leg_risk_usdt']:+,.2f}"),
        ("basis P&L (USDT)", lambda s: f"{s['basis_pnl_usdt']:+,.2f}"),
        ("strategy P&L (USDT)", lambda s: f"{s['strategy_pnl_usdt']:+,.2f}"),
        ("net P&L if unwound (AUD)", lambda s: f"{s['net_pnl_aud_unwound']:+,.2f}"),
        (f"cash at {cfg.benchmark.risk_free_rate_aud_pct:.2f}% (AUD)", lambda s: f"{s['risk_free_aud']:+,.2f}"),
        ("  of which FX translation (AUD)", lambda s: f"{s['fx_translation_aud']:+,.2f}"),
        ("EXCESS vs cash (AUD)", lambda s: f"{s['excess_vs_cash_aud']:+,.2f}"),
        ("EXCESS vs cash ex-FX (AUD)", lambda s: f"{s['excess_vs_cash_ex_fx_aud']:+,.2f}"),
        ("cash at RBA rate of the day (AUD)", lambda s: f"{s['risk_free_hist_aud']:+,.2f}"),
        ("EXCESS vs that cash (AUD)", lambda s: f"{s['excess_vs_hist_cash_aud']:+,.2f}"),
        ("EXCESS vs that cash, ex-FX (AUD)", lambda s: f"{s['excess_vs_hist_cash_ex_fx_aud']:+,.2f}"),
        ("annualised return (AUD)", lambda s: f"{s['annualised_return_aud_pct']:.2f}%"),
        ("max drawdown, strategy (AUD)", lambda s: f"{s['max_drawdown_strategy_aud']:,.2f}"),
        ("AUD/USDT start -> end", lambda s: f"{s['fx_start']:.4f} -> {s['fx_end']:.4f}"),
        ("kill switches / liquidations", lambda s: f"{s['count_kills']} / {s['count_liquidations']}"),
        ("top-ups / deleverages", lambda s: f"{s['count_topups']} / {s['count_deleverages']}"),
        ("open position at end", lambda s: "yes (valued if unwound)" if s["open_at_end"] else "no"),
    ]
    names = [r.name.upper() for r in results]
    print("\n" + f"{'':32}" + "".join(f"{n:>26}" for n in names))
    for label, fn in rows:
        print(f"{label:32}" + "".join(f"{fn(r.summary):>26}" for r in results))
    print("\nPrediction reliability (realised - predicted, bps of notional):")
    for r in results:
        rel = reliability_report(r.db, cfg.reliability)
        r.summary["_reliability"] = rel
        iv, hz = rel["interval_net_held"]["summary"], rel["horizon_net"]["summary"]
        ent = rel["horizon_net_entries"]
        print(f"  {r.name:14} interval (held): n={iv['n']:>5} hit {_p(iv['hit_rate'])} mean err {iv['mean_error']:+.2f}  |  "
              f"21-day horizon: n={hz['n']:>5} hit {_p(hz['hit_rate'])} mean err {hz['mean_error']:+.2f} MAE {hz['mae']:.2f}  |  "
              f"entries: n={ent['n']} hit {_p(ent['hit_rate'])} mean err {ent['mean_error']:+.2f}")
    print(f"\nPredicted-rate reconstruction vs settled (all {acc['n']:,} intervals): MAE {acc['final_mae_bps']:.3f} bps at settlement, "
          f"{acc['at_decision_mae_bps']:.3f} bps at decision time; sign match at decision {acc['at_decision_sign_match']:.1%}.")


def run_backtest_cli(cfg: Config, args: argparse.Namespace) -> int:
    from carrybot.backtest.report import write_backtest_report

    bt = cfg.backtest
    start = args.start or bt.start_month
    end = args.end or bt.end_month
    months, fx = asyncio.run(prepare(cfg, start, end))
    t0 = time.time()
    data = HistoricalData.load(Path(bt.cache_dir), months, cfg.exchange.binance.perp_symbol)
    pred = reconstruct(data, bt)
    acc = reconstruction_accuracy(data, pred, int(cfg.strategy.decision_lead_s * MS_PER_S))
    split = compute_split(data, bt.in_sample_fraction)
    ledger = HoldoutLedger(bt.holdout_ledger_path)
    params_hash, config_hash = cfg.strategy_params_hash(), cfg.full_hash()
    ledger_note = ledger.note(split.window_key, params_hash)  # state BEFORE this run is recorded
    print(split_banner(split, params_hash, config_hash, ledger_note), flush=True)
    if args.sweep:
        return run_sweep(cfg, data, pred, fx, split)
    results = [BacktestSegment(cfg, data, pred, fx, split.is_start_idx, split.is_end_idx, "in-sample").run()]
    if not args.in_sample_only:
        results.append(BacktestSegment(cfg, data, pred, fx, split.oos_start_idx, split.oos_end_idx, "out-of-sample").run())
        ledger.record(split.window_key, params_hash, config_hash, results[-1].summary)
    print(f"simulated in {time.time() - t0:.0f}s")
    print_summary(results, cfg, acc)
    fx_from, fx_to = fx.coverage
    path = write_backtest_report(cfg, split, results, acc, ledger_note, (fx_from, fx_to, len(fx.backfilled_days)), args.out)
    print(f"\nreport: {path}")
    if len(results) > 1:
        print("Only the OUT-OF-SAMPLE column is evidence. Do not change parameters because of it (see the hold-out ledger).")
    return 0
