"""Hedge rebalancing: only when |net delta| exceeds the threshold (costs are charged)."""

from __future__ import annotations

from carrybot.config import PCT, FeesCfg, RebalanceCfg
from carrybot.costs.model import round_down, spot_buy_qty_for
from carrybot.models import InstrumentRules, Market, OrderIntent, Side


def rebalance_intent(
    net_delta_btc: float,
    notional_usdt: float,
    spot_mid: float,
    cfg: RebalanceCfg,
    fees: FeesCfg,
    rules: InstrumentRules,
    spot_btc_held: float,
) -> tuple[OrderIntent | None, str]:
    """Order that brings |net delta| back to target_pct, or (None, reason)."""
    if notional_usdt <= 0:
        return None, "no position"
    drift_pct = abs(net_delta_btc * spot_mid) / notional_usdt * PCT
    if drift_pct <= cfg.threshold_pct:
        return None, f"delta {drift_pct:.2f}% within {cfg.threshold_pct}%"
    sign = 1.0 if net_delta_btc > 0 else -1.0
    target_btc = sign * cfg.target_pct / PCT * notional_usdt / spot_mid
    excess = net_delta_btc - target_btc  # BTC to remove (positive = too long)
    if cfg.leg == "perp":
        qty = round_down(abs(excess), rules.perp_qty_step)
        side = Side.SELL if excess > 0 else Side.BUY
        market, min_notional = Market.PERP, rules.perp_min_notional
    else:
        market, min_notional = Market.SPOT, rules.spot_min_notional
        if excess > 0:
            side, qty = Side.SELL, min(round_down(excess, rules.spot_qty_step), round_down(spot_btc_held, rules.spot_qty_step))
        else:
            side, qty = Side.BUY, spot_buy_qty_for(-excess, fees, rules.spot_qty_step)
    if qty <= 0 or qty * spot_mid < min_notional:
        return None, f"rebalance of {abs(excess):.6f} BTC is below the {market.value} minimum order"
    return OrderIntent(market, side, qty), f"delta {drift_pct:.2f}% > {cfg.threshold_pct}%"
