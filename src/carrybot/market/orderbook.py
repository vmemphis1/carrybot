"""Local L2 order book maintained from snapshots + diff updates."""

from __future__ import annotations

from collections.abc import Iterable

from sortedcontainers import SortedDict

from carrybot.models import BookSnapshot, Level, Market


def _neg(price: float) -> float:
    return -price


class LocalOrderBook:
    """Price-level book. Bids iterate highest-first, asks lowest-first."""

    def __init__(self, venue: str, market: Market, symbol: str):
        self.venue = venue
        self.market = market
        self.symbol = symbol
        self.bids: SortedDict = SortedDict(_neg)
        self.asks: SortedDict = SortedDict()
        self.update_id: int = 0
        self.exch_ts_ms: int | None = None
        self.initialised = False

    def reset(self, bids: Iterable[Level], asks: Iterable[Level], update_id: int, exch_ts_ms: int | None = None) -> None:
        self.bids.clear()
        self.asks.clear()
        for p, q in bids:
            if q > 0:
                self.bids[p] = q
        for p, q in asks:
            if q > 0:
                self.asks[p] = q
        self.update_id = update_id
        self.exch_ts_ms = exch_ts_ms
        self.initialised = True

    def apply(self, bids: Iterable[Level], asks: Iterable[Level]) -> None:
        """Apply absolute-quantity level updates (quantity 0 removes the level)."""
        for p, q in bids:
            if q == 0:
                self.bids.pop(p, None)  # removing an unknown level is normal
            else:
                self.bids[p] = q
        for p, q in asks:
            if q == 0:
                self.asks.pop(p, None)
            else:
                self.asks[p] = q

    def best_bid(self) -> float | None:
        return self.bids.peekitem(0)[0] if self.bids else None

    def best_ask(self) -> float | None:
        return self.asks.peekitem(0)[0] if self.asks else None

    def mid(self) -> float | None:
        bb, ba = self.best_bid(), self.best_ask()
        if bb is None or ba is None:
            return None
        return 0.5 * (bb + ba)

    def is_crossed(self) -> bool:
        bb, ba = self.best_bid(), self.best_ask()
        return bb is not None and ba is not None and bb >= ba

    def snapshot(self, local_ts_ms: int, server_ts_ms: int, levels: int | None = None) -> BookSnapshot:
        bids = list(self.bids.items()) if levels is None else list(self.bids.items()[:levels])
        asks = list(self.asks.items()) if levels is None else list(self.asks.items()[:levels])
        return BookSnapshot(
            venue=self.venue,
            market=self.market,
            symbol=self.symbol,
            update_id=self.update_id,
            exch_ts_ms=self.exch_ts_ms,
            local_ts_ms=local_ts_ms,
            server_ts_ms=server_ts_ms,
            bids=tuple((float(p), float(q)) for p, q in bids),
            asks=tuple((float(p), float(q)) for p, q in asks),
        )

    def __len__(self) -> int:
        return len(self.bids) + len(self.asks)
