"""Portfolio rules, pure functions shared by the backtest and the paper trader.

Policy = an equity share (split between Australian and global shares; the rest
in bonds) and a trend filter:
  none      always hold the strategic weights;
  equities  hold each share sleeve only while its total-return index ends the
            month at or above its N-month average, otherwise its weight sits in cash;
  all       the same for shares and bonds.
Checked once a month: rebalance to target when a trend signal changes or any
sleeve has drifted more than the band from its target. Trades smaller than the
minimum are skipped, except a full exit ordered by the trend filter.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from carrybot.config import PCT

SLEEVES = ("aus", "glob", "bond", "cash")
FILTERED: dict[str, tuple[str, ...]] = {"none": (), "equities": ("aus", "glob"), "all": ("aus", "glob", "bond")}


@dataclass(frozen=True)
class Policy:
    equity_pct: float
    trend_filter: str

    @property
    def name(self) -> str:
        return f"{self.equity_pct:g}% shares, trend filter: {self.trend_filter}"


def strategic_weights(p: Policy, aus_share_of_equity_pct: float) -> dict[str, float]:
    e = p.equity_pct / PCT
    aus = e * aus_share_of_equity_pct / PCT
    return {"aus": aus, "glob": e - aus, "bond": 1.0 - e, "cash": 0.0}


def trend_states(levels: Mapping[str, Sequence[float]], p: Policy, sma_months: int) -> dict[str, bool]:
    """True = uptrend (hold the sleeve). `levels` are month-end total-return index values,
    latest last. Too little history counts as an uptrend (hold the strategic weight)."""
    out = {}
    for s in FILTERED[p.trend_filter]:
        lv = levels[s]
        out[s] = len(lv) < sma_months or lv[-1] >= sum(lv[-sma_months:]) / sma_months
    return out


def target_weights(p: Policy, aus_share_of_equity_pct: float, states: Mapping[str, bool]) -> dict[str, float]:
    w = strategic_weights(p, aus_share_of_equity_pct)
    for s, up in states.items():
        if not up:
            w["cash"] += w[s]
            w[s] = 0.0
    return w


def drift_pct(values: Mapping[str, float], broker_cash: float, target: Mapping[str, float]) -> float:
    total = sum(values.values()) + broker_cash
    if total <= 0:
        return 0.0
    return max(abs(values[s] / total - target[s]) for s in SLEEVES) * PCT


def rebalance_reason(values: Mapping[str, float], broker_cash: float, target: Mapping[str, float], band_pct: float,
                     states_changed: bool, first: bool) -> str | None:
    if first:
        return "initial investment"
    if states_changed:
        return "trend signal changed"
    d = drift_pct(values, broker_cash, target)
    if d > band_pct:
        return f"drift {d:.1f} points > {band_pct:g}-point band"
    return None


def plan_trades(values: Mapping[str, float], broker_cash: float, target: Mapping[str, float], min_trade_aud: float) -> list[tuple[str, float]]:
    """AUD amount per sleeve (+ buy, - sell), sells first. Small trades are skipped
    unless they close a sleeve the target no longer holds."""
    total = sum(values.values()) + broker_cash
    trades = []
    for s in SLEEVES:
        v = target[s] * total - values[s]
        full_exit = target[s] == 0.0 and values[s] > 0.0
        if abs(v) >= min_trade_aud or full_exit:
            trades.append((s, -values[s] if full_exit else v))
    return sorted(trades, key=lambda t: t[1])  # sells (negative) before buys
