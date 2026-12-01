"""`carrybot doctor`: check every public endpoint and stream the bot uses."""

from __future__ import annotations

import asyncio
import ssl
from typing import Any

from rich.console import Console
from rich.table import Table

from carrybot.adapters.registry import make_adapter
from carrybot.config import PCT, Config
from carrybot.fx.providers import combine_quotes, make_providers
from carrybot.models import Market
from carrybot.net.http import HttpError, PublicHttpClient
from carrybot.net.ws import recv_with_idle_timeout, websockets_connector
from carrybot.timeutil import local_ms

HINTS = {
    451: "Binance refuses this location (HTTP 451). Run from a permitted location; see README 'Regulatory access'.",
    403: "Forbidden: blocked by the venue or a proxy/firewall.",
    429: "Rate limited: wait a minute.",
}


TLS_HINT = ("certificate not trusted: something between you and Binance (VPN, proxy, antivirus web shield, work device "
            "management) may be inspecting encrypted traffic. See README 'Troubleshooting: certificate errors'.")


def _hint(exc: BaseException) -> str:
    if isinstance(exc, HttpError):
        return HINTS.get(exc.status, f"HTTP {exc.status}")
    if isinstance(exc, ssl.SSLCertVerificationError) or "CERTIFICATE_VERIFY_FAILED" in str(exc):
        return f"{type(exc).__name__}: {TLS_HINT}"
    return type(exc).__name__ + ": " + str(exc)[:120]


async def _check(name: str, coro: Any, describe) -> tuple[str, str, str]:
    try:
        res = await coro
        return name, "PASS", describe(res)
    except Exception as exc:
        return name, "FAIL", _hint(exc)


async def _ws(name: str, url: str, parse, cfg: Config) -> tuple[str, str, str]:
    try:
        async with websockets_connector(url, cfg.feeds.ws_open_timeout_s) as ws:
            for _ in range(20):
                raw = await recv_with_idle_timeout(ws, cfg.feeds.ws_idle_timeout_s)
                msg = parse(raw)
                if msg is not None:
                    return name, "PASS", f"first message parsed ({type(msg).__name__})"
        return name, "FAIL", "connected but no parsable message"
    except Exception as exc:
        return name, "FAIL", _hint(exc)


async def _clock(a: Any, market: Market) -> str:
    t0 = local_ms()
    server = await a.fetch_server_time(market)
    t1 = local_ms()
    return f"offset {server - (t0 + t1) / 2:+.0f} ms, round trip {t1 - t0} ms"


async def run_doctor(cfg: Config) -> int:
    http = PublicHttpClient(cfg.feeds.rest_timeout_s)
    a = make_adapter(cfg, http)
    t0 = local_ms()
    checks = [
        _check("spot server time / clock offset", _clock(a, Market.SPOT), str),
        _check("perp server time / clock offset", _clock(a, Market.PERP), str),
        _check("spot depth snapshot", a.fetch_depth_snapshot(Market.SPOT, 5), lambda s: f"lastUpdateId {s.last_update_id}, best bid {s.bids[0][0]}"),
        _check("perp depth snapshot", a.fetch_depth_snapshot(Market.PERP, 5), lambda s: f"lastUpdateId {s.last_update_id}, best bid {s.bids[0][0]}"),
        _check("mark price + predicted funding", a.fetch_mark_price(t0), lambda m: f"mark {m.mark_price:.2f}, predicted {m.predicted_funding_rate * PCT:+.4f}%"),
        _check("settled funding history", a.fetch_funding_history(None, None, 3), lambda r: f"{len(r)} rows, last {r[-1].rate * PCT:+.4f}%" if r else "empty"),
        _check("instrument rules (exchangeInfo)", a.fetch_instrument_rules(), lambda r: f"spot step {r.spot_qty_step}, perp step {r.perp_qty_step}, interval {r.funding_interval_ms // 3_600_000}h"),
    ]
    ws_checks = [
        _ws("spot depth stream", a.depth_stream_url(Market.SPOT), lambda raw: a.parse_depth_event(Market.SPOT, raw, 0), cfg),
        _ws("perp depth stream", a.depth_stream_url(Market.PERP), lambda raw: a.parse_depth_event(Market.PERP, raw, 0), cfg),
        _ws("mark price stream", a.mark_stream_url(), lambda raw: a.parse_mark_event(raw, 0), cfg),
    ]
    providers = make_providers(cfg.fx.providers)
    fx_checks = [_check(f"FX {p.name}", p.fetch(http, t0), lambda q: f"bid {q.bid:.4f} / ask {q.ask:.4f} AUD per USDT") for p in providers]
    results = await asyncio.gather(*checks, *ws_checks, *fx_checks)
    quotes = await asyncio.gather(*(p.fetch(http, t0) for p in providers), return_exceptions=True)
    combined, _ = combine_quotes([q for q in quotes if not isinstance(q, BaseException)], cfg.fx.max_divergence_pct, cfg.fx.min_providers, t0)
    await http.aclose()
    table = Table(title="carrybot doctor (public endpoints only)")
    table.add_column("check")
    table.add_column("result")
    table.add_column("detail")
    for name, status, detail in results:
        table.add_row(name, status, detail)
    table.add_row("FX median", "PASS" if combined else "FAIL", f"{combined.mid:.4f} AUD/USDT from {', '.join(combined.providers)}" if combined else "not enough providers")
    Console().print(table)
    failed = [r for r in results if r[1] != "PASS"]
    if failed:
        streams_only = all("stream" in r[0] for r in failed)
        print(f"{len(failed)} check(s) failed. `carrybot run` needs every Binance check to pass; feeds.mode: rest_poll can stand in for WebSockets.")
        if streams_only:
            print("Only the WebSocket streams failed: `carrybot monitor`, `backtest` and `study` use REST only and are unaffected.")
    return 1 if failed or not combined else 0
