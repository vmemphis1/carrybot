"""CLI status view (rendered from the snapshot the running bot writes every few seconds)."""

from __future__ import annotations

import io
from typing import Any

from rich.console import Console, Group
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from carrybot.config import BPS, PCT, Config
from carrybot.timeutil import fmt_duration, fmt_local, fmt_utc, local_ms

STATUS_WIDTH = 112


def _f(v: Any, nd: int = 2, sign: bool = False) -> str:
    if v is None:
        return "-"
    try:
        return f"{v:+,.{nd}f}" if sign else f"{v:,.{nd}f}"
    except (TypeError, ValueError):
        return str(v)


def _pct_rate(rate: float | None) -> str:
    """Funding rate (decimal per interval) as the exchange shows it: percent, 4 dp."""
    return "-" if rate is None else f"{rate * PCT:+.4f}%"


def _kv(rows: list[tuple[str, str]]) -> Table:
    t = Table.grid(padding=(0, 2))
    t.add_column(style="dim", no_wrap=True)
    t.add_column(no_wrap=False)
    for k, v in rows:
        t.add_row(k, v)
    return t


def render_status(s: dict[str, Any], cfg: Config, now_local_ms: int | None = None) -> str:
    now_local_ms = now_local_ms if now_local_ms is not None else local_ms()
    tz = cfg.reports.timezone
    parts: list[Any] = []
    age_s = (now_local_ms - s["ts_ms"]) / 1000 if s.get("ts_ms") else None
    halted = s.get("halted")
    head = Text()
    head.append("PAPER TRADING - simulation only, no orders are sent\n", style="bold")
    head.append(f"snapshot {fmt_local(s.get('ts_ms'), tz)}  (age {fmt_duration(age_s) if age_s is not None else 'n/a'})   venue {s.get('venue')}\n")
    state = "HALTED (kill switch): " + str(s.get("halt_reason")) if halted else ("IN POSITION" if s.get("perp", {}).get("qty") else "FLAT")
    head.append(f"state  {state}", style="bold red" if halted else "bold")
    if s.get("strategy", {}).get("pending_exit"):
        head.append("   (exit scheduled just after the funding timestamp)")
    parts.append(head)

    ages = s.get("feed_ages_s", {})
    fresh = "OK" if s.get("fresh") else "STALE - no decisions: " + "; ".join(s.get("stale_reasons", []))
    data_rows = [("data", fresh), ("feed ages", "  ".join(f"{k} {v:.1f}s" if v != float('inf') else f"{k} never" for k, v in ages.items())),
                 ("clock", f"offset {_f(s.get('clock_offset_ms'), 0)} ms, rtt {_f(s.get('clock_rtt_ms'), 0)} ms")]
    parts.append(Panel(_kv(data_rows), title="data", title_align="left"))

    if "spot" in s:
        sp, pp, nd = s["spot"], s["perp"], s["net_delta"]
        legs = Table(box=None, padding=(0, 2))
        for col in ("leg", "quantity (BTC)", "entry / ref", "price", "value / uPnL (USDT)", "wallet (USDT)"):
            legs.add_column(col, justify="right" if col != "leg" else "left")
        legs.add_row("spot long", _f(sp["btc"], 5), "-", f"mid {_f(sp['mid'])}", _f(sp["btc"] * sp["mid"]), _f(sp["usdt"]))
        legs.add_row("perp short", _f(pp["qty"], 3), _f(pp["entry"]), f"mark {_f(pp['mark'])}", _f(pp["upnl_usdt"], 2, True), _f(pp["wallet_usdt"]))
        net = f"{_f(nd['btc'], 5, True)} BTC = {_f(nd['usdt'], 2, True)} USDT ({_f(nd['pct_of_notional'], 2, True)}% of notional; rebalance beyond {nd['threshold_pct']}%)"
        rows = [("net delta", net), ("basis", f"{_f(s.get('basis_pct'), 4, True)}% (perp mid vs spot mid)")]
        m = s.get("margin")
        if m:
            liq = f"{_f(m['liq_price'])} ({_f(m['liq_distance_pct'], 1)}% away)" if m.get("liq_price") else "none (fully collateralised)"
            rows.append(("margin", f"ratio {_f(m['ratio_pct'], 2)}%   balance {_f(m['margin_balance'])} USDT   maintenance {_f(m['maintenance'])}   liq. price {liq}   {m['leverage']}x"))
        parts.append(Panel(Group(legs, _kv(rows)), title="position", title_align="left"))

        fu = s["funding"]
        nxt = fu["next_funding_time_ms"]
        to_go = (nxt - s["ts_ms"]) / 1000
        frows = [
            ("next funding", f"{fmt_utc(nxt)}  /  {fmt_local(nxt, tz)}  (in {fmt_duration(to_go)})"),
            ("predicted rate", f"{_pct_rate(fu['predicted_rate'])} per interval (live, not yet settled)"),
            ("trailing mean", f"{_pct_rate(fu['trailing_mean'])} over last {fu['trailing_n']} settled"),
            ("expected (conservative)", f"{_pct_rate(fu['expected_rate'])}  = min(predicted, trailing) x haircut {cfg.strategy.haircut}"),
        ]
        parts.append(Panel(_kv(frows), title="funding", title_align="left"))

        pn = s["pnl_usdt"]
        fx = s.get("aud", {}).get("fx_mid")
        def aud(x):
            return f"{_f(x * fx, 2, True)} AUD" if fx and x is not None else "- AUD"
        costs_detail = (f"fees spot {_f(pn['fees_spot'])} + perp {_f(pn['fees_perp'])}, spread/impact {_f(pn['spread_impact'])}, "
                        f"latency {_f(pn['latency'])} (of which leg risk {_f(pn['leg_risk'], 2, True)}), transfers {_f(pn['transfer_fees'])}")
        prow = [
            ("cumulative funding", f"{_f(pn['funding'], 2, True)} USDT   ({aud(pn['funding'])})"),
            ("cumulative costs", f"{_f(-pn['costs'], 2, True)} USDT   ({aud(-pn['costs'])})   [{costs_detail}]"),
            ("basis / delta P&L", f"{_f(pn['basis'], 2, True)} / {_f(pn['delta'], 2, True)} USDT (unrealised spread moves, separate from funding)"),
            ("strategy P&L", f"{_f(pn['total'], 2, True)} USDT on {_f(pn['initial'])} USDT  ({_f(pn['total'] / pn['initial'] * BPS, 1, True)} bps)"),
        ]
        a = s.get("aud")
        if a:
            prow += [
                ("net P&L (AUD, MTM)", f"{_f(a['net_pnl_aud_mtm'], 2, True)} AUD  = strategy {_f(a['strategy_pnl_aud'], 2, True)} + FX translation {_f(a['fx_translation_aud'], 2, True)} - on-ramp {_f(a['onramp_cost_aud'])}"),
                ("net P&L if unwound now", f"{_f(a['net_pnl_aud_if_unwound'], 2, True)} AUD  (after exit trades + off-ramp {_f(a['est_exit_costs_aud'])} AUD)"),
                ("vs cash @ {:.2f}%".format(cfg.benchmark.risk_free_rate_aud_pct), f"cash would have earned {_f(a['risk_free_aud'], 2, True)} AUD  ->  EXCESS {_f(a['excess_vs_cash_aud'], 2, True)} AUD"),
                ("AUD/USDT", f"{_f(fx, 4)} (median of {', '.join(s.get('programme', {}).get('fx_providers', []) or [])})" + ("" if s.get("fx_fresh") else "  [STALE]")),
            ]
        parts.append(Panel(_kv(prow), title="P&L", title_align="left"))
    else:
        parts.append(Text("no market view yet (waiting for fresh books / mark price / FX)"))

    buf = io.StringIO()
    console = Console(file=buf, width=STATUS_WIDTH, force_terminal=False, color_system=None)
    console.print(Panel(Group(*parts), title="carrybot status", title_align="left"))
    return buf.getvalue()
