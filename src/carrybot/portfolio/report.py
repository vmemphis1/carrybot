"""Portfolio backtest report (HTML + markdown + JSON), in AUD."""

from __future__ import annotations

import json
import math
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np

from carrybot.config import PCT, Config
from carrybot.portfolio.backtest import PolicyRun
from carrybot.portfolio.data import SLEEVES
from carrybot.portfolio.strategy import FILTERED, strategic_weights
from carrybot.reports import svg
from carrybot.reports.daily import _f, kpi_tiles, page
from carrybot.reports.svg import esc

ROWS = [
    ("period", lambda m: f"{m['start']} to {m['end']} ({m['years']:.1f} years)"),
    ("A$ start -> value if sold", lambda m: f"20,000 -> {m['final_if_sold_aud']:,.0f}"),
    ("same money in cash (bank bills)", lambda m: f"{m['cash_final_aud']:,.0f}"),
    ("return per year", lambda m: f"{m['cagr_pct']:.2f}%"),
    ("cash per year", lambda m: f"{m['cash_cagr_pct']:.2f}%"),
    ("excess over cash per year", lambda m: f"{m['excess_pct']:+.2f} pts"),
    ("volatility per year", lambda m: f"{m['vol_pct']:.1f}%"),
    ("worst fall from a peak (month-end)", lambda m: f"{m['max_drawdown_pct']:.1f}% (low {m['max_drawdown_trough']})"),
    ("longest time below a previous peak", lambda m: f"{m['longest_underwater_months']} months"),
    ("worst 12 months", lambda m: f"{m['worst_12m_pct']:+.1f}%"),
    ("10-year windows beating cash", lambda m: "-" if not m["rolling_windows"] else f"{m['rolling_beat_cash_pct']:.0f}% of {m['rolling_windows']}"),
    ("worst / median 10-year excess", lambda m: "-" if not m["rolling_windows"] else f"{m['rolling_worst_excess_pct']:+.2f} / {m['rolling_median_excess_pct']:+.2f} pts a year"),
    ("average share allocation", lambda m: f"{m['avg_equity_weight_pct']:.0f}%"),
    ("trades per year / trading costs", lambda m: f"{m['trades_per_year']:.1f} / {m['costs_pct_per_year']:.2f}% a year"),
]


def _rows(m: dict[str, Any], capital: float) -> list[tuple[str, str]]:
    out = []
    for label, fn in ROWS:
        txt = fn(m)
        out.append((label, txt.replace("20,000", f"{capital:,.0f}")))
    return out


def _ms(month: str) -> int:
    y, m = map(int, month.split("-"))
    return int(datetime(y, m, 28, tzinfo=UTC).timestamp() * 1000)


def _curves(run: PolicyRun, cid: str, title: str, sub: str) -> str:
    xs = [_ms(m) for m in run.months]
    series = [{"name": f"portfolio: {run.policy.name}", "short": "portfolio", "color": "var(--series-1)", "points": list(zip(xs, run.value.tolist(), strict=True))},
              {"name": "cash (3-month bank bills)", "short": "cash", "color": "var(--muted-line)", "points": list(zip(xs, run.bench.tolist(), strict=True))}]
    chart = svg.line_chart(cid, title, sub, series, y_unit="AUD", include_zero=False)
    tv = svg.table_view(["month", "portfolio A$", "cash A$", "shares %"],
                        [[m, f"{v:,.0f}", f"{b:,.0f}", f"{(run.weights['aus'][k] + run.weights['glob'][k]) * PCT:.0f}"]
                         for k, (m, v, b) in enumerate(zip(run.months, run.value, run.bench, strict=True))])
    return chart + tv


def _drawdown(run: PolicyRun, cid: str, tolerance: float) -> str:
    path = np.concatenate([[run.capital], run.value])
    dd = -(1.0 - path / np.maximum.accumulate(path)) * PCT
    xs = [_ms(run.months[0])] + [_ms(m) for m in run.months]
    series = [{"name": "fall from previous peak", "short": "drawdown", "color": "var(--series-2)", "points": list(zip(xs, dd.tolist(), strict=True))},
              {"name": f"your tolerance (-{tolerance:g}%)", "short": "tolerance", "color": "var(--muted-line)",
               "points": [(xs[0], -tolerance), (xs[-1], -tolerance)]}]
    return svg.line_chart(cid, "Falls from the previous peak (month-end)", "Month-end values; intra-month lows were deeper.", series, y_unit="%")


def _shares(run: PolicyRun, cid: str) -> str:
    xs = [_ms(m) for m in run.months]
    w = (run.weights["aus"] + run.weights["glob"]) * PCT
    cash = run.weights["cash"] * PCT
    series = [{"name": "shares (VAS + VGS)", "short": "shares", "color": "var(--series-1)", "points": list(zip(xs, w.tolist(), strict=True))},
              {"name": "cash sleeve (AAA)", "short": "cash", "color": "var(--series-3)", "points": list(zip(xs, cash.tolist(), strict=True))}]
    return svg.line_chart(cid, "Allocation over time", "Share and cash weights after each month's trades; the trend filter moves share sleeves to cash.",
                          series, y_unit="%")


def _rolling(run: PolicyRun, years: int, cid: str) -> str:
    v, b = run.value, run.bench
    win = years * 12
    pts = []
    for k in range(len(v) - win):
        ex = ((v[k + win] / v[k]) ** (1 / years) - (b[k + win] / b[k]) ** (1 / years)) * PCT
        pts.append((_ms(run.months[k]), ex))
    if not pts:
        return ""
    series = [{"name": f"{years}-year excess over cash (by start month)", "short": "excess", "color": "var(--series-1)", "points": pts}]
    return svg.line_chart(cid, f"Every {years}-year holding period: return above cash, % a year",
                          f"Each point is an investor who started that month and held for {years} years. Below zero = cash won.", series, y_unit="pts")


def forward_view(cfg: Config, res: dict[str, Any]) -> tuple[str, list[str]]:
    """Today's starting point and a simple, assumption-labelled expectation for the selected mix."""
    pc, lt = cfg.portfolio, res["ds"].latest
    if not lt:
        return "", []
    w = strategic_weights(res["selected"]["policy"], pc.aus_share_of_equity_pct)
    bond_keys = [k for k in lt if k.startswith("bond_")]
    bond_yield = sum(lt[k] for k in bond_keys) / len(bond_keys) - pc.sleeves["bond"].mer_pct
    cash = lt["bills_3m"]
    lo, hi = pc.forward_equity_premium_pct
    shares = w["aus"] + w["glob"]
    ex_lo = w["bond"] * (bond_yield - cash) + shares * lo
    ex_hi = w["bond"] * (bond_yield - cash) + shares * hi
    yields = ", ".join(f"{k[5:]} government bonds {lt[k]:.2f}%" for k in bond_keys)
    html = (f"<section class='card'><h3>Starting point today</h3><p>3-month bank bills {cash:.2f}% ({lt['bills_month']}); {yields} "
            f"({lt['bonds_month']}). Bonds now pay about what cash pays, so the falling-yield gains behind much of the past result are not on offer.</p>"
            f"<p>Illustration, not a forecast: if bonds earn today's yield less fees (about {bond_yield:.2f}%) and shares earn cash plus {lo:g} to "
            f"{hi:g} points, this mix ({shares * PCT:.0f}% shares) would earn roughly <strong>{ex_lo:+.1f} to {ex_hi:+.1f} points a year over "
            f"bank bills</strong> before tax and trading costs, with years well below that. The best savings accounts pay about 0.5 to 1 point "
            f"above bank bills.</p></section>")
    md = ["## Starting point today", "", f"Bank bills {cash:.2f}%; {yields}. Illustration: about {ex_lo:+.1f} to {ex_hi:+.1f} points a year over bank "
          f"bills if shares earn cash + {lo:g}-{hi:g} points (assumption, not a forecast).", ""]
    return html, md


def hold_out_history(res: dict[str, Any]) -> list[str]:
    """Every earlier evaluation of this hold-out window, from the ledger, and what it means."""
    prior = res.get("prior") or []
    if not prior or "oos" not in res:
        return []
    cur = res["oos"]["hash"]
    cap = res["capital"]
    items = "; ".join(f"{e['recorded_utc'][:16]} UTC, {'the same rules' if e['params_hash'] == cur else 'different rules'}"
                      f" ({e.get('label') or 'hash ' + e['params_hash']}), value if sold A${e['net_pnl_aud_unwound'] + cap:,.0f}" for e in prior)
    out = [f"This hold-out window was evaluated {len(prior)} time(s) before this run: {items}."]
    if any(e["params_hash"] != cur for e in prior):
        out.append("Different rules were evaluated on these out-of-sample years before, and the change of rules was decided after seeing "
                   "that result. The years are therefore no longer an untouched test for the current rules: read this out-of-sample result as "
                   "a second look at the same history, which flatters it somewhat, not as a clean test. Only forward paper trading gives a clean one now.")
    return out


def disclosures(cfg: Config, res: dict[str, Any]) -> list[str]:
    pc, bt = cfg.portfolio, cfg.portfolio.backtest
    return [
        f"Protocol, fixed before any run: {len(res['rows'])} variants (share of {', '.join(f'{e:g}' for e in bt.equity_pct)}% x trend filter "
        f"{'/'.join(bt.trend_filter)}) run on the in-sample months only. Selected: the highest in-sample annual return among variants whose "
        f"in-sample month-end drawdown stayed within {bt.max_drawdown_select_pct:g}% (your {bt.drawdown_tolerance_pct:g}% tolerance minus headroom). "
        "Only that variant ran out-of-sample, once, recorded in the hold-out ledger.",
        "The full-history run (1986 onwards) uses the same selected rules and is shown only to give 10-year windows across many market "
        "conditions; it includes the out-of-sample years and was not used to choose anything.",
        "Change made before any out-of-sample run: the first in-sample pass used the RBA's monthly bond yields, which turned out to be monthly "
        "AVERAGES (they lag the bond ETF by about half a month). Bond returns now use daily month-end yields from 1995; before 1995 only "
        "averages exist, so 1984-94 bond moves are smoothed and slightly delayed.",
        "The in-sample years (1986-2010) were an exceptional bond market: Australian 10-year yields fell from about 13% to 5%, so bonds returned "
        "about 10% a year, as much as shares. With yields near 4-5% today, bonds cannot repeat that; a bond-heavy mix chosen on those years "
        "should be expected to earn less in the future. The same years make in-sample returns nearly flat across share levels, so the choice "
        "between neighbouring variants is close to a tie.",
        "Out-of-sample means no rule was fitted to those years, not that the years were unknown: 2010-2026 market history is public knowledge.",
        *hold_out_history(res),
        "Month-end data misses intra-month lows (for example March 2020 bottomed mid-month); real drawdowns were somewhat deeper than shown.",
        f"Stand-ins before each ETF existed: Australian shares = All Ordinaries price index + {bt.aus_proxy_dividend_yield_pct:g}% dividends "
        "(to 1996), then iShares MSCI Australia (USD, converted); global shares = Vanguard US/Europe/Pacific index funds "
        f"{bt.global_proxy_weights['us']:g}/{bt.global_proxy_weights['europe']:g}/{bt.global_proxy_weights['pacific']:g} (US only before 1990), "
        "converted to AUD; bonds = 5- and 10-year government bonds rebuilt from RBA yields (no corporate-bond spread, so slightly low); "
        "cash = RBA 3-month bank bills less AAA's fee. The tracking table shows how each stand-in compares with the real ETF where both exist.",
        f"Costs: brokerage A${pc.brokerage_aud:g} per trade, bid-ask half-spreads of {', '.join(f'{pc.sleeves[s].ticker} {pc.sleeves[s].half_spread_pct:g}%' for s in SLEEVES)}, "
        f"plus {pc.execution_slippage_pct:g}% slippage on every fill; ETF fees are inside the ETF prices (and deducted from index stand-ins). "
        f"Trades under A${pc.min_trade_aud:g} are skipped. Trades happen at the month-end close the signal was computed on; the paper trader "
        "executes the next trading day.",
        "Tax is not modelled and matters: distributions are taxable every year (Australian shares carry franking credits, which are not "
        "counted and would add to the after-tax result for most investors), and every sale realises a capital gain or loss. The trend filter "
        "sells far more often than a buy-and-hold mix, so it realises gains earlier and loses part of the 50% CGT discount on holdings under "
        "12 months. Check with a tax adviser before choosing a trend-filtered portfolio for a taxable account.",
        "The benchmark is RBA 3-month bank bills. In late 2026 the best savings accounts pay roughly 0.5-1 point above that, so the real bar "
        "is a little higher than shown.",
        "Past returns do not predict future returns. This is general information, not personal advice.",
    ]


def write_portfolio_report(cfg: Config, res: dict[str, Any], out_dir: str | None) -> Path:
    pc, bt = cfg.portfolio, cfg.portfolio.backtest
    cap = res["capital"]
    sel, sp, ds = res["selected"], res["split"], res["ds"]
    pol = sel["policy"]
    tol = bt.drawdown_tolerance_pct
    body = ("<div class='banner'><strong>Research backtest and paper trading only.</strong> A rules-based ASX ETF portfolio, checked monthly. "
            f"Rules were fixed before any run; one variant was chosen on {ds.months[sp.start_i]} to {ds.months[sp.is_end_i]} and run once on "
            f"{ds.months[sp.is_end_i]} to {ds.months[sp.end_i]}. Not a forecast, not advice.</div>")
    if "oos" in res:
        m, fm = res["oos"]["m"], res["full"]["m"]
        body += kpi_tiles([
            ("Out-of-sample return per year", f"{m['cagr_pct']:.2f}%", f"cash {m['cash_cagr_pct']:.2f}%; excess {m['excess_pct']:+.2f} pts"),
            (f"A${cap:,.0f} became (out-of-sample)", f"A${m['final_if_sold_aud']:,.0f}", f"cash: A${m['cash_final_aud']:,.0f}"),
            ("Worst fall (out-of-sample)", f"{m['max_drawdown_pct']:.1f}%", f"month-end; your tolerance {tol:g}%"),
            ("Worst 12 months (out-of-sample)", f"{m['worst_12m_pct']:+.1f}%", f"{m['longest_underwater_months']} months longest below a peak"),
            (f"{bt.rolling_years}-year windows beating cash", f"{fm['rolling_beat_cash_pct']:.0f}%",
             f"all {fm['rolling_windows']} windows since {fm['start']} (full-history run); worst {fm['rolling_worst_excess_pct']:+.2f} pts/yr"),
        ])
    w = strategic_weights(pol, pc.aus_share_of_equity_pct)
    filt = FILTERED[pol.trend_filter]
    rules = (f"<ul><li><strong>Hold</strong>: {', '.join(f'{pc.sleeves[s].name} {w[s] * PCT:.0f}%' for s in SLEEVES if w[s] > 0)}.</li>"
             + (f"<li><strong>Trend filter</strong>: at each month-end, {', '.join(pc.sleeves[s].ticker for s in filt)} "
                f"{'is' if len(filt) == 1 else 'are each'} held only while its total-return value is at or above its average of the last "
                f"{pc.trend_sma_months} month-ends; otherwise that share goes to {pc.sleeves['cash'].ticker} until it recovers.</li>" if filt else "")
             + f"<li><strong>Rebalance</strong> when a trend signal changes or any holding drifts more than {pc.rebalance_band_pct:g} points from "
             f"its target; skip trades under A${pc.min_trade_aud:g}.</li></ul>")
    flag = (" <strong>No variant met the drawdown limit in-sample; this is the one with the smallest drawdown.</strong>" if res["flagged"] else "")
    body += f"<section class='card'><h3>Selected rules: {esc(pol.name)}</h3>{rules}<p class='sub'>Chosen in-sample.{flag}</p></section>"

    head = ["variant", "return %/yr", "cash %/yr", "excess", "volatility", "worst fall", "worst 12m", f"{bt.rolling_years}y windows > cash", "trades/yr", "costs %/yr"]
    rows = []
    for r in sorted(res["rows"], key=lambda r: -r["m"]["cagr_pct"]):
        mm = r["m"]
        tag = "  [SELECTED]" if r is sel else ("" if mm["max_drawdown_pct"] <= bt.max_drawdown_select_pct else "  (fall > limit)")
        rows.append([r["name"] + tag, f"{mm['cagr_pct']:.2f}", f"{mm['cash_cagr_pct']:.2f}", f"{mm['excess_pct']:+.2f}", f"{mm['vol_pct']:.1f}%",
                     f"{mm['max_drawdown_pct']:.1f}%", f"{mm['worst_12m_pct']:+.1f}%", f"{mm['rolling_beat_cash_pct']:.0f}%", f"{mm['trades_per_year']:.1f}",
                     f"{mm['costs_pct_per_year']:.2f}"])
    body += (f"<section class='card'><h3>In-sample: every variant ({ds.months[sp.start_i]} to {ds.months[sp.is_end_i]})</h3>"
             f"<p class='sub'>Selection: highest return among variants whose worst month-end fall stayed within {bt.max_drawdown_select_pct:g}%.</p>"
             f"<div class='table-wrap'>{svg.table(head, rows)}</div></section>")

    fwd_html, fwd_md = forward_view(cfg, res)
    if "oos" in res:
        oos, full = res["oos"], res["full"]
        tbl = svg.table(["", "in-sample", "out-of-sample"],
                        [[a, b, c] for (a, b), (_, c) in zip(_rows(sel["m"], cap), _rows(oos["m"], cap), strict=True)])
        body += fwd_html
        body += (f"<h2>Out-of-sample: {esc(pol.name)}</h2><section class='card'><h3>In-sample vs out-of-sample</h3>"
                 f"<p class='sub'>Hold-out ledger: {esc(res['ledger_note'])}. Policy hash {esc(oos['hash'])}.</p><div class='table-wrap'>{tbl}</div></section>")
        body += _curves(oos["run"], "oos-curve", f"Out-of-sample: A${cap:,.0f} in the portfolio vs in cash",
                        f"{oos['m']['start']} to {oos['m']['end']}, after all trading costs and ETF fees, before tax.")
        body += _drawdown(oos["run"], "oos-dd", tol) + _shares(oos["run"], "oos-w")
        tr = oos["run"].trades[-40:]
        body += ("<section class='card'><h3>Out-of-sample trades (latest 40)</h3><div class='table-wrap'>"
                 + svg.table(["month", "ETF", "A$", "cost A$", "why"],
                             [[t["month"], pc.sleeves[t["sleeve"]].ticker, f"{t['amount_aud']:+,.0f}", f"{t['cost_aud']:.2f}", t["reason"]] for t in tr], 2)
                 + "</div></section>")
        body += (f"<h2>Full history, for information: {esc(pol.name)} since {full['m']['start']}</h2>"
                 + _curves(full["run"], "full-curve", f"A${cap:,.0f} from {full['m']['start']}: portfolio vs cash",
                           "One continuous run of the selected rules (in-sample and out-of-sample years together).")
                 + _rolling(full["run"], bt.rolling_years, "full-roll") + _drawdown(full["run"], "full-dd", tol))

    src_rows = []
    for s in SLEEVES:
        spans: dict[str, list[str]] = {}
        for mth, name in zip(ds.months[ds.first_valid:], ds.source[s][ds.first_valid:], strict=True):
            spans.setdefault(name, [mth, mth])[1] = mth
        for name, (a, b) in spans.items():
            src_rows.append([pc.sleeves[s].name, name, f"{a} to {b}"])
    chk = [[c["check"], str(c["months"]), _f(c.get("proxy_ann_pct"), 2), _f(c.get("etf_ann_pct"), 2), _f(c.get("diff_pct"), 2, True),
            _f(c.get("correlation"), 3), _f(c.get("tracking_error_pct"), 2)] for c in ds.checks]
    body += ("<h2>Data</h2><section class='card'><h3>Where each month's return comes from</h3><div class='table-wrap'>"
             + svg.table(["sleeve", "source", "months"], src_rows, 3) + "</div></section>"
             + "<section class='card'><h3>Stand-ins vs the real ETF where both exist</h3><p class='sub'>Annual returns over the overlap, "
             "correlation of monthly returns and tracking error.</p><div class='table-wrap'>"
             + svg.table(["comparison", "months", "stand-in %/yr", "ETF %/yr", "difference", "correlation", "tracking error %"], chk) + "</div></section>")
    disc = disclosures(cfg, res)
    body += "<h2>Disclosures and assumptions</h2><section class='card'><ul>" + "".join(f"<li>{esc(d)}</li>" for d in disc) + "</ul></section>"

    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    d = Path(out_dir or cfg.reports.dir)
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"portfolio-{stamp}.html"
    path.write_text(page("carrybot portfolio backtest", f"ASX ETF portfolio, {pol.name}; AUD, after costs, before tax", body), encoding="utf-8")

    md = [f"# carrybot portfolio backtest: {pol.name}", "", f"In-sample {ds.months[sp.start_i]} to {ds.months[sp.is_end_i]}; "
          f"out-of-sample {ds.months[sp.is_end_i]} to {ds.months[sp.end_i]}. A${cap:,.0f} per segment, AUD, after costs, before tax.", ""]
    if "oos" in res:
        md += ["| | in-sample | out-of-sample | full history (info) |", "|---|---|---|---|"]
        md += [f"| {a} | {b} | {c} | {d_} |" for (a, b), (_, c), (_, d_) in
               zip(_rows(sel["m"], cap), _rows(res["oos"]["m"], cap), _rows(res["full"]["m"], cap), strict=True)]
    md += ["", *fwd_md, "## In-sample variants", "", "| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
    md += ["| " + " | ".join(r) + " |" for r in rows]
    md += ["", "## Disclosures", ""] + [f"- {x}" for x in disc]
    path.with_suffix(".md").write_text("\n".join(md), encoding="utf-8")

    def clean(m: dict[str, Any]) -> dict[str, Any]:
        return {k: (float(v) if isinstance(v, (np.floating, float)) and not math.isnan(float(v)) else v) for k, v in m.items()}

    payload = {"generated_utc": datetime.now(UTC).isoformat(timespec="seconds"), "selected": pol.name, "flagged": res["flagged"],
               "split": {"in_sample": [ds.months[sp.start_i], ds.months[sp.is_end_i]], "out_of_sample": [ds.months[sp.is_end_i], ds.months[sp.end_i]]},
               "in_sample": [{"variant": r["name"], **clean(r["m"])} for r in res["rows"]],
               "out_of_sample": clean(res["oos"]["m"]) if "oos" in res else None, "full_history": clean(res["full"]["m"]) if "full" in res else None,
               "ledger_note": res.get("ledger_note"), "data_checks": [clean(c) for c in ds.checks], "disclosures": disc}
    path.with_suffix(".json").write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
    return path
