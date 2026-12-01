"""Public data for the ETF portfolio bot, as monthly AUD total returns.

Sources (public, GET only, through the endpoint guard):
- Yahoo Finance chart API: daily closes, dividend-adjusted closes and
  distributions for the ASX ETFs (VAS, VGS, VAF, AAA) and for the stand-ins used
  before those ETFs existed: the All Ordinaries price index (^AORD), iShares MSCI
  Australia (EWA, USD) and Vanguard's S&P 500, Europe and Pacific index funds (USD).
- RBA statistical tables: 3-month bank bills (F1.1), government bond yields
  (daily from 1995, so month-end values; before 1995 only monthly averages exist,
  which smooth and delay bond moves by about half a month) and month-end AUD/USD
  (F11 and its historical file).

Each sleeve's monthly return comes from its real ETF whenever the ETF has both
month-ends, otherwise from the documented stand-in; every month records its source.
Return i is the move from month-end i-1 to month-end i.
"""

from __future__ import annotations

import asyncio
import csv
import io
import json
import math
import time
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any

import numpy as np

from carrybot.config import PCT, Config
from carrybot.net.http import PublicHttpClient

YAHOO_CHART = "https://query1.finance.yahoo.com/v8/finance/chart/"
RBA_TABLES = "https://www.rba.gov.au/statistics/tables/"
RBA_FILES = {
    "f1.1": "csv/f1.1-data.csv",  # money market rates, monthly, 1969-
    "f2.1": "csv/f2.1-data.csv",  # government bond yields, monthly AVERAGES, 2013-
    "f2hist": "xls-hist/f02histhist.xls",  # government bond yields, monthly averages, 1969-2013
    "f2d": "csv/f2-data.csv",  # government bond yields, DAILY, 2013-
    "f2dhist": "xls-hist/f02dhist.xls",  # government bond yields, daily, 1995-2013
    "f11": "csv/f11-data.csv",  # exchange rates, month-end, 2010-
    "f11hist": "xls-hist/f11hist-1969-2009.xls",  # exchange rates, month-end, 1969-2009
}
BAB_3M = "FIRMMBAB90"
BOND_IDS = {5: "FCMYGBAG5", 10: "FCMYGBAG10", 3: "FCMYGBAG3", 2: "FCMYGBAG2"}  # monthly averages
BOND_DAILY_IDS = {m: sid + "D" for m, sid in BOND_IDS.items()}  # daily: the last day of a month is its month-end
AUDUSD = "FXRUSD"
MONTHS_PER_YEAR = 12
COUPONS_PER_YEAR = 2  # Australian government bonds pay semi-annually
SLEEVES = ("aus", "glob", "bond", "cash")


def month_key(d: date) -> str:
    return f"{d.year:04d}-{d.month:02d}"


def month_range(first: str, last: str) -> list[str]:
    y, m = map(int, first.split("-"))
    ly, lm = map(int, last.split("-"))
    out = []
    while (y, m) <= (ly, lm):
        out.append(f"{y:04d}-{m:02d}")
        y, m = (y + 1, 1) if m == MONTHS_PER_YEAR else (y, m + 1)
    return out


# ---- downloads (cached) ---------------------------------------------------------------------------------
def _fresh(path: Path, max_age_h: float) -> bool:
    return path.exists() and (time.time() - path.stat().st_mtime) < max_age_h * 3600


async def fetch_yahoo(http: PublicHttpClient, symbol: str, cache_dir: Path, max_age_h: float, offline: bool = False,
                      period1: int = 0) -> dict[str, Any]:
    path = cache_dir / "yahoo" / f"{symbol.replace('^', '_')}.json"
    if offline or _fresh(path, max_age_h):
        if path.exists():
            return json.loads(path.read_text())
        if offline:
            raise FileNotFoundError(f"no cached data for {symbol} at {path}")
    params = {"period1": period1, "period2": int(time.time()), "interval": "1d", "events": "div,splits", "includeAdjustedClose": "true"}
    raw = await http.get_json(YAHOO_CHART + symbol, params)
    if not raw.get("chart", {}).get("result"):
        raise ValueError(f"Yahoo returned no data for {symbol}: {str(raw)[:200]}")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(raw))
    return raw


async def fetch_rba(http: PublicHttpClient, key: str, cache_dir: Path, max_age_h: float, offline: bool = False) -> bytes:
    rel = RBA_FILES[key]
    path = cache_dir / "rba" / Path(rel).name
    if offline or _fresh(path, max_age_h):
        if path.exists():
            return path.read_bytes()
        if offline:
            raise FileNotFoundError(f"no cached RBA table at {path}")
    blob = await http.get_bytes(RBA_TABLES + rel)
    if not blob:
        raise ValueError(f"RBA table {rel} not available")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(blob)
    return blob


# ---- parsers --------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class DailySeries:
    symbol: str
    dates: list[date]
    close: list[float]
    adjclose: list[float]  # dividend-adjusted: ratios are total returns
    dividends: list[tuple[date, float]]  # (ex-date, amount per unit)


def exchange_tz(meta: dict[str, Any]) -> tzinfo:
    """Yahoo stamps daily bars at the market open in UTC: for the ASX that is the PREVIOUS
    UTC day during daylight saving, so dates must be read in the exchange's own time zone."""
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(meta["exchangeTimezoneName"])
    except Exception:  # noqa: BLE001 - no tz database: fall back to the current UTC offset
        return timezone(timedelta(seconds=int(meta.get("gmtoffset") or 0)))


def parse_yahoo(raw: dict[str, Any]) -> DailySeries:
    r = raw["chart"]["result"][0]
    tz = exchange_tz(r.get("meta") or {})
    ts = r.get("timestamp") or []
    q = r["indicators"]["quote"][0]
    adj = (r["indicators"].get("adjclose") or [{}])[0].get("adjclose") or q["close"]
    dates, close, adjc = [], [], []
    for t, c, a in zip(ts, q["close"], adj, strict=False):
        if c is None or a is None or not (c > 0 and a > 0):
            continue  # holiday rows and bad ticks
        dates.append(datetime.fromtimestamp(t, tz).date())
        close.append(float(c))
        adjc.append(float(a))
    divs = sorted((datetime.fromtimestamp(int(v["date"]), tz).date(), float(v["amount"]))
                  for v in (r.get("events", {}).get("dividends") or {}).values())
    return DailySeries(r["meta"]["symbol"], dates, close, adjc, divs)


def month_end(dates: list[date], values: list[float]) -> dict[str, float]:
    """Last value of each calendar month."""
    out: dict[str, float] = {}
    for d, v in zip(dates, values, strict=True):
        out[month_key(d)] = v
    return out


def _parse_rba_date(s: str) -> date | None:
    for fmt in ("%d/%m/%Y", "%d-%b-%Y"):
        try:
            return datetime.strptime(s.strip(), fmt).date()
        except ValueError:
            continue
    return None


def parse_rba_csv(blob: bytes, series_id: str) -> dict[str, float]:
    rows = list(csv.reader(io.StringIO(blob.decode("utf-8-sig", errors="replace"))))
    ids = next((r for r in rows if r and r[0].strip() == "Series ID"), None)
    if ids is None or series_id not in ids:
        raise ValueError(f"series {series_id} not found in RBA table")
    col = ids.index(series_id)
    out = {}
    for r in rows:
        if not r or len(r) <= col:
            continue
        d = _parse_rba_date(r[0])
        if d is not None and r[col].strip():
            out[month_key(d)] = float(r[col])
    return out


def parse_rba_rows(rows: list[list[Any]], series_id: str, to_date) -> dict[str, float]:
    """RBA historical spreadsheets: a 'Series ID' (or 'Mnemonic') row names the columns,
    data rows start with a date. `to_date` converts the first cell (Excel serial) to a date."""
    ids = next((r for r in rows if r and str(r[0]).strip() in ("Series ID", "Mnemonic")), None)
    if ids is None or series_id not in ids:
        raise ValueError(f"series {series_id} not found in RBA spreadsheet")
    col = ids.index(series_id)
    out = {}
    for r in rows:
        if len(r) <= col or not isinstance(r[0], (int, float)) or r[col] in ("", None):
            continue
        try:
            out[month_key(to_date(r[0]))] = float(r[col])
        except (TypeError, ValueError):
            continue
    return out


def parse_rba_xls(blob: bytes, series_id: str) -> dict[str, float]:
    import xlrd

    book = xlrd.open_workbook(file_contents=blob)
    sheet = book.sheet_by_index(0)
    rows = [sheet.row_values(i) for i in range(sheet.nrows)]
    return parse_rba_rows(rows, series_id, lambda v: xlrd.xldate_as_datetime(v, book.datemode).date())


# ---- return construction ----------------------------------------------------------------------------------
def par_bond_price(coupon_pct: float, yield_pct: float, years: float) -> float:
    """Price (per 1 face) of a bond paying `coupon_pct` semi-annually, `years` to maturity, at `yield_pct`."""
    c, y, n = coupon_pct / PCT / COUPONS_PER_YEAR, yield_pct / PCT / COUPONS_PER_YEAR, years * COUPONS_PER_YEAR
    if abs(y) < 1e-12:
        return c * n + 1.0
    disc = (1.0 + y) ** (-n)
    return c * (1.0 - disc) / y + disc


def bond_month_return(y_prev: float, y_now: float, maturity_years: float) -> float:
    """Constant-maturity bond: buy a par bond at last month's yield, hold one month
    (coupon accrues), value it at this month's yield with one month less to run."""
    return par_bond_price(y_prev, y_now, maturity_years - 1.0 / MONTHS_PER_YEAR) - 1.0 + y_prev / PCT / MONTHS_PER_YEAR


def returns_from_levels(levels: dict[str, float], months: list[str]) -> np.ndarray:
    out = np.full(len(months), np.nan)
    for i in range(1, len(months)):
        a, b = levels.get(months[i - 1]), levels.get(months[i])
        if a and b:
            out[i] = b / a - 1.0
    return out


def to_aud(usd_ret: np.ndarray, audusd: dict[str, float], months: list[str]) -> np.ndarray:
    """USD return -> AUD return for an unhedged holding: (1+r) x (AUDUSD_prev / AUDUSD_now) - 1."""
    out = np.full(len(months), np.nan)
    for i in range(1, len(months)):
        a, b = audusd.get(months[i - 1]), audusd.get(months[i])
        if a and b and not math.isnan(usd_ret[i]):
            out[i] = (1.0 + usd_ret[i]) * a / b - 1.0
    return out


@dataclass
class Dataset:
    months: list[str]
    ret: dict[str, np.ndarray]  # monthly AUD total returns per sleeve (net of fees)
    bench: np.ndarray  # cash benchmark: 3-month bank bills, no fee
    source: dict[str, list[str]]  # provenance per sleeve per month
    etf: dict[str, DailySeries]  # the real ETFs (for the paper trader and checks)
    checks: list[dict[str, Any]] = field(default_factory=list)  # proxy vs ETF tracking over the overlap
    first_valid: int = 0  # first month with every sleeve and the benchmark available
    latest: dict[str, Any] = field(default_factory=dict)  # today's starting point: bill and bond yields (%)

    def index(self, month: str) -> int:
        return self.months.index(month)


def _track(name: str, proxy: np.ndarray, actual: np.ndarray) -> dict[str, Any]:
    ok = ~np.isnan(proxy) & ~np.isnan(actual)
    n = int(ok.sum())
    if n < MONTHS_PER_YEAR:
        return {"check": name, "months": n}
    p, a = proxy[ok], actual[ok]
    ann = lambda x: (np.prod(1.0 + x) ** (MONTHS_PER_YEAR / len(x)) - 1.0) * PCT  # noqa: E731
    return {"check": name, "months": n, "proxy_ann_pct": ann(p), "etf_ann_pct": ann(a), "diff_pct": ann(p) - ann(a),
            "correlation": float(np.corrcoef(p, a)[0, 1]) if np.std(p) > 0 and np.std(a) > 0 else float("nan"), "tracking_error_pct": float(np.std(p - a) * math.sqrt(MONTHS_PER_YEAR) * PCT)}


def build_dataset(cfg: Config, yahoo: dict[str, dict[str, Any]], rba: dict[str, bytes], last_month: str | None = None) -> Dataset:
    pc = cfg.portfolio
    bt = pc.backtest
    px = pc.proxies
    series = {sym: parse_yahoo(raw) for sym, raw in yahoo.items()}
    bab = parse_rba_csv(rba["f1.1"], BAB_3M)
    audusd = {**parse_rba_xls(rba["f11hist"], AUDUSD), **parse_rba_csv(rba["f11"], AUDUSD)}
    yields, month_end_from = {}, None
    for m in bt.bond_proxy_maturities_years:
        avg = {**parse_rba_xls(rba["f2hist"], BOND_IDS[int(m)]), **parse_rba_csv(rba["f2.1"], BOND_IDS[int(m)])}
        daily = {**parse_rba_xls(rba["f2dhist"], BOND_DAILY_IDS[int(m)]), **parse_rba_csv(rba["f2d"], BOND_DAILY_IDS[int(m)])}
        yields[m] = {**avg, **daily}  # month-end (last daily value) wherever daily data exists
        month_end_from = max(month_end_from or "", min(daily))

    today = month_key(datetime.now(UTC).date())
    y, mth = map(int, today.split("-"))
    last_complete = f"{y - 1:04d}-12" if mth == 1 else f"{y:04d}-{mth - 1:02d}"  # never the month in progress
    sources_last = [max(bab), max(audusd), *(max(v) for v in yields.values()), *(max(month_end(s.dates, s.adjclose)) for s in series.values())]
    last = min(last_month or last_complete, last_complete, min(sources_last))
    first = min(month_end(series[px["aus_index"]].dates, series[px["aus_index"]].close))
    months = month_range(first, last)
    n = len(months)

    def tr(sym: str, use_adj: bool = True) -> np.ndarray:
        s = series[sym]
        return returns_from_levels(month_end(s.dates, s.adjclose if use_adj else s.close), months)

    ret: dict[str, np.ndarray] = {}
    source: dict[str, list[str]] = {}

    # Australian shares: VAS; before it EWA (MSCI Australia, USD -> AUD); before that All Ords price + dividend yield.
    etf = tr(pc.sleeves["aus"].ticker)
    ewa = to_aud(tr(px["aus_fund"]), audusd, months)
    aord = tr(px["aus_index"], use_adj=False) + (bt.aus_proxy_dividend_yield_pct - pc.sleeves["aus"].mer_pct) / PCT / MONTHS_PER_YEAR
    ret["aus"], source["aus"] = _splice([(etf, f"{pc.sleeves['aus'].ticker}"), (ewa, f"{px['aus_fund']} (MSCI Australia, USD->AUD)"),
                                         (aord, f"{px['aus_index']} price + {bt.aus_proxy_dividend_yield_pct:g}% dividends")], n)
    checks = [_track(f"aus: {px['aus_fund']} in AUD vs {pc.sleeves['aus'].ticker}", ewa, etf),
              _track(f"aus: {px['aus_index']} + dividends vs {px['aus_fund']} in AUD", aord, ewa)]

    # Global shares: VGS; before it a US/Europe/Pacific blend (USD -> AUD); before 1990 US only.
    etf = tr(pc.sleeves["glob"].ticker)
    us, eu, pa = tr(px["us"]), tr(px["europe"]), tr(px["pacific"])
    w = {k: v / PCT for k, v in bt.global_proxy_weights.items()}
    blend_usd = w["us"] * us + w["europe"] * eu + w["pacific"] * pa
    blend = to_aud(blend_usd, audusd, months)
    us_only = to_aud(us, audusd, months)
    ret["glob"], source["glob"] = _splice([(etf, pc.sleeves["glob"].ticker),
                                           (blend, f"{px['us']}/{px['europe']}/{px['pacific']} blend (USD->AUD)"),
                                           (us_only, f"{px['us']} (USD->AUD)")], n)
    checks.append(_track(f"glob: blend in AUD vs {pc.sleeves['glob'].ticker}", blend, etf))

    # Australian bonds: VAF; before it constant-maturity government bonds rebuilt from RBA yields.
    etf = tr(pc.sleeves["bond"].ticker)
    synth = np.full(n, np.nan)
    for i in range(1, n):
        parts = []
        for mat, ys in yields.items():
            a, b = ys.get(months[i - 1]), ys.get(months[i])
            if a is None or b is None:
                break
            parts.append(bond_month_return(a, b, mat))
        if len(parts) == len(yields):
            synth[i] = sum(parts) / len(parts) - pc.sleeves["bond"].mer_pct / PCT / MONTHS_PER_YEAR
    mats = "/".join(f"{m:g}" for m in bt.bond_proxy_maturities_years)
    smoothed = np.where(np.array([mo <= month_end_from for mo in months]), synth, np.nan)  # uses monthly averages
    exact = np.where(np.array([mo > month_end_from for mo in months]), synth, np.nan)
    ret["bond"], source["bond"] = _splice([(etf, pc.sleeves["bond"].ticker),
                                           (exact, f"RBA {mats}-year government yields, month-end (rebuilt)"),
                                           (smoothed, f"RBA {mats}-year government yields, monthly averages (rebuilt)")], n)
    checks.append(_track(f"bond: rebuilt from RBA yields vs {pc.sleeves['bond'].ticker}", synth, etf))

    # Cash: AAA; before it 3-month bank bills less AAA's fee. Benchmark: bank bills, no fee.
    bench = np.full(n, np.nan)
    for i in range(1, n):
        r = bab.get(months[i - 1])
        if r is not None:
            bench[i] = r / PCT / MONTHS_PER_YEAR
    etf = tr(pc.sleeves["cash"].ticker)
    bills = bench - pc.sleeves["cash"].mer_pct / PCT / MONTHS_PER_YEAR
    ret["cash"], source["cash"] = _splice([(etf, pc.sleeves["cash"].ticker), (bills, "RBA 3-month bank bills less fee")], n)
    checks.append(_track(f"cash: bank bills less fee vs {pc.sleeves['cash'].ticker}", bills, etf))

    ok = ~np.isnan(bench)
    for s in SLEEVES:
        ok &= ~np.isnan(ret[s])
    ok[0] = False
    first_valid = int(np.argmax(ok))
    if not ok[first_valid:].all():
        gaps = [months[i] for i in range(first_valid, n) if not ok[i]]
        raise ValueError(f"missing data after {months[first_valid]}: {gaps[:12]}")
    etfs = {s: series[pc.sleeves[s].ticker] for s in SLEEVES}
    latest = {"bills_month": max(bab), "bills_3m": bab[max(bab)],
              **{f"bond_{m:g}y": yields[m][max(yields[m])] for m in bt.bond_proxy_maturities_years}, "bonds_month": max(yields[bt.bond_proxy_maturities_years[0]])}
    return Dataset(months, ret, bench, source, etfs, checks, first_valid, latest)


def _splice(candidates: list[tuple[np.ndarray, str]], n: int) -> tuple[np.ndarray, list[str]]:
    """First candidate with a value wins, month by month (the real ETF first)."""
    out, src = np.full(n, np.nan), [""] * n
    for i in range(n):
        for arr, name in candidates:
            if not math.isnan(arr[i]):
                out[i], src[i] = arr[i], name
                break
    return out, src


def yahoo_symbols(cfg: Config) -> list[str]:
    pc = cfg.portfolio
    return [pc.sleeves[s].ticker for s in SLEEVES] + list(pc.proxies.values())


async def load_dataset(cfg: Config, offline: bool = False) -> Dataset:
    bt = cfg.portfolio.backtest
    cache = Path(bt.cache_dir)
    http = PublicHttpClient(cfg.feeds.rest_timeout_s * 6)
    try:
        syms = yahoo_symbols(cfg)
        raws = await asyncio.gather(*(fetch_yahoo(http, s, cache, bt.refresh_hours, offline) for s in syms))
        rba = {k: await fetch_rba(http, k, cache, bt.refresh_hours, offline) for k in RBA_FILES}
    finally:
        await http.aclose()
    return build_dataset(cfg, dict(zip(syms, raws, strict=True)), rba, bt.end_month)
