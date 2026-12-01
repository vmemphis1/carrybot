"""USDⓈ-M margin maths: tiered maintenance margin, margin ratio, liquidation price.

Follows Binance's published cross-margin, one-way-mode formulas:
  maintenance margin  MM = notional * MMR_tier - maintenance_amount_tier
  margin ratio           = MM / margin balance         (>= 100 % -> liquidation)
  liquidation price   LP = (WB - TMM + UPNL + cum - side*Q*EP) / (Q*MMR - side*Q)
with TMM = UPNL = 0 because this account holds only the one perp position.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from carrybot.config import PCT, MaintenanceTier, MarginCfg

LIQ_SOLVER_ITERATIONS = 32  # tier-consistency iterations (converges in a few)
DELEVERAGE_SEARCH_STEPS = 60  # bisection steps when sizing a forced deleverage
TRANSFER_PRECISION_USDT = 0.01  # top-ups: rounded up to the cent plus one cent of headroom (no boundary re-trigger)


@dataclass(frozen=True)
class Tier:
    floor: float
    mmr: float  # decimal
    cum: float  # maintenance amount (USDT)


def build_tiers(cfg_tiers: list[MaintenanceTier]) -> list[Tier]:
    """Derive maintenance amounts so MM is continuous across tier boundaries."""
    tiers: list[Tier] = []
    cum = 0.0
    prev_mmr = None
    for t in cfg_tiers:
        mmr = t.mmr_pct / PCT
        if prev_mmr is not None:
            cum += t.floor_usdt * (mmr - prev_mmr)
        tiers.append(Tier(floor=t.floor_usdt, mmr=mmr, cum=cum))
        prev_mmr = mmr
    return tiers


def tier_for(notional: float, tiers: list[Tier]) -> Tier:
    chosen = tiers[0]
    for t in tiers:
        if notional >= t.floor:
            chosen = t
    return chosen


def maintenance_margin(notional: float, tiers: list[Tier]) -> float:
    if notional <= 0:
        return 0.0
    t = tier_for(notional, tiers)
    return notional * t.mmr - t.cum


@dataclass(frozen=True)
class MarginState:
    wallet: float
    upnl: float
    collateral_usdt: float  # spot BTC counted as collateral (0 unless configured)
    margin_balance: float
    notional: float
    maintenance: float
    margin_ratio: float  # decimal; inf when margin balance <= 0
    liquidation_price: float | None
    liq_distance_pct: float | None  # how far mark must move adversely to liquidate, percent


def collateral_btc(spot_btc: float, cfg: MarginCfg) -> float:
    return spot_btc * cfg.spot_collateral_value_pct / PCT if cfg.spot_as_collateral else 0.0


def liquidation_price(wallet: float, qty: float, entry: float, tiers: list[Tier], coll_btc: float = 0.0) -> float | None:
    """Mark price at which margin balance equals maintenance margin.

    qty is signed (negative = short). coll_btc is BTC collateral valued at the
    mark (spot ~ mark assumption). Returns None if the position cannot be
    liquidated by price (e.g. fully collateralised) or there is no position.
    """
    if qty == 0:
        return None
    q = abs(qty)
    side = 1.0 if qty > 0 else -1.0
    tier = tier_for(q * entry, tiers)
    price = None
    for _ in range(LIQ_SOLVER_ITERATIONS):
        if side < 0:
            denom = q * (1.0 + tier.mmr) - coll_btc
            if denom <= 0:
                return None
            price = (wallet + q * entry + tier.cum) / denom
        else:
            denom = q * (1.0 - tier.mmr) + coll_btc
            price = (q * entry - wallet - tier.cum) / denom
            if price <= 0:
                return None
        new_tier = tier_for(q * price, tiers)
        if new_tier == tier:
            return price
        tier = new_tier
    return price


def margin_state(wallet: float, qty: float, entry: float, mark: float, spot_btc: float, cfg: MarginCfg, tiers: list[Tier]) -> MarginState:
    upnl = qty * (mark - entry) if qty else 0.0
    coll_btc = collateral_btc(spot_btc, cfg)
    coll = coll_btc * mark
    mb = wallet + upnl + coll
    notional = abs(qty) * mark
    mm = maintenance_margin(notional, tiers)
    ratio = (mm / mb) if mb > 0 else (math.inf if mm > 0 else 0.0)
    lp = liquidation_price(wallet, qty, entry, tiers, coll_btc)
    dist = None
    if lp is not None and mark > 0:
        dist = (lp / mark - 1.0) * PCT if qty < 0 else (1.0 - lp / mark) * PCT
    return MarginState(wallet, upnl, coll, mb, notional, mm, ratio, lp, dist)


def required_topup(state: MarginState, qty: float, entry: float, mark: float, spot_btc: float, cfg: MarginCfg, tiers: list[Tier]) -> float:
    """USDT to add to the futures wallet so that BOTH the target margin ratio and
    the target liquidation distance (above the trigger: hysteresis) hold again."""
    if qty == 0:
        return 0.0
    target = cfg.topup_target_margin_ratio_pct / PCT
    need_ratio = state.maintenance / target - state.margin_balance
    q = abs(qty)
    coll_btc = collateral_btc(spot_btc, cfg)
    if qty < 0:
        lp_target = mark * (1.0 + cfg.topup_target_liquidation_distance_pct / PCT)
        tier = tier_for(q * lp_target, tiers)
        wallet_needed = lp_target * (q * (1.0 + tier.mmr) - coll_btc) - q * entry - tier.cum
    else:
        lp_target = mark * (1.0 - cfg.topup_target_liquidation_distance_pct / PCT)
        tier = tier_for(q * lp_target, tiers)
        wallet_needed = q * entry - tier.cum - lp_target * (q * (1.0 - tier.mmr) + coll_btc)
    need_distance = wallet_needed - state.wallet
    need = max(0.0, need_ratio, need_distance)
    if need <= 0:
        return 0.0
    return (math.ceil(need / TRANSFER_PRECISION_USDT) + 1) * TRANSFER_PRECISION_USDT


def needs_topup(state: MarginState, cfg: MarginCfg) -> bool:
    if state.notional == 0:
        return False
    if state.margin_ratio >= cfg.topup_margin_ratio_pct / PCT:
        return True
    return state.liq_distance_pct is not None and state.liq_distance_pct < cfg.min_liquidation_distance_pct


def deleverage_qty(
    wallet: float,
    qty: float,
    entry: float,
    mark: float,
    spot_price: float,
    spot_btc: float,
    available_usdt: float,
    cost_rate: float,
    cfg: MarginCfg,
    tiers: list[Tier],
    step: float,
    min_qty: float = 0.0,
) -> float:
    """Reduction d of BOTH legs (sell d spot, buy back d perp, move the spot
    proceeds + available reserve into futures) needed when a top-up could not be
    funded. Zero unless the top-up trigger still holds; otherwise the smallest d
    that restores the SAME targets as a top-up (margin ratio at or below
    `topup_target_margin_ratio_pct` and liquidation distance back to
    `topup_target_liquidation_distance_pct`). Restoring only to the trigger level
    would re-trigger on the next small move and drip-feed tiny deleverages.
    Rounded up to the quantity step and to `min_qty` (the exchange's minimum
    order). cost_rate approximates fees+slippage per unit notional."""
    if qty >= 0:
        return 0.0
    q = abs(qty)
    if not needs_topup(margin_state(wallet + available_usdt, qty, entry, mark, spot_btc, cfg, tiers), cfg):
        return 0.0

    def ok(d: float) -> bool:
        new_q = q - d
        if new_q <= 0:
            return True
        realised = d * (entry - mark)  # short closed at mark
        new_wallet = wallet + realised + available_usdt + d * spot_price - d * (spot_price + mark) * cost_rate
        st = margin_state(new_wallet, -new_q, entry, mark, max(spot_btc - d, 0.0), cfg, tiers)
        if st.margin_ratio > cfg.topup_target_margin_ratio_pct / PCT:
            return False
        return st.liq_distance_pct is None or st.liq_distance_pct >= cfg.topup_target_liquidation_distance_pct

    lo, hi = 0.0, q
    for _ in range(DELEVERAGE_SEARCH_STEPS):
        mid = 0.5 * (lo + hi)
        if ok(mid):
            hi = mid
        else:
            lo = mid
    steps = max(math.ceil(hi / step - 1e-9), math.ceil(min_qty / step - 1e-9))
    return min(q, round(steps * step, 12))
