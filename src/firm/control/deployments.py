"""Which strategies the paper service runs (`docs/plans/paper-service.md`, step 3a).

The promotion gate's PROMOTION events, minus the owner's vetoes
(`control.promotion.paper_strategies`), each turned into a `DeploymentSpec`:
the strategy file found by its code hash (agent-written ones in the private
store, `<data root>/research/strategies/<dossier>/<stem>-<sha[:12]>.py`, or a
hand-written example), its class read from the source without running it,
and the parameters, series and allocation the gate recorded; the market comes
from the verifier's report. Anything that can't be established is returned
with the reason instead, never guessed. The deployment gate
(`verdict_for_deployment`) still checks every report before the first order.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from firm.control.promotion import PROMOTED, paper_strategies
from firm.core.domain import LedgerEventType
from firm.ledger.store import Ledger
from firm.research.agent import class_name
from firm.research.store import ZONE


@dataclass(frozen=True)
class DeploymentSpec:
    verdict_id: str
    strategy_id: str
    market: str
    venue: str
    instrument: str
    tf: str
    params: dict[str, Any]
    code_sha256: str
    strategy_path: Path
    class_name: str
    allocation_pct: float


def _find_code(sha: str, data_root: Path, examples: Path | None) -> Path | None:
    candidates = sorted((data_root / ZONE).glob(f"*/*-{sha[:12]}.py"))
    if examples is not None:
        candidates += sorted(examples.glob("*.py"))
    for path in candidates:
        if hashlib.sha256(path.read_bytes()).hexdigest() == sha:
            return path
    return None


def deployments(
    ledger: Ledger, *, state: Path, data_root: Path, examples: Path | None = None
) -> tuple[list[DeploymentSpec], list[tuple[str, str]]]:
    """(runnable deployments, [(verdict, why not)]), in promotion order."""
    latest: dict[str, dict[str, Any]] = {}
    for e in ledger.read():
        if e.event_type is LedgerEventType.PROMOTION and e.payload.get("outcome") == PROMOTED:
            latest[e.payload["verdict_id"]] = e.payload
    found: list[DeploymentSpec] = []
    missing: list[tuple[str, str]] = []
    for verdict_id, strategy_id in paper_strategies(ledger):
        p = latest[verdict_id]
        report_path = state / "reports" / f"{verdict_id}.json"
        try:
            report = json.loads(report_path.read_text())
            market = report["costs"]["market"]
        except (OSError, ValueError, KeyError):
            missing.append((verdict_id, f"no verifier report for {verdict_id}"))
            continue
        sha = p["code_sha256"]
        path = _find_code(sha, data_root, examples)
        if path is None:
            missing.append(
                (verdict_id, f"no strategy file with code hash {sha[:12]}... in the private store")
            )
            continue
        if len(p["instruments"]) != 1:
            missing.append((verdict_id, f"one instrument per deployment, not {p['instruments']}"))
            continue
        found.append(
            DeploymentSpec(
                verdict_id=verdict_id,
                strategy_id=strategy_id,
                market=market,
                venue=p["venue"],
                instrument=p["instruments"][0],
                tf=p["timeframe"],
                params=dict(p["parameters"]),
                code_sha256=sha,
                strategy_path=path,
                class_name=class_name(path.read_bytes()),
                allocation_pct=float(p["allocation_pct"]),
            )
        )
    return found, missing
