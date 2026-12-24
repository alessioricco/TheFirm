"""Buy and hold: a long-only strategy on one instrument must beat simply
holding that instrument (DECISIONS 2026-12-14).

Its in-sample Sharpe, net of costs, at the verifier's sizing, is compared with
the Sharpe of holding the instrument over the same bars, at the same size and
paying the same costs to enter. A rule that is long most of the time otherwise
passes on the instrument's own rise: a strategy that held BTC 91% of the time
looked fine on costs and sensitivity and was worse than holding BTC on Sharpe,
drawdown and return. The bar is `benchmark.min_excess_sharpe` (annualised;
`config/verify/`). Without a `benchmark` block the check isn't run.
"""

from __future__ import annotations

import pandas as pd

from firm.core.domain import CheckResult, CheckStatus
from firm.verify.backtest import metrics, run_backtest
from firm.verify.context import VerifyContext

NAME = "buy_and_hold"


def run(ctx: VerifyContext) -> CheckResult:
    th = ctx.config.benchmark
    assert th is not None
    n, ppy = ctx.oos_start, ctx.periods_per_year
    net = metrics(ctx.in_sample_backtest(), 0, n, ppy)
    hold = run_backtest(
        ctx.in_sample,
        pd.Series(1.0, index=ctx.in_sample.index),
        cost_bps=ctx.cost_bps,
        position=ctx.position,
        delay=ctx.fill_delay,
    )
    held = metrics(hold, 0, n, ppy)
    excess = net["sharpe"] - held["sharpe"]
    ok = excess > th.min_excess_sharpe  # matching holding adds nothing
    return CheckResult(
        name=NAME,
        status=CheckStatus.PASSED if ok else CheckStatus.FAILED,
        detail=(
            f"net Sharpe {net['sharpe']:.3f} vs buy and hold {held['sharpe']:.3f}: excess "
            f"{excess:+.3f} (min {th.min_excess_sharpe:+}); max drawdown "
            f"{net['max_drawdown']:.1%} vs {held['max_drawdown']:.1%}"
        ),
        metrics={
            "net_sharpe": net["sharpe"],
            "hold_sharpe": held["sharpe"],
            "excess_sharpe": excess,
            "max_drawdown": net["max_drawdown"],
            "hold_max_drawdown": held["max_drawdown"],
            "total_return": net["total_return"],
            "hold_total_return": held["total_return"],
            "exposure": net["exposure"],
        },
    )
