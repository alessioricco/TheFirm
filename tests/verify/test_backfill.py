"""Returns for older trials (effective trials, phase 2; docs/plans/effective-trials.md).

Trials counted before the verifier kept returns get them by running the same
backtest again, and nothing is counted. Attached only when the recomputed
trial ID and the recorded Sharpe both match; anything else is reported and
left alone (its own cluster, as before).
"""

from __future__ import annotations

import json
import shutil

import pytest
import yaml

from firm.control.cli import main
from firm.core.events import CollectingSink
from firm.verify.backfill import backfill_returns
from firm.verify.research import ResearchBacktester
from firm.verify.state import TrialRegistry
from verify_helpers import EXAMPLES, NOW, REPO, run_verify

MA = EXAMPLES / "ma_crossover.py"


def _forget_returns(state) -> dict:
    """Simulate trials counted before returns were kept; give back what was there."""
    before, _ = TrialRegistry(state).returns()
    shutil.rmtree(state / "trial_returns")
    (state / "trial_returns.jsonl").unlink()
    return before


def _backfill(dataset, state, config_root=REPO / "config", **kw):
    root, _ = dataset
    return backfill_returns(
        strategy_path=kw.pop("path", MA),
        class_name=kw.pop("cls", "MovingAverageCrossover"),
        data_root=root,
        config_root=config_root,
        jurisdiction="uk",
        market="crypto",
        state=state,
        **kw,
    )


def _research(dataset, state, params_list):
    root, version = dataset
    with ResearchBacktester(
        strategy_path=MA,
        class_name="MovingAverageCrossover",
        experiment_id="e-001",
        data_root=root,
        dataset_version=version,
        venue="kraken",
        instrument="BTC-USD",
        tf="1d",
        config_root=REPO / "config",
        jurisdiction="uk",
        market="crypto",
        state=state,
        now=NOW,
        sink=CollectingSink(),
    ) as b:
        return [b.run(p).trial_id for p in params_list]


def test_research_trials_get_back_exactly_their_returns_and_nothing_is_counted(
    dataset, tmp_path
) -> None:
    ids = _research(dataset, tmp_path, [{"fast": f, "slow": 40} for f in (8, 10, 12)])
    before = _forget_returns(tmp_path)
    count = TrialRegistry(tmp_path).count()
    lines = (tmp_path / "trials.jsonl").read_text()
    done = _backfill(dataset, tmp_path)
    assert sorted(b.trial_id for b in done if b.status == "attached") == sorted(ids)
    after, broken = TrialRegistry(tmp_path).returns()
    assert broken == [] and set(after) == set(before)
    for tid in ids:
        assert (after[tid].net == before[tid].net).all()
        assert (after[tid].close_ns == before[tid].close_ns).all()
    assert TrialRegistry(tmp_path).count() == count  # nothing counted
    assert (tmp_path / "trials.jsonl").read_text() == lines


def test_a_manual_verification_trial_gets_its_in_sample_returns(dataset, tmp_path) -> None:
    run_verify(dataset, tmp_path, "ma_crossover.py", "MovingAverageCrossover")
    before = _forget_returns(tmp_path)
    done = {b.trial_id: b for b in _backfill(dataset, tmp_path)}
    (tid,) = before
    assert done[tid].status == "attached" and "manual window" in done[tid].detail
    # the OOS opening has no Sharpe: it stays alone
    assert [b.status for b in done.values() if b.trial_id != tid] == ["no_sharpe"]
    after, _ = TrialRegistry(tmp_path).returns()
    assert (after[tid].net == before[tid].net).all()


def test_running_it_again_changes_nothing(dataset, tmp_path) -> None:
    _research(dataset, tmp_path, [{"fast": 10, "slow": 40}])
    _forget_returns(tmp_path)
    _backfill(dataset, tmp_path)
    index = (tmp_path / "trial_returns.jsonl").read_text()
    (again,) = _backfill(dataset, tmp_path)
    assert again.status == "has_returns"
    assert (tmp_path / "trial_returns.jsonl").read_text() == index


def test_a_dry_run_attaches_nothing(dataset, tmp_path) -> None:
    _research(dataset, tmp_path, [{"fast": 10, "slow": 40}])
    _forget_returns(tmp_path)
    (b,) = _backfill(dataset, tmp_path, dry_run=True)
    assert b.status == "attached" and "would attach" in b.detail
    assert TrialRegistry(tmp_path).returns() == ({}, [])


def test_other_code_reproduces_no_trial(dataset, tmp_path) -> None:
    _research(dataset, tmp_path, [{"fast": 10, "slow": 40}])
    _forget_returns(tmp_path)
    changed = tmp_path / "ma_crossover_edited.py"
    changed.write_text(MA.read_text() + "\n# edited\n")  # same name, other code
    (b,) = _backfill(dataset, tmp_path, path=changed)
    assert b.status == "no_match"
    assert TrialRegistry(tmp_path).returns() == ({}, [])


def test_same_trial_id_but_other_costs_is_not_attached(dataset, tmp_path) -> None:
    _research(dataset, tmp_path / "state", [{"fast": 10, "slow": 40}])
    _forget_returns(tmp_path / "state")
    cfg = tmp_path / "config"
    shutil.copytree(REPO / "config", cfg)
    path = cfg / "markets" / "crypto.yaml"
    market = yaml.safe_load(path.read_text())
    market["costs"]["slippage_bps"] = market["costs"]["slippage_bps"] + 25
    path.write_text(yaml.safe_dump(market))
    (b,) = _backfill(dataset, tmp_path / "state", config_root=cfg)
    assert b.status == "sharpe_differs"
    assert TrialRegistry(tmp_path / "state").returns() == ({}, [])


def test_the_command(dataset, tmp_path, capsys) -> None:
    root, _ = dataset
    _research(dataset, tmp_path, [{"fast": 10, "slow": 40}])
    _forget_returns(tmp_path)
    rc = main(
        [
            "state",
            "backfill-returns",
            "--strategy",
            f"{MA}:MovingAverageCrossover",
            "--market",
            "crypto",
            "--root",
            str(root),
            "--state-root",
            str(tmp_path),
            "--config",
            str(REPO / "config"),
        ]
    )
    out = capsys.readouterr().out
    assert rc == 0 and "attached returns to 1 of 1 trial(s); no trial counted" in out
    assert json.loads((tmp_path / "trial_returns.jsonl").read_text().splitlines()[0])["bars"] > 0


@pytest.mark.parametrize("bad", ["no-class-here", f"{MA}"])
def test_the_command_needs_path_and_class(bad, tmp_path, capsys) -> None:
    rc = main(["state", "backfill-returns", "--strategy", bad, "--market", "crypto"])
    assert rc == 3 and "PATH:CLASS" in capsys.readouterr().err
