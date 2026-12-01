"""Aggregated market view + the stale-data guard."""

from __future__ import annotations

from dataclasses import dataclass, field

from carrybot.config import ClockCfg, FeedsCfg, FxCfg
from carrybot.models import FeedHealth, FxQuote, MarkPriceUpdate
from carrybot.timeutil import ServerClock


@dataclass
class FreshnessReport:
    ok: bool  # True when every MARKET feed is fresh and the clock is trustworthy
    fx_ok: bool
    ages_s: dict[str, float]
    reasons: list[str] = field(default_factory=list)

    @property
    def max_market_age_s(self) -> float:
        market = [v for k, v in self.ages_s.items() if not k.startswith("fx")]
        return max(market) if market else float("inf")


def check_freshness(
    market_feeds: list[FeedHealth],
    fx_feed: FeedHealth | None,
    clock: ServerClock,
    now_local_ms: int,
    feeds_cfg: FeedsCfg,
    fx_cfg: FxCfg,
    clock_cfg: ClockCfg,
) -> FreshnessReport:
    """STALE-DATA GUARD.

    Market feeds (both books + mark price) must each be younger than
    feeds.max_staleness_s and synced; otherwise no decision may be taken.
    FX has its own, looser limit because it only drives AUD reporting.
    """
    ages: dict[str, float] = {}
    reasons: list[str] = []
    ok = True
    for h in market_feeds:
        age = h.age_s(now_local_ms)
        ages[h.name] = age
        if not h.synced:
            ok = False
            reasons.append(f"{h.name} not synced")
        elif age > feeds_cfg.max_staleness_s:
            ok = False
            reasons.append(f"{h.name} stale ({age:.1f}s > {feeds_cfg.max_staleness_s}s)")
    fx_ok = True
    if fx_feed is not None:
        fx_age = fx_feed.age_s(now_local_ms)
        ages[fx_feed.name] = fx_age
        if not fx_feed.synced or fx_age > fx_cfg.max_staleness_s:
            fx_ok = False
            reasons.append(f"{fx_feed.name} stale ({fx_age:.1f}s > {fx_cfg.max_staleness_s}s)")
    if not clock.synced:
        ok = False
        reasons.append("exchange clock not yet measured")
    elif abs(clock.offset_ms) > clock_cfg.max_clock_drift_block_ms:
        ok = False
        reasons.append(f"clock drift {clock.offset_ms:.0f}ms beyond {clock_cfg.max_clock_drift_block_ms}ms")
    return FreshnessReport(ok=ok, fx_ok=fx_ok, ages_s=ages, reasons=reasons)


@dataclass
class MarketView:
    """Read-only bundle the engine hands to cost/risk/strategy code each tick."""

    spot_mid: float
    spot_bid: float
    spot_ask: float
    perp_mid: float
    perp_bid: float
    perp_ask: float
    mark: MarkPriceUpdate
    fx: FxQuote | None
    server_now_ms: int

    @property
    def basis_pct(self) -> float:
        """(perp mid - spot mid) / spot mid, in percent."""
        return (self.perp_mid / self.spot_mid - 1.0) * 100.0
