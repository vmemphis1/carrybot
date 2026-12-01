"""Stale-data guard: no decisions unless every market feed is fresh and the clock is sane."""

from __future__ import annotations

from carrybot.market.state import check_freshness
from carrybot.models import FeedHealth
from carrybot.timeutil import ServerClock

NOW = 1_800_000_000_000


def feeds(spot_age_s=0.5, perp_age_s=0.5, mark_age_s=0.5, synced=True):
    out = []
    for name, age in (("spot_book", spot_age_s), ("perp_book", perp_age_s), ("mark_price", mark_age_s)):
        h = FeedHealth(name=name, synced=synced)
        h.last_update_local_ms = NOW - int(age * 1000)
        out.append(h)
    return out


def fx(age_s=10.0):
    h = FeedHealth(name="fx_aud_usdt", synced=True)
    h.last_update_local_ms = NOW - int(age_s * 1000)
    return h


def clock(offset_ms=5.0):
    c = ServerClock(max_samples=5)
    c.add_sample(NOW - 20, NOW, int(NOW - 10 + offset_ms))
    return c


def test_all_fresh_allows_decisions(cfg):
    r = check_freshness(feeds(), fx(), clock(), NOW, cfg.feeds, cfg.fx, cfg.clock)
    assert r.ok and r.fx_ok and not r.reasons


def test_one_stale_market_feed_blocks_decisions(cfg):
    stale = cfg.feeds.max_staleness_s + 0.5
    r = check_freshness(feeds(perp_age_s=stale), fx(), clock(), NOW, cfg.feeds, cfg.fx, cfg.clock)
    assert not r.ok
    assert any("perp_book stale" in x for x in r.reasons)


def test_boundary_exactly_at_limit_is_fresh(cfg):
    r = check_freshness(feeds(mark_age_s=cfg.feeds.max_staleness_s), fx(), clock(), NOW, cfg.feeds, cfg.fx, cfg.clock)
    assert r.ok


def test_never_updated_feed_is_stale(cfg):
    fs = feeds()
    fs[0].last_update_local_ms = None
    r = check_freshness(fs, fx(), clock(), NOW, cfg.feeds, cfg.fx, cfg.clock)
    assert not r.ok


def test_unsynced_book_blocks(cfg):
    r = check_freshness(feeds(synced=False), fx(), clock(), NOW, cfg.feeds, cfg.fx, cfg.clock)
    assert not r.ok and any("not synced" in x for x in r.reasons)


def test_stale_fx_flags_but_does_not_block_market_decisions(cfg):
    r = check_freshness(feeds(), fx(age_s=cfg.fx.max_staleness_s + 1), clock(), NOW, cfg.feeds, cfg.fx, cfg.clock)
    assert r.ok and not r.fx_ok


def test_clock_drift_beyond_block_threshold_blocks(cfg):
    r = check_freshness(feeds(), fx(), clock(offset_ms=cfg.clock.max_clock_drift_block_ms + 100), NOW, cfg.feeds, cfg.fx, cfg.clock)
    assert not r.ok and any("clock drift" in x for x in r.reasons)


def test_unmeasured_clock_blocks(cfg):
    r = check_freshness(feeds(), fx(), ServerClock(max_samples=3), NOW, cfg.feeds, cfg.fx, cfg.clock)
    assert not r.ok


def test_server_clock_prefers_lowest_rtt_sample():
    c = ServerClock(max_samples=3)
    c.add_sample(0, 400, 1200)  # rtt 400, offset 1000
    c.add_sample(1000, 1010, 2105)  # rtt 10, offset 1100
    assert c.offset_ms == 1100 and c.rtt_ms == 10
