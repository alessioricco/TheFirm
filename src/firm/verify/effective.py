"""Effective number of trials: near-identical trials counted once.

The deflated Sharpe ratio (`stats.deflated_sharpe`) assumes the N trials are
independent. Ten parameter nudges of one idea are closer to one trial than to
ten, so a raw count over-deflates a strategy whose search was mostly variants
of itself. Following López de Prado (2019, "A data science solution to the
multiple-testing crisis in financial research"), trials are clustered by the
correlation of their returns, and the deflation uses the number of clusters
and the variance of the clusters' Sharpe ratios. Every trial is still recorded
and counted (firm rule 5): this changes only how they are deflated.

Deterministic on purpose (the report's hash is the verdict ID):

- correlation over the bars two trials share (same bar frequency, same close
  times), at least `min_overlap` of them; otherwise the pair is unlinked;
- complete linkage at a fixed `threshold`: two clusters merge only if *every*
  pair across them correlates at least that much; ties break by trial ID;
- a trial without stored returns (older trials, OOS openings) is unlinked:
  its own cluster, as conservative as the raw count.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

import numpy as np
import pandas as pd

from firm.verify.stats import expected_max_sharpe


@dataclass(frozen=True)
class ReturnSeries:
    """A trial's per-bar net returns keyed by bar close time (ns since epoch)."""

    close_ns: np.ndarray
    net: np.ndarray
    periods_per_year: float

    @classmethod
    def from_backtest(
        cls, bars: pd.DataFrame, net: np.ndarray, periods_per_year: float
    ) -> ReturnSeries:
        """A backtest's net returns by bar close, without bar 0 (always 0: no
        position yet)."""
        close = pd.DatetimeIndex(bars["close_time"]).as_unit("ns").asi8
        return cls(
            close_ns=np.asarray(close[1:], dtype=np.int64),
            net=np.asarray(net[1:], dtype=float),
            periods_per_year=float(periods_per_year),
        )


def correlation_matrix(
    ids: Sequence[str], series: Mapping[str, ReturnSeries], min_overlap: int
) -> np.ndarray:
    """Pairwise return correlation; NaN where two trials can't be compared
    (no returns, another bar frequency, too few shared bars, a flat series)."""
    n = len(ids)
    out = np.full((n, n), np.nan)
    np.fill_diagonal(out, 1.0)
    groups: dict[float, list[int]] = {}
    for i, tid in enumerate(ids):
        s = series.get(tid)
        if s is not None and len(s.net):
            groups.setdefault(float(s.periods_per_year), []).append(i)
    for members in groups.values():
        if len(members) < 2:
            continue
        frame = pd.DataFrame(
            {
                k: pd.Series(series[ids[i]].net, index=series[ids[i]].close_ns)
                for k, i in enumerate(members)
            }
        )
        c = frame.corr(min_periods=min_overlap).to_numpy()
        for a, i in enumerate(members):
            for b, j in enumerate(members):
                if i != j:
                    out[i, j] = c[a, b]
    return out


def complete_linkage(ids: Sequence[str], corr: np.ndarray, threshold: float) -> list[list[str]]:
    """Clusters in which every pair correlates at least `threshold` (NaN: never).

    Agglomerative: repeatedly merge the two clusters whose weakest cross pair
    is strongest, while that is >= threshold. Clusters are kept in the order of
    their smallest member's position, so ties break the same way every time.
    """
    order = sorted(range(len(ids)), key=lambda i: ids[i])
    clusters = [[i] for i in order]
    link = np.where(np.isnan(corr), -np.inf, corr)[np.ix_(order, order)].astype(float)
    np.fill_diagonal(link, -np.inf)
    while len(clusters) > 1:
        flat = int(np.argmax(link))  # first maximum: smallest (row, col)
        a, b = divmod(flat, len(clusters))
        if not link[a, b] >= threshold:
            break
        a, b = min(a, b), max(a, b)
        clusters[a] = clusters[a] + clusters[b]
        merged = np.minimum(link[a], link[b])  # complete linkage: the weakest pair
        link[a, :] = merged
        link[:, a] = merged
        link[a, a] = -np.inf
        link = np.delete(np.delete(link, b, axis=0), b, axis=1)
        del clusters[b]
    return [sorted(ids[i] for i in c) for c in clusters]


@dataclass(frozen=True)
class EffectiveTrials:
    clusters: list[list[str]]
    sharpes: list[float]  # one per cluster that has trial Sharpes: their mean
    within_variance: float  # pooled variance of trial Sharpes inside clusters
    largest: int  # members of the largest cluster
    with_returns: int  # trials that had stored returns to cluster on

    @property
    def n(self) -> int:
        return max(1, len(self.clusters))


def effective_trials(
    ids: Sequence[str],
    series: Mapping[str, ReturnSeries],
    sharpes: Mapping[str, float],
    *,
    threshold: float,
    min_overlap: int,
) -> EffectiveTrials:
    """Cluster `ids` and give each cluster one Sharpe (the mean of its members'
    Sharpes on the candidate's scale; clusters with none are left out of the
    variance, as trials without a Sharpe are today)."""
    ids = sorted(ids)
    corr = correlation_matrix(ids, series, min_overlap)
    clusters = complete_linkage(ids, corr, threshold)
    cluster_sharpes = []
    squares, dof = 0.0, 0
    for c in clusters:
        known = np.array([sharpes[t] for t in c if t in sharpes])
        if len(known):
            cluster_sharpes.append(float(known.mean()))
        if len(known) > 1:
            squares += float(np.sum((known - known.mean()) ** 2))
            dof += len(known) - 1
    return EffectiveTrials(
        clusters=clusters,
        sharpes=cluster_sharpes,
        within_variance=squares / dof if dof else 0.0,
        largest=max((len(c) for c in clusters), default=1),
        with_returns=sum(1 for t in ids if t in series),
    )


def effective_benchmark(eff: EffectiveTrials, null_variance: float) -> tuple[float, float]:
    """SR0 for a search of clustered trials, and the between-cluster variance used.

    Two stages: the best of `eff.n` independent ideas (variance of the
    clusters' Sharpes, or the null `1/(T-1)` with fewer than two), plus the
    best of the largest cluster's variants around their idea (the pooled
    within-cluster variance). Picking the best of twenty near-copies is still
    a search, and the second term charges for it; exact copies add nothing."""
    between = float(np.var(eff.sharpes, ddof=1)) if len(eff.sharpes) >= 2 else null_variance
    sr0 = expected_max_sharpe(eff.n, between) + expected_max_sharpe(
        eff.largest, eff.within_variance
    )
    return sr0, between


def correlation(a: ReturnSeries, b: ReturnSeries, min_overlap: int) -> float | None:
    """Return correlation of two strategies, also across bar frequencies: the
    finer series is compounded onto the coarser one's bars (each coarser bar
    takes the finer bars that closed in (previous close, its close]). None
    when they share fewer than `min_overlap` bars or one is flat.

    Used by the promotion gate. (The effective trial count still links only
    trials of the same frequency: see the module docstring.)"""
    if a.periods_per_year < b.periods_per_year:
        a, b = b, a  # a: the finer (or equal) series, b: the coarser
    if a.periods_per_year == b.periods_per_year:
        x = pd.Series(a.net, index=a.close_ns)
        y = pd.Series(b.net, index=b.close_ns)
    else:
        bucket = np.searchsorted(b.close_ns, a.close_ns, side="left")  # first close >= t
        inside = (bucket > 0) & (bucket < len(b.close_ns))  # a full coarser interval
        grown = pd.Series(np.log1p(a.net[inside])).groupby(bucket[inside]).sum()
        x = pd.Series(np.expm1(grown.to_numpy()), index=b.close_ns[grown.index.to_numpy()])
        y = pd.Series(b.net, index=b.close_ns)
    both = pd.concat([x, y], axis=1, join="inner").dropna()
    if len(both) < min_overlap:
        return None
    c = both.iloc[:, 0].corr(both.iloc[:, 1])
    return None if c != c else float(c)
