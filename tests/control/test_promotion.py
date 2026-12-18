"""The promotion gate (SPEC "Research floor" step 5; milestone 3 plan M6).

Deterministic: a passing verdict goes to paper only on real data, with room
in paper, and with a known correlation at most the limit with every strategy
already there. Every decision is a PROMOTION event; the owner hears it and can
veto. Reports must be intact; the gate never undoes a verdict.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pytest

from firm.control import promotion as promo
from firm.control.cli import main
from firm.control.promotion import (
    InPaper,
    PromotionError,
    decide_promotion,
    paper_strategies,
    run_gate,
    veto,
)
from firm.core.config import NotifyConfig, PromotionGate
from firm.core.domain import LedgerEventType, NotificationLevel
from firm.ledger.sink import LedgerSink, ledger_path
from firm.ledger.store import Ledger
from firm.notify.alerts import alert_for
from firm.verify.effective import ReturnSeries, correlation
from firm.verify.state import TrialRegistry

GATE = PromotionGate(max_paper_strategies=2, max_correlation=0.7, paper_allocation_pct=10)
DAY_NS = 86_400 * 10**9
DAY = 365.0


def _daily(r: np.ndarray, start: int = 1) -> ReturnSeries:
    return ReturnSeries(np.arange(start, start + len(r), dtype=np.int64) * DAY_NS, r, DAY)


def _noise(seed: int, n: int = 400) -> np.ndarray:
    return np.random.default_rng(seed).standard_normal(n) * 0.01


def _decide(returns, in_paper=(), real=True, **kw):
    return decide_promotion(
        verdict_id="v-new",
        strategy_id="s-new",
        passed=kw.pop("passed", True),
        real_data=real,
        returns=returns,
        in_paper=list(in_paper),
        gate=kw.pop("gate", GATE),
        **kw,
    )


# --------------------------------------------------------------------------- the decision


def test_an_uncorrelated_strategy_on_real_data_with_room_is_promoted() -> None:
    d = _decide(_daily(_noise(1)), [InPaper("v-a", "s-a", _daily(_noise(2)))])
    assert d.outcome == "promoted" and d.allocation_pct == 10
    assert abs(d.correlations["v-a"]) < 0.3


@pytest.mark.parametrize(
    ("kwargs", "why"),
    [
        ({"real": False}, "real data"),
        ({"returns": None}, "returns are unknown"),
        ({"in_paper": [InPaper("v-new", "s-new", None)]}, "already in paper"),
        (
            {"in_paper": [InPaper("v-a", "s-a", _daily(_noise(2))), InPaper("v-b", "s-b", None)]},
            "paper is full",
        ),
        ({"in_paper": [InPaper("v-a", "s-a", _daily(_noise(1) + _noise(3) * 0.2))]}, "above 0.7"),
        ({"in_paper": [InPaper("v-a", "s-a", None)]}, "is unknown"),
        ({"in_paper": [InPaper("v-a", "s-a", _daily(_noise(2)[:50]))]}, "is unknown"),
    ],
)
def test_anything_else_is_held_with_why(kwargs, why) -> None:
    kwargs.setdefault("returns", _daily(_noise(1)))
    d = _decide(**kwargs)
    assert d.outcome == "held" and d.allocation_pct == 0
    assert any(why in r for r in d.reasons), d.reasons


def test_only_a_passing_verdict_reaches_the_gate() -> None:
    with pytest.raises(ValueError, match="did not pass"):
        _decide(_daily(_noise(1)), passed=False)


def test_correlation_compares_an_hourly_strategy_with_a_daily_one() -> None:
    hourly = _noise(7, 24 * 200)
    close_h = (np.arange(len(hourly), dtype=np.int64) + 1) * (DAY_NS // 24)
    days = np.expm1(np.log1p(hourly).reshape(200, 24).sum(axis=1))  # the same, by day
    h = ReturnSeries(close_h, hourly, DAY * 24)
    d = _daily(days)
    assert correlation(h, d, 100) == pytest.approx(1.0)
    assert correlation(d, h, 100) == pytest.approx(1.0)  # either order


# --------------------------------------------------------------------------- the wiring


def _report(state: Path, strategy: str, trial: str, returns: ReturnSeries, outcome="pass") -> str:
    body = {
        "outcome": outcome,
        "candidate": {
            "strategy_id": strategy,
            "trial_ids": [trial],
            "parameters": {"fast": 10},
            "code_sha256": "0" * 64,
        },
        "data": {
            "dataset_version": "ds-real",
            "venue": "coinbase",
            "instruments": ["BTC-USD"],
            "timeframe": "1d",
        },
    }
    vid = "v-" + hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()[:16]
    (state / "reports").mkdir(parents=True, exist_ok=True)
    (state / "reports" / f"{vid}.json").write_text(json.dumps(body | {"verdict_id": vid}))
    TrialRegistry(state).attach_returns(trial, returns)
    return vid


@pytest.fixture
def real(monkeypatch):
    monkeypatch.setattr(promo, "capture_methods", lambda root, v: {"api": 400})


def _gate(state: Path, vid: str, gate=GATE):
    ledger = Ledger(ledger_path(state))
    return run_gate(
        vid, state=state, data_root=state, ledger=ledger, sink=LedgerSink(ledger), gate=gate
    )


def _promotions(state: Path):
    return [
        e for e in Ledger(ledger_path(state)).read() if e.event_type is LedgerEventType.PROMOTION
    ]


def test_the_gate_records_every_decision_and_tracks_who_is_in_paper(tmp_path, real) -> None:
    a = _report(tmp_path, "s-a", "t-a", _daily(_noise(1)))
    b = _report(tmp_path, "s-b", "t-b", _daily(_noise(1) + _noise(9) * 0.1))  # copies s-a
    c = _report(tmp_path, "s-c", "t-c", _daily(_noise(2)))
    assert _gate(tmp_path, a).outcome == "promoted"
    held = _gate(tmp_path, b)
    assert held.outcome == "held" and "above 0.7" in held.reasons[0]
    assert _gate(tmp_path, c).outcome == "promoted"
    ledger = Ledger(ledger_path(tmp_path))
    assert paper_strategies(ledger) == [(a, "s-a"), (c, "s-c")]
    events = _promotions(tmp_path)
    assert [e.payload["outcome"] for e in events] == ["promoted", "held", "promoted"]
    assert events[0].payload["venue"] == "coinbase" and f"firm paper veto {a}" in events[0].reason
    # the owner vetoes one: it leaves paper, and the held one can go in now
    veto(a, ledger=ledger, sink=LedgerSink(ledger), reason="too close to s-c")
    assert paper_strategies(ledger) == [(c, "s-c")]
    assert _gate(tmp_path, b).outcome == "promoted"
    with pytest.raises(PromotionError, match="not in paper"):
        veto(a, ledger=ledger, sink=LedgerSink(ledger), reason="again")


def test_synthetic_data_is_never_promoted(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(promo, "capture_methods", lambda root, v: {"synthetic": 400})
    vid = _report(tmp_path, "s-a", "t-a", _daily(_noise(1)))
    d = _gate(tmp_path, vid)
    assert d.outcome == "held" and "real data" in d.reasons[0]


def test_an_altered_or_failed_report_is_refused(tmp_path, real) -> None:
    vid = _report(tmp_path, "s-a", "t-a", _daily(_noise(1)))
    path = tmp_path / "reports" / f"{vid}.json"
    path.write_text(path.read_text().replace("s-a", "s-z"))
    with pytest.raises(PromotionError, match="altered"):
        _gate(tmp_path, vid)
    failed = _report(tmp_path, "s-b", "t-b", _daily(_noise(2)), outcome="fail")
    with pytest.raises(PromotionError, match="not pass"):
        _gate(tmp_path, failed)
    with pytest.raises(PromotionError, match="no readable report"):
        _gate(tmp_path, "v-missing")
    assert _promotions(tmp_path) == []


def test_the_owner_hears_every_decision() -> None:
    cfg = NotifyConfig(
        notify="default",
        throttle_seconds=600,
        attempts=1,
        retry_seconds=1,
        drain_seconds=5,
        announce_start_stop=True,
    )
    for outcome in ("promoted", "held"):
        alert = alert_for(
            LedgerEventType.PROMOTION,
            "s-a (v-a) ...",
            {"verdict_id": "v-a", "outcome": outcome},
            cfg,
        )
        assert alert is not None and alert.level is NotificationLevel.ACTION


def test_a_pass_on_the_floor_runs_the_gate_and_a_broken_gate_never_undoes_it(
    tmp_path, monkeypatch
) -> None:
    from firm.control import research
    from firm.core.domain import VerdictOutcome
    from firm.core.events import CollectingSink

    class Result:
        def __init__(self, outcome):
            self.report = json.dumps({"candidate": {"candidate_id": "c-1"}}).encode()
            self.verdict = type(
                "V",
                (),
                {"verdict_id": "v-1", "strategy_id": "s-1", "outcome": VerdictOutcome(outcome)},
            )()

    outcomes = iter(["fail", "pass", "pass"])
    monkeypatch.setattr(research, "verify_strategy_file", lambda **kw: Result(next(outcomes)))
    called: list[str] = []

    def promote(vid):
        called.append(vid)
        if len(called) == 2:
            raise RuntimeError("disk full")

    sink = CollectingSink()
    _bt, verify = research.verification_desk(
        data_root=tmp_path,
        config_root=Path("config"),
        state=tmp_path,
        now=lambda: datetime(2026, 12, 14, tzinfo=UTC),
        sink=sink,
        promote=promote,
    )
    where = {
        "market": "crypto",
        "dataset_version": "ds",
        "venue": "v",
        "instrument": "i",
        "tf": "1d",
    }
    assert verify(tmp_path / "s.py", "S", {}, **where)[2] == "fail"
    assert called == []  # a fail never reaches the gate
    assert verify(tmp_path / "s.py", "S", {}, **where)[2] == "pass"
    assert verify(tmp_path / "s.py", "S", {}, **where)[2] == "pass"  # the gate broke: still a pass
    held = [p for t, _r, p, _id in sink.events if t is LedgerEventType.PROMOTION]
    assert len(held) == 1 and held[0]["outcome"] == "held" and "disk full" in held[0]["reasons"][0]


def test_the_commands(tmp_path, real, capsys) -> None:
    vid = _report(tmp_path, "s-a", "t-a", _daily(_noise(1)))
    st = ["--state-root", str(tmp_path)]
    assert main(["paper", "promote", vid, "--root", str(tmp_path), *st]) == 0
    out = capsys.readouterr().out
    assert f"PROMOTED  s-a ({vid})" in out and f"firm paper veto {vid}" in out
    assert main(["paper", "promotions", *st]) == 0
    assert f"{vid}  s-a" in capsys.readouterr().out
    assert main(["paper", "veto", vid, "--reason", "no", *st]) == 0
    assert main(["paper", "veto", vid, "--reason", "no", *st]) == 3
    assert main(["paper", "promotions", *st]) == 0
    assert "in paper: 0" in capsys.readouterr().out
