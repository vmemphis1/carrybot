"""Portfolio paper trader: first investment, monthly rules, distributions, dry run, status, data fetch."""

from __future__ import annotations

import asyncio
from datetime import date, timedelta
from urllib.parse import urlsplit

import pytest

from carrybot.config import with_overrides
from carrybot.net.guard import check_rest
from carrybot.portfolio import paper
from carrybot.portfolio.data import DailySeries
from carrybot.portfolio.strategy import SLEEVES

START = date(2025, 1, 1)


def series(ticker, days, price_fn, divs=()):
    ds = [START + timedelta(days=k) for k in range(days)]
    ds = [d for d in ds if d.weekday() < 5]
    px = [price_fn(k) for k in range(len(ds))]
    return DailySeries(ticker, ds, px, px, list(divs))


@pytest.fixture
def pcfg(cfg, tmp_path):
    return with_overrides(cfg, {"portfolio": {"paper": {"db_path": str(tmp_path / "p.sqlite")}},
                                "monitor": {"alerts_log": str(tmp_path / "a.log"), "alert_command": []}})


def market(pcfg, days=430, vas=lambda k: 100 * 1.001**k, divs=()):
    t = {s: pcfg.portfolio.sleeves[s].ticker for s in SLEEVES}
    return {t["aus"]: series(t["aus"], days, vas, divs), t["glob"]: series(t["glob"], days, lambda k: 120 * 1.001**k),
            t["bond"]: series(t["bond"], days, lambda k: 45 * 1.0001**k), t["cash"]: series(t["cash"], days, lambda k: 50.0)}


def test_first_run_invests_in_whole_units_and_reruns_are_idempotent(pcfg):
    book = paper.PaperBook(pcfg.portfolio.paper.db_path)
    mk = market(pcfg)
    today = mk["VAS.AX"].dates[-1] + timedelta(days=1)
    r = paper.step(pcfg, book, mk, today)
    assert r.reason == "initial investment" and {t["ticker"] for t in r.trades} == {"VAS.AX", "VGS.AX", "VAF.AX"}
    assert all(isinstance(t["units"], int) and t["units"] > 0 for t in r.trades)
    w = {t["ticker"]: t["value_aud"] for t in r.trades}
    bonds = 1 - pcfg.portfolio.policy.equity_pct / 100  # whatever policy the config holds
    assert w["VAF.AX"] / sum(w.values()) == pytest.approx(bonds, abs=0.01)
    assert r.value_aud == pytest.approx(pcfg.programme.starting_capital_aud, rel=0.01)  # costs only
    again = paper.step(pcfg, book, mk, today)
    assert again.trades == [] and again.reason is None  # same month: no second check
    assert book.db.execute("SELECT COUNT(*) n FROM trades").fetchone()["n"] == 3
    book.close()


def test_trend_exit_moves_the_share_sleeve_to_cash_next_month(pcfg):
    book = paper.PaperBook(pcfg.portfolio.paper.db_path)
    up = market(pcfg, days=400)
    paper.step(pcfg, book, up, up["VAS.AX"].dates[-1] + timedelta(days=1))
    crash = market(pcfg, days=440, vas=lambda k: 100 * 1.001**k if k < 280 else 100 * 1.001**280 * 0.6)
    later = crash["VAS.AX"].dates[-1] + timedelta(days=1)
    r = paper.step(pcfg, book, crash, later)
    assert r.reason == "trend signal changed" and r.states["aus"] is False
    sides = {(t["ticker"], t["side"]) for t in r.trades}
    assert ("VAS.AX", "SELL") in sides and ("AAA.AX", "BUY") in sides
    assert book.units()["aus"] == 0
    assert any("Trend signal change: VAS.AX DOWN" in m for m in r.messages)
    book.close()


def test_distributions_are_credited_once(pcfg):
    book = paper.PaperBook(pcfg.portfolio.paper.db_path)
    mk = market(pcfg, days=400)
    today = mk["VAS.AX"].dates[-1] + timedelta(days=1)
    paper.step(pcfg, book, mk, today)
    held = book.units()["aus"]
    ex = mk["VAS.AX"].dates[-1] + timedelta(days=3)
    mk2 = market(pcfg, days=410, divs=[(ex, 0.9)])
    r = paper.step(pcfg, book, mk2, mk2["VAS.AX"].dates[-1] + timedelta(days=1))
    assert r.distributions == [{"ex_date": ex.isoformat(), "ticker": "VAS.AX", "units": held, "per_unit": 0.9, "cash_aud": pytest.approx(held * 0.9)}]
    r2 = paper.step(pcfg, book, mk2, mk2["VAS.AX"].dates[-1] + timedelta(days=1))
    assert r2.distributions == []
    book.close()


def test_dry_run_records_nothing(pcfg):
    book = paper.PaperBook(pcfg.portfolio.paper.db_path)
    mk = market(pcfg)
    r = paper.step(pcfg, book, mk, mk["VAS.AX"].dates[-1] + timedelta(days=1), dry_run=True)
    assert r.trades and book.db.execute("SELECT COUNT(*) n FROM nav").fetchone()["n"] == 0
    book.close()
    book = paper.PaperBook(pcfg.portfolio.paper.db_path)
    assert book.get("start_date") is None and book.units() == dict.fromkeys(SLEEVES, 0)
    book.close()


def test_status_prints_holdings_and_drawdown(pcfg, capsys):
    book = paper.PaperBook(pcfg.portfolio.paper.db_path)
    mk = market(pcfg)
    paper.step(pcfg, book, mk, mk["VAS.AX"].dates[-1] + timedelta(days=1))
    book.close()
    assert paper.run_status_cli(pcfg, None) == 0
    out = capsys.readouterr().out
    assert "Paper portfolio" in out and "Worst fall from a peak so far" in out


def test_fetch_uses_only_allowlisted_public_endpoints(pcfg, monkeypatch, tmp_path):
    calls = []

    class FakeHttp:
        def __init__(self, *_a):
            pass

        async def get_json(self, url, params=None):
            check_rest(url, params)
            calls.append(urlsplit(url).path)
            sym = url.rsplit("/", 1)[1]
            t = 1_767_225_600
            return {"chart": {"result": [{"meta": {"symbol": sym, "exchangeTimezoneName": "Australia/Sydney"}, "timestamp": [t],
                                          "indicators": {"quote": [{"close": [10.0]}], "adjclose": [{"adjclose": [10.0]}]}}]}}

        async def aclose(self):
            pass

    monkeypatch.setattr(paper, "PublicHttpClient", FakeHttp)
    cfg2 = with_overrides(pcfg, {"portfolio": {"backtest": {"cache_dir": str(tmp_path / "c")}}})
    out = asyncio.run(paper.fetch_series(cfg2))
    assert set(out) == {cfg2.portfolio.sleeves[s].ticker for s in SLEEVES}
    assert all(p.startswith("/v8/finance/chart/") for p in calls)
