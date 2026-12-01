"""Feed runners: keep local books, mark price, FX and the server clock fresh.

Each runner owns a FeedHealth record that the staleness guard reads. Network
failures never propagate: runners reconnect with exponential backoff and
resync books from a REST snapshot after any sequence gap.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable
from typing import Any

from carrybot.adapters.base import BookGapError, ExchangeAdapter, SyncResult
from carrybot.config import ClockCfg, FeedsCfg, FxCfg
from carrybot.events import EventSink, RateLimiter
from carrybot.fx.providers import FxProvider, combine_quotes
from carrybot.market.orderbook import LocalOrderBook
from carrybot.models import FeedHealth, FxQuote, Market, MarkPriceUpdate
from carrybot.net.http import PublicHttpClient
from carrybot.net.ws import Backoff, Connector, recv_with_idle_timeout
from carrybot.timeutil import MS_PER_H, MS_PER_S, ServerClock, local_ms


def _backoff(cfg: FeedsCfg) -> Backoff:
    return Backoff(
        cfg.reconnect_initial_backoff_s,
        cfg.reconnect_max_backoff_s,
        cfg.reconnect_backoff_multiplier,
        cfg.reconnect_jitter_pct,
    )


class BookFeed:
    """Maintains one LocalOrderBook from the adapter's diff-depth stream."""

    def __init__(
        self,
        adapter: ExchangeAdapter,
        market: Market,
        cfg: FeedsCfg,
        snapshot_limit: int,
        connector: Connector,
        events: EventSink,
        now_ms: Callable[[], int] = local_ms,
        sleep: Callable[[float], Any] = asyncio.sleep,
    ):
        self.adapter = adapter
        self.market = market
        self.cfg = cfg
        self.snapshot_limit = snapshot_limit
        self.connector = connector
        self.events = events
        self.now_ms = now_ms
        self.sleep = sleep
        self.book = LocalOrderBook(adapter.venue, market, adapter.symbol(market))
        self.sync = adapter.make_book_sync(market, self.book, cfg.sync_buffer_max_events)
        self.health = FeedHealth(name=f"{market.value}_book")
        self._stop = asyncio.Event()
        self._snapshot_task: asyncio.Task | None = None

    def stop(self) -> None:
        self._stop.set()

    # ---- websocket mode -------------------------------------------------------
    async def run(self) -> None:
        if self.cfg.mode == "rest_poll":
            await self.run_rest_poll()
            return
        backoff = _backoff(self.cfg)
        url = self.adapter.depth_stream_url(self.market)
        while not self._stop.is_set():
            try:
                async with self.connector(url, self.cfg.ws_open_timeout_s) as ws:
                    self.health.connected = True
                    self.events.emit("ws_connected", f"{self.health.name} stream connected", url=url)
                    await self._session(ws, backoff)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # network errors, idle timeout, parse errors
                self.health.last_error = repr(exc)
                self.events.emit("ws_error", f"{self.health.name} stream error", level="WARNING", error=repr(exc))
            finally:
                self._cancel_snapshot()
                self.health.connected = False
                self.health.synced = False
            if self._stop.is_set():
                break
            self.health.reconnects += 1
            delay = backoff.next_delay()
            self.events.emit("ws_reconnect", f"{self.health.name} reconnecting", delay_s=round(delay, 2), attempt=backoff.attempt)
            await self.sleep(delay)

    async def _session(self, ws: Any, backoff: Backoff) -> None:
        opened = self.now_ms()
        max_age_ms = self.cfg.ws_max_connection_age_hours * MS_PER_H
        self._begin_resync()
        while not self._stop.is_set():
            raw = await recv_with_idle_timeout(ws, self.cfg.ws_idle_timeout_s)
            now = self.now_ms()
            ev = self.adapter.parse_depth_event(self.market, raw, now)
            if ev is None:
                continue
            self.health.messages += 1
            try:
                changed = self.sync.on_event(ev)
                if changed and self.cfg.resync_on_crossed_book and self.book.is_crossed():
                    raise BookGapError(f"crossed book bid={self.book.best_bid()} ask={self.book.best_ask()}")
            except BookGapError as gap:
                self.health.gaps += 1
                self.events.emit("book_gap", f"{self.health.name} sequence gap, resyncing", level="WARNING", detail=str(gap))
                self._begin_resync()
                continue
            if changed:
                self.health.last_update_local_ms = now
                self.health.last_exchange_ts_ms = ev.exch_ts_ms
                self.health.synced = True
                backoff.reset()
            if now - opened > max_age_ms:
                self.events.emit("ws_rotate", f"{self.health.name} proactive reconnect (connection age limit)")
                return

    def _begin_resync(self) -> None:
        self.sync.reset()
        self.health.synced = False
        self._cancel_snapshot()
        self._snapshot_task = asyncio.create_task(self._snapshot_loop())

    def _cancel_snapshot(self) -> None:
        if self._snapshot_task is not None and not self._snapshot_task.done():
            self._snapshot_task.cancel()
        self._snapshot_task = None

    async def _snapshot_loop(self) -> None:
        """Fetch REST snapshots until the buffered stream can be bridged."""
        backoff = _backoff(self.cfg)
        while not self._stop.is_set():
            try:
                snap = await self.adapter.fetch_depth_snapshot(self.market, self.snapshot_limit)
                result = self.sync.on_snapshot(snap)
            except asyncio.CancelledError:
                raise
            except BookGapError as gap:
                self.health.gaps += 1
                self.events.emit("book_gap", f"{self.health.name} gap while replaying buffer", level="WARNING", detail=str(gap))
                self.sync.reset()
                await self.sleep(backoff.next_delay())
                continue
            except Exception as exc:
                self.health.last_error = repr(exc)
                self.events.emit("snapshot_error", f"{self.health.name} REST snapshot failed", level="WARNING", error=repr(exc))
                await self.sleep(backoff.next_delay())
                continue
            if result is SyncResult.SYNCED:
                now = self.now_ms()
                self.health.resyncs += 1
                self.health.synced = True
                self.health.last_update_local_ms = now
                self.events.emit("book_synced", f"{self.health.name} synced from REST snapshot", update_id=self.book.update_id, levels=len(self.book))
                return
            await self.sleep(backoff.next_delay())  # snapshot too old: try a newer one

    # ---- degraded REST polling mode ---------------------------------------------
    async def run_rest_poll(self) -> None:
        backoff = _backoff(self.cfg)
        while not self._stop.is_set():
            try:
                snap = await self.adapter.fetch_depth_snapshot(self.market, self.cfg.rest_poll_depth_limit)
                self.book.reset(snap.bids, snap.asks, snap.last_update_id, snap.exch_ts_ms)
                now = self.now_ms()
                self.health.synced = True
                self.health.connected = True
                self.health.messages += 1
                self.health.last_update_local_ms = now
                self.health.last_exchange_ts_ms = snap.exch_ts_ms
                backoff.reset()
                await self.sleep(self.cfg.rest_poll_interval_ms / MS_PER_S)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.health.connected = False
                self.health.last_error = repr(exc)
                self.events.emit("poll_error", f"{self.health.name} poll failed", level="WARNING", error=repr(exc))
                await self.sleep(backoff.next_delay())


class MarkPriceFeed:
    """Mark price + predicted funding rate + next funding time."""

    def __init__(
        self,
        adapter: ExchangeAdapter,
        cfg: FeedsCfg,
        connector: Connector,
        events: EventSink,
        now_ms: Callable[[], int] = local_ms,
        sleep: Callable[[float], Any] = asyncio.sleep,
    ):
        self.adapter = adapter
        self.cfg = cfg
        self.connector = connector
        self.events = events
        self.now_ms = now_ms
        self.sleep = sleep
        self.latest: MarkPriceUpdate | None = None
        self.health = FeedHealth(name="mark_price")
        self._stop = asyncio.Event()

    def stop(self) -> None:
        self._stop.set()

    def _accept(self, upd: MarkPriceUpdate) -> None:
        self.latest = upd
        self.health.messages += 1
        self.health.synced = True
        self.health.last_update_local_ms = upd.local_ts_ms
        self.health.last_exchange_ts_ms = upd.exch_ts_ms

    async def run(self) -> None:
        backoff = _backoff(self.cfg)
        if self.cfg.mode == "rest_poll":
            while not self._stop.is_set():
                try:
                    self._accept(await self.adapter.fetch_mark_price(self.now_ms()))
                    self.health.connected = True
                    backoff.reset()
                    await self.sleep(self.cfg.rest_poll_interval_ms / MS_PER_S)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self.health.connected = False
                    self.health.last_error = repr(exc)
                    self.events.emit("poll_error", "mark price poll failed", level="WARNING", error=repr(exc))
                    await self.sleep(backoff.next_delay())
            return
        url = self.adapter.mark_stream_url()
        max_age_ms = self.cfg.ws_max_connection_age_hours * MS_PER_H
        while not self._stop.is_set():
            try:
                async with self.connector(url, self.cfg.ws_open_timeout_s) as ws:
                    self.health.connected = True
                    self.events.emit("ws_connected", "mark price stream connected", url=url)
                    opened = self.now_ms()
                    while not self._stop.is_set():
                        raw = await recv_with_idle_timeout(ws, self.cfg.ws_idle_timeout_s)
                        upd = self.adapter.parse_mark_event(raw, self.now_ms())
                        if upd is not None:
                            self._accept(upd)
                            backoff.reset()
                        if self.now_ms() - opened > max_age_ms:
                            break
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.health.last_error = repr(exc)
                self.events.emit("ws_error", "mark price stream error", level="WARNING", error=repr(exc))
            finally:
                self.health.connected = False
                self.health.synced = False
            if self._stop.is_set():
                break
            self.health.reconnects += 1
            await self.sleep(backoff.next_delay())


class FxFeed:
    """Polls the AUD/USDT providers and keeps the median quote."""

    def __init__(
        self,
        providers: list[FxProvider],
        http: PublicHttpClient,
        cfg: FxCfg,
        feeds_cfg: FeedsCfg,
        events: EventSink,
        now_ms: Callable[[], int] = local_ms,
        sleep: Callable[[float], Any] = asyncio.sleep,
    ):
        self.providers = providers
        self.http = http
        self.cfg = cfg
        self.feeds_cfg = feeds_cfg
        self.events = events
        self.now_ms = now_ms
        self.sleep = sleep
        self.latest: FxQuote | None = None
        self.health = FeedHealth(name="fx_aud_usdt")
        self._stop = asyncio.Event()

    def stop(self) -> None:
        self._stop.set()

    async def poll_once(self) -> FxQuote | None:
        now = self.now_ms()
        results = await asyncio.gather(*(p.fetch(self.http, now) for p in self.providers), return_exceptions=True)
        quotes = []
        for prov, res in zip(self.providers, results):
            if isinstance(res, BaseException):
                self.events.emit("fx_provider_error", f"{prov.name} failed", level="WARNING", error=repr(res))
            else:
                quotes.append(res)
        combined, dropped = combine_quotes(quotes, self.cfg.max_divergence_pct, self.cfg.min_providers, now)
        for q in dropped:
            self.events.emit("fx_outlier", f"{q.source} quote discarded as outlier", level="WARNING", mid=q.mid)
        if combined is not None:
            self.latest = combined
            self.health.messages += 1
            self.health.synced = True
            self.health.connected = True
            self.health.last_update_local_ms = now
        return combined

    async def run(self) -> None:
        backoff = _backoff(self.feeds_cfg)
        while not self._stop.is_set():
            try:
                if await self.poll_once() is None:
                    self.health.last_error = "not enough FX providers responded"
                    await self.sleep(backoff.next_delay())
                    continue
                backoff.reset()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.health.last_error = repr(exc)
                await self.sleep(backoff.next_delay())
                continue
            await self.sleep(self.cfg.poll_interval_s)


class ClockFeed:
    """Measures the local-vs-exchange clock offset from REST server time."""

    def __init__(
        self,
        adapter: ExchangeAdapter,
        market: Market,
        clock: ServerClock,
        cfg: ClockCfg,
        feeds_cfg: FeedsCfg,
        events: EventSink,
        now_ms: Callable[[], int] = local_ms,
        sleep: Callable[[float], Any] = asyncio.sleep,
    ):
        self.adapter = adapter
        self.market = market
        self.clock = clock
        self.cfg = cfg
        self.feeds_cfg = feeds_cfg
        self.events = events
        self.now_ms = now_ms
        self.sleep = sleep
        self.health = FeedHealth(name=f"{market.value}_server_time")
        self._stop = asyncio.Event()
        self._warn = RateLimiter(cfg.server_time_poll_interval_s)

    def stop(self) -> None:
        self._stop.set()

    async def sample_once(self) -> float:
        t0 = self.now_ms()
        server = await self.adapter.fetch_server_time(self.market)
        t1 = self.now_ms()
        self.clock.add_sample(t0, t1, server)
        self.health.last_update_local_ms = t1
        self.health.messages += 1
        self.health.synced = True
        drift = abs(self.clock.offset_ms)
        if drift > self.cfg.max_clock_drift_warn_ms and self._warn.allow("drift", t1):
            self.events.emit(
                "clock_drift",
                "local clock differs from exchange clock",
                level="WARNING",
                offset_ms=round(self.clock.offset_ms, 1),
                rtt_ms=self.clock.rtt_ms,
            )
        return self.clock.offset_ms

    async def run(self) -> None:
        backoff = _backoff(self.feeds_cfg)
        while not self._stop.is_set():
            try:
                await self.sample_once()
                backoff.reset()
                await self.sleep(self.cfg.server_time_poll_interval_s)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.health.last_error = repr(exc)
                self.events.emit("clock_error", "server time request failed", level="WARNING", error=repr(exc))
                await self.sleep(backoff.next_delay())


async def cancel_all(tasks: list[asyncio.Task]) -> None:
    for t in tasks:
        t.cancel()
    for t in tasks:
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await t
