"""`carrybot study`: grid, selection rule, lever effects, live refusals, report rendering."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from carrybot.backtest import study
from carrybot.backtest.fx_history import FxSeries
from carrybot.backtest.predicted import reconstruct
from carrybot.backtest.split import compute_split
from carrybot.backtest.study_report import write_study_report
from carrybot.cli import live_refusals
from carrybot.config import apply_profile, with_overrides
from tests.test_backtest import synthetic
from tests.test_basis import contract

METRIC = "excess_vs_hist_cash_ex_fx_aud"


def row(name, metric, dd=100.0, liq=0, fee="a", lev=1.0, idle="usdt"):
    return {"variant": name, "fee": fee, "leverage": lev, "idle": idle,
            "summary": {METRIC: metric, "max_drawdown_strategy_aud": dd, "count_liquidations": liq}}


def test_variant_grid_covers_every_combination_and_validates(cfg):
    vs = study.variants(cfg)
    st = cfg.study
    assert len(vs) == len(st.fee_scenarios) * len(st.leverage) * len(st.idle_capital)
    assert len({v.name for v in vs}) == len(vs)
    for v in vs:
        c = with_overrides(cfg, v.overrides)  # every variant must be a valid config
        assert c.position.leverage == v.leverage and c.programme.idle_capital == v.idle


def test_selection_excludes_liquidations_and_breaks_ties_on_drawdown():
    rows = [row("best but liquidated", 900, liq=1), row("tie, deep DD", 500, dd=400), row("tie, shallow DD", 500, dd=150), row("worse", 100)]
    assert study.select(rows, METRIC, disqualify_liquidations=True)["variant"] == "tie, shallow DD"
    assert study.select(rows, METRIC, disqualify_liquidations=False)["variant"] == "best but liquidated"
    assert study.select([row("only", 50, liq=2)], METRIC, True) is None


def test_lever_effects_compare_one_lever_with_the_others_fixed():
    rows = [row("", m, fee=f, lev=lv, idle=i) for f, lv, i, m in [
        ("a", 1.0, "usdt", 0), ("b", 1.0, "usdt", 30), ("a", 2.0, "usdt", 10), ("b", 2.0, "usdt", 50),
        ("a", 1.0, "aud", -20), ("b", 1.0, "aud", 5), ("a", 2.0, "aud", -15), ("b", 2.0, "aud", 40)]]
    eff = {e["lever"]: e for e in study.lever_effects(rows, METRIC)}
    fee = eff["fees/execution: a -> b"]
    assert fee["n_pairs"] == 4 and fee["helped"] == 4 and fee["mean_change_aud"] == pytest.approx((30 + 40 + 25 + 55) / 4)
    assert eff["leverage: 1x -> 2x"]["mean_change_aud"] == pytest.approx((10 + 20 + 5 + 35) / 4)
    assert eff["idle capital: usdt -> aud"]["helped"] == 0


def test_live_bot_refuses_backtest_only_settings(cfg):
    assert live_refusals(cfg) == []
    assert any("aud" in r for r in live_refusals(with_overrides(cfg, {"programme": {"idle_capital": "aud"}})))
    assert any("maker_hedge" in r for r in live_refusals(with_overrides(cfg, {"execution": {"perp_order_type": "maker_hedge"}})))
    assert any("research-only" in r for r in live_refusals(apply_profile(cfg, "ETH")))


def test_study_cells_run_and_the_report_renders(cfg, tmp_path):
    """End to end on synthetic data: in-sample variants for both modules, selection,
    an out-of-sample run, and every report format (guards the real run's last step)."""
    small = with_overrides(cfg, {"study": {"leverage": [1.0], "idle_capital": ["usdt", "aud"]}})
    d = synthetic(days=90, premium=0.0012, settled=0.0006)
    c = contract(d, "BTCUSDT_TEST9", 0, 85, basis_start_pct=6.0)
    split = compute_split(d, cfg.backtest.in_sample_fraction)
    study._G.update(cfg=small, data=d, pred=reconstruct(d, small.backtest), fx=FxSeries(None, 1.5), contracts=[c])
    cells = []
    for module in ("carry", "basis"):
        cell = study.StudyCell("BTC", "BTCUSDT", module, True, split=split, accuracy={"at_decision_mae_bps": 0.0},
                               first_contract_ms=d.t0, n_contracts=1)
        cell.is_rows = [study._run_is((module, v, split.is_start_idx, split.is_end_idx)) for v in study.variants(small)]
        assert len(cell.is_rows) == len(cfg.study.fee_scenarios) * 2 and all(r["curve"] for r in cell.is_rows)
        cell.selected = study.select(cell.is_rows, METRIC, True)
        assert cell.selected is not None
        vcfg = with_overrides(small, cell.selected["overrides"])
        res = study._segment(module, vcfg, split.oos_start_idx, split.oos_end_idx, "out-of-sample").run()
        cell.oos_result, cell.oos_cfg, cell.ledger_note = res, vcfg, "first out-of-sample evaluation of this window"
        cell.oos = {"summary": res.summary, "reliability": study.compact_reliability(res, vcfg, module), "curve": study.daily_curve(res),
                    "params_hash": vcfg.strategy_params_hash()}
        cells.append(cell)
    cells.append(study.StudyCell("SOL", "SOLUSDT", "basis", False, note="no quarterlies"))
    path = write_study_report(small, cells, datetime.now(UTC), False, str(tmp_path))
    html = path.read_text()
    assert "In-sample: all variants" in html and "Disclosures and assumptions" in html and "[SELECTED]" in html
    assert "no quarterlies" in html
    assert path.with_suffix(".md").exists() and path.with_suffix(".json").exists()
