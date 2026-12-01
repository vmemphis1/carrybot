"""Reliability statistics: hit rate, error distribution, calibration, cost accuracy."""

from __future__ import annotations

import math
import statistics
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from typing import Any

from carrybot.config import BPS, ReliabilityCfg
from carrybot.storage.db import Database

PERCENTILES = (5, 25, 50, 75, 95)


def _sign(x: float) -> int:
    return (x > 0) - (x < 0)


def percentile(sorted_vals: Sequence[float], p: float) -> float:
    if not sorted_vals:
        return math.nan
    k = (len(sorted_vals) - 1) * p / 100.0
    lo, hi = math.floor(k), math.ceil(k)
    if lo == hi:
        return sorted_vals[int(k)]
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (k - lo)


@dataclass
class ErrorSummary:
    n: int
    hit_rate: float  # share where sign(realised) == sign(predicted)
    mean_pred: float
    mean_real: float
    mean_error: float  # realised - predicted (positive = bot was conservative)
    median_error: float
    std_error: float
    mae: float
    rmse: float
    percentiles: dict[str, float]
    share_real_ge_pred: float  # conservatism check
    correlation: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def summarise(pred: Sequence[float], real: Sequence[float]) -> ErrorSummary:
    pairs = [(p, r) for p, r in zip(pred, real) if p is not None and r is not None]
    n = len(pairs)
    if n == 0:
        nan = math.nan
        return ErrorSummary(0, nan, nan, nan, nan, nan, nan, nan, nan, {}, nan, nan)
    ps = [p for p, _ in pairs]
    rs = [r for _, r in pairs]
    errs = sorted(r - p for p, r in pairs)
    hits = sum(1 for p, r in pairs if _sign(p) == _sign(r))
    corr = math.nan
    if n > 2 and statistics.pstdev(ps) > 0 and statistics.pstdev(rs) > 0:
        corr = statistics.correlation(ps, rs)
    return ErrorSummary(
        n=n,
        hit_rate=hits / n,
        mean_pred=statistics.fmean(ps),
        mean_real=statistics.fmean(rs),
        mean_error=statistics.fmean(errs),
        median_error=statistics.median(errs),
        std_error=statistics.pstdev(errs) if n > 1 else 0.0,
        mae=statistics.fmean(abs(e) for e in errs),
        rmse=math.sqrt(statistics.fmean(e * e for e in errs)),
        percentiles={f"p{p}": percentile(errs, p) for p in PERCENTILES},
        share_real_ge_pred=sum(1 for p, r in pairs if r >= p) / n,
        correlation=corr,
    )


def calibration(pred: Sequence[float], real: Sequence[float], edges: Sequence[float]) -> list[dict[str, Any]]:
    """Bucket predictions by `edges` and compare the realised average per bucket."""
    bounds = [-math.inf, *edges, math.inf]
    rows = []
    for lo, hi in zip(bounds, bounds[1:]):
        sel = [(p, r) for p, r in zip(pred, real) if p is not None and r is not None and lo <= p < hi]
        if not sel:
            rows.append({"lo": lo, "hi": hi, "n": 0})
            continue
        ps = [p for p, _ in sel]
        rs = [r for _, r in sel]
        rows.append(
            {
                "lo": lo,
                "hi": hi,
                "n": len(sel),
                "mean_pred": statistics.fmean(ps),
                "mean_real": statistics.fmean(rs),
                "hit_rate": sum(1 for p, r in sel if _sign(p) == _sign(r)) / len(sel),
                "std_real": statistics.pstdev(rs) if len(rs) > 1 else 0.0,
            }
        )
    return rows


def histogram(values: Sequence[float], bins: int) -> list[dict[str, float]]:
    vals = [v for v in values if v is not None and not math.isnan(v)]
    if not vals:
        return []
    lo, hi = min(vals), max(vals)
    if lo == hi:
        return [{"lo": lo, "hi": hi, "count": len(vals)}]
    width = (hi - lo) / bins
    counts = [0] * bins
    for v in vals:
        counts[min(bins - 1, int((v - lo) / width))] += 1
    return [{"lo": lo + i * width, "hi": lo + (i + 1) * width, "count": c} for i, c in enumerate(counts)]


def to_bps(usdt: float | None, notional: float | None) -> float | None:
    if usdt is None or not notional:
        return None
    return usdt / notional * BPS


# ---- DB-backed report assembly --------------------------------------------------------------


def reliability_report(db: Database, cfg: ReliabilityCfg, since_ms: int | None = None, until_ms: int | None = None) -> dict[str, Any]:
    lo = since_ms if since_ms is not None else -(2**62)
    hi = until_ms if until_ms is not None else 2**62
    iv = db.query(
        "SELECT * FROM interval_predictions WHERE status='realised' AND funding_time_ms>=? AND funding_time_ms<? ORDER BY funding_time_ms",
        (lo, hi),
    )
    held = [r for r in iv if not r["hypothetical"]]
    hyp = [r for r in iv if r["hypothetical"]]

    def bps_pairs(rows, pk, rk):
        return [to_bps(r[pk], r["notional_usdt"]) for r in rows], [to_bps(r[rk], r["notional_usdt"]) for r in rows]

    out: dict[str, Any] = {"counts": {"intervals": len(iv), "held": len(held), "hypothetical": len(hyp)}}

    # Interval net carry (bps of notional), held intervals only (real money flows)
    p, r = bps_pairs(held, "pred_net_usdt", "realised_net_usdt")
    out["interval_net_held"] = {"summary": summarise(p, r).to_dict(), "calibration": calibration(p, r, cfg.interval_bucket_edges_bps),
                                "error_hist": histogram([b - a for a, b in zip(p, r) if a is not None and b is not None], cfg.error_histogram_bins)}
    # Interval funding on ALL intervals (held + hypothetical): pure funding-forecast reliability
    p_all, r_all = bps_pairs(iv, "pred_funding_usdt", "realised_funding_usdt")
    out["interval_funding_all"] = {"summary": summarise(p_all, r_all).to_dict(), "calibration": calibration(p_all, r_all, cfg.interval_bucket_edges_bps)}

    # Funding-rate accuracy in bps per interval
    now_p = [x["nowcast_rate"] * BPS for x in iv if x["realised_rate"] is not None]
    now_r = [x["realised_rate"] * BPS for x in iv if x["realised_rate"] is not None]
    fc_p = [x["forecast_rate"] * BPS for x in iv if x["realised_rate"] is not None]
    nxt = [x for x in iv if x["next_realised_rate"] is not None]
    out["rates"] = {
        "nowcast_vs_settled": summarise(now_p, now_r).to_dict(),
        "forecast_vs_same_interval": summarise(fc_p, now_r).to_dict(),
        "forecast_vs_next_interval": summarise([x["forecast_rate"] * BPS for x in nxt], [x["next_realised_rate"] * BPS for x in nxt]).to_dict(),
    }

    hz = db.query(
        "SELECT * FROM horizon_predictions WHERE status='realised' AND funding_time_ms>=? AND funding_time_ms<? ORDER BY funding_time_ms",
        (lo, hi),
    )
    hp = [to_bps(h["pred_net_usdt"], h["notional_usdt"]) for h in hz]
    hr = [to_bps(h["realised_net_usdt"], h["notional_usdt"]) for h in hz]
    out["horizon_net"] = {
        "summary": summarise(hp, hr).to_dict(),
        "calibration": calibration(hp, hr, cfg.horizon_bucket_edges_bps),
        "error_hist": histogram([b - a for a, b in zip(hp, hr) if a is not None and b is not None], cfg.error_histogram_bins),
        "note": "overlapping windows: consecutive rows share most of their funding, so they are not independent samples",
    }
    enter_rows = [h for h in hz if h["action"] == "enter"]
    out["horizon_net_entries"] = summarise([to_bps(h["pred_net_usdt"], h["notional_usdt"]) for h in enter_rows], [to_bps(h["realised_net_usdt"], h["notional_usdt"]) for h in enter_rows]).to_dict()

    rts = db.query("SELECT * FROM round_trips WHERE status='closed' AND entry_ts_ms>=? AND entry_ts_ms<? ORDER BY entry_ts_ms", (lo, hi))
    rp, rr = [], []
    for t in rts:
        n_hold = max(1, t["intervals_held"] or 1)
        pred_per = (t["pred_funding_per_interval_usdt"] or 0.0) - (t["pred_round_trip_cost_usdt"] or 0.0) / max(1, n_hold)
        rp.append(to_bps(pred_per, t["notional_usdt"]))
        rr.append(to_bps((t["realised_net_usdt"] or 0.0) / n_hold, t["notional_usdt"]))
    out["round_trips"] = {"n": len(rts), "per_interval": summarise(rp, rr).to_dict(), "rows": rts}

    out["costs"] = cost_report(db, lo, hi)
    return out


def cost_report(db: Database, lo: int, hi: int) -> dict[str, Any]:
    fills = db.query("SELECT * FROM fills WHERE ts_ms>=? AND ts_ms<?", (lo, hi))
    trades = db.query("SELECT * FROM trades WHERE ts_ms>=? AND ts_ms<?", (lo, hi))
    by_market: dict[str, Any] = {}
    for mkt in ("spot", "perp"):
        fs = [f for f in fills if f["market"] == mkt]
        notional = sum(f["qty"] * f["vwap"] for f in fs)
        pred_fee = sum(f["predicted_fee_usdt"] for f in fs)
        real_fee = sum(f["fee_usdt"] for f in fs)
        pred_slip = sum(f["predicted_slippage_usdt"] for f in fs)
        spread = sum(f["spread_impact_usdt"] for f in fs)
        latency = sum(f["latency_usdt"] for f in fs)
        by_market[mkt] = {
            "fills": len(fs),
            "notional_usdt": notional,
            "predicted_fee_usdt": pred_fee,
            "realised_fee_usdt": real_fee,
            "predicted_slippage_usdt": pred_slip,
            "realised_spread_impact_usdt": spread,
            "realised_latency_usdt": latency,
            "realised_slippage_usdt": spread + latency,
            "predicted_slippage_bps": to_bps(pred_slip, notional),
            "realised_slippage_bps": to_bps(spread + latency, notional),
            "fee_error": summarise([f["predicted_fee_usdt"] for f in fs], [f["fee_usdt"] for f in fs]).to_dict(),
            "slippage_error_bps": summarise(
                [to_bps(f["predicted_slippage_usdt"], f["qty"] * f["vwap"]) for f in fs],
                [to_bps(f["spread_impact_usdt"] + f["latency_usdt"], f["qty"] * f["vwap"]) for f in fs],
            ).to_dict(),
            "thin_book_fills": sum(1 for f in fs if f["thin_book"]),
            "stale_book_fills": sum(1 for f in fs if f["stale_book"]),
        }
    leg = [t["leg_risk_usdt"] for t in trades if t["leg_risk_usdt"] is not None and t["kind"] != "rebalance"]
    return {
        "by_market": by_market,
        "trades": len(trades),
        "by_kind": {k: sum(1 for t in trades if t["kind"] == k) for k in sorted({t["kind"] for t in trades})},
        "leg_risk_usdt": {
            "n": len(leg),
            "sum": sum(leg),
            "mean": statistics.fmean(leg) if leg else math.nan,
            "worst": max(leg) if leg else math.nan,
            "best": min(leg) if leg else math.nan,
        },
        "predicted_total_usdt": sum(t["predicted_cost_usdt"] for t in trades),
        "realised_total_usdt": sum(t["fees_usdt"] + t["slippage_usdt"] for t in trades),
    }
