"""Study report (HTML + markdown + JSON): idea 2 levers chosen in-sample, idea 1
as a separate module, per symbol; one out-of-sample run per symbol/module."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from carrybot.backtest.split import HoldoutLedger
from carrybot.backtest.study import StudyCell, lever_effects
from carrybot.config import PCT, Config
from carrybot.reliability.metrics import reliability_report
from carrybot.reports import svg
from carrybot.reports.daily import _f, _pct, equity_sections, kpi_tiles, page, reliability_sections, round_trip_section
from carrybot.reports.svg import esc
from carrybot.timeutil import DAYS_PER_YEAR, fmt_utc

MODULE_NAME = {"carry": "funding carry (idea 2 levers)", "basis": "quarterly basis (idea 1)"}
BASELINE = ("vip0_taker", 1.0, "usdt")  # the original bot's settings, for in-sample comparison

STUDY_ROWS = [
    ("period", lambda s: f"{fmt_utc(s['start'])[:10]} to {fmt_utc(s['end'])[:10]}"),
    ("days", lambda s: f"{s['days']:,.0f}"),
    ("time in market", lambda s: f"{s['time_in_market_pct']:.1f}%"),
    ("round trips", lambda s: str(s["round_trips"])),
    ("funding received (USDT)", lambda s: _f(s["funding_usdt"], 2, True)),
    ("basis P&L: futures vs spot (USDT)", lambda s: _f(s["basis_pnl_usdt"], 2, True)),
    ("trading fees (USDT)", lambda s: _f(-s["fees_usdt"], 2, True)),
    ("slippage + latency (USDT)", lambda s: _f(-s["slippage_usdt"], 2, True)),
    ("of which leg risk (USDT)", lambda s: _f(-s["leg_risk_usdt"], 2, True)),
    ("strategy P&L (USDT)", lambda s: _f(s["strategy_pnl_usdt"], 2, True)),
    ("AUD<->USDT conversion costs (AUD)", lambda s: _f(-s["conversion_costs_aud"], 2, True)),
    ("interest on idle AUD (AUD)", lambda s: _f(s["aud_interest_aud"], 2, True)),
    ("net P&L if unwound to AUD (AUD)", lambda s: _f(s["net_pnl_aud_unwound"], 2, True)),
    ("cash at the RBA rate of the day (AUD)", lambda s: _f(s["risk_free_hist_aud"], 2, True)),
    ("excess vs that cash (AUD)", lambda s: _f(s["excess_vs_hist_cash_aud"], 2, True)),
    ("AUD/USDT move on USDT held (AUD)", lambda s: _f(s["fx_translation_aud"], 2, True)),
    ("excess vs cash, ex-FX (AUD)", lambda s: _f(s["excess_vs_hist_cash_ex_fx_aud"], 2, True)),
    ("excess vs cash, ex-FX (% of capital per year)", lambda s: _f(ann_excess_pct(s), 2, True) + "%"),
    ("annualised return (AUD)", lambda s: f"{s['annualised_return_aud_pct']:.2f}%"),
    ("max drawdown, strategy (AUD)", lambda s: _f(s["max_drawdown_strategy_aud"])),
    ("AUD/USDT start to end", lambda s: f"{s['fx_start']:.4f} to {s['fx_end']:.4f}"),
    ("kill switches / liquidations", lambda s: f"{s['count_kills']} / {s['count_liquidations']}"),
    ("top-ups / deleverages", lambda s: f"{s['count_topups']} / {s['count_deleverages']}"),
    ("maker fills / maker timeouts", lambda s: f"{s.get('count_maker_fills', 0)} / {s.get('count_maker_timeouts', 0)}"),
    ("deliveries / rolls", lambda s: f"{s.get('count_deliveries', 0)} / {s.get('count_rolls', 0)}" if s["module"] == "basis" else "-"),
    ("open position at end", lambda s: "yes (valued as if unwound)" if s["open_at_end"] else "no"),
    ("exit reasons", lambda s: group_reasons(s["exit_reasons"])),
]


def group_reasons(reasons: dict[str, int]) -> str:
    """Merge exit reasons that differ only in their numbers ("forward carry 15.79 < ...")."""
    merged: dict[str, int] = {}
    for k, n in reasons.items():
        key = " ".join(re.sub(r"[-+]?\d[\d,]*\.\d+\s*(USDT|%)?", "", k).split()) or k  # decimals only: keeps "3" and contract names
        merged[key] = merged.get(key, 0) + n
    return "; ".join(f"{k} x{n}" for k, n in sorted(merged.items(), key=lambda kv: -kv[1])) or "-"


def ann_excess_pct(s: dict[str, Any]) -> float:
    years = s["days"] / DAYS_PER_YEAR
    if years <= 0 or not s["start_capital_aud"]:
        return float("nan")
    return s["excess_vs_hist_cash_ex_fx_aud"] / s["start_capital_aud"] / years * PCT


def _hit(rel: dict[str, Any], module: str) -> tuple[float | None, int]:
    src = rel.get("horizon") if module == "carry" else rel.get("trades")
    return (src or {}).get("hit_rate"), (src or {}).get("n", 0)


def _label(c: StudyCell) -> str:
    return f"{c.symbol} {c.module}"


def _is_table(c: StudyCell, metric: str) -> str:
    head = ["variant", "excess ex-FX AUD", "ex-FX %/yr", "net if unwound AUD", "RBA cash AUD", "in market", "trips", "gross carry USDT",
            "trading costs USDT", "AUD conv. AUD", "AUD interest AUD", "max DD AUD", "liq.", "kills", "hit rate"]
    rows = []
    for r in sorted(c.is_rows, key=lambda r: r["summary"][metric], reverse=True):
        s = r["summary"]
        hit, n = _hit(r["reliability"], c.module)
        name = r["variant"] + ("  [SELECTED]" if c.selected and r["variant"] == c.selected["variant"] else "")
        name += "  [baseline]" if (r["fee"], r["leverage"], r["idle"]) == BASELINE else ""
        rows.append([name, _f(s[metric], 0, True), _f(ann_excess_pct(s), 2, True), _f(s["net_pnl_aud_unwound"], 0, True), _f(s["risk_free_hist_aud"], 0, True),
                     f"{s['time_in_market_pct']:.1f}%", s["round_trips"], _f(s["funding_usdt"] + s["basis_pnl_usdt"], 0, True),
                     _f(-(s["fees_usdt"] + s["slippage_usdt"]), 0, True), _f(-s["conversion_costs_aud"], 0, True), _f(s["aud_interest_aud"], 0, True),
                     _f(s["max_drawdown_strategy_aud"], 0), s["count_liquidations"], s["count_kills"], f"{_pct(hit)} (n={n})"])
    return svg.table(head, rows)


def _lever_table(c: StudyCell, metric: str) -> str:
    rows = [[e["lever"], e["n_pairs"], _f(e["mean_change_aud"], 0, True), _f(e["min_change_aud"], 0, True), _f(e["max_change_aud"], 0, True),
             f"{e['helped']} of {e['n_pairs']}"] for e in lever_effects(c.is_rows, metric)]
    return svg.table(["lever (one changed, others held fixed)", "pairs", "mean change AUD", "worst", "best", "helped in"], rows)


def _curve_series(curve: list, name: str, color: str, short: str) -> dict[str, Any]:
    return {"name": name, "short": short, "color": color, "points": [(t, net) for t, net, _cash, _fx in curve]}


def _is_chart(c: StudyCell) -> str:
    base = next((r for r in c.is_rows if (r["fee"], r["leverage"], r["idle"]) == BASELINE), None)
    series = []
    if c.selected:
        series.append(_curve_series(c.selected["curve"], f"selected: {c.selected['variant']}", "var(--series-1)", "selected"))
    if base and (not c.selected or base["variant"] != c.selected["variant"]):
        series.append(_curve_series(base["curve"], f"baseline: {base['variant']}", "var(--series-2)", "baseline"))
    ref = c.selected or base
    if ref:
        series.append({"name": "cash at the RBA rate of the day", "short": "cash", "color": "var(--muted-line)",
                       "points": [(t, cash) for t, _n, cash, _fx in ref["curve"]]})
    return svg.line_chart(f"is-{c.profile}-{c.module}", f"In-sample: {c.symbol} {MODULE_NAME[c.module]}",
                          "Net P&L if unwound to AUD (all costs and FX) for the selected variant and the original settings, against cash.",
                          series, y_unit="AUD")


def _oos_symbol_chart(profile: str, cells: list[StudyCell]) -> str:
    colors = {"carry": "var(--series-1)", "basis": "var(--series-3)"}
    series, cash = [], None
    for c in cells:
        if c.oos:
            series.append(_curve_series(c.oos["curve"], f"{c.module}: {c.selected['variant']}", colors[c.module], c.module))
            cash = cash or [(t, ch) for t, _n, ch, _fx in c.oos["curve"]]
    if not series:
        return ""
    series.append({"name": "cash at the RBA rate of the day", "short": "cash", "color": "var(--muted-line)", "points": cash})
    sym = cells[0].symbol
    return svg.line_chart(f"oos-{profile}", f"Out-of-sample: {sym}, net P&L if unwound vs cash (AUD)",
                          "One run of each module's in-sample-selected variant. Above the grey line = beat AUD cash. While capital sits in USDT, "
                          "most of the day-to-day movement is the AUD/USDT rate; each section below also shows the line without it.", series, y_unit="AUD")


def _basis_trades(res, cfg: Config) -> str:
    rts = res.db.query("SELECT * FROM round_trips WHERE status='closed' ORDER BY entry_ts_ms")
    if not rts:
        return ""
    rows = []
    for r in rts:
        d = json.loads(r["data"]) if isinstance(r.get("data"), str) else (r.get("data") or {})
        rows.append([fmt_utc(r["entry_ts_ms"])[:16], d.get("contract", "-"), f"{d.get('days', 0):.0f}", _f(d.get("basis_pct"), 2, True) + "%",
                     _f(d.get("annual_yield_pct"), 2, True) + "%", _f(r["pred_net_horizon_usdt"], 2, True), _f(r["realised_net_usdt"], 2, True),
                     _f((r["realised_net_usdt"] or 0) - (r["pred_net_horizon_usdt"] or 0), 2, True), r["exit_reason"] or ""])
    head = ["entry (UTC)", "contract", "days", "entry basis", "locked-in yield/yr", "predicted net USDT", "realised net USDT", "realised - predicted", "exit"]
    return (f"<section class='card'><h3>Basis trades: locked-in (predicted) vs realised</h3><p class='sub'>Predicted net = entry basis minus estimated "
            f"entry, settlement and exit costs. Realised differs through actual fills, the delivery-price average and early exits.</p>"
            f"<div class='table-wrap'>{svg.table(head, rows, 2)}</div></section>")


def _oos_section(c: StudyCell, cfg: Config) -> str:
    res, vcfg = c.oos_result, c.oos_cfg
    s = c.oos["summary"]
    table = svg.table(["", "in-sample (selected)", "out-of-sample"],
                      [[label, fn(c.selected["summary"]), fn(s)] for label, fn in STUDY_ROWS])
    eq = res.db.query("SELECT * FROM equity ORDER BY ts_ms")
    prefix = f"oos-{c.profile}-{c.module}"
    out = (f"<section class='card'><h3>Selected variant: in-sample vs out-of-sample</h3><p class='sub'>Hold-out ledger: {esc(c.ledger_note)}. "
           f"Parameter hash {esc(c.oos['params_hash'])}.</p><div class='table-wrap'>{table}</div></section>"
           + equity_sections(prefix, eq, s["start_capital_aud"], vcfg.benchmark.risk_free_rate_aud_pct, s["initial_usdt"], s["fx_start"],
                             cash_key="risk_free_hist_aud", cash_label="cash at the RBA rate of the day"))
    if c.module == "carry":
        out += reliability_sections(reliability_report(res.db, vcfg.reliability), prefix)
        out += round_trip_section(res.db.query("SELECT * FROM round_trips WHERE status='closed' ORDER BY entry_ts_ms"))
    else:
        out += _basis_trades(res, vcfg)
    kills = [e for e in res.events if e["kind"] in ("kill_switch", "liquidation", "forced_deleverage")]
    out += ("<section class='card'><h3>Kill switches and forced actions (out-of-sample)</h3><ul>"
            + ("".join(f"<li>{esc(fmt_utc(e.get('ts_ms')))}: {esc(e['kind'])}: {esc(e['message'])}</li>" for e in kills) or "<li>none</li>")
            + "</ul></section>")
    return out


def disclosures(base: Config, cells: list[StudyCell], prior: list[dict[str, Any]]) -> list[str]:
    st, bt = base.study, base.backtest
    n_is = sum(len(c.is_rows) for c in cells)
    out = [
        f"Protocol, fixed before any run: {len(st.fee_scenarios)} fee/execution scenarios x {len(st.leverage)} leverage levels x "
        f"{len(st.idle_capital)} idle-capital modes = {len(st.fee_scenarios) * len(st.leverage) * len(st.idle_capital)} variants per symbol and module, "
        f"run on the in-sample {bt.in_sample_fraction:.0%} only. The variant with the highest '{st.selection_metric}' (excess over cash at the RBA "
        "rate of the day, AUD/USDT move removed) was selected; variants with a simulated liquidation were excluded; ties go to the lower drawdown. "
        "Only that variant was run out-of-sample, once, and logged in the hold-out ledger.",
        f"Multiple testing: {n_is} in-sample runs fed the selections, so each selected variant's in-sample result is the best of "
        f"{len(st.fee_scenarios) * len(st.leverage) * len(st.idle_capital)} and flatters it; expect it to be worse out-of-sample. "
        "Picking whichever symbol or module looks best out-of-sample would be selection on the hold-out: treat the out-of-sample row of each as "
        "one estimate, not as a ranking contest.",
    ]
    if prior:
        p = prior[0]
        out.append(f"BTC hold-out already seen: the BTCUSDT carry hold-out window was evaluated {len(prior)} time(s) before this study with the original "
                   f"settings (net if unwound {_f(p.get('net_pnl_aud_unwound'), 0, True)} AUD; excess vs the constant-rate cash benchmark "
                   f"{_f(p.get('excess_vs_cash_aud'), 0, True)} AUD). Those results were discussed before idea 2 was proposed, so the BTC carry out-of-sample "
                   "number here is not a clean hold-out, and the BTC basis module runs on a period whose market history had already been looked at.")
    out.append(
        "Changes made after the first in-sample pass of this study (all found on in-sample runs, before any out-of-sample run): "
        "(1) the drawdown kill switch kept its old peak after a reset, so it re-fired on every re-entry and the backtest churned in and out "
        "(the live bot's reset-kill had the same flaw); it now re-arms from the equity at the reset. (2) Forced deleverages restored margin only "
        "to the trigger level, so they re-fired on the next small move, in orders below the exchange minimum; they now restore the same "
        f"{base.margin.topup_target_liquidation_distance_pct:g} % liquidation buffer as a top-up and respect the minimum order. (3) The basis module had "
        "inherited kill rules designed for the perpetual (a 1.5 % premium limit, a mark-to-market drawdown, flatten on stale data, and minutes "
        "without trades in the thin quarterly counted as stale), which forced sound hold-to-delivery trades out at a loss; it now has its own "
        f"premium limit ({base.basis.max_basis_widening_pct:g} points), measures drawdown on the value locked in at delivery, uses the contract's mark "
        "price in minutes without trades, and pauses instead of flattening while data is stale. The funding carry keeps its original stale-data "
        "rule; in-sample, most of its kill-switch exits were flattens after exchange maintenance windows. The BTC carry hold-out evaluations "
        "recorded before this study used the code before these fixes.")
    out += [
        "Every out-of-sample period covers years whose market history is public knowledge (including to whoever designed the levers). "
        "Out-of-sample here means no parameter was fitted to it, not that the period was unknown.",
        "SOL: Binance lists no USDⓈ-M quarterly futures for SOL, so idea 1 is untested for SOL on this venue.",
    ]
    for c in cells:
        if c.module == "basis" and c.available and c.first_contract_ms and c.split and c.first_contract_ms > c.split.start_ms:
            out.append(f"{c.symbol} basis: the first quarterly contract with archived data starts {fmt_utc(c.first_contract_ms)[:10]}; "
                       "before that the module had nothing to trade and sat in cash (USDT or AUD per variant).")
    out += [
        "AUD/USDT effect: 'ex-FX' removes the AUD/USDT move on the USDT actually held, day by day. The first backtest report removed the move on the "
        "whole starting capital instead; with idle capital in AUD only the deployed part is exposed, so the new definition is the fair one for comparing the two.",
        f"Maker execution (bnb_perp_maker): the futures leg rests at mid plus the assumed half-spread and fills only if a 1-minute bar trades "
        f"{base.execution.maker_trade_through_bps} bps THROUGH it within {base.execution.maker_timeout_minutes} minutes, else crosses as taker; the spot hedge "
        "is then taken at the proportional spot price plus leg risk. Queue position and partial fills are not modelled, and the bar-based fill test "
        "cannot see adverse selection inside the minute, so treat maker savings as an upper bound until the live paper bot measures them.",
        f"Idle capital in AUD: earns the RBA cash rate of the day (an upper bound for an at-call account), pays the AUD->USDT and USDT->AUD conversion costs "
        f"on every entry and exit (FX half-spread {bt.fx_assumed_half_spread_pct}% + fee {base.fx.conversion_fee_pct}%), and waits "
        f"{base.programme.idle_aud_transfer_delay_minutes:g} minutes for the transfer before trading.",
        "Fees in BNB: BNB price risk on the small BNB balance and the need to top it up are not modelled.",
        f"Quarterly futures: the settlement price is proxied by the 30-minute average of Binance spot (Binance uses a multi-exchange index sampled every "
        f"second), the settlement fee is charged at the futures taker rate, and the contract's book is assumed {base.basis.assumed_half_spread_bps_future} bps "
        "half-spread for BTC (wider for ETH) plus the usual extra slippage. No historical quarterly order books exist.",
        "2x leverage: modelled with Binance's tiered maintenance margin, top-ups from the spot wallet and forced deleverage. Exchange-side events "
        "(auto-deleveraging, outages, withdrawal freezes, insolvency) are not modelled and are the main risk of any carry trade held on an exchange.",
        "Australian tax is out of scope; so are the costs and risks of holding funds on an offshore exchange.",
    ]
    return out


def write_study_report(base: Config, cells: list[StudyCell], started: datetime, in_sample_only: bool, out_dir: str | None) -> Path:
    st = base.study
    metric = st.selection_metric
    ledger = HoldoutLedger(base.backtest.holdout_ledger_path)
    prior = [e for e in ledger.entries() if e.get("symbol", "BTCUSDT") == "BTCUSDT" and e.get("module", "carry") == "carry"
             and datetime.fromisoformat(e["recorded_utc"]) < started]
    profiles = list(dict.fromkeys(c.profile for c in cells))

    tiles, over_rows, dumb = [], [], []
    for c in cells:
        if not c.available:
            over_rows.append([_label(c), "not testable (see below)", "-", "-", "-", "-", "-", "-", "-", "-"])
            continue
        sel = c.selected
        if not sel:
            continue
        si = sel["summary"]
        s = c.oos["summary"] if c.oos else si
        hit, n = _hit(c.oos["reliability"] if c.oos else sel["reliability"], c.module)
        over_rows.append([_label(c), sel["variant"], _f(s["excess_vs_hist_cash_ex_fx_aud"], 0, True), _f(ann_excess_pct(s), 2, True) + "%",
                          _f(s["excess_vs_hist_cash_aud"], 0, True), _f(s["net_pnl_aud_unwound"], 0, True), _f(s["risk_free_hist_aud"], 0, True),
                          f"{s['time_in_market_pct']:.1f}%", s["round_trips"], f"{_pct(hit)} (n={n})"])
        if c.oos:
            tiles.append((f"{_label(c)}: excess vs cash, out-of-sample", f"{_f(s['excess_vs_hist_cash_aud'], 0, True)} AUD",
                          f"ex-FX {_f(s['excess_vs_hist_cash_ex_fx_aud'], 0, True)} AUD ({_f(ann_excess_pct(s), 2, True)}%/yr); net {_f(s['net_pnl_aud_unwound'], 0, True)} AUD"))
            dumb.append({"label": _label(c), "a": ann_excess_pct(si), "b": ann_excess_pct(s),
                         "tip": f"{_label(c)}: in-sample {ann_excess_pct(si):+.2f}%/yr, out-of-sample {ann_excess_pct(s):+.2f}%/yr"})

    period = "OUT-OF-SAMPLE" if not in_sample_only else "IN-SAMPLE (selected variants; nothing was run out-of-sample)"
    over_head = ["symbol / module", "selected in-sample", "excess ex-FX AUD", "ex-FX %/yr", "excess AUD", "net if unwound AUD", "RBA cash AUD",
                 "in market", "trips", "hit rate"]
    banner = ("<div class='banner'><strong>Research backtest, not a forecast.</strong> Each symbol's history is split chronologically by funding "
              f"interval: the first {base.backtest.in_sample_fraction:.0%} is in-sample, where every variant was run and one was chosen by a rule fixed in "
              "advance; the rest is out-of-sample, where only the chosen variant was run, once. Read the disclosures at the end before the numbers.</div>")
    body = banner + (kpi_tiles(tiles[:6]) if tiles else "")
    body += (f"<section class='card'><h3>{esc(period)}: the selected variant per symbol and module</h3>"
             "<p class='sub'>AUD unless stated. Cash = the same starting AUD held at the RBA cash rate of the day. Excess ex-FX is the selection metric "
             f"(in-sample) and the headline (out-of-sample). Hit rate: carry = 21-day net-carry predictions; basis = round trips.</p>"
             f"<div class='table-wrap'>{svg.table(over_head, over_rows, 2)}</div></section>")
    if dumb:
        body += svg.dumbbell_chart("decay", "In-sample vs out-of-sample: excess over cash, ex-FX (% of capital per year)",
                                   "The in-sample figure is the best of the grid, so some fall-off is expected; a cross at or below zero means no edge over cash.",
                                   dumb, a_name="in-sample (selected)", b_name="out-of-sample", a_color="var(--ord-1)", b_color="var(--ord-2)", unit="% of capital per year")
    for prof in profiles:
        body += _oos_symbol_chart(prof, [c for c in cells if c.profile == prof])

    for c in cells:
        body += f"<h2>{esc(c.symbol)}: {esc(MODULE_NAME[c.module])}</h2>"
        if not c.available:
            body += f"<section class='card'><p>{esc(c.note)}.</p></section>"
            continue
        sp = c.split
        body += (f"<p class='sub'>In-sample {esc(fmt_utc(sp.start_ms)[:10])} to {esc(fmt_utc(sp.split_ms)[:10])} ({sp.n_is:,} funding intervals); "
                 f"out-of-sample {esc(fmt_utc(sp.split_ms)[:10])} to {esc(fmt_utc(sp.end_ms)[:10])} ({sp.n_oos:,}). "
                 f"Predicted-rate reconstruction error at decision time {c.accuracy['at_decision_mae_bps']:.3f} bps (MAE).</p>")
        body += (f"<section class='card'><h3>In-sample: all variants (sorted by the selection metric)</h3>"
                 f"<p class='sub'>Gross carry = funding received plus futures-vs-spot basis P&L; trading costs = fees plus slippage. [baseline] = the original "
                 f"bot's settings.</p><div class='table-wrap'>{_is_table(c, metric)}</div></section>")
        body += (f"<section class='card'><h3>In-sample: what each lever did</h3><p class='sub'>Change in the selection metric (AUD) when one "
                 f"lever is switched and the others are held fixed, across every combination of the others.</p>"
                 f"<div class='table-wrap'>{_lever_table(c, metric)}</div></section>")
        body += _is_chart(c)
        if c.oos:
            body += f"<details open><summary><strong>Out-of-sample details</strong></summary>{_oos_section(c, base)}</details>"
    disc = disclosures(base, cells, prior)
    body += "<h2>Disclosures and assumptions</h2><section class='card'><ul>" + "".join(f"<li>{esc(d)}</li>" for d in disc) + "</ul></section>"

    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    d = Path(out_dir or base.reports.dir)
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"study-{stamp}.html"
    syms = ", ".join(dict.fromkeys(c.symbol for c in cells))
    path.write_text(page("carrybot study: cheaper carry and quarterly basis", f"{syms}; generated {fmt_utc(int(datetime.now(UTC).timestamp() * 1000))}", body),
                    encoding="utf-8")

    md = ["# carrybot study: cheaper carry (idea 2) and quarterly basis (idea 1)", "", f"## {period}", "",
          "| " + " | ".join(over_head) + " |", "|" + "---|" * len(over_head)]
    md += ["| " + " | ".join(str(x) for x in r) + " |" for r in over_rows]
    for c in cells:
        if not c.available or not c.is_rows:
            continue
        md += ["", f"## {c.symbol} {MODULE_NAME[c.module]}: in-sample variants", "",
               "| variant | in market | trips | net if unwound AUD | RBA cash AUD | excess ex-FX AUD | %/yr | max DD | liq. |", "|---|---|---|---|---|---|---|---|---|"]
        for r in sorted(c.is_rows, key=lambda r: r["summary"][metric], reverse=True):
            s = r["summary"]
            tag = " **(selected)**" if c.selected and r["variant"] == c.selected["variant"] else ""
            md.append(f"| {r['variant']}{tag} | {s['time_in_market_pct']:.1f}% | {s['round_trips']} | {_f(s['net_pnl_aud_unwound'], 0, True)} | "
                      f"{_f(s['risk_free_hist_aud'], 0, True)} | {_f(s[metric], 0, True)} | {_f(ann_excess_pct(s), 2, True)} | "
                      f"{_f(s['max_drawdown_strategy_aud'], 0)} | {s['count_liquidations']} |")
        md += ["", "| lever | mean change AUD | worst | best | helped in |", "|---|---|---|---|---|"]
        md += [f"| {e['lever']} | {_f(e['mean_change_aud'], 0, True)} | {_f(e['min_change_aud'], 0, True)} | {_f(e['max_change_aud'], 0, True)} | "
               f"{e['helped']} of {e['n_pairs']} |" for e in lever_effects(c.is_rows, metric)]
        if c.oos:
            md += ["", f"Out-of-sample ({c.ledger_note}):", "", "| | in-sample (selected) | out-of-sample |", "|---|---|---|"]
            md += [f"| {label} | {fn(c.selected['summary'])} | {fn(c.oos['summary'])} |" for label, fn in STUDY_ROWS]
    md += ["", "## Disclosures and assumptions", ""] + [f"- {x}" for x in disc]
    path.with_suffix(".md").write_text("\n".join(md), encoding="utf-8")

    def cell_json(c: StudyCell) -> dict[str, Any]:
        return {
            "symbol": c.symbol, "module": c.module, "available": c.available, "note": c.note,
            "split": c.split.__dict__ if c.split else None, "reconstruction": c.accuracy, "ledger_note": c.ledger_note,
            "in_sample": [{k: v for k, v in r.items() if k != "curve"} for r in c.is_rows],
            "lever_effects": lever_effects(c.is_rows, metric) if c.is_rows else [],
            "selected": c.selected["variant"] if c.selected else None,
            "out_of_sample": {k: v for k, v in c.oos.items()} if c.oos else None,
        }

    payload = {"generated_utc": datetime.now(UTC).isoformat(timespec="seconds"), "protocol": {
        "selection_metric": metric, "disqualify_liquidations": st.disqualify_liquidations, "in_sample_fraction": base.backtest.in_sample_fraction,
        "fee_scenarios": st.fee_scenarios, "leverage": st.leverage, "idle_capital": st.idle_capital}, "in_sample_only": in_sample_only,
        "prior_btc_carry_holdout_evaluations": prior, "cells": [cell_json(c) for c in cells], "disclosures": disc}
    path.with_suffix(".json").write_text(json.dumps(payload, indent=2, default=str, allow_nan=True), encoding="utf-8")
    return path
