"""WebSockets trust and route exactly like the REST client, and never skip verification."""

from __future__ import annotations

import asyncio
import ssl
from contextlib import asynccontextmanager

import certifi
import pytest

from carrybot.net import ws as wsmod

URL = "wss://fstream.binance.com/market/stream?streams=btcusdt@markPrice@1s"


@pytest.fixture
def no_env(monkeypatch):
    for k in ("SSL_CERT_FILE", "SSL_CERT_DIR", *wsmod.PROXY_ENV_VARS):
        monkeypatch.delenv(k, raising=False)


def test_tls_context_verifies_with_certifi_by_default(no_env):
    ctx = wsmod.tls_context()
    assert ctx.verify_mode is ssl.CERT_REQUIRED and ctx.check_hostname
    assert ctx.cert_store_stats()["x509_ca"] > 50  # certifi's public CAs are loaded


def test_tls_context_honours_ssl_cert_file(no_env, monkeypatch):
    monkeypatch.setenv("SSL_CERT_FILE", certifi.where())
    assert wsmod.tls_context().verify_mode is ssl.CERT_REQUIRED


def test_proxy_only_from_environment(no_env, monkeypatch):
    assert wsmod.env_proxy() is None  # OS-level proxy settings are ignored, like httpx(trust_env) does
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.local:3128")
    assert wsmod.env_proxy() == "http://proxy.local:3128"


def test_connector_passes_tls_and_proxy(no_env, monkeypatch):
    seen = {}

    @asynccontextmanager
    async def fake_connect(url, **kw):
        seen.update(kw, url=url)
        yield object()

    import websockets.asyncio.client as client

    monkeypatch.setattr(client, "connect", fake_connect)

    async def go():
        async with wsmod.websockets_connector(URL, 5.0):
            pass

    asyncio.run(go())
    assert seen["url"] == URL and seen["proxy"] is None
    assert isinstance(seen["ssl"], ssl.SSLContext) and seen["ssl"].verify_mode is ssl.CERT_REQUIRED
