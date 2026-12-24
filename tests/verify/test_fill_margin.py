"""Fills on data with a knowledge margin (owner, 2026-12-21: option b).

A bar known `margin` seconds after its close can't be acted on at the next
open: the price may have moved. The backtest still fills at the next open,
and each unit traded pays the expected size of the move over the margin,
sqrt(2/pi) * sigma * sqrt(margin / bar length), always against the trade.
sigma is the std of the last N close-to-close returns known at the decision
(point in time). A margin of 0 changes nothing, byte for byte.
"""

from __future__ import annotations

import json
import math
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from test_research_backtests import bench

from firm.core.config import KnowledgeConfig
from firm.data.dataset import build_dataset
from firm.data.normalize import normalize_bars
from firm.data.store import StoreError
from firm.data.synthetic import seed_store
from firm.verify.backtest import FillDelay, delay_costs, run_backtest
from firm.verify.state import TrialRegistry
from verify_helpers import run_verify

SQRT_2_PI = math.sqrt(2 / math.pi)


def _knowledge(margins: dict[str, dict[str, int]]) -> KnowledgeConfig:
    return KnowledgeConfig(
        knowledge="default",
        rule_version=1,
        default_margin_seconds=0,
        margins=margins,
        fills={"vol_lookback_bars": 20},
    )


@pytest.fixture(scope="module")
def margin_dataset(tmp_path_factory: pytest.TempPathFactory):
    """The shared `dataset` fixture's bars (same seed), known 60 s after each close."""
    root = tmp_path_factory.mktemp("margin-store")
    seed_store(root, n=2000, seed=7)
    files = normalize_bars(
        root,
        provider="kraken",
        provider_symbol="XBTUSD",
        tf="1d",
        knowledge=_knowledge({"kraken": {"crypto": 60}}),
    )
    return root, build_dataset(root, files).dataset_version


def _bars(closes: list[float]) -> pd.DataFrame:
    c = np.array(closes, dtype=float)
    o = np.concatenate([[c[0]], c[:-1]])
    t = pd.date_range("2024-01-01", periods=len(c), freq="D", tz="UTC")
    return pd.DataFrame(
        {
            "open_time": t,
            "close_time": t + pd.Timedelta(days=1),
            "open": o,
            "high": c,
            "low": c,
            "close": c,
            "volume": 1.0,
        }
    )


def test_no_delay_is_the_old_backtest_exactly() -> None:
    bars = _bars([100, 101, 99, 103, 104, 102, 105, 107])
    sig = pd.Series([0, 1, 1, 0, 1, 1, 0, 0], dtype=float)
    old = run_backtest(bars, sig, cost_bps=30, position=0.2)
    for delay in (None, FillDelay(margin_s=0, bar_s=86_400, lookback=3)):
        new = run_backtest(bars, sig, cost_bps=30, position=0.2, delay=delay)
        assert new.net.tobytes() == old.net.tobytes()
        assert new.gross.tobytes() == old.gross.tobytes()


def test_the_margin_cost_matches_a_hand_computation() -> None:
    closes = [100, 101, 99, 103, 104, 102, 105, 107]
    bars = _bars(closes)
    delay = FillDelay(margin_s=3_600, bar_s=86_400, lookback=3)
    cost = delay_costs(bars, delay)
    r = pd.Series(closes, dtype=float).pct_change()
    for i in range(len(closes)):
        # a fill at open[i] is decided at close[i-1]: returns up to i-1 only
        known = r.iloc[1:i].iloc[-3:]
        sigma = float(known.std(ddof=1)) if len(known) >= 2 else 0.0
        expected = SQRT_2_PI * sigma * math.sqrt(3_600 / 86_400)
        assert cost[i] == pytest.approx(expected, abs=1e-15), i
    sig = pd.Series([0, 1, 1, 0, 1, 1, 0, 0], dtype=float)
    plain = run_backtest(bars, sig, cost_bps=30, position=0.2)
    delayed = run_backtest(bars, sig, cost_bps=30, position=0.2, delay=delay)
    assert np.array_equal(delayed.gross, plain.gross)  # the margin is a cost, not a price
    np.testing.assert_allclose(plain.net - delayed.net, plain.turnover * cost, atol=1e-15)


def test_the_margin_cost_is_point_in_time() -> None:
    closes = [100, 101, 99, 103, 104, 102, 105, 107, 110, 90]
    delay = FillDelay(margin_s=60, bar_s=86_400, lookback=4)
    a = delay_costs(_bars(closes), delay)
    b = delay_costs(_bars([*closes[:6], 300, 1, 500, 2]), delay)
    # the fill at open[6] is decided at close[5]: later bars can't change it
    assert np.array_equal(a[:7], b[:7])


def test_the_cost_multiplier_scales_the_margin_too() -> None:
    bars = _bars([100, 101, 99, 103, 104, 102, 105, 107])
    sig = pd.Series([0, 1, 1, 0, 1, 1, 0, 0], dtype=float)
    delay = FillDelay(margin_s=3_600, bar_s=86_400, lookback=3)
    gross = run_backtest(bars, sig, cost_bps=0, position=1.0, delay=delay.scaled(0.0))
    assert np.array_equal(gross.net, gross.gross)
    one = run_backtest(bars, sig, cost_bps=0, position=1.0, delay=delay)
    two = run_backtest(bars, sig, cost_bps=0, position=1.0, delay=delay.scaled(2.0))
    np.testing.assert_allclose(two.gross - two.net, 2 * (one.gross - one.net), atol=1e-15)


def _check(body: dict, name: str) -> dict:
    return next(c for c in body["checks"] if c["name"] == name)


def test_a_verification_on_margin_data_pays_for_the_margin(
    dataset, margin_dataset, tmp_path: Path
) -> None:
    plain = json.loads(
        run_verify(dataset, tmp_path / "a", "ma_crossover.py", "MovingAverageCrossover").report
    )
    margin = json.loads(
        run_verify(
            margin_dataset, tmp_path / "b", "ma_crossover.py", "MovingAverageCrossover"
        ).report
    )
    # the report says which rule it used; a margin-0 report has no new keys
    assert "knowledge_margin_s" not in plain["data"] and "margin_cost" not in plain["costs"]
    assert margin["data"]["knowledge_margin_s"] == 60
    assert margin["costs"]["margin_cost"] == {
        "method": "expected_abs_move",
        "margin_s": 60,
        "vol_lookback_bars": 20,
    }
    p, m = _check(plain, "cost_realism"), _check(margin, "cost_realism")
    assert m["metrics"]["gross_sharpe"] == p["metrics"]["gross_sharpe"]
    assert m["metrics"]["net_sharpe"] < p["metrics"]["net_sharpe"]
    assert m["metrics"]["stressed_net_sharpe"] < p["metrics"]["stressed_net_sharpe"]
    # the effect, measured: one day's sigma over a minute is a few bps a trade
    drop = p["metrics"]["net_sharpe"] - m["metrics"]["net_sharpe"]
    assert 0 < drop < 0.05


def test_the_research_view_pays_the_same_cost(dataset, margin_dataset, tmp_path: Path) -> None:
    with bench(dataset, tmp_path / "a") as b:
        plain = b.run({"fast": 10, "slow": 40})
    with bench(margin_dataset, tmp_path / "b") as b:
        margin = b.run({"fast": 10, "slow": 40})
    assert margin.metrics["sharpe"] < plain.metrics["sharpe"]


def test_a_dataset_that_mixes_margins_is_refused_before_a_trial(tmp_path: Path) -> None:
    root = tmp_path / "store"
    seed_store(root, n=400, seed=7)
    seed_store(root, venue="coinbase", provider_symbol="BTC-USD", n=400, seed=8)
    k = _knowledge({"kraken": {"crypto": 60}})
    files = [
        *normalize_bars(root, provider="kraken", provider_symbol="XBTUSD", tf="1d", knowledge=k),
        *normalize_bars(root, provider="coinbase", provider_symbol="BTC-USD", tf="1d", knowledge=k),
    ]
    version = build_dataset(root, files).dataset_version
    with pytest.raises(StoreError, match="mixes knowledge margins"):
        run_verify((root, version), tmp_path / "state", "ma_crossover.py", "MovingAverageCrossover")
    assert TrialRegistry(tmp_path / "state").all() == []
    with pytest.raises(StoreError, match="mixes knowledge margins"):
        bench((root, version), tmp_path / "state2")
    assert TrialRegistry(tmp_path / "state2").all() == []
