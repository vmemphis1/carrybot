"""End-to-end: the real LiveEngine on a scripted market with a fake clock (no network)."""

from __future__ import annotations

import pytest

from carrybot.reliability.metrics import reliability_report
from tests.conftest import override
from tests.engine_harness import H8, T0, Harness, Market_


@pytest.fixture
def ecfg(cfg, tmp_path):
    return override(cfg, reports={"console_status_interval_s": 0, "daily_report_hour": 23, "dir": str(tmp_path / "reports")},
                    programme={"log_dir": str(tmp_path / "logs")})


def seed_history(mkt: Market_, rate=0.0003, n=30):
    for k in range(1, n + 1):
        mkt.settled[T0 - k * H8] = rate


async def to_decision(h: Harness):
    """Advance until just past the next decision point."""
    t = h.next_funding()
    lead = int(h.cfg.strategy.decision_lead_s * 1000)
    await h.advance(t - lead - h.clock.t + 1000)
    return t


async def past_settlement(h: Harness, t: int):
    await h.advance(t + 120_000 - h.clock.t)


def kinds(h):
    return h.events.kinds()


def test_entry_books_actual_settled_funding_then_exits_on_negative_streak(ecfg, tmp_path):
    h = Harness(ecfg, log_dir=str(tmp_path / "logs"))
    seed_history(h.mkt)

    async def scenario():
        await h.engine.startup()
        await h.advance(60_000)
        assert "programme_start" in kinds(h)
        t1 = await to_decision(h)
        p = h.engine.portfolio
        assert p.perp_qty < 0 and p.spot_btc > 0, "should have entered"
        assert abs(p.net_delta_btc) < 0.0001
        trades = h.db.query("SELECT * FROM trades")
        assert [t["kind"] for t in trades] == ["entry"]
        assert len(h.db.query("SELECT * FROM fills")) == 2
        assert h.db.query("SELECT COUNT(*) AS n FROM book_snapshots")[0]["n"] >= 2

        # settlement: predicted was 0.0003, the exchange settles 0.00025 -> book 0.00025
        h.mkt.settled[t1] = 0.00025
        await past_settlement(h, t1)
        ev = h.db.query("SELECT * FROM funding_events WHERE funding_time_ms=?", (t1,))[0]
        assert ev["status"] == "settled" and ev["rate"] == 0.00025
        expected = -ev["perp_qty"] * ev["mark_price"] * 0.00025
        assert p.cum_funding == pytest.approx(expected)
        assert p.cum_funding != pytest.approx(-ev["perp_qty"] * ev["mark_price"] * 0.0003)

        # funding flips negative: exit after K=3 consecutive negative predictions
        h.mkt.predicted = -0.0001
        for _ in range(3):
            t = await to_decision(h)
            h.mkt.settled[t] = -0.0001
            await past_settlement(h, t)
        assert not h.engine.holding, "should have exited after 3 negative predictions"
        kinds_ = [t["kind"] for t in h.db.query("SELECT kind FROM trades ORDER BY ts_ms")]
        assert kinds_ == ["entry", "exit"]
        rt = h.db.query("SELECT * FROM round_trips")[0]
        assert rt["status"] == "closed" and rt["intervals_held"] >= 2
        # P&L identity on the closed round trip
        assert rt["realised_net_usdt"] == pytest.approx(rt["funding_usdt"] - rt["costs_usdt"] + rt["basis_pnl_usdt"])

        # a few more intervals so interval rows finalise, then the reliability report must build
        for _ in range(2):
            t = await to_decision(h)
            h.mkt.settled[t] = -0.0001
            await past_settlement(h, t)
        rep = reliability_report(h.db, ecfg.reliability)
        assert rep["counts"]["intervals"] >= 4
        assert rep["costs"]["by_market"]["spot"]["fills"] == 2
        assert rep["round_trips"]["n"] == 1

    h.run(scenario())
    assert (tmp_path / "logs" / "fills.jsonl").read_text().count("\n") == 4
    assert (tmp_path / "logs" / "decisions.jsonl").exists()


def test_predicted_funding_is_never_booked_while_unpublished(ecfg, tmp_path):
    mkt = Market_(publish_delay_ms=10 * H8)
    h = Harness(ecfg, mkt=mkt, log_dir=str(tmp_path / "logs"))
    seed_history(h.mkt)
    h.mkt.publish_delay_ms = 0

    async def scenario():
        await h.engine.startup()
        await h.advance(60_000)
        t1 = await to_decision(h)
        assert h.engine.portfolio.perp_qty < 0
        h.mkt.settled[t1] = 0.0002
        h.mkt.publish_delay_ms = 3 * 3600 * 1000  # exchange is late publishing
        await past_settlement(h, t1)
        assert h.engine.portfolio.cum_funding == 0.0
        assert h.db.query("SELECT status FROM funding_events WHERE funding_time_ms=?", (t1,))[0]["status"] == "pending"
        await h.advance(3 * 3600 * 1000)
        assert h.engine.portfolio.cum_funding > 0
        assert "settlement_missing" in kinds(h)  # alerted while waiting

    h.run(scenario())


def test_restart_resumes_position_and_settles_missed_funding(ecfg, tmp_path):
    db_path = tmp_path / "state.sqlite"
    h = Harness(ecfg, db_path=db_path, log_dir=str(tmp_path / "logs"))
    seed_history(h.mkt)

    async def first_run():
        await h.engine.startup()
        await h.advance(60_000)
        t1 = await to_decision(h)
        return t1

    t1 = h.run(first_run())
    qty = h.engine.portfolio.perp_qty
    assert qty < 0
    h.db.close()

    # bot is down across two funding timestamps; the exchange settles them meanwhile
    later = t1 + 2 * H8 + 10 * 60_000
    mkt2 = Market_(settled=dict(h.mkt.settled))
    mkt2.settled[t1] = 0.0003
    mkt2.settled[t1 + H8] = 0.0002
    h2 = Harness(ecfg, db_path=db_path, t0=later, mkt=mkt2, log_dir=str(tmp_path / "logs"))

    async def second_run():
        await h2.engine.startup()
        assert h2.engine.portfolio.perp_qty == pytest.approx(qty), "resumed the same simulated position"
        await h2.advance(120_000)

    h2.run(second_run())
    events = h2.db.query("SELECT funding_time_ms, status, rate, amount_usdt FROM funding_events ORDER BY funding_time_ms")
    settled = {e["funding_time_ms"]: e for e in events if e["status"] == "settled"}
    assert t1 in settled and t1 + H8 in settled
    assert settled[t1]["rate"] == 0.0003 and settled[t1 + H8]["rate"] == 0.0002
    assert h2.engine.portfolio.cum_funding == pytest.approx(settled[t1]["amount_usdt"] + settled[t1 + H8]["amount_usdt"])


def test_stale_data_blocks_decisions_then_kill_switch_flattens(ecfg, tmp_path):
    h = Harness(ecfg, log_dir=str(tmp_path / "logs"))
    seed_history(h.mkt)

    async def scenario():
        await h.engine.startup()
        await h.advance(60_000)
        await to_decision(h)
        assert h.engine.holding
        decisions_before = len(h.db.query("SELECT * FROM decisions"))
        h.mkt.frozen = True  # feeds die
        await h.advance(int((ecfg.kill_switch.max_stale_minutes + 1) * 60_000))
        assert "stale_data" in kinds(h)
        assert "kill_switch" in kinds(h)
        kill = next(e for e in h.events.events if e["kind"] == "kill_switch")
        assert "stale" in kill["message"]
        assert h.engine.holding, "cannot trade on dead data: exit waits for fresh data"
        assert len(h.db.query("SELECT * FROM decisions")) == decisions_before
        h.mkt.frozen = False
        await h.advance(60_000)
        assert not h.engine.holding
        assert h.db.query("SELECT kind FROM trades ORDER BY ts_ms DESC LIMIT 1")[0]["kind"] == "kill_exit"
        assert h.engine.risk_state.halted
        await to_decision(h)
        last = h.db.query("SELECT action, reason FROM decisions ORDER BY ts_ms DESC LIMIT 1")[0]
        assert last["action"] == "blocked" and "reset-kill" in last["reason"]

    h.run(scenario())


def test_basis_blowout_kill(ecfg, tmp_path):
    h = Harness(ecfg, log_dir=str(tmp_path / "logs"))
    seed_history(h.mkt)

    async def scenario():
        await h.engine.startup()
        await h.advance(60_000)
        await to_decision(h)
        assert h.engine.holding
        h.mkt.perp_mid = h.mkt.spot_mid * (1 + (ecfg.kill_switch.max_abs_basis_pct + 0.5) / 100)
        h.mkt.mark = h.mkt.perp_mid
        await h.advance(int(ecfg.kill_switch.basis_sustain_s * 1000) + 2 * 60_000)
        assert "kill_switch" in kinds(h)
        assert not h.engine.holding

    h.run(scenario())


def test_margin_topup_from_reserve_on_rally(ecfg, tmp_path):
    cfg2 = override(ecfg, position={"leverage": 2.0})
    h = Harness(cfg2, log_dir=str(tmp_path / "logs"))
    seed_history(h.mkt)

    async def scenario():
        await h.engine.startup()
        await h.advance(60_000)
        await to_decision(h)
        p = h.engine.portfolio
        wallet_before = p.fut_wallet
        # +30% rally: at 2x the liquidation distance falls below 20%
        for m in ("spot_mid", "perp_mid", "mark"):
            setattr(h.mkt, m, getattr(h.mkt, m) * 1.30)
        await h.advance(2 * 60_000)
        assert "forced_topup" in kinds(h) or "forced_deleverage" in kinds(h)
        assert p.fut_wallet > wallet_before
        st = h.engine._margin(h.engine._view(h.clock.t))
        assert st.liq_distance_pct >= cfg2.margin.min_liquidation_distance_pct - 1e-6
        assert h.engine.holding

    h.run(scenario())


def test_status_snapshot_contents(ecfg, tmp_path):
    h = Harness(ecfg, log_dir=str(tmp_path / "logs"))
    seed_history(h.mkt)

    async def scenario():
        await h.engine.startup()
        await h.advance(60_000)
        await to_decision(h)
        await h.advance(10_000, step_ms=5_000)

    h.run(scenario())
    s = h.db.get_kv("status")
    for key in ("spot", "perp", "net_delta", "margin", "funding", "pnl_usdt", "aud"):
        assert key in s, key
    assert s["mode"].startswith("PAPER")
    assert s["aud"]["net_pnl_aud_if_unwound"] < 0  # just paid entry + on-ramp costs
    assert s["margin"]["liq_price"] > s["perp"]["mark"]
