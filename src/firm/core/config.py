"""Jurisdiction and market profiles, and their strict loader.

Country, markets, venues, data vendors and costs live in YAML under
`config/`, never in code (golden rule 5). The loader refuses unknown keys
and refuses `live_trading: true`: v1 is paper only (firm rule 7).

Three kinds of profile:

- `config/jurisdictions/<name>.yaml`: where the owner lives (base currency,
  allowed venues and their regulatory status, tax, live_trading switch).
- `config/markets/<name>.yaml`: what is traded (calendar, data, costs,
  broker). Agents may read these (research needs costs and calendars).
- `config/risk/<name>.yaml`: limits and caps. Agents may neither read nor
  write risk or jurisdiction profiles (firm rule 3).
- `config/fees/<name>.yaml`: fee schedules named by a market's `costs.commission`.
- `config/models.yaml` (`config/models/<name>.yaml` later): model per role,
  Q&A approach and egress policy. Hosts and keys stay in `.env`.
- `config/verify/<name>.yaml`: verifier thresholds. No agent may write
  them: a lower bar would let an agent pass its own strategy.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any, Literal, Self

import yaml
from pydantic import Field, ValidationError, field_validator, model_validator

from firm.core.base import CurrencyCode, FirmModel, Id

V1_LIVE_TRADING_ALLOWED = False
"""v1 refuses live trading outright. Turning it on later needs a code change
reviewed by the owner *and* the config switch *and* a manual UI approval."""

Bps = Annotated[float, Field(ge=0)]


class ConfigError(ValueError):
    """A profile is missing, malformed, or not allowed."""


# --------------------------------------------------------------------------- jurisdiction


class TaxConfig(FirmModel):
    report: Id
    dividend_withholding: Id


class NotificationsConfig(FirmModel):
    recipients: tuple[Literal["owner"], ...] = Field(min_length=1)


class VenueRegulatoryStatus(StrEnum):
    """Generic across jurisdictions; the regulator is named separately."""

    AUTHORISED = "authorised"  # full authorisation / licence
    REGISTERED = "registered"  # registration only (e.g. a crypto AML register)
    PENDING = "pending"  # applied, not yet decided
    NOT_PERMITTED = "not_permitted"


class VenueStatus(FirmModel):
    """A venue's standing in this jurisdiction, as checked on `as_of`."""

    regulator: Id
    status: VenueRegulatoryStatus
    as_of: date
    review_by: date | None = None  # e.g. a known regime change
    note: str = ""

    @model_validator(mode="after")
    def _dates_ordered(self) -> Self:
        if self.review_by is not None and self.review_by < self.as_of:
            raise ValueError("review_by is before as_of")
        return self


class JurisdictionProfile(FirmModel):
    jurisdiction: Id
    base_currency: CurrencyCode
    allowed_venues: tuple[Id, ...] = Field(min_length=1)
    venue_status: dict[Id, VenueStatus]
    leverage_max: float = Field(ge=0.0, le=1.0)  # no leverage in v1
    tax: TaxConfig
    notifications: NotificationsConfig
    live_trading: bool

    @model_validator(mode="after")
    def _allowed_venues_have_status(self) -> Self:
        for venue in self.allowed_venues:
            st = self.venue_status.get(venue)
            if st is None:
                raise ValueError(f"allowed venue {venue!r} has no venue_status entry")
            if st.status is VenueRegulatoryStatus.NOT_PERMITTED:
                raise ValueError(f"venue {venue!r} is not_permitted but listed as allowed")
        return self

    @field_validator("live_trading")
    @classmethod
    def _paper_only(cls, v: bool) -> bool:
        if v and not V1_LIVE_TRADING_ALLOWED:
            raise ValueError("live_trading: true is refused in v1 (paper only)")
        return v


# --------------------------------------------------------------------------- market


class UniverseConfig(FirmModel):
    source: Id
    include_delisted: Literal[True]  # delisted instruments stay in the universe forever


class DataConfig(FirmModel):
    history: Id | tuple[Id, ...]
    realtime: Id | tuple[Id, ...]
    stale_after_seconds: int = Field(gt=0)  # no trade for this long: the feed is stale


class CostsConfig(FirmModel):
    # a fee schedule in config/fees/: one name for all venues, or venue -> name
    commission: Id | dict[Id, Id]
    spread_model: Literal["quoted"]
    spread_bps: Bps  # full spread assumed when no quote data (bar backtests)
    slippage_bps: Bps
    fx_conversion_bps: Bps

    def fee_schedule_for(self, venue: str) -> str:
        if isinstance(self.commission, str):
            return self.commission
        try:
            return self.commission[venue]
        except KeyError:
            raise ValueError(f"no fee schedule for venue {venue!r}") from None


class FxConfig(FirmModel):
    """Where the rate from this market's currency to the base currency comes from.

    A live market price (e.g. Kraken's GBP/USD), never a typed-in number; a rate
    older than `max_age_seconds` is unusable and risk rejects what it can't value."""

    provider: Id  # a stream provider (firm.data.streams)
    symbol: Id  # as the stream spells it, e.g. GBP/USD
    base: CurrencyCode  # the pair's base: price = units of quote per 1 base
    quote: CurrencyCode
    max_age_seconds: int = Field(gt=0)


class ExecutionConfig(FirmModel):
    """How the execution desk turns target exposure into orders on this market."""

    participation: Annotated[Decimal, Field(gt=0, le=1)]  # paper fills: share of event volume
    rebalance_threshold_pct: Annotated[Decimal, Field(ge=0, le=100)]  # skip smaller changes
    heartbeat_timeout_seconds: int = Field(gt=0)  # no risk heartbeat this long: stop ordering
    fx: tuple[FxConfig, ...] = Field(min_length=1)  # pairs chained to GBP (e.g. USDT/USD, GBP/USD)


class BrokerConfig(FirmModel):
    paper: Literal["simulator"]
    live: Id | tuple[Id, ...]  # inactive while live_trading is false

    def live_venues(self) -> tuple[str, ...]:
        return (self.live,) if isinstance(self.live, str) else self.live


class MarketProfile(FirmModel):
    market: Id
    calendar: Id  # an exchange-calendar code (e.g. XNYS) or "24x7"
    currency: CurrencyCode
    universe: UniverseConfig
    data: DataConfig
    costs: CostsConfig
    execution: ExecutionConfig
    broker: BrokerConfig
    # Equities
    corporate_actions: tuple[Literal["splits", "dividends"], ...] | None = None
    # Crypto
    funding_rates: bool | None = None

    @model_validator(mode="after")
    def _shape_matches_calendar(self) -> Self:
        if self.calendar == "24x7":
            if self.corporate_actions is not None:
                raise ValueError("a 24x7 (crypto) market has no corporate_actions")
            if self.funding_rates is None:
                raise ValueError("a 24x7 (crypto) market needs funding_rates")
        else:
            if self.corporate_actions is None:
                raise ValueError("an exchange-calendar market needs corporate_actions")
            if self.funding_rates is not None:
                raise ValueError("funding_rates is crypto-only")
        return self


# --------------------------------------------------------------------------- risk


Pct = Annotated[float, Field(gt=0, le=100)]


class GlobalRiskLimits(FirmModel):
    """Firm-wide limits, as % of current equity (drawdown: % below peak equity)."""

    max_total_exposure_pct: Pct
    max_order_notional_pct: Pct
    daily_loss_limit_pct: Pct  # from equity at 00:00 UTC; halts new buys until next day
    max_drawdown_pct: Pct  # trips the global kill switch


class MarketRiskLimits(FirmModel):
    """Per-market limits, as % of current equity."""

    max_position_pct: Pct  # per instrument
    max_market_exposure_pct: Pct
    max_drawdown_pct: Pct  # market P&L below its peak, % of equity; trips the market kill switch
    exposure_cap_per_exchange_pct: Pct | None = None  # crypto: max at one exchange
    paper_allocation_pct: Pct  # share of paper_capital_gbp this market starts with

    @model_validator(mode="after")
    def _nested(self) -> Self:
        if self.max_position_pct > self.max_market_exposure_pct:
            raise ValueError("max_position_pct can't exceed max_market_exposure_pct")
        return self


class RiskProfile(FirmModel):
    """Capital and limits. Read-only to every agent-facing interface (firm rule 3)."""

    risk_profile: Id
    paper_capital_gbp: Annotated[Decimal, Field(gt=0)]
    limits: GlobalRiskLimits
    markets: dict[Id, MarketRiskLimits]

    @model_validator(mode="after")
    def _within_total(self) -> Self:
        for name, m in self.markets.items():
            if m.max_market_exposure_pct > self.limits.max_total_exposure_pct:
                raise ValueError(f"{name}: market exposure above the total exposure limit")
        if sum(m.paper_allocation_pct for m in self.markets.values()) > 100:
            raise ValueError("paper allocations add up to more than 100% of capital")
        return self


# --------------------------------------------------------------------------- fees


class FeeSchedule(FirmModel):
    """Flat percentage fees for one venue tier, with where the numbers come from.

    Volume tiers and per-share schedules come later (milestone 6)."""

    fee_schedule: Id
    venue: Id
    tier: Id
    taker_bps: Bps
    maker_bps: Bps
    source: Annotated[str, Field(min_length=1)]  # URL or document the numbers come from
    as_of: date  # when the numbers were checked
    note: str = ""


# --------------------------------------------------------------------------- verifier


class LookaheadThresholds(FirmModel):
    truncation_points: int = Field(ge=1)
    tolerance: float = Field(ge=0)


class OosThresholds(FirmModel):
    fraction: float = Field(gt=0, lt=1)  # last share of the window held back
    min_sharpe: float
    min_ratio_to_in_sample: float = Field(ge=0)


class SensitivityThresholds(FirmModel):
    relative_steps: tuple[float, ...] = Field(min_length=1)
    min_ratio_to_base: float = Field(ge=0)

    @field_validator("relative_steps")
    @classmethod
    def _no_zero_step(cls, v: tuple[float, ...]) -> tuple[float, ...]:
        if any(step == 0 or step <= -1 for step in v):
            raise ValueError("relative_steps must be non-zero and > -1")
        return v


class CostThresholds(FirmModel):
    min_net_sharpe: float
    stress_multiplier: float = Field(gt=1)
    stress_min_net_sharpe: float


class EffectiveTrialsConfig(FirmModel):
    """Near-identical trials deflated as one (the verifier's effective trial count)."""

    correlation: float = Field(gt=0, lt=1)  # every pair in a cluster at least this
    min_overlap_bars: int = Field(ge=30)  # fewer shared bars: the pair is unlinked


class BenchmarkThresholds(FirmModel):
    """The buy-and-hold check: net Sharpe minus holding's (annualised)."""

    min_excess_sharpe: float


class TrialThresholds(FirmModel):
    method: Literal["deflated_sharpe"]
    min_dsr: float = Field(gt=0, lt=1)
    effective: EffectiveTrialsConfig | None = None  # None: every trial deflated as independent


class DataQualityConfig(FirmModel):
    """When a bar is too implausible to judge a strategy on (`config/data/`)."""

    quality: Id
    rule_version: int = Field(ge=1)
    max_price_ratio: float = Field(gt=1)  # vs the last accepted close, up or down
    # Volume vs the highest of the last `volume_lookback_bars` accepted bars (None: unchecked)
    max_volume_ratio: float | None = Field(default=None, gt=1)
    volume_lookback_bars: int = Field(default=30, ge=2)
    drop_no_trade_bars: bool = False  # crypto: a bar with zero volume is left out as a gap

    @property
    def rule_id(self) -> str:
        out = f"{self.quality}-v{self.rule_version}-ratio{self.max_price_ratio:g}"
        if self.max_volume_ratio is not None:
            out += f"-vol{self.max_volume_ratio:g}x{self.volume_lookback_bars}"
        return out + ("-traded" if self.drop_no_trade_bars else "")


class KnowledgeFills(FirmModel):
    vol_lookback_bars: int = Field(ge=2)


class KnowledgeConfig(FirmModel):
    """When a bar is known after its close, and what a fill pays for the wait
    (`config/data/knowledge.yaml`)."""

    knowledge: Id
    rule_version: int = Field(ge=1)
    default_margin_seconds: int = Field(ge=0)
    margins: dict[Id, dict[Literal["crypto", "equity"], Annotated[int, Field(ge=0)]]] = Field(
        default_factory=dict
    )
    fills: KnowledgeFills

    @property
    def rule_id(self) -> str:
        return f"{self.knowledge}-v{self.rule_version}"

    def margin_seconds(self, provider: str, asset_class: str) -> int:
        by_class = self.margins.get(provider, {})
        return by_class.get(asset_class, self.default_margin_seconds)  # type: ignore[call-overload,no-any-return]


class BarSourceConfig(FirmModel):
    """Where the store's bars come from (`config/data/source.yaml`)."""

    source: Id
    bars: Literal["warehouse", "download"]


class RetentionConfig(FirmModel):
    """How long raw live trade captures are kept (`config/data/retention.yaml`)."""

    retention: Id
    live_trades_keep_days: int = Field(ge=1)


class NotifyConfig(FirmModel):
    """How alerts reach the owner (`config/notify.yaml`). Owner-editable."""

    notify: Id
    throttle_seconds: int = Field(ge=0)  # the same alert at most once per this
    attempts: int = Field(ge=1)  # delivery attempts per notification
    retry_seconds: float = Field(ge=0)
    drain_seconds: float = Field(gt=0)  # at shutdown, time left to send what's queued
    announce_start_stop: bool  # tell the owner when a run starts or stops


class BusConfig(FirmModel):
    """Where the message bus runs and how it keeps messages (`config/bus.yaml`).

    The server listens on `host` only; v1 keeps it on the loopback address
    (private network later, never the public internet). Owner-editable.
    """

    bus: Id
    host: Id
    port: int = Field(ge=1, le=65535)
    stream: Id  # one JetStream stream holding every firm subject
    max_age_days: float = Field(gt=0)  # the ledger is the record; the bus keeps a window
    duplicate_window_seconds: float = Field(gt=0)  # a re-sent message ID is dropped within it
    redeliver_seconds: float = Field(gt=0)  # after a handler fails
    publish_timeout_seconds: float = Field(gt=0)  # waiting for the server's ack
    risk_heartbeat_seconds: float = Field(gt=0)  # how often risk says it's alive
    decision_timeout_seconds: float = Field(gt=0)  # execution waits this long for risk

    @property
    def url(self) -> str:
        return f"nats://{self.host}:{self.port}"


class SizingConfig(FirmModel):
    """How much of equity a target of 1 holds in the verifier's backtest. It
    matches the risk profile's per-instrument cap, so a verdict's returns and
    drawdowns are what paper can actually earn (owner, 2026-11-18)."""

    position_pct: float = Field(gt=0, le=100)


class VerifierConfig(FirmModel):
    verifier: Id
    min_bars: int = Field(ge=10)
    sizing: SizingConfig
    lookahead: LookaheadThresholds
    oos: OosThresholds
    sensitivity: SensitivityThresholds
    costs: CostThresholds
    trials: TrialThresholds
    benchmark: BenchmarkThresholds | None = None  # None: the buy-and-hold check isn't run


# --------------------------------------------------------------------------- models


class ModelRef(FirmModel):
    # ollama: Ollama's API. openai_local: an OpenAI-compatible server on our own
    # machines (e.g. the DGX's fast server). Cloud providers only through Certo's
    # ladder (later); `egress.local_providers` says which of these are local.
    provider: Literal["ollama", "openai_local"]
    model: Id
    # how much the model reasons, passed to Certo's tasks: none sent when unset
    # (the server then uses the model's own default, which may be to think).
    # Through LiteLLM, Ollama gets `think: true` for low/medium/high, `think: false`
    # for any other value such as "minimal" (DECISIONS 2026-12-14); an
    # OpenAI-compatible server takes "none" to turn it off.
    reasoning_effort: Literal["none", "minimal", "low", "medium", "high"] | None = None
    # the model's name in Certo's own models file (CERTO_MODELS_FILE), which holds
    # its server address; Certo tasks name it instead of a LiteLLM id. Unset: the
    # LiteLLM id `provider/model` on the launcher's default server.
    certo_model: Id | None = None
    # used when this model's server doesn't answer or a call fails (owner,
    # 2026-12-18): one level, never a fallback of a fallback
    fallback: ModelRef | None = None

    @model_validator(mode="after")
    def _one_level(self) -> Self:
        if self.fallback is not None and self.fallback.fallback is not None:
            raise ValueError("a fallback model can't have its own fallback")
        return self


class AskConfig(FirmModel):
    approach: Literal["tools"]
    text_search: Literal["fulltext", "embeddings"]
    embeddings: ModelRef | None = None

    @model_validator(mode="after")
    def _embeddings_need_model(self) -> Self:
        if self.text_search == "embeddings" and self.embeddings is None:
            raise ValueError("text_search: embeddings needs an embeddings model")
        return self


class EgressConfig(FirmModel):
    """Firm rule 8, enforced by `firm.models.gateway`. A provider not listed in
    `local_providers` is a cloud provider. The budget is per calendar month (UTC)."""

    cloud_spend_budget_gbp: float = Field(ge=0)
    private_to_cloud: Literal["never", "per_run_opt_in"]
    log_every_cloud_call: Literal[True]
    local_providers: list[Id] = Field(min_length=1)


class ModelsConfig(FirmModel):
    """Which model serves each role. No model name may appear in code (golden rule 5)."""

    models: Id
    roles: dict[Literal["research", "fast_worker", "judge", "ask"], ModelRef]
    ask: AskConfig
    egress: EgressConfig

    @model_validator(mode="after")
    def _all_roles(self) -> Self:
        missing = {"research", "fast_worker", "judge", "ask"} - set(self.roles)
        if missing:
            raise ValueError(f"missing model roles: {sorted(missing)}")
        return self


# --------------------------------------------------------------------------- research


class DossierBudget(FirmModel):
    """What one researcher may spend on one strategy (M3; enforced by the manager)."""

    trials: int = Field(ge=1)
    wall_clock_hours: float = Field(gt=0)
    tokens: int = Field(ge=1)
    cloud_spend_gbp: float = Field(ge=0)  # never above the monthly egress budget


class PromotionGate(FirmModel):
    """When a verified strategy goes to paper by itself (M3, milestone plan M6)."""

    max_paper_strategies: int = Field(ge=1)
    max_correlation: float = Field(ge=0, le=1)  # with any strategy already in paper
    paper_allocation_pct: float = Field(gt=0, le=100)  # of paper capital, per new strategy

    @model_validator(mode="after")
    def _fits(self) -> Self:
        if self.max_paper_strategies * self.paper_allocation_pct > 100:
            raise ValueError(
                "max_paper_strategies x paper_allocation_pct exceeds 100% of paper capital"
            )
        return self


class ResearchConfig(FirmModel):
    """The research floor (`config/research.yaml`). Owner-editable; read by
    deterministic code only: no agent may read or change it (firm rule 3)."""

    research: Id
    researchers: int = Field(ge=1)  # running at once; the rest wait in a queue
    budgets: DossierBudget
    promotion: PromotionGate


# --------------------------------------------------------------------------- loader


class FirmConfig(FirmModel):
    jurisdiction: JurisdictionProfile
    markets: dict[str, MarketProfile]
    risk: RiskProfile

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        allowed = set(self.jurisdiction.allowed_venues)
        for name, m in self.markets.items():
            if isinstance(m.costs.commission, dict):
                missing = set(m.broker.live_venues()) - set(m.costs.commission)
                if missing:
                    raise ValueError(f"market {name}: no fee schedule for {sorted(missing)}")
            bad = set(m.broker.live_venues()) - allowed
            if bad:
                raise ValueError(f"market {name}: venues {sorted(bad)} not allowed by jurisdiction")
            limits = self.risk.markets.get(name)
            if limits is None:
                raise ValueError(f"market {name}: no limits in risk profile")
            if self.risk.limits.max_total_exposure_pct > 100 * self.jurisdiction.leverage_max:
                raise ValueError("total exposure above what the jurisdiction's leverage allows")
            if m.calendar == "24x7" and limits.exposure_cap_per_exchange_pct is None:
                raise ValueError(f"market {name}: crypto needs exposure_cap_per_exchange_pct")
        return self


def _read_yaml(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise ConfigError(f"missing profile: {path}")
    with path.open(encoding="utf-8") as fh:
        data = yaml.safe_load(fh)
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: top level must be a mapping")
    return data


def _validate[M: FirmModel](model: type[M], path: Path) -> M:
    try:
        return model.model_validate(_read_yaml(path))
    except ValidationError as exc:
        raise ConfigError(f"{path}: {exc}") from exc


def load_jurisdiction(path: Path) -> JurisdictionProfile:
    return _validate(JurisdictionProfile, path)


def load_market(path: Path) -> MarketProfile:
    profile = _validate(MarketProfile, path)
    if profile.market != path.stem:
        raise ConfigError(f"{path}: market {profile.market!r} must match the file name")
    return profile


def load_risk(path: Path) -> RiskProfile:
    profile = _validate(RiskProfile, path)
    if profile.risk_profile != path.stem:
        raise ConfigError(f"{path}: risk_profile {profile.risk_profile!r} must match the file name")
    return profile


def load_fee_schedule(root: Path, name: str) -> FeeSchedule:
    path = root / "fees" / f"{name}.yaml"
    fees = _validate(FeeSchedule, path)
    if fees.fee_schedule != name:
        raise ConfigError(f"{path}: fee_schedule {fees.fee_schedule!r} must match the file name")
    return fees


def load_verifier_config(root: Path, name: str = "default") -> VerifierConfig:
    path = root / "verify" / f"{name}.yaml"
    cfg = _validate(VerifierConfig, path)
    if cfg.verifier != name:
        raise ConfigError(f"{path}: verifier {cfg.verifier!r} must match the file name")
    return cfg


def load_data_quality(root: Path, name: str = "default") -> DataQualityConfig:
    path = root / "data" / f"{name}.yaml"
    if name == "default":
        path = root / "data" / "quality.yaml"
    cfg = _validate(DataQualityConfig, path)
    if cfg.quality != name:
        raise ConfigError(f"{path}: quality {cfg.quality!r} must be {name!r}")
    return cfg


def load_knowledge(root: Path) -> KnowledgeConfig:
    path = root / "data" / "knowledge.yaml"
    cfg = _validate(KnowledgeConfig, path)
    if cfg.knowledge != "default":
        raise ConfigError(f"{path}: knowledge {cfg.knowledge!r} must be 'default'")
    return cfg


def load_bar_source(root: Path) -> Literal["warehouse", "download"]:
    path = root / "data" / "source.yaml"
    cfg = _validate(BarSourceConfig, path)
    if cfg.source != "default":
        raise ConfigError(f"{path}: source {cfg.source!r} must be 'default'")
    return cfg.bars


def load_retention(root: Path) -> RetentionConfig:
    path = root / "data" / "retention.yaml"
    cfg = _validate(RetentionConfig, path)
    if cfg.retention != "default":
        raise ConfigError(f"{path}: retention {cfg.retention!r} must be 'default'")
    return cfg


def load_notify(root: Path, name: str = "default") -> NotifyConfig:
    path = root / "notify.yaml" if name == "default" else root / f"notify-{name}.yaml"
    cfg = _validate(NotifyConfig, path)
    if cfg.notify != name:
        raise ConfigError(f"{path}: notify {cfg.notify!r} must be {name!r}")
    return cfg


def load_research_config(root: Path, name: str = "default") -> ResearchConfig:
    path = root / "research.yaml" if name == "default" else root / f"research-{name}.yaml"
    cfg = _validate(ResearchConfig, path)
    if cfg.research != name:
        raise ConfigError(f"{path}: research {cfg.research!r} must be {name!r}")
    monthly = load_models_config(root).egress.cloud_spend_budget_gbp
    if cfg.budgets.cloud_spend_gbp > monthly:
        raise ConfigError(
            f"{path}: a dossier's cloud spend (£{cfg.budgets.cloud_spend_gbp}) is above the "
            f"monthly cloud budget in models.yaml (£{monthly})"
        )
    return cfg


def load_bus(root: Path, name: str = "default") -> BusConfig:
    path = root / "bus.yaml" if name == "default" else root / f"bus-{name}.yaml"
    cfg = _validate(BusConfig, path)
    if cfg.bus != name:
        raise ConfigError(f"{path}: bus {cfg.bus!r} must be {name!r}")
    return cfg


def load_models_config(root: Path) -> ModelsConfig:
    return _validate(ModelsConfig, root / "models.yaml")


def load_config(
    root: Path, jurisdiction: str, markets: list[str], risk: str = "default"
) -> FirmConfig:
    """Load one jurisdiction, the named markets and one risk profile from a `config/` root."""
    j = load_jurisdiction(root / "jurisdictions" / f"{jurisdiction}.yaml")
    ms = {m: load_market(root / "markets" / f"{m}.yaml") for m in markets}
    r = load_risk(root / "risk" / f"{risk}.yaml")
    try:
        return FirmConfig(jurisdiction=j, markets=ms, risk=r)
    except ValidationError as exc:
        raise ConfigError(str(exc)) from exc
