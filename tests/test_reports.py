"""Status view, daily report and chart helpers."""

from __future__ import annotations

import asyncio

from carrybot.reports import svg
from carrybot.reports.daily import write_daily_report
from carrybot.reports.status import render_status
from tests.conftest import override
from tests.engine_harness import Harness
from tests.test_engine_integration import past_settlement, seed_history, to_decision


def _run_scenario(cfg, tmp_path):
    h = Harness(cfg, log_dir=str(tmp_path / "logs"))
    seed_history(h.mkt)

    async def go():
        await h.engine.startup()
        await h.advance(60_000)
        for _ in range(3):
            t = await to_decision(h)
            h.mkt.settled[t] = 0.0002
            await past_settlement(h, t)

    asyncio.run(go())
    return h


def test_status_view_shows_required_fields(cfg, tmp_path):
    c = override(cfg, reports={"console_status_interval_s": 0, "daily_report_hour": 23, "dir": str(tmp_path / "rep")},
                 programme={"log_dir": str(tmp_path / "logs")})
    h = _run_scenario(c, tmp_path)
    out = render_status(h.db.get_kv("status"), c, now_local_ms=h.clock.t)
    for needle in ("PAPER TRADING", "spot long", "perp short", "net delta", "margin", "next funding", "predicted rate",
                   "cumulative funding", "cumulative costs", "net P&L", "EXCESS", "AUD/USDT"):
        assert needle in out, needle


def test_daily_report_written_with_all_sections(cfg, tmp_path):
    c = override(cfg, reports={"console_status_interval_s": 0, "daily_report_hour": 23, "dir": str(tmp_path / "rep")},
                 programme={"log_dir": str(tmp_path / "logs")})
    h = _run_scenario(c, tmp_path)
    path = write_daily_report(h.db, c, now_ms=h.clock.t)
    html = path.read_text()
    for needle in ("Paper trading, simulation only", "Equity curve", "Predicted vs realised: summary", "Calibration",
                   "Prediction error distribution", "Costs: predicted vs realised", "Funding rate: predicted vs settled",
                   "Table view", "prefers-color-scheme:dark"):
        assert needle in html, needle
    md = path.with_suffix(".md").read_text()
    assert "Prediction reliability" in md and "hit rate" in md


def test_labels_are_escaped(cfg, tmp_path):
    out = svg.line_chart("x", "<script>alert(1)</script>", "s", [{"name": "<img src=x onerror=1>", "color": "red", "points": [(0, 1.0), (1, 2.0)]}], y_unit="u")
    assert "<script>alert" not in out and "<img src=x" not in out
    assert "&lt;img src=x" in out


def test_nice_ticks_cover_range_and_are_round():
    t = svg.nice_ticks(-123.0, 456.0)
    assert t[0] <= -123.0 and t[-1] >= 456.0
    step = t[1] - t[0]
    assert all(abs((b - a) - step) < 1e-9 for a, b in zip(t, t[1:]))
    assert step in (100.0, 200.0, 250.0)


def test_fmt_num_never_negative_zero():
    assert svg.fmt_num(-0.0001, 2) == "0.00"
    assert svg.fmt_num(12_345.0) == "12.3K"
    assert svg.fmt_num(950.0) == "950"
