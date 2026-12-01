"""HARD CONSTRAINT: the bot must never call authenticated/private or order endpoints.

Two layers are tested:
1. A static scan of every source/config file for private-endpoint paths, auth
   headers, request signing, order-placement verbs and non-GET HTTP calls.
   The forbidden patterns live ONLY in this file, which is excluded from the scan.
2. The runtime allowlist guard that every HTTP request / WebSocket connect passes.
"""

from __future__ import annotations

import inspect
import re
from pathlib import Path

import httpx
import pytest

from carrybot.adapters.binance import BinanceAdapter
from carrybot.fx.providers import PROVIDERS
from carrybot.net import guard
from carrybot.net.guard import ForbiddenEndpointError, check_rest, check_ws
from carrybot.net.http import PublicHttpClient

ROOT = Path(__file__).resolve().parents[1]
THIS_FILE = Path(__file__).resolve()

FORBIDDEN_PATTERNS = [
    # Binance spot private / trading
    r"/api/v3/order", r"/api/v3/account", r"/api/v3/myTrades", r"/api/v3/openOrders",
    r"/api/v3/allOrders", r"/api/v3/userDataStream", r"/api/v3/orderList", r"/sapi/", r"/wapi/",
    # Binance USDⓈ-M / COIN-M / portfolio / options private
    r"/fapi/v\d/order", r"/fapi/v\d/batchOrders", r"/fapi/v\d/allOpenOrders", r"/fapi/v\d/openOrders",
    r"/fapi/v\d/allOrders", r"/fapi/v\d/account", r"/fapi/v\d/balance", r"/fapi/v\d/positionRisk",
    r"/fapi/v\d/leverage\b", r"/fapi/v\d/marginType", r"/fapi/v\d/positionMargin", r"/fapi/v\d/listenKey",
    r"/fapi/v\d/userTrades", r"/fapi/v\d/income", r"/fapi/v\d/leverageBracket", r"/fapi/v\d/commissionRate",
    r"/fapi/v\d/multiAssetsMargin", r"/fapi/v\d/positionSide", r"/dapi/", r"/papi/", r"/eapi/",
    r"fstream\.binance\.com/private", r"/private/ws", r"/private/stream",
    # Bybit / OKX private
    r"/v5/order", r"/v5/position", r"/v5/account", r"/v5/asset", r"/api/v5/trade", r"/api/v5/account",
    r"/api/v5/asset",
    # Auth headers, signing, credentials
    r"X-MBX-APIKEY", r"X-BAPI-API-KEY", r"X-BAPI-SIGN", r"OK-ACCESS-KEY", r"OK-ACCESS-SIGN",
    r"\bhmac\b", r"signature", r"api[_-]?secret", r"secret[_-]?key", r"api[_-]?key", r"apikey",
    r"listenKey", r"recvWindow", r"private[_-]?key", r"passphrase",
    # Order placement verbs
    r"create_?order", r"place_?order", r"new_?order", r"cancel_?order", r"submit_?order",
    r"newOrderRespType", r"newClientOrderId", r"timeInForce",
    # Non-GET HTTP or third-party trading SDKs
    r"\.post\(", r"\.put\(", r"\.patch\(", r"method\s*=\s*['\"](POST|PUT|DELETE|PATCH)['\"]",
    r"\bccxt\b", r"python-binance", r"(?m)^\s*from\s+binance[\s.]", r"(?m)^\s*import\s+binance\b",
]

SCANNED_SUFFIXES = {".py", ".yaml", ".yml", ".toml", ".cfg", ".ini", ".json", ".sh"}
SCAN_DIRS = ["src", "tests", "tools"]
SCAN_FILES = ["config.yaml", "pyproject.toml"]


def _files_to_scan() -> list[Path]:
    files: list[Path] = []
    for d in SCAN_DIRS:
        base = ROOT / d
        if base.exists():
            files += [p for p in base.rglob("*") if p.is_file() and p.suffix in SCANNED_SUFFIXES]
    files += [ROOT / f for f in SCAN_FILES if (ROOT / f).exists()]
    return [f for f in files if f.resolve() != THIS_FILE and "__pycache__" not in f.parts]


def test_static_scan_finds_no_private_endpoints_or_signing():
    offenders = []
    compiled = [re.compile(p, re.IGNORECASE) for p in FORBIDDEN_PATTERNS]
    files = _files_to_scan()
    assert len(files) > 10, "scan found suspiciously few files"
    for path in files:
        text = path.read_text(encoding="utf-8", errors="replace")
        for pat in compiled:
            for m in pat.finditer(text):
                line = text.count("\n", 0, m.start()) + 1
                offenders.append(f"{path.relative_to(ROOT)}:{line}: matches {pat.pattern!r}")
    assert not offenders, "Private/trading endpoint patterns found:\n" + "\n".join(offenders)


def test_scanner_would_catch_a_violation(tmp_path):
    """Self-test: the patterns really do flag private calls."""
    sample = 'url = "https://fapi.binance.com/fapi/v1/order"; headers={"X-MBX-APIKEY": k}'
    hits = [p for p in FORBIDDEN_PATTERNS if re.search(p, sample, re.IGNORECASE)]
    assert hits


@pytest.mark.parametrize(
    "url",
    [
        "https://api.binance.com/api/v3/order",
        "https://api.binance.com/api/v3/account",
        "https://api.binance.com/sapi/v1/capital/config/getall",
        "https://fapi.binance.com/fapi/v1/order",
        "https://fapi.binance.com/fapi/v2/account",
        "https://fapi.binance.com/fapi/v1/leverageBracket",
        "https://fapi.binance.com/fapi/v1/listenKey",
        "https://api.bybit.com/v5/order/create",
        "https://www.okx.com/api/v5/trade/order",
        "https://evil.example.com/api/v3/depth",
        "http://api.binance.com/api/v3/depth",  # plain http
        "https://user:pw@api.binance.com/api/v3/depth",
    ],
)
def test_runtime_guard_rejects_private_or_unknown_rest(url):
    with pytest.raises(ForbiddenEndpointError):
        check_rest(url, {})


def test_runtime_guard_rejects_unexpected_query_params():
    with pytest.raises(ForbiddenEndpointError):
        check_rest("https://api.binance.com/api/v3/depth", {"symbol": "BTCUSDT", "timestamp": 1, "sig": "x"})
    with pytest.raises(ForbiddenEndpointError):
        check_rest("https://fapi.binance.com/fapi/v1/depth?symbol=BTCUSDT&extra=1", None)


@pytest.mark.parametrize(
    "url",
    [
        "wss://fstream.binance.com/private/ws/abc",
        "wss://fstream.binance.com/ws/btcusdt@depth",  # legacy root path is not on the list
        "wss://stream.binance.com:9443/ws/3fa85f64-5717-4562-b3fc-2c963f66afa6",  # user-data style id
        "wss://stream.binance.com:9443/stream?streams=btcusdt@depth/someuserstream",
        "wss://evil.example.com/ws/btcusdt@depth",
        "ws://stream.binance.com:9443/ws/btcusdt@depth",
    ],
)
def test_runtime_guard_rejects_private_or_unknown_ws(url):
    with pytest.raises(ForbiddenEndpointError):
        check_ws(url)


def test_every_adapter_endpoint_is_allowlisted(cfg):
    adapter = BinanceAdapter(cfg.exchange.binance, cfg.exchange.fallback_instrument, None)
    endpoints = adapter.declared_endpoints()
    assert endpoints
    for url in endpoints:
        if url.startswith("wss://"):
            check_ws(url)
        else:
            check_rest(url, {})


def test_every_fx_provider_is_allowlisted():
    for cls in PROVIDERS.values():
        check_rest(cls.url, cls.params)


def test_http_client_is_get_only():
    public = {n for n, _ in inspect.getmembers(PublicHttpClient, inspect.isfunction) if not n.startswith("_")}
    assert public == {"get_json", "get_bytes", "aclose"}


def test_http_client_refuses_before_touching_network():
    calls = []

    def handler(request):  # pragma: no cover - must never run
        calls.append(request)
        return httpx.Response(200, json={})

    async def go():
        client = PublicHttpClient(timeout_s=1)
        client._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        with pytest.raises(ForbiddenEndpointError):
            await client.get_json("https://fapi.binance.com/fapi/v1/order", {"symbol": "BTCUSDT"})
        await client.aclose()

    import asyncio

    asyncio.run(go())
    assert calls == []


def test_allowlist_itself_contains_no_forbidden_paths():
    compiled = [re.compile(p, re.IGNORECASE) for p in FORBIDDEN_PATTERNS]
    for rule in guard.REST_ALLOWLIST:
        for pat in compiled:
            assert not pat.search(rule.path), f"{rule.path} matches forbidden {pat.pattern}"
    for host, prefixes in guard.WS_ALLOWED.items():
        assert all("private" not in p for p in prefixes)
