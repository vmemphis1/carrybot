"""Historical public data from Binance's bulk archive (data.binance.vision).

Monthly zips of 1m klines (spot, perp, mark price, premium index), settled
funding rates, and USDⓈ-M quarterly (dated) futures klines. Every archive is
verified against its published SHA-256 CHECKSUM, parsed once and cached as a
compact .npz under <cache_dir>/<symbol>/<series>/<YYYY-MM>.npz.
"""

from __future__ import annotations

import asyncio
import calendar
import csv
import hashlib
import io
import zipfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import numpy as np

from carrybot.net.http import PublicHttpClient
from carrybot.timeutil import MS_PER_H, MS_PER_MIN

SERIES_PATHS = {
    "spot": "data/spot/monthly/klines/{sym}/1m/{sym}-1m-{ym}.zip",
    "perp": "data/futures/um/monthly/klines/{sym}/1m/{sym}-1m-{ym}.zip",
    "mark": "data/futures/um/monthly/markPriceKlines/{sym}/1m/{sym}-1m-{ym}.zip",
    "premium": "data/futures/um/monthly/premiumIndexKlines/{sym}/1m/{sym}-1m-{ym}.zip",
    "funding": "data/futures/um/monthly/fundingRate/{sym}/{sym}-fundingRate-{ym}.zip",
}
CORE_SERIES = ("spot", "perp", "mark", "premium", "funding")
CONTRACT_SERIES = ("perp", "mark")  # a dated future's own klines + mark-price klines
# Kline CSV columns: open_time, open, high, low, close, volume, close_time, quote_volume, count, ...
# "count" (number of trades) lets us treat zero-trade minutes as a halted market;
# perp high/low are needed to decide whether a resting limit order was traded through.
KLINE_FIELDS = {
    "spot": ("open", "close", "count"),
    "perp": ("open", "high", "low", "close", "count"),
    "mark": ("open", "high", "close"),
    "premium": ("close",),
}
KLINE_INDEX = {"open": 1, "high": 2, "low": 3, "close": 4, "count": 8}
MICROSECOND_THRESHOLD = 10**14  # Binance spot archives switched to microsecond timestamps in 2025
DOWNLOAD_CONCURRENCY = 4
QUARTER_MONTHS = (3, 6, 9, 12)
DELIVERY_HOUR_UTC = 8  # Binance quarterly futures deliver at 08:00 UTC
CONTRACT_LISTING_LOOKBACK_MONTHS = 9  # quarterlies list at most ~6-9 months before delivery


class ChecksumError(RuntimeError):
    pass


def month_range(start: str, end: str) -> list[str]:
    y, m = map(int, start.split("-"))
    ey, em = map(int, end.split("-"))
    out = []
    while (y, m) <= (ey, em):
        out.append(f"{y:04d}-{m:02d}")
        m += 1
        if m == 13:
            y, m = y + 1, 1
    return out


def _add_months(ym: str, n: int) -> str:
    y, m = map(int, ym.split("-"))
    k = y * 12 + (m - 1) + n
    return f"{k // 12:04d}-{k % 12 + 1:02d}"


def _rows(blob: bytes) -> list[list[str]]:
    with zipfile.ZipFile(io.BytesIO(blob)) as zf:
        name = zf.namelist()[0]
        text = zf.read(name).decode("utf-8")
    rows = list(csv.reader(io.StringIO(text)))
    if rows and rows[0] and not rows[0][0].lstrip("-").isdigit():
        rows = rows[1:]  # newer archives carry a header row
    return [r for r in rows if r]


def _to_ms(ts: int) -> int:
    return ts // 1000 if ts > MICROSECOND_THRESHOLD else ts


def parse_klines(blob: bytes, fields: tuple[str, ...]) -> dict[str, np.ndarray]:
    rows = _rows(blob)
    out = {"t": np.array([_to_ms(int(r[0])) for r in rows], dtype=np.int64)}
    for f in fields:
        out[f] = np.array([float(r[KLINE_INDEX[f]]) for r in rows], dtype=np.float64)
    return out


def parse_funding(blob: bytes) -> dict[str, np.ndarray]:
    """calc_time,funding_interval_hours,last_funding_rate (calc_time carries ms jitter)."""
    rows = _rows(blob)
    t = np.array([int(round(int(r[0]) / MS_PER_MIN)) * MS_PER_MIN for r in rows], dtype=np.int64)
    return {"t": t, "interval_h": np.array([float(r[1]) for r in rows]), "rate": np.array([float(r[2]) for r in rows])}


def verify_checksum(blob: bytes, checksum_file: bytes) -> None:
    expected = checksum_file.decode().split()[0].strip().lower()
    actual = hashlib.sha256(blob).hexdigest()
    if expected != actual:
        raise ChecksumError(f"sha256 mismatch: expected {expected}, got {actual}")


def cache_path(cache_dir: Path, sym: str, series: str, ym: str) -> Path:
    return cache_dir / sym / series / f"{ym}.npz"


async def fetch_month(http: PublicHttpClient, base: str, series: str, sym: str, ym: str, cache_dir: Path) -> Path | None:
    out = cache_path(cache_dir, sym, series, ym)
    missing_marker = out.with_suffix(".missing")
    if out.exists():
        return out
    if missing_marker.exists():
        return None
    url = f"{base}/{SERIES_PATHS[series].format(sym=sym, ym=ym)}"
    blob = await http.get_bytes(url)
    if blob is None:
        # Remember "not published" only for months that are complete (older than ~2 months)
        if ym < _add_months(datetime.now(UTC).strftime("%Y-%m"), -2):
            missing_marker.parent.mkdir(parents=True, exist_ok=True)
            missing_marker.write_text("404")
        return None
    checksum = await http.get_bytes(url + ".CHECKSUM")
    if checksum is not None:
        verify_checksum(blob, checksum)
    arrays = parse_funding(blob) if series == "funding" else parse_klines(blob, KLINE_FIELDS[series])
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(out.stem + ".tmp.npz")
    np.savez_compressed(tmp, **arrays)
    tmp.replace(out)
    return out


async def download_jobs(http: PublicHttpClient, base: str, jobs: list[tuple[str, str, str]], cache_dir: Path, progress=None) -> list[tuple[str, str, str]]:
    """jobs: (series, symbol, YYYY-MM). Returns the jobs whose archive is not published."""
    sem = asyncio.Semaphore(DOWNLOAD_CONCURRENCY)
    missing: list[tuple[str, str, str]] = []

    async def one(job: tuple[str, str, str]) -> None:
        series, sym, ym = job
        async with sem:
            path = await fetch_month(http, base, series, sym, ym, cache_dir)
        if path is None:
            missing.append(job)
        if progress:
            progress(series, sym, ym, path is not None)

    await asyncio.gather(*(one(j) for j in jobs))
    return missing


async def download(http: PublicHttpClient, base: str, sym: str, months: list[str], cache_dir: Path, progress=None) -> dict[str, list[str]]:
    """Fetch every core series for every month. Returns {series: [missing months]}."""
    jobs = [(s, sym, ym) for ym in months for s in CORE_SERIES]
    miss = await download_jobs(http, base, jobs, cache_dir, progress)
    out: dict[str, list[str]] = {s: [] for s in CORE_SERIES}
    for s, _, ym in miss:
        out[s].append(ym)
    return out


async def latest_funding_month(http: PublicHttpClient, base: str, sym: str, now_ms: int, lookback_months: int = 3) -> str:
    """Newest month whose settled-funding archive is published (the current month never is)."""
    dt = datetime.fromtimestamp(now_ms / 1000, UTC)
    ym = f"{dt.year:04d}-{dt.month:02d}"
    for _ in range(lookback_months):
        ym = _add_months(ym, -1)
        url = f"{base}/{SERIES_PATHS['funding'].format(sym=sym, ym=ym)}"
        if await http.get_bytes(url) is not None:
            return ym
    raise RuntimeError("no recent funding archive found")


# ---- quarterly (dated) futures -----------------------------------------------------------------


def quarterly_expiry_ms(year: int, month: int) -> int:
    """Last Friday of the month, 08:00 UTC (Binance USDⓈ-M quarterly delivery)."""
    last_day = calendar.monthrange(year, month)[1]
    d = datetime(year, month, last_day, DELIVERY_HOUR_UTC, tzinfo=UTC)
    while d.weekday() != calendar.FRIDAY:
        d = d.replace(day=d.day - 1)
    return int(d.timestamp() * 1000)


def quarterly_contracts(sym: str, first_ym: str, last_ym: str) -> list[tuple[str, int]]:
    """(contract symbol, delivery ms) for every quarter-end month in [first_ym, last_ym]."""
    out = []
    for ym in month_range(first_ym, last_ym):
        y, m = map(int, ym.split("-"))
        if m in QUARTER_MONTHS:
            exp = quarterly_expiry_ms(y, m)
            out.append((f"{sym}_{datetime.fromtimestamp(exp / 1000, UTC).strftime('%y%m%d')}", exp))
    return out


async def download_contracts(http: PublicHttpClient, base: str, sym: str, first_ym: str, last_ym: str, cache_dir: Path) -> list[tuple[str, int]]:
    """Fetch klines (+mark) for each quarterly contract's possible trading months.
    Returns the contracts that have any published klines."""
    contracts = quarterly_contracts(sym, first_ym, _add_months(last_ym, CONTRACT_LISTING_LOOKBACK_MONTHS))
    jobs = []
    for c, exp in contracts:
        exp_ym = datetime.fromtimestamp(exp / 1000, UTC).strftime("%Y-%m")
        for ym in month_range(_add_months(exp_ym, -CONTRACT_LISTING_LOOKBACK_MONTHS), min(exp_ym, last_ym)):
            if ym >= first_ym:
                jobs += [(s, c, ym) for s in CONTRACT_SERIES]
    await download_jobs(http, base, jobs, cache_dir)
    return [(c, exp) for c, exp in contracts if (cache_dir / c / "perp").exists() and any((cache_dir / c / "perp").glob("*.npz"))]


@dataclass
class ContractSeries:
    """One dated future on the shared 1-minute grid, stored only over its life [start, end)."""

    contract: str
    expiry_ms: int
    start_idx: int
    end_idx: int
    o: np.ndarray
    h: np.ndarray
    lo: np.ndarray
    c: np.ndarray
    mark_c: np.ndarray
    mark_h: np.ndarray

    def get(self, arr: np.ndarray, i: int) -> float | None:
        if not (self.start_idx <= i < self.end_idx):
            return None
        v = arr[i - self.start_idx]
        return float(v) if np.isfinite(v) else None


def load_contract(cache_dir: Path, contract: str, expiry_ms: int, t0: int, n: int) -> ContractSeries | None:
    files = sorted((cache_dir / contract / "perp").glob("*.npz"))
    if not files:
        return None
    parts = [np.load(f) for f in files]
    t = np.concatenate([p["t"] for p in parts])
    keep = t < expiry_ms  # after delivery the archive is meaningless
    if not keep.any():
        return None
    first = int((t[keep].min() - t0) // MS_PER_MIN)
    last = int((t[keep].max() - t0) // MS_PER_MIN) + 1
    start, end = max(first, 0), min(last, n)
    if end <= start:
        return None
    size = end - start
    arrs = {k: np.full(size, np.nan) for k in ("o", "h", "lo", "c", "mark_c", "mark_h", "n")}
    for p in parts:
        ix = (p["t"] - t0) // MS_PER_MIN - start
        ok = (ix >= 0) & (ix < size) & (p["t"] < expiry_ms)
        for src, dst in (("open", "o"), ("high", "h"), ("low", "lo"), ("close", "c"), ("count", "n")):
            arrs[dst][ix[ok]] = p[src][ok]
    for f in sorted((cache_dir / contract / "mark").glob("*.npz")):
        p = np.load(f)
        ix = (p["t"] - t0) // MS_PER_MIN - start
        ok = (ix >= 0) & (ix < size) & (p["t"] < expiry_ms)
        arrs["mark_c"][ix[ok]] = p["close"][ok]
        arrs["mark_h"][ix[ok]] = p["high"][ok]
    frozen = arrs["n"] == 0
    for k in ("o", "h", "lo", "c"):
        arrs[k][frozen] = np.nan
    return ContractSeries(contract, expiry_ms, start, end, arrs["o"], arrs["h"], arrs["lo"], arrs["c"], arrs["mark_c"], arrs["mark_h"])


@dataclass
class HistoricalData:
    """All series of one symbol on one 1-minute grid (NaN where an archive has no bar)."""

    t0: int  # ms of grid index 0
    n: int
    spot_o: np.ndarray
    spot_c: np.ndarray
    perp_o: np.ndarray
    perp_h: np.ndarray
    perp_l: np.ndarray
    perp_c: np.ndarray
    mark_o: np.ndarray
    mark_h: np.ndarray
    mark_c: np.ndarray
    prem_c: np.ndarray
    funding_t: np.ndarray  # settlement timestamps (ms)
    funding_rate: np.ndarray
    funding_interval_h: np.ndarray
    zero_trade_minutes: int = 0
    symbol: str = ""

    def idx(self, ts_ms: int) -> int:
        return (ts_ms - self.t0) // MS_PER_MIN

    def time(self, i: int) -> int:
        return self.t0 + i * MS_PER_MIN

    @classmethod
    def load(cls, cache_dir: Path, months: list[str], symbol: str = "BTCUSDT") -> "HistoricalData":
        base = Path(cache_dir) / symbol
        first = datetime.strptime(months[0] + "-01", "%Y-%m-%d").replace(tzinfo=UTC)
        y, m = map(int, _add_months(months[-1], 1).split("-"))
        end = datetime(y, m, 1, tzinfo=UTC)
        t0 = int(first.timestamp() * 1000)
        n = int((end.timestamp() * 1000 - t0) // MS_PER_MIN)
        names = ("spot_o", "spot_c", "perp_o", "perp_h", "perp_l", "perp_c", "mark_o", "mark_h", "mark_c", "prem_c", "spot_n", "perp_n")
        grid = {k: np.full(n, np.nan) for k in names}
        target = {
            "spot": {"open": "spot_o", "close": "spot_c", "count": "spot_n"},
            "perp": {"open": "perp_o", "high": "perp_h", "low": "perp_l", "close": "perp_c", "count": "perp_n"},
            "mark": {"open": "mark_o", "high": "mark_h", "close": "mark_c"},
            "premium": {"close": "prem_c"},
        }
        ft, fr, fi = [], [], []
        halted = 0
        for ym in months:
            for series, mapping in target.items():
                path = base / series / f"{ym}.npz"
                if not path.exists():
                    continue
                d = np.load(path)
                ix = (d["t"] - t0) // MS_PER_MIN
                ok = (ix >= 0) & (ix < n)
                for src, dst in mapping.items():
                    if src in d.files:
                        grid[dst][ix[ok]] = d[src][ok]
            fpath = base / "funding" / f"{ym}.npz"
            if fpath.exists():
                d = np.load(fpath)
                ft.append(d["t"])
                fr.append(d["rate"])
                fi.append(d["interval_h"])
        # A minute with zero trades is a halted/frozen market (e.g. BTC spot froze on
        # 2021-01-11 08:02-08:09 while the perp moved 3%): treat it as missing
        # data, exactly as the live stale-data guard would.
        for leg, cols in (("spot", ("spot_o", "spot_c")), ("perp", ("perp_o", "perp_h", "perp_l", "perp_c"))):
            frozen = grid[f"{leg}_n"] == 0
            halted += int(frozen.sum())
            for c in cols:
                grid[c][frozen] = np.nan
        del grid["spot_n"], grid["perp_n"]
        funding_t = np.concatenate(ft) if ft else np.array([], dtype=np.int64)
        order = np.argsort(funding_t)
        return cls(
            t0=t0,
            n=n,
            funding_t=funding_t[order],
            funding_rate=(np.concatenate(fr) if fr else np.array([]))[order],
            funding_interval_h=(np.concatenate(fi) if fi else np.array([]))[order],
            zero_trade_minutes=halted,
            symbol=symbol,
            **grid,
        )

    @property
    def end_ms(self) -> int:
        return self.time(self.n)


MS_PER_8H = 8 * MS_PER_H
