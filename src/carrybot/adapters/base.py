"""Pluggable exchange-adapter interface (public market data only).

An adapter knows an exchange's public URLs, message formats and order-book
sequencing rules. Feed runners in ``carrybot.market.feeds`` drive any adapter
through this interface, so adding Bybit or OKX means implementing this class
(see README, "Adding an exchange adapter").
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from enum import Enum

from carrybot.market.orderbook import LocalOrderBook
from carrybot.models import FundingRecord, InstrumentRules, Level, Market, MarkPriceUpdate


@dataclass(frozen=True)
class DepthEvent:
    """One diff-depth update (absolute quantities per price level)."""

    first_id: int  # Binance "U"
    last_id: int  # Binance "u"
    prev_last_id: int | None  # Binance futures "pu" (None on spot)
    bids: tuple[Level, ...]
    asks: tuple[Level, ...]
    exch_ts_ms: int
    local_ts_ms: int


@dataclass(frozen=True)
class DepthSnapshotMsg:
    last_update_id: int
    bids: tuple[Level, ...]
    asks: tuple[Level, ...]
    exch_ts_ms: int | None


class BookGapError(RuntimeError):
    """A sequence gap was detected: the local book must be discarded and resynced."""


class SyncResult(str, Enum):
    SYNCED = "synced"
    TOO_OLD = "snapshot_too_old"  # snapshot predates buffered events: fetch another


class BookSync(ABC):
    """Exchange-specific state machine keeping a LocalOrderBook in sequence."""

    def __init__(self, book: LocalOrderBook, max_buffer: int):
        self.book = book
        self.max_buffer = max_buffer
        self.synced = False

    @abstractmethod
    def reset(self) -> None:
        """Discard the book and start buffering for a fresh snapshot."""

    @abstractmethod
    def on_event(self, ev: DepthEvent) -> bool:
        """Buffer or apply an event. Returns True if the book changed. Raises BookGapError."""

    @abstractmethod
    def on_snapshot(self, snap: DepthSnapshotMsg) -> SyncResult:
        """Seed the book from a REST snapshot and replay buffered events."""


class ExchangeAdapter(ABC):
    venue: str

    # ---- identifiers ------------------------------------------------------
    @abstractmethod
    def symbol(self, market: Market) -> str: ...

    # ---- websocket --------------------------------------------------------
    @abstractmethod
    def depth_stream_url(self, market: Market) -> str: ...

    @abstractmethod
    def mark_stream_url(self) -> str: ...

    @abstractmethod
    def parse_depth_event(self, market: Market, raw: str | bytes, local_ts_ms: int) -> DepthEvent | None: ...

    @abstractmethod
    def parse_mark_event(self, raw: str | bytes, local_ts_ms: int) -> MarkPriceUpdate | None: ...

    @abstractmethod
    def make_book_sync(self, market: Market, book: LocalOrderBook, max_buffer: int) -> BookSync: ...

    # ---- REST -------------------------------------------------------------
    @abstractmethod
    async def fetch_depth_snapshot(self, market: Market, limit: int) -> DepthSnapshotMsg: ...

    @abstractmethod
    async def fetch_server_time(self, market: Market) -> int: ...

    @abstractmethod
    async def fetch_mark_price(self, local_ts_ms: int) -> MarkPriceUpdate: ...

    @abstractmethod
    async def fetch_funding_history(self, start_ms: int | None, end_ms: int | None, limit: int) -> list[FundingRecord]: ...

    @abstractmethod
    async def fetch_instrument_rules(self) -> InstrumentRules: ...

    @abstractmethod
    async def fetch_mark_price_at(self, ts_ms: int) -> float | None:
        """Historical mark price at ts_ms (used if a settlement record lacks it)."""

    # ---- introspection (used by the no-private-endpoints test) -------------
    @abstractmethod
    def declared_endpoints(self) -> list[str]:
        """Every URL this adapter can request or connect to."""
