"""Feed runners: snapshot sync, gap -> REST resync, reconnect with backoff, REST-poll mode."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager

from carrybot.adapters.base import DepthSnapshotMsg
from carrybot.adapters.binance import BinanceAdapter
from carrybot.events import ListEventSink
from carrybot.market.feeds import BookFeed, FxFeed, MarkPriceFeed
from carrybot.fx.providers import FxProvider
from carrybot.models import FxQuote, Market
from carrybot.net.ws import Backoff
from tests.conftest import override


def depth_msg(U, u, pu, bid=100.0, qty=1.0):
    return json.dumps({"stream": "x", "data": {"e": "depthUpdate", "E": u, "T": u, "s": "BTCUSDT", "U": U, "u": u, "pu": pu, "b": [[str(bid), str(qty)]], "a": [["101.0", "1.0"]]}})


class ScriptedSocket:
    """recv() returns scripted messages, then blocks (so the idle timeout fires)."""

    def __init__(self, messages):
        self.messages = list(messages)

    async def recv(self):
        if self.messages:
            await asyncio.sleep(0)
            return self.messages.pop(0)
        await asyncio.sleep(3600)

    async def close(self):
        pass


class FakeAdapter(BinanceAdapter):
    def __init__(self, cfg, snapshots):
        super().__init__(cfg.exchange.binance, cfg.exchange.fallback_instrument, None)
        self.snapshots = list(snapshots)
        self.snapshot_calls = 0

    async def fetch_depth_snapshot(self, market, limit):
        self.snapshot_calls += 1
        await asyncio.sleep(0)
        return self.snapshots.pop(0) if len(self.snapshots) > 1 else self.snapshots[0]


def fast_cfg(cfg):
    return override(cfg, feeds={"ws_idle_timeout_s": 0.05, "reconnect_initial_backoff_s": 0.001, "reconnect_max_backoff_s": 0.002})


async def _fast_sleep(_s):
    await asyncio.sleep(0)


def test_book_feed_syncs_detects_gap_resyncs_and_reconnects(cfg):
    cfg = fast_cfg(cfg)
    sessions = [
        # session 1: events 100-110, then a gap (pu mismatch), then events after the resync snapshot
        [depth_msg(100, 105, 99), depth_msg(106, 110, 105, bid=100.5), depth_msg(120, 125, 118), depth_msg(126, 130, 125), depth_msg(131, 135, 130)],
        # session 2 (after idle-timeout reconnect)
        [depth_msg(200, 205, 199), depth_msg(206, 210, 205)],
    ]
    snaps = [
        DepthSnapshotMsg(107, ((100.0, 1.0),), ((101.0, 1.0),), None),
        DepthSnapshotMsg(127, ((100.0, 2.0),), ((101.0, 1.0),), None),
        DepthSnapshotMsg(203, ((99.0, 1.0),), ((101.0, 1.0),), None),
    ]
    adapter = FakeAdapter(cfg, snaps)
    events = ListEventSink()

    @asynccontextmanager
    async def connector(url, timeout):
        if not sessions:
            await asyncio.sleep(3600)
        yield ScriptedSocket(sessions.pop(0))

    feed = BookFeed(adapter, Market.PERP, cfg.feeds, 1000, connector, events, sleep=_fast_sleep)

    async def go():
        task = asyncio.create_task(feed.run())
        for _ in range(400):
            await asyncio.sleep(0.005)
            if feed.health.reconnects >= 1 and feed.book.update_id >= 210:
                break
        feed.stop()
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(go())
    kinds = events.kinds()
    assert "book_synced" in kinds
    assert "book_gap" in kinds
    assert feed.health.gaps >= 1
    assert feed.health.resyncs >= 2
    assert feed.health.reconnects >= 1
    assert "ws_reconnect" in kinds
    assert feed.book.update_id >= 210


def test_rest_poll_mode_refreshes_book(cfg):
    cfg = override(cfg, feeds={"mode": "rest_poll", "rest_poll_interval_ms": 1})
    adapter = FakeAdapter(cfg, [DepthSnapshotMsg(5, ((100.0, 1.0),), ((100.5, 2.0),), 123)])
    feed = BookFeed(adapter, Market.SPOT, cfg.feeds, 100, None, ListEventSink(), sleep=_fast_sleep)

    async def go():
        task = asyncio.create_task(feed.run())
        await asyncio.sleep(0.02)
        feed.stop()
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(go())
    assert feed.health.synced and feed.book.mid() == 100.25 and adapter.snapshot_calls >= 1


def test_mark_feed_parses_stream(cfg):
    cfg = fast_cfg(cfg)
    msg = json.dumps({"e": "markPriceUpdate", "E": 10, "s": "BTCUSDT", "p": "60000", "i": "59990", "P": "59995", "r": "0.0001", "T": 28800000})
    adapter = FakeAdapter(cfg, [None])

    @asynccontextmanager
    async def connector(url, timeout):
        yield ScriptedSocket([msg])

    feed = MarkPriceFeed(adapter, cfg.feeds, connector, ListEventSink(), sleep=_fast_sleep)

    async def go():
        task = asyncio.create_task(feed.run())
        await asyncio.sleep(0.02)
        feed.stop()
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(go())
    assert feed.latest is not None and feed.latest.predicted_funding_rate == 0.0001


def test_backoff_grows_caps_and_resets():
    b = Backoff(1.0, 8.0, 2.0, 0.0)
    assert [b.next_delay() for _ in range(5)] == [1.0, 2.0, 4.0, 8.0, 8.0]
    b.reset()
    assert b.next_delay() == 1.0


def test_fx_feed_median_and_outlier(cfg):
    class P(FxProvider):
        def __init__(self, name, bid, ask, fail=False):
            self.name, self._b, self._a, self._fail = name, bid, ask, fail

        async def fetch(self, http, now_ms):
            if self._fail:
                raise RuntimeError("down")
            return FxQuote(self.name, self._b, self._a, now_ms, (self.name,))

        @staticmethod
        def parse(data):
            raise NotImplementedError

    provs = [P("a", 1.49, 1.51), P("b", 1.495, 1.505), P("c", 1.70, 1.72), P("d", 0, 0, fail=True)]
    events = ListEventSink()
    feed = FxFeed(provs, None, cfg.fx, cfg.feeds, events)
    q = asyncio.run(feed.poll_once())
    assert q is not None
    assert set(q.providers) == {"a", "b"}  # c is >1% away from the median, d failed
    assert abs(q.mid - 1.50) < 1e-9
    assert "fx_outlier" in events.kinds() and "fx_provider_error" in events.kinds()
