"""Binance public market-data adapter: spot + USDⓈ-M perpetual.

Order-book sequencing follows Binance's documented procedures
("How to manage a local order book correctly") for spot and USDⓈ-M futures,
which differ: spot chains events by U/u, futures by pu (previous u).
"""

from __future__ import annotations

import json
import statistics
from collections import deque
from typing import Any

from carrybot.adapters.base import (
    BookGapError,
    BookSync,
    DepthEvent,
    DepthSnapshotMsg,
    ExchangeAdapter,
    SyncResult,
)
from carrybot.config import BinanceCfg, FallbackInstrumentCfg
from carrybot.market.orderbook import LocalOrderBook
from carrybot.models import FundingRecord, InstrumentRules, Level, Market, MarkPriceUpdate
from carrybot.net.http import PublicHttpClient
from carrybot.timeutil import MS_PER_H, MS_PER_MIN, round_to_interval

# Binance REST paths (public market data). Kept here, next to their parsers.
SPOT_DEPTH = "/api/v3/depth"
SPOT_TIME = "/api/v3/time"
SPOT_EXCHANGE_INFO = "/api/v3/exchangeInfo"
PERP_DEPTH = "/fapi/v1/depth"
PERP_TIME = "/fapi/v1/time"
PERP_EXCHANGE_INFO = "/fapi/v1/exchangeInfo"
PERP_PREMIUM_INDEX = "/fapi/v1/premiumIndex"
PERP_FUNDING_RATE = "/fapi/v1/fundingRate"
PERP_FUNDING_INFO = "/fapi/v1/fundingInfo"
PERP_MARK_KLINES = "/fapi/v1/markPriceKlines"

FUNDING_HISTORY_MAX_LIMIT = 1000  # Binance maximum rows per fundingRate request
INTERVAL_INFERENCE_ROWS = 10  # recent settlements used to infer the funding interval


def _levels(raw: list[list[str]]) -> tuple[Level, ...]:
    return tuple((float(p), float(q)) for p, q in raw)


def _unwrap(raw: str | bytes) -> dict[str, Any] | None:
    msg = json.loads(raw)
    if not isinstance(msg, dict):
        return None
    if "stream" in msg and "data" in msg:  # combined-stream envelope
        msg = msg["data"]
    return msg if isinstance(msg, dict) else None


class BinanceSpotBookSync(BookSync):
    """Spot rules: ignore u <= book id; gap if U > book id + 1."""

    def __init__(self, book: LocalOrderBook, max_buffer: int):
        super().__init__(book, max_buffer)
        self.buffer: deque[DepthEvent] = deque(maxlen=max_buffer)

    def reset(self) -> None:
        self.buffer.clear()
        self.synced = False
        self.book.initialised = False

    def on_event(self, ev: DepthEvent) -> bool:
        if not self.synced:
            self.buffer.append(ev)
            return False
        return self._apply(ev)

    def _apply(self, ev: DepthEvent) -> bool:
        if ev.last_id <= self.book.update_id:
            return False  # already contained in the book
        if ev.first_id > self.book.update_id + 1:
            raise BookGapError(f"spot gap: book at {self.book.update_id}, event starts at {ev.first_id}")
        self.book.apply(ev.bids, ev.asks)
        self.book.update_id = ev.last_id
        self.book.exch_ts_ms = ev.exch_ts_ms
        return True

    def on_snapshot(self, snap: DepthSnapshotMsg) -> SyncResult:
        pending = [e for e in self.buffer if e.last_id > snap.last_update_id]
        if pending and pending[0].first_id > snap.last_update_id + 1:
            return SyncResult.TOO_OLD  # keep buffering, fetch a newer snapshot
        self.book.reset(snap.bids, snap.asks, snap.last_update_id, snap.exch_ts_ms)
        self.synced = True
        self.buffer.clear()
        for e in pending:
            self._apply(e)  # a gap inside the buffer raises BookGapError
        return SyncResult.SYNCED


class BinancePerpBookSync(BookSync):
    """USDⓈ-M rules: drop u < lastUpdateId; first event needs U <= id <= u; then pu == prev u."""

    def __init__(self, book: LocalOrderBook, max_buffer: int):
        super().__init__(book, max_buffer)
        self.buffer: deque[DepthEvent] = deque(maxlen=max_buffer)
        self.awaiting_first = False
        self.last_u: int | None = None

    def reset(self) -> None:
        self.buffer.clear()
        self.synced = False
        self.awaiting_first = False
        self.last_u = None
        self.book.initialised = False

    def on_event(self, ev: DepthEvent) -> bool:
        if not self.synced:
            self.buffer.append(ev)
            return False
        return self._process(ev)

    def _process(self, ev: DepthEvent) -> bool:
        if self.awaiting_first:
            if ev.last_id < self.book.update_id:
                return False
            if ev.first_id > self.book.update_id:
                raise BookGapError(f"perp gap: snapshot {self.book.update_id} older than first event U={ev.first_id}")
            self.awaiting_first = False
        elif ev.prev_last_id != self.last_u:
            raise BookGapError(f"perp gap: pu={ev.prev_last_id} != previous u={self.last_u}")
        self.book.apply(ev.bids, ev.asks)
        self.book.update_id = ev.last_id
        self.book.exch_ts_ms = ev.exch_ts_ms
        self.last_u = ev.last_id
        return True

    def on_snapshot(self, snap: DepthSnapshotMsg) -> SyncResult:
        pending = [e for e in self.buffer if e.last_id >= snap.last_update_id]
        if pending and pending[0].first_id > snap.last_update_id:
            return SyncResult.TOO_OLD
        self.book.reset(snap.bids, snap.asks, snap.last_update_id, snap.exch_ts_ms)
        self.synced = True
        self.awaiting_first = True
        self.last_u = None
        self.buffer.clear()
        for e in pending:
            self._process(e)
        return SyncResult.SYNCED


class BinanceAdapter(ExchangeAdapter):
    venue = "binance"

    def __init__(self, cfg: BinanceCfg, fallback: FallbackInstrumentCfg, http: PublicHttpClient | None):
        self.cfg = cfg
        self.fallback = fallback
        self.http = http

    # ---- identifiers --------------------------------------------------------
    def symbol(self, market: Market) -> str:
        return self.cfg.spot_symbol if market is Market.SPOT else self.cfg.perp_symbol

    # ---- websocket ----------------------------------------------------------
    def depth_stream_url(self, market: Market) -> str:
        if market is Market.SPOT:
            name = f"{self.cfg.spot_symbol.lower()}@depth@{self.cfg.spot_depth_speed_ms}ms"
            return f"{self.cfg.spot_ws_base}/stream?streams={name}"
        name = f"{self.cfg.perp_symbol.lower()}@depth@{self.cfg.perp_depth_speed_ms}ms"
        return f"{self.cfg.perp_depth_ws_base}/stream?streams={name}"

    def mark_stream_url(self) -> str:
        suffix = "@markPrice@1s" if self.cfg.mark_price_speed_s == 1 else "@markPrice"
        return f"{self.cfg.perp_mark_ws_base}/stream?streams={self.cfg.perp_symbol.lower()}{suffix}"

    def parse_depth_event(self, market: Market, raw: str | bytes, local_ts_ms: int) -> DepthEvent | None:
        msg = _unwrap(raw)
        if not msg or msg.get("e") != "depthUpdate":
            return None
        return DepthEvent(
            first_id=int(msg["U"]),
            last_id=int(msg["u"]),
            prev_last_id=int(msg["pu"]) if "pu" in msg else None,
            bids=_levels(msg["b"]),
            asks=_levels(msg["a"]),
            exch_ts_ms=int(msg["E"]),
            local_ts_ms=local_ts_ms,
        )

    def parse_mark_event(self, raw: str | bytes, local_ts_ms: int) -> MarkPriceUpdate | None:
        msg = _unwrap(raw)
        if not msg or msg.get("e") != "markPriceUpdate" or msg.get("r") in (None, ""):
            return None
        return MarkPriceUpdate(
            symbol=msg["s"],
            mark_price=float(msg["p"]),
            index_price=float(msg["i"]),
            predicted_funding_rate=float(msg["r"]),
            next_funding_time_ms=int(msg["T"]),
            exch_ts_ms=int(msg["E"]),
            local_ts_ms=local_ts_ms,
        )

    def make_book_sync(self, market: Market, book: LocalOrderBook, max_buffer: int) -> BookSync:
        if market is Market.SPOT:
            return BinanceSpotBookSync(book, max_buffer)
        return BinancePerpBookSync(book, max_buffer)

    # ---- REST -----------------------------------------------------------------
    def _url(self, market: Market, path: str) -> str:
        base = self.cfg.spot_rest_base if market is Market.SPOT else self.cfg.perp_rest_base
        return f"{base}{path}"

    async def _get(self, url: str, params: dict[str, Any] | None = None) -> Any:
        if self.http is None:
            raise RuntimeError("adapter created without an HTTP client")
        return await self.http.get_json(url, params)

    async def fetch_depth_snapshot(self, market: Market, limit: int) -> DepthSnapshotMsg:
        path = SPOT_DEPTH if market is Market.SPOT else PERP_DEPTH
        data = await self._get(self._url(market, path), {"symbol": self.symbol(market), "limit": limit})
        return parse_depth_snapshot(data)

    async def fetch_server_time(self, market: Market) -> int:
        path = SPOT_TIME if market is Market.SPOT else PERP_TIME
        data = await self._get(self._url(market, path))
        return int(data["serverTime"])

    async def fetch_mark_price(self, local_ts_ms: int) -> MarkPriceUpdate:
        data = await self._get(self._url(Market.PERP, PERP_PREMIUM_INDEX), {"symbol": self.cfg.perp_symbol})
        return parse_premium_index(data, local_ts_ms)

    async def fetch_funding_history(self, start_ms: int | None, end_ms: int | None, limit: int) -> list[FundingRecord]:
        params: dict[str, Any] = {"symbol": self.cfg.perp_symbol, "limit": min(limit, FUNDING_HISTORY_MAX_LIMIT)}
        if start_ms is not None:
            params["startTime"] = start_ms
        if end_ms is not None:
            params["endTime"] = end_ms
        data = await self._get(self._url(Market.PERP, PERP_FUNDING_RATE), params)
        return parse_funding_history(data)

    async def fetch_instrument_rules(self) -> InstrumentRules:
        spot_info = await self._get(self._url(Market.SPOT, SPOT_EXCHANGE_INFO), {"symbol": self.cfg.spot_symbol})
        perp_info = await self._get(self._url(Market.PERP, PERP_EXCHANGE_INFO))
        spot_step, spot_min = parse_spot_filters(spot_info, self.cfg.spot_symbol)
        perp_step, perp_min = parse_perp_filters(perp_info, self.cfg.perp_symbol)
        history = await self.fetch_funding_history(None, None, limit=INTERVAL_INFERENCE_ROWS)
        interval_ms = infer_funding_interval_ms(history) or int(self.fallback.funding_interval_hours * MS_PER_H)
        return InstrumentRules(
            spot_qty_step=spot_step,
            spot_min_notional=spot_min,
            perp_qty_step=perp_step,
            perp_min_notional=perp_min,
            funding_interval_ms=interval_ms,
            source="exchangeInfo",
        )

    async def fetch_mark_price_at(self, ts_ms: int) -> float | None:
        params = {"symbol": self.cfg.perp_symbol, "interval": "1m", "startTime": ts_ms, "endTime": ts_ms + MS_PER_MIN - 1, "limit": 1}
        rows = await self._get(self._url(Market.PERP, PERP_MARK_KLINES), params)
        return float(rows[0][1]) if rows else None  # open of the minute starting at ts_ms

    def fallback_rules(self) -> InstrumentRules:
        f = self.fallback
        return InstrumentRules(
            spot_qty_step=f.spot_qty_step,
            spot_min_notional=f.spot_min_notional_usdt,
            perp_qty_step=f.perp_qty_step,
            perp_min_notional=f.perp_min_notional_usdt,
            funding_interval_ms=int(f.funding_interval_hours * MS_PER_H),
            source="fallback_config",
        )

    def declared_endpoints(self) -> list[str]:
        c = self.cfg
        return [
            c.spot_rest_base + SPOT_DEPTH,
            c.spot_rest_base + SPOT_TIME,
            c.spot_rest_base + SPOT_EXCHANGE_INFO,
            c.perp_rest_base + PERP_DEPTH,
            c.perp_rest_base + PERP_TIME,
            c.perp_rest_base + PERP_EXCHANGE_INFO,
            c.perp_rest_base + PERP_PREMIUM_INDEX,
            c.perp_rest_base + PERP_FUNDING_RATE,
            c.perp_rest_base + PERP_FUNDING_INFO,
            c.perp_rest_base + PERP_MARK_KLINES,
            self.depth_stream_url(Market.SPOT),
            self.depth_stream_url(Market.PERP),
            self.mark_stream_url(),
        ]


# ---- pure parsers (unit-tested with documented payloads) ----------------------


def parse_depth_snapshot(data: dict[str, Any]) -> DepthSnapshotMsg:
    exch_ts = data.get("E") or data.get("T")
    return DepthSnapshotMsg(
        last_update_id=int(data["lastUpdateId"]),
        bids=_levels(data["bids"]),
        asks=_levels(data["asks"]),
        exch_ts_ms=int(exch_ts) if exch_ts else None,
    )


def parse_premium_index(data: dict[str, Any], local_ts_ms: int) -> MarkPriceUpdate:
    # Binance names the CURRENT predicted rate "lastFundingRate" on this endpoint.
    return MarkPriceUpdate(
        symbol=data["symbol"],
        mark_price=float(data["markPrice"]),
        index_price=float(data["indexPrice"]),
        predicted_funding_rate=float(data["lastFundingRate"]),
        next_funding_time_ms=int(data["nextFundingTime"]),
        exch_ts_ms=int(data["time"]),
        local_ts_ms=local_ts_ms,
    )


def parse_funding_history(data: list[dict[str, Any]]) -> list[FundingRecord]:
    """Settled rates. Funding timestamps carry a few ms of jitter: round to the minute."""
    out = []
    for row in data:
        t = round_to_interval(int(row["fundingTime"]), MS_PER_MIN)
        mark = row.get("markPrice")
        out.append(
            FundingRecord(
                symbol=row["symbol"],
                funding_time_ms=t,
                rate=float(row["fundingRate"]),
                mark_price=float(mark) if mark not in (None, "") else None,
            )
        )
    out.sort(key=lambda r: r.funding_time_ms)
    return out


def infer_funding_interval_ms(history: list[FundingRecord]) -> int | None:
    """Median spacing of recent settlements, rounded to whole hours."""
    times = [r.funding_time_ms for r in history]
    if len(times) < 2:
        return None
    gaps = [b - a for a, b in zip(times, times[1:]) if b > a]
    if not gaps:
        return None
    hours = round(statistics.median(gaps) / MS_PER_H)
    return int(hours * MS_PER_H) if hours > 0 else None


def _filters(sym: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {f["filterType"]: f for f in sym.get("filters", [])}


def parse_spot_filters(info: dict[str, Any], symbol: str) -> tuple[float, float]:
    sym = next(s for s in info["symbols"] if s["symbol"] == symbol)
    f = _filters(sym)
    step = float(f["LOT_SIZE"]["stepSize"])
    notional = f.get("NOTIONAL") or f.get("MIN_NOTIONAL") or {}
    min_notional = float(notional.get("minNotional", 0.0))
    return step, min_notional


def parse_perp_filters(info: dict[str, Any], symbol: str) -> tuple[float, float]:
    sym = next(s for s in info["symbols"] if s["symbol"] == symbol)
    f = _filters(sym)
    market_lot = f.get("MARKET_LOT_SIZE") or f["LOT_SIZE"]
    step = max(float(market_lot["stepSize"]), float(f["LOT_SIZE"]["stepSize"]))
    min_notional = float(f.get("MIN_NOTIONAL", {}).get("notional", 0.0))
    return step, min_notional
