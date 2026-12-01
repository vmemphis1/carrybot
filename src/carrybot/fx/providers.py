"""Live AUD-per-USDT quotes from public Australian/Kraken tickers (no keys)."""

from __future__ import annotations

import statistics
from abc import ABC, abstractmethod
from typing import Any

from carrybot.models import FxQuote
from carrybot.net.http import PublicHttpClient
from carrybot.config import PCT


class FxProvider(ABC):
    name: str
    url: str
    params: dict[str, str] | None = None

    async def fetch(self, http: PublicHttpClient, now_ms: int) -> FxQuote:
        data = await http.get_json(self.url, self.params)
        bid, ask = self.parse(data)
        if not (0 < bid <= ask):
            raise ValueError(f"{self.name}: invalid quote bid={bid} ask={ask}")
        return FxQuote(source=self.name, bid=bid, ask=ask, ts_ms=now_ms, providers=(self.name,))

    @staticmethod
    @abstractmethod
    def parse(data: Any) -> tuple[float, float]: ...


class BtcMarkets(FxProvider):
    name = "btcmarkets"
    url = "https://api.btcmarkets.net/v3/markets/USDT-AUD/ticker"

    @staticmethod
    def parse(data: Any) -> tuple[float, float]:
        return float(data["bestBid"]), float(data["bestAsk"])


class IndependentReserve(FxProvider):
    name = "independentreserve"
    url = "https://api.independentreserve.com/Public/GetMarketSummary"
    params = {"primaryCurrencyCode": "Usdt", "secondaryCurrencyCode": "Aud"}

    @staticmethod
    def parse(data: Any) -> tuple[float, float]:
        return float(data["CurrentHighestBidPrice"]), float(data["CurrentLowestOfferPrice"])


class Kraken(FxProvider):
    name = "kraken"
    url = "https://api.kraken.com/0/public/Ticker"
    params = {"pair": "USDTAUD"}

    @staticmethod
    def parse(data: Any) -> tuple[float, float]:
        if data.get("error"):
            raise ValueError(f"kraken error: {data['error']}")
        (ticker,) = data["result"].values()
        return float(ticker["b"][0]), float(ticker["a"][0])


PROVIDERS: dict[str, type[FxProvider]] = {
    BtcMarkets.name: BtcMarkets,
    IndependentReserve.name: IndependentReserve,
    Kraken.name: Kraken,
}


def make_providers(names: list[str]) -> list[FxProvider]:
    return [PROVIDERS[n]() for n in names]


def combine_quotes(
    quotes: list[FxQuote], max_divergence_pct: float, min_providers: int, now_ms: int
) -> tuple[FxQuote | None, list[FxQuote]]:
    """Median mid of agreeing providers +/- median half-spread.

    Returns (combined quote or None, discarded outliers).
    """
    if len(quotes) < min_providers:
        return None, []
    median_mid = statistics.median(q.mid for q in quotes)
    keep, dropped = [], []
    for q in quotes:
        (keep if abs(q.mid / median_mid - 1.0) * PCT <= max_divergence_pct else dropped).append(q)
    if len(keep) < min_providers:
        return None, dropped
    mid = statistics.median(q.mid for q in keep)
    half = statistics.median(q.half_spread for q in keep)
    combined = FxQuote(
        source="median",
        bid=mid - half,
        ask=mid + half,
        ts_ms=now_ms,
        providers=tuple(q.source for q in keep),
    )
    return combined, dropped
