"""AUD <-> USDT programme on/off-ramp conversion with explicit costs."""

from __future__ import annotations

from dataclasses import dataclass

from carrybot.config import FxCfg
from carrybot.models import FxQuote


@dataclass(frozen=True)
class Conversion:
    amount_in: float
    amount_out: float
    rate_used: float  # AUD per USDT actually paid/received (after spread)
    mid_rate: float
    cost_aud: float  # value lost vs converting at mid with no fees


def aud_to_usdt(aud: float, quote: FxQuote, cfg: FxCfg) -> Conversion:
    """Buy USDT with AUD at the ask (+extra spread), pay the trading fee, then the transfer fee."""
    if aud <= 0:
        raise ValueError("AUD amount must be positive")
    ask = quote.ask * (1.0 + cfg.extra_spread)
    usdt = aud / ask * (1.0 - cfg.conversion_fee) - cfg.onramp_transfer_fee_usdt
    if usdt <= 0:
        raise ValueError("conversion costs exceed the amount converted")
    cost_aud = aud - usdt * quote.mid
    return Conversion(amount_in=aud, amount_out=usdt, rate_used=ask, mid_rate=quote.mid, cost_aud=cost_aud)


def usdt_to_aud(usdt: float, quote: FxQuote, cfg: FxCfg) -> Conversion:
    """Pay the transfer fee, sell USDT at the bid (-extra spread), pay the trading fee."""
    net_usdt = usdt - cfg.offramp_transfer_fee_usdt
    if net_usdt <= 0:
        return Conversion(amount_in=usdt, amount_out=0.0, rate_used=quote.bid, mid_rate=quote.mid, cost_aud=usdt * quote.mid)
    bid = quote.bid * (1.0 - cfg.extra_spread)
    aud = net_usdt * bid * (1.0 - cfg.conversion_fee)
    cost_aud = usdt * quote.mid - aud
    return Conversion(amount_in=usdt, amount_out=aud, rate_used=bid, mid_rate=quote.mid, cost_aud=cost_aud)
