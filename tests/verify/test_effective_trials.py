"""Effective number of trials (DECISIONS 2026-12-13; docs/plans/effective-trials.md).

Near-identical trials (parameter nudges of one idea, the same backtest on
re-processed data) are deflated as one cluster; every trial is still
recorded and counted (firm rule 5). What must hold:

- clustering is deterministic, needs *every* pair in a cluster to correlate,
  and never links trials it can't compare (no returns, another bar
  frequency, too few shared bars): those stay alone, as in the raw count;
- with no stored returns the check gives the raw count's deflated Sharpe;
- on pure noise the effective count still passes at most ~5% of searches,
  including a search that is all variants of one idea (rule 13: measured,
  not assumed), and a real edge found among variants passes far more often
  than under the raw count;
- a trial's returns are write-once and checked against their hash.
"""

from __future__ import annotations

import shutil

import numpy as np
import pytest
import yaml

from firm.core.domain import TrialRecord
from firm.verify.effective import (
    EffectiveTrials,
    ReturnSeries,
    complete_linkage,
    correlation_matrix,
    effective_benchmark,
    effective_trials,
)
from firm.verify.runner import verify_strategy_file
from firm.verify.state import TrialRegistry
from firm.verify.stats import deflated_sharpe, moments, probabilistic_sharpe
from verify_helpers import EXAMPLES, NOW, REPO

DAY = 365.0


def _series(r: np.ndarray, ppy: float = DAY, start: int = 0) -> ReturnSeries:
    return ReturnSeries(np.arange(start, start + len(r), dtype=np.int64), r, ppy)


def _family(rng, k: int, m: int, rho: float, t: int, edge: float = 0.0):
    """k independent ideas x m variants; variants of one idea correlate ~rho."""
    ids, series, sharpes, rets = [], {}, {}, {}
    base = rng.standard_normal((k, t))
    for i in range(k):
        for j in range(m):
            r = (np.sqrt(rho) * base[i] + np.sqrt(1 - rho) * rng.standard_normal(t)) * 0.01
            r = r + (edge * 0.01 if i == 0 else 0.0)
            tid = f"t-{i:02d}{j:02d}"
            ids.append(tid)
            series[tid] = _series(r)
            rets[tid] = r
            sharpes[tid] = float(r.mean() / r.std(ddof=1))
    return ids, series, sharpes, rets


# --------------------------------------------------------------------------- clustering


def test_variants_of_one_idea_form_one_cluster_and_independent_ideas_stay_apart() -> None:
    rng = np.random.default_rng(3)
    ids, series, sharpes, _ = _family(rng, k=3, m=4, rho=0.97, t=600)
    eff = effective_trials(ids, series, sharpes, threshold=0.9, min_overlap=100)
    assert eff.n == 3
    assert sorted(len(c) for c in eff.clusters) == [4, 4, 4]
    assert eff.largest == 4 and eff.with_returns == 12


def test_clustering_is_deterministic_whatever_the_order() -> None:
    rng = np.random.default_rng(4)
    ids, series, sharpes, _ = _family(rng, k=4, m=3, rho=0.93, t=400)
    a = effective_trials(ids, series, sharpes, threshold=0.9, min_overlap=100)
    b = effective_trials(ids[::-1], series, sharpes, threshold=0.9, min_overlap=100)
    assert a == b


def test_complete_linkage_needs_every_pair_to_correlate() -> None:
    # a~b and b~c strongly, but a and c only weakly: a chain is not a cluster
    corr = np.array([[1.0, 0.95, 0.5], [0.95, 1.0, 0.95], [0.5, 0.95, 1.0]])
    clusters = complete_linkage(["a", "b", "c"], corr, 0.9)
    assert len(clusters) == 2 and ["a", "b"] in clusters


def test_trials_that_cannot_be_compared_are_never_linked() -> None:
    r = np.random.default_rng(5).standard_normal(300) * 0.01
    series = {
        "same": _series(r),
        "hourly": _series(r, ppy=DAY * 24),  # another bar frequency
        "short": _series(r[:50]),  # too few shared bars
        "disjoint": _series(r, start=10_000),  # no shared bars at all
        "flat": _series(np.zeros(300)),
    }
    ids = ["copy", *series]
    series["copy"] = _series(r.copy())
    corr = correlation_matrix(ids, series | {"none": _series(np.array([]))}, 100)
    assert corr[0, 1] == pytest.approx(1.0)  # an exact copy links
    assert np.isnan(corr[0, 2:]).all()
    eff = effective_trials([*ids, "no-returns"], series, {}, threshold=0.9, min_overlap=100)
    assert eff.n == 6  # copy+same, then every other trial alone


def test_exact_copies_add_nothing_to_the_benchmark() -> None:
    eff = EffectiveTrials(
        clusters=[["a", "b", "c"]], sharpes=[0.05], within_variance=0.0, largest=3, with_returns=3
    )
    assert effective_benchmark(eff, 1 / 499) == (0.0, 1 / 499)


# --------------------------------------------------------------------------- calibration


def _search(rng, k, m, rho, t, *, edge=0.0, raw=False) -> float:
    ids, series, sharpes, rets = _family(rng, k, m, rho, t, edge)
    best = max(ids, key=lambda i: sharpes[i])
    r = rets[best]
    if raw:
        return deflated_sharpe(r, len(ids), list(sharpes.values()))["dsr"]
    eff = effective_trials(ids, series, sharpes, threshold=0.9, min_overlap=100)
    sr0, _ = effective_benchmark(eff, 1 / (t - 1))
    return probabilistic_sharpe(sharpes[best], sr0, t, *moments(r))


@pytest.mark.parametrize(
    ("k", "m", "rho"),
    [
        (5, 6, 0.95),  # five ideas, nudged variants of each
        (1, 20, 0.95),  # one idea, twenty variants: still a search
        (12, 1, 0.0),  # independent trials: the effective count is the raw count
        (2, 15, 0.91),  # variants just above the clustering threshold
    ],
)
def test_on_pure_noise_at_most_about_5_percent_of_searches_pass(k, m, rho) -> None:
    rng = np.random.default_rng(20261213 + k * 100 + m)
    runs = 300
    passed = sum(_search(rng, k, m, rho, 400) >= 0.95 for _ in range(runs))
    # 5% expected under a calibrated test; 8% is ~2 standard errors above it
    assert passed / runs <= 0.08, f"{passed}/{runs} noise searches passed"


def test_a_real_edge_among_variants_passes_far_more_often_than_under_the_raw_count() -> None:
    runs, eff_pass, raw_pass = 120, 0, 0
    for seed in range(runs):
        args = (5, 6, 0.95, 400)
        eff_pass += _search(np.random.default_rng(seed), *args, edge=0.2) >= 0.95
        raw_pass += _search(np.random.default_rng(seed), *args, edge=0.2, raw=True) >= 0.95
    assert eff_pass > 3 * max(raw_pass, 1), (eff_pass, raw_pass)


# --------------------------------------------------------------------------- the store


def test_returns_are_write_once_and_checked_against_their_hash(tmp_path) -> None:
    reg = TrialRegistry(tmp_path)
    r = _series(np.array([0.01, -0.02, 0.005]))
    assert reg.attach_returns("t-1", r)
    assert not reg.attach_returns("t-1", _series(np.array([0.5, 0.5, 0.5])))  # first one counts
    series, broken = reg.returns()
    assert np.array_equal(series["t-1"].net, r.net) and broken == []
    (path,) = (tmp_path / "trial_returns").glob("*.json")
    path.write_text(path.read_text().replace("0.01", "0.02"))  # tampered
    series, broken = reg.returns()
    assert series == {} and broken == ["t-1"]


def test_aliased_trials_find_their_returns_under_the_canonical_id(tmp_path) -> None:
    reg = TrialRegistry(tmp_path)
    reg.attach_returns("t-old", _series(np.array([0.01, 0.02])))
    reg.alias("t-old", "t-new")
    series, _ = reg.returns()
    assert list(series) == ["t-new"]


# --------------------------------------------------------------------------- end to end


def _config(tmp_path, effective: bool):
    root = tmp_path / ("cfg-eff" if effective else "cfg-raw")
    shutil.copytree(REPO / "config", root)
    path = root / "verify" / "default.yaml"
    cfg = yaml.safe_load(path.read_text())
    if effective:
        cfg["trials"]["effective"] = {"correlation": 0.9, "min_overlap_bars": 100}
    else:
        cfg["trials"].pop("effective", None)
    path.write_text(yaml.safe_dump(cfg))
    return root


def _verify(dataset, state, config_root, params=None):
    root, version = dataset
    return verify_strategy_file(
        strategy_path=EXAMPLES / "ma_crossover.py",
        class_name="MovingAverageCrossover",
        params=params,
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


def _check(result):
    (c,) = [c for c in result.verdict.checks if c.name == "trial_count"]
    return c


def _old_trials(state, n: int) -> None:
    """Trials counted before returns were kept (no returns stored)."""
    reg = TrialRegistry(state)
    for i in range(n):
        reg.record(
            TrialRecord(
                trial_id=f"t-legacy{i}",
                experiment_id="e-old",
                strategy_id="ma_crossover",
                parameters={"fast": 10 + i},
                metrics={"sharpe_per_bar": 0.01 * (i - 2), "periods_per_year": DAY},
                dataset_version="ds-old",
                recorded_at=NOW,
            )
        )


def test_without_stored_returns_the_check_matches_the_raw_count(dataset, tmp_path) -> None:
    raw_state, eff_state = tmp_path / "raw", tmp_path / "eff"
    _old_trials(raw_state, 5)
    _old_trials(eff_state, 5)
    raw = _check(_verify(dataset, raw_state, _config(tmp_path, effective=False)))
    eff = _check(_verify(dataset, eff_state, _config(tmp_path, effective=True)))
    assert eff.metrics["n_trials"] == eff.metrics["n_trials_raw"] == raw.metrics["n_trials"] == 6
    assert eff.metrics["trials_with_returns"] == 1  # only the verification's own trial
    assert eff.metrics["dsr"] == pytest.approx(raw.metrics["dsr"], abs=1e-9)
    assert eff.metrics["raw_dsr"] == pytest.approx(raw.metrics["dsr"], abs=1e-9)
    assert "effective trials" in eff.detail and "raw count" in eff.detail


def test_nudged_variants_count_as_one_idea(dataset, tmp_path) -> None:
    state, cfg = tmp_path / "state", _config(tmp_path, effective=True)
    for fast in (10, 11, 12):  # three verifications of nudged variants
        result = _verify(dataset, state, cfg, params={"fast": fast, "slow": 40})
    c = _check(result)
    # four trials recorded (three in-sample runs and the first one's OOS opening)
    assert c.metrics["n_trials_raw"] == 4
    assert c.metrics["trials_with_returns"] == 3
    assert c.metrics["n_trials"] == 2  # the variants as one idea, the opening alone
    assert c.metrics["largest_cluster"] == 3
    # Not necessarily a higher DSR: the raw count takes its variance from three
    # near-identical Sharpes (tiny, so it barely deflates); with one cluster of
    # Sharpes the effective count uses the null variance instead.


def test_the_report_is_reproducible_with_effective_trials(dataset, tmp_path) -> None:
    cfg = _config(tmp_path, effective=True)
    state = tmp_path / "state"
    _verify(dataset, state, cfg, params={"fast": 11, "slow": 40})
    shutil.copytree(state, tmp_path / "copy")
    a = _verify(dataset, state, cfg)
    b = _verify(dataset, tmp_path / "copy", cfg)
    assert a.verdict.verdict_id == b.verdict.verdict_id


def test_running_an_old_trial_again_attaches_its_returns(dataset, tmp_path) -> None:
    state, cfg = tmp_path / "state", _config(tmp_path, effective=True)
    _verify(dataset, state, cfg)
    # simulate a trial counted before returns were kept: drop its returns
    shutil.rmtree(state / "trial_returns")
    (state / "trial_returns.jsonl").unlink()
    assert TrialRegistry(state).returns() == ({}, [])
    _verify(dataset, state, cfg)  # the same backtest: the same trial, now with returns
    series, _ = TrialRegistry(state).returns()
    assert len(series) == 1 and TrialRegistry(state).count() == 2  # + its OOS opening
