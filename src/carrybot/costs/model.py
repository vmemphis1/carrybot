"""Cost model: sizing helpers and pre-trade cost estimates from (live or synthetic) books."""

from __future__ import annotations

import math
from dataclasses import dataclass, field

from carrybot.config import BPS, PCT, ExecutionCfg, FeesCfg, PositionCfg, StrategyCfg
from carrybot.costs.fees import compute_fee, fee_rate
from carrybot.costs.slippage import slippage_cost, walk_book
from carrybot.models import BookSnapshot, InstrumentRules, Market, Side

ROUND_DECIMALS = 12
STEP_EPS = 1e-9


def round_down(qty: float, step: float) -> float:
    return round(math.floor(qty / step + STEP_EPS) * step, ROUND_DECIMALS)


def round_up(qty: float, step: float) -> float:
    return round(math.ceil(qty / step - STEP_EPS) * step, ROUND_DECIMALS)


def spot_net_received(gross_qty: float, fees: FeesCfg) -> float:
    """BTC actually credited for a spot BUY of gross_qty (fee may be taken in BTC)."""
    if fees.spot_buy_fee_in_base_asset:
        return gross_qty * (1.0 - fees.spot_fee_rate)
    return gross_qty


def spot_buy_qty_for(net_btc: float, fees: FeesCfg, step: float) -> float:
    """Gross spot BUY quantity so the BTC received is at least net_btc (hedge stays matched)."""
    gross = net_btc / (1.0 - fees.spot_fee_rate) if fees.spot_buy_fee_in_base_asset else net_btc
    return round_up(gross, step)


def target_perp_qty(
    capital_usdt: float, price: float, position: PositionCfg, fees: FeesCfg, rules: InstrumentRules
) -> float:
    """Largest perp short (rounded down to the step) the capital can carry.

    Capital split: reserve stays in the spot wallet; of the rest, the spot leg
    needs N*(1+spot fee) and the futures account N/leverage + perp fee.
    """
    deployable = capital_usdt * (1.0 - position.cash_reserve_pct / PCT)
    notional = deployable / (1.0 + 1.0 / position.leverage + fees.spot_fee_rate + fees.perp_fee_rate)
    if position.max_notional_usdt is not None:
        notional = min(notional, position.max_notional_usdt)
    qty = round_down(notional / price, rules.perp_qty_step)
    if qty * price < max(rules.perp_min_notional, rules.spot_min_notional):
        return 0.0
    return qty


@dataclass(frozen=True)
class LegEstimate:
    market: Market
    side: Side
    qty: float
    mid: float
    vwap: float
    fee_usdt: float
    slippage_usdt: float
    thin_book: bool
    levels_used: int

    @property
    def total_usdt(self) -> float:
        return self.fee_usdt + self.slippage_usdt


@dataclass(frozen=True)
class TradeEstimate:
    legs: tuple[LegEstimate, ...]
    leg_risk_reserve_usdt: float
    multiplier: float = 1.0

    @property
    def fees_usdt(self) -> float:
        return sum(lg.fee_usdt for lg in self.legs) * self.multiplier

    @property
    def slippage_usdt(self) -> float:
        return sum(lg.slippage_usdt for lg in self.legs) * self.multiplier

    @property
    def total_usdt(self) -> float:
        return self.fees_usdt + self.slippage_usdt + self.leg_risk_reserve_usdt


@dataclass(frozen=True)
class RoundTripEstimate:
    entry: TradeEstimate
    exit: TradeEstimate
    notional_usdt: float
    spot_buy_qty: float
    perp_qty: float
    details: dict = field(default_factory=dict)

    @property
    def total_usdt(self) -> float:
        return self.entry.total_usdt + self.exit.total_usdt

    @property
    def total_bps(self) -> float:
        return self.total_usdt / self.notional_usdt * BPS if self.notional_usdt else math.inf


class CostModel:
    def __init__(self, fees: FeesCfg, execution: ExecutionCfg, strategy: StrategyCfg):
        self.fees = fees
        self.execution = execution
        self.strategy = strategy

    def estimate_leg(self, snap: BookSnapshot, side: Side, qty: float) -> LegEstimate:
        mid = snap.mid
        if mid is None:
            raise ValueError(f"{snap.market.value} book has no two-sided quote")
        if snap.market is Market.PERP and self.execution.perp_order_type == "maker_hedge":
            # resting order at the touch: maker fee, no spread paid (timeouts show up as realised cost)
            fee = compute_fee(self.fees, snap.market, side, qty, mid, "maker")
            return LegEstimate(market=snap.market, side=side, qty=qty, mid=mid, vwap=mid, fee_usdt=fee.usdt,
                               slippage_usdt=0.0, thin_book=False, levels_used=0)
        walk = walk_book(snap, side, qty, self.execution.thin_book_penalty_bps)
        fee = compute_fee(self.fees, snap.market, side, qty, walk.vwap)
        return LegEstimate(
            market=snap.market,
            side=side,
            qty=qty,
            mid=mid,
            vwap=walk.vwap,
            fee_usdt=fee.usdt,
            slippage_usdt=slippage_cost(side, walk.vwap, mid, qty),
            thin_book=walk.thin,
            levels_used=walk.levels_used,
        )

    def _leg_reserve(self, notional: float) -> float:
        return self.strategy.leg_risk_reserve_bps / BPS * notional

    def entry_estimate(self, spot: BookSnapshot, perp: BookSnapshot, perp_qty: float, rules: InstrumentRules) -> tuple[TradeEstimate, float]:
        spot_qty = spot_buy_qty_for(perp_qty, self.fees, rules.spot_qty_step)
        legs = (self.estimate_leg(spot, Side.BUY, spot_qty), self.estimate_leg(perp, Side.SELL, perp_qty))
        notional = perp_qty * perp.mid
        return TradeEstimate(legs=legs, leg_risk_reserve_usdt=self._leg_reserve(notional)), spot_qty

    def exit_estimate(self, spot: BookSnapshot, perp: BookSnapshot, spot_qty: float, perp_qty: float) -> TradeEstimate:
        """Cost of closing spot_qty (sell) and perp_qty (buy back) on the current books."""
        legs = []
        if spot_qty > 0:
            legs.append(self.estimate_leg(spot, Side.SELL, spot_qty))
        if perp_qty > 0:
            legs.append(self.estimate_leg(perp, Side.BUY, perp_qty))
        notional = perp_qty * perp.mid
        return TradeEstimate(
            legs=tuple(legs),
            leg_risk_reserve_usdt=self._leg_reserve(notional),
            multiplier=self.strategy.exit_cost_multiplier,
        )

    def round_trip(self, spot: BookSnapshot, perp: BookSnapshot, perp_qty: float, rules: InstrumentRules) -> RoundTripEstimate:
        entry, spot_qty = self.entry_estimate(spot, perp, perp_qty, rules)
        held_btc = spot_net_received(spot_qty, self.fees)
        exit_ = self.exit_estimate(spot, perp, round_down(held_btc, rules.spot_qty_step), perp_qty)
        return RoundTripEstimate(
            entry=entry,
            exit=exit_,
            notional_usdt=perp_qty * perp.mid,
            spot_buy_qty=spot_qty,
            perp_qty=perp_qty,
            details={"spot_fee_rate": fee_rate(self.fees, Market.SPOT), "perp_fee_rate": fee_rate(self.fees, Market.PERP)},
        )
