"""The single config file is complete, strict and validated."""

from __future__ import annotations

import warnings

import pytest
import yaml
from pydantic import ValidationError

from carrybot.config import Config, exit_to_entry_threshold_ratio
from tests.conftest import ROOT, override


def raw():
    return yaml.safe_load((ROOT / "config.yaml").read_text())


def test_default_config_loads(cfg):
    assert cfg.position.leverage == 1.0
    assert cfg.execution.latency_ms == 250
    assert cfg.strategy.haircut == 0.7
    assert cfg.strategy.holding_period_days == 21
    assert cfg.strategy.entry_safety_margin == 1.5
    assert cfg.strategy.exit_negative_predicted_k == 3
    assert cfg.rebalance.threshold_pct == 2.0
    assert cfg.feeds.max_staleness_s == 5
    assert cfg.fees.fill_liquidity == "taker"


def test_missing_key_is_an_error():
    d = raw()
    del d["strategy"]["haircut"]
    with pytest.raises(ValidationError):
        Config.model_validate(d)


def test_unknown_key_is_an_error():
    d = raw()
    d["strategy"]["mystery_param"] = 1
    with pytest.raises(ValidationError):
        Config.model_validate(d)


@pytest.mark.parametrize("lev,maxlev", [(3.0, 2.0), (2.5, 2.0), (1.5, 3.0), (0.5, 2.0)])
def test_leverage_bounds(lev, maxlev):
    d = raw()
    d["position"]["leverage"] = lev
    d["position"]["max_leverage"] = maxlev
    with pytest.raises(ValidationError):
        Config.model_validate(d)


def test_two_x_allowed():
    d = raw()
    d["position"]["leverage"] = 2.0
    Config.model_validate(d)


def test_margin_thresholds_must_escalate():
    d = raw()
    d["margin"]["topup_margin_ratio_pct"] = 80  # above kill threshold 70
    with pytest.raises(ValidationError):
        Config.model_validate(d)


def test_hysteresis_band_exists_by_default(cfg):
    assert exit_to_entry_threshold_ratio(cfg) < 1.0


def test_inverted_hysteresis_warns(cfg):
    with warnings.catch_warnings(record=True) as w:
        warnings.simplefilter("always")
        override(cfg, strategy={"exit_lookahead_days": 3})
    assert any("churn" in str(x.message) for x in w)


def test_params_hash_changes_with_strategy_param(cfg):
    other = override(cfg, strategy={"haircut": 0.6})
    assert other.strategy_params_hash() != cfg.strategy_params_hash()
    same = override(cfg, reports={"daily_report_hour": 3})
    assert same.strategy_params_hash() == cfg.strategy_params_hash()
