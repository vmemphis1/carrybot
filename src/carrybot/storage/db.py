"""SQLite persistence: state, fills, snapshots, funding, predictions, equity, events.

The live bot writes to a file so a restart resumes the same simulated
position; the backtest uses the identical schema in memory (":memory:").
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from carrybot.models import BookSnapshot, LegFill, Side, TradeResult
from carrybot.timeutil import local_ms

SCHEMA_VERSION = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_ms INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts_ms INTEGER, kind TEXT, level TEXT, message TEXT, data TEXT);
CREATE INDEX IF NOT EXISTS events_ts ON events(ts_ms);
CREATE TABLE IF NOT EXISTS book_snapshots (
  ref TEXT PRIMARY KEY, ts_ms INTEGER, market TEXT, update_id INTEGER, data TEXT);
CREATE TABLE IF NOT EXISTS decisions (
  decision_id TEXT PRIMARY KEY, ts_ms INTEGER, funding_time_ms INTEGER, action TEXT, reason TEXT, data TEXT);
CREATE TABLE IF NOT EXISTS trades (
  trade_id TEXT PRIMARY KEY, ts_ms INTEGER, kind TEXT, reason TEXT, interval_funding_time_ms INTEGER,
  decision_id TEXT, round_trip_id TEXT, leg_risk_usdt REAL, fees_usdt REAL, slippage_usdt REAL,
  predicted_cost_usdt REAL, predicted_fees_usdt REAL, predicted_slippage_usdt REAL, data TEXT);
CREATE TABLE IF NOT EXISTS fills (
  fill_id TEXT PRIMARY KEY, trade_id TEXT, ts_ms INTEGER, market TEXT, side TEXT, qty REAL, vwap REAL,
  decision_mid REAL, fill_mid REAL, predicted_vwap REAL, fee_usdt REAL, predicted_fee_usdt REAL,
  spread_impact_usdt REAL, latency_usdt REAL, predicted_slippage_usdt REAL, thin_book INTEGER,
  stale_book INTEGER, snapshot_ref TEXT, decision_snapshot_ref TEXT, data TEXT);
CREATE INDEX IF NOT EXISTS fills_ts ON fills(ts_ms);
CREATE TABLE IF NOT EXISTS settled_rates (funding_time_ms INTEGER PRIMARY KEY, rate REAL, mark_price REAL);
CREATE TABLE IF NOT EXISTS funding_events (
  funding_time_ms INTEGER PRIMARY KEY, perp_qty REAL, status TEXT, rate REAL, mark_price REAL,
  amount_usdt REAL, mark_source TEXT, created_ms INTEGER, settled_ms INTEGER, attempts INTEGER,
  last_attempt_ms INTEGER, alerted INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS interval_predictions (
  funding_time_ms INTEGER PRIMARY KEY, decision_id TEXT, decision_ts_ms INTEGER, in_position INTEGER,
  hypothetical INTEGER, notional_usdt REAL, nowcast_rate REAL, trailing_mean REAL, forecast_rate REAL,
  pred_funding_usdt REAL, pred_costs_usdt REAL, pred_net_usdt REAL, realised_rate REAL,
  realised_funding_usdt REAL, realised_costs_usdt REAL, realised_net_usdt REAL, next_realised_rate REAL,
  status TEXT, data TEXT);
CREATE TABLE IF NOT EXISTS horizon_predictions (
  decision_id TEXT PRIMARY KEY, decision_ts_ms INTEGER, funding_time_ms INTEGER, action TEXT,
  in_position INTEGER, notional_usdt REAL, forecast_rate REAL, n_intervals INTEGER, pred_funding_usdt REAL,
  pred_cost_usdt REAL, pred_net_usdt REAL, realised_funding_usdt REAL, realised_net_usdt REAL,
  intervals_realised INTEGER, status TEXT, data TEXT);
CREATE INDEX IF NOT EXISTS horizon_pending ON horizon_predictions(status, funding_time_ms);
CREATE INDEX IF NOT EXISTS trades_interval ON trades(interval_funding_time_ms);
CREATE TABLE IF NOT EXISTS round_trips (
  round_trip_id TEXT PRIMARY KEY, entry_ts_ms INTEGER, exit_ts_ms INTEGER, entry_decision_id TEXT,
  notional_usdt REAL, pred_net_horizon_usdt REAL, pred_funding_per_interval_usdt REAL,
  pred_round_trip_cost_usdt REAL, intervals_held INTEGER, funding_usdt REAL, costs_usdt REAL,
  basis_pnl_usdt REAL, realised_net_usdt REAL, exit_reason TEXT, status TEXT, data TEXT);
CREATE TABLE IF NOT EXISTS equity (
  ts_ms INTEGER PRIMARY KEY, equity_usdt REAL, equity_aud REAL, fx_mid REAL, strategy_pnl_aud REAL,
  net_pnl_aud REAL, net_pnl_aud_unwound REAL, funding_usdt REAL, costs_usdt REAL, basis_pnl_usdt REAL,
  delta_pnl_usdt REAL, margin_ratio REAL, net_delta_pct REAL, in_position INTEGER, risk_free_aud REAL,
  risk_free_hist_aud REAL, aud_cash REAL, fx_pnl_aud REAL);
"""


def _dumps(v: Any) -> str:
    return json.dumps(v, default=str, separators=(",", ":"))


class Database:
    def __init__(self, path: str | Path):
        path = str(path)
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path, isolation_level=None)  # explicit transactions via tx()
        self.conn.row_factory = sqlite3.Row
        if path != ":memory:":
            self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.executescript(SCHEMA)
        self._depth = 0
        if self.get_meta("schema_version") is None:
            self.set_meta("schema_version", str(SCHEMA_VERSION))

    def close(self) -> None:
        self.conn.close()

    @contextmanager
    def tx(self) -> Iterator[None]:
        """Atomic block; nested use joins the outer transaction."""
        if self._depth == 0:
            self.conn.execute("BEGIN")
        self._depth += 1
        try:
            yield
        except BaseException:
            self._depth -= 1
            if self._depth == 0:
                self.conn.execute("ROLLBACK")
            raise
        else:
            self._depth -= 1
            if self._depth == 0:
                self.conn.execute("COMMIT")

    # ---- generic helpers ----------------------------------------------------------
    def upsert(self, table: str, row: dict[str, Any], key: str | tuple[str, ...]) -> None:
        keys = (key,) if isinstance(key, str) else key
        cols = list(row)
        placeholders = ",".join("?" for _ in cols)
        updates = ",".join(f"{c}=excluded.{c}" for c in cols if c not in keys)
        conflict = ",".join(keys)
        sql = f"INSERT INTO {table} ({','.join(cols)}) VALUES ({placeholders})"
        sql += f" ON CONFLICT({conflict}) DO UPDATE SET {updates}" if updates else f" ON CONFLICT({conflict}) DO NOTHING"
        self.conn.execute(sql, [self._adapt(row[c]) for c in cols])

    @staticmethod
    def _adapt(v: Any) -> Any:
        if isinstance(v, (dict, list, tuple)):
            return _dumps(v)
        if isinstance(v, bool):
            return int(v)
        return v

    def query(self, sql: str, params: tuple | list = ()) -> list[dict[str, Any]]:
        return [dict(r) for r in self.conn.execute(sql, params).fetchall()]

    def scalar(self, sql: str, params: tuple | list = ()) -> Any:
        row = self.conn.execute(sql, params).fetchone()
        return row[0] if row else None

    # ---- meta / kv ----------------------------------------------------------------
    def get_meta(self, key: str) -> str | None:
        return self.scalar("SELECT value FROM meta WHERE key=?", (key,))

    def set_meta(self, key: str, value: str) -> None:
        self.conn.execute("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))

    def get_kv(self, key: str) -> Any:
        v = self.scalar("SELECT value FROM kv WHERE key=?", (key,))
        return json.loads(v) if v is not None else None

    def set_kv(self, key: str, value: Any, now_ms: int | None = None) -> None:
        self.conn.execute(
            "INSERT INTO kv(key,value,updated_ms) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_ms=excluded.updated_ms",
            (key, _dumps(value), now_ms if now_ms is not None else local_ms()),
        )

    def kv_updated_ms(self, key: str) -> int | None:
        return self.scalar("SELECT updated_ms FROM kv WHERE key=?", (key,))

    # ---- events / snapshots ---------------------------------------------------------
    def add_event(self, record: dict[str, Any]) -> None:
        self.conn.execute(
            "INSERT INTO events(ts_ms,kind,level,message,data) VALUES(?,?,?,?,?)",
            (record["ts_ms"], record["kind"], record["level"], record["message"], _dumps(record.get("data", {}))),
        )

    def add_snapshot(self, snap: BookSnapshot, levels: int) -> None:
        self.conn.execute(
            "INSERT OR IGNORE INTO book_snapshots(ref,ts_ms,market,update_id,data) VALUES(?,?,?,?,?)",
            (snap.reference(), snap.local_ts_ms, snap.market.value, snap.update_id, _dumps(snap.to_record(levels))),
        )

    # ---- decisions / trades / fills ---------------------------------------------------
    def add_decision(self, decision_id: str, ts_ms: int, funding_time_ms: int, action: str, reason: str, data: dict) -> None:
        self.upsert(
            "decisions",
            {"decision_id": decision_id, "ts_ms": ts_ms, "funding_time_ms": funding_time_ms, "action": action, "reason": reason, "data": data},
            "decision_id",
        )

    def add_trade(self, trade: TradeResult, decision_id: str | None, round_trip_id: str | None) -> None:
        self.upsert(
            "trades",
            {
                "trade_id": trade.trade_id,
                "ts_ms": trade.decision_ts_ms,
                "kind": trade.kind,
                "reason": trade.reason,
                "interval_funding_time_ms": trade.interval_funding_time_ms,
                "decision_id": decision_id,
                "round_trip_id": round_trip_id,
                "leg_risk_usdt": trade.leg_risk_usdt,
                "fees_usdt": trade.fees_usdt,
                "slippage_usdt": trade.slippage_usdt,
                "predicted_cost_usdt": trade.predicted_cost_usdt,
                "predicted_fees_usdt": trade.predicted_fees_usdt,
                "predicted_slippage_usdt": trade.predicted_slippage_usdt,
                "data": trade.to_dict(),
            },
            "trade_id",
        )
        for leg in trade.legs:
            self.add_fill(leg)

    def add_fill(self, f: LegFill) -> None:
        self.upsert(
            "fills",
            {
                "fill_id": f.fill_id,
                "trade_id": f.trade_id,
                "ts_ms": f.fill_ts_ms,
                "market": f.market.value,
                "side": f.side.value,
                "qty": f.qty,
                "vwap": f.vwap,
                "decision_mid": f.decision_mid,
                "fill_mid": f.fill_mid,
                "predicted_vwap": f.predicted_vwap,
                "fee_usdt": f.fee_usdt,
                "predicted_fee_usdt": f.predicted_fee_usdt,
                "spread_impact_usdt": f.spread_impact_usdt,
                "latency_usdt": f.latency_usdt,
                "predicted_slippage_usdt": f.predicted_slippage_usdt,
                "thin_book": f.thin_book,
                "stale_book": f.stale_book,
                "snapshot_ref": f.snapshot_ref,
                "decision_snapshot_ref": f.decision_snapshot_ref,
                "data": f.to_dict(),
            },
            "fill_id",
        )

    def perp_qty_at(self, ts_ms: int) -> float:
        """Signed perp position held at server time ts_ms, rebuilt from fills."""
        rows = self.query("SELECT side, qty FROM fills WHERE market='perp' AND ts_ms<=?", (ts_ms,))
        return sum(r["qty"] * (Side(r["side"]).sign) for r in rows)

    def trades_for_interval(self, funding_time_ms: int) -> list[dict[str, Any]]:
        return self.query("SELECT * FROM trades WHERE interval_funding_time_ms=?", (funding_time_ms,))

    # ---- funding -------------------------------------------------------------------------
    def add_settled_rates(self, records: list[Any]) -> None:
        for r in records:
            self.conn.execute(
                "INSERT INTO settled_rates(funding_time_ms,rate,mark_price) VALUES(?,?,?) ON CONFLICT(funding_time_ms) DO UPDATE SET rate=excluded.rate, mark_price=COALESCE(excluded.mark_price, settled_rates.mark_price)",
                (r.funding_time_ms, r.rate, r.mark_price),
            )

    def recent_settled_rates(self, n: int, before_ms: int) -> list[dict[str, Any]]:
        rows = self.query(
            "SELECT funding_time_ms, rate, mark_price FROM settled_rates WHERE funding_time_ms<? ORDER BY funding_time_ms DESC LIMIT ?",
            (before_ms, n),
        )
        return list(reversed(rows))

    def settled_rate(self, funding_time_ms: int) -> dict[str, Any] | None:
        rows = self.query("SELECT * FROM settled_rates WHERE funding_time_ms=?", (funding_time_ms,))
        return rows[0] if rows else None

    def pending_funding_events(self) -> list[dict[str, Any]]:
        return self.query("SELECT * FROM funding_events WHERE status='pending' ORDER BY funding_time_ms")

    # ---- equity --------------------------------------------------------------------------
    def add_equity(self, row: dict[str, Any]) -> None:
        self.upsert("equity", row, "ts_ms")
