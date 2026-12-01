"""Idea 1: cash-and-carry on dated (quarterly) futures. Pure decision logic.

Buy spot, short a quarterly future of the same size, hold to delivery. At
delivery the future settles to the index, so the basis (future - spot) at entry
is the gross return, known in advance; there is no funding. The only questions
are whether that locked-in return, after every cost, beats holding AUD cash,
and which contract offers the most per year on the capital tied up.
"""

from __future__ import annotations

from dataclasses import dataclass

from carrybot.config import PCT, BasisCfg
from carrybot.timeutil import DAYS_PER_YEAR


@dataclass(frozen=True)
class BasisOption:
    contract: str
    expiry_ms: int
    days_to_expiry: float
    spot: float
    future: float
    qty: float
    gross_usdt: float  # qty x (future - spot): converges to zero by delivery
    cost_usdt: float  # entry legs + delivery fee + spot sale (+ AUD conversions)
    capital_usdt: float  # all programme capital this trade ties up

    @property
    def net_usdt(self) -> float:
        return self.gross_usdt - self.cost_usdt

    @property
    def basis_pct(self) -> float:
        return (self.future / self.spot - 1.0) * PCT

    @property
    def annual_yield_pct(self) -> float:
        """Net locked-in return per year on total capital."""
        if self.capital_usdt <= 0 or self.days_to_expiry <= 0:
            return float("-inf")
        return self.net_usdt / self.capital_usdt * DAYS_PER_YEAR / self.days_to_expiry * PCT


def choose(options: list[BasisOption], cash_rate_pct: float, cfg: BasisCfg) -> tuple[BasisOption | None, str]:
    eligible = [o for o in options if o.days_to_expiry >= cfg.min_days_to_expiry and o.qty > 0]
    if not eligible:
        return None, "no listed contract with enough days to delivery"
    best = max(eligible, key=lambda o: o.annual_yield_pct)
    hurdle = cash_rate_pct + cfg.entry_margin_over_cash_pct
    if best.annual_yield_pct > hurdle:
        return best, (f"{best.contract}: locked-in {best.annual_yield_pct:.2f}%/yr on capital after costs "
                      f"> cash {cash_rate_pct:.2f}% + margin {cfg.entry_margin_over_cash_pct:.2f}%")
    return None, (f"best {best.contract} locks in {best.annual_yield_pct:.2f}%/yr after costs "
                  f"<= cash {cash_rate_pct:.2f}% + margin {cfg.entry_margin_over_cash_pct:.2f}%")
