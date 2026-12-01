"""Adapter registry. Add new venues here (see README: "Adding an exchange adapter")."""

from __future__ import annotations

from carrybot.adapters.base import ExchangeAdapter
from carrybot.adapters.binance import BinanceAdapter
from carrybot.config import Config
from carrybot.net.http import PublicHttpClient


def make_adapter(cfg: Config, http: PublicHttpClient | None) -> ExchangeAdapter:
    name = cfg.exchange.adapter
    if name == "binance":
        return BinanceAdapter(cfg.exchange.binance, cfg.exchange.fallback_instrument, http)
    raise ValueError(f"unknown adapter {name!r}; implemented: binance")
