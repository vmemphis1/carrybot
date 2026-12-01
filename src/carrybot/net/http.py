"""GET-only HTTP client for public market data.

The client exposes exactly two methods, both HTTP GET, both routed through the
endpoint guard. There is no way to send headers, a body or credentials.
"""

from __future__ import annotations

import json
from typing import Any

import httpx

from carrybot.net.guard import check_rest

USER_AGENT = "carrybot-paper/0.1 (public market data only)"


class HttpError(RuntimeError):
    def __init__(self, url: str, status: int, body: str):
        super().__init__(f"HTTP {status} from {url}: {body[:300]}")
        self.url = url
        self.status = status
        self.body = body


class PublicHttpClient:
    def __init__(self, timeout_s: float):
        self._client = httpx.AsyncClient(
            timeout=timeout_s,
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
            trust_env=True,  # honours HTTPS_PROXY and SSL_CERT_FILE when set
            follow_redirects=False,  # a redirect could leave the allowlist
        )

    async def get_json(self, url: str, params: dict[str, Any] | None = None) -> Any:
        check_rest(url, params)
        resp = await self._client.get(url, params=params)
        if resp.status_code != 200:
            raise HttpError(url, resp.status_code, resp.text)
        return json.loads(resp.text)

    async def get_bytes(self, url: str) -> bytes | None:
        """Download a public file. Returns None on 404 (file not published)."""
        check_rest(url, None)
        resp = await self._client.get(url)
        if resp.status_code == 404:
            return None
        if resp.status_code != 200:
            raise HttpError(url, resp.status_code, resp.text)
        return resp.content

    async def aclose(self) -> None:
        await self._client.aclose()
