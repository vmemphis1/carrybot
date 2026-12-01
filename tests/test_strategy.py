"""Entry/exit rules, hysteresis, deferred exits and the conservative estimator."""

from __future__ import annotations

import pytest

from carrybot.strategy.carry import Action, DecisionInputs, StrategyState, advance_state, decide, estimate_rates, intervals_in
from tests.conftest import override

H8 = 8 * 3600 * 1000
N = 10_000.0  # notional USDT
RT = 32.0  # round-trip cost USDT
EXIT = 16.0  # exit cost USDT


def inp(predicted=0.0001, trailing=0.0001, in_position=False, held=0, since_exit=None, neg_before=0, n_trailing=21, **kw):
    return DecisionInputs(
        funding_time_ms=H8 * 100,
        interval_ms=H8,
        predicted_rate=predicted,
        trailing_rates=[trailing] * n_trailing,
        in_position=in_position,
        intervals_held=held,
        intervals_since_exit=since_exit,
        consecutive_negative_before=neg_before,
        notional_usdt=N,
        round_trip_cost_usdt=RT,
        exit_cost_usdt=EXIT,
        **kw,
    )


def test_conservative_estimate_is_min_times_haircut(cfg):
    r = estimate_rates(0.0002, [0.00015] * 21, cfg.strategy)
    assert r.trailing_mean == pytest.approx(0.00015)
    assert r.conservative == pytest.approx(0.00015 * 0.7)
    r2 = estimate_rates(0.00005, [0.0003] * 21, cfg.strategy)
    assert r2.conservative == pytest.approx(0.00005 * 0.7)


def test_negative_rate_is_not_haircut(cfg):
    r = estimate_rates(-0.0002, [0.0001] * 21, cfg.strategy)
    assert r.conservative == pytest.approx(-0.0002)  # not -0.00014


def test_trailing_uses_last_n(cfg):
    r = estimate_rates(1.0, [9.0] * 5 + [0.0001] * 21, cfg.strategy)
    assert r.trailing_mean == pytest.approx(0.0001)


def test_intervals_in_holding_period():
    assert intervals_in(21, H8) == 63
    assert intervals_in(21, 4 * 3600 * 1000) == 126


def test_enter_when_expected_funding_beats_costs_times_margin(cfg):
    d = decide(inp(predicted=0.0002, trailing=0.00015), cfg.strategy)
    assert d.action is Action.ENTER
    assert d.expected_funding_hold_usdt == pytest.approx(0.000105 * 63 * N)
    assert d.entry_hurdle_usdt == pytest.approx(RT * 1.5)
    assert d.predicted_net_horizon_usdt == pytest.approx(0.000105 * 63 * N - RT)


def test_no_entry_at_baseline_funding_with_retail_fees(cfg):
    d = decide(inp(predicted=0.0001, trailing=0.0001), cfg.strategy)
    assert d.action is Action.STAY_FLAT  # 0.00007*63*10k = 44.1 < 48


def test_no_entry_when_predicted_below_trailing(cfg):
    assert decide(inp(predicted=0.00005, trailing=0.0003), cfg.strategy).action is Action.STAY_FLAT


def test_no_entry_on_negative_prediction(cfg):
    assert decide(inp(predicted=-0.0001, trailing=0.0005), cfg.strategy).action is Action.STAY_FLAT


def test_blocked_without_enough_history(cfg):
    assert decide(inp(n_trailing=5), cfg.strategy).action is Action.BLOCKED


def test_blocked_when_halted_or_stale_and_streak_untouched(cfg):
    d = decide(inp(predicted=-0.001, neg_before=2, halted=True), cfg.strategy)
    assert d.action is Action.BLOCKED and d.consecutive_negative_after == 2
    d2 = decide(inp(predicted=-0.001, neg_before=2, blocked_reasons=("perp_book stale",)), cfg.strategy)
    assert d2.action is Action.BLOCKED and "perp_book stale" in d2.reason and d2.consecutive_negative_after == 2


def test_hold_inside_hysteresis_band(cfg):
    # at baseline 0.01%/8h the bot would NOT enter, but once in it keeps holding
    d = decide(inp(predicted=0.0001, trailing=0.0001, in_position=True, held=10), cfg.strategy)
    assert d.action is Action.HOLD
    assert d.forward_carry_usdt == pytest.approx(0.00007 * 63 * N)
    assert d.exit_threshold_usdt == pytest.approx(EXIT * 1.5)


def test_exit_when_forward_carry_below_exit_costs_plus_buffer(cfg):
    d = decide(inp(predicted=0.00002, trailing=0.00003, in_position=True, held=5), cfg.strategy)
    assert d.action is Action.EXIT and "forward carry" in d.reason
    assert d.defer_exit  # predicted still positive: collect this funding first


def test_carry_exit_waits_for_min_hold(cfg):
    d = decide(inp(predicted=0.00002, trailing=0.00003, in_position=True, held=1), cfg.strategy)
    assert d.action is Action.HOLD


def test_exit_after_k_consecutive_negative_predictions(cfg):
    d = decide(inp(predicted=-0.00001, trailing=0.0002, in_position=True, held=0, neg_before=2), cfg.strategy)
    assert d.action is Action.EXIT and d.consecutive_negative_after == 3 and not d.defer_exit


def test_k_streak_resets_on_positive(cfg):
    d = decide(inp(predicted=0.0001, trailing=0.0002, in_position=True, held=5, neg_before=2), cfg.strategy)
    assert d.action is Action.HOLD and d.consecutive_negative_after == 0


def test_two_negatives_do_not_exit(cfg):
    d = decide(inp(predicted=-0.00001, trailing=0.0002, in_position=True, held=5, neg_before=1), cfg.strategy)
    assert d.action is Action.HOLD and d.consecutive_negative_after == 2


def test_reentry_cooldown(cfg):
    hot = dict(predicted=0.0005, trailing=0.0005)
    assert decide(inp(since_exit=1, **hot), cfg.strategy).action is Action.STAY_FLAT
    assert decide(inp(since_exit=3, **hot), cfg.strategy).action is Action.ENTER


def test_no_defer_when_disabled(cfg):
    c = override(cfg, strategy={"defer_positive_funding_exits": False})
    d = decide(inp(predicted=0.00002, trailing=0.00003, in_position=True, held=5), c.strategy)
    assert d.action is Action.EXIT and not d.defer_exit


def test_hysteresis_prevents_churn_on_oscillating_funding(cfg):
    """Rates oscillating around the entry threshold: one entry, no flip-flopping."""
    state = StrategyState()
    in_pos, entries, exits = False, 0, 0
    rates = [0.00012, 0.00010] * 60
    history = [0.00011] * 21
    for r in rates:
        d = decide(
            DecisionInputs(H8, H8, r, history, in_pos, state.intervals_held, state.intervals_since_exit, state.consecutive_negative, N, RT, EXIT),
            cfg.strategy,
        )
        advance_state(state, d)
        if d.action is Action.ENTER:
            in_pos, entries, state.intervals_held = True, entries + 1, 0
        elif d.action is Action.EXIT:
            in_pos, exits, state.intervals_since_exit = False, exits + 1, 0
        history = history[1:] + [r]
    assert entries == 1 and exits == 0


def test_without_hysteresis_band_it_would_churn(cfg):
    """Control: a deliberately inverted exit bar does flip-flop (so the test above is meaningful)."""
    import warnings

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        c = override(cfg, strategy={"exit_lookahead_days": 2, "min_hold_intervals": 0, "reentry_cooldown_intervals": 0, "exit_rate_estimator": "conservative", "defer_positive_funding_exits": False})
    state, in_pos, trades = StrategyState(), False, 0
    history = [0.00011] * 21
    for r in [0.00012, 0.00010] * 20:
        d = decide(DecisionInputs(H8, H8, r, history, in_pos, state.intervals_held, state.intervals_since_exit, state.consecutive_negative, N, RT, EXIT), c.strategy)
        advance_state(state, d)
        if d.action in (Action.ENTER, Action.EXIT):
            in_pos, trades = d.action is Action.ENTER, trades + 1
            state.intervals_held, state.intervals_since_exit = 0, (None if in_pos else 0)
        history = history[1:] + [r]
    assert trades > 5
