"""Which strategies the paper service runs (paper service plan, step 3a).

From the ledger: every strategy the promotion gate put in paper and the owner
didn't veto, each with what it needs to run: the strategy file (found by its
code hash in the private store or the hand-written examples, its class read
from the source without running it), parameters, market, venue, instrument,
timeframe and allocation. A strategy that can't be found is listed with why,
never guessed.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from firm.control.deployments import deployments
from firm.control.promotion import PROMOTED, VETO
from firm.core.domain import LedgerEventType
from firm.ledger.sink import ledger_path
from firm.ledger.store import Ledger
from verify_helpers import EXAMPLES

CODE = (EXAMPLES / "ma_crossover.py").read_bytes()
SHA = hashlib.sha256(CODE).hexdigest()


def _report(state: Path, vid: str, sha: str = SHA) -> None:
    (state / "reports").mkdir(parents=True, exist_ok=True)
    (state / "reports" / f"{vid}.json").write_text(
        json.dumps({"costs": {"market": "crypto"}, "candidate": {"code_sha256": sha}})
    )


def _promote(ledger: Ledger, vid: str, sha: str = SHA, outcome: str = PROMOTED) -> None:
    ledger.append(
        LedgerEventType.PROMOTION,
        "promoted",
        {
            "verdict_id": vid,
            "strategy_id": "ma_crossover",
            "outcome": outcome,
            "allocation_pct": 10.0,
            "venue": "binance",
            "instruments": ["BTC-USDT"],
            "timeframe": "4h",
            "parameters": {"fast": 10, "slow": 40},
            "code_sha256": sha,
        },
    )


def _setup(tmp_path: Path) -> tuple[Path, Path, Ledger]:
    data, state = tmp_path / "data", tmp_path / "state"
    folder = data / "research" / "strategies" / "d-1"
    folder.mkdir(parents=True)
    (folder / f"strategy-{SHA[:12]}.py").write_bytes(CODE)
    state.mkdir()
    return data, state, Ledger(ledger_path(state))


def test_promoted_strategies_become_deployments(tmp_path) -> None:
    data, state, ledger = _setup(tmp_path)
    _report(state, "v-a")
    _promote(ledger, "v-a")
    _promote(ledger, "v-held", outcome="held")
    found, missing = deployments(ledger, state=state, data_root=data)
    assert missing == []
    (d,) = found
    assert (d.verdict_id, d.strategy_id, d.class_name) == (
        "v-a",
        "ma_crossover",
        "MovingAverageCrossover",
    )
    assert (d.market, d.venue, d.instrument, d.tf) == ("crypto", "binance", "BTC-USDT", "4h")
    assert d.params == {"fast": 10, "slow": 40} and d.allocation_pct == 10.0
    assert d.strategy_path.parent.name == "d-1"


def test_a_vetoed_strategy_is_not_run(tmp_path) -> None:
    data, state, ledger = _setup(tmp_path)
    _report(state, "v-a")
    _promote(ledger, "v-a")
    ledger.append(LedgerEventType.OWNER_COMMAND, "veto", {"kind": VETO, "verdict_id": "v-a"})
    assert deployments(ledger, state=state, data_root=data) == ([], [])


def test_hand_written_examples_are_found_too(tmp_path) -> None:
    data, state, ledger = _setup(tmp_path)
    for f in (data / "research" / "strategies" / "d-1").iterdir():
        f.unlink()
    _report(state, "v-a")
    _promote(ledger, "v-a")
    (d,), _ = deployments(ledger, state=state, data_root=data, examples=EXAMPLES)
    assert d.strategy_path == EXAMPLES / "ma_crossover.py"


def test_a_strategy_that_cant_be_found_is_listed_with_why(tmp_path) -> None:
    data, state, ledger = _setup(tmp_path)
    other = "f" * 64
    _report(state, "v-a", sha=other)
    _promote(ledger, "v-a", sha=other)
    _promote(ledger, "v-b")  # no report
    found, missing = deployments(ledger, state=state, data_root=data)
    assert found == []
    assert dict(missing) == {
        "v-a": "no strategy file with code hash ffffffffffff... in the private store",
        "v-b": "no verifier report for v-b",
    }
