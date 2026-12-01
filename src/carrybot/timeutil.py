"""Time helpers and the exchange-synchronised clock."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

MS_PER_S = 1000
S_PER_MIN = 60
MIN_PER_H = 60
H_PER_DAY = 24
MS_PER_MIN = MS_PER_S * S_PER_MIN
MS_PER_H = MS_PER_MIN * MIN_PER_H
MS_PER_DAY = MS_PER_H * H_PER_DAY
DAYS_PER_YEAR = 365.0


def local_ms() -> int:
    return time.time_ns() // 1_000_000


def ms_to_dt(ms: int) -> datetime:
    return datetime.fromtimestamp(ms / MS_PER_S, tz=UTC)


def fmt_utc(ms: int | None) -> str:
    if ms is None:
        return "-"
    return ms_to_dt(ms).strftime("%Y-%m-%d %H:%M:%S UTC")


def fmt_local(ms: int | None, tz: str) -> str:
    if ms is None:
        return "-"
    return ms_to_dt(ms).astimezone(ZoneInfo(tz)).strftime("%Y-%m-%d %H:%M:%S %Z")


def fmt_duration(seconds: float) -> str:
    if seconds != seconds or seconds == float("inf"):
        return "n/a"
    seconds = int(round(seconds))
    sign = "-" if seconds < 0 else ""
    seconds = abs(seconds)
    d, rem = divmod(seconds, 86400)
    h, rem = divmod(rem, 3600)
    m, s = divmod(rem, 60)
    if d:
        return f"{sign}{d}d{h:02d}h{m:02d}m"
    if h:
        return f"{sign}{h}h{m:02d}m"
    if m:
        return f"{sign}{m}m{s:02d}s"
    return f"{sign}{s}s"


@dataclass
class ServerClock:
    """Tracks the offset between the local clock and the exchange clock.

    offset_ms = exchange_time - local_time, estimated from a REST server-time
    call as serverTime - (t_send + t_recv) / 2. The sample with the smallest
    round-trip time among recent samples is preferred (least asymmetric delay).
    """

    max_samples: int
    offset_ms: float = 0.0
    rtt_ms: float | None = None
    last_sync_local_ms: int | None = None
    samples: list[tuple[float, float]] = field(default_factory=list)  # (rtt, offset)

    def add_sample(self, t_send_local_ms: int, t_recv_local_ms: int, server_ms: int) -> None:
        rtt = float(t_recv_local_ms - t_send_local_ms)
        offset = server_ms - (t_send_local_ms + t_recv_local_ms) / 2.0
        self.samples.append((rtt, offset))
        if len(self.samples) > self.max_samples:
            self.samples = self.samples[-self.max_samples :]
        best_rtt, best_offset = min(self.samples, key=lambda s: s[0])
        self.offset_ms = best_offset
        self.rtt_ms = best_rtt
        self.last_sync_local_ms = t_recv_local_ms

    def now_ms(self) -> int:
        return int(local_ms() + self.offset_ms)

    def to_server(self, local_ts_ms: int) -> int:
        return int(local_ts_ms + self.offset_ms)

    @property
    def synced(self) -> bool:
        return self.last_sync_local_ms is not None


def next_boundary(ts_ms: int, interval_ms: int) -> int:
    """Smallest multiple of interval_ms strictly greater than ts_ms."""
    return (ts_ms // interval_ms + 1) * interval_ms


def round_to_interval(ts_ms: int, interval_ms: int) -> int:
    """Round to the nearest multiple of interval_ms (funding times carry ms jitter)."""
    return int(round(ts_ms / interval_ms)) * interval_ms
