"""Append-only verifier state: the global trial registry and the OOS vault.

Both are JSON-lines files under `$FIRM_STATE_ROOT` (default `./state`,
git-ignored). Nothing is ever rewritten; they move into the ledger in
milestone 2.

- Trial registry (firm rule 5): every trial, across all experiments, is
  counted once (idempotent on `trial_id`). The verifier corrects for the
  global count, so more searching raises the bar.
- OOS vault (firm rule 4): the final out-of-sample period is opened once per
  strategy, instrument and timeframe (the *scope*), by the verifier only, and
  every attempt is logged. Re-verifying the identical candidate is a *replay*
  (nothing new is learnt) and must reproduce the sealed result; any other
  version in the same scope is refused. Results are sealed per verifier
  configuration (`config_key`: costs + thresholds), so changing fees or
  thresholds gives an unchanged strategy a new seal instead of a false
  "does not reproduce". Each first opening is also recorded
  as a trial, so trying a strategy on many instruments raises the bar.
  Events written before scopes existed have no `scope` and keep blocking the
  whole strategy (the strict reading).
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

import numpy as np

from firm.core.domain import LedgerEventType, TrialRecord
from firm.core.events import NULL_SINK, EventSink
from firm.core.moved import refuse_if_moved
from firm.verify.effective import ReturnSeries
from firm.verify.stats import rescale_sharpe

STATE_ROOT_ENV = "FIRM_STATE_ROOT"


def state_root(explicit: Path | str | None = None) -> Path:
    if explicit is not None:
        return Path(explicit)
    env = os.environ.get(STATE_ROOT_ENV)
    return Path(env) if env else Path.cwd() / "state"


STATE_SCHEMA_VERSION = 1
"""Version of the state files' layout. Bump on any incompatible change; old
state is then refused instead of misread (migrate it, or start a new root)."""


class StateVersionError(RuntimeError):
    """The state directory was written by an incompatible version."""


def check_state_version(root: Path, *, create: bool) -> None:
    marker = root / "STATE_VERSION"
    if marker.is_file():
        found = marker.read_text().strip()
        if found != str(STATE_SCHEMA_VERSION):
            raise StateVersionError(
                f"{root}: state schema {found}, this code expects {STATE_SCHEMA_VERSION}"
            )
    elif create:
        root.mkdir(parents=True, exist_ok=True)
        marker.write_text(f"{STATE_SCHEMA_VERSION}\n")


def _append(path: Path, record: dict[str, Any]) -> None:
    refuse_if_moved(path)  # one writer: state that moved is read-only here
    check_state_version(path.parent, create=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, sort_keys=True) + "\n")


def _read(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    check_state_version(path.parent, create=False)
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def resolve(aliases: Mapping[str, str], key: str) -> str:
    """Follow an alias chain (a -> b -> c) to its end; a cycle stops where it repeats."""
    seen = {key}
    while key in aliases and aliases[key] not in seen:
        key = aliases[key]
        seen.add(key)
    return key


class TrialRegistry:
    """Global trial count. Trial IDs recorded under an old scheme can be linked to
    their new ID by an append-only alias (`trial_aliases.jsonl`); every trial is
    counted once under its canonical ID."""

    def __init__(self, root: Path, *, sink: EventSink = NULL_SINK) -> None:
        self.path = root / "trials.jsonl"
        self.alias_path = root / "trial_aliases.jsonl"
        self.returns_path = root / "trial_returns.jsonl"
        self.returns_dir = root / "trial_returns"
        self.sink = sink

    def _aliases(self) -> dict[str, str]:
        return {a["from"]: a["to"] for a in _read(self.alias_path)}

    def canonical(self, trial_id: str) -> str:
        """The ID a trial is counted under (old IDs follow their alias chain)."""
        return resolve(self._aliases(), trial_id)

    def alias(self, old_id: str, new_id: str) -> None:
        """Link a trial ID to its canonical ID (idempotent). An ID already linked
        is extended from the end of its chain, so each ID is linked at most once."""
        aliases = self._aliases()
        old_id = resolve(aliases, old_id)
        if old_id != resolve(aliases, new_id):
            record = {"from": old_id, "to": new_id}
            _append(self.alias_path, record)
            emit_trial_alias(self.sink, record)

    def record(self, trial: TrialRecord, returns: ReturnSeries | None = None) -> bool:
        """Count a trial. Returns False if it was already counted.

        `returns` (the trial's per-bar net returns) are kept for the effective
        trial count (`firm.verify.effective`), written before the trial is
        counted. A trial counted before returns were kept gets them the next
        time the same backtest runs: its ID (code, parameters, bars) proves
        it is the same trial."""
        if returns is not None:
            self.attach_returns(trial.trial_id, returns)
        if trial.trial_id in self.ids():
            return False
        record = trial.model_dump(mode="json")
        _append(self.path, record)
        emit_trial(self.sink, record)
        return True

    def all(self) -> list[TrialRecord]:
        return [TrialRecord.model_validate(r) for r in _read(self.path)]

    def attach_returns(self, trial_id: str, returns: ReturnSeries) -> bool:
        """Keep a trial's returns: a write-once file named by its hash, and one
        index line per trial (append-only; the first one counts). Returns False
        if the trial already has returns."""
        if trial_id in {e["trial_id"] for e in _read(self.returns_path)}:
            return False
        body = json.dumps(
            {
                "close_ns": [int(x) for x in returns.close_ns],
                "net": [float(x) for x in returns.net],
                "periods_per_year": float(returns.periods_per_year),
            },
            sort_keys=True,
        ).encode()
        digest = hashlib.sha256(body).hexdigest()
        check_state_version(self.returns_path.parent, create=True)
        self.returns_dir.mkdir(parents=True, exist_ok=True)
        path = self.returns_dir / f"{digest}.json"
        if not path.is_file():
            tmp = path.with_suffix(".tmp")
            tmp.write_bytes(body)
            tmp.replace(path)
        _append(
            self.returns_path,
            {"trial_id": trial_id, "sha256": digest, "bars": len(returns.net)},
        )
        return True

    def returns(self) -> tuple[dict[str, ReturnSeries], list[str]]:
        """Stored returns by canonical trial ID, and the IDs whose file is
        missing or doesn't match its recorded hash (left out: unlinked)."""
        aliases = self._aliases()
        out: dict[str, ReturnSeries] = {}
        broken: list[str] = []
        for e in _read(self.returns_path):
            tid = resolve(aliases, e["trial_id"])
            if tid in out:
                continue
            path = self.returns_dir / f"{e['sha256']}.json"
            try:
                body = path.read_bytes()
            except OSError:
                broken.append(tid)
                continue
            if hashlib.sha256(body).hexdigest() != e["sha256"]:
                broken.append(tid)
                continue
            d = json.loads(body)
            out[tid] = ReturnSeries(
                close_ns=np.asarray(d["close_ns"], dtype=np.int64),
                net=np.asarray(d["net"], dtype=float),
                periods_per_year=d["periods_per_year"],
            )
        return out, sorted(set(broken) - set(out))

    def raw_ids(self) -> set[str]:
        return {r["trial_id"] for r in _read(self.path)}

    def ids(self) -> set[str]:
        aliases = self._aliases()
        return {resolve(aliases, i) for i in self.raw_ids()}

    def count(self) -> int:
        return len(self.ids())

    def scaled_sharpes(
        self, to_periods: float, periods_of: Callable[[TrialRecord], float | None]
    ) -> tuple[list[float], int]:
        """Every trial's per-bar Sharpe on bars `to_periods` per year, and how many
        trials with a Sharpe could not be put on that scale (left out).

        A trial's bars per year come from its record (`periods_per_year`,
        recorded since 2026-11-19) or, for older trials, from `periods_of`
        (their dataset version). Trials without a Sharpe (OOS openings) are
        counted towards n elsewhere and play no part here."""
        out: list[float] = []
        unscaled = 0
        for t in self.all():
            if "sharpe_per_bar" not in t.metrics:
                continue
            frm = t.metrics.get("periods_per_year") or periods_of(t)
            if not frm:
                unscaled += 1
                continue
            out.append(rescale_sharpe(t.metrics["sharpe_per_bar"], frm, to_periods))
        return out, unscaled

    def scaled_sharpes_by_id(
        self, to_periods: float, periods_of: Callable[[TrialRecord], float | None]
    ) -> tuple[dict[str, float], int]:
        """`scaled_sharpes`, keyed by canonical trial ID (the first record of an
        ID counts, as in the count)."""
        aliases = self._aliases()
        out: dict[str, float] = {}
        unscaled = 0
        for t in self.all():
            if "sharpe_per_bar" not in t.metrics:
                continue
            frm = t.metrics.get("periods_per_year") or periods_of(t)
            if not frm:
                unscaled += 1
                continue
            tid = resolve(aliases, t.trial_id)
            if tid not in out:
                out[tid] = rescale_sharpe(t.metrics["sharpe_per_bar"], frm, to_periods)
        return out, unscaled


Access = Literal["first_opening", "replay", "refused"]


def oos_scope(strategy_id: str, instruments: tuple[str, ...] | list[str], timeframe: str) -> str:
    """The unit the hidden period is opened for: strategy | instrument(s) | timeframe."""
    return f"{strategy_id}|{'+'.join(instruments)}|{timeframe}"


def opening_trial_id(scope: str, candidate_key: str) -> str:
    """Deterministic trial ID of an OOS first opening (idempotent in the registry)."""
    return "oos-" + hashlib.sha256(f"{scope}|{candidate_key}".encode()).hexdigest()[:16]


@dataclass(frozen=True)
class Opening:
    access: Access
    sealed_hash: str | None  # for replays: the result the first opening produced


class OosVault:
    def __init__(self, root: Path, *, sink: EventSink = NULL_SINK) -> None:
        self.path = root / "oos_openings.jsonl"
        # boundaries per asset (verify.boundary): their own append-only log, so the
        # openings log keeps exactly the events firm rule 4 is about
        self.boundary_path = root / "oos_boundaries.jsonl"
        self.sink = sink

    def _log(self, record: dict[str, Any]) -> None:
        _append(self.path, record)
        emit_vault_event(self.sink, record)

    def events(self) -> list[dict[str, Any]]:
        return _read(self.path)

    def request(
        self,
        *,
        strategy_id: str,
        scope: str,
        candidate_key: str,
        dataset_version: str,
        window: list[str],
        at: datetime,
        config_key: str = "",
        legacy_keys: tuple[str, ...] = (),
        equivalent_keys: Mapping[str, str] | None = None,
        hidden_from: datetime | None = None,
    ) -> Opening:
        """Log an opening attempt and say whether the OOS data may be used.

        Candidate keys are compared after resolving `alias` events, and a
        first opening recorded under one of `legacy_keys` (the pre-content
        key of the same candidate) is linked to `candidate_key` by a new
        `alias` event: append-only, nothing is rewritten. `equivalent_keys`
        maps an opened key to the reason it is the same candidate (proved by
        the caller, e.g. a difference of quarantined bars only); it is linked
        the same way, with the reason recorded."""
        events = self.events()
        aliases = {e["from"]: e["to"] for e in events if e["event"] == "alias"}

        def canon(key: str) -> str:
            return resolve(aliases, key)

        firsts = [
            e
            for e in events
            if e["event"] == "first_opening"
            and e["strategy_id"] == strategy_id
            and e.get("scope", scope) == scope  # no scope = legacy: whole strategy
        ]
        sealed: str | None = None
        if not firsts:
            access: Access = "first_opening"
        else:
            opened = firsts[0]["candidate_key"]
            equivalent = equivalent_keys or {}
            if canon(opened) != candidate_key and (opened in legacy_keys or opened in equivalent):
                record = {
                    "event": "alias",
                    "strategy_id": strategy_id,
                    "scope": scope,
                    # an already-linked key is extended from the end of its chain
                    "from": canon(opened) if opened in equivalent else opened,
                    "to": candidate_key,
                    "at": at.isoformat(),
                }
                if opened in equivalent:
                    record["reason"] = equivalent[opened]
                self._log(record)
                aliases[record["from"]] = candidate_key
            if canon(opened) == candidate_key:
                access = "replay"
                seals = [
                    e
                    for e in events
                    if e["event"] == "sealed"
                    and canon(e["candidate_key"]) == candidate_key
                    and e.get("scope", scope) == scope
                    and e.get("config_key", "") == config_key
                ]
                sealed = seals[0]["result_sha256"] if seals else None
            else:
                access = "refused"
        self._log(
            {
                "event": access,
                "strategy_id": strategy_id,
                "scope": scope,
                "candidate_key": candidate_key,
                "config_key": config_key,
                "dataset_version": dataset_version,
                "window": window,
                "at": at.isoformat(),
                # the first hidden bar, so the scope keeps this split (verify.boundary)
                **({"hidden_from": hidden_from.isoformat()} if hidden_from else {}),
            },
        )
        return Opening(access, sealed)

    def opening(self, strategy_id: str, scope: str) -> tuple[bool, datetime | None]:
        """(opened, hidden_from) of this scope's first opening. `hidden_from` is
        None for openings recorded before it was (all of them fraction splits).
        A legacy opening without a scope covers the whole strategy, as in `request`."""
        for e in self.events():
            if (
                e["event"] == "first_opening"
                and e["strategy_id"] == strategy_id
                and e.get("scope", scope) == scope
            ):
                h = e.get("hidden_from")
                return True, datetime.fromisoformat(h) if h else None
        return False, None

    def boundary_events(self) -> list[dict[str, Any]]:
        return _read(self.boundary_path)

    def boundaries(self) -> dict[str, datetime]:
        """The earliest hidden-period boundary per asset key (`firm.verify.boundary`)."""
        out: dict[str, datetime] = {}
        for e in self.boundary_events():
            if e["event"] == "boundary":
                at = datetime.fromisoformat(e["hidden_from"])
                if e["key"] not in out or at < out[e["key"]]:
                    out[e["key"]] = at
        return out

    def record_boundary(
        self,
        key: str,
        hidden_from: datetime,
        *,
        strategy_id: str,
        scope: str,
        at: datetime,
        source: str = "first_opening",
    ) -> bool:
        """Log a boundary for an asset key if it is earlier than the one known;
        a boundary only ever moves earlier. True if it was recorded."""
        if hidden_from.tzinfo is None:
            raise ValueError("a boundary needs an aware time")
        known = self.boundaries().get(key)
        if known is not None and known <= hidden_from:
            return False
        record = {
            "event": "boundary",
            "key": key,
            "hidden_from": hidden_from.isoformat(),
            "strategy_id": strategy_id,
            "scope": scope,
            "source": source,
            "at": at.isoformat(),
        }
        _append(self.boundary_path, record)
        emit_vault_event(self.sink, record)
        return True

    def seal(
        self,
        *,
        strategy_id: str,
        scope: str,
        candidate_key: str,
        result_sha256: str,
        at: datetime,
        config_key: str = "",
    ) -> None:
        self._log(
            {
                "event": "sealed",
                "strategy_id": strategy_id,
                "scope": scope,
                "candidate_key": candidate_key,
                "config_key": config_key,
                "result_sha256": result_sha256,
                "at": at.isoformat(),
            },
        )


def state_summary(root: Path) -> dict[str, Any]:
    """Read-only overview of the verifier state (for `firm state show`)."""
    check_state_version(root, create=False)
    trials = TrialRegistry(root).all()
    by_experiment: dict[str, int] = {}
    for t in trials:
        by_experiment[t.experiment_id] = by_experiment.get(t.experiment_id, 0) + 1
    vault: dict[str, dict[str, int]] = {}
    for e in OosVault(root).events():
        counts = vault.setdefault(e["strategy_id"], {})
        counts[e["event"]] = counts.get(e["event"], 0) + 1
    reports = []
    for path in sorted((root / "reports").glob("v-*.json")):
        body = json.loads(path.read_text())
        reports.append(
            {
                "verdict_id": body.get("verdict_id", path.stem),
                "outcome": body.get("outcome"),
                "strategy_id": body.get("candidate", {}).get("strategy_id"),
                "dataset_version": body.get("data", {}).get("dataset_version"),
            }
        )
    marker = root / "STATE_VERSION"
    return {
        "root": str(root),
        "schema_version": marker.read_text().strip() if marker.is_file() else None,
        "trials_total": len(trials),
        "trials_by_experiment": by_experiment,
        "oos_vault": vault,
        "reports": reports,
        "boundaries": {k: v.isoformat() for k, v in sorted(OosVault(root).boundaries().items())},
    }


# --------------------------------------------------------------------------- ledger mirror
# Deterministic event IDs: emitting the same record twice (replay, import) is a
# no-op in the ledger.


def _digest(record: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(record, sort_keys=True).encode()).hexdigest()[:32]


def emit_trial(sink: EventSink, record: dict[str, Any]) -> None:
    sink.emit(
        LedgerEventType.TRIAL,
        f"trial {record['trial_id']} counted",
        record,
        event_id=f"trial:{record['trial_id']}",
    )


def emit_trial_alias(sink: EventSink, record: dict[str, Any]) -> None:
    sink.emit(
        LedgerEventType.TRIAL_ALIAS,
        f"trial {record['from']} is {record['to']}",
        record,
        event_id=f"trial_alias:{record['from']}",
    )


def emit_vault_event(sink: EventSink, record: dict[str, Any]) -> None:
    sink.emit(
        LedgerEventType.OOS_VAULT,
        f"oos {record['event']} for {record.get('scope', record['strategy_id'])}",
        record,
        event_id=f"oos:{_digest(record)}",
    )
