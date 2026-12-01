"""Wire the real (network) components into a LiveEngine."""

from __future__ import annotations

import logging
from pathlib import Path

from carrybot.adapters.registry import make_adapter
from carrybot.config import Config
from carrybot.engine.live import LiveEngine
from carrybot.events import EventLog, JsonlWriter
from carrybot.fx.providers import make_providers
from carrybot.market.feeds import BookFeed, ClockFeed, FxFeed, MarkPriceFeed
from carrybot.models import Market
from carrybot.net.http import PublicHttpClient
from carrybot.net.ws import websockets_connector
from carrybot.storage.db import Database
from carrybot.timeutil import ServerClock


def setup_logging(cfg: Config) -> None:
    logging.basicConfig(
        level=getattr(logging, cfg.programme.console_log_level),
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    for noisy in ("httpx", "httpcore", "websockets"):
        logging.getLogger(noisy).setLevel(logging.WARNING)  # one line per request is noise


def build_live_engine(cfg: Config) -> tuple[LiveEngine, PublicHttpClient, Database]:
    db = Database(cfg.programme.db_path)
    clock = ServerClock(max_samples=cfg.clock.offset_samples_kept)
    events = EventLog(JsonlWriter(Path(cfg.programme.log_dir) / "events.jsonl"), db.add_event, clock.now_ms)
    http = PublicHttpClient(cfg.feeds.rest_timeout_s)
    adapter = make_adapter(cfg, http)
    b = cfg.exchange.binance
    spot = BookFeed(adapter, Market.SPOT, cfg.feeds, b.spot_snapshot_limit, websockets_connector, events)
    perp = BookFeed(adapter, Market.PERP, cfg.feeds, b.perp_snapshot_limit, websockets_connector, events)
    mark = MarkPriceFeed(adapter, cfg.feeds, websockets_connector, events)
    fx = FxFeed(make_providers(cfg.fx.providers), http, cfg.fx, cfg.feeds, events)
    clock_market = Market.PERP if b.server_time_source == "perp" else Market.SPOT
    clock_feed = ClockFeed(adapter, clock_market, clock, cfg.clock, cfg.feeds, events)
    engine = LiveEngine(
        cfg,
        adapter=adapter,
        db=db,
        events=events,
        spot_feed=spot,
        perp_feed=perp,
        mark_feed=mark,
        fx_feed=fx,
        clock=clock,
        background_tasks=[spot.run(), perp.run(), mark.run(), fx.run(), clock_feed.run()],
    )
    return engine, http, db
