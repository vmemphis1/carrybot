"""Daily report (self-contained HTML with charts + a markdown summary).

Section renderers here are shared with the backtest report so both present
reliability metrics identically.
"""

from __future__ import annotations

import json
import math
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from carrybot.config import BPS, PCT, Config
from carrybot.reliability.metrics import reliability_report
from carrybot.reports import svg
from carrybot.reports.svg import esc
from carrybot.storage.db import Database
from carrybot.timeutil import MS_PER_DAY, fmt_local, fmt_utc

CSS = """
:root{color-scheme:light;--page:#f9f9f9;--surface-1:#ffffff;--text-primary:#191919;--text-secondary:#666666;
--grid:#e7e7e7;--axis:#c2c2c2;--border:rgba(11,11,11,0.10);--series-1:#257de0;--series-2:#f47230;--series-3:#00b894;
--muted-line:#666666;--ord-1:#84b9f3;--ord-2:#1b64be;--good-text:#006c10;--critical:#dc3c3d;--warning:#fbb315}
@media (prefers-color-scheme:dark){:root:where(:not([data-theme="light"])){color-scheme:dark;--page:#0b0b0b;--surface-1:#191919;
--text-primary:#efefef;--text-secondary:#9c9c9c;--grid:#303030;--axis:#474747;--border:rgba(255,255,255,0.10);--series-1:#338ced;
--series-2:#e76624;--series-3:#00a888;--muted-line:#9c9c9c;--ord-1:#1757ac;--ord-2:#6aabf1;--good-text:#53c556}}
:root[data-theme="dark"]{color-scheme:dark;--page:#0b0b0b;--surface-1:#191919;--text-primary:#efefef;--text-secondary:#9c9c9c;
--grid:#303030;--axis:#474747;--border:rgba(255,255,255,0.10);--series-1:#338ced;--series-2:#e76624;--series-3:#00a888;
--muted-line:#9c9c9c;--ord-1:#1757ac;--ord-2:#6aabf1;--good-text:#53c556}
*{box-sizing:border-box}
body{margin:0;background:var(--page);color:var(--text-primary);font:14px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif}
.wrap{max-width:980px;margin:0 auto;padding:20px 16px 64px}
h1{font-size:22px;margin:0 0 4px}h2{font-size:17px;margin:28px 0 6px}h3{font-size:15px;margin:0 0 2px}
.sub,.muted{color:var(--text-secondary);margin:0 0 10px;font-size:13px}
.banner{border:1px solid var(--border);border-left:4px solid var(--warning);background:var(--surface-1);border-radius:8px;padding:10px 12px;margin:12px 0}
.card{background:var(--surface-1);border:1px solid var(--border);border-radius:12px;padding:16px 16px 12px;margin:14px 0;overflow:hidden}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px;margin:12px 0}
.tile{background:var(--surface-1);border:1px solid var(--border);border-radius:12px;padding:12px 14px}
.tile .label{color:var(--text-secondary);font-size:12px}.tile .value{font-size:22px;font-weight:600;margin-top:2px}
.tile .note{color:var(--text-secondary);font-size:12px;margin-top:2px}
svg.chart{width:100%;height:auto;display:block}
.tick{font-size:11px;fill:var(--text-secondary);font-variant-numeric:tabular-nums}
.dlabel{font-size:12px;fill:var(--text-secondary)}
.legend{display:flex;flex-wrap:wrap;gap:14px;margin:4px 0 6px;color:var(--text-secondary);font-size:12px}
.lg-item{display:inline-flex;align-items:center;gap:6px}
.table-wrap{overflow-x:auto}
table.data{border-collapse:collapse;width:100%;font-size:12.5px;margin:6px 0}
table.data th{color:var(--text-secondary);font-weight:500;text-align:left;border-bottom:1px solid var(--axis);padding:4px 6px;white-space:nowrap}
table.data td{border-bottom:1px solid var(--grid);padding:4px 6px}
table.data th.num{text-align:right}
.num{text-align:right;font-variant-numeric:tabular-nums}
details.tv{margin-top:6px}details.tv summary{cursor:pointer;color:var(--text-secondary);font-size:12px}
.tooltip{position:fixed;pointer-events:none;background:var(--surface-1);color:var(--text-primary);border:1px solid var(--border);
border-radius:8px;padding:8px 10px;font-size:12px;z-index:10;box-shadow:0 4px 16px rgba(0,0,0,.12);max-width:340px}
.tt-head{color:var(--text-secondary);margin-bottom:4px}.tt-row{display:flex;align-items:center;gap:6px;margin:2px 0}
.tt-key{display:inline-block;width:12px;height:2px;border-radius:1px}.tt-name{color:var(--text-secondary)}
.flag{display:inline-flex;gap:6px;align-items:center}.flag.critical::before{content:"\\26D4"}
.flag.ok::before{content:"\\2713";color:var(--good-text)}
code{font-size:12px}
"""


def _f(v: Any, nd: int = 2, sign: bool = False) -> str:
    if v is None or (isinstance(v, float) and math.isnan(v)):
        return "-"
    if abs(v) < 0.5 * 10 ** (-nd):
        v = 0.0  # never print "-0.00" / "+0.00"
        return f"{v:,.{nd}f}"
    return f"{v:+,.{nd}f}" if sign else f"{v:,.{nd}f}"


def _pct(v: Any, nd: int = 1) -> str:
    if v is None or (isinstance(v, float) and math.isnan(v)):
        return "-"
    return f"{v * PCT:.{nd}f}%"


def page(title: str, subtitle: str, body: str) -> str:
    return (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>{esc(title)}</title><style>{CSS}</style></head><body><div class='wrap'>"
        f"<h1>{esc(title)}</h1><p class='sub'>{esc(subtitle)}</p>{body}</div>"
        f"<script>{svg.TOOLTIP_JS}</script></body></html>"
    )


def kpi_tiles(tiles: list[tuple[str, str, str]]) -> str:
    return "<div class='kpis'>" + "".join(
        f"<div class='tile'><div class='label'>{esc(a)}</div><div class='value'>{esc(b)}</div><div class='note'>{esc(c)}</div></div>" for a, b, c in tiles
    ) + "</div>"


# ---- reliability -------------------------------------------------------------------------------

SUMMARY_HEAD = ["metric", "n", "hit rate", "mean pred", "mean realised", "mean error", "median err", "MAE", "p5 err", "p95 err", "realised >= pred", "corr"]


def _summary_row(name: str, s: dict[str, Any]) -> list[str]:
    p = s.get("percentiles", {})
    return [
        name, str(s.get("n", 0)), _pct(s.get("hit_rate")), _f(s.get("mean_pred")), _f(s.get("mean_real")), _f(s.get("mean_error"), 2, True),
        _f(s.get("median_error"), 2, True), _f(s.get("mae")), _f(p.get("p5"), 2, True), _f(p.get("p95"), 2, True),
        _pct(s.get("share_real_ge_pred")), _f(s.get("correlation"), 2),
    ]


def _calib_rows(rows: list[dict[str, Any]]) -> list[list[str]]:
    out = []
    for r in rows:
        lo = "-inf" if r["lo"] == -math.inf else _f(r["lo"], 2)
        hi = "+inf" if r["hi"] == math.inf else _f(r["hi"], 2)
        out.append([f"[{lo}, {hi})", str(r["n"]), _f(r.get("mean_pred")), _f(r.get("mean_real")), _pct(r.get("hit_rate")), _f(r.get("std_real"))])
    return out


def reliability_sections(rep: dict[str, Any], prefix: str) -> str:
    c = rep["counts"]
    head = (
        f"<p class='sub'>{c['intervals']} scored funding intervals ({c['held']} with a position, {c['hypothetical']} hypothetical while flat), "
        f"{rep['horizon_net']['summary']['n']} realised holding-period predictions, {rep['round_trips']['n']} closed round trips. "
        "Errors are realised minus predicted, in bps of notional (positive = the bot was conservative). "
        "Hit rate = share of predictions whose sign matched the realised sign.</p>"
    )
    rows = [
        _summary_row("Interval net carry, held (bps)", rep["interval_net_held"]["summary"]),
        _summary_row("Interval funding, all (bps)", rep["interval_funding_all"]["summary"]),
        _summary_row("Holding-period net carry, every decision (bps)", rep["horizon_net"]["summary"]),
        _summary_row("Holding-period net carry, entry decisions (bps)", rep["horizon_net_entries"]),
        _summary_row("Round trips, net per interval (bps)", rep["round_trips"]["per_interval"]),
        _summary_row("Rate: live nowcast vs settled (bps/interval)", rep["rates"]["nowcast_vs_settled"]),
        _summary_row("Rate: conservative forecast vs same interval", rep["rates"]["forecast_vs_same_interval"]),
        _summary_row("Rate: conservative forecast vs next interval", rep["rates"]["forecast_vs_next_interval"]),
    ]
    summary = f"<section class='card'><h3>Predicted vs realised: summary</h3>{head}<div class='table-wrap'>{svg.table(SUMMARY_HEAD, rows)}</div></section>"

    hist_src = rep["horizon_net"]["error_hist"] or rep["interval_net_held"]["error_hist"]
    hist_name = "holding-period" if rep["horizon_net"]["error_hist"] else "interval"
    ref = None
    if hist_src:
        width = hist_src[0]["hi"] - hist_src[0]["lo"]
        dec = max(0, 1 - math.floor(math.log10(width))) if width > 0 else 1
        lo_all, hi_all = hist_src[0]["lo"], hist_src[-1]["hi"]
        ref = (0.0 - lo_all) / (hi_all - lo_all) if hi_all > lo_all else None
    else:
        dec = 1

    def lab(v: float) -> str:
        return svg.fmt_num(v, dec)

    bars = [{"label": lab(b["lo"]), "value": b["count"], "tip": f"{b['count']} predictions with error {lab(b['lo'])} to {lab(b['hi'])} bps"} for b in hist_src]
    hist = svg.column_chart(f"{prefix}-hist", f"Prediction error distribution ({hist_name} net carry)",
                            "Realised minus predicted, bps of notional. Right of the zero line = realised beat the prediction.", bars,
                            color="var(--series-1)", x_title="error (bps of notional, bin start)", y_title="count",
                            ref_fraction=ref, ref_label="0 = exact")
    hist += svg.table_view(["bin (bps)", "count"], [[f"{b['lo']:.2f} to {b['hi']:.2f}", b["count"]] for b in hist_src])

    cal_head = ["predicted bucket (bps)", "n", "mean predicted", "mean realised", "hit rate", "std realised"]
    hz_cal = rep["horizon_net"]["calibration"]
    dumb_rows = [{"label": f"{_f(r['lo'], 0) if r['lo'] != -math.inf else '<'}..{_f(r['hi'], 0) if r['hi'] != math.inf else '>'} (n={r['n']})",
                  "a": r.get("mean_pred"), "b": r.get("mean_real"),
                  "tip": f"n={r['n']}: predicted {_f(r.get('mean_pred'))} bps, realised {_f(r.get('mean_real'))} bps, hit {_pct(r.get('hit_rate'))}"}
                 for r in hz_cal if r["n"]]
    dumb = svg.dumbbell_chart(f"{prefix}-calib", "Calibration: holding-period net carry",
                              "Per predicted-carry bucket: mean prediction vs mean realised (bps of notional). On a well-calibrated bot the two dots coincide.",
                              dumb_rows, a_name="mean predicted", b_name="mean realised", a_color="var(--ord-1)", b_color="var(--ord-2)", unit="bps of notional")
    calib = (
        dumb
        + f"<section class='card'><h3>Calibration tables</h3><p class='sub'>Holding-period net carry (every decision)</p>"
        f"<div class='table-wrap'>{svg.table(cal_head, _calib_rows(hz_cal), 1)}</div>"
        f"<p class='sub'>Interval net carry (held intervals)</p><div class='table-wrap'>{svg.table(cal_head, _calib_rows(rep['interval_net_held']['calibration']), 1)}</div>"
        f"<p class='muted'>{esc(rep['horizon_net']['note'])}.</p></section>"
    )
    return summary + hist + calib


def cost_section(costs: dict[str, Any]) -> str:
    head = ["leg", "fills", "notional", "pred. fee", "real. fee", "pred. slip bps", "real. spread+impact", "real. latency", "real. slip bps", "thin", "stale"]
    rows = []
    for mkt, d in costs["by_market"].items():
        rows.append([mkt, d["fills"], _f(d["notional_usdt"]), _f(d["predicted_fee_usdt"]), _f(d["realised_fee_usdt"]), _f(d["predicted_slippage_bps"], 3),
                     _f(d["realised_spread_impact_usdt"]), _f(d["realised_latency_usdt"], 2, True), _f(d["realised_slippage_bps"], 3), d["thin_book_fills"], d["stale_book_fills"]])
    lr = costs["leg_risk_usdt"]
    kinds = ", ".join(f"{k}: {v}" for k, v in costs["by_kind"].items()) or "none"
    return (
        "<section class='card'><h3>Costs: predicted vs realised (fees and slippage separately)</h3>"
        "<p class='sub'>Predicted = book walk at the decision instant; realised = book walk "
        "latency_ms later plus the mid move in between (latency, incl. leg risk). USDT unless stated.</p>"
        f"<div class='table-wrap'>{svg.table(head, rows)}</div>"
        f"<p class='sub'>Leg risk per two-leg trade: n={lr['n']}, total {_f(lr['sum'], 4, True)}, mean {_f(lr['mean'], 4, True)}, worst {_f(lr['worst'], 4, True)} USDT. "
        f"Trades by kind: {esc(kinds)}. All trades: predicted {_f(costs['predicted_total_usdt'])} vs realised {_f(costs['realised_total_usdt'])} USDT.</p></section>"
    )


def funding_rate_chart(prefix: str, iv_rows: list[dict[str, Any]]) -> str:
    rows = [r for r in iv_rows if r.get("realised_rate") is not None]
    series = [
        {"name": "settled", "color": "var(--series-1)", "points": [(r["funding_time_ms"], r["realised_rate"] * BPS) for r in rows]},
        {"name": "conservative forecast", "short": "forecast", "color": "var(--series-2)", "points": [(r["funding_time_ms"], r["forecast_rate"] * BPS) for r in rows]},
        {"name": "live nowcast", "short": "nowcast", "color": "var(--series-3)", "points": [(r["funding_time_ms"], r["nowcast_rate"] * BPS) for r in rows]},
    ]
    chart = svg.line_chart(f"{prefix}-rates", "Funding rate: predicted vs settled", "bps per funding interval; settled = rate actually paid at the timestamp",
                           series, y_unit="bps", y_decimals=2)
    tv = svg.table_view(["funding time (UTC)", "settled bps", "forecast bps", "nowcast bps"],
                        [[fmt_utc(r["funding_time_ms"]), _f(r["realised_rate"] * BPS, 3), _f(r["forecast_rate"] * BPS, 3), _f(r["nowcast_rate"] * BPS, 3)] for r in rows[-400:]])
    return chart + tv


def daily_rows(points: list[tuple[int, dict[str, Any]]]) -> list[tuple[int, dict[str, Any]]]:
    """Last sample of each UTC day (for table views)."""
    out: dict[str, tuple[int, dict[str, Any]]] = {}
    for ts, row in points:
        out[datetime.fromtimestamp(ts / 1000, UTC).date().isoformat()] = (ts, row)
    return list(out.values())


def equity_sections(prefix: str, eq: list[dict[str, Any]], start_aud: float, rf_pct: float,
                    initial_usdt: float | None = None, start_fx: float | None = None,
                    cash_key: str = "risk_free_aud", cash_label: str | None = None) -> str:
    if not eq:
        return "<section class='card'><h3>Equity curve</h3><p class='muted'>No equity samples yet.</p></section>"
    pnl = [(r["ts_ms"], r["net_pnl_aud_unwound"]) for r in eq if r["net_pnl_aud_unwound"] is not None]
    cash = [(r["ts_ms"], r[cash_key]) for r in eq if r.get(cash_key) is not None]
    cash_label = cash_label or f"cash at {rf_pct:.2f}%"
    series = [{"name": "strategy, if unwound", "short": "strategy", "color": "var(--series-1)", "points": pnl}]
    if any(r.get("fx_pnl_aud") is not None for r in eq):  # incremental: AUD/USDT move on the USDT actually held
        ex_fx = [(r["ts_ms"], r["net_pnl_aud_unwound"] - (r.get("fx_pnl_aud") or 0.0)) for r in eq if r["net_pnl_aud_unwound"] is not None]
        series.append({"name": "strategy ex-FX (AUD/USDT move on USDT held removed)", "short": "ex-FX", "color": "var(--series-2)", "points": ex_fx})
    elif initial_usdt and start_fx:
        ex_fx = [(r["ts_ms"], r["net_pnl_aud_unwound"] - initial_usdt * (r["fx_mid"] - start_fx)) for r in eq if r["net_pnl_aud_unwound"] is not None]
        series.append({"name": "strategy ex-FX (AUD/USDT held at start rate)", "short": "ex-FX", "color": "var(--series-2)", "points": ex_fx})
    series.append({"name": cash_label, "short": "cash", "color": "var(--muted-line)", "points": cash})
    chart = svg.line_chart(
        f"{prefix}-equity", "Equity curve: net P&L in AUD vs holding cash",
        f"Strategy P&L if fully unwound to AUD now (all costs, FX, on/off-ramp) against {start_aud:,.0f} AUD left in cash ({cash_label}); "
        "the ex-FX line removes the AUD/USDT move on the idle capital.",
        series, y_unit="AUD", y_decimals=None,
    )
    days = daily_rows([(r["ts_ms"], r) for r in eq])
    chart += svg.table_view(
        ["date (UTC)", "equity AUD (MTM)", "net P&L if unwound", "cash benchmark", "excess", "FX AUD/USDT"],
        [[fmt_utc(ts)[:10], _f(r["equity_aud"]), _f(r["net_pnl_aud_unwound"], 2, True), _f(r.get(cash_key), 2, True),
          _f((r["net_pnl_aud_unwound"] or 0) - (r.get(cash_key) or 0), 2, True), _f(r["fx_mid"], 4)] for ts, r in days],
    )
    attr = svg.line_chart(
        f"{prefix}-attr", "Where the P&L came from (USDT)", "Cumulative funding received, cumulative costs (negative) and basis P&L from perp-vs-spot spread moves",
        [{"name": "funding", "color": "var(--series-1)", "points": [(r["ts_ms"], r["funding_usdt"]) for r in eq]},
         {"name": "costs", "color": "var(--series-2)", "points": [(r["ts_ms"], -r["costs_usdt"]) for r in eq]},
         {"name": "basis", "color": "var(--series-3)", "points": [(r["ts_ms"], r["basis_pnl_usdt"]) for r in eq]}],
        y_unit="USDT", y_decimals=2,
    )
    attr += svg.table_view(["date (UTC)", "funding", "costs", "basis", "delta"],
                           [[fmt_utc(ts)[:10], _f(r["funding_usdt"], 2, True), _f(-r["costs_usdt"], 2, True), _f(r["basis_pnl_usdt"], 2, True), _f(r["delta_pnl_usdt"], 2, True)] for ts, r in days])
    return chart + attr


def risk_section(db: Database, since_ms: int) -> str:
    counts = {r["kind"]: r["n"] for r in db.query("SELECT kind, COUNT(*) AS n FROM events WHERE ts_ms>=? GROUP BY kind", (since_ms,))}
    kills = db.query("SELECT ts_ms, message FROM events WHERE kind IN ('kill_switch','liquidation') ORDER BY ts_ms")
    watched = ["stale_data", "ws_reconnect", "book_gap", "book_synced", "snapshot_error", "clock_drift", "settlement_missing",
               "margin_alert", "forced_topup", "forced_deleverage", "missed_decisions", "fx_outlier", "engine_error"]
    rows = [[k, counts.get(k, 0)] for k in watched]
    kill_html = "".join(f"<li><span class='flag critical'>Kill switch</span> {esc(fmt_utc(k['ts_ms']))}: {esc(k['message'])}</li>" for k in kills)
    kill_html = f"<ul>{kill_html}</ul>" if kills else "<p><span class='flag ok'>No kill switch has fired.</span></p>"
    return (f"<section class='card'><h3>Risk and data quality (last 24 h counts)</h3>{kill_html}"
            f"<div class='table-wrap'>{svg.table(['event', 'count'], rows)}</div></section>")


def round_trip_section(rts: list[dict[str, Any]]) -> str:
    if not rts:
        return ""
    head = ["entry (UTC)", "exit (UTC)", "intervals", "notional", "pred. net (21d)", "funding", "costs", "basis", "realised net", "exit reason"]
    rows = [[fmt_utc(r["entry_ts_ms"])[:16], fmt_utc(r["exit_ts_ms"])[:16], r["intervals_held"], _f(r["notional_usdt"]), _f(r["pred_net_horizon_usdt"], 2, True),
             _f(r["funding_usdt"], 2, True), _f(-(r["costs_usdt"] or 0), 2, True), _f(r["basis_pnl_usdt"], 2, True), _f(r["realised_net_usdt"], 2, True), r["exit_reason"] or ""]
            for r in rts[-50:]]
    return f"<section class='card'><h3>Round trips (USDT)</h3><div class='table-wrap'>{svg.table(head, rows, 2)}</div></section>"


# ---- live daily report ------------------------------------------------------------------------------


def build_live_report(db: Database, cfg: Config, now_ms: int) -> tuple[str, str]:
    status = db.get_kv("status") or {}
    programme = db.get_kv("programme") or {}
    rep = reliability_report(db, cfg.reliability)
    eq = db.query("SELECT * FROM equity ORDER BY ts_ms")
    iv = db.query("SELECT * FROM interval_predictions ORDER BY funding_time_ms")
    rts = db.query("SELECT * FROM round_trips WHERE status='closed' ORDER BY entry_ts_ms")
    tz = cfg.reports.timezone
    start = programme.get("start_ms")
    days = (now_ms - start) / MS_PER_DAY if start else 0.0
    aud = status.get("aud", {})
    pn = status.get("pnl_usdt", {})
    day_ago = now_ms - MS_PER_DAY
    funding_24h = db.scalar("SELECT COALESCE(SUM(amount_usdt),0) FROM funding_events WHERE status='settled' AND funding_time_ms>=?", (day_ago,)) or 0.0
    tiles = [
        ("Net P&L if unwound now", f"{_f(aud.get('net_pnl_aud_if_unwound'), 2, True)} AUD", f"after exit trades and off-ramp; MTM {_f(aud.get('net_pnl_aud_mtm'), 2, True)} AUD"),
        ("Excess vs cash", f"{_f(aud.get('excess_vs_cash_aud'), 2, True)} AUD", f"cash at {cfg.benchmark.risk_free_rate_aud_pct:.2f}% would have earned {_f(aud.get('risk_free_aud'), 2, True)} AUD"),
        ("Funding received", f"{_f(pn.get('funding'), 2, True)} USDT", f"last 24 h {_f(funding_24h, 2, True)} USDT"),
        ("Costs paid", f"{_f(-(pn.get('costs') or 0), 2, True)} USDT", f"basis P&L {_f(pn.get('basis'), 2, True)} USDT (unrealised spread)"),
        ("Interval hit rate", _pct(rep["interval_net_held"]["summary"]["hit_rate"]), f"n={rep['interval_net_held']['summary']['n']} held intervals"),
        ("Holding-period hit rate", _pct(rep["horizon_net"]["summary"]["hit_rate"]), f"n={rep['horizon_net']['summary']['n']} realised 21-day predictions"),
    ]
    state = "HALTED by kill switch: " + str(status.get("halt_reason")) if status.get("halted") else ("in position" if status.get("perp", {}).get("qty") else "flat")
    body = (
        "<div class='banner'><strong>Paper trading, simulation only.</strong> No order was sent anywhere; every fill is simulated "
        "against live public order books. Australian tax treatment is out of scope; get advice.</div>"
        + kpi_tiles(tiles)
        + f"<p class='sub'>State: {esc(state)}. Programme started {esc(fmt_local(start, tz))} ({days:.1f} days). "
        f"Config hash {esc(programme.get('config_hash'))}, parameter hash {esc(programme.get('params_hash'))}.</p>"
        + "<h2>Equity</h2>" + equity_sections("live", eq, programme.get("start_capital_aud", 0.0), cfg.benchmark.risk_free_rate_aud_pct,
                                              programme.get("initial_usdt"), programme.get("start_fx_mid"))
        + "<h2>Prediction reliability</h2>" + reliability_sections(rep, "live") + funding_rate_chart("live", iv)
        + "<h2>Costs</h2>" + cost_section(rep["costs"])
        + round_trip_section(rts)
        + "<h2>Risk</h2>" + risk_section(db, day_ago)
    )
    title = f"carrybot daily report {datetime.fromtimestamp(now_ms / 1000, ZoneInfo(tz)).date().isoformat()}"
    html_doc = page(title, f"Generated {fmt_local(now_ms, tz)} - delta-neutral BTC funding carry on {status.get('venue', '-')}", body)
    md = render_markdown(title, status, rep, rts, cfg, days)
    return html_doc, md


def render_markdown(title: str, status: dict[str, Any], rep: dict[str, Any], rts: list[dict[str, Any]], cfg: Config, days: float) -> str:
    aud, pn = status.get("aud", {}), status.get("pnl_usdt", {})
    lines = [f"# {title}", "", "> PAPER TRADING - simulation only. No orders are sent.", "",
             f"- Days running: {days:.1f}",
             f"- Net P&L if unwound now: {_f(aud.get('net_pnl_aud_if_unwound'), 2, True)} AUD (MTM {_f(aud.get('net_pnl_aud_mtm'), 2, True)} AUD)",
             f"- Excess vs cash at {cfg.benchmark.risk_free_rate_aud_pct:.2f}%: {_f(aud.get('excess_vs_cash_aud'), 2, True)} AUD",
             f"- Funding {_f(pn.get('funding'), 2, True)} USDT | costs {_f(-(pn.get('costs') or 0), 2, True)} USDT | basis {_f(pn.get('basis'), 2, True)} USDT",
             "", "## Prediction reliability", "", "| " + " | ".join(SUMMARY_HEAD) + " |", "|" + "---|" * len(SUMMARY_HEAD)]
    for name, key in (("Interval net carry, held (bps)", ("interval_net_held", "summary")), ("Interval funding, all (bps)", ("interval_funding_all", "summary")),
                      ("Holding-period net carry (bps)", ("horizon_net", "summary"))):
        lines.append("| " + " | ".join(_summary_row(name, rep[key[0]][key[1]])) + " |")
    lines.append("| " + " | ".join(_summary_row("Round trips per interval (bps)", rep["round_trips"]["per_interval"])) + " |")
    lines += ["", "## Calibration (holding-period net carry, bps)", "", "| bucket | n | mean pred | mean realised | hit rate | std |", "|---|---|---|---|---|---|"]
    lines += ["| " + " | ".join(r) + " |" for r in _calib_rows(rep["horizon_net"]["calibration"])]
    lines += ["", "## Costs", "", "| leg | fills | pred fee | realised fee | pred slip bps | realised slip bps |", "|---|---|---|---|---|---|"]
    for mkt, d in rep["costs"]["by_market"].items():
        lines.append(f"| {mkt} | {d['fills']} | {_f(d['predicted_fee_usdt'])} | {_f(d['realised_fee_usdt'])} | {_f(d['predicted_slippage_bps'], 3)} | {_f(d['realised_slippage_bps'], 3)} |")
    lines += ["", f"Round trips closed: {len(rts)}", ""]
    return "\n".join(lines)


def write_daily_report(db: Database, cfg: Config, now_ms: int, out_dir: str | None = None) -> Path:
    html_doc, md = build_live_report(db, cfg, now_ms)
    d = Path(out_dir or cfg.reports.dir)
    d.mkdir(parents=True, exist_ok=True)
    stamp = datetime.fromtimestamp(now_ms / 1000, ZoneInfo(cfg.reports.timezone)).date().isoformat()
    path = d / f"report-{stamp}.html"
    path.write_text(html_doc, encoding="utf-8")
    (d / f"report-{stamp}.md").write_text(md, encoding="utf-8")
    (d / "latest.json").write_text(json.dumps({"html": str(path), "generated_ms": now_ms}), encoding="utf-8")
    return path
