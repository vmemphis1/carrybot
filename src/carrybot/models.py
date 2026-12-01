"""Core value types shared across the bot.

Conventions: prices in USDT, quantities in BTC (base asset), timestamps in
integer milliseconds since the Unix epoch (UTC), rates as decimal fractions.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any

Level = tuple[float, float]  # (price, quantity)


class Market(str, Enum):
    SPOT = "spot"
    PERP = "perp"


class Side(str, Enum):
    BUY = "buy"
    SELL = "sell"

    @property
    def sign(self) -> int:
        return 1 if self is Side.BUY else -1

    def opposite(self) -> "Side":
        return Side.SELL if self is Side.BUY else Side.BUY


@dataclass(frozen=True)
class BookSnapshot:
    """Immutable copy of a local order book at one instant."""

    venue: str
    market: Market
    symbol: str
    update_id: int
    exch_ts_ms: int | None  # exchange event time of the last applied update
    local_ts_ms: int  # local wall clock when the snapshot was taken
    server_ts_ms: int  # exchange-clock estimate when the snapshot was taken
    bids: tuple[Level, ...]  # best (highest) first
    asks: tuple[Level, ...]  # best (lowest) first

    @property
    def best_bid(self) -> float | None:
        return self.bids[0][0] if self.bids else None

    @property
    def best_ask(self) -> float | None:
        return self.asks[0][0] if self.asks else None

    @property
    def mid(self) -> float | None:
        if not self.bids or not self.asks:
            return None
        return 0.5 * (self.bids[0][0] + self.asks[0][0])

    def reference(self) -> str:
        """Compact identifier used to reference this snapshot from fill logs."""
        return f"{self.venue}:{self.market.value}:{self.symbol}:{self.update_id}@{self.local_ts_ms}"

    def to_record(self, levels: int) -> dict[str, Any]:
        return {
            "ref": self.reference(),
            "venue": self.venue,
            "market": self.market.value,
            "symbol": self.symbol,
            "update_id": self.update_id,
            "exch_ts_ms": self.exch_ts_ms,
            "local_ts_ms": self.local_ts_ms,
            "server_ts_ms": self.server_ts_ms,
            "bids": [list(lv) for lv in self.bids[:levels]],
            "asks": [list(lv) for lv in self.asks[:levels]],
        }


@dataclass(frozen=True)
class MarkPriceUpdate:
    """Perp mark price stream payload (includes the predicted funding rate)."""

    symbol: str
    mark_price: float
    index_price: float
    predicted_funding_rate: float  # decimal per funding interval
    next_funding_time_ms: int
    exch_ts_ms: int
    local_ts_ms: int


@dataclass(frozen=True)
class FundingRecord:
    """A SETTLED funding rate published by the exchange after settlement."""

    symbol: str
    funding_time_ms: int
    rate: float  # decimal per interval
    mark_price: float | None  # mark price used for settlement, when published


@dataclass(frozen=True)
class FxQuote:
    """AUD per 1 USDT."""

    source: str
    bid: float
    ask: float
    ts_ms: int  # local receive time
    providers: tuple[str, ...] = ()

    @property
    def mid(self) -> float:
        return 0.5 * (self.bid + self.ask)

    @property
    def half_spread(self) -> float:
        return 0.5 * (self.ask - self.bid)


@dataclass(frozen=True)
class InstrumentRules:
    spot_qty_step: float
    spot_min_notional: float
    perp_qty_step: float
    perp_min_notional: float
    funding_interval_ms: int
    source: str  # "exchangeInfo" or "fallback_config"


@dataclass
class FeedHealth:
    """Liveness/sync status of one data feed."""

    name: str
    last_update_local_ms: int | None = None
    last_exchange_ts_ms: int | None = None
    connected: bool = False
    synced: bool = False
    reconnects: int = 0
    resyncs: int = 0
    gaps: int = 0
    messages: int = 0
    last_error: str | None = None

    def age_s(self, now_local_ms: int) -> float:
        if self.last_update_local_ms is None:
            return float("inf")
        return max(0.0, (now_local_ms - self.last_update_local_ms) / 1000.0)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class OrderIntent:
    """A simulated market order the strategy/risk layer wants executed."""

    market: Market
    side: Side
    qty: float  # base quantity, already rounded to the instrument step


@dataclass
class LegFill:
    """One simulated market-order fill with full cost attribution."""

    fill_id: str
    trade_id: str
    market: Market
    side: Side
    qty: float
    vwap: float
    decision_ts_ms: int  # server time of the decision
    fill_ts_ms: int  # server time of the fill
    decision_mid: float
    fill_mid: float
    predicted_vwap: float  # book walk at the decision instant
    fee_asset: str
    fee_amount: float
    fee_usdt: float
    predicted_fee_usdt: float
    spread_impact_usdt: float  # (vwap vs fill-time mid), cost > 0
    latency_usdt: float  # (fill-time mid vs decision mid), cost > 0 when adverse
    predicted_slippage_usdt: float  # decision-time walk vs decision mid
    levels_used: int
    thin_book: bool
    stale_book: bool
    book_age_ms: int
    snapshot_ref: str
    decision_snapshot_ref: str
    leg_index: int  # 0 = first leg, 1 = second leg

    @property
    def notional(self) -> float:
        return self.qty * self.vwap

    @property
    def slippage_usdt(self) -> float:
        """Total execution shortfall vs the decision mid (excludes fees)."""
        return self.spread_impact_usdt + self.latency_usdt

    @property
    def total_cost_usdt(self) -> float:
        return self.fee_usdt + self.slippage_usdt

    @property
    def predicted_cost_usdt(self) -> float:
        return self.predicted_fee_usdt + self.predicted_slippage_usdt

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["market"] = self.market.value
        d["side"] = self.side.value
        d["slippage_usdt"] = self.slippage_usdt
        d["total_cost_usdt"] = self.total_cost_usdt
        d["predicted_cost_usdt"] = self.predicted_cost_usdt
        return d


@dataclass
class TradeResult:
    """A group of legs executed together (entry, exit, rebalance, ...)."""

    trade_id: str
    kind: str  # entry | exit | rebalance | forced_deleverage | kill_exit | liquidation
    reason: str
    decision_ts_ms: int
    interval_funding_time_ms: int  # funding interval this trade is attributed to
    legs: list[LegFill] = field(default_factory=list)
    leg_risk_usdt: float = 0.0  # second leg's adverse move between the two fill times
    snapshots: list[BookSnapshot] = field(default_factory=list)  # books used (audit trail)

    @property
    def fees_usdt(self) -> float:
        return sum(leg.fee_usdt for leg in self.legs)

    @property
    def slippage_usdt(self) -> float:
        return sum(leg.slippage_usdt for leg in self.legs)

    @property
    def total_cost_usdt(self) -> float:
        return self.fees_usdt + self.slippage_usdt

    @property
    def predicted_cost_usdt(self) -> float:
        return sum(leg.predicted_cost_usdt for leg in self.legs)

    @property
    def predicted_fees_usdt(self) -> float:
        return sum(leg.predicted_fee_usdt for leg in self.legs)

    @property
    def predicted_slippage_usdt(self) -> float:
        return sum(leg.predicted_slippage_usdt for leg in self.legs)

    def to_dict(self) -> dict[str, Any]:
        return {
            "trade_id": self.trade_id,
            "kind": self.kind,
            "reason": self.reason,
            "decision_ts_ms": self.decision_ts_ms,
            "interval_funding_time_ms": self.interval_funding_time_ms,
            "leg_risk_usdt": self.leg_risk_usdt,
            "fees_usdt": self.fees_usdt,
            "slippage_usdt": self.slippage_usdt,
            "total_cost_usdt": self.total_cost_usdt,
            "predicted_cost_usdt": self.predicted_cost_usdt,
            "legs": [leg.to_dict() for leg in self.legs],
        }
