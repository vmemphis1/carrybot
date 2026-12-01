"""Public-endpoint guard.

This bot is SIMULATION ONLY. Every outbound HTTP request and WebSocket
connection is checked against a POSITIVE allowlist of public market-data
endpoints before it is made. Anything not on the list is refused with
``ForbiddenEndpointError``. There is intentionally no way to attach headers,
credentials or a request body, and only HTTP GET exists.

Policy (not tunable): changing this list is a deliberate code change that the
test suite (tests/test_no_private_endpoints.py) re-checks.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import parse_qsl, urlsplit


class ForbiddenEndpointError(RuntimeError):
    """Raised when code tries to reach anything but an allow-listed public endpoint."""


@dataclass(frozen=True)
class AllowedRest:
    host: str
    path: str  # exact path, or a prefix when `prefix` is True
    params: frozenset[str]  # permitted query-parameter names
    prefix: bool = False

    def matches(self, host: str, path: str) -> bool:
        if host != self.host:
            return False
        return path.startswith(self.path) if self.prefix else path == self.path


_SYMBOL = frozenset({"symbol"})
_SYMBOL_LIMIT = frozenset({"symbol", "limit"})
_KLINES = frozenset({"symbol", "interval", "startTime", "endTime", "limit"})
_NONE: frozenset[str] = frozenset()

_BINANCE_SPOT_HOSTS = ("api.binance.com", "data-api.binance.vision")

REST_ALLOWLIST: tuple[AllowedRest, ...] = (
    # --- Binance spot: public market data -----------------------------------
    *(AllowedRest(h, "/api/v3/ping", _NONE) for h in _BINANCE_SPOT_HOSTS),
    *(AllowedRest(h, "/api/v3/time", _NONE) for h in _BINANCE_SPOT_HOSTS),
    *(AllowedRest(h, "/api/v3/exchangeInfo", _SYMBOL) for h in _BINANCE_SPOT_HOSTS),
    *(AllowedRest(h, "/api/v3/depth", _SYMBOL_LIMIT) for h in _BINANCE_SPOT_HOSTS),
    *(AllowedRest(h, "/api/v3/klines", _KLINES) for h in _BINANCE_SPOT_HOSTS),
    *(AllowedRest(h, "/api/v3/ticker/bookTicker", _SYMBOL) for h in _BINANCE_SPOT_HOSTS),
    # --- Binance USDⓈ-M futures: public market data --------------------------
    AllowedRest("fapi.binance.com", "/fapi/v1/ping", _NONE),
    AllowedRest("fapi.binance.com", "/fapi/v1/time", _NONE),
    AllowedRest("fapi.binance.com", "/fapi/v1/exchangeInfo", _NONE),
    AllowedRest("fapi.binance.com", "/fapi/v1/depth", _SYMBOL_LIMIT),
    AllowedRest("fapi.binance.com", "/fapi/v1/premiumIndex", _SYMBOL),
    AllowedRest("fapi.binance.com", "/fapi/v1/fundingRate", frozenset({"symbol", "startTime", "endTime", "limit"})),
    AllowedRest("fapi.binance.com", "/fapi/v1/fundingInfo", _NONE),
    AllowedRest("fapi.binance.com", "/fapi/v1/klines", _KLINES),
    AllowedRest("fapi.binance.com", "/fapi/v1/markPriceKlines", _KLINES),
    AllowedRest("fapi.binance.com", "/fapi/v1/premiumIndexKlines", _KLINES),
    # --- Binance public bulk archive (historical files) ----------------------
    AllowedRest("data.binance.vision", "/data/spot/", _NONE, prefix=True),
    AllowedRest("data.binance.vision", "/data/futures/um/", _NONE, prefix=True),
    # --- AUD/USDT public tickers ---------------------------------------------
    AllowedRest("api.btcmarkets.net", "/v3/markets/USDT-AUD/ticker", _NONE),
    AllowedRest("api.btcmarkets.net", "/v3/markets/USDT-AUD/candles", frozenset({"timeWindow", "from", "to", "limit"})),
    AllowedRest(
        "api.independentreserve.com",
        "/Public/GetMarketSummary",
        frozenset({"primaryCurrencyCode", "secondaryCurrencyCode"}),
    ),
    AllowedRest("api.kraken.com", "/0/public/Ticker", frozenset({"pair"})),
    # Portfolio bot: public daily prices/distributions (Yahoo chart API) and RBA statistical tables.
    AllowedRest("query1.finance.yahoo.com", "/v8/finance/chart/", frozenset({"period1", "period2", "interval", "events", "includeAdjustedClose"}),
                prefix=True),
    AllowedRest("www.rba.gov.au", "/statistics/tables/", _NONE, prefix=True),
)

# WebSocket hosts and the URL path prefixes they may be opened on. The futures
# host serves three path families; only /public and /market are market data.
WS_ALLOWED: dict[str, tuple[str, ...]] = {
    "stream.binance.com": ("/ws/", "/stream"),
    "data-stream.binance.vision": ("/ws/", "/stream"),
    "fstream.binance.com": ("/public/ws/", "/public/stream", "/market/ws/", "/market/stream"),
}

# Public stream names only (lower-case symbol + public channel).
PUBLIC_STREAM = re.compile(
    r"^[a-z0-9]+@(depth(5|10|20)?(@(100|250|500|1000)ms)?|markPrice(@1s)?|bookTicker|aggTrade|kline_[0-9a-z]+)$"
)


def check_rest(url: str, params: dict | None = None) -> None:
    """Raise ForbiddenEndpointError unless (url, params) is an allow-listed public GET."""
    parts = urlsplit(url)
    if parts.scheme != "https":
        raise ForbiddenEndpointError(f"only https is allowed: {url}")
    if parts.username or parts.password:
        raise ForbiddenEndpointError("credentials in URL are not allowed")
    host = (parts.hostname or "").lower()
    rule = next((r for r in REST_ALLOWLIST if r.matches(host, parts.path)), None)
    if rule is None:
        raise ForbiddenEndpointError(f"endpoint not on the public allowlist: {host}{parts.path}")
    names = {k for k, _ in parse_qsl(parts.query, keep_blank_values=True)}
    names |= set((params or {}).keys())
    unexpected = names - rule.params
    if unexpected:
        raise ForbiddenEndpointError(f"query parameters not allowed for {host}{parts.path}: {sorted(unexpected)}")


def check_ws(url: str) -> None:
    """Raise ForbiddenEndpointError unless url is a public market-data stream."""
    parts = urlsplit(url)
    if parts.scheme != "wss":
        raise ForbiddenEndpointError(f"only wss is allowed: {url}")
    host = (parts.hostname or "").lower()
    prefixes = WS_ALLOWED.get(host)
    if prefixes is None:
        raise ForbiddenEndpointError(f"websocket host not allowed: {host}")
    path = parts.path
    matched = next((p for p in prefixes if path.startswith(p)), None)
    if matched is None:
        raise ForbiddenEndpointError(f"websocket path not allowed: {host}{path}")
    if matched.endswith("/ws/"):
        streams = [path[len(matched) :]]
        if parts.query:
            raise ForbiddenEndpointError("raw stream URLs take no query string")
    else:
        if path != matched:
            raise ForbiddenEndpointError(f"unexpected combined-stream path: {path}")
        query = dict(parse_qsl(parts.query))
        if set(query) != {"streams"}:
            raise ForbiddenEndpointError("combined streams accept only ?streams=")
        streams = query["streams"].split("/")
    for name in streams:
        if not PUBLIC_STREAM.match(name):
            raise ForbiddenEndpointError(f"stream is not a public market-data stream: {name!r}")
