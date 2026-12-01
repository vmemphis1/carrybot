"""`carrybot monitor`: a read-only funding monitor.

Every poll, for each watched symbol, it reads PUBLIC market data (predicted and
settled funding, live order books, quarterly futures, AUD/USDT quotes) and asks
two questions with the bot's own logic:

  carry  Would the strategy's entry rule (`decide`) enter now, and what is the
         conservative funding yield ON CAPITAL after the round trip's costs
         (amortised over the holding period), compared with AUD cash?
  basis  For each listed USDⓈ-M quarterly: what yield on capital does buying spot
         and shorting it to delivery lock in after costs (idea 1's `choose`)?

It alerts only when the excess over cash stays above `monitor.alert_margin_over_cash_pct`
for `alert_sustain_hours`, and clears with hysteresis. It never trades, not even on
paper: it is a "look now" signal, not a trading system.
"""

from __future__ import annotations

import asyncio
import csv
import json
import logging
import statistics
import subprocess
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any

from carrybot.adapters.base import DepthSnapshotMsg
from carrybot.adapters.binance import PERP_DEPTH, PERP_EXCHANGE_INFO, BinanceAdapter, infer_funding_interval_ms, parse_depth_snapshot, parse_perp_filters
from carrybot.config import PCT, Config, MonitorCfg, apply_profile, with_overrides
from carrybot.costs.fx import aud_to_usdt, usdt_to_aud
from carrybot.costs.model import CostModel, round_down, spot_net_received, target_perp_qty
from carrybot.fx.providers import combine_quotes, make_providers
from carrybot.models import BookSnapshot, FxQuote, InstrumentRules, Market, Side
from carrybot.net.http import PublicHttpClient
from carrybot.strategy.basis import BasisOption, choose
from carrybot.strategy.carry import Action, DecisionInputs, decide
from carrybot.timeutil import DAYS_PER_YEAR, MS_PER_DAY, MS_PER_H, MS_PER_MIN, fmt_utc, local_ms

log = logging.getLogger("carrybot.monitor")

QUARTERLY_TYPES = ("CURRENT_QUARTER", "NEXT_QUARTER")
RULES_CACHE_MS = MS_PER_DAY  # exchange rules change rarely; refresh daily
GAP_FACTOR = 2  # a polling gap longer than this many intervals restarts the sustain clock
ALERT_COMMAND_TIMEOUT_S = 30


# ---- what one poll produces ------------------------------------------------------------------------
@dataclass(frozen=True)
class Signal:
    ts_ms: int
    profile: str
    symbol: str
    module: str  # "carry" or "basis"
    instrument: str  # perp symbol or quarterly contract
    rate_now_pct: float | None  # carry: predicted funding per interval; basis: premium over spot
    rate_now_annual_pct: float | None  # on notional: carry = predicted x intervals/yr; basis = premium x 365/days
    trailing_annual_pct: float | None  # carry: mean of the last N settled rates, annualised
    conservative_annual_pct: float | None  # carry: the entry estimator (min(predicted, trailing) x haircut), annualised
    yield_on_capital_pct: float | None  # after costs, per year, on the whole capital
    cash_pct: float
    excess_pct: float | None  # yield_on_capital - cash
    would_enter: bool
    reason: str
    horizon_days: float  # carry: holding period; basis: days to delivery
    expected_net_aud: float | None  # over the horizon, after every cost
    cash_aud: float  # the same capital in cash over the horizon
    capital_aud: float
    notional_usdt: float
    costs_usdt: float  # round trip (+ AUD conversions when enabled)
    fx_mid: float
    error: str = ""

    @property
    def key(self) -> str:
        return f"{self.profile}:{self.module}"


def _cash_aud(capital_aud: float, cash_pct: float, days: float) -> float:
    return capital_aud * cash_pct / PCT * days / DAYS_PER_YEAR


def conversion_round_trip_aud(capital_aud: float, quote: FxQuote, cfg: Config) -> float:
    """AUD lost converting the capital to USDT and straight back at the live quote."""
    there = aud_to_usdt(capital_aud, quote, cfg.fx)
    back = usdt_to_aud(there.amount_out, quote, cfg.fx)
    return capital_aud - back.amount_out


def evaluate_carry(cfg: Config, profile: str, ts_ms: int, predicted: float, trailing: list[float], interval_ms: int,
                   notional_usdt: float, round_trip_usdt: float, exit_usdt: float, capital_usdt: float,
                   capital_aud: float, fx_mid: float, cash_pct: float) -> Signal:
    """The strategy's own entry rule, plus the same numbers as a yield on capital.

    `round_trip_usdt` includes any AUD conversion costs, so the verdict matches the
    backtest's idle-AUD rule when conversions are priced in. Costs are amortised
    over `monitor.cost_amortisation_days` (default: the entry rule's holding period)."""
    s = cfg.strategy
    amortise_days = cfg.monitor.cost_amortisation_days or s.holding_period_days
    d = decide(DecisionInputs(funding_time_ms=ts_ms, interval_ms=interval_ms, predicted_rate=predicted, trailing_rates=trailing,
                              in_position=False, intervals_held=0, intervals_since_exit=None, consecutive_negative_before=0,
                              notional_usdt=notional_usdt, round_trip_cost_usdt=round_trip_usdt, exit_cost_usdt=exit_usdt), s)
    per_year = DAYS_PER_YEAR * MS_PER_DAY / interval_ms
    r = d.rates
    yld = None
    if r.conservative is not None and capital_usdt > 0:
        yld = (r.conservative * per_year * notional_usdt - round_trip_usdt * DAYS_PER_YEAR / amortise_days) / capital_usdt * PCT
    net = d.predicted_net_horizon_usdt
    return Signal(
        ts_ms=ts_ms, profile=profile, symbol=cfg.exchange.binance.perp_symbol, module="carry", instrument=cfg.exchange.binance.perp_symbol,
        rate_now_pct=predicted * PCT, rate_now_annual_pct=predicted * per_year * PCT,
        trailing_annual_pct=r.trailing_mean * per_year * PCT if r.trailing_mean is not None else None,
        conservative_annual_pct=r.conservative * per_year * PCT if r.conservative is not None else None,
        yield_on_capital_pct=yld, cash_pct=cash_pct, excess_pct=yld - cash_pct if yld is not None else None,
        would_enter=d.action is Action.ENTER, reason=d.reason, horizon_days=s.holding_period_days,
        expected_net_aud=net * fx_mid if net is not None else None, cash_aud=_cash_aud(capital_aud, cash_pct, s.holding_period_days),
        capital_aud=capital_aud, notional_usdt=notional_usdt, costs_usdt=round_trip_usdt, fx_mid=fx_mid,
    )


def evaluate_basis(cfg: Config, profile: str, ts_ms: int, options: list[BasisOption], capital_aud: float, fx_mid: float,
                   cash_pct: float) -> Signal | None:
    """Best listed quarterly by locked-in yield on capital; `would_enter` uses idea 1's own hurdle."""
    eligible = [o for o in options if o.days_to_expiry >= cfg.basis.min_days_to_expiry and o.qty > 0]
    if not eligible:
        return None
    best = max(eligible, key=lambda o: o.annual_yield_pct)
    chosen, reason = choose(options, cash_pct, cfg.basis)
    return Signal(
        ts_ms=ts_ms, profile=profile, symbol=cfg.exchange.binance.perp_symbol, module="basis", instrument=best.contract,
        rate_now_pct=best.basis_pct, rate_now_annual_pct=best.basis_pct * DAYS_PER_YEAR / best.days_to_expiry,
        trailing_annual_pct=None, conservative_annual_pct=None, yield_on_capital_pct=best.annual_yield_pct, cash_pct=cash_pct,
        excess_pct=best.annual_yield_pct - cash_pct, would_enter=chosen is not None, reason=reason, horizon_days=best.days_to_expiry,
        expected_net_aud=best.net_usdt * fx_mid, cash_aud=_cash_aud(capital_aud, cash_pct, best.days_to_expiry), capital_aud=capital_aud,
        notional_usdt=best.qty * best.spot, costs_usdt=best.cost_usdt, fx_mid=fx_mid,
    )


def basis_option(cfg: Config, cost_model: CostModel, rules: InstrumentRules, contract: str, expiry_ms: int, now_ms: int,
                 spot: BookSnapshot, fut: BookSnapshot, capital_usdt: float, extra_cost_usdt: float) -> BasisOption:
    """Same arithmetic as the backtest's basis module, on live books: entry legs,
    settlement fee at the futures taker rate, selling the spot after delivery."""
    f, s = fut.mid, spot.mid
    qty = target_perp_qty(capital_usdt, f, cfg.position, cfg.fees, rules)
    days = (expiry_ms - now_ms) / MS_PER_DAY
    if qty <= 0:
        return BasisOption(contract, expiry_ms, days, s, f, 0.0, 0.0, 0.0, capital_usdt)
    entry, spot_buy = cost_model.entry_estimate(spot, fut, qty, rules)
    settle_fee = qty * f * cfg.fees.perp_taker_fee_pct / PCT
    sale = cost_model.estimate_leg(spot, Side.SELL, round_down(spot_net_received(spot_buy, cfg.fees), rules.spot_qty_step)).total_usdt
    return BasisOption(contract, expiry_ms, days, s, f, qty, qty * (f - s), entry.total_usdt + settle_fee + sale + extra_cost_usdt, capital_usdt)


# ---- alerts --------------------------------------------------------------------------------------------
@dataclass
class AlertState:
    above_since_ms: int | None = None
    active: bool = False
    last_alert_ms: int | None = None
    last_seen_ms: int | None = None


class AlertTracker:
    """Alert when the excess over cash has stayed >= the margin for the sustain time;
    clear once it falls `clear_hysteresis_pct` below the margin; optional reminders."""

    def __init__(self, cfg: MonitorCfg, states: dict[str, AlertState] | None = None):
        self.cfg = cfg
        self.states: dict[str, AlertState] = states or {}

    def update(self, key: str, excess_pct: float | None, now_ms: int) -> str | None:
        c = self.cfg
        st = self.states.setdefault(key, AlertState())
        if st.last_seen_ms is not None and now_ms - st.last_seen_ms > GAP_FACTOR * c.poll_interval_minutes * MS_PER_MIN:
            st.above_since_ms = None  # not observed continuously: restart the sustain clock
        st.last_seen_ms = now_ms
        if excess_pct is None:
            st.above_since_ms = None  # no evaluation (missing data) cannot count towards "sustained"
            return None
        if excess_pct >= c.alert_margin_over_cash_pct:
            st.above_since_ms = st.above_since_ms if st.above_since_ms is not None else now_ms
            if not st.active and now_ms - st.above_since_ms >= c.alert_sustain_hours * MS_PER_H:
                st.active, st.last_alert_ms = True, now_ms
                return "alert"
            if st.active and c.reminder_hours > 0 and now_ms - (st.last_alert_ms or now_ms) >= c.reminder_hours * MS_PER_H:
                st.last_alert_ms = now_ms
                return "reminder"
            return None
        st.above_since_ms = None
        if st.active and excess_pct < c.alert_margin_over_cash_pct - c.clear_hysteresis_pct:
            st.active = False
            return "clear"
        return None

    def to_json(self) -> str:
        return json.dumps({k: asdict(v) for k, v in self.states.items()}, indent=2)

    @classmethod
    def load(cls, cfg: MonitorCfg, path: Path) -> AlertTracker:
        if not path.exists():
            return cls(cfg)
        try:
            raw = json.loads(path.read_text())
            return cls(cfg, {k: AlertState(**v) for k, v in raw.items()})
        except (ValueError, TypeError) as e:
            log.warning("ignoring unreadable alert state %s: %s", path, e)
            return cls(cfg)


def alert_message(kind: str, sig: Signal, cfg: MonitorCfg) -> str:
    what = f"{sig.profile} {'funding carry' if sig.module == 'carry' else 'quarterly ' + sig.instrument}"
    if kind == "clear":
        return (f"carrybot monitor: CLEARED {what}: excess over cash now {sig.excess_pct:+.2f} pts/yr "
                f"(alert margin {cfg.alert_margin_over_cash_pct:g}).")
    head = "ALERT" if kind == "alert" else "STILL ON"
    net = f"A${sig.expected_net_aud:,.0f}" if sig.expected_net_aud is not None else "n/a"
    return (f"carrybot monitor: {head} {what}: {sig.yield_on_capital_pct:.2f}%/yr on capital after costs vs AUD cash {sig.cash_pct:.2f}% "
            f"({sig.excess_pct:+.2f} pts) for {cfg.alert_sustain_hours:g}h+. Over {sig.horizon_days:.0f} days on A${sig.capital_aud:,.0f}: "
            f"{net} expected vs A${sig.cash_aud:,.0f} in cash. Strategy rule says: {'ENTER' if sig.would_enter else 'not yet'} ({sig.reason}). "
            "A signal to look, not to trade: check exchange access and risk first.")


# ---- public data ---------------------------------------------------------------------------------------
def to_snapshot(msg: DepthSnapshotMsg, market: Market, symbol: str, now_ms: int) -> BookSnapshot:
    return BookSnapshot("binance", market, symbol, msg.last_update_id, msg.exch_ts_ms, now_ms, msg.exch_ts_ms or now_ms, msg.bids, msg.asks)


def quarterlies_from_exchange_info(info: dict[str, Any], pair: str, now_ms: int) -> list[tuple[str, int]]:
    out = []
    for s in info.get("symbols", []):
        if s.get("pair") == pair and s.get("contractType") in QUARTERLY_TYPES and s.get("status") == "TRADING":
            expiry = int(s["deliveryDate"])
            if expiry > now_ms:
                out.append((s["symbol"], expiry))
    return sorted(out, key=lambda x: x[1])


@dataclass
class _RulesCache:
    rules: dict[str, tuple[int, InstrumentRules]] = field(default_factory=dict)


class FundingMonitor:
    def __init__(self, base: Config, http: PublicHttpClient):
        self.base = base
        self.mcfg = base.monitor
        self.http = http
        self.cache = _RulesCache()
        self.fx: FxQuote | None = None
        self.tracker = AlertTracker.load(self.mcfg, Path(self.mcfg.state_path))

    def profile_cfg(self, profile: str) -> Config:
        cfg = apply_profile(self.base, profile)
        if self.mcfg.fee_scenario:
            cfg = with_overrides(cfg, self.base.study.fee_scenarios[self.mcfg.fee_scenario])
        return cfg

    async def fetch_fx(self, now_ms: int) -> FxQuote | None:
        providers = make_providers(self.base.fx.providers)
        quotes = await asyncio.gather(*(p.fetch(self.http, now_ms) for p in providers), return_exceptions=True)
        good = [q for q in quotes if not isinstance(q, BaseException)]
        combined, _ = combine_quotes(good, self.base.fx.max_divergence_pct, self.base.fx.min_providers, now_ms)
        if combined is not None:
            self.fx = combined
        elif self.fx is not None:
            log.warning("AUD/USDT quotes unavailable or disagreeing; using the last good quote from %s", fmt_utc(self.fx.ts_ms))
        return self.fx

    async def _rules(self, adapter: BinanceAdapter, key: str, now_ms: int) -> InstrumentRules:
        hit = self.cache.rules.get(key)
        if hit and now_ms - hit[0] < RULES_CACHE_MS:
            return hit[1]
        try:
            rules = await adapter.fetch_instrument_rules()
        except Exception as e:  # noqa: BLE001 - fall back to the configured rules, loudly
            log.warning("%s exchange rules unavailable (%s); using config fallback", key, e)
            rules = adapter.fallback_rules()
        self.cache.rules[key] = (now_ms, rules)
        return rules

    async def evaluate_profile(self, profile: str, now_ms: int, fx: FxQuote) -> list[Signal]:
        cfg = self.profile_cfg(profile)
        b = cfg.exchange.binance
        adapter = BinanceAdapter(b, cfg.exchange.fallback_instrument, self.http)
        cost_model = CostModel(cfg.fees, cfg.execution, cfg.strategy)
        cash = cfg.benchmark.risk_free_rate_aud_pct
        capital_aud = cfg.programme.starting_capital_aud
        conv_aud = conversion_round_trip_aud(capital_aud, fx, cfg) if self.mcfg.include_aud_conversion else 0.0
        conv_usdt = conv_aud / fx.mid
        capital_usdt = aud_to_usdt(capital_aud, fx, cfg.fx).amount_out if self.mcfg.include_aud_conversion else capital_aud / fx.mid
        limit = self.mcfg.depth_limit

        rules = await self._rules(adapter, profile, now_ms)
        mark, history, spot_msg, perp_msg = await asyncio.gather(
            adapter.fetch_mark_price(now_ms),
            adapter.fetch_funding_history(None, None, cfg.strategy.trailing_settled_n + GAP_FACTOR),
            adapter.fetch_depth_snapshot(Market.SPOT, limit),
            adapter.fetch_depth_snapshot(Market.PERP, limit),
        )
        spot = to_snapshot(spot_msg, Market.SPOT, b.spot_symbol, now_ms)
        perp = to_snapshot(perp_msg, Market.PERP, b.perp_symbol, now_ms)
        history = sorted(history, key=lambda h: h.funding_time_ms)
        interval_ms = infer_funding_interval_ms(history) or rules.funding_interval_ms
        qty = target_perp_qty(capital_usdt, perp.mid, cfg.position, cfg.fees, rules)
        if qty > 0:
            rt = cost_model.round_trip(spot, perp, qty, rules)
            rt_usdt, exit_usdt, notional = rt.total_usdt + conv_usdt, rt.exit.total_usdt, qty * perp.mid
        else:
            rt_usdt, exit_usdt, notional = conv_usdt, 0.0, 0.0
        out = [evaluate_carry(cfg, profile, now_ms, mark.predicted_funding_rate, [h.rate for h in history], interval_ms, notional,
                              rt_usdt, exit_usdt, capital_usdt, capital_aud, fx.mid, cash)]

        if self.mcfg.include_quarterlies:
            info = await self.http.get_json(b.perp_rest_base + PERP_EXCHANGE_INFO)
            options = []
            for contract, expiry in quarterlies_from_exchange_info(info, b.perp_symbol, now_ms):
                fut_msg = parse_depth_snapshot(await self.http.get_json(b.perp_rest_base + PERP_DEPTH, {"symbol": contract, "limit": limit}))
                fut = to_snapshot(fut_msg, Market.PERP, contract, now_ms)
                if fut.mid is None:
                    continue
                step, min_notional = parse_perp_filters(info, contract)
                c_rules = InstrumentRules(rules.spot_qty_step, rules.spot_min_notional, step, min_notional, rules.funding_interval_ms, "exchangeInfo")
                options.append(basis_option(cfg, cost_model, c_rules, contract, expiry, now_ms, spot, fut, capital_usdt, conv_usdt))
            sig = evaluate_basis(cfg, profile, now_ms, options, capital_aud, fx.mid, cash)
            if sig is not None:
                out.append(sig)
        return out

    async def poll(self) -> tuple[list[Signal], list[tuple[str, Signal]]]:
        now = local_ms()
        fx = await self.fetch_fx(now)
        if fx is None:
            raise RuntimeError("no AUD/USDT quote from any provider yet; cannot value capital in USDT")
        results = await asyncio.gather(*(self.evaluate_profile(p, now, fx) for p in self.mcfg.symbols), return_exceptions=True)
        signals: list[Signal] = []
        for p, r in zip(self.mcfg.symbols, results, strict=True):
            if isinstance(r, BaseException):
                log.warning("%s: no evaluation this poll: %s", p, r)
                self.tracker.update(f"{p}:carry", None, now)
                continue
            signals.extend(r)
        events = []
        for s in signals:
            kind = self.tracker.update(s.key, s.excess_pct, now)
            if kind:
                events.append((kind, s))
        self._persist(signals, events)
        return signals, events

    # ---- outputs ---------------------------------------------------------------------------------------
    def _persist(self, signals: list[Signal], events: list[tuple[str, Signal]]) -> None:
        m = self.mcfg
        path = Path(m.history_csv)
        path.parent.mkdir(parents=True, exist_ok=True)
        new = not path.exists()
        names = ["time_utc"] + [f.name for f in fields(Signal)]
        with path.open("a", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=names)
            if new:
                w.writeheader()
            for s in signals:
                w.writerow({"time_utc": fmt_utc(s.ts_ms), **asdict(s)})
        state = Path(m.state_path)
        state.parent.mkdir(parents=True, exist_ok=True)
        state.write_text(self.tracker.to_json(), encoding="utf-8")
        for kind, s in events:
            notify(m, alert_message(kind, s, m))


def notify(m: MonitorCfg, msg: str) -> None:
    log.warning(msg)
    p = Path(m.alerts_log)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as fh:
        fh.write(f"{fmt_utc(local_ms())} {msg}\n")
    if m.alert_command:
        try:
            subprocess.run([*m.alert_command, msg], check=False, timeout=ALERT_COMMAND_TIMEOUT_S)  # no shell
        except (OSError, subprocess.SubprocessError) as e:
            log.warning("alert_command failed: %s", e)


# ---- console -------------------------------------------------------------------------------------------
def _p(v: float | None, nd: int = 2, sign: bool = False) -> str:
    if v is None:
        return "-"
    return f"{v:+.{nd}f}" if sign else f"{v:.{nd}f}"


def render(signals: list[Signal], tracker: AlertTracker, m: MonitorCfg) -> None:
    from rich.console import Console
    from rich.table import Table

    if not signals:
        Console().print("no evaluations this poll (see warnings)")
        return
    t = Table(title=f"carrybot monitor {fmt_utc(signals[0].ts_ms)}  (alert: excess >= {m.alert_margin_over_cash_pct:g} pts for {m.alert_sustain_hours:g}h)")
    for col in ("symbol", "what", "now", "now %/yr*", "trailing %/yr*", "conservative %/yr*", "on capital after costs %/yr",
                "cash %", "excess", "rule", "A$ net / cash", "alert"):
        t.add_column(col, justify="left" if col in ("symbol", "what", "rule", "alert") else "right")
    for s in signals:
        st = tracker.states.get(s.key)
        alert = "ACTIVE" if st and st.active else (f"above since {fmt_utc(st.above_since_ms)[5:16]}" if st and st.above_since_ms else "-")
        now = f"{_p(s.rate_now_pct, 4, True)}%" + ("/int" if s.module == "carry" else " premium")
        horizon = (f"{s.expected_net_aud:+,.0f}/{s.cash_aud:+,.0f} {s.horizon_days:.0f}d" if s.expected_net_aud is not None else "-")
        t.add_row(s.profile, "carry" if s.module == "carry" else s.instrument, now, _p(s.rate_now_annual_pct, 1, True), _p(s.trailing_annual_pct, 1, True),
                  _p(s.conservative_annual_pct, 1, True), _p(s.yield_on_capital_pct, 2, True), _p(s.cash_pct), _p(s.excess_pct, 2, True),
                  "ENTER" if s.would_enter else "wait", horizon, alert)
    c = Console()
    c.print(t)
    c.print("* on notional. 'on capital after costs' = conservative funding (or locked-in premium) on the whole capital, minus the round trip "
            "and AUD conversions; 'rule' = the strategy's own entry decision right now.")


def summary(m: MonitorCfg, now_ms: int) -> int:
    path = Path(m.history_csv)
    if not path.exists():
        print(f"no history yet at {path}; run `carrybot monitor` first")
        return 1
    cutoff = now_ms - m.summary_days * MS_PER_DAY
    rows: dict[str, list[dict[str, str]]] = {}
    with path.open(encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            if int(r["ts_ms"]) >= cutoff and r["excess_pct"] not in ("", "None"):
                rows.setdefault(f"{r['profile']} {r['module']}", []).append(r)
    print(f"Last {m.summary_days:g} days (alert margin {m.alert_margin_over_cash_pct:g} pts over cash):")
    print(f"{'':16}{'polls':>6} {'above margin':>13} {'rule=ENTER':>11} {'median excess':>14} {'best':>8} {'latest':>8}")
    for k, rs in sorted(rows.items()):
        ex = [float(r["excess_pct"]) for r in rs]
        above = sum(1 for x in ex if x >= m.alert_margin_over_cash_pct) / len(ex)
        enter = sum(1 for r in rs if r["would_enter"] == "True") / len(rs)
        print(f"{k:16}{len(rs):>6} {above:>12.0%} {enter:>10.0%} {statistics.median(ex):>+13.2f} {max(ex):>+8.2f} {ex[-1]:>+8.2f}")
    return 0


def run_monitor_cli(cfg: Config, args: Any) -> int:
    from carrybot.engine.factory import setup_logging

    setup_logging(cfg)
    if args.summary:
        return summary(cfg.monitor, local_ms())
    print("carrybot monitor: READ-ONLY. Public market data only; nothing is traded, not even on paper.", flush=True)

    async def main() -> int:
        http = PublicHttpClient(cfg.feeds.rest_timeout_s)
        mon = FundingMonitor(cfg, http)
        try:
            while True:
                try:
                    signals, _ = await mon.poll()
                    render(signals, mon.tracker, cfg.monitor)
                except Exception as e:  # noqa: BLE001 - a bad poll must not stop the monitor
                    log.warning("poll failed: %s", e)
                    if args.once:
                        return 1
                if args.once:
                    return 0
                await asyncio.sleep(cfg.monitor.poll_interval_minutes * 60)
        finally:
            await http.aclose()

    try:
        return asyncio.run(main())
    except KeyboardInterrupt:
        return 0
