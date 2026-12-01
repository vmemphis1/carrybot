"""Binance spot and USDⓈ-M diff-depth sequencing, gap detection and resync."""

from __future__ import annotations

import pytest

from carrybot.adapters.base import BookGapError, DepthEvent, DepthSnapshotMsg, SyncResult
from carrybot.adapters.binance import BinanceAdapter, BinancePerpBookSync, BinanceSpotBookSync
from carrybot.market.orderbook import LocalOrderBook
from carrybot.models import Market


def ev(U, u, pu=None, bids=(), asks=()):
    return DepthEvent(first_id=U, last_id=u, prev_last_id=pu, bids=tuple(bids), asks=tuple(asks), exch_ts_ms=u, local_ts_ms=u)


def snap(last_id, bids=((100.0, 1.0),), asks=((101.0, 1.0),)):
    return DepthSnapshotMsg(last_update_id=last_id, bids=tuple(bids), asks=tuple(asks), exch_ts_ms=None)


def spot_sync():
    return BinanceSpotBookSync(LocalOrderBook("binance", Market.SPOT, "BTCUSDT"), max_buffer=100)


def perp_sync():
    return BinancePerpBookSync(LocalOrderBook("binance", Market.PERP, "BTCUSDT"), max_buffer=100)


# ---- spot --------------------------------------------------------------------


def test_spot_buffers_then_bridges_snapshot_and_applies_in_order():
    s = spot_sync()
    s.on_event(ev(101, 105, bids=[(99.0, 5.0)]))
    s.on_event(ev(106, 110, bids=[(100.0, 2.0)]))
    s.on_event(ev(111, 115, asks=[(101.0, 0.0), (102.0, 3.0)]))
    assert not s.synced
    assert s.on_snapshot(snap(107)) is SyncResult.SYNCED
    # event 101-105 is older than the snapshot and must be dropped
    assert 99.0 not in s.book.bids
    assert s.book.bids[100.0] == 2.0  # absolute quantity overwritten
    assert 101.0 not in s.book.asks  # qty 0 removes the level
    assert s.book.best_ask() == 102.0
    assert s.book.update_id == 115


def test_spot_snapshot_too_old_is_rejected():
    s = spot_sync()
    s.on_event(ev(101, 105))
    assert s.on_snapshot(snap(90)) is SyncResult.TOO_OLD
    assert not s.synced
    assert s.on_snapshot(snap(103)) is SyncResult.SYNCED


def test_spot_contiguous_snapshot_boundary_accepted():
    s = spot_sync()
    s.on_event(ev(101, 105))
    assert s.on_snapshot(snap(100)) is SyncResult.SYNCED  # U == lastUpdateId + 1
    assert s.book.update_id == 105


def test_spot_gap_after_sync_raises():
    s = spot_sync()
    s.on_snapshot(snap(100))
    s.on_event(ev(101, 105))
    with pytest.raises(BookGapError):
        s.on_event(ev(107, 110))  # 106 missing


def test_spot_old_event_ignored_after_sync():
    s = spot_sync()
    s.on_snapshot(snap(200))
    assert s.on_event(ev(150, 180, bids=[(1.0, 1.0)])) is False
    assert 1.0 not in s.book.bids


def test_spot_reset_discards_book():
    s = spot_sync()
    s.on_snapshot(snap(100))
    s.reset()
    assert not s.synced and not s.book.initialised


# ---- perp --------------------------------------------------------------------


def test_perp_bridges_with_first_event_spanning_snapshot():
    s = perp_sync()
    s.on_event(ev(100, 105, 99))
    s.on_event(ev(106, 110, 105, bids=[(100.0, 7.0)]))
    s.on_event(ev(111, 115, 110, asks=[(101.5, 2.0)]))
    assert s.on_snapshot(snap(107)) is SyncResult.SYNCED
    assert s.book.bids[100.0] == 7.0
    assert s.book.asks[101.5] == 2.0
    assert s.book.update_id == 115
    s.on_event(ev(116, 120, 115))
    assert s.book.update_id == 120


def test_perp_pu_mismatch_is_a_gap():
    s = perp_sync()
    s.on_event(ev(106, 110, 105))
    s.on_snapshot(snap(107))
    with pytest.raises(BookGapError):
        s.on_event(ev(115, 118, 113))  # pu should be 110


def test_perp_snapshot_too_old():
    s = perp_sync()
    s.on_event(ev(100, 105, 99))
    assert s.on_snapshot(snap(90)) is SyncResult.TOO_OLD


def test_perp_snapshot_newer_than_buffer_waits_for_bridging_event():
    s = perp_sync()
    s.on_event(ev(100, 105, 99))
    assert s.on_snapshot(snap(120)) is SyncResult.SYNCED
    assert s.on_event(ev(110, 115, 109)) is False  # u < lastUpdateId: dropped
    assert s.on_event(ev(118, 122, 115)) is True  # U <= 120 <= u: first processed (pu not checked)
    assert s.on_event(ev(123, 125, 122)) is True
    with pytest.raises(BookGapError):
        s.on_event(ev(130, 131, 126))


def test_perp_first_event_after_snapshot_must_not_skip():
    s = perp_sync()
    s.on_snapshot(snap(120))
    with pytest.raises(BookGapError):
        s.on_event(ev(121, 125, 120))  # U > lastUpdateId: we missed 120..121


# ---- parsing ------------------------------------------------------------------


def test_parse_combined_stream_depth_and_mark(cfg):
    a = BinanceAdapter(cfg.exchange.binance, cfg.exchange.fallback_instrument, None)
    raw = (
        '{"stream":"btcusdt@depth@100ms","data":{"e":"depthUpdate","E":1700000000123,"T":1700000000120,'
        '"s":"BTCUSDT","U":157,"u":160,"pu":149,"b":[["60000.10","1.5"]],"a":[["60000.20","0"]]}}'
    )
    e = a.parse_depth_event(Market.PERP, raw, 1)
    assert (e.first_id, e.last_id, e.prev_last_id) == (157, 160, 149)
    assert e.bids == ((60000.10, 1.5),) and e.asks == ((60000.20, 0.0),)
    mark = (
        '{"stream":"btcusdt@markPrice@1s","data":{"e":"markPriceUpdate","E":1562305380000,"s":"BTCUSDT",'
        '"p":"11794.15000000","i":"11784.62659091","P":"11784.25641265","r":"0.00038167","T":1562306400000}}'
    )
    m = a.parse_mark_event(mark, 5)
    assert m.mark_price == pytest.approx(11794.15)
    assert m.predicted_funding_rate == pytest.approx(0.00038167)
    assert m.next_funding_time_ms == 1562306400000
    assert a.parse_depth_event(Market.SPOT, '{"result":null,"id":1}', 1) is None


def test_parse_funding_history_rounds_ms_jitter():
    from carrybot.adapters.binance import infer_funding_interval_ms, parse_funding_history

    rows = [
        {"symbol": "BTCUSDT", "fundingTime": 1790812800001, "fundingRate": "0.00007981", "markPrice": "83582.7"},
        {"symbol": "BTCUSDT", "fundingTime": 1790841600005, "fundingRate": "0.00004568", "markPrice": ""},
    ]
    recs = parse_funding_history(rows)
    assert recs[0].funding_time_ms == 1790812800000
    assert recs[1].funding_time_ms == 1790841600000
    assert recs[1].mark_price is None
    assert infer_funding_interval_ms(recs) == 8 * 3600 * 1000
