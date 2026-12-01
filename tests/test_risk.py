"""Kill switches (each with a logged reason) and margin actions."""

from __future__ import annotations

from carrybot.sim.margin import MarginState
from carrybot.sim.risk import RiskInputs, RiskState, evaluate_risk, fire_kill, reset_kill

T0 = 1_800_000_000_000


def margin(ratio=0.004, dist=99.0, notional=6_000.0):
    return MarginState(6_000, 0, 0, 6_000, notional, ratio * 6_000, ratio, 120_000.0, dist)


def ri(now=T0, fresh=True, in_position=True, m=None, basis=0.01, pred=0.0001, dd=0.0):
    return RiskInputs(now, fresh, in_position, m if m is not None else margin(), basis, pred, dd)


def kinds(actions):
    return [a.kind for a in actions]


def test_quiet_market_no_actions(cfg):
    assert evaluate_risk(ri(), RiskState(), cfg.kill_switch, cfg.margin) == []


def test_stale_data_kill_after_limit_only_in_position(cfg):
    st = RiskState()
    assert evaluate_risk(ri(fresh=False), st, cfg.kill_switch, cfg.margin) == []
    later = T0 + int(cfg.kill_switch.max_stale_minutes * 60_000)
    acts = evaluate_risk(ri(now=later, fresh=False), st, cfg.kill_switch, cfg.margin)
    assert kinds(acts) == ["kill"] and "stale" in acts[0].reason
    flat = RiskState()
    evaluate_risk(ri(fresh=False, in_position=False), flat, cfg.kill_switch, cfg.margin)
    assert evaluate_risk(ri(now=later, fresh=False, in_position=False), flat, cfg.kill_switch, cfg.margin) == []


def test_fresh_data_resets_stale_timer(cfg):
    st = RiskState()
    evaluate_risk(ri(fresh=False), st, cfg.kill_switch, cfg.margin)
    evaluate_risk(ri(now=T0 + 1000), st, cfg.kill_switch, cfg.margin)
    assert st.stale_since_ms is None


def test_margin_kill_topup_alert_and_liquidation(cfg):
    kill_ratio = cfg.kill_switch.max_margin_ratio_pct / 100
    acts = evaluate_risk(ri(m=margin(ratio=kill_ratio + 0.01)), RiskState(), cfg.kill_switch, cfg.margin)
    assert "kill" in kinds(acts) and "alert" in kinds(acts)
    topup_ratio = cfg.margin.topup_margin_ratio_pct / 100
    acts = evaluate_risk(ri(m=margin(ratio=topup_ratio + 0.01)), RiskState(), cfg.kill_switch, cfg.margin)
    assert "topup" in kinds(acts) and "kill" not in kinds(acts)
    acts = evaluate_risk(ri(m=margin(ratio=0.01, dist=cfg.margin.min_liquidation_distance_pct - 1)), RiskState(), cfg.kill_switch, cfg.margin)
    assert kinds(acts) == ["topup"]
    acts = evaluate_risk(ri(m=margin(ratio=1.2)), RiskState(), cfg.kill_switch, cfg.margin)
    assert "liquidate" in kinds(acts)


def test_basis_kill_requires_sustained_breach(cfg):
    st = RiskState()
    wide = cfg.kill_switch.max_abs_basis_pct + 0.2
    assert evaluate_risk(ri(basis=-wide), st, cfg.kill_switch, cfg.margin) == []
    mid = T0 + int(cfg.kill_switch.basis_sustain_s * 1000) - 1
    assert evaluate_risk(ri(now=mid, basis=-wide), st, cfg.kill_switch, cfg.margin) == []
    end = T0 + int(cfg.kill_switch.basis_sustain_s * 1000)
    acts = evaluate_risk(ri(now=end, basis=-wide), st, cfg.kill_switch, cfg.margin)
    assert kinds(acts) == ["kill"] and "basis" in acts[0].reason


def test_basis_spike_that_reverts_resets(cfg):
    st = RiskState()
    wide = cfg.kill_switch.max_abs_basis_pct + 0.2
    evaluate_risk(ri(basis=wide), st, cfg.kill_switch, cfg.margin)
    evaluate_risk(ri(now=T0 + 1000, basis=0.01), st, cfg.kill_switch, cfg.margin)
    assert st.basis_breach_since_ms is None


def test_funding_strongly_negative_kill(cfg):
    st = RiskState()
    rate = cfg.kill_switch.funding_strong_negative_pct / 100 - 0.0001
    evaluate_risk(ri(pred=rate), st, cfg.kill_switch, cfg.margin)
    acts = evaluate_risk(ri(now=T0 + int(cfg.kill_switch.funding_negative_sustain_s * 1000), pred=rate), st, cfg.kill_switch, cfg.margin)
    assert kinds(acts) == ["kill"] and "funding" in acts[0].reason


def test_mildly_negative_funding_is_not_a_kill(cfg):
    st = RiskState()
    for i in range(10):
        assert evaluate_risk(ri(now=T0 + i * 60_000, pred=-0.00005), st, cfg.kill_switch, cfg.margin) == []


def test_drawdown_kill_tracks_peak(cfg):
    st = RiskState()
    evaluate_risk(ri(dd=500.0), st, cfg.kill_switch, cfg.margin)
    assert st.peak_drawdown_metric_aud == 500.0
    assert evaluate_risk(ri(dd=500.0 - cfg.kill_switch.max_drawdown_aud + 1), st, cfg.kill_switch, cfg.margin) == []
    acts = evaluate_risk(ri(dd=500.0 - cfg.kill_switch.max_drawdown_aud - 1), st, cfg.kill_switch, cfg.margin)
    assert kinds(acts) == ["kill"] and "drawdown" in acts[0].reason


def test_drawdown_skipped_when_fx_stale(cfg):
    st = RiskState()
    evaluate_risk(ri(dd=None), st, cfg.kill_switch, cfg.margin)
    assert st.peak_drawdown_metric_aud is None


def test_fire_and_reset(cfg):
    st = RiskState()
    fire_kill(st, "test", T0, in_position=True)
    assert st.halted and st.flatten_pending and st.halt_reason == "test"
    reset_kill(st)
    assert not st.halted and not st.flatten_pending


def test_reset_rearms_the_drawdown_limit_from_current_equity(cfg):
    """After a reviewed reset the drawdown limit counts from the equity at the reset;
    keeping the old peak would re-fire on the first check and the bot could never resume."""
    st = RiskState()
    limit = cfg.kill_switch.max_drawdown_aud
    evaluate_risk(ri(dd=0.0), st, cfg.kill_switch, cfg.margin)
    acts = evaluate_risk(ri(dd=-limit - 1), st, cfg.kill_switch, cfg.margin)
    assert kinds(acts) == ["kill"]
    fire_kill(st, acts[0].reason, T0, in_position=True)
    reset_kill(st)
    assert st.peak_drawdown_metric_aud is None
    assert evaluate_risk(ri(dd=-limit - 1), st, cfg.kill_switch, cfg.margin) == []  # new reference, no instant re-fire
    acts = evaluate_risk(ri(dd=-2 * limit - 2), st, cfg.kill_switch, cfg.margin)  # a further full-limit loss still kills
    assert kinds(acts) == ["kill"]
