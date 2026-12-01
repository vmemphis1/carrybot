"""`carrybot portfolio paper` and `status`: paper-trade the selected ETF policy on live,
public prices. Never places an order.

Each run (daily from cron is ideal; any frequency works):
  1. fetch daily closes, dividend-adjusted closes and distributions for the four ETFs;
  2. credit distributions whose ex-date has passed (cash, on the units held);
  3. value the paper portfolio at the latest close;
  4. once per completed month: compute the trend signals on month-end total-return
     values and apply the same rebalancing rule as the backtest; trades are whole
     units at the latest close plus half-spread and slippage, with brokerage;
  5. record everything in SQLite and send a notice (monitor.alert_command) listing
     the trades, so you can copy them at your broker if you choose to.
"""

from __future__ import annotations

import asyncio
import json
import math
import sqlite3
import time
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from carrybot.config import PCT, Config
from carrybot.net.http import PublicHttpClient
from carrybot.portfolio.data import DailySeries, fetch_yahoo, month_end, month_key, parse_yahoo
from carrybot.portfolio.strategy import SLEEVES, Policy, plan_trades, rebalance_reason, target_weights, trend_states
from carrybot.timeutil import DAYS_PER_YEAR

SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS holdings (sleeve TEXT PRIMARY KEY, ticker TEXT NOT NULL, units INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS trades (ts_utc TEXT, price_date TEXT, signal_month TEXT, sleeve TEXT, ticker TEXT, side TEXT, units INTEGER,
                                   price REAL, fill_price REAL, value_aud REAL, brokerage_aud REAL, spread_cost_aud REAL, reason TEXT);
CREATE TABLE IF NOT EXISTS distributions (ex_date TEXT, ticker TEXT, units INTEGER, per_unit REAL, cash_aud REAL);
CREATE TABLE IF NOT EXISTS nav (price_date TEXT PRIMARY KEY, ts_utc TEXT, value_aud REAL, broker_cash_aud REAL, cash_benchmark_aud REAL,
                                weights TEXT, states TEXT);
"""
SECONDS_PER_DAY = 86_400


class PaperBook:
    """SQLite-backed paper portfolio."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    def get(self, k: str, default: Any = None) -> Any:
        row = self.db.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
        return json.loads(row["v"]) if row else default

    def save(self, k: str, v: Any) -> None:
        self.db.execute("INSERT INTO kv(k, v) VALUES(?, ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, json.dumps(v)))

    def units(self) -> dict[str, int]:
        out = dict.fromkeys(SLEEVES, 0)
        for r in self.db.execute("SELECT sleeve, units FROM holdings"):
            out[r["sleeve"]] = int(r["units"])
        return out

    def set_units(self, sleeve: str, ticker: str, units: int) -> None:
        self.db.execute("INSERT INTO holdings(sleeve, ticker, units) VALUES(?,?,?) ON CONFLICT(sleeve) DO UPDATE SET ticker=excluded.ticker, units=excluded.units",
                        (sleeve, ticker, units))

    def commit(self) -> None:
        self.db.commit()

    def close(self) -> None:
        self.db.close()


@dataclass
class StepResult:
    price_date: str
    value_aud: float
    cash_benchmark_aud: float
    trades: list[dict[str, Any]]
    distributions: list[dict[str, Any]]
    states: dict[str, bool]
    reason: str | None
    signal_month: str | None
    messages: list[str]


def _today() -> date:
    return datetime.now(UTC).date()


def last_complete_month(series: dict[str, DailySeries], today: date) -> str | None:
    """Latest calendar month that has ended and has a close for every ETF."""
    cur = month_key(today)
    common = None
    for s in series.values():
        months = {month_key(d) for d in s.dates if month_key(d) < cur}
        common = months if common is None else common & months
    return max(common) if common else None


def step(cfg: Config, book: PaperBook, series: dict[str, DailySeries], today: date, dry_run: bool = False) -> StepResult:
    pc = cfg.portfolio
    policy = Policy(pc.policy.equity_pct, pc.policy.trend_filter)
    tick = {s: pc.sleeves[s].ticker for s in SLEEVES}
    ser = {s: series[tick[s]] for s in SLEEVES}
    price_date = min(ser[s].dates[-1] for s in SLEEVES)  # value every ETF on the same day
    price = {s: ser[s].close[max(i for i, d in enumerate(ser[s].dates) if d <= price_date)] for s in SLEEVES}
    msgs: list[str] = []

    started = book.get("start_date")
    if started is None:  # a new paper portfolio: all cash until the first rebalance below
        started = price_date.isoformat()
        book.save("start_date", started)
        book.save("capital_aud", cfg.programme.starting_capital_aud)
        book.save("broker_cash_aud", cfg.programme.starting_capital_aud)
        book.save("policy", [policy.equity_pct, policy.trend_filter])
        book.save("last_dist_date", dict.fromkeys(tick.values(), started))
        msgs.append(f"New paper portfolio: A${cfg.programme.starting_capital_aud:,.0f}, policy {policy.name}.")
    elif book.get("policy") != [policy.equity_pct, policy.trend_filter]:
        msgs.append(f"Policy changed in config to {policy.name}; applying it at the next monthly check.")
        book.save("policy", [policy.equity_pct, policy.trend_filter])
    units = book.units()
    cash = float(book.get("broker_cash_aud"))

    # 1) distributions (ex-date passed, on units held)
    dists = []
    last_dist = book.get("last_dist_date")
    for s in SLEEVES:
        t = tick[s]
        for ex, amt in ser[s].dividends:
            if last_dist.get(t, started) < ex.isoformat() <= price_date.isoformat() and units[s] > 0:
                paid = units[s] * amt
                cash += paid
                dists.append({"ex_date": ex.isoformat(), "ticker": t, "units": units[s], "per_unit": amt, "cash_aud": paid})
        new_last = [ex.isoformat() for ex, _ in ser[s].dividends if ex <= price_date]
        if new_last:
            last_dist[t] = max(last_dist.get(t, started), max(new_last))
    for d in dists:
        msgs.append(f"Distribution: {d['units']} x {d['ticker']} at A${d['per_unit']:.4f} = A${d['cash_aud']:,.2f}")

    # 2) monthly check
    trades: list[dict[str, Any]] = []
    states: dict[str, bool] = book.get("states") or {}
    reason = None
    signal_month = last_complete_month(ser, today)
    if signal_month and signal_month != book.get("last_signal_month"):
        levels = {s: [v for m, v in sorted(month_end(ser[s].dates, ser[s].adjclose).items()) if m <= signal_month] for s in SLEEVES}
        new_states = trend_states(levels, policy, pc.trend_sma_months)
        target = target_weights(policy, pc.aus_share_of_equity_pct, new_states)
        values = {s: units[s] * price[s] for s in SLEEVES}
        first = book.get("last_signal_month") is None
        reason = rebalance_reason(values, cash, target, pc.rebalance_band_pct, (not first) and new_states != states, first)
        if reason:
            for s, amount in plan_trades(values, cash, target, pc.min_trade_aud):
                fr = (pc.sleeves[s].half_spread_pct + pc.execution_slippage_pct) / PCT
                if amount < 0:
                    n = units[s] if target[s] == 0.0 else min(units[s], round(-amount / price[s]))
                    if n <= 0:
                        continue
                    fill = price[s] * (1 - fr)
                    cash += n * fill - pc.brokerage_aud
                    units[s] -= n
                    side = "SELL"
                else:
                    fill = price[s] * (1 + fr)
                    n = int(max(min(amount, cash - pc.brokerage_aud), 0.0) // fill)
                    if n <= 0:
                        continue
                    cash -= n * fill + pc.brokerage_aud
                    units[s] += n
                    side = "BUY"
                trades.append({"sleeve": s, "ticker": tick[s], "side": side, "units": n, "price": price[s], "fill_price": fill,
                               "value_aud": n * fill, "brokerage_aud": pc.brokerage_aud, "spread_cost_aud": n * price[s] * fr, "reason": reason})
            if trades:
                msgs.append(f"Rebalance ({reason}), signals at the {signal_month} month-end, prices of {price_date}: "
                            + "; ".join(f"{t['side']} {t['units']} {t['ticker']} (~A${t['value_aud']:,.0f})" for t in trades)
                            + ". Paper only: to follow it, place these at your broker.")
        if not first and new_states != states:
            changed = [f"{tick[s]} {'UP: hold' if up else 'DOWN: in cash'}" for s, up in new_states.items() if states.get(s) != up]
            msgs.append("Trend signal change: " + ", ".join(changed))
        states = new_states
        if not dry_run:
            book.save("last_signal_month", signal_month)
            book.save("states", states)

    value = cash + sum(units[s] * price[s] for s in SLEEVES)
    days = (price_date - date.fromisoformat(started)).days
    bench = float(book.get("capital_aud")) * (1 + cfg.benchmark.risk_free_rate_aud_pct / PCT) ** (days / DAYS_PER_YEAR)
    if not dry_run:
        now = datetime.now(UTC).isoformat(timespec="seconds")
        for s in SLEEVES:
            book.set_units(s, tick[s], units[s])
        book.save("broker_cash_aud", cash)
        book.save("last_dist_date", last_dist)
        for t in trades:
            book.db.execute("INSERT INTO trades VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (now, price_date.isoformat(), signal_month, t["sleeve"], t["ticker"], t["side"], t["units"], t["price"], t["fill_price"],
                             t["value_aud"], t["brokerage_aud"], t["spread_cost_aud"], t["reason"]))
        for d in dists:
            book.db.execute("INSERT INTO distributions VALUES (?,?,?,?,?)", (d["ex_date"], d["ticker"], d["units"], d["per_unit"], d["cash_aud"]))
        weights = {s: (units[s] * price[s] / value if value else 0.0) for s in SLEEVES}
        book.db.execute("INSERT INTO nav VALUES (?,?,?,?,?,?,?) ON CONFLICT(price_date) DO UPDATE SET ts_utc=excluded.ts_utc, value_aud=excluded.value_aud, "
                        "broker_cash_aud=excluded.broker_cash_aud, cash_benchmark_aud=excluded.cash_benchmark_aud, weights=excluded.weights, states=excluded.states",
                        (price_date.isoformat(), now, value, cash, bench, json.dumps(weights), json.dumps(states)))
        book.commit()
    return StepResult(price_date.isoformat(), value, bench, trades, dists, states, reason, signal_month, msgs)


async def fetch_series(cfg: Config) -> dict[str, DailySeries]:
    pc = cfg.portfolio
    http = PublicHttpClient(cfg.feeds.rest_timeout_s * 3)
    cache = Path(pc.backtest.cache_dir) / "paper"
    since = int(time.time()) - pc.paper.history_days * SECONDS_PER_DAY
    try:
        raws = await asyncio.gather(*(fetch_yahoo(http, pc.sleeves[s].ticker, cache, 0.0, period1=since) for s in SLEEVES))
    finally:
        await http.aclose()
    return {pc.sleeves[s].ticker: parse_yahoo(r) for s, r in zip(SLEEVES, raws, strict=True)}


def run_paper_cli(cfg: Config, args: Any) -> int:
    from carrybot.monitor import notify

    print("carrybot portfolio: PAPER TRADING ONLY. Public prices; no orders are ever placed.", flush=True)
    series = asyncio.run(fetch_series(cfg))
    book = PaperBook(cfg.portfolio.paper.db_path)
    try:
        res = step(cfg, book, series, _today(), dry_run=args.dry_run)
    finally:
        book.close()
    for m in res.messages:
        if args.dry_run:
            print("[dry run] " + m)
        else:
            notify(cfg.monitor, "carrybot portfolio: " + m)
    print(f"{res.price_date}: paper value A${res.value_aud:,.2f}; cash benchmark A${res.cash_benchmark_aud:,.2f}"
          + (f"; monthly check for {res.signal_month}: {res.reason or 'no trade needed'}" if res.signal_month else ""))
    return 0


def run_status_cli(cfg: Config, args: Any) -> int:
    from rich.console import Console
    from rich.table import Table

    path = Path(cfg.portfolio.paper.db_path)
    if not path.exists():
        print(f"No paper portfolio yet at {path}. Start it with `carrybot portfolio paper`.")
        return 1
    book = PaperBook(path)
    try:
        navs = book.db.execute("SELECT * FROM nav ORDER BY price_date").fetchall()
        if not navs:
            print("No valuations recorded yet.")
            return 1
        last = navs[-1]
        weights, states = json.loads(last["weights"]), json.loads(last["states"])
        units = book.units()
        pc = cfg.portfolio
        policy = Policy(pc.policy.equity_pct, pc.policy.trend_filter)
        target = target_weights(policy, pc.aus_share_of_equity_pct, states)
        t = Table(title=f"Paper portfolio: {policy.name} (prices of {last['price_date']})")
        for c in ("holding", "units", "weight", "target", "trend"):
            t.add_column(c, justify="left" if c in ("holding", "trend") else "right")
        for s in SLEEVES:
            trend = "-" if s not in states else ("up: hold" if states[s] else "down: in cash")
            t.add_row(pc.sleeves[s].name, str(units[s]), f"{weights[s] * PCT:.1f}%", f"{target[s] * PCT:.1f}%", trend)
        t.add_row("broker cash", "-", f"{last['broker_cash_aud'] / last['value_aud'] * PCT:.1f}%", "0.0%", "-")
        Console().print(t)
        cap = float(book.get("capital_aud"))
        vals = [r["value_aud"] for r in navs]
        peak, dd = -math.inf, 0.0
        for v in vals:
            peak = max(peak, v)
            dd = max(dd, 1 - v / peak)
        dist = book.db.execute("SELECT COALESCE(SUM(cash_aud), 0) s FROM distributions").fetchone()["s"]
        costs = book.db.execute("SELECT COALESCE(SUM(brokerage_aud + spread_cost_aud), 0) s FROM trades").fetchone()["s"]
        print(f"Started {book.get('start_date')} with A${cap:,.0f}. Value A${last['value_aud']:,.2f} ({(last['value_aud'] / cap - 1) * PCT:+.2f}%); "
              f"cash at {cfg.benchmark.risk_free_rate_aud_pct:.2f}% would be A${last['cash_benchmark_aud']:,.2f}.")
        print(f"Worst fall from a peak so far {dd * PCT:.1f}% (tolerance {pc.backtest.drawdown_tolerance_pct:g}%). Distributions A${dist:,.2f}; "
              f"trading costs A${costs:,.2f}. Last monthly check: {book.get('last_signal_month') or 'none yet'}.")
        return 0
    finally:
        book.close()
