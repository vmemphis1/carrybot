"""Trading-fee calculation.

>>> VERIFY fee rates against the exchange's current fee schedule (config.yaml `fees`).
"""

from __future__ import annotations

from dataclasses import dataclass

from carrybot.config import PCT, FeesCfg
from carrybot.models import Market, Side


@dataclass(frozen=True)
class FeeResult:
    asset: str  # "BTC" or "USDT"
    amount: float  # in `asset` units
    usdt: float  # value in USDT at the fill price


def fee_rate(cfg: FeesCfg, market: Market, liquidity: str | None = None) -> float:
    """Fee rate for a market; `liquidity` ("maker"/"taker") overrides fees.fill_liquidity for one leg."""
    if liquidity is None:
        return cfg.spot_fee_rate if market is Market.SPOT else cfg.perp_fee_rate
    if market is Market.SPOT:
        pct = cfg.spot_maker_fee_pct if liquidity == "maker" else cfg.spot_taker_fee_pct
    else:
        pct = cfg.perp_maker_fee_pct if liquidity == "maker" else cfg.perp_taker_fee_pct
    return pct / PCT


def compute_fee(cfg: FeesCfg, market: Market, side: Side, qty: float, price: float, liquidity: str | None = None) -> FeeResult:
    """Fee for a fill of `qty` BTC at `price`.

    Spot BUY with spot_buy_fee_in_base_asset: Binance deducts the commission
    from the BTC received (qty * rate BTC). Spot SELL: commission in USDT.
    Perp: commission in USDT on notional (qty * price).
    """
    rate = fee_rate(cfg, market, liquidity)
    if market is Market.SPOT and side is Side.BUY and cfg.spot_buy_fee_in_base_asset:
        btc = qty * rate
        return FeeResult(asset="BTC", amount=btc, usdt=btc * price)
    usdt = qty * price * rate
    return FeeResult(asset="USDT", amount=usdt, usdt=usdt)
