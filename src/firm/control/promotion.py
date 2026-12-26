"""The promotion gate: when a verified strategy goes to paper by itself
(SPEC "Research floor" step 5; milestone 3 plan M6).

Deterministic, no model anywhere. A strategy with a passing verdict is
promoted only if all of these hold, else it is held (and stays held until
the gate is run again, e.g. by the owner with `firm paper promote`):

- the verdict rests on real data (every row from an `api` capture);
- it isn't in paper already;
- fewer than `max_paper_strategies` are in paper;
- its returns are known (the verifier's stored in-sample returns), and its
  correlation with every strategy in paper is known and at most
  `max_correlation` (across bar frequencies: `verify.effective.correlation`).

A promoted strategy gets `paper_allocation_pct` of paper capital. The owner is
notified and can veto. Nothing agent-facing can call this: it runs after the
verifier's verdict, here in the composition root, and the gate's numbers live
in `config/research.yaml`, which agents can't read.

`decide_promotion` is the pure decision; `run_gate` wires it to the verifier's
reports and returns and to the ledger (a PROMOTION event per decision);
`paper_strategies` reads who is in paper from the ledger (promoted, not
vetoed); `veto` is the owner's command.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from firm.core.config import PromotionGate
from firm.core.domain import LedgerEventType
from firm.core.events import EventSink
from firm.data.dataset import capture_methods
from firm.data.store import REAL_CAPTURE_METHODS
from firm.ledger.store import Ledger
from firm.verify.effective import ReturnSeries, correlation
from firm.verify.state import TrialRegistry

MIN_OVERLAP_BARS = 100  # fewer shared bars: the correlation is unknown


@dataclass(frozen=True)
class InPaper:
    verdict_id: str
    strategy_id: str
    returns: ReturnSeries | None


@dataclass(frozen=True)
class PromotionDecision:
    verdict_id: str
    strategy_id: str
    outcome: Literal["promoted", "held"]
    reasons: tuple[str, ...]
    correlations: dict[str, float | None] = field(default_factory=dict)  # verdict -> corr
    allocation_pct: float = 0.0

    def payload(self) -> dict[str, object]:
        return {
            "verdict_id": self.verdict_id,
            "strategy_id": self.strategy_id,
            "outcome": self.outcome,
            "reasons": list(self.reasons),
            "correlations": dict(self.correlations),
            "allocation_pct": self.allocation_pct,
        }


def decide_promotion(
    *,
    verdict_id: str,
    strategy_id: str,
    passed: bool,
    real_data: bool,
    returns: ReturnSeries | None,
    in_paper: Sequence[InPaper],
    gate: PromotionGate,
    min_overlap: int = MIN_OVERLAP_BARS,
) -> PromotionDecision:
    if not passed:
        raise ValueError(f"{verdict_id} did not pass: only a passing verdict reaches the gate")
    held: list[str] = []
    if not real_data:
        held.append("its verdict doesn't rest entirely on real data")
    if any(p.verdict_id == verdict_id for p in in_paper):
        held.append("already in paper")
    if len(in_paper) >= gate.max_paper_strategies:
        held.append(f"paper is full ({len(in_paper)} of {gate.max_paper_strategies})")
    corrs: dict[str, float | None] = {}
    if returns is None:
        held.append("its returns are unknown, so its correlation can't be checked")
    else:
        for p in in_paper:
            c = None if p.returns is None else correlation(returns, p.returns, min_overlap)
            corrs[p.verdict_id] = c
            if c is None:
                held.append(f"its correlation with {p.strategy_id} ({p.verdict_id}) is unknown")
            elif c > gate.max_correlation:
                held.append(
                    f"correlation {c:.2f} with {p.strategy_id} ({p.verdict_id}) "
                    f"is above {gate.max_correlation}"
                )
    if held:
        return PromotionDecision(verdict_id, strategy_id, "held", tuple(held), corrs)
    return PromotionDecision(
        verdict_id,
        strategy_id,
        "promoted",
        (f"passed the gate ({len(in_paper)} in paper before it)",),
        corrs,
        gate.paper_allocation_pct,
    )


# ------------------------------------------------------------------ wiring

PROMOTED, VETO = "promoted", "veto_promotion"


class PromotionError(ValueError):
    """A verdict the gate can't judge (missing or altered report, not a pass)."""


def load_report(state: Path, verdict_id: str) -> dict[str, Any]:
    """A stored verifier report, refused unless its content hashes to its ID."""
    path = state / "reports" / f"{verdict_id}.json"
    try:
        body = json.loads(path.read_bytes())
    except (OSError, ValueError) as exc:
        raise PromotionError(f"no readable report for {verdict_id} in {path.parent}") from exc
    claimed = body.pop("verdict_id", None)
    actual = "v-" + hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()[:16]
    if claimed != actual or claimed != verdict_id:
        raise PromotionError(f"report {verdict_id} altered: its content doesn't hash to its ID")
    return body


def _returns(state: Path, report: Mapping[str, Any]) -> ReturnSeries | None:
    """The verifier's stored in-sample returns of a report's candidate."""
    series, _broken = TrialRegistry(state).returns()
    registry = TrialRegistry(state)
    for tid in report["candidate"].get("trial_ids", []):
        found = series.get(registry.canonical(tid))
        if found is not None:
            return found
    return None


def paper_strategies(ledger: Ledger) -> list[tuple[str, str]]:
    """(verdict ID, strategy ID) of every strategy in paper: promoted by the
    gate and not vetoed by the owner, oldest first."""
    promoted: dict[str, str] = {}
    for e in ledger.read():
        p = e.payload
        if e.event_type is LedgerEventType.PROMOTION and p.get("outcome") == PROMOTED:
            promoted.setdefault(p["verdict_id"], p["strategy_id"])
        elif e.event_type is LedgerEventType.OWNER_COMMAND and p.get("kind") == VETO:
            promoted.pop(p.get("verdict_id", ""), None)
    return list(promoted.items())


def run_gate(
    verdict_id: str,
    *,
    state: Path,
    data_root: Path,
    ledger: Ledger,
    sink: EventSink,
    gate: PromotionGate,
) -> PromotionDecision:
    """Judge a passing verdict and record the decision (a PROMOTION event)."""
    report = load_report(state, verdict_id)
    if report.get("outcome") != "pass":
        raise PromotionError(f"{verdict_id} is {report.get('outcome')}, not pass")
    methods = capture_methods(data_root, report["data"]["dataset_version"])
    in_paper = [
        InPaper(v, s, _returns(state, load_report(state, v))) for v, s in paper_strategies(ledger)
    ]
    decision = decide_promotion(
        verdict_id=verdict_id,
        strategy_id=report["candidate"]["strategy_id"],
        passed=True,
        real_data=bool(methods) and set(methods) <= REAL_CAPTURE_METHODS,
        returns=_returns(state, report),
        in_paper=in_paper,
        gate=gate,
    )
    data = report["data"]
    where = f"{data['venue']} {'+'.join(data['instruments'])} {data['timeframe']}"
    text = (
        f"{decision.strategy_id} ({verdict_id}, {where}) promoted to paper with "
        f"{decision.allocation_pct:g}% of paper capital; veto: firm paper veto {verdict_id}"
        if decision.outcome == PROMOTED
        else f"{decision.strategy_id} ({verdict_id}) held: " + "; ".join(decision.reasons)
    )
    sink.emit(
        LedgerEventType.PROMOTION,
        text,
        decision.payload()
        | {
            "venue": data["venue"],
            "instruments": list(data["instruments"]),
            "timeframe": data["timeframe"],
            "parameters": report["candidate"]["parameters"],
            "code_sha256": report["candidate"]["code_sha256"],
        },
    )
    return decision


def veto(verdict_id: str, *, ledger: Ledger, sink: EventSink, reason: str) -> str:
    """The owner takes a promoted strategy out of paper (an OWNER_COMMAND)."""
    in_paper = dict(paper_strategies(ledger))
    if verdict_id not in in_paper:
        raise PromotionError(f"{verdict_id} is not in paper")
    sink.emit(
        LedgerEventType.OWNER_COMMAND,
        f"owner vetoed {in_paper[verdict_id]} ({verdict_id}): {reason}",
        {"kind": VETO, "verdict_id": verdict_id, "reason": reason},
    )
    return in_paper[verdict_id]
