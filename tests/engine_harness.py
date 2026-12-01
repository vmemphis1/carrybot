"""Offline harness: a scripted market + fake clock driving the real LiveEngine."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field

from carrybot.adapters.binance import BinanceAdapter
from carrybot.engine.live import LiveEngine
from carrybot.events import ListEventSink
from carrybot.market.orderbook import LocalOrderBook
from carrybot.models import FeedHealth, FundingRecord, FxQuote, InstrumentRules, Market, MarkPriceUpdate
from carrybot.storage.db import Database
from carrybot.timeutil import ServerClock

H8 = 8 * 3600 * 1000
T0 = 1_800_000_000_000 - (1_800_000_000_000 % H8)  # aligned to a funding boundary


class FakeClock(ServerClock):
    """Server clock == local clock == self.t (controlled by the test)."""

    def __init__(self, t: int):
        super().__init__(max_samples=1)
        self.t = t
        self.offset_ms = 0.0
        self.last_sync_local_ms = t

    def now_ms(self) -> int:
        return self.t

    def to_server(self, local_ts_ms: int) -> int:
        return local_ts_ms


@dataclass
class FakeFeed:
    book: LocalOrderBook
    health: FeedHealth


@dataclass
class FakeMark:
    latest: MarkPriceUpdate | None
    health: FeedHealth


@dataclass
class FakeFx:
    latest: FxQuote | None
    health: FeedHealth


@dataclass
class Market_:
    """Scripted market state the test mutates between ticks."""

    spot_mid: float = 60_000.0
    perp_mid: float = 60_010.0
    mark: float = 60_008.0
    predicted: float = 0.0003
    depth: float = 5.0
    fx_mid: float = 1.50
    frozen: bool = False  # simulate a dead feed (no health updates)
    settled: dict[int, float] = field(default_factory=dict)  # funding_time -> settled rate
    publish_delay_ms: int = 0


class FakeAdapter(BinanceAdapter):
    def __init__(self, cfg, mkt: Market_, clock: FakeClock):
        super().__init__(cfg.exchange.binance, cfg.exchange.fallback_instrument, None)
        self.mkt, self.clock = mkt, clock
        self.history_calls = 0

    async def fetch_instrument_rules(self):
        return InstrumentRules(0.00001, 5.0, 0.001, 100.0, H8, "test")

    async def fetch_funding_history(self, start_ms, end_ms, limit):
        self.history_calls += 1
        out = []
        for t, r in sorted(self.mkt.settled.items()):
            if self.clock.t < t + self.mkt.publish_delay_ms:
                continue  # not yet published
            if (start_ms is None or t >= start_ms) and (end_ms is None or t <= end_ms):
                out.append(FundingRecord("BTCUSDT", t, r, None))
        return out[-limit:] if limit else out

    async def fetch_mark_price_at(self, ts_ms):
        return self.mkt.mark


def make_book(market, mid, depth, tick):
    b = LocalOrderBook("binance", market, "BTCUSDT")
    half = tick / 2
    b.reset([(mid - half - i * tick, depth) for i in range(50)], [(mid + half + i * tick, depth) for i in range(50)], 1)
    return b


class Harness:
    def __init__(self, cfg, db_path=":memory:", t0=T0, mkt: Market_ | None = None, log_dir=None):
        self.cfg = cfg
        self.clock = FakeClock(t0)
        self.mkt = mkt or Market_()
        self.db = Database(db_path)
        self.events = ListEventSink()
        self.spot = FakeFeed(make_book(Market.SPOT, self.mkt.spot_mid, self.mkt.depth, 0.01), FeedHealth("spot_book", synced=True))
        self.perp = FakeFeed(make_book(Market.PERP, self.mkt.perp_mid, self.mkt.depth, 0.1), FeedHealth("perp_book", synced=True))
        self.mark = FakeMark(None, FeedHealth("mark_price", synced=True))
        self.fx = FakeFx(None, FeedHealth("fx_aud_usdt", synced=True))
        self.adapter = FakeAdapter(cfg, self.mkt, self.clock)
        n = iter(range(1_000_000))
        self.engine = LiveEngine(
            cfg, adapter=self.adapter, db=self.db, events=self.events, spot_feed=self.spot, perp_feed=self.perp,
            mark_feed=self.mark, fx_feed=self.fx, clock=self.clock, now_local=lambda: self.clock.t,
            sleep=self._sleep, id_factory=lambda: f"id{next(n):06d}", log_dir=log_dir,
        )
        self.refresh()

    async def _sleep(self, seconds):
        self.clock.t += int(round(seconds * 1000))
        self.refresh()

    def next_funding(self) -> int:
        return (self.clock.t // H8 + 1) * H8

    def refresh(self):
        m = self.mkt
        if m.frozen:
            return
        self.spot.book = make_book(Market.SPOT, m.spot_mid, m.depth, 0.01)
        self.perp.book = make_book(Market.PERP, m.perp_mid, m.depth, 0.1)
        for h in (self.spot.health, self.perp.health, self.mark.health, self.fx.health):
            h.last_update_local_ms = self.clock.t
            h.synced = True
        self.mark.latest = MarkPriceUpdate("BTCUSDT", m.mark, m.spot_mid, m.predicted, self.next_funding(), self.clock.t, self.clock.t)
        self.fx.latest = FxQuote("median", m.fx_mid - 0.001, m.fx_mid + 0.001, self.clock.t, ("a", "b"))

    async def advance(self, ms: int, step_ms: int = 60_000):
        """Advance time in steps, ticking the engine at each step."""
        end = self.clock.t + ms
        while self.clock.t < end:
            self.clock.t = min(end, self.clock.t + step_ms)
            self.refresh()
            await self.engine.tick()
            await self.engine.drain()

    def run(self, coro):
        return asyncio.run(coro)
