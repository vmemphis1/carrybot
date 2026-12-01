"""Delta-neutral funding carry: long spot BTC + short BTC perp of equal notional.

This is the ONLY strategy. The functions here are pure (no I/O) so the live
engine and the backtest take identical decisions from identical inputs.

Conservative funding estimate, per funding interval:
    m = min(current predicted rate, mean of the last N SETTLED rates)
    expected_rate = m * haircut   if m > 0
                  = m             otherwise (shrinking a negative rate would flatter it)

ENTER (when flat) if   expected_rate * n_hold * notional  >  round_trip_cost * safety_margin
EXIT  (when held) if   predicted rate < 0 at K consecutive decision points
                  or   forward_rate * n_exit * notional < exit_cost * (1 + buffer)
                       (only after min_hold_intervals: hysteresis)
A cooldown blocks re-entry for a few intervals after any exit (hysteresis).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any

from carrybot.config import PCT, StrategyCfg
from carrybot.timeutil import MS_PER_DAY


class Action(str, Enum):
    ENTER = "enter"
    EXIT = "exit"
    HOLD = "hold"
    STAY_FLAT = "stay_flat"
    BLOCKED = "blocked"


@dataclass(frozen=True)
class RateEstimate:
    predicted: float
    trailing_mean: float | None
    conservative: float | None  # entry estimator
    exit_rate: float | None  # forward-carry exit estimator


def haircut_positive(rate: float, haircut: float) -> float:
    return rate * haircut if rate > 0 else rate


def estimate_rates(predicted: float, trailing: list[float], cfg: StrategyCfg) -> RateEstimate:
    if len(trailing) < cfg.trailing_settled_n:
        return RateEstimate(predicted, None, None, None)
    window = trailing[-cfg.trailing_settled_n :]
    mean = sum(window) / len(window)
    conservative = haircut_positive(min(predicted, mean), cfg.haircut)
    exit_rate = haircut_positive(mean, cfg.haircut) if cfg.exit_rate_estimator == "trailing" else conservative
    return RateEstimate(predicted, mean, conservative, exit_rate)


def intervals_in(days: float, interval_ms: int) -> int:
    return max(1, round(days * MS_PER_DAY / interval_ms))


@dataclass
class StrategyState:
    """Persisted between decisions (and across restarts)."""

    consecutive_negative: int = 0
    intervals_held: int = 0
    intervals_since_exit: int | None = None
    last_decision_funding_time_ms: int | None = None
    pending_exit: dict[str, Any] | None = None  # {"execute_at_ms", "reason", "decision_id"}
    round_trip_id: str | None = None
    entry_decision_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any] | None) -> "StrategyState":
        return cls(**d) if d else cls()


@dataclass(frozen=True)
class DecisionInputs:
    funding_time_ms: int
    interval_ms: int
    predicted_rate: float
    trailing_rates: list[float]
    in_position: bool
    intervals_held: int
    intervals_since_exit: int | None
    consecutive_negative_before: int
    notional_usdt: float  # position notional if held, else the notional the bot would open
    round_trip_cost_usdt: float  # entry + exit, both legs, fees + slippage (+ leg-risk reserve)
    exit_cost_usdt: float  # cost to close (the current position, or the would-be position)
    halted: bool = False
    blocked_reasons: tuple[str, ...] = ()


@dataclass(frozen=True)
class Decision:
    action: Action
    reason: str
    rates: RateEstimate
    n_hold: int
    n_exit: int
    expected_funding_hold_usdt: float | None
    entry_hurdle_usdt: float
    forward_carry_usdt: float | None
    exit_threshold_usdt: float
    predicted_net_horizon_usdt: float | None  # expected funding over the holding period - round trip
    consecutive_negative_after: int
    defer_exit: bool = False
    checks: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["action"] = self.action.value
        return d


def decide(inp: DecisionInputs, cfg: StrategyCfg) -> Decision:
    rates = estimate_rates(inp.predicted_rate, inp.trailing_rates, cfg)
    n_hold = intervals_in(cfg.holding_period_days, inp.interval_ms)
    n_exit = intervals_in(cfg.exit_lookahead_days, inp.interval_ms)
    hurdle = inp.round_trip_cost_usdt * cfg.entry_safety_margin
    exit_threshold = inp.exit_cost_usdt * (1.0 + cfg.exit_buffer_pct / PCT)

    def result(action: Action, reason: str, neg_after: int, **kw: Any) -> Decision:
        exp_hold = rates.conservative * n_hold * inp.notional_usdt if rates.conservative is not None else None
        fwd = rates.exit_rate * n_exit * inp.notional_usdt if rates.exit_rate is not None else None
        net = exp_hold - inp.round_trip_cost_usdt if exp_hold is not None else None
        return Decision(
            action=action,
            reason=reason,
            rates=rates,
            n_hold=n_hold,
            n_exit=n_exit,
            expected_funding_hold_usdt=exp_hold,
            entry_hurdle_usdt=hurdle,
            forward_carry_usdt=fwd,
            exit_threshold_usdt=exit_threshold,
            predicted_net_horizon_usdt=net,
            consecutive_negative_after=neg_after,
            **kw,
        )

    before = inp.consecutive_negative_before
    if inp.halted:
        return result(Action.BLOCKED, "kill switch halted: run `carrybot reset-kill` after review", before)
    if inp.blocked_reasons:
        return result(Action.BLOCKED, "no decision: " + "; ".join(inp.blocked_reasons), before)

    neg_after = before + 1 if inp.predicted_rate < 0 else 0
    if rates.conservative is None:
        return result(Action.BLOCKED, f"need {cfg.trailing_settled_n} settled rates for the trailing average", neg_after)

    exp_hold = rates.conservative * n_hold * inp.notional_usdt
    fwd = rates.exit_rate * n_exit * inp.notional_usdt
    checks = {
        "expected_funding_hold_usdt": exp_hold,
        "entry_hurdle_usdt": hurdle,
        "forward_carry_usdt": fwd,
        "exit_threshold_usdt": exit_threshold,
        "negative_streak": neg_after,
        "min_hold_met": inp.intervals_held >= cfg.min_hold_intervals,
    }

    if inp.in_position:
        if neg_after >= cfg.exit_negative_predicted_k:
            return result(Action.EXIT, f"predicted funding negative at {neg_after} consecutive decisions", neg_after, checks=checks)
        if inp.intervals_held >= cfg.min_hold_intervals and fwd < exit_threshold:
            defer = cfg.defer_positive_funding_exits and inp.predicted_rate > 0
            return result(
                Action.EXIT,
                f"forward carry {fwd:.2f} < exit costs x buffer {exit_threshold:.2f} USDT",
                neg_after,
                defer_exit=defer,
                checks=checks,
            )
        return result(Action.HOLD, "carry still covers exit costs", neg_after, checks=checks)

    if inp.intervals_since_exit is not None and inp.intervals_since_exit < cfg.reentry_cooldown_intervals:
        return result(Action.STAY_FLAT, f"re-entry cooldown ({inp.intervals_since_exit}/{cfg.reentry_cooldown_intervals} intervals)", neg_after, checks=checks)
    if inp.notional_usdt <= 0:
        return result(Action.STAY_FLAT, "capital too small for the exchange minimum order", neg_after, checks=checks)
    if rates.conservative > 0 and exp_hold > hurdle:
        return result(Action.ENTER, f"expected funding {exp_hold:.2f} > round trip x margin {hurdle:.2f} USDT", neg_after, checks=checks)
    return result(Action.STAY_FLAT, f"expected funding {exp_hold:.2f} <= hurdle {hurdle:.2f} USDT", neg_after, checks=checks)


def advance_state(state: StrategyState, decision: Decision) -> None:
    """Update interval counters after a decision point (call once per funding interval)."""
    state.consecutive_negative = decision.consecutive_negative_after
    if decision.action is Action.BLOCKED:
        return
    if decision.action is Action.HOLD:
        state.intervals_held += 1
    elif decision.action is Action.STAY_FLAT and state.intervals_since_exit is not None:
        state.intervals_since_exit += 1
