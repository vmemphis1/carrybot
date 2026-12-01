"""`carrybot monitor`: evaluation, alert hysteresis, quarterlies, an end-to-end poll on a
fake (allowlist-enforcing) HTTP client, and the history summary."""

from __future__ import annotations

import asyncio
import csv
from urllib.parse import urlsplit

import pytest

from carrybot import monitor as mon
from carrybot.config import with_overrides
from carrybot.models import FxQuote
from carrybot.net.guard import check_rest
from carrybot.timeutil import MS_PER_DAY, MS_PER_H, MS_PER_MIN

NOW = 1_800_000_000_000
H8 = 8 * MS_PER_H


def test_carry_signal_uses_the_strategy_rule_and_reports_yield_on_capital(cfg):
    trailing = [0.0003] * cfg.strategy.trailing_settled_n
    s = mon.evaluate_carry(cfg, "BTC", NOW, 0.0004, trailing, H8, notional_usdt=6_000.0, round_trip_usdt=20.0, exit_usdt=10.0,
                           capital_usdt=13_000.0, capital_aud=20_000.0, fx_mid=1.5, cash_pct=4.0)
    cons = 0.0003 * cfg.strategy.haircut  # min(predicted, trailing mean) x haircut
    per_year = 365 * 3
    expected = (cons * per_year * 6_000 - 20.0 * 365 / cfg.strategy.holding_period_days) / 13_000 * 100
    assert s.conservative_annual_pct == pytest.approx(cons * per_year * 100)
    assert s.yield_on_capital_pct == pytest.approx(expected)
    assert s.excess_pct == pytest.approx(expected - 4.0)
    assert s.would_enter  # 21 days of 0.021 %/8h on 6,000 easily beats 20 x 1.5
    assert s.cash_aud == pytest.approx(20_000 * 0.04 * cfg.strategy.holding_period_days / 365)
    low = mon.evaluate_carry(cfg, "BTC", NOW, 0.00002, [0.00002] * cfg.strategy.trailing_settled_n, H8, 6_000.0, 20.0, 10.0, 13_000.0,
                             20_000.0, 1.5, 4.0)
    assert not low.would_enter and low.excess_pct < 0


def test_carry_signal_without_enough_history_does_not_guess(cfg):
    s = mon.evaluate_carry(cfg, "BTC", NOW, 0.001, [0.001], H8, 6_000.0, 20.0, 10.0, 13_000.0, 20_000.0, 1.5, 4.0)
    assert s.yield_on_capital_pct is None and s.excess_pct is None and not s.would_enter


def test_aud_conversion_round_trip_is_priced(cfg):
    q = FxQuote("test", 1.519, 1.521, NOW)
    lost = mon.conversion_round_trip_aud(20_000.0, q, cfg)
    assert 0 < lost < 20_000 * 0.02  # spread + fees + transfers, both ways
    assert lost > 20_000 * 2 * cfg.fx.conversion_fee * 0.99


def mcfg(cfg, **kw):
    return with_overrides(cfg, {"monitor": {"alert_margin_over_cash_pct": 3.0, "alert_sustain_hours": 24, "clear_hysteresis_pct": 1.0,
                                            "reminder_hours": 24, "poll_interval_minutes": 15, **kw}}).monitor


def run_series(tr, values, step_ms=15 * MS_PER_MIN, start=NOW):
    out = []
    for i, v in enumerate(values):
        out.append(tr.update("BTC:carry", v, start + i * step_ms))
    return out


def test_alert_needs_the_excess_sustained_and_clears_with_hysteresis(cfg):
    tr = mon.AlertTracker(mcfg(cfg))
    per_day = 24 * 4  # polls per day at 15 minutes
    ev = run_series(tr, [3.5] * (per_day + 1))
    assert ev.count("alert") == 1 and ev[-1] == "alert" and ev[:-1] == [None] * per_day  # exactly at 24 h
    t = NOW + per_day * 15 * MS_PER_MIN
    assert tr.update("BTC:carry", 2.5, t + 15 * MS_PER_MIN) is None  # inside the hysteresis band: still active
    assert tr.states["BTC:carry"].active
    assert tr.update("BTC:carry", 1.9, t + 30 * MS_PER_MIN) == "clear"
    assert not tr.states["BTC:carry"].active


def test_a_dip_or_missing_data_restarts_the_sustain_clock(cfg):
    tr = mon.AlertTracker(mcfg(cfg))
    half = 48
    assert "alert" not in run_series(tr, [3.5] * half + [2.9] + [3.5] * half)  # one dip below the margin
    tr2 = mon.AlertTracker(mcfg(cfg))
    assert "alert" not in run_series(tr2, [3.5] * half + [None] + [3.5] * half)  # a poll without data
    tr3 = mon.AlertTracker(mcfg(cfg))
    run_series(tr3, [3.5] * half)
    late = NOW + half * 15 * MS_PER_MIN + 6 * MS_PER_H  # monitor was down for 6 hours
    assert tr3.update("BTC:carry", 3.5, late) is None and tr3.states["BTC:carry"].above_since_ms == late


def test_reminders_and_state_round_trip(cfg, tmp_path):
    tr = mon.AlertTracker(mcfg(cfg, alert_sustain_hours=0, reminder_hours=1))
    assert tr.update("ETH:basis", 5.0, NOW) == "alert"
    assert tr.update("ETH:basis", 5.0, NOW + 30 * MS_PER_MIN) is None
    assert tr.update("ETH:basis", 5.0, NOW + MS_PER_H) == "reminder"
    p = tmp_path / "state.json"
    p.write_text(tr.to_json())
    again = mon.AlertTracker.load(mcfg(cfg), p)
    assert again.states["ETH:basis"].active  # a restart does not re-alert
    assert mon.AlertTracker.load(mcfg(cfg), tmp_path / "missing.json").states == {}


def test_quarterlies_are_picked_from_exchange_info():
    info = {"symbols": [
        {"symbol": "BTCUSDT", "pair": "BTCUSDT", "contractType": "PERPETUAL", "status": "TRADING", "deliveryDate": 4133404800000},
        {"symbol": "BTCUSDT_270326", "pair": "BTCUSDT", "contractType": "NEXT_QUARTER", "status": "TRADING", "deliveryDate": NOW + 120 * MS_PER_DAY},
        {"symbol": "BTCUSDT_261225", "pair": "BTCUSDT", "contractType": "CURRENT_QUARTER", "status": "TRADING", "deliveryDate": NOW + 30 * MS_PER_DAY},
        {"symbol": "BTCUSDT_260925", "pair": "BTCUSDT", "contractType": "CURRENT_QUARTER", "status": "SETTLING", "deliveryDate": NOW - MS_PER_DAY},
        {"symbol": "ETHUSDT_261225", "pair": "ETHUSDT", "contractType": "CURRENT_QUARTER", "status": "TRADING", "deliveryDate": NOW + 30 * MS_PER_DAY},
    ]}
    assert [c for c, _ in mon.quarterlies_from_exchange_info(info, "BTCUSDT", NOW)] == ["BTCUSDT_261225", "BTCUSDT_270326"]


# ---- end to end on a fake exchange ----------------------------------------------------------------------
def _filters(step, min_notional):
    return [{"filterType": "LOT_SIZE", "stepSize": str(step), "minQty": str(step), "maxQty": "1000"},
            {"filterType": "MARKET_LOT_SIZE", "stepSize": str(step), "minQty": str(step), "maxQty": "1000"},
            {"filterType": "MIN_NOTIONAL", "notional": str(min_notional), "minNotional": str(min_notional)},
            {"filterType": "NOTIONAL", "minNotional": str(min_notional)}]


def _book(mid, half_bps=0.5, size=50.0):
    h = mid * half_bps / 10_000
    return {"lastUpdateId": 1, "E": NOW, "T": NOW,
            "bids": [[f"{mid - h - i * 0.1:.2f}", str(size)] for i in range(20)],
            "asks": [[f"{mid + h + i * 0.1:.2f}", str(size)] for i in range(20)]}


class FakeHttp:
    """Serves Binance/FX payloads in their documented formats; every request must pass
    the same public-endpoint allowlist as the real client."""

    def __init__(self, rate: float, quarterly_premium_pct: float):
        self.rate, self.q = rate, quarterly_premium_pct
        self.calls: list[str] = []

    async def get_json(self, url, params=None):
        check_rest(url, params)
        parts = urlsplit(url)
        host, path, p = parts.hostname, parts.path, params or {}
        self.calls.append(f"{host}{path}")
        spot, fut = 100_000.0, 100_050.0
        if path == "/fapi/v1/premiumIndex":
            return {"symbol": p["symbol"], "markPrice": str(fut), "indexPrice": str(spot), "lastFundingRate": str(self.rate),
                    "nextFundingTime": NOW + H8, "time": NOW, "interestRate": "0.0001"}
        if path == "/fapi/v1/fundingRate":
            return [{"symbol": p["symbol"], "fundingTime": NOW - k * H8, "fundingRate": str(self.rate), "markPrice": str(fut)}
                    for k in range(p["limit"], 0, -1)]
        if path == "/api/v3/depth":
            return _book(spot)
        if path == "/fapi/v1/depth":
            return _book(spot * (1 + self.q / 100) if "_" in p["symbol"] else fut, half_bps=1.5 if "_" in p["symbol"] else 0.5)
        if path == "/api/v3/exchangeInfo":
            return {"symbols": [{"symbol": p["symbol"], "filters": _filters(0.00001, 5)}]}
        if path == "/fapi/v1/exchangeInfo":
            return {"symbols": [
                {"symbol": "BTCUSDT", "pair": "BTCUSDT", "contractType": "PERPETUAL", "status": "TRADING", "deliveryDate": 4133404800000,
                 "filters": _filters(0.001, 100)},
                {"symbol": "BTCUSDT_270326", "pair": "BTCUSDT", "contractType": "CURRENT_QUARTER", "status": "TRADING",
                 "deliveryDate": NOW + 120 * MS_PER_DAY, "filters": _filters(0.001, 5)}]}
        if host == "api.btcmarkets.net":
            return {"bestBid": "1.519", "bestAsk": "1.521"}
        if host == "api.independentreserve.com":
            return {"CurrentHighestBidPrice": 1.5191, "CurrentLowestOfferPrice": 1.5209}
        if host == "api.kraken.com":
            return {"error": [], "result": {"USDTAUD": {"b": ["1.5188", "1", "1"], "a": ["1.5212", "1", "1"]}}}
        raise AssertionError(f"unexpected request {url}")


@pytest.fixture
def mon_cfg(cfg, tmp_path):
    return with_overrides(cfg, {"monitor": {"symbols": ["BTC"], "alert_sustain_hours": 0, "history_csv": str(tmp_path / "h.csv"),
                                            "state_path": str(tmp_path / "s.json"), "alerts_log": str(tmp_path / "a.log"),
                                            "alert_command": ["true"]}})


def test_poll_end_to_end_records_history_and_alerts(mon_cfg, tmp_path, monkeypatch):
    monkeypatch.setattr(mon, "local_ms", lambda: NOW)
    ran = []
    monkeypatch.setattr(mon.subprocess, "run", lambda cmd, **kw: ran.append(cmd))
    http = FakeHttp(rate=0.0010, quarterly_premium_pct=4.0)  # 0.1 %/8h (~110 %/yr) and a 4 % premium for 120 days
    m = mon.FundingMonitor(mon_cfg, http)
    signals, events = asyncio.run(m.poll())
    by = {s.module: s for s in signals}
    assert set(by) == {"carry", "basis"} and by["basis"].instrument == "BTCUSDT_270326"
    assert by["carry"].would_enter and by["carry"].excess_pct > 3.0
    assert by["basis"].yield_on_capital_pct > 0 and by["basis"].horizon_days == pytest.approx(120)
    # the carry clears cash + 3 points; a 4 % premium over 120 days is about 5 %/yr on capital after costs: below the bar
    assert by["basis"].excess_pct < 3.0
    assert [(k, s.module) for k, s in events] == [("alert", "carry")] and len(ran) == 1 and ran[0][0] == "true"
    assert "A signal to look, not to trade" in (tmp_path / "a.log").read_text()
    rows = list(csv.DictReader((tmp_path / "h.csv").open()))
    assert len(rows) == 2 and {r["module"] for r in rows} == {"carry", "basis"}
    public = {"fapi.binance.com/fapi/v1/premiumIndex", "fapi.binance.com/fapi/v1/fundingRate", "fapi.binance.com/fapi/v1/depth",
              "fapi.binance.com/fapi/v1/exchangeInfo", "api.binance.com/api/v3/depth", "api.binance.com/api/v3/exchangeInfo",
              "api.btcmarkets.net/v3/markets/USDT-AUD/ticker", "api.independentreserve.com/Public/GetMarketSummary", "api.kraken.com/0/public/Ticker"}
    assert set(http.calls) <= public  # market data only
    # costs include the AUD round trip: switching it off makes the carry look better
    no_conv = mon.FundingMonitor(with_overrides(mon_cfg, {"monitor": {"include_aud_conversion": False}}), FakeHttp(0.0010, 4.0))
    s2 = {s.module: s for s in asyncio.run(no_conv.poll())[0]}
    assert s2["carry"].yield_on_capital_pct > by["carry"].yield_on_capital_pct


def test_poll_with_low_funding_stays_quiet_and_summary_reads_history(mon_cfg, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(mon, "local_ms", lambda: NOW)
    m = mon.FundingMonitor(with_overrides(mon_cfg, {"monitor": {"include_quarterlies": False}}), FakeHttp(rate=0.00005, quarterly_premium_pct=0.5))
    signals, events = asyncio.run(m.poll())
    assert len(signals) == 1 and not signals[0].would_enter and signals[0].excess_pct < 0 and events == []
    assert mon.summary(m.mcfg, NOW) == 0
    out = capsys.readouterr().out
    assert "BTC carry" in out and "0%" in out


def test_a_failing_symbol_does_not_stop_the_poll(mon_cfg, monkeypatch):
    monkeypatch.setattr(mon, "local_ms", lambda: NOW)

    class Broken(FakeHttp):
        async def get_json(self, url, params=None):
            if "premiumIndex" in url:
                raise RuntimeError("HTTP 451")
            return await super().get_json(url, params)

    m = mon.FundingMonitor(mon_cfg, Broken(0.001, 4.0))
    signals, events = asyncio.run(m.poll())
    assert signals == [] and events == []


def test_cost_amortisation_period_is_configurable(cfg):
    args = ("BTC", NOW, 0.0003, [0.0003] * cfg.strategy.trailing_settled_n, H8, 6_000.0, 120.0, 60.0, 13_000.0, 20_000.0, 1.5, 4.0)
    short = mon.evaluate_carry(cfg, *args)  # default: the strategy's holding period
    long_ = mon.evaluate_carry(with_overrides(cfg, {"monitor": {"cost_amortisation_days": 90}}), *args)
    gross = 0.0003 * cfg.strategy.haircut * 365 * 3 * 6_000 / 13_000 * 100
    assert short.yield_on_capital_pct == pytest.approx(gross - 120 * 365 / cfg.strategy.holding_period_days / 13_000 * 100)
    assert long_.yield_on_capital_pct == pytest.approx(gross - 120 * 365 / 90 / 13_000 * 100)
    assert long_.would_enter == short.would_enter  # the strategy's verdict does not depend on the display horizon
    with pytest.raises(ValueError):
        with_overrides(cfg, {"monitor": {"cost_amortisation_days": 0}})
