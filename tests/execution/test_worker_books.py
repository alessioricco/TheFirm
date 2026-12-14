"""The market worker as one strategy's book (paper service plan, step 3c).

- A deployment with a book reports its account as that book (its verdict and
  allocation), so the portfolio and the risk desk treat it as one.
- `retire()` (the owner's veto): from the next bar close the target is 0
  whatever the strategy says, so the position is sold at the next open;
  `done()` says when the book is flat with nothing working, so the service can
  stop it. A worker never retired is never done.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import ClassVar

from factories import verdict
from firm.core.config import load_risk
from firm.core.events import CollectingSink
from firm.core.heartbeat import HeartbeatMonitor
from firm.data.providers.base import NS, BarRow
from firm.execution.portfolio import FxBook, Portfolio
from firm.execution.simulator import MarketTrade, SimConfig
from firm.execution.worker import Deployment, MarketWorker
from firm.risk.desk import RiskDesk
from tests_worker_rig import RULES, T0, SpyVenue

D = Decimal


class AlwaysLong:
    name = "long"
    default_params: ClassVar[dict] = {}

    def signals(self, bars, params):
        return bars["close"].mul(0).add(1.0)


def rig():
    sink = CollectingSink()
    venue = SpyVenue(
        config=SimConfig(
            venue="binance",
            rules={"BTC-USD": RULES},
            maker_bps=D(10),
            taker_bps=D(10),
            spread_bps=D(2),
            slippage_bps=D(5),
            participation=D(1),
            balances={"USD": D(1250)},  # the book: 10% of £10,000 at 1.25 USD/GBP
        )
    )
    fx = FxBook(max_age=timedelta(hours=1))
    fx.update("GBP", "USD", D("1.25"), T0)
    portfolio = Portfolio(capital_gbp=D(10_000), allocations_pct={"crypto": 50})
    profile = load_risk(Path(__file__).resolve().parents[2] / "config" / "risk" / "default.yaml")
    desk = RiskDesk(profile, sink)
    worker: MarketWorker

    async def state(now):
        return portfolio.risk_state(now, [await worker.account()], fx)

    worker = MarketWorker(
        Deployment(
            verdict=verdict(verdict_id="v-a", strategy_id="long"),
            strategy_id="long",
            params={},
            market="crypto",
            venue="binance",
            instrument="BTC-USD",
            tf="1m",
            quote_currency="USD",
            lookback_bars=2,
            rebalance_threshold_pct=D(0),
            cost_buffer_bps=D(20),
            position_fraction=D("0.2"),
            book_allocation_pct=10.0,
        ),
        AlwaysLong(),
        venue,
        desk,
        state,
        HeartbeatMonitor(timedelta(seconds=10)),
        sink=sink,
    )
    return worker, desk, venue


async def bar(worker, desk, i: int) -> None:
    start = T0 + timedelta(minutes=i)
    px = D(50_000)
    worker.on_market(
        MarketTrade(instrument="BTC-USD", time=start + timedelta(seconds=30), price=px, size=D(10))
    )
    close = start + timedelta(minutes=1)
    worker.on_heartbeat(desk.heartbeat(close))
    o = int(start.timestamp()) * NS
    await worker.on_bar(
        BarRow(
            open_time_ns=o,
            close_time_ns=o + 60 * NS,
            open=float(px),
            high=float(px),
            low=float(px),
            close=float(px),
            volume=10.0,
        )
    )
    # the next open: a trade fills the working order
    worker.on_market(
        MarketTrade(instrument="BTC-USD", time=close + timedelta(seconds=1), price=px, size=D(10))
    )


async def held(venue) -> Decimal:
    return sum((p.quantity for p in await venue.positions()), D(0))


def test_a_book_reports_its_account_as_that_book() -> None:
    worker, _desk, _venue = rig()
    acct = asyncio.run(worker.account())
    assert (acct.verdict_id, acct.allocation_pct) == ("v-a", 10.0)


def test_a_retired_strategy_sells_at_the_next_open_then_is_done() -> None:
    worker, desk, venue = rig()

    async def go():
        for i in range(3):
            await bar(worker, desk, i)
        bought = await held(venue)
        assert bought > 0 and not await worker.done()  # never retired: never done
        worker.retire()
        await bar(worker, desk, 3)  # decides target 0 at this close; sold at the open
        assert await held(venue) == 0
        assert await worker.done()
        await bar(worker, desk, 4)  # retired and flat: it never buys again
        assert await held(venue) == 0

    asyncio.run(go())
    reasons = [o.reason for o in worker.outcomes]
    assert any("retired" in r for r in reasons)
