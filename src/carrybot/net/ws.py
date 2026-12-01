"""WebSocket helpers: guarded connect, idle timeout and reconnect backoff."""

from __future__ import annotations

import asyncio
import os
import random
import ssl
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any, Protocol

from carrybot.net.guard import check_ws


class Backoff:
    """Exponential backoff with jitter: initial * multiplier**n, capped, +/- jitter."""

    def __init__(self, initial_s: float, max_s: float, multiplier: float, jitter_pct: float, rng: random.Random | None = None):
        self.initial_s = initial_s
        self.max_s = max_s
        self.multiplier = multiplier
        self.jitter = jitter_pct / 100.0
        self.attempt = 0
        self._rng = rng or random.Random()

    def next_delay(self) -> float:
        base = min(self.max_s, self.initial_s * (self.multiplier**self.attempt))
        self.attempt += 1
        if self.jitter:
            base *= 1.0 + self._rng.uniform(-self.jitter, self.jitter)
        return max(0.0, base)

    def reset(self) -> None:
        self.attempt = 0


class WsConnection(Protocol):
    async def recv(self) -> Any: ...

    async def close(self) -> None: ...


Connector = Callable[[str, float], Any]  # (url, open_timeout_s) -> async context manager yielding WsConnection


PROXY_ENV_VARS = ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy")


def tls_context() -> ssl.SSLContext:
    """Trust exactly what the REST client (httpx) trusts: SSL_CERT_FILE / SSL_CERT_DIR
    when set, otherwise certifi's public CA bundle. Verification is never disabled."""
    cafile, capath = os.environ.get("SSL_CERT_FILE"), os.environ.get("SSL_CERT_DIR")
    if cafile or capath:
        return ssl.create_default_context(cafile=cafile, capath=capath)
    import certifi

    return ssl.create_default_context(cafile=certifi.where())


def env_proxy() -> str | None:
    """Route like the REST client: a proxy only when one is set in the environment.
    (`websockets` would otherwise also pick up OS-level proxy settings, which the REST
    client ignores, so the two could reach the exchange by different paths.)"""
    return next((os.environ[k] for k in PROXY_ENV_VARS if os.environ.get(k)), None)


@asynccontextmanager
async def websockets_connector(url: str, open_timeout_s: float) -> AsyncIterator[WsConnection]:
    """Default connector using the `websockets` library (auto-pongs exchange pings)."""
    check_ws(url)
    from websockets.asyncio.client import connect  # imported lazily for tests without network

    async with connect(url, open_timeout=open_timeout_s, max_size=None, ping_interval=None, ssl=tls_context(),
                       proxy=env_proxy()) as ws:
        yield ws


async def recv_with_idle_timeout(ws: WsConnection, idle_timeout_s: float) -> Any:
    """Receive one message, raising TimeoutError if the socket is silent for too long."""
    return await asyncio.wait_for(ws.recv(), timeout=idle_timeout_s)
