"""`carrybot study`: idea 1 (dated-futures basis) and idea 2 (cheaper funding
carry) across symbols, under a pre-declared protocol.

For every symbol and module:
  1. run every variant of the grid (fee scenario x leverage x idle capital) on
     the IN-SAMPLE period only;
  2. pick ONE variant with the pre-declared rule (`study.selection_metric`,
     liquidated variants excluded, ties to the lower drawdown);
  3. run only that variant on the OUT-OF-SAMPLE period, once, and record it in
     the hold-out ledger (keyed by symbol and module).
No out-of-sample number is ever used to choose anything.
"""

from __future__ import annotations

import argparse
import asyncio
import itertools
import math
import multiprocessing as mp
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from carrybot.backtest.basis import BasisSegment
from carrybot.backtest.data import HistoricalData, download_contracts, load_contract
from carrybot.backtest.engine import BacktestSegment, SegmentResult
from carrybot.backtest.predicted import reconstruct, reconstruction_accuracy
from carrybot.backtest.runner import prepare
from carrybot.backtest.split import HoldoutLedger, Split, compute_split
from carrybot.config import Config, apply_profile, with_overrides
from carrybot.net.http import PublicHttpClient
from carrybot.reliability.metrics import reliability_report, summarise, to_bps
from carrybot.timeutil import MS_PER_DAY, MS_PER_S, fmt_utc

CURVE_COLS = "ts_ms, net_pnl_aud_unwound, risk_free_hist_aud, fx_pnl_aud"


@dataclass
class Variant:
    name: str
    fee: str
    leverage: float
    idle: str
    overrides: dict[str, Any]


@dataclass
class StudyCell:
    """One symbol x module: the in-sample sweep, the selection and the one OOS run."""

    profile: str
    symbol: str
    module: str
    available: bool
    note: str = ""
    is_rows: list[dict[str, Any]] = field(default_factory=list)
    selected: dict[str, Any] | None = None
    oos: dict[str, Any] | None = None
    oos_result: SegmentResult | None = None
    oos_cfg: Config | None = None
    ledger_note: str = ""
    split: Split | None = None
    accuracy: dict[str, Any] | None = None
    first_contract_ms: int | None = None
    n_contracts: int = 0


def _merge(a: dict, b: dict) -> dict:
    out = dict(a)
    for k, v in b.items():
        out[k] = _merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def variants(cfg: Config) -> list[Variant]:
    st = cfg.study
    out = []
    for (fee_name, fee_ov), lev, idle in itertools.product(st.fee_scenarios.items(), st.leverage, st.idle_capital):
        ov = _merge(fee_ov, {"position": {"leverage": lev}, "programme": {"idle_capital": idle}})
        out.append(Variant(f"{fee_name} | {lev:g}x | idle {idle}", fee_name, lev, idle, ov))
    return out


def compact_reliability(res: SegmentResult, cfg: Config, module: str) -> dict[str, Any]:
    """Round-trip level (both modules) plus, for the carry, the 21-day horizon level."""
    trips = res.db.query("SELECT pred_net_horizon_usdt p, realised_net_usdt r, notional_usdt n FROM round_trips WHERE status='closed'")
    pairs = [(to_bps(t["p"], t["n"]), to_bps(t["r"], t["n"])) for t in trips]
    pairs = [(p, r) for p, r in pairs if p is not None and r is not None]
    out: dict[str, Any] = {"trades": summarise([p for p, _ in pairs], [r for _, r in pairs]).to_dict()}
    if module == "carry":
        rep = reliability_report(res.db, cfg.reliability)
        out["horizon"] = rep["horizon_net"]["summary"]
        out["entries"] = rep["horizon_net_entries"]
    return out


def daily_curve(res: SegmentResult) -> list[tuple[int, float, float, float]]:
    """Last equity sample of each UTC day: (ts, net P&L if unwound, RBA cash, FX P&L)."""
    out: dict[int, tuple[int, float, float, float]] = {}
    for r in res.db.query(f"SELECT {CURVE_COLS} FROM equity ORDER BY ts_ms"):
        if r["net_pnl_aud_unwound"] is None:
            continue
        out[r["ts_ms"] // MS_PER_DAY] = (r["ts_ms"], r["net_pnl_aud_unwound"], r["risk_free_hist_aud"] or 0.0, r["fx_pnl_aud"] or 0.0)
    return list(out.values())


# ---- parallel in-sample sweep (fork: workers share the loaded arrays) --------------------------------
_G: dict[str, Any] = {}


def _segment(module: str, cfg: Config, s: int, e: int, name: str) -> BacktestSegment:
    g = _G
    if module == "basis":
        return BasisSegment(cfg, g["data"], g["fx"], s, e, name, g["contracts"])
    return BacktestSegment(cfg, g["data"], g["pred"], g["fx"], s, e, name)


def _run_is(job: tuple[str, Variant, int, int]) -> dict[str, Any]:
    module, v, s, e = job
    cfg = with_overrides(_G["cfg"], v.overrides)
    t0 = time.time()
    res = _segment(module, cfg, s, e, "in-sample").run()
    summary = {k: x for k, x in res.summary.items() if not k.startswith("_")}
    return {"variant": v.name, "fee": v.fee, "leverage": v.leverage, "idle": v.idle, "overrides": v.overrides,
            "summary": summary, "reliability": compact_reliability(res, cfg, module), "curve": daily_curve(res),
            "params_hash": cfg.strategy_params_hash(), "seconds": time.time() - t0}


def select(rows: list[dict[str, Any]], metric: str, disqualify_liquidations: bool) -> dict[str, Any] | None:
    """Pre-declared rule: highest in-sample `metric` (to the cent); liquidated variants
    excluded; ties go to the lower maximum drawdown."""
    pool = [r for r in rows if not (disqualify_liquidations and r["summary"]["count_liquidations"] > 0)]
    pool = [r for r in pool if r["summary"][metric] is not None and not math.isnan(r["summary"][metric])]
    if not pool:
        return None
    return max(pool, key=lambda r: (round(r["summary"][metric], 2), -r["summary"]["max_drawdown_strategy_aud"]))


def lever_effects(rows: list[dict[str, Any]], metric: str) -> list[dict[str, Any]]:
    """In-sample paired comparisons: the change in `metric` from flipping ONE lever
    while the other two are held fixed, over every combination of the others."""
    by_key = {(r["fee"], r["leverage"], r["idle"]): r["summary"][metric] for r in rows}
    order = [r["fee"] for r in rows]
    fees = sorted({r["fee"] for r in rows}, key=order.index)
    levs = sorted({r["leverage"] for r in rows})
    idle_order = [r["idle"] for r in rows]
    idles = sorted({r["idle"] for r in rows}, key=idle_order.index)
    levers = []
    for a, b in itertools.pairwise(fees):
        levers.append((f"fees/execution: {a} -> {b}", [((a, lv, i), (b, lv, i)) for lv in levs for i in idles]))
    for a, b in itertools.pairwise(levs):
        levers.append((f"leverage: {a:g}x -> {b:g}x", [((f, a, i), (f, b, i)) for f in fees for i in idles]))
    for a, b in itertools.pairwise(idles):
        levers.append((f"idle capital: {a} -> {b}", [((f, lv, a), (f, lv, b)) for f in fees for lv in levs]))
    out = []
    for name, pairs in levers:
        diffs = [by_key[y] - by_key[x] for x, y in pairs if x in by_key and y in by_key]
        if diffs:
            out.append({"lever": name, "n_pairs": len(diffs), "mean_change_aud": sum(diffs) / len(diffs),
                        "min_change_aud": min(diffs), "max_change_aud": max(diffs), "helped": sum(1 for d in diffs if d > 0)})
    return out


async def _contracts(cfg: Config, months: list[str]) -> list[tuple[str, int]]:
    bt = cfg.backtest
    http = PublicHttpClient(cfg.feeds.rest_timeout_s * 6)
    try:
        return await download_contracts(http, bt.data_base_url, cfg.exchange.binance.perp_symbol, months[0], months[-1], Path(bt.cache_dir))
    finally:
        await http.aclose()


def run_study(base: Config, symbols: list[str], modules: list[str], in_sample_only: bool) -> list[StudyCell]:
    st = base.study
    cells: list[StudyCell] = []
    ledger = HoldoutLedger(base.backtest.holdout_ledger_path)
    t_all = time.time()
    for profile in symbols:
        cfg = apply_profile(base, profile)
        sym = cfg.exchange.binance.perp_symbol
        bt = cfg.backtest
        print(f"\n[{profile}] {sym}", flush=True)
        months, fx = asyncio.run(prepare(cfg, bt.start_month, bt.end_month))
        want_basis = "basis" in modules and profile in st.basis_symbols
        contract_list = asyncio.run(_contracts(cfg, months)) if want_basis else []
        data = HistoricalData.load(Path(bt.cache_dir), months, sym)
        pred = reconstruct(data, bt)
        acc = reconstruction_accuracy(data, pred, int(cfg.strategy.decision_lead_s * MS_PER_S))
        split = compute_split(data, bt.in_sample_fraction)
        contracts = [c for c in (load_contract(Path(bt.cache_dir), name, exp, data.t0, data.n) for name, exp in contract_list) if c is not None]
        first_listed = min((data.time(c.start_idx) for c in contracts), default=None)
        print(f"[{profile}] split: in-sample {fmt_utc(split.start_ms)[:10]} .. {fmt_utc(split.split_ms)[:10]} ({split.n_is:,} intervals), "
              f"out-of-sample {fmt_utc(split.split_ms)[:10]} .. {fmt_utc(split.end_ms)[:10]} ({split.n_oos:,}); "
              f"predicted-rate reconstruction MAE {acc['at_decision_mae_bps']:.3f} bps"
              + (f"; {len(contracts)} quarterly contracts with data" if want_basis else ""), flush=True)
        _G.update(cfg=cfg, data=data, pred=pred, fx=fx, contracts=contracts)
        for module in modules:
            cell = StudyCell(profile, sym, module, True, split=split, accuracy=acc, first_contract_ms=first_listed, n_contracts=len(contracts))
            cells.append(cell)
            if module == "basis" and not contracts:
                cell.available = False
                cell.note = f"{sym} has no USDⓈ-M quarterly futures on Binance, so idea 1 cannot be tested on this venue"
                print(f"[{profile}] basis: skipped: {cell.note}", flush=True)
                continue
            vs = variants(cfg)
            jobs = [(module, v, split.is_start_idx, split.is_end_idx) for v in vs]
            t0 = time.time()
            with mp.get_context("fork").Pool(st.workers) as pool:
                cell.is_rows = pool.map(_run_is, jobs)
            cell.selected = sel = select(cell.is_rows, st.selection_metric, st.disqualify_liquidations)
            if sel is None:
                print(f"[{profile}] {module}: {len(vs)} in-sample variants in {time.time() - t0:.0f}s; no eligible variant", flush=True)
                continue
            print(f"[{profile}] {module}: {len(vs)} in-sample variants in {time.time() - t0:.0f}s; selected '{sel['variant']}' "
                  f"({st.selection_metric} {sel['summary'][st.selection_metric]:+,.0f} AUD in-sample)", flush=True)
            if in_sample_only:
                continue
            vcfg = with_overrides(cfg, sel["overrides"])
            cell.ledger_note = ledger.note(split.window_key, vcfg.strategy_params_hash(), sym, module)  # state BEFORE this run
            res = _segment(module, vcfg, split.oos_start_idx, split.oos_end_idx, "out-of-sample").run()
            ledger.record(split.window_key, vcfg.strategy_params_hash(), vcfg.full_hash(), res.summary, sym, module)
            cell.oos_result, cell.oos_cfg = res, vcfg
            cell.oos = {"summary": {k: v for k, v in res.summary.items() if not k.startswith("_")},
                        "reliability": compact_reliability(res, vcfg, module), "curve": daily_curve(res),
                        "params_hash": vcfg.strategy_params_hash()}
            s = res.summary
            print(f"[{profile}] {module}: OUT-OF-SAMPLE net if unwound {s['net_pnl_aud_unwound']:+,.0f} AUD; excess vs RBA cash "
                  f"{s['excess_vs_hist_cash_aud']:+,.0f} (ex-FX {s['excess_vs_hist_cash_ex_fx_aud']:+,.0f}); in market {s['time_in_market_pct']:.1f}%",
                  flush=True)
    print(f"\nstudy finished in {time.time() - t_all:.0f}s", flush=True)
    return cells


def _n(v: Any, nd: int = 0) -> str:
    if v is None or (isinstance(v, float) and math.isnan(v)):
        return "-"
    return f"{v:+,.{nd}f}"


def print_overview(cells: list[StudyCell], metric: str) -> None:
    print("\nIN-SAMPLE selection (the only place anything was chosen):")
    for c in cells:
        if not c.available or not c.is_rows:
            continue
        print(f"\n  {c.symbol} {c.module}:  {'variant':34} {'in mkt':>7} {'trips':>5} {'excess ex-FX':>12} {'max DD':>8} {'liq':>4}")
        for r in sorted(c.is_rows, key=lambda r: r["summary"][metric], reverse=True):
            s = r["summary"]
            mark = "  <- selected" if c.selected and r["variant"] == c.selected["variant"] else ""
            print(f"  {'':16}{r['variant']:34} {s['time_in_market_pct']:6.1f}% {s['round_trips']:5d} {_n(s[metric]):>12} "
                  f"{s['max_drawdown_strategy_aud']:8,.0f} {s['count_liquidations']:4d}{mark}")
    if not any(c.oos for c in cells):
        return
    print("\nOUT-OF-SAMPLE, one run of the in-sample-selected variant per symbol/module (AUD; cash = RBA rate of the day):")
    head = (f"{'symbol':8} {'module':6} {'selected in-sample':34} {'in mkt':>7} {'trips':>5} {'net AUD':>9} {'cash AUD':>9} "
            f"{'excess':>8} {'ex-FX':>8} {'ann %':>6}")
    print(head)
    print("-" * len(head))
    for c in cells:
        if not c.available:
            print(f"{c.symbol:8} {c.module:6} not testable: {c.note}")
            continue
        if not c.oos:
            continue
        s = c.oos["summary"]
        print(f"{c.symbol:8} {c.module:6} {c.selected['variant']:34} {s['time_in_market_pct']:6.1f}% {s['round_trips']:5d} "
              f"{_n(s['net_pnl_aud_unwound']):>9} {_n(s['risk_free_hist_aud']):>9} {_n(s['excess_vs_hist_cash_aud']):>8} "
              f"{_n(s['excess_vs_hist_cash_ex_fx_aud']):>8} {s['annualised_return_aud_pct']:6.2f}")


def run_study_cli(base: Config, args: argparse.Namespace) -> int:
    from carrybot.backtest.study_report import write_study_report

    symbols = args.symbols.split(",") if args.symbols else base.study.symbols
    modules = args.modules.split(",") if args.modules else base.study.modules
    unknown = [s for s in symbols if s not in base.profiles]
    if unknown:
        raise SystemExit(f"unknown profile(s) {unknown}; defined: {sorted(base.profiles)}")
    bad = [m for m in modules if m not in ("carry", "basis")]
    if bad:
        raise SystemExit(f"unknown module(s) {bad}; use carry and/or basis")
    print("STUDY PROTOCOL (declared before any run): every variant runs IN-SAMPLE only; ONE variant per symbol/module is picked by "
          f"'{base.study.selection_metric}' (liquidated variants excluded, ties to the lower drawdown); only that variant is run "
          "OUT-OF-SAMPLE, once, and recorded in the hold-out ledger." + ("  [--in-sample-only: nothing out-of-sample]" if args.in_sample_only else ""),
          flush=True)
    started = datetime.now(UTC)
    cells = run_study(base, symbols, modules, args.in_sample_only)
    print_overview(cells, base.study.selection_metric)
    path = write_study_report(base, cells, started, args.in_sample_only, args.out)
    print(f"\nreport: {path}")
    return 0
