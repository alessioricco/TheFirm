"""The sanity run between Certo and the first counted backtest
(DECISIONS 2026-12-14): a new strategy runs on synthetic bars of its timeframe
(no real data, no trial); one whose target never changes, or that raises, is
refused as a failed code attempt, so the researcher asks Certo again."""

from __future__ import annotations

from firm.control.research import code_sanity
from verify_helpers import EXAMPLES

ALWAYS_LONG = """
import pandas as pd


class AlwaysLong:
    name = "always_long"
    default_params = {"d_after": 3}

    def signals(self, bars, params):
        return pd.Series(1.0, index=bars.index)
"""

BROKEN = """
class Broken:
    name = "broken"
    default_params = {}

    def signals(self, bars, params):
        raise KeyError("open_time_ns")
"""


def _sanity(tmp_path, code: str, cls: str, tf: str = "4h"):
    path = tmp_path / "strategy.py"
    path.write_text(code)
    return code_sanity(
        path, cls, {}, tf, data_root=tmp_path / "data", hidden=(), force_sandbox=False
    )


def test_a_strategy_that_always_holds_is_refused(tmp_path) -> None:
    why = _sanity(tmp_path, ALWAYS_LONG, "AlwaysLong")
    assert why is not None and "never changes" in why and "always 1" in why


def test_a_strategy_that_raises_is_refused(tmp_path) -> None:
    why = _sanity(tmp_path, BROKEN, "Broken")
    assert why is not None and "raised" in why and "open_time_ns" in why


def test_a_real_rule_passes(tmp_path) -> None:
    code = (EXAMPLES / "ma_crossover.py").read_text()
    assert _sanity(tmp_path, code, "MovingAverageCrossover", tf="1d") is None
