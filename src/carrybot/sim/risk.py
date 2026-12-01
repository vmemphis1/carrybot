"""Kill switches and margin-risk actions (each logged with its reason).

Kill switches: max AUD drawdown, margin ratio, spot-perp basis, stale data,
funding strongly negative. A fired switch flattens the position and halts the
bot until `carrybot reset-kill` (live) or the cooldown (backtest).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

from carrybot.config import PCT, KillSwitchCfg, MarginCfg
from carrybot.sim.margin import MarginState, needs_topup
from carrybot.timeutil import MS_PER_MIN, MS_PER_S


@dataclass
class RiskState:
    halted: bool = False
    halt_reason: str | None = None
    halted_at_ms: int | None = None
    flatten_pending: bool = False  # kill fired; flatten at the first fresh data
    peak_drawdown_metric_aud: float | None = None
    basis_breach_since_ms: int | None = None
    funding_breach_since_ms: int | None = None
    stale_since_ms: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any] | None) -> "RiskState":
        return cls(**d) if d else cls()


@dataclass(frozen=True)
class RiskInputs:
    now_ms: int
    fresh: bool
    in_position: bool
    margin: MarginState | None
    basis_pct: float | None
    predicted_rate: float | None
    drawdown_metric_aud: float | None  # None when FX is stale


@dataclass(frozen=True)
class RiskAction:
    kind: str  # kill | liquidate | topup | alert
    reason: str
    data: dict[str, Any]


def _sustained(since: int | None, now: int, need_s: float) -> bool:
    return since is not None and (now - since) >= need_s * MS_PER_S


def evaluate_risk(inp: RiskInputs, state: RiskState, kill: KillSwitchCfg, margin_cfg: MarginCfg) -> list[RiskAction]:
    """Return the actions to take now; updates sustain timers and the drawdown peak."""
    actions: list[RiskAction] = []
    now = inp.now_ms

    # -- stale data ------------------------------------------------------------------
    if not inp.fresh:
        if state.stale_since_ms is None:
            state.stale_since_ms = now
        stale_min = (now - state.stale_since_ms) / MS_PER_MIN
        if inp.in_position and not state.halted and stale_min >= kill.max_stale_minutes:
            actions.append(RiskAction("kill", f"market data stale for {stale_min:.1f} min (limit {kill.max_stale_minutes})", {"stale_minutes": stale_min}))
        return actions  # nothing else can be evaluated without fresh data
    state.stale_since_ms = None

    # -- margin ------------------------------------------------------------------------
    m = inp.margin
    if inp.in_position and m is not None and m.notional > 0:
        ratio_pct = m.margin_ratio * PCT
        info = {"margin_ratio_pct": ratio_pct, "liq_price": m.liquidation_price, "liq_distance_pct": m.liq_distance_pct}
        if m.margin_ratio >= 1.0:
            actions.append(RiskAction("liquidate", "margin ratio reached 100%: exchange liquidation", info))
        elif ratio_pct >= kill.max_margin_ratio_pct:
            actions.append(RiskAction("kill", f"margin ratio {ratio_pct:.1f}% >= {kill.max_margin_ratio_pct}%", info))
        elif needs_topup(m, margin_cfg):
            actions.append(RiskAction("topup", "margin ratio / liquidation distance beyond top-up trigger", info))
        if ratio_pct >= margin_cfg.alert_margin_ratio_pct:
            actions.append(RiskAction("alert", f"margin ratio {ratio_pct:.1f}% approaching liquidation", info))

    # -- basis ---------------------------------------------------------------------------
    if inp.basis_pct is not None and abs(inp.basis_pct) > kill.max_abs_basis_pct:
        if state.basis_breach_since_ms is None:
            state.basis_breach_since_ms = now
        if inp.in_position and _sustained(state.basis_breach_since_ms, now, kill.basis_sustain_s):
            actions.append(RiskAction("kill", f"spot-perp basis {inp.basis_pct:.3f}% beyond +/-{kill.max_abs_basis_pct}%", {"basis_pct": inp.basis_pct}))
    else:
        state.basis_breach_since_ms = None

    # -- funding strongly negative ------------------------------------------------------------
    thr = kill.funding_strong_negative_pct / PCT
    if inp.predicted_rate is not None and inp.predicted_rate <= thr:
        if state.funding_breach_since_ms is None:
            state.funding_breach_since_ms = now
        if inp.in_position and _sustained(state.funding_breach_since_ms, now, kill.funding_negative_sustain_s):
            actions.append(
                RiskAction("kill", f"predicted funding {inp.predicted_rate * PCT:.4f}% <= {kill.funding_strong_negative_pct}%", {"predicted_rate": inp.predicted_rate})
            )
    else:
        state.funding_breach_since_ms = None

    # -- drawdown in AUD ------------------------------------------------------------------------
    if inp.drawdown_metric_aud is not None:
        peak = state.peak_drawdown_metric_aud
        state.peak_drawdown_metric_aud = inp.drawdown_metric_aud if peak is None else max(peak, inp.drawdown_metric_aud)
        dd = state.peak_drawdown_metric_aud - inp.drawdown_metric_aud
        if dd > kill.max_drawdown_aud and not state.halted:
            actions.append(RiskAction("kill", f"AUD drawdown {dd:.2f} > {kill.max_drawdown_aud} ({kill.drawdown_basis} basis)", {"drawdown_aud": dd}))
    return actions


def fire_kill(state: RiskState, reason: str, now_ms: int, in_position: bool) -> None:
    state.halted = True
    state.halt_reason = reason
    state.halted_at_ms = now_ms
    state.flatten_pending = in_position


def reset_kill(state: RiskState) -> None:
    """Clear a fired kill switch (after a human review, or the backtest cooldown).

    The drawdown reference re-arms from the equity at the next check: keeping the
    old peak would re-fire the drawdown kill on the first check after every reset,
    so the bot could never resume (and a backtest would churn in and out)."""
    state.peak_drawdown_metric_aud = None
    state.halted = False
    state.halt_reason = None
    state.halted_at_ms = None
    state.flatten_pending = False
    state.basis_breach_since_ms = None
    state.funding_breach_since_ms = None
    state.stale_since_ms = None
