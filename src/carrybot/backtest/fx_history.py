"""Historical AUD per USDT for the backtest (BTC Markets daily closes, public)."""

from __future__ import annotations

import bisect
import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from carrybot.net.http import PublicHttpClient
from carrybot.timeutil import MS_PER_S

CANDLES_URL = "https://api.btcmarkets.net/v3/markets/USDT-AUD/candles"
WINDOW_DAYS = 500  # one public request comfortably returns this many daily candles


async def fetch_btcmarkets_daily(http: PublicHttpClient, start: date, end: date, cache: Path) -> dict[str, float]:
    by_day: dict[str, float] = json.loads(cache.read_text()) if cache.exists() else {}
    cur = start
    while cur <= end:
        nxt = min(end, cur + timedelta(days=WINDOW_DAYS))
        need = any((cur + timedelta(days=d)).isoformat() not in by_day for d in range((nxt - cur).days + 1))
        if need:
            rows = await http.get_json(CANDLES_URL, {"timeWindow": "1d", "from": f"{cur.isoformat()}T00:00:00Z", "to": f"{nxt.isoformat()}T00:00:00Z"})
            for r in rows:
                by_day[r[0][:10]] = float(r[4])  # close
        cur = nxt + timedelta(days=1)
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps(by_day, sort_keys=True))
    return by_day


class FxSeries:
    """rate_for(ts) = previous UTC day's close (known at ts: no look-ahead)."""

    def __init__(self, by_day: dict[str, float] | None, constant: float | None):
        self.constant = constant
        self.days = sorted(by_day) if by_day else []
        self.vals = [by_day[d] for d in self.days] if by_day else []
        self.backfilled_days: set[str] = set()

    def rate_for(self, ts_ms: int) -> float:
        if self.constant is not None or not self.days:
            return float(self.constant)
        day = (datetime.fromtimestamp(ts_ms / MS_PER_S, UTC).date() - timedelta(days=1)).isoformat()
        i = bisect.bisect_right(self.days, day) - 1
        if i < 0:
            self.backfilled_days.add(day)
            return self.vals[0]  # before the series starts: earliest available close (flagged)
        return self.vals[i]

    @property
    def coverage(self) -> tuple[str | None, str | None]:
        return (self.days[0], self.days[-1]) if self.days else (None, None)
