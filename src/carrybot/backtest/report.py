"""Backtest report: same reliability/cost sections as the live daily report."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from carrybot.backtest.engine import SegmentResult
from carrybot.backtest.split import Split
from carrybot.config import Config
from carrybot.reliability.metrics import reliability_report
from carrybot.reports import svg
from carrybot.reports.daily import (
    _f,
    _pct,
    cost_section,
    equity_sections,
    funding_rate_chart,
    kpi_tiles,
    page,
    reliability_sections,
    round_trip_section,
)
from carrybot.reports.svg import esc
from carrybot.timeutil import fmt_utc

SUMMARY_ROWS = [
    ("period", lambda s: f"{fmt_utc(s['start'])[:10]} to {fmt_utc(s['end'])[:10]}"),
    ("days", lambda s: f"{s['days']:,.0f}"),
    ("funding intervals", lambda s: f"{s['funding_intervals']:,}"),
    ("time in market", lambda s: f"{s['time_in_market_pct']:.1f}%"),
    ("round trips", lambda s: str(s["round_trips"])),
    ("funding received (USDT)", lambda s: _f(s["funding_usdt"], 2, True)),
    ("trading fees (USDT)", lambda s: _f(-s["fees_usdt"], 2, True)),
    ("slippage + latency (USDT)", lambda s: _f(-s["slippage_usdt"], 2, True)),
    ("of which leg risk (USDT)", lambda s: _f(-s["leg_risk_usdt"], 2, True)),
    ("basis P&L (USDT)", lambda s: _f(s["basis_pnl_usdt"], 2, True)),
    ("strategy P&L (USDT)", lambda s: _f(s["strategy_pnl_usdt"], 2, True)),
    ("net P&L if unwound (AUD)", lambda s: _f(s["net_pnl_aud_unwound"], 2, True)),
    ("cash at today's rate, constant (AUD)", lambda s: _f(s["risk_free_aud"], 2, True)),
    ("of which FX translation (AUD)", lambda s: _f(s["fx_translation_aud"], 2, True)),
    ("excess vs cash (AUD)", lambda s: _f(s["excess_vs_cash_aud"], 2, True)),
    ("excess vs cash, ex-FX (AUD)", lambda s: _f(s["excess_vs_cash_ex_fx_aud"], 2, True)),
    ("cash at the RBA rate of the day (AUD)", lambda s: _f(s["risk_free_hist_aud"], 2, True)),
    ("excess vs that cash (AUD)", lambda s: _f(s["excess_vs_hist_cash_aud"], 2, True)),
    ("excess vs that cash, ex-FX (AUD)", lambda s: _f(s["excess_vs_hist_cash_ex_fx_aud"], 2, True)),
    ("annualised return (AUD)", lambda s: f"{s['annualised_return_aud_pct']:.2f}% vs cash {s['risk_free_rate_pct']:.2f}%"),
    ("max drawdown, strategy (AUD)", lambda s: _f(s["max_drawdown_strategy_aud"])),
    ("AUD/USDT start to end", lambda s: f"{s['fx_start']:.4f} to {s['fx_end']:.4f}"),
    ("kill switches / liquidations", lambda s: f"{s['count_kills']} / {s['count_liquidations']}"),
    ("top-ups / deleverages", lambda s: f"{s['count_topups']} / {s['count_deleverages']}"),
    ("decisions skipped (stale data)", lambda s: str(s["count_missed_decisions"])),
    ("minutes with mark price proxied", lambda s: f"{s['count_mark_proxied_minutes']:,}"),
    ("exit reasons", lambda s: "; ".join(f"{k} x{v}" for k, v in s["exit_reasons"].items()) or "-"),
]


def write_backtest_report(cfg: Config, split: Split, results: list[SegmentResult], acc: dict[str, Any], ledger_note: str,
                          fx_cov: tuple[str | None, str | None, int], out_dir: str | None) -> Path:
    bt = cfg.backtest
    oos = next((r for r in results if r.name == "out-of-sample"), None)
    main = oos or results[0]
    rel_main = main.summary.get("_reliability") or reliability_report(main.db, cfg.reliability)
    s = main.summary
    names = [r.name for r in results]
    table = svg.table(["", *names], [[label, *(fn(r.summary) for r in results)] for label, fn in SUMMARY_ROWS])
    banner = (
        "<div class='banner'><strong>Historical sanity check, not a forecast.</strong> "
        f"Split decided before any result was seen: in-sample {split.fraction:.0%} "
        f"({esc(fmt_utc(split.start_ms))} to {esc(fmt_utc(split.split_ms))}, {split.n_is:,} intervals) is the only period parameters may be chosen on; "
        f"out-of-sample {1 - split.fraction:.0%} ({esc(fmt_utc(split.split_ms))} to {esc(fmt_utc(split.end_ms))}, {split.n_oos:,} intervals) is reported, never tuned. "
        f"Hold-out ledger: {esc(ledger_note)}.</div>"
    )
    rf = cfg.benchmark.risk_free_rate_aud_pct
    tiles = kpi_tiles([
        (f"{main.name}: net P&L if unwound", f"{_f(s['net_pnl_aud_unwound'], 2, True)} AUD", f"on {s['start_capital_aud']:,.0f} AUD over {s['days']:,.0f} days"),
        (f"{main.name}: excess vs cash", f"{_f(s['excess_vs_cash_aud'], 2, True)} AUD", f"ex-FX {_f(s['excess_vs_cash_ex_fx_aud'], 2, True)} AUD; cash earned {_f(s['risk_free_aud'], 2, True)}"),
        ("annualised (AUD)", f"{s['annualised_return_aud_pct']:.2f}%", f"vs {rf:.2f}% cash"),
        ("time in market", f"{s['time_in_market_pct']:.1f}%", f"{s['round_trips']} round trips"),
        ("holding-period hit rate", _pct(rel_main["horizon_net"]["summary"]["hit_rate"]), f"n={rel_main['horizon_net']['summary']['n']} realised 21-day predictions"),
        ("entry-decision hit rate", _pct(rel_main["horizon_net_entries"]["hit_rate"]), f"n={rel_main['horizon_net_entries']['n']} entries"),
    ])
    fx_from, fx_to, backfilled = fx_cov
    assumptions = [
        f"Fills: no historical order books exist, so every fill pays an assumed half-spread (spot {bt.assumed_half_spread_bps_spot} bps, perp {bt.assumed_half_spread_bps_perp} bps) plus {bt.extra_slippage_bps} bps extra slippage around the 1-minute bar price; the second leg of each two-leg trade also pays {bt.leg_risk_bps} bps of leg risk. The live paper bot measures real book-walk slippage; compare the two before trusting either.",
        f"Fees: today's configured schedule (spot {cfg.fees.spot_taker_fee_pct}% / perp {cfg.fees.perp_taker_fee_pct}% taker) is applied to the whole history.",
        f"Predicted funding at each decision is reconstructed from 1-minute premium-index klines with Binance's formula, using only minutes before the decision. "
        f"Against the settled rates it is off by {acc['at_decision_mae_bps']:.3f} bps on average at decision time (sign agreement {acc['at_decision_sign_match']:.1%}).",
        "Funding is credited only at each settlement with the settled rate, on the position held at the timestamp, at that minute's mark price.",
        f"AUD: BTC Markets USDT-AUD daily closes ({fx_from} to {fx_to}); {backfilled} day(s) before that use the earliest close. Conversions add a {bt.fx_assumed_half_spread_pct}% half-spread, the {cfg.fx.conversion_fee_pct}% fee and transfer fees.",
        "Margin checks use each minute's highest mark price (worst case for the short). Missing mark-price days in Binance's archive fall back to the perp price (counted above).",
        f"After a kill switch the backtest stays flat for {bt.kill_cooldown_intervals} funding intervals, standing in for a human review.",
        "Each segment starts flat with fresh capital; a position open at the end is valued as if unwound (exit trades and AUD off-ramp included).",
        "Holding-period predictions whose 21-day window runs past a segment's end are not scored (that would peek across the split).",
    ]
    body = (
        banner + tiles
        + f"<section class='card'><h3>Results by segment</h3><p class='sub'>Only the out-of-sample column is evidence.</p><div class='table-wrap'>{table}</div></section>"
        + "<h2>Assumptions</h2><section class='card'><ul>" + "".join(f"<li>{esc(a)}</li>" for a in assumptions) + "</ul></section>"
    )
    for r in sorted(results, key=lambda r: r.name != "out-of-sample"):
        rel = r.summary.get("_reliability") or reliability_report(r.db, cfg.reliability)
        eq = r.db.query("SELECT * FROM equity ORDER BY ts_ms")
        iv = r.db.query("SELECT * FROM interval_predictions ORDER BY funding_time_ms")
        rts = r.db.query("SELECT * FROM round_trips WHERE status='closed' ORDER BY entry_ts_ms")
        kills = [e for e in r.events if e["kind"] in ("kill_switch", "liquidation", "forced_deleverage")]
        kill_html = "".join(f"<li>{esc(fmt_utc(e.get('ts_ms')))}: {esc(e['kind'])}: {esc(e['message'])}</li>" for e in kills) or "<li>none</li>"
        prefix = "oos" if r.name == "out-of-sample" else "is"
        section = (
            f"<h2>{esc(r.name.upper())}</h2>"
            + equity_sections(prefix, eq, r.summary["start_capital_aud"], rf, r.summary["initial_usdt"], r.summary["fx_start"],
                              cash_key="risk_free_hist_aud", cash_label="cash at the RBA rate of the day")
            + reliability_sections(rel, prefix)
            + funding_rate_chart(prefix, iv)
            + cost_section(rel["costs"])
            + round_trip_section(rts)
            + f"<section class='card'><h3>Kill switches and forced actions</h3><ul>{kill_html}</ul></section>"
        )
        body += section if r.name == "out-of-sample" else f"<details><summary><strong>In-sample details</strong> (for parameter choice only)</summary>{section}</details>"
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    d = Path(out_dir or cfg.reports.dir)
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"backtest-{stamp}.html"
    path.write_text(page("carrybot backtest", f"BTCUSDT delta-neutral funding carry; parameter hash {cfg.strategy_params_hash()}", body), encoding="utf-8")
    md = ["# carrybot backtest", "", f"Split: in-sample {fmt_utc(split.start_ms)} to {fmt_utc(split.split_ms)} ({split.n_is} intervals); "
          f"out-of-sample {fmt_utc(split.split_ms)} to {fmt_utc(split.end_ms)} ({split.n_oos} intervals).", "",
          "| | " + " | ".join(names) + " |", "|---|" + "---|" * len(names)]
    md += ["| " + label + " | " + " | ".join(fn(r.summary) for r in results) + " |" for label, fn in SUMMARY_ROWS]
    md += ["", "## Assumptions", ""] + [f"- {a}" for a in assumptions]
    path.with_suffix(".md").write_text("\n".join(md), encoding="utf-8")
    summaries = [{k: v for k, v in r.summary.items() if not k.startswith("_")} for r in results]
    path.with_suffix(".json").write_text(json.dumps({"split": split.__dict__, "reconstruction": acc, "segments": summaries}, indent=2, default=str), encoding="utf-8")
    return path
