"""Funding accrual: ONLY settled rates are ever booked."""

from __future__ import annotations

from carrybot.models import FundingRecord


def funding_payment(perp_qty_at_funding: float, mark_price: float, settled_rate: float) -> float:
    """USDT cash flow to the account at a funding settlement.

    Positive rate: longs pay shorts. A short (negative qty) therefore receives
    |qty| * mark * rate. Uses the exchange's settlement mark price when known.
    """
    return -perp_qty_at_funding * mark_price * settled_rate


def match_settlement(records: list[FundingRecord], funding_time_ms: int, tolerance_ms: int) -> FundingRecord | None:
    """Find the settled record for a given funding timestamp (exchange stamps carry jitter)."""
    best = None
    for r in records:
        diff = abs(r.funding_time_ms - funding_time_ms)
        if diff <= tolerance_ms and (best is None or diff < abs(best.funding_time_ms - funding_time_ms)):
            best = r
    return best
