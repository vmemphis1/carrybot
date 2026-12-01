"""Reconstruct the PREDICTED funding rate a live bot would have seen.

Binance computes the funding rate for an interval as
    P = time-weighted average premium index over the interval
        (weights 1, 2, ..., n: later samples count more)
    F = P + clamp(I - P, -c, +c), then capped to [-cap, +cap]
with I the interest rate for the interval. The live mark-price stream shows
this formula evaluated on the premium samples so far. Here it is evaluated on
1-minute premium-index closes using ONLY minutes that closed before each
decision minute (no look-ahead). Accuracy is measured against the settled
rates and reported with every backtest.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from carrybot.backtest.data import HistoricalData
from carrybot.config import PCT, BacktestCfg
from carrybot.timeutil import MS_PER_H, MS_PER_MIN

HOURS_PER_REFERENCE_INTERVAL = 8.0  # the configured interest rate is quoted per 8 h


def funding_formula(p_avg: np.ndarray, interest: float, clamp: float, cap: float) -> np.ndarray:
    return np.clip(p_avg + np.clip(interest - p_avg, -clamp, clamp), -cap, cap)


@dataclass
class PredictedRates:
    per_minute: np.ndarray  # predicted rate for the interval containing each minute (NaN if unknown)
    final_at_settlement: np.ndarray  # reconstruction using the whole interval, per funding record
    interval_ms: np.ndarray  # interval length per funding record


def reconstruct(data: HistoricalData, cfg: BacktestCfg) -> PredictedRates:
    n = data.n
    per_minute = np.full(n, np.nan)
    finals = np.full(len(data.funding_t), np.nan)
    ivals = np.zeros(len(data.funding_t), dtype=np.int64)
    clamp = cfg.premium_clamp_pct / PCT
    cap = cfg.funding_cap_pct / PCT
    prev_rate = np.nan
    for k, t_settle in enumerate(data.funding_t):
        hours = float(data.funding_interval_h[k]) or HOURS_PER_REFERENCE_INTERVAL
        interval_ms = int(hours * MS_PER_H)
        ivals[k] = interval_ms
        interest = cfg.interest_rate_per_8h_pct / PCT * hours / HOURS_PER_REFERENCE_INTERVAL
        s = data.idx(int(t_settle) - interval_ms)
        e = data.idx(int(t_settle))
        lo, hi = max(s, 0), min(e, n)
        if hi <= lo:
            prev_rate = data.funding_rate[k]
            continue
        p = data.prem_c[lo:hi]
        j = np.arange(lo - s + 1, hi - s + 1, dtype=np.float64)  # 1-based weights
        ok = np.isfinite(p)
        w = np.where(ok, j, 0.0)
        cs1 = np.cumsum(w * np.where(ok, p, 0.0))
        cs0 = np.cumsum(w)
        if cfg.predicted_rate_source == "premium_index":
            # minute m (open time) sees closes of minutes < m: shift by one
            avg = np.full(hi - lo, np.nan)
            with np.errstate(invalid="ignore", divide="ignore"):
                avg[1:] = cs1[:-1] / cs0[:-1]
            pred = funding_formula(avg, interest, clamp, cap)
            if np.isfinite(prev_rate):
                pred[~np.isfinite(pred)] = prev_rate  # first minute of an interval: no sample yet
            per_minute[lo:hi] = pred
        else:
            per_minute[lo:hi] = prev_rate
        if cs0[-1] > 0:
            finals[k] = funding_formula(np.array([cs1[-1] / cs0[-1]]), interest, clamp, cap)[0]
        prev_rate = data.funding_rate[k]
    return PredictedRates(per_minute=per_minute, final_at_settlement=finals, interval_ms=ivals)


def reconstruction_accuracy(data: HistoricalData, pred: PredictedRates, decision_lead_ms: int) -> dict[str, float]:
    """How well the reconstruction matches what the exchange actually settled."""
    settled = data.funding_rate
    final = pred.final_at_settlement
    ok = np.isfinite(final)
    at_decision = np.array([pred.per_minute[data.idx(int(t) - decision_lead_ms)] if 0 <= data.idx(int(t) - decision_lead_ms) < data.n else np.nan for t in data.funding_t])
    ok2 = np.isfinite(at_decision)
    bps = 10_000.0
    return {
        "n": int(ok.sum()),
        "final_mae_bps": float(np.mean(np.abs(final[ok] - settled[ok])) * bps) if ok.any() else float("nan"),
        "final_bias_bps": float(np.mean(final[ok] - settled[ok]) * bps) if ok.any() else float("nan"),
        "final_exact_share": float(np.mean(np.abs(final[ok] - settled[ok]) < 0.05 / bps)) if ok.any() else float("nan"),
        "at_decision_mae_bps": float(np.mean(np.abs(at_decision[ok2] - settled[ok2])) * bps) if ok2.any() else float("nan"),
        "at_decision_sign_match": float(np.mean(np.sign(at_decision[ok2]) == np.sign(settled[ok2]))) if ok2.any() else float("nan"),
        "minute_ms": MS_PER_MIN,
    }
