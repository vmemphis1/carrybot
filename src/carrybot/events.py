"""Structured event emission shared by feeds, engine and risk layer."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol

from carrybot.timeutil import local_ms

log = logging.getLogger("carrybot")


class EventSink(Protocol):
    def emit(self, kind: str, message: str, level: str = "INFO", **data: Any) -> None: ...


class ListEventSink:
    """In-memory sink used by tests."""

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def emit(self, kind: str, message: str, level: str = "INFO", **data: Any) -> None:
        self.events.append({"kind": kind, "message": message, "level": level, **data})

    def kinds(self) -> list[str]:
        return [e["kind"] for e in self.events]


class JsonlWriter:
    """Append-only JSON-lines file (one structured record per line)."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def write(self, record: dict[str, Any]) -> None:
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, default=str, separators=(",", ":")) + "\n")


class EventLog:
    """Fans events out to Python logging, a JSONL file and an optional DB writer."""

    def __init__(self, jsonl: JsonlWriter | None, db_writer: Callable[[dict[str, Any]], None] | None, clock_ms: Callable[[], int] | None = None):
        self.jsonl = jsonl
        self.db_writer = db_writer
        self.clock_ms = clock_ms or local_ms

    def emit(self, kind: str, message: str, level: str = "INFO", **data: Any) -> None:
        record = {"ts_ms": self.clock_ms(), "kind": kind, "level": level, "message": message, "data": data}
        log.log(getattr(logging, level, logging.INFO), "[%s] %s %s", kind, message, _short(data))
        if self.jsonl is not None:
            self.jsonl.write(record)
        if self.db_writer is not None:
            self.db_writer(record)


def _short(data: dict[str, Any]) -> str:
    if not data:
        return ""
    text = json.dumps(data, default=str, separators=(",", ":"))
    return text if len(text) <= 300 else text[:297] + "..."


class RateLimiter:
    """Allows an action at most once per interval per key (for log spam control)."""

    def __init__(self, interval_s: float):
        self.interval_ms = interval_s * 1000.0
        self._last: dict[str, int] = {}

    def allow(self, key: str, now_ms: int) -> bool:
        last = self._last.get(key)
        if last is None or now_ms - last >= self.interval_ms:
            self._last[key] = now_ms
            return True
        return False
