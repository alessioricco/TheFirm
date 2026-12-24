"""Returns for trials counted before the verifier kept them (effective trials, phase 2).

The effective trial count (`firm.verify.effective`) clusters trials by their
returns; a trial without stored returns is its own cluster. This module gives
an older trial its returns by running the **same backtest** again, and
**counts nothing**: it never calls `TrialRegistry.record`.

A recomputed backtest is attached to a recorded trial only when both hold:

1. its trial ID matches: the ID is a hash of strategy name, code, parameters
   and the exact bars read, so the code, parameters and window are the same;
2. its per-bar Sharpe equals the recorded one (to 1e-10): costs, sizing and
   the in-sample split (config that the ID doesn't cover) were the same too.

Anything else is reported and left alone. The windows tried are the ones the
two trial-recording paths use (`docs/plans/effective-trials.md` phase 2):

- research backtests (`verify.research`): the research view as of the
  trial's `recorded_at` (its `now`), capped at the hidden period;
- manual verifications (`verify.runner`): the whole series (no `--as-of`),
  as of `recorded_at`, or as of the end of a stored report's window.

Every bar series in the trial's dataset is tried. Strategy code runs as in
verification: from the private store only in the sandbox.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import pandas as pd

from firm.core.config import (
    load_config,
    load_fee_schedule,
    load_knowledge,
    load_verifier_config,
)
from firm.core.domain import TrialRecord
from firm.core.timeframes import periods_per_year
from firm.data.dataset import open_dataset
from firm.verify.backtest import metrics, run_backtest
from firm.verify.effective import ReturnSeries
from firm.verify.state import TrialRegistry
from firm.verify.strategy import LoadedStrategy, load_strategy, private_root, sandbox_policy
from firm.verify.verifier import bars_fingerprint, cost_bps, fill_delay_for, split_in_sample

FAR_FUTURE = datetime(2262, 1, 1, tzinfo=UTC)  # the runner's default --as-of
SHARPE_TOLERANCE = 1e-10  # float noise across library versions, nothing more

Status = Literal["attached", "has_returns", "no_match", "sharpe_differs", "no_sharpe"]


@dataclass(frozen=True)
class Backfilled:
    trial_id: str
    status: Status
    detail: str


def _h(obj: Any) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, default=str).encode()).hexdigest()


def _trial_id(name: str, code: str, params: dict[str, Any], bars: pd.DataFrame) -> str:
    return "t-" + _h([name, code, params, bars_fingerprint(bars)])[:16]


@dataclass(frozen=True)
class _Window:
    kind: Literal["research", "manual"]
    venue: str
    instrument: str
    tf: str
    bars: pd.DataFrame  # the bars the trial ID covers
    split: int  # the backtest runs on bars[:split]
    margin_s: int = 0  # the dataset's knowledge margin: fills pay for it


def _report_ends(state: Path, strategy_id: str, dataset_version: str) -> list[datetime]:
    ends = []
    for path in sorted((state / "reports").glob("v-*.json")):
        try:
            body = json.loads(path.read_text())
            if (
                body["candidate"]["strategy_id"] == strategy_id
                and body["data"]["dataset_version"] == dataset_version
            ):
                ends.append(datetime.fromisoformat(body["data"]["window"][1]))
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return ends


def _windows(
    trial: TrialRecord, data_root: Path, oos_fraction: float, report_ends: Iterable[datetime]
) -> Iterable[_Window]:
    ds = open_dataset(data_root, trial.dataset_version)
    margin = ds.margin_seconds()
    series = sorted(
        {
            (f.venue, f.instrument, f.tf)
            for f in ds.manifest.files
            if f.kind == "bars" and f.tf and f.derived_from is None
        }
    )
    for venue, instrument, tf in series:
        # research: the view as of the trial's `now`, before the hidden period
        window = ds.bars(venue, instrument, tf, as_of=trial.recorded_at)
        if not window.empty:
            hidden_from = window["open_time"].iloc[split_in_sample(window, oos_fraction)]
            view = ds.capped(hidden_from.to_pydatetime()).bars(
                venue,
                instrument,
                tf,
                as_of=hidden_from.to_pydatetime() - timedelta(microseconds=1),
            )
            if not view.empty:
                yield _Window("research", venue, instrument, tf, view, len(view), margin)
        # manual: the whole window as of a time, in-sample backtest
        for as_of in (FAR_FUTURE, trial.recorded_at, *report_ends):
            bars = ds.bars(venue, instrument, tf, as_of=as_of)
            if not bars.empty:
                yield _Window(
                    "manual",
                    venue,
                    instrument,
                    tf,
                    bars,
                    split_in_sample(bars, oos_fraction),
                    margin,
                )


def backfill_returns(
    *,
    strategy_path: Path,
    class_name: str,
    data_root: Path,
    config_root: Path,
    jurisdiction: str,
    market: str,
    state: Path,
    verifier_name: str = "default",
    sandbox: bool = False,
    dry_run: bool = False,
) -> list[Backfilled]:
    """Attach returns to every recorded trial of this strategy that lacks them
    and that the same backtest reproduces exactly. Counts no trial."""
    policy = sandbox_policy(
        strategy_path, data_root=data_root, hidden=(state, config_root.parent), force=sandbox
    )
    loaded = load_strategy(
        strategy_path, class_name, sandbox=policy, private_root=private_root(data_root)
    )
    try:
        return _backfill(
            loaded,
            data_root=data_root,
            config_root=config_root,
            jurisdiction=jurisdiction,
            market=market,
            state=state,
            verifier_name=verifier_name,
            dry_run=dry_run,
        )
    finally:
        loaded.close()


def _backfill(
    loaded: LoadedStrategy,
    *,
    data_root: Path,
    config_root: Path,
    jurisdiction: str,
    market: str,
    state: Path,
    verifier_name: str,
    dry_run: bool,
) -> list[Backfilled]:
    cfg = load_config(config_root, jurisdiction, [market])
    profile = cfg.markets[market]
    vcfg = load_verifier_config(config_root, verifier_name)
    registry = TrialRegistry(state)
    have, _ = registry.returns()
    name, code = loaded.strategy.name, loaded.code_sha256
    out: list[Backfilled] = []
    seen: set[str] = set()
    for trial in registry.all():
        # an ID recorded under an old scheme is linked to its current one
        tid = registry.canonical(trial.trial_id)
        if trial.strategy_id != name or tid in seen:
            continue
        seen.add(tid)
        if tid in have:
            out.append(Backfilled(tid, "has_returns", "already has returns"))
            continue
        recorded = trial.metrics.get("sharpe_per_bar")
        if recorded is None:
            out.append(Backfilled(tid, "no_sharpe", "no Sharpe (an OOS opening)"))
            continue
        p = dict(loaded.strategy.default_params) | dict(trial.parameters)
        ends = _report_ends(state, name, trial.dataset_version)
        found = None
        for w in _windows(trial, data_root, vcfg.oos.fraction, ends):
            if _trial_id(name, code, p, w.bars) == tid:
                found = w
                break
        if found is None:
            out.append(
                Backfilled(
                    tid,
                    "no_match",
                    "no window of this code reproduces the trial ID (code changed, "
                    "or a window this tool doesn't try)",
                )
            )
            continue
        fees = load_fee_schedule(config_root, profile.costs.fee_schedule_for(found.venue))
        ppy = periods_per_year(profile.calendar, found.tf)
        bars = found.bars.iloc[: found.split].reset_index(drop=True)
        result = run_backtest(
            bars,
            loaded.strategy.signals(bars.copy(), p),
            cost_bps=cost_bps(profile, fees),
            position=vcfg.sizing.position_pct / 100,
            delay=fill_delay_for(found.margin_s, found.tf, load_knowledge(config_root)),
        )
        sharpe = metrics(result, 0, len(bars), ppy)["sharpe_per_bar"]
        where = f"{found.kind} window, {found.venue}:{found.instrument} {found.tf}"
        if abs(sharpe - recorded) > SHARPE_TOLERANCE:
            out.append(
                Backfilled(
                    tid,
                    "sharpe_differs",
                    f"{where}: same ID but another Sharpe (costs or config changed since)",
                )
            )
            continue
        if not dry_run:
            registry.attach_returns(tid, ReturnSeries.from_backtest(bars, result.net, ppy))
        out.append(
            Backfilled(
                tid,
                "attached",
                f"{where}: {'would attach' if dry_run else 'attached'} {len(bars) - 1} returns",
            )
        )
    return out
