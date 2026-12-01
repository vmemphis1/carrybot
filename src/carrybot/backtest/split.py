"""Chronological in-sample / out-of-sample split and the hold-out ledger."""

from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from carrybot.backtest.data import HistoricalData
from carrybot.timeutil import fmt_utc


@dataclass(frozen=True)
class Split:
    fraction: float
    n_intervals: int
    n_is: int
    n_oos: int
    is_start_idx: int
    is_end_idx: int  # exclusive
    oos_start_idx: int
    oos_end_idx: int  # exclusive
    start_ms: int
    split_ms: int
    end_ms: int

    @property
    def window_key(self) -> str:
        return f"{fmt_utc(self.split_ms)} -> {fmt_utc(self.end_ms)}"


def compute_split(data: HistoricalData, fraction: float) -> Split:
    """First `fraction` of funding intervals = in-sample; the rest is held out.

    The in-sample segment ends with the settlement of its last interval; the
    out-of-sample segment starts the next minute with fresh capital.
    """
    ft = data.funding_t
    n = len(ft)
    n_is = int(math.floor(n * fraction))
    if n_is < 1 or n_is >= n:
        raise ValueError("not enough funding intervals to split")
    split_idx = data.idx(int(ft[n_is - 1])) + 1
    return Split(
        fraction=fraction, n_intervals=n, n_is=n_is, n_oos=n - n_is,
        is_start_idx=0, is_end_idx=split_idx, oos_start_idx=split_idx, oos_end_idx=data.n,
        start_ms=data.t0, split_ms=data.time(split_idx), end_ms=data.time(data.n - 1),
    )


def split_banner(s: Split, params_hash: str, config_hash: str, ledger_note: str) -> str:
    bar = "=" * 96
    return "\n".join([
        bar,
        "BACKTEST DATA SPLIT  (chronological, by funding interval; decided BEFORE looking at any results)",
        f"  full period     {fmt_utc(s.start_ms)}  ->  {fmt_utc(s.end_ms)}   {s.n_intervals:,} funding intervals",
        f"  IN-SAMPLE  {s.fraction:.0%}  {fmt_utc(s.start_ms)}  ->  {fmt_utc(s.split_ms)}   {s.n_is:,} intervals   <- parameters may ONLY be chosen here",
        f"  OUT-OF-SAMPLE {1 - s.fraction:.0%} {fmt_utc(s.split_ms)}  ->  {fmt_utc(s.end_ms)}   {s.n_oos:,} intervals   <- untouched hold-out: reported, never tuned",
        f"  strategy-parameter hash {params_hash}   (full config hash {config_hash})",
        f"  hold-out ledger: {ledger_note}",
        bar,
    ])


class HoldoutLedger:
    """Append-only record of every out-of-sample evaluation.

    If the same hold-out window is evaluated with more than one parameter set,
    the hold-out has been used for selection and its results are no longer an
    honest out-of-sample estimate. The ledger makes that visible.
    """

    def __init__(self, path: str | Path):
        self.path = Path(path)

    def entries(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        return json.loads(self.path.read_text())

    def for_window(self, window: str, symbol: str = "BTCUSDT", module: str = "carry") -> list[dict[str, Any]]:
        return [e for e in self.entries()
                if e["window"] == window and e.get("symbol", "BTCUSDT") == symbol and e.get("module", "carry") == module]

    def note(self, window: str, params_hash: str, symbol: str = "BTCUSDT", module: str = "carry") -> str:
        prior = self.for_window(window, symbol, module)
        hashes = {e["params_hash"] for e in prior}
        if not prior:
            return "first out-of-sample evaluation of this window"
        same = sum(1 for e in prior if e["params_hash"] == params_hash)
        msg = f"{len(prior)} previous evaluation(s) of this window, {len(hashes)} distinct parameter set(s); {same} with the current parameters"
        if hashes - {params_hash}:
            msg += "  ** WARNING: other parameter sets were evaluated on this hold-out: it is no longer untouched **"
        return msg

    def record(self, window: str, params_hash: str, config_hash: str, summary: dict[str, Any],
               symbol: str = "BTCUSDT", module: str = "carry") -> None:
        entries = self.entries()
        entries.append({
            "recorded_utc": datetime.now(UTC).isoformat(timespec="seconds"),
            "symbol": symbol,
            "module": module,
            "window": window,
            "params_hash": params_hash,
            "config_hash": config_hash,
            "excess_vs_cash_aud": summary.get("excess_vs_cash_aud"),
            "net_pnl_aud_unwound": summary.get("net_pnl_aud_unwound"),
            "excess_vs_hist_cash_aud": summary.get("excess_vs_hist_cash_aud"),
            "excess_vs_hist_cash_ex_fx_aud": summary.get("excess_vs_hist_cash_ex_fx_aud"),
            **({"label": summary["label"]} if summary.get("label") else {}),
        })
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(entries, indent=2))


def split_dict(s: Split) -> dict[str, Any]:
    return asdict(s)
