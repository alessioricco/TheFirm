"""The verification desk: candidate + dataset version -> `Verdict` + report.

Order: in-sample checks first (lookahead, costs, sensitivity, trial count).
The hidden out-of-sample period is opened only if they all pass, so a
strategy can't spend its one opening on a version that is already rejected.

The report is deterministic: no wall-clock time, sorted keys, fixed float
rounding. Same dataset version + same candidate + same state -> same bytes.
The verdict ID is the hash of the report body, and `issued_at` lives only on
the `Verdict` object (which goes to the ledger), never in the report.

Exit codes: 0 pass, 1 fail, 2 unverified.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import numpy as np
import pandas as pd

from firm import __version__
from firm.core.config import FeeSchedule, KnowledgeConfig, MarketProfile, VerifierConfig
from firm.core.domain import (
    CheckResult,
    CheckStatus,
    LedgerEventType,
    StrategyCandidate,
    TrialRecord,
    Verdict,
    VerdictOutcome,
)
from firm.core.events import NULL_SINK, EventSink
from firm.core.timeframes import periods_per_year, tf_seconds
from firm.sandbox.client import SandboxError
from firm.verify.backtest import FillDelay, metrics
from firm.verify.boundary import Split, hidden_split
from firm.verify.checks import benchmark, costs, lookahead, oos, sensitivity, trials
from firm.verify.context import VerifyContext
from firm.verify.state import OosVault, TrialRegistry, oos_scope
from firm.verify.strategy import Strategy

EXIT_CODES = {VerdictOutcome.PASS: 0, VerdictOutcome.FAIL: 1, VerdictOutcome.UNVERIFIED: 2}
IN_SAMPLE_CHECKS = (lookahead, costs, benchmark, sensitivity, trials)


def in_sample_checks(config: VerifierConfig) -> tuple[Any, ...]:
    """The in-sample checks this config runs (buy and hold only when configured)."""
    return tuple(m for m in IN_SAMPLE_CHECKS if m is not benchmark or config.benchmark)


def cost_bps(market: MarketProfile, fees: FeeSchedule) -> float:
    """Cost per unit of exposure traded: taker fee + half the spread + slippage."""
    return fees.taker_bps + market.costs.spread_bps / 2 + market.costs.slippage_bps


def _delay_key(delay: FillDelay | None) -> str:
    """The fill model in the OOS config key: margin-0 keys stay what they were."""
    return "" if delay is None else f"|margin{delay.margin_s}|lookback{delay.lookback}"


def fill_delay_for(margin_s: int, tf: str, knowledge: KnowledgeConfig) -> FillDelay | None:
    """The fill delay of a dataset with this margin (None for margin 0)."""
    if margin_s == 0:
        return None
    return FillDelay(
        margin_s=margin_s, bar_s=tf_seconds(tf), lookback=knowledge.fills.vol_lookback_bars
    )


def split_in_sample(bars: pd.DataFrame, fraction: float) -> int:
    """Index of the first hidden bar: the last `fraction` of the window is held back."""
    return len(bars) - round(len(bars) * fraction)


def resolve_split(
    bars: pd.DataFrame,
    fraction: float,
    vault: OosVault,
    strategy_id: str,
    scope: str,
    boundary_keys: Sequence[str],
) -> Split:
    """The first hidden bar with the asset boundaries applied (none without keys)."""
    index = split_in_sample(bars, fraction)
    if not boundary_keys:
        return Split(index, "fraction", False)
    opened, opened_from = vault.opening(strategy_id, scope)
    return hidden_split(
        bars,
        index,
        keys=boundary_keys,
        boundaries=vault.boundaries(),
        opened=opened,
        opened_from=opened_from,
    )


def bars_fingerprint(bars: pd.DataFrame) -> str:
    """SHA-256 of exactly the bars a verification read: times and OHLCV, fixed byte order.

    Two dataset versions holding the same bars (e.g. after re-normalising) give
    the same fingerprint; any changed, added or removed bar changes it."""
    h = hashlib.sha256(f"bars:{len(bars)}".encode())
    for col in ("open_time", "close_time"):
        h.update(np.ascontiguousarray(pd.DatetimeIndex(bars[col]).asi8, dtype="<i8").tobytes())
    for col in ("open", "high", "low", "close", "volume"):
        h.update(np.ascontiguousarray(bars[col].to_numpy(dtype=float), dtype="<f8").tobytes())
    return h.hexdigest()


def candidate_key(code_sha256: str, params: Mapping[str, Any], fingerprint: str) -> str:
    """What makes a candidate *this* candidate: its code, parameters and the bars it saw."""
    blob = json.dumps(
        {"code": code_sha256, "params": dict(params), "bars": fingerprint}, sort_keys=True
    )
    return hashlib.sha256(blob.encode()).hexdigest()


def legacy_candidate_key(
    code_sha256: str, params: Mapping[str, Any], dataset_version: str, window: list[str]
) -> str:
    """The key used before 2026-11-16 (dataset version + window), to recognise old openings."""
    blob = json.dumps(
        {"code": code_sha256, "params": dict(params), "dataset": dataset_version, "window": window},
        sort_keys=True,
    )
    return hashlib.sha256(blob.encode()).hexdigest()


def _round(x: Any) -> Any:
    if isinstance(x, float):
        if not math.isfinite(x):
            return None
        return float(f"{x:.10g}")
    if isinstance(x, dict):
        return {k: _round(v) for k, v in x.items()}
    if isinstance(x, list | tuple):
        return [_round(v) for v in x]
    return x


@dataclass(frozen=True)
class VerificationResult:
    verdict: Verdict
    report: bytes  # canonical JSON, byte-reproducible

    @property
    def exit_code(self) -> int:
        return EXIT_CODES[self.verdict.outcome]


def verify(
    *,
    candidate: StrategyCandidate,
    strategy: Strategy,
    bars: pd.DataFrame,
    dataset_version: str,
    venue: str,
    market: MarketProfile,
    fees: FeeSchedule,
    config: VerifierConfig,
    config_sha256: str,
    registry: TrialRegistry,
    vault: OosVault,
    now: datetime,
    sink: EventSink = NULL_SINK,
    data_issues: Sequence[str] = (),
    quality_rule: str | None = None,
    quarantined: int = 0,
    equivalent_keys: Mapping[str, str] | None = None,
    trial_periods: Callable[[TrialRecord], float | None] | None = None,
    boundary_keys: Sequence[str] = (),
    fill_delay: FillDelay | None = None,
) -> VerificationResult:
    """`bars` are the whole evaluation window from the dataset (as_of applied).
    `boundary_keys` are the assets the bars follow (`firm.verify.boundary`): the
    hidden period starts no later than their earliest boundary. `fill_delay`:
    the dataset's knowledge margin, which every fill pays for (None: margin 0)."""
    if fill_delay is not None and fill_delay.margin_s == 0:
        fill_delay = None  # margin 0: the report and every number as before
    params: Mapping[str, Any] = candidate.spec.parameters
    scope = oos_scope(candidate.strategy_id, candidate.spec.instruments, candidate.spec.timeframe)
    hidden = resolve_split(
        bars, config.oos.fraction, vault, candidate.strategy_id, scope, boundary_keys
    )
    split = hidden.index
    window = [bars["open_time"].iloc[0].isoformat(), bars["close_time"].iloc[-1].isoformat()]
    fingerprint = bars_fingerprint(bars)
    ctx = VerifyContext(
        strategy=strategy,
        params=params,
        strategy_id=candidate.strategy_id,
        candidate_key=candidate_key(candidate.code_sha256, params, fingerprint),
        legacy_keys=(legacy_candidate_key(candidate.code_sha256, params, dataset_version, window),),
        scope=scope,
        config_key=hashlib.sha256(
            f"{cost_bps(market, fees)!r}|{config_sha256}{_delay_key(fill_delay)}".encode()
        ).hexdigest()[:16],
        trial_ids=candidate.trial_ids,
        dataset_version=dataset_version,
        in_sample=bars.iloc[:split].reset_index(drop=True),
        full=bars.reset_index(drop=True),
        cost_bps=cost_bps(market, fees),
        position=config.sizing.position_pct / 100,
        periods_per_year=periods_per_year(market.calendar, candidate.spec.timeframe),
        config=config,
        registry=registry,
        vault=vault,
        now=now,
        equivalent_keys=dict(equivalent_keys or {}),
        trial_periods=trial_periods or (lambda _t: None),
        boundary_keys=tuple(boundary_keys),
        fill_delay=fill_delay,
    )

    quality = CheckResult(
        name="data_quality",
        status=CheckStatus.NOT_RUN if data_issues else CheckStatus.PASSED,
        detail=(
            f"{len(data_issues)} implausible bar(s) in the window, e.g. {data_issues[0]}; "
            "nothing was judged and no trial was counted"
            if data_issues
            else f"no implausible bars; {quarantined} quarantined by the normaliser"
            f" (rule {quality_rule})"
        ),
        metrics={"implausible": float(len(data_issues)), "quarantined": float(quarantined)},
    )
    results: list[CheckResult] = [quality]
    sandbox_failed: str | None = None
    if data_issues:
        why = "data quality: the window has implausible bars; fix the data first"
        for mod in (*in_sample_checks(config), oos):
            results.append(CheckResult(name=mod.NAME, status=CheckStatus.NOT_RUN, detail=why))
    elif split < config.min_bars:
        why = f"only {split} in-sample bars (min {config.min_bars}); nothing was judged"
        for mod in (*in_sample_checks(config), oos):
            results.append(CheckResult(name=mod.NAME, status=CheckStatus.NOT_RUN, detail=why))
    else:
        try:
            _run_checks(ctx, split, results)
        except SandboxError as exc:
            # The sandbox broke, not the strategy: what ran stays, nothing else is
            # judged, and the verdict can only be UNVERIFIED (see `sandbox_failed`).
            sandbox_failed = f"sandbox failed, nothing more was judged: {str(exc).splitlines()[0]}"
            done = {r.name for r in results}
            for mod in (*in_sample_checks(config), oos):
                if mod.NAME not in done:
                    results.append(
                        CheckResult(
                            name=mod.NAME, status=CheckStatus.NOT_RUN, detail=sandbox_failed
                        )
                    )

    results = [
        CheckResult(name=r.name, status=r.status, detail=r.detail, metrics=_round(r.metrics))
        for r in results
    ]
    statuses = {r.status for r in results}
    outcome = (
        VerdictOutcome.UNVERIFIED
        if sandbox_failed
        else VerdictOutcome.FAIL
        if CheckStatus.FAILED in statuses
        else VerdictOutcome.UNVERIFIED
        if CheckStatus.NOT_RUN in statuses
        else VerdictOutcome.PASS
    )
    body: dict[str, Any] = {
        "firm_version": __version__,
        "verifier": {"name": config.verifier, "config_sha256": config_sha256},
        "candidate": {
            "candidate_id": candidate.candidate_id,
            "strategy_id": candidate.strategy_id,
            "version": candidate.version,
            "code_sha256": candidate.code_sha256,
            "parameters": dict(params),
            "trial_ids": list(candidate.trial_ids),
        },
        "data": {
            "dataset_version": dataset_version,
            "venue": venue,
            "instruments": list(candidate.spec.instruments),
            "timeframe": candidate.spec.timeframe,
            "window": window,
            "bars_sha256": fingerprint,
            "hidden_from": bars["open_time"].iloc[split].isoformat() if split < len(bars) else None,
            "bars_in_sample": split,
            "bars_hidden": len(bars) - split,
            "quality_rule": quality_rule,
            "quarantined": quarantined,
            **({"boundary": hidden.report(boundary_keys)} if boundary_keys else {}),
            **({"knowledge_margin_s": fill_delay.margin_s} if fill_delay else {}),
        },
        "costs": _round(
            {
                "market": market.market,
                "fee_schedule": fees.fee_schedule,
                "fee_source": fees.source,
                "fee_as_of": fees.as_of.isoformat(),
                "cost_bps_per_unit_traded": ctx.cost_bps,
                **(
                    {
                        "margin_cost": {
                            "method": "expected_abs_move",
                            "margin_s": fill_delay.margin_s,
                            "vol_lookback_bars": fill_delay.lookback,
                        }
                    }
                    if fill_delay
                    else {}
                ),
            }
        ),
        "sizing": {"position_pct": config.sizing.position_pct},
        "checks": [r.model_dump(mode="json") for r in results],
        "outcome": outcome.value,
    }
    verdict_id = "v-" + hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()[:16]
    body["verdict_id"] = verdict_id
    report = (json.dumps(body, sort_keys=True, indent=1) + "\n").encode()
    summary = "; ".join(f"{r.name}={r.status.value}" for r in results)
    verdict = Verdict(
        verdict_id=verdict_id,
        candidate_id=candidate.candidate_id,
        strategy_id=candidate.strategy_id,
        dataset_version=dataset_version,
        outcome=outcome,
        checks=tuple(results),
        report=f"{outcome.value}: {summary}",
        issued_at=now,
    )
    emit_verdict(sink, json.loads(report))
    return VerificationResult(verdict=verdict, report=report)


def emit_verdict(sink: EventSink, body: dict[str, Any]) -> None:
    payload = verdict_event_payload(body)
    sink.emit(
        LedgerEventType.VERDICT,
        f"{payload['outcome']} for {payload['strategy_id']} on {payload['dataset_version']}",
        payload,
        event_id=f"verdict:{payload['verdict_id']}",
    )


def _run_checks(ctx: VerifyContext, split: int, results: list[CheckResult]) -> None:
    """The in-sample checks, then the hidden out-of-sample one if they all passed.
    A check that raises fails, except a `SandboxError`, which the caller handles."""
    for mod in in_sample_checks(ctx.config):
        try:
            results.append(mod.run(ctx))
        except SandboxError:
            raise
        except Exception as exc:
            results.append(
                CheckResult(
                    name=mod.NAME, status=CheckStatus.FAILED, detail=f"check raised {exc!r}"
                )
            )
    if not all(r.status is CheckStatus.PASSED for r in results):
        results.append(
            CheckResult(
                name=oos.NAME,
                status=CheckStatus.NOT_RUN,
                detail="in-sample checks failed; out-of-sample kept closed",
            )
        )
        return
    is_sharpe = metrics(ctx.in_sample_backtest(), 0, split, ctx.periods_per_year)["sharpe"]
    try:
        results.append(oos.run(ctx, is_sharpe))
    except SandboxError:
        raise
    except Exception as exc:
        results.append(
            CheckResult(name=oos.NAME, status=CheckStatus.FAILED, detail=f"check raised {exc!r}")
        )


def verdict_event_payload(body: dict[str, Any]) -> dict[str, Any]:
    """The ledger's record of a verdict: deterministic (no wall-clock time), so the
    same verdict emitted twice is one event. The full report stays in the state store;
    its hash ties the two together."""
    report_bytes = (json.dumps(body, sort_keys=True, indent=1) + "\n").encode()
    return {
        "verdict_id": body["verdict_id"],
        "outcome": body["outcome"],
        "strategy_id": body["candidate"]["strategy_id"],
        "candidate_id": body["candidate"]["candidate_id"],
        "code_sha256": body["candidate"]["code_sha256"],
        "dataset_version": body["data"]["dataset_version"],
        "bars_sha256": body["data"].get("bars_sha256"),
        "checks": {c["name"]: c["status"] for c in body["checks"]},
        "report_sha256": hashlib.sha256(report_bytes).hexdigest(),
    }
