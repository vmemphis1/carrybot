"""Simulated two-account portfolio (spot wallet + USDⓈ-M futures wallet).

P&L identity (USDT), maintained exactly:
  equity - initial_usdt = funding - costs + price_pnl
where costs = fees + execution shortfall vs DECISION mids (spread/impact +
latency, which includes leg risk) + transfer and liquidation fees, and
price_pnl is the mark-to-market of the legs from their decision prices.
price_pnl is split into delta P&L (unhedged BTC exposure x spot moves, accrued
incrementally) and basis P&L (everything else: perp-vs-spot spread moves).
The perp leg is marked at the exchange mark price, like the exchange does.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, fields
from typing import Any

from carrybot.config import PCT
from carrybot.models import LegFill, Market, Side
from carrybot.timeutil import DAYS_PER_YEAR

QTY_EPS = 1e-12


@dataclass
class Valuation:
    spot_mid: float
    mark: float
    spot_value_usdt: float
    futures_equity_usdt: float
    equity_usdt: float
    upnl_usdt: float
    notional_usdt: float
    net_delta_btc: float
    net_delta_usdt: float
    net_delta_pct: float  # of notional
    total_pnl_usdt: float
    funding_usdt: float
    costs_usdt: float
    price_pnl_usdt: float
    delta_pnl_usdt: float
    basis_pnl_usdt: float


@dataclass
class Portfolio:
    initial_usdt: float
    spot_usdt: float
    spot_btc: float = 0.0
    fut_wallet: float = 0.0
    perp_qty: float = 0.0  # signed; negative = short
    perp_entry: float = 0.0
    cum_funding: float = 0.0
    cum_fees_spot: float = 0.0
    cum_fees_perp: float = 0.0
    cum_spread_impact: float = 0.0
    cum_latency: float = 0.0
    cum_leg_risk: float = 0.0  # informational subset of cum_latency
    cum_transfer_fees: float = 0.0
    cum_liquidation_fees: float = 0.0
    cum_delta_pnl: float = 0.0
    last_spot_mid: float | None = None
    fills: int = 0
    funding_events: int = 0

    # ---- persistence ------------------------------------------------------------
    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Portfolio":
        names = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in d.items() if k in names})

    # ---- state --------------------------------------------------------------------
    @property
    def net_delta_btc(self) -> float:
        return self.spot_btc + self.perp_qty

    @property
    def in_position(self) -> bool:
        return abs(self.perp_qty) > QTY_EPS or self.spot_btc > QTY_EPS

    def is_open(self, spot_dust_btc: float) -> bool:
        """Exposure beyond unsellable dust (spot BTC below the exchange lot size)."""
        return abs(self.perp_qty) > QTY_EPS or self.spot_btc >= spot_dust_btc

    @property
    def costs_usdt(self) -> float:
        return (
            self.cum_fees_spot
            + self.cum_fees_perp
            + self.cum_spread_impact
            + self.cum_latency
            + self.cum_transfer_fees
            + self.cum_liquidation_fees
        )

    # ---- delta P&L accrual ---------------------------------------------------------
    def mark_delta(self, spot_mid: float) -> None:
        """Accrue unhedged-delta P&L since the last mark (call before quantities change)."""
        if self.last_spot_mid is not None:
            self.cum_delta_pnl += self.net_delta_btc * (spot_mid - self.last_spot_mid)
        self.last_spot_mid = spot_mid

    # ---- events ---------------------------------------------------------------------
    def apply_fill(self, f: LegFill) -> None:
        if f.market is Market.SPOT:
            self._apply_spot(f)
            self.cum_fees_spot += f.fee_usdt
        else:
            self._apply_perp(f)
            self.cum_fees_perp += f.fee_usdt
        self.cum_spread_impact += f.spread_impact_usdt
        self.cum_latency += f.latency_usdt
        self.fills += 1

    def _apply_spot(self, f: LegFill) -> None:
        if f.side is Side.BUY:
            self.spot_usdt -= f.qty * f.vwap
            self.spot_btc += f.qty
        else:
            if f.qty > self.spot_btc + QTY_EPS:
                raise ValueError(f"cannot sell {f.qty} BTC, only {self.spot_btc} held")
            self.spot_btc -= f.qty
            self.spot_usdt += f.qty * f.vwap
        if f.fee_asset == "BTC":
            self.spot_btc -= f.fee_amount
        else:
            self.spot_usdt -= f.fee_amount
        if abs(self.spot_btc) < QTY_EPS:
            self.spot_btc = 0.0

    def _apply_perp(self, f: LegFill) -> None:
        signed = f.qty * f.side.sign
        q = self.perp_qty
        if q == 0 or math.copysign(1, q) == math.copysign(1, signed):
            new_q = q + signed
            self.perp_entry = (self.perp_entry * abs(q) + f.vwap * f.qty) / abs(new_q)
            self.perp_qty = new_q
        else:
            close = min(abs(signed), abs(q))
            direction = 1.0 if q > 0 else -1.0
            self.fut_wallet += close * (f.vwap - self.perp_entry) * direction
            new_q = q + signed
            if abs(new_q) < QTY_EPS:
                self.perp_qty, self.perp_entry = 0.0, 0.0
            elif math.copysign(1, new_q) != math.copysign(1, q):
                self.perp_qty, self.perp_entry = new_q, f.vwap  # flipped: remainder opened at the fill
            else:
                self.perp_qty = new_q
        self.fut_wallet -= f.fee_usdt

    def add_leg_risk(self, usdt: float) -> None:
        self.cum_leg_risk += usdt

    def apply_funding(self, amount_usdt: float) -> None:
        self.fut_wallet += amount_usdt
        self.cum_funding += amount_usdt
        self.funding_events += 1

    def deposit_usdt(self, amount: float) -> None:
        """New capital arrives in the spot wallet (counts as contributed capital)."""
        self.spot_usdt += amount
        self.initial_usdt += amount

    def withdraw_usdt(self, amount: float) -> float:
        """Capital leaves the exchange (reduces contributed capital, so P&L is unchanged)."""
        amount = max(0.0, min(amount, self.spot_usdt))
        self.spot_usdt -= amount
        self.initial_usdt -= amount
        return amount

    def transfer_spot_to_futures(self, amount: float, fee: float) -> float:
        amount = min(amount, max(self.spot_usdt, 0.0))
        if amount <= fee:
            return 0.0
        self.spot_usdt -= amount
        self.fut_wallet += amount - fee
        self.cum_transfer_fees += fee
        return amount - fee

    def transfer_futures_to_spot(self, amount: float, fee: float) -> float:
        amount = min(amount, max(self.fut_wallet, 0.0))
        if amount <= fee:
            return 0.0
        self.fut_wallet -= amount
        self.spot_usdt += amount - fee
        self.cum_transfer_fees += fee
        return amount - fee

    def apply_liquidation_fill(self, f: LegFill) -> float:
        """Exchange liquidation of the perp: closes at the fill (mark) price and
        charges the clearance fee (booked as a liquidation fee, not a trading
        fee). A negative wallet is floored at zero (insurance fund covers it).
        Returns the shortfall absorbed by the insurance fund."""
        self._apply_perp(f)
        self.cum_liquidation_fees += f.fee_usdt
        self.fills += 1
        absorbed = 0.0
        if self.fut_wallet < 0:
            absorbed = -self.fut_wallet
            self.fut_wallet = 0.0
        return absorbed

    # ---- valuation ---------------------------------------------------------------------
    def value(self, spot_mid: float, mark: float) -> Valuation:
        upnl = self.perp_qty * (mark - self.perp_entry) if self.perp_qty else 0.0
        spot_value = self.spot_usdt + self.spot_btc * spot_mid
        fut_equity = self.fut_wallet + upnl
        equity = spot_value + fut_equity
        notional = abs(self.perp_qty) * mark
        nd_btc = self.net_delta_btc
        total = equity - self.initial_usdt
        costs = self.costs_usdt
        price_pnl = total - self.cum_funding + costs
        delta_pnl = self.cum_delta_pnl
        if self.last_spot_mid is not None:
            delta_pnl += nd_btc * (spot_mid - self.last_spot_mid)
        return Valuation(
            spot_mid=spot_mid,
            mark=mark,
            spot_value_usdt=spot_value,
            futures_equity_usdt=fut_equity,
            equity_usdt=equity,
            upnl_usdt=upnl,
            notional_usdt=notional,
            net_delta_btc=nd_btc,
            net_delta_usdt=nd_btc * spot_mid,
            net_delta_pct=(nd_btc * spot_mid / notional * PCT) if notional else 0.0,
            total_pnl_usdt=total,
            funding_usdt=self.cum_funding,
            costs_usdt=costs,
            price_pnl_usdt=price_pnl,
            delta_pnl_usdt=delta_pnl,
            basis_pnl_usdt=price_pnl - delta_pnl,
        )


@dataclass(frozen=True)
class AudView:
    """AUD reporting for the whole programme (start capital was AUD)."""

    fx_mid: float
    equity_aud_mtm: float
    strategy_pnl_aud: float  # (equity - initial USDT) at today's rate
    fx_translation_aud: float  # initial USDT x (rate now - rate at start)
    onramp_cost_aud: float
    est_exit_costs_aud: float  # exit trades + off-ramp conversion, if unwound now
    net_pnl_aud_mtm: float  # equity at mid less starting AUD
    net_pnl_aud_if_unwound: float
    risk_free_aud: float  # cash benchmark accrual over the elapsed time
    excess_vs_cash_aud: float


def aud_view(
    *,
    equity_usdt: float,
    initial_usdt: float,
    start_capital_aud: float,
    start_fx_mid: float,
    fx_mid: float,
    unwound_aud: float,
    risk_free_aud: float,
) -> AudView:
    onramp_cost = start_capital_aud - initial_usdt * start_fx_mid
    equity_aud = equity_usdt * fx_mid
    net_mtm = equity_aud - start_capital_aud
    net_unwound = unwound_aud - start_capital_aud
    return AudView(
        fx_mid=fx_mid,
        equity_aud_mtm=equity_aud,
        strategy_pnl_aud=(equity_usdt - initial_usdt) * fx_mid,
        fx_translation_aud=initial_usdt * (fx_mid - start_fx_mid),
        onramp_cost_aud=onramp_cost,
        est_exit_costs_aud=equity_aud - unwound_aud,
        net_pnl_aud_mtm=net_mtm,
        net_pnl_aud_if_unwound=net_unwound,
        risk_free_aud=risk_free_aud,
        excess_vs_cash_aud=net_unwound - risk_free_aud,
    )


def risk_free_accrual(capital: float, annual_rate_pct: float, days: float) -> float:
    """Cash benchmark: daily-compounded interest on the starting AUD capital."""
    if days <= 0:
        return 0.0
    daily = annual_rate_pct / PCT / DAYS_PER_YEAR
    return capital * ((1.0 + daily) ** days - 1.0)
