"""The buy-and-hold check (DECISIONS 2026-12-14): a long-only strategy on one
instrument must beat simply holding it (in-sample, net of costs, same bars and
size), or its result is the instrument's own move.

- holding all the time *is* buy and hold: it adds nothing, so it fails;
- a clean crossover that beats holding on the fixture passes (exit check);
- the report shows both Sharpes, drawdowns and returns;
- without a `benchmark` block in the verifier config the check isn't run.
"""

from __future__ import annotations

import shutil

import yaml

from firm.core.domain import CheckStatus
from firm.verify.runner import verify_strategy_file
from verify_helpers import EXAMPLES, NOW, REPO

ALWAYS_LONG = """
import pandas as pd


class AlwaysLong:
    name = "always_long"
    default_params = {"unused": 1}

    def signals(self, bars, params):
        return pd.Series(1.0, index=bars.index)
"""


def _verify(dataset, state, path, cls, config_root=REPO / "config"):
    root, version = dataset
    return verify_strategy_file(
        strategy_path=path,
        class_name=cls,
        params=None,
        data_root=root,
        dataset_version=version,
        venue="kraken",
        instrument="BTC-USD",
        tf="1d",
        config_root=config_root,
        jurisdiction="uk",
        market="crypto",
        state=state,
        now=NOW,
    )


def _check(result, name="buy_and_hold"):
    return next((c for c in result.verdict.checks if c.name == name), None)


def test_holding_all_the_time_is_buy_and_hold_and_fails(dataset, tmp_path) -> None:
    path = tmp_path / "always_long.py"
    path.write_text(ALWAYS_LONG)
    c = _check(_verify(dataset, tmp_path / "state", path, "AlwaysLong"))
    assert c.status is CheckStatus.FAILED
    assert abs(c.metrics["excess_sharpe"]) < 1e-9
    assert "vs buy and hold" in c.detail and "max drawdown" in c.detail


def test_a_crossover_that_beats_holding_passes_with_the_numbers(dataset, tmp_path) -> None:
    c = _check(
        _verify(dataset, tmp_path / "s", EXAMPLES / "ma_crossover.py", "MovingAverageCrossover")
    )
    assert c.status is CheckStatus.PASSED and c.metrics["excess_sharpe"] > 0
    for k in ("net_sharpe", "hold_sharpe", "hold_max_drawdown", "hold_total_return", "exposure"):
        assert k in c.metrics


def test_without_a_benchmark_block_the_check_isnt_run(dataset, tmp_path) -> None:
    cfg = tmp_path / "config"
    shutil.copytree(REPO / "config", cfg)
    path = cfg / "verify" / "default.yaml"
    body = yaml.safe_load(path.read_text())
    body.pop("benchmark")
    path.write_text(yaml.safe_dump(body))
    r = _verify(
        dataset, tmp_path / "s", EXAMPLES / "ma_crossover.py", "MovingAverageCrossover", cfg
    )
    assert _check(r) is None
    assert [c.name for c in r.verdict.checks][:4] == [
        "data_quality",
        "lookahead_truncation",
        "cost_realism",
        "parameter_sensitivity",
    ]
