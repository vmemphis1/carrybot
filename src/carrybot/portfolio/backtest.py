"""`carrybot portfolio backtest`: monthly backtest of the ETF portfolio rules in AUD,
with the same protocol as the carry study.

Every variant of the pre-declared grid runs on the IN-SAMPLE months only. One is
selected by the pre-declared rule (highest in-sample annual return among variants
whose in-sample month-end drawdown stayed within `max_drawdown_select_pct`), and
only that one runs OUT-OF-SAMPLE, once, recorded in the hold-out ledger. A
continuous run of the selected policy over the whole history is then shown for
information (rolling 10-year windows); it is never used to choose anything.
"""

from __future__ import annotations

import argparse
import asyncio
import itertools
import math
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from carrybot.backtest.split import HoldoutLedger
from carrybot.config import PCT, Config
from carrybot.portfolio.data import MONTHS_PER_YEAR, Dataset, load_dataset
from carrybot.portfolio.strategy import SLEEVES, Policy, plan_trades, rebalance_reason, target_weights, trend_states

LEDGER_SYMBOL = "ETF-PORTFOLIO"
LEDGER_MODULE = "portfolio"


@dataclass
class PolicyRun:
    policy: Policy
    months: list[str]  # month-ends: the first is the investment date
    value: np.ndarray  # portfolio value (AUD) after that month-end's trades
    bench: np.ndarray  # the same capital in cash (3-month bank bills)
    weights: dict[str, np.ndarray]
    states: list[dict[str, bool]]
    trades: list[dict[str, Any]] = field(default_factory=list)
    capital: float = 0.0
    costs_aud: float = 0.0
    final_liquidation_cost_aud: float = 0.0


def tr_levels(ds: Dataset) -> dict[str, np.ndarray]:
    """Total-return index per sleeve (1.0 at the first valid month)."""
    out = {}
    for s in SLEEVES:
        r = np.nan_to_num(ds.ret[s], nan=0.0)
        r[: ds.first_valid + 1] = 0.0
        out[s] = np.cumprod(1.0 + r)
    return out


def run_policy(ds: Dataset, cfg: Config, policy: Policy, start_i: int, end_i: int, capital: float) -> PolicyRun:
    pc = cfg.portfolio
    levels = tr_levels(ds)
    friction = {s: (pc.sleeves[s].half_spread_pct + pc.execution_slippage_pct) / PCT for s in SLEEVES}
    values = dict.fromkeys(SLEEVES, 0.0)
    broker = capital
    n = end_i - start_i + 1
    out = PolicyRun(policy, ds.months[start_i: end_i + 1], np.zeros(n), np.zeros(n), {s: np.zeros(n) for s in SLEEVES}, [], capital=capital)
    prev: dict[str, bool] | None = None
    bench = capital
    for k, i in enumerate(range(start_i, end_i + 1)):
        if k > 0:
            for s in SLEEVES:
                values[s] *= 1.0 + ds.ret[s][i]
            bench *= 1.0 + ds.bench[i]
        states = trend_states({s: levels[s][ds.first_valid: i + 1] for s in SLEEVES}, policy, pc.trend_sma_months)
        target = target_weights(policy, pc.aus_share_of_equity_pct, states)
        reason = rebalance_reason(values, broker, target, pc.rebalance_band_pct, prev is not None and states != prev, k == 0)
        if reason:
            for s, amount in plan_trades(values, broker, target, pc.min_trade_aud):
                if amount < 0:  # sell
                    gross = -amount
                    cost = gross * friction[s] + pc.brokerage_aud
                    values[s] -= gross
                    broker += gross - cost
                else:  # buy, limited by the cash available after costs
                    spend = min(amount, max(broker - pc.brokerage_aud, 0.0) / (1.0 + friction[s]))
                    if spend <= 0:
                        continue
                    cost = spend * friction[s] + pc.brokerage_aud
                    values[s] += spend
                    broker -= spend + cost
                out.costs_aud += cost
                out.trades.append({"month": ds.months[i], "sleeve": s, "amount_aud": amount if amount < 0 else spend, "cost_aud": cost,
                                   "reason": reason})
        prev = states
        total = sum(values.values()) + broker
        out.value[k], out.bench[k] = total, bench
        for s in SLEEVES:
            out.weights[s][k] = values[s] / total if total else 0.0
        out.states.append(states)
    held = [s for s in SLEEVES if values[s] > 0]
    out.final_liquidation_cost_aud = sum(values[s] * friction[s] for s in held) + pc.brokerage_aud * len(held)
    return out


def metrics(run: PolicyRun, rolling_years: int) -> dict[str, Any]:
    v, b, cap = run.value, run.bench, run.capital
    n = len(v) - 1
    years = n / MONTHS_PER_YEAR
    cagr = (v[-1] / cap) ** (1 / years) - 1
    cash = (b[-1] / cap) ** (1 / years) - 1
    path = np.concatenate([[cap], v])  # the starting capital is the first peak: entry costs count
    peak = np.maximum.accumulate(path)
    dd = 1.0 - path / peak
    under, longest = 0, 0
    for x in dd:
        under = under + 1 if x > 1e-12 else 0
        longest = max(longest, under)
    r = v[1:] / v[:-1] - 1.0
    w12 = [v[k + MONTHS_PER_YEAR] / v[k] - 1 for k in range(n - MONTHS_PER_YEAR + 1)]
    win = rolling_years * MONTHS_PER_YEAR
    roll = [((v[k + win] / v[k]) ** (1 / rolling_years) - 1) - ((b[k + win] / b[k]) ** (1 / rolling_years) - 1) for k in range(n - win + 1)]
    trough = int(np.argmax(dd))
    return {
        "start": run.months[0], "end": run.months[-1], "years": years, "final_value_aud": v[-1],
        "final_if_sold_aud": v[-1] - run.final_liquidation_cost_aud, "cash_final_aud": b[-1],
        "cagr_pct": cagr * PCT, "cash_cagr_pct": cash * PCT, "excess_pct": (cagr - cash) * PCT,
        "vol_pct": float(np.std(r) * math.sqrt(MONTHS_PER_YEAR) * PCT),
        "max_drawdown_pct": float(dd.max() * PCT), "max_drawdown_trough": (["start"] + run.months)[trough],
        "longest_underwater_months": longest, "worst_12m_pct": float(min(w12) * PCT) if w12 else float("nan"),
        "rolling_windows": len(roll), "rolling_beat_cash_pct": (sum(x > 0 for x in roll) / len(roll) * PCT) if roll else float("nan"),
        "rolling_worst_excess_pct": min(roll) * PCT if roll else float("nan"),
        "rolling_median_excess_pct": float(np.median(roll) * PCT) if roll else float("nan"),
        "trades": len(run.trades), "trades_per_year": len(run.trades) / years, "costs_aud": run.costs_aud,
        "costs_pct_per_year": run.costs_aud / float(np.mean(v)) / years * PCT,
        "avg_equity_weight_pct": float(np.mean(run.weights["aus"] + run.weights["glob"]) * PCT),
    }


def grid(cfg: Config) -> list[Policy]:
    bt = cfg.portfolio.backtest
    return [Policy(e, t) for e, t in itertools.product(bt.equity_pct, bt.trend_filter)]


def select(rows: list[dict[str, Any]], max_dd_pct: float) -> tuple[dict[str, Any], bool]:
    """Pre-declared rule. Returns (row, flagged): flagged = no variant met the drawdown limit,
    so the one with the smallest drawdown was taken."""
    ok = [r for r in rows if r["m"]["max_drawdown_pct"] <= max_dd_pct]
    if ok:
        return max(ok, key=lambda r: (round(r["m"]["cagr_pct"], 4), -r["m"]["max_drawdown_pct"])), False
    return min(rows, key=lambda r: r["m"]["max_drawdown_pct"]), True


@dataclass
class Split:
    start_i: int
    is_end_i: int
    end_i: int
    months: list[str]

    @property
    def window_key(self) -> str:
        return f"{self.months[self.is_end_i]} -> {self.months[self.end_i]}"


def compute_split(ds: Dataset, cfg: Config) -> Split:
    bt = cfg.portfolio.backtest
    start_i = ds.index(bt.start_month)
    if start_i - ds.first_valid < cfg.portfolio.trend_sma_months:
        raise ValueError(f"start_month {bt.start_month} leaves too little history for the {cfg.portfolio.trend_sma_months}-month average")
    end_i = len(ds.months) - 1
    is_end = start_i + int(math.floor((end_i - start_i) * bt.in_sample_fraction))
    return Split(start_i, is_end, end_i, ds.months)


def policy_hash(cfg: Config, p: Policy) -> str:
    import hashlib
    import json

    pc = cfg.portfolio
    blob = {"policy": [p.equity_pct, p.trend_filter], "sleeves": {k: v.model_dump() for k, v in pc.sleeves.items()},
            "aus_share": pc.aus_share_of_equity_pct, "sma": pc.trend_sma_months, "band": pc.rebalance_band_pct, "min_trade": pc.min_trade_aud,
            "brokerage": pc.brokerage_aud, "slippage": pc.execution_slippage_pct, "proxies": pc.proxies,
            "bt": pc.backtest.model_dump(exclude={"cache_dir", "refresh_hours", "end_month"})}
    return hashlib.sha256(json.dumps(blob, sort_keys=True, default=str).encode()).hexdigest()[:16]


def _row(p: Policy, run: PolicyRun, cfg: Config) -> dict[str, Any]:
    return {"policy": p, "name": p.name, "m": metrics(run, cfg.portfolio.backtest.rolling_years), "run": run}


def run_backtest(cfg: Config, in_sample_only: bool, offline: bool) -> dict[str, Any]:
    bt = cfg.portfolio.backtest
    capital = cfg.programme.starting_capital_aud
    ds = asyncio.run(load_dataset(cfg, offline))
    sp = compute_split(ds, cfg)
    print(f"Data {ds.months[ds.first_valid]} .. {ds.months[-1]}. IN-SAMPLE {ds.months[sp.start_i]} .. {ds.months[sp.is_end_i]} "
          f"({sp.is_end_i - sp.start_i} months), OUT-OF-SAMPLE {ds.months[sp.is_end_i]} .. {ds.months[sp.end_i]} "
          f"({sp.end_i - sp.is_end_i} months). Capital A${capital:,.0f} per segment.", flush=True)
    rows = [_row(p, run_policy(ds, cfg, p, sp.start_i, sp.is_end_i, capital), cfg) for p in grid(cfg)]
    sel, flagged = select(rows, bt.max_drawdown_select_pct)
    print_is_table(rows, sel, bt.max_drawdown_select_pct)
    out: dict[str, Any] = {"ds": ds, "split": sp, "rows": rows, "selected": sel, "flagged": flagged, "capital": capital}
    if flagged:
        print(f"No variant kept its in-sample drawdown within {bt.max_drawdown_select_pct:g}%: selected the smallest drawdown instead.")
    print(f"SELECTED (in-sample rule): {sel['name']}", flush=True)
    if in_sample_only:
        return out
    ledger = HoldoutLedger(cfg.backtest.holdout_ledger_path)
    h = policy_hash(cfg, sel["policy"])
    out["ledger_note"] = ledger.note(sp.window_key, h, LEDGER_SYMBOL, LEDGER_MODULE)
    out["prior"] = ledger.for_window(sp.window_key, LEDGER_SYMBOL, LEDGER_MODULE)  # state BEFORE this run
    oos = run_policy(ds, cfg, sel["policy"], sp.is_end_i, sp.end_i, capital)
    om = metrics(oos, bt.rolling_years)
    label = (f"{sel['name']}; tolerance {bt.drawdown_tolerance_pct:g}%, selection limit {bt.max_drawdown_select_pct:g}%, "
             f"shares {min(bt.equity_pct):g}-{max(bt.equity_pct):g}%")
    ledger.record(sp.window_key, h, h, {"net_pnl_aud_unwound": om["final_if_sold_aud"] - capital,
                                        "excess_vs_cash_aud": om["final_if_sold_aud"] - om["cash_final_aud"], "label": label}, LEDGER_SYMBOL, LEDGER_MODULE)
    out["oos"] = {"run": oos, "m": om, "hash": h}
    full = run_policy(ds, cfg, sel["policy"], sp.start_i, sp.end_i, capital)
    out["full"] = {"run": full, "m": metrics(full, bt.rolling_years)}
    print(f"OUT-OF-SAMPLE ({om['start']} .. {om['end']}): {om['cagr_pct']:.2f}%/yr vs cash {om['cash_cagr_pct']:.2f}%/yr "
          f"(excess {om['excess_pct']:+.2f}); max drawdown {om['max_drawdown_pct']:.1f}% (month-end); "
          f"A${capital:,.0f} -> A${om['final_if_sold_aud']:,.0f} if sold vs A${om['cash_final_aud']:,.0f} in cash", flush=True)
    return out


def print_is_table(rows: list[dict[str, Any]], sel: dict[str, Any], max_dd: float) -> None:
    head = f"{'variant':38} {'ret %/yr':>8} {'cash':>6} {'excess':>7} {'vol':>5} {'max DD':>7} {'worst 12m':>9} {'10y>cash':>8} {'trades/yr':>9}"
    print("\nIN-SAMPLE (selection only):\n" + head + "\n" + "-" * len(head))
    for r in sorted(rows, key=lambda r: -r["m"]["cagr_pct"]):
        m = r["m"]
        tag = "  <- selected" if r is sel else ("" if m["max_drawdown_pct"] <= max_dd else "  (drawdown too deep)")
        print(f"{r['name']:38} {m['cagr_pct']:8.2f} {m['cash_cagr_pct']:6.2f} {m['excess_pct']:+7.2f} {m['vol_pct']:5.1f} {m['max_drawdown_pct']:6.1f}% "
              f"{m['worst_12m_pct']:+8.1f}% {m['rolling_beat_cash_pct']:7.0f}% {m['trades_per_year']:9.1f}{tag}")


def run_portfolio_backtest_cli(cfg: Config, args: argparse.Namespace) -> int:
    from carrybot.portfolio.report import write_portfolio_report

    bt = cfg.portfolio.backtest
    print(f"PORTFOLIO PROTOCOL (declared before any run): {len(grid(cfg))} variants (equity share x trend filter) run IN-SAMPLE only; "
          f"the highest in-sample return among those with in-sample month-end drawdown <= {bt.max_drawdown_select_pct:g}% is selected; "
          "only that one runs OUT-OF-SAMPLE, once, recorded in the hold-out ledger.", flush=True)
    res = run_backtest(cfg, args.in_sample_only, args.offline)
    path = write_portfolio_report(cfg, res, args.out)
    print(f"\nreport: {path}")
    return 0
