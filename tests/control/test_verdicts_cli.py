"""`firm verdicts --json`: each verdict's metrics, thresholds and failed checks,
read-only, never the strategy's code or parameters (owner, 2026-12-21)."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from firm.control.cli import main
from firm.control.verdicts import SCHEMA, verdict_summaries

REPO = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def verified(tmp_path_factory) -> Path:
    """A state root with two real reports: a pass and a planted-lookahead fail."""
    tmp = tmp_path_factory.mktemp("verdicts")
    store, state = tmp / "data", tmp / "state"
    assert main(["data", "synthetic", "--root", str(store)]) == 0
    assert (
        main(
            [
                "data",
                "build-dataset",
                "--root",
                str(store),
                "--provider",
                "kraken",
                "--symbol",
                "XBTUSD",
                "--tf",
                "1d",
            ]
        )
        == 0
    )
    version = sorted((store / "datasets").glob("ds-*.json"))[0].stem
    common = [
        "--dataset",
        version,
        "--venue",
        "kraken",
        "--instrument",
        "BTC-USD",
        "--tf",
        "1d",
        "--market",
        "crypto",
        "--config",
        str(REPO / "config"),
        "--root",
        str(store),
        "--state-root",
        str(state),
    ]
    ex = REPO / "examples" / "strategies"
    assert (
        main(["verify", "--strategy", f"{ex}/ma_crossover.py:MovingAverageCrossover", *common]) == 0
    )
    assert main(["verify", "--strategy", f"{ex}/lookahead_ma.py:LookaheadCrossover", *common]) == 1
    return state


def _by_outcome(rows: list[dict]) -> dict[str, dict]:
    return {r["outcome"]: r for r in rows}


def test_each_verdict_lists_metrics_thresholds_and_failures(verified: Path) -> None:
    rows = _by_outcome(verdict_summaries(verified, REPO / "config"))
    ok, bad = rows["pass"], rows["fail"]
    assert ok["failed_checks"] == [] and "lookahead_truncation" in bad["failed_checks"]
    assert ok["hidden_data_used"] is True  # a pass opened its hidden period
    assert bad["hidden_data_used"] is False  # a failed in-sample check never opens it
    costs = next(c for c in ok["checks"] if c["name"] == "cost_realism")
    assert "net_sharpe" in costs["metrics"] and "min_net_sharpe" in costs["thresholds"]
    assert ok["thresholds_source"] == "current_config"
    h = ok["headline"]
    for key in ("net_sharpe", "total_return", "max_drawdown", "turnover", "oos_sharpe"):
        assert isinstance(h[key], float), key
    assert h["trades"] is None  # not recorded in reports: unknown, never zero
    assert ok["trials"]["deflated_for"] >= 1
    assert ok["period"]["bars_in_sample"] > 0 and ok["period"]["hidden_from"]
    assert ok["untrusted_text"] == ["strategy_id"]


def test_never_exposes_code_parameters_or_free_text(verified: Path) -> None:
    out = json.dumps(verdict_summaries(verified, REPO / "config"))
    for key in ('"parameters"', '"code_sha256"', '"detail"', '"candidate_id"', '"trial_ids"'):
        assert key not in out, key


def test_changed_config_gives_unknown_thresholds_not_todays(verified: Path, tmp_path) -> None:
    cfg = tmp_path / "config"
    shutil.copytree(REPO / "config", cfg)
    path = cfg / "verify" / "default.yaml"
    path.write_text(path.read_text() + "\n# edited after the verdicts\n")
    for row in verdict_summaries(verified, cfg):
        assert row["thresholds_source"] == "unknown"
        assert all(c["thresholds"] is None for c in row["checks"])


def test_thresholds_found_in_the_configs_git_history(verified: Path, tmp_path) -> None:
    cfg = tmp_path / "repo" / "config"
    shutil.copytree(REPO / "config", cfg)
    git = ["git", "-C", str(cfg.parent), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-qm", "as verified"], check=True)
    path = cfg / "verify" / "default.yaml"
    path.write_text(path.read_text() + "\n# a later change\n")
    subprocess.run([*git, "commit", "-qam", "later"], check=True)
    row = verdict_summaries(verified, cfg)[0]
    assert row["thresholds_source"].startswith("git:")
    assert all(c["thresholds"] is not None for c in row["checks"] if c["name"] != "data_quality")


def test_cli_json(verified: Path, capsys: pytest.CaptureFixture[str]) -> None:
    args = ["verdicts", "--state-root", str(verified), "--config", str(REPO / "config")]
    assert main([*args, "--json"]) == 0
    body = json.loads(capsys.readouterr().out)
    assert body["schema"] == SCHEMA and len(body["verdicts"]) == 2
    assert main(args) == 0
    text = capsys.readouterr().out
    assert "PASS" in text and "FAIL" in text and "lookahead_truncation" in text


def test_no_state_is_an_empty_list(tmp_path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["verdicts", "--state-root", str(tmp_path / "none"), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["verdicts"] == []
