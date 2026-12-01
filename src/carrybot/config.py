"""Configuration models.

Every tunable parameter lives in ``config.yaml``. These models deliberately
declare NO defaults: the YAML file is the single source of truth, a missing
key is an error, and an unknown key is an error (``extra="forbid"``).
"""

from __future__ import annotations

import hashlib
import json
import warnings
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

# Project-brief constraint (not a tunable): the perp short may never exceed 2x.
PROJECT_MAX_LEVERAGE = 2.0

PCT = 100.0  # percent -> fraction
BPS = 10_000.0  # basis points -> fraction


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ProgrammeCfg(_Strict):
    starting_capital_aud: float = Field(gt=0)
    db_path: str
    log_dir: str
    console_log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"]
    idle_capital: Literal["usdt", "aud"]
    idle_aud_transfer_delay_minutes: float = Field(ge=0)


class BinanceCfg(_Strict):
    spot_symbol: str
    perp_symbol: str
    spot_rest_base: str
    perp_rest_base: str
    spot_ws_base: str
    perp_depth_ws_base: str
    perp_mark_ws_base: str
    spot_depth_speed_ms: Literal[100, 1000]
    perp_depth_speed_ms: Literal[100, 250, 500]
    mark_price_speed_s: Literal[1, 3]
    spot_snapshot_limit: int = Field(gt=0, le=5000)
    perp_snapshot_limit: int = Field(gt=0, le=1000)
    server_time_source: Literal["perp", "spot"]


class FallbackInstrumentCfg(_Strict):
    spot_qty_step: float = Field(gt=0)
    spot_min_notional_usdt: float = Field(ge=0)
    perp_qty_step: float = Field(gt=0)
    perp_min_notional_usdt: float = Field(ge=0)
    funding_interval_hours: float = Field(gt=0)


class ExchangeCfg(_Strict):
    adapter: Literal["binance"]
    binance: BinanceCfg
    fallback_instrument: FallbackInstrumentCfg


class FeedsCfg(_Strict):
    mode: Literal["websocket", "rest_poll"]
    rest_poll_interval_ms: int = Field(gt=0)
    rest_poll_depth_limit: int = Field(gt=0)
    max_staleness_s: float = Field(gt=0)
    stale_log_every_s: float = Field(gt=0)
    reconnect_initial_backoff_s: float = Field(gt=0)
    reconnect_max_backoff_s: float = Field(gt=0)
    reconnect_backoff_multiplier: float = Field(ge=1)
    reconnect_jitter_pct: float = Field(ge=0, lt=100)
    ws_max_connection_age_hours: float = Field(gt=0, lt=24)
    ws_open_timeout_s: float = Field(gt=0)
    ws_idle_timeout_s: float = Field(gt=0)
    sync_buffer_max_events: int = Field(gt=0)
    rest_timeout_s: float = Field(gt=0)
    resync_on_crossed_book: bool


class ClockCfg(_Strict):
    server_time_poll_interval_s: float = Field(gt=0)
    max_clock_drift_warn_ms: float = Field(gt=0)
    max_clock_drift_block_ms: float = Field(gt=0)
    offset_samples_kept: int = Field(ge=1)


class FxCfg(_Strict):
    providers: list[Literal["btcmarkets", "independentreserve", "kraken"]] = Field(min_length=1)
    min_providers: int = Field(ge=1)
    max_divergence_pct: float = Field(gt=0)
    poll_interval_s: float = Field(gt=0)
    max_staleness_s: float = Field(gt=0)
    conversion_fee_pct: float = Field(ge=0, lt=100)
    extra_spread_pct: float = Field(ge=0, lt=100)
    onramp_transfer_fee_usdt: float = Field(ge=0)
    offramp_transfer_fee_usdt: float = Field(ge=0)

    @property
    def conversion_fee(self) -> float:
        return self.conversion_fee_pct / PCT

    @property
    def extra_spread(self) -> float:
        return self.extra_spread_pct / PCT


class FeesCfg(_Strict):
    spot_maker_fee_pct: float = Field(ge=0)
    spot_taker_fee_pct: float = Field(ge=0)
    perp_maker_fee_pct: float = Field(ge=0)
    perp_taker_fee_pct: float = Field(ge=0)
    fill_liquidity: Literal["taker", "maker"]
    spot_buy_fee_in_base_asset: bool

    @property
    def spot_fee_rate(self) -> float:
        pct = self.spot_taker_fee_pct if self.fill_liquidity == "taker" else self.spot_maker_fee_pct
        return pct / PCT

    @property
    def perp_fee_rate(self) -> float:
        pct = self.perp_taker_fee_pct if self.fill_liquidity == "taker" else self.perp_maker_fee_pct
        return pct / PCT


class ExecutionCfg(_Strict):
    latency_ms: int = Field(ge=0)
    leg_mode: Literal["sequential", "concurrent"]
    entry_first_leg: Literal["spot", "perp"]
    exit_first_leg: Literal["spot", "perp"]
    leg_gap_ms: int = Field(ge=0)
    thin_book_penalty_bps: float = Field(ge=0)
    snapshot_levels_stored: int = Field(gt=0)
    perp_order_type: Literal["taker", "maker_hedge"]
    maker_timeout_minutes: int = Field(ge=1)
    maker_trade_through_bps: float = Field(ge=0)


class PositionCfg(_Strict):
    leverage: float = Field(gt=0)
    max_leverage: float = Field(gt=0)
    cash_reserve_pct: float = Field(ge=0, lt=100)
    max_notional_usdt: float | None

    @model_validator(mode="after")
    def _leverage_bounds(self) -> "PositionCfg":
        if self.max_leverage > PROJECT_MAX_LEVERAGE:
            raise ValueError(f"max_leverage {self.max_leverage} exceeds the project cap of {PROJECT_MAX_LEVERAGE}x")
        if not (1.0 <= self.leverage <= self.max_leverage):
            raise ValueError(f"leverage must be within [1, max_leverage={self.max_leverage}], got {self.leverage}")
        return self


class MaintenanceTier(_Strict):
    floor_usdt: float = Field(ge=0)
    mmr_pct: float = Field(gt=0, lt=100)


class MarginCfg(_Strict):
    spot_as_collateral: bool
    spot_collateral_value_pct: float = Field(ge=0, le=100)
    maintenance_tiers: list[MaintenanceTier] = Field(min_length=1)
    alert_margin_ratio_pct: float = Field(gt=0, lt=100)
    topup_margin_ratio_pct: float = Field(gt=0, lt=100)
    topup_target_margin_ratio_pct: float = Field(gt=0, lt=100)
    min_liquidation_distance_pct: float = Field(ge=0)
    topup_target_liquidation_distance_pct: float = Field(ge=0)
    transfer_fee_usdt: float = Field(ge=0)
    liquidation_fee_pct: float = Field(ge=0)

    @model_validator(mode="after")
    def _ordering(self) -> "MarginCfg":
        floors = [t.floor_usdt for t in self.maintenance_tiers]
        if floors[0] != 0 or floors != sorted(floors) or len(set(floors)) != len(floors):
            raise ValueError("maintenance_tiers must start at floor 0 and be strictly increasing")
        if not self.topup_target_margin_ratio_pct < self.topup_margin_ratio_pct:
            raise ValueError("topup_target_margin_ratio_pct must be below topup_margin_ratio_pct")
        if self.topup_target_liquidation_distance_pct < self.min_liquidation_distance_pct:
            raise ValueError("topup_target_liquidation_distance_pct must be >= min_liquidation_distance_pct")
        return self


class StrategyCfg(_Strict):
    trailing_settled_n: int = Field(ge=1)
    haircut: float = Field(gt=0, le=1)
    holding_period_days: float = Field(gt=0)
    entry_safety_margin: float = Field(gt=0)
    decision_lead_s: float = Field(gt=0)
    exit_negative_predicted_k: int = Field(ge=1)
    exit_lookahead_days: float = Field(gt=0)
    exit_buffer_pct: float = Field(ge=0)
    exit_rate_estimator: Literal["trailing", "conservative"]
    min_hold_intervals: int = Field(ge=0)
    reentry_cooldown_intervals: int = Field(ge=0)
    defer_positive_funding_exits: bool
    post_funding_exit_delay_s: float = Field(ge=0)
    leg_risk_reserve_bps: float = Field(ge=0)
    exit_cost_multiplier: float = Field(gt=0)


class RebalanceCfg(_Strict):
    threshold_pct: float = Field(gt=0)
    target_pct: float = Field(ge=0)
    check_interval_s: float = Field(gt=0)
    leg: Literal["perp", "spot"]

    @model_validator(mode="after")
    def _target_below_threshold(self) -> "RebalanceCfg":
        if self.target_pct >= self.threshold_pct:
            raise ValueError("rebalance.target_pct must be below threshold_pct")
        return self


class FundingCfg(_Strict):
    settlement_fetch_delay_s: float = Field(ge=0)
    settlement_retry_s: float = Field(gt=0)
    settlement_alert_after_minutes: float = Field(gt=0)
    history_load_n: int = Field(gt=0, le=1000)


class KillSwitchCfg(_Strict):
    max_drawdown_aud: float = Field(gt=0)
    drawdown_basis: Literal["strategy", "total"]
    max_margin_ratio_pct: float = Field(gt=0, lt=100)
    max_abs_basis_pct: float = Field(gt=0)
    basis_sustain_s: float = Field(ge=0)
    max_stale_minutes: float = Field(gt=0)
    funding_strong_negative_pct: float = Field(lt=0)
    funding_negative_sustain_s: float = Field(ge=0)


class RatePoint(_Strict):
    from_: str = Field(alias="from", pattern=r"^\d{4}-\d{2}-\d{2}$")
    rate_pct: float = Field(ge=0)


class BenchmarkCfg(_Strict):
    risk_free_rate_aud_pct: float = Field(ge=0)
    backtest_cash_rate_history: list[RatePoint] = Field(min_length=1)

    @field_validator("backtest_cash_rate_history")
    @classmethod
    def _chronological(cls, v: list[RatePoint]) -> list[RatePoint]:
        dates = [p.from_ for p in v]
        if dates != sorted(dates):
            raise ValueError("backtest_cash_rate_history must be in date order")
        return v


class ReliabilityCfg(_Strict):
    interval_bucket_edges_bps: list[float] = Field(min_length=1)
    horizon_bucket_edges_bps: list[float] = Field(min_length=1)
    error_histogram_bins: int = Field(gt=1)
    reference_notional_usdt: float | None

    @field_validator("interval_bucket_edges_bps", "horizon_bucket_edges_bps")
    @classmethod
    def _sorted(cls, v: list[float]) -> list[float]:
        if v != sorted(v) or len(set(v)) != len(v):
            raise ValueError("bucket edges must be strictly increasing")
        return v


class ReportsCfg(_Strict):
    dir: str
    timezone: str
    daily_report_hour: int = Field(ge=0, le=23)
    equity_sample_interval_s: float = Field(gt=0)
    status_write_interval_s: float = Field(gt=0)
    console_status_interval_s: float = Field(ge=0)


class EngineCfg(_Strict):
    tick_interval_ms: int = Field(gt=0)
    startup_wait_s: float = Field(gt=0)


class SweepCfg(_Strict):
    haircut: list[float] = Field(min_length=1)
    entry_safety_margin: list[float] = Field(min_length=1)
    exit_negative_predicted_k: list[int] = Field(min_length=1)


class BacktestCfg(_Strict):
    data_base_url: str
    cache_dir: str
    start_month: str = Field(pattern=r"^\d{4}-\d{2}$")
    end_month: str | None = Field(pattern=r"^\d{4}-\d{2}$")
    in_sample_fraction: float = Field(gt=0, lt=1)
    assumed_half_spread_bps_spot: float = Field(ge=0)
    assumed_half_spread_bps_perp: float = Field(ge=0)
    extra_slippage_bps: float = Field(ge=0)
    leg_risk_bps: float = Field(ge=0)
    predicted_rate_source: Literal["premium_index", "previous_settled"]
    interest_rate_per_8h_pct: float
    premium_clamp_pct: float = Field(ge=0)
    funding_cap_pct: float = Field(gt=0)
    fx_history_source: Literal["btcmarkets", "constant"]
    fx_constant_aud_per_usdt: float = Field(gt=0)
    fx_assumed_half_spread_pct: float = Field(ge=0)
    kill_cooldown_intervals: int = Field(ge=0)
    equity_sample_minutes: int = Field(gt=0)
    holdout_ledger_path: str
    sweep: SweepCfg


class BasisCfg(_Strict):
    decision_interval_hours: float = Field(gt=0)
    min_days_to_expiry: float = Field(ge=0)
    entry_margin_over_cash_pct: float
    delivery_price_window_minutes: int = Field(ge=1)
    assumed_half_spread_bps_future: float = Field(ge=0)
    max_basis_widening_pct: float = Field(gt=0)
    flatten_on_stale_data: bool
    roll_at_delivery: bool


class StudyCfg(_Strict):
    symbols: list[str] = Field(min_length=1)
    modules: list[Literal["carry", "basis"]] = Field(min_length=1)
    basis_symbols: list[str]
    selection_metric: str
    disqualify_liquidations: bool
    fee_scenarios: dict[str, dict] = Field(min_length=1)
    leverage: list[float] = Field(min_length=1)
    idle_capital: list[Literal["usdt", "aud"]] = Field(min_length=1)
    workers: int = Field(ge=1)


class MonitorCfg(_Strict):
    symbols: list[str] = Field(min_length=1)
    include_quarterlies: bool
    poll_interval_minutes: float = Field(gt=0)
    fee_scenario: str | None
    include_aud_conversion: bool
    cost_amortisation_days: float | None = Field(gt=0)
    alert_margin_over_cash_pct: float
    alert_sustain_hours: float = Field(ge=0)
    clear_hysteresis_pct: float = Field(ge=0)
    reminder_hours: float = Field(ge=0)
    depth_limit: Literal[5, 10, 20, 50, 100, 500, 1000]
    summary_days: float = Field(gt=0)
    history_csv: str
    state_path: str
    alerts_log: str
    alert_command: list[str]


class SleeveCfg(_Strict):
    ticker: str = Field(min_length=1)
    name: str
    mer_pct: float = Field(ge=0, lt=5)
    half_spread_pct: float = Field(ge=0, lt=5)


class PortfolioPolicyCfg(_Strict):
    equity_pct: float = Field(ge=0, le=100)
    trend_filter: Literal["none", "equities", "all"]


class PortfolioBacktestCfg(_Strict):
    start_month: str = Field(pattern=r"^\d{4}-\d{2}$")
    end_month: str | None = Field(pattern=r"^\d{4}-\d{2}$")
    in_sample_fraction: float = Field(gt=0, lt=1)
    equity_pct: list[float] = Field(min_length=1)
    trend_filter: list[Literal["none", "equities", "all"]] = Field(min_length=1)
    max_drawdown_select_pct: float = Field(gt=0, lt=100)
    drawdown_tolerance_pct: float = Field(gt=0, lt=100)
    rolling_years: int = Field(ge=1)
    aus_proxy_dividend_yield_pct: float = Field(ge=0, lt=20)
    global_proxy_weights: dict[Literal["us", "europe", "pacific"], float]
    bond_proxy_maturities_years: list[float] = Field(min_length=1)
    cache_dir: str
    refresh_hours: float = Field(ge=0)


class PortfolioPaperCfg(_Strict):
    db_path: str
    history_days: int = Field(ge=400)


class PortfolioCfg(_Strict):
    sleeves: dict[Literal["aus", "glob", "bond", "cash"], SleeveCfg]
    aus_share_of_equity_pct: float = Field(ge=0, le=100)
    policy: PortfolioPolicyCfg
    trend_sma_months: int = Field(ge=2)
    rebalance_band_pct: float = Field(gt=0)
    min_trade_aud: float = Field(ge=0)
    brokerage_aud: float = Field(ge=0)
    execution_slippage_pct: float = Field(ge=0)
    proxies: dict[Literal["aus_index", "aus_fund", "us", "europe", "pacific"], str]
    backtest: PortfolioBacktestCfg
    forward_equity_premium_pct: list[float] = Field(min_length=2, max_length=2)
    paper: PortfolioPaperCfg

    @model_validator(mode="after")
    def _complete(self) -> "PortfolioCfg":
        if set(self.sleeves) != {"aus", "glob", "bond", "cash"}:
            raise ValueError("portfolio.sleeves needs exactly aus, glob, bond and cash")
        if abs(sum(self.backtest.global_proxy_weights.values()) - 100.0) > 1e-9:
            raise ValueError("portfolio.backtest.global_proxy_weights must add up to 100")
        if self.backtest.max_drawdown_select_pct > self.backtest.drawdown_tolerance_pct:
            raise ValueError("max_drawdown_select_pct should not exceed drawdown_tolerance_pct")
        return self


class Config(_Strict):
    programme: ProgrammeCfg
    exchange: ExchangeCfg
    feeds: FeedsCfg
    clock: ClockCfg
    fx: FxCfg
    fees: FeesCfg
    execution: ExecutionCfg
    position: PositionCfg
    margin: MarginCfg
    strategy: StrategyCfg
    rebalance: RebalanceCfg
    funding: FundingCfg
    kill_switch: KillSwitchCfg
    benchmark: BenchmarkCfg
    reliability: ReliabilityCfg
    reports: ReportsCfg
    engine: EngineCfg
    backtest: BacktestCfg
    basis: BasisCfg
    profiles: dict[str, dict]
    study: StudyCfg
    monitor: MonitorCfg
    portfolio: PortfolioCfg

    @model_validator(mode="after")
    def _cross_checks(self) -> "Config":
        # Margin thresholds must escalate: alert < top-up < kill.
        m, k = self.margin, self.kill_switch
        if not (m.alert_margin_ratio_pct <= m.topup_margin_ratio_pct < k.max_margin_ratio_pct):
            raise ValueError("need alert_margin_ratio_pct <= topup_margin_ratio_pct < kill_switch.max_margin_ratio_pct")
        if self.execution.maker_timeout_minutes * 60 >= self.strategy.decision_lead_s:
            raise ValueError("execution.maker_timeout_minutes must be shorter than strategy.decision_lead_s")
        unknown = set(self.study.symbols) - set(self.profiles)
        if unknown:
            raise ValueError(f"study.symbols not defined in profiles: {sorted(unknown)}")
        unknown = set(self.monitor.symbols) - set(self.profiles)
        if unknown:
            raise ValueError(f"monitor.symbols not defined in profiles: {sorted(unknown)}")
        if self.monitor.fee_scenario is not None and self.monitor.fee_scenario not in self.study.fee_scenarios:
            raise ValueError(f"monitor.fee_scenario {self.monitor.fee_scenario!r} is not in study.fee_scenarios")
        hysteresis_ratio = exit_to_entry_threshold_ratio(self)
        if hysteresis_ratio >= 1.0:
            warnings.warn(
                "Exit funding threshold is at/above the entry threshold "
                f"(ratio {hysteresis_ratio:.2f}); the bot may churn in and out. "
                "Increase exit_lookahead_days or lower exit_buffer_pct.",
                stacklevel=2,
            )
        return self

    # ---- convenience ----------------------------------------------------
    def strategy_params_hash(self) -> str:
        """Hash of everything that influences trading decisions or simulated costs."""
        relevant = {
            "symbols": [self.exchange.binance.spot_symbol, self.exchange.binance.perp_symbol],
            "instrument": self.exchange.fallback_instrument.model_dump(),
            "idle_capital": [self.programme.idle_capital, self.programme.idle_aud_transfer_delay_minutes],
            "basis": self.basis.model_dump(),
            "strategy": self.strategy.model_dump(),
            "rebalance": self.rebalance.model_dump(),
            "kill_switch": self.kill_switch.model_dump(),
            "fees": self.fees.model_dump(),
            "execution": self.execution.model_dump(),
            "position": self.position.model_dump(),
            "margin": self.margin.model_dump(),
            "backtest_costs": {
                k: v
                for k, v in self.backtest.model_dump().items()
                if k
                in (
                    "assumed_half_spread_bps_spot",
                    "assumed_half_spread_bps_perp",
                    "extra_slippage_bps",
                    "leg_risk_bps",
                    "predicted_rate_source",
                    "interest_rate_per_8h_pct",
                    "premium_clamp_pct",
                    "funding_cap_pct",
                    "kill_cooldown_intervals",
                )
            },
        }
        blob = json.dumps(relevant, sort_keys=True, default=str).encode()
        return hashlib.sha256(blob).hexdigest()[:16]

    def full_hash(self) -> str:
        blob = json.dumps(self.model_dump(by_alias=True), sort_keys=True, default=str).encode()
        return hashlib.sha256(blob).hexdigest()[:16]


def exit_to_entry_threshold_ratio(cfg: Config) -> float:
    """Ratio of the funding rate that triggers a carry exit to the rate needed to enter.

    Assumes exit costs are half of the round-trip cost (symmetric legs). Below 1
    means a hysteresis band exists between "enter" and "leave".
    """
    s = cfg.strategy
    entry_per_interval = s.entry_safety_margin / s.holding_period_days
    exit_per_interval = 0.5 * (1.0 + s.exit_buffer_pct / PCT) / s.exit_lookahead_days
    return exit_per_interval / entry_per_interval


def load_config(path: str | Path, profile: str | None = None) -> Config:
    path = Path(path)
    with path.open("r", encoding="utf-8") as fh:
        raw = yaml.safe_load(fh)
    cfg = Config.model_validate(raw)
    return apply_profile(cfg, profile) if profile else cfg


def apply_profile(cfg: Config, profile: str) -> Config:
    """Apply a named per-symbol profile (config.yaml `profiles`)."""
    if profile not in cfg.profiles:
        raise ValueError(f"unknown profile {profile!r}; defined: {sorted(cfg.profiles)}")
    return with_overrides(cfg, cfg.profiles[profile])


def with_overrides(cfg: Config, overrides: dict) -> Config:
    """Return a new Config with nested overrides applied, e.g. {"strategy": {"haircut": 0.5}}."""

    def merge(base: dict, upd: dict) -> dict:
        out = dict(base)
        for key, val in upd.items():
            if isinstance(val, dict) and isinstance(out.get(key), dict):
                out[key] = merge(out[key], val)
            else:
                out[key] = val
        return out

    return Config.model_validate(merge(cfg.model_dump(by_alias=True), overrides))
