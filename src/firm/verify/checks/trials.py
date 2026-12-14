"""Trial count: every trial behind the candidate must be recorded, and the
in-sample Sharpe must survive the deflated-Sharpe correction for the global
number of trials (firm rule 5). Trial Sharpes are put on the candidate's bar
frequency before their variance is taken (DECISIONS 2026-11-19).

With `trials.effective` configured, near-identical trials are deflated as one:
trials are clustered by the correlation of their returns, and the benchmark
is the best of the clusters plus the best of the largest cluster's variants
(`firm.verify.effective`, DECISIONS 2026-12-13). The raw count is still
reported, and a trial without stored returns is its own cluster."""

from __future__ import annotations

import numpy as np

from firm.core.domain import CheckResult, CheckStatus
from firm.verify.context import VerifyContext
from firm.verify.effective import effective_benchmark, effective_trials
from firm.verify.state import opening_trial_id
from firm.verify.stats import deflated_sharpe, moments, probabilistic_sharpe

NAME = "trial_count"


def run(ctx: VerifyContext) -> CheckResult:
    th = ctx.config.trials
    known = ctx.registry.ids()
    missing = [t for t in ctx.trial_ids if t not in known]
    if not ctx.trial_ids or missing:
        return CheckResult(
            name=NAME,
            status=CheckStatus.FAILED,
            detail=f"unrecorded trials: {missing or 'candidate lists none'}",
        )
    # The candidate's own OOS opening (if any, from an earlier run) is not a
    # trial that could have influenced its selection: leaving it out keeps a
    # replay's report identical to the first run's.
    own_opening = opening_trial_id(ctx.scope, ctx.candidate_key)
    n_trials = max(1, len(known - {own_opening}))
    r = ctx.in_sample_backtest().net[1 : ctx.oos_start]
    # every trial's Sharpe on the candidate's bar frequency (a daily trial's
    # per-bar Sharpe is not comparable with an hourly one's)
    sharpes, unscaled = ctx.registry.scaled_sharpes(ctx.periods_per_year, ctx.trial_periods)
    m = deflated_sharpe(r, n_trials, sharpes)
    m["scale_periods_per_year"] = ctx.periods_per_year
    m["trial_sharpes_unscaled"] = float(unscaled)
    detail = f"deflated Sharpe {m['dsr']:.4f} after {n_trials} trials (min {th.min_dsr})"
    if th.effective is not None:
        m, detail = _effective(ctx, r, known - {own_opening}, m)
    ok = m["dsr"] >= th.min_dsr
    return CheckResult(
        name=NAME,
        status=CheckStatus.PASSED if ok else CheckStatus.FAILED,
        metrics=m,
        detail=detail
        + (f"; {unscaled} trial Sharpe(s) of unknown timeframe left out" if unscaled else ""),
    )


def _effective(
    ctx: VerifyContext, r: np.ndarray, ids: set[str], raw: dict[str, float]
) -> tuple[dict[str, float], str]:
    """The DSR against the effective benchmark; the raw-count numbers stay in
    the report under `raw_*` so the two can be compared."""
    cfg = ctx.config.trials.effective
    assert cfg is not None
    series, broken = ctx.registry.returns()
    by_id, _ = ctx.registry.scaled_sharpes_by_id(ctx.periods_per_year, ctx.trial_periods)
    eff = effective_trials(
        sorted(ids),
        {t: s for t, s in series.items() if t in ids},
        {t: s for t, s in by_id.items() if t in ids},
        threshold=cfg.correlation,
        min_overlap=cfg.min_overlap_bars,
    )
    t = len(r)
    sd = float(np.std(r, ddof=1)) if t > 1 else 0.0
    sr = float(np.mean(r)) / sd if sd > 0 else 0.0
    skew, kurt = moments(r)
    sr0, between = effective_benchmark(eff, 1.0 / max(t - 1, 1))
    m = {
        "dsr": probabilistic_sharpe(sr, sr0, t, skew, kurt),
        "sharpe_per_bar": sr,
        "expected_max_sharpe": sr0,
        "sharpe_variance": between,
        "within_cluster_variance": eff.within_variance,
        "largest_cluster": float(eff.largest),
        "n_trials": float(eff.n),
        "n_trials_raw": float(len(ids) or 1),
        "trials_with_returns": float(eff.with_returns),
        "trial_returns_unreadable": float(len(broken)),
        "cluster_correlation": cfg.correlation,
        "skew": skew,
        "kurtosis": kurt,
        "scale_periods_per_year": raw["scale_periods_per_year"],
        "trial_sharpes_unscaled": raw["trial_sharpes_unscaled"],
        "raw_dsr": raw["dsr"],
        "raw_expected_max_sharpe": raw["expected_max_sharpe"],
        "raw_sharpe_variance": raw["sharpe_variance"],
    }
    detail = (
        f"deflated Sharpe {m['dsr']:.4f} after {eff.n} effective trials "
        f"({len(ids) or 1} recorded, {eff.with_returns} with returns; "
        f"min {ctx.config.trials.min_dsr}; raw count: {raw['dsr']:.4f})"
    )
    if broken:
        detail += f"; {len(broken)} trial(s) with unreadable returns counted alone"
    return m, detail
