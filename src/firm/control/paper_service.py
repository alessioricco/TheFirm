"""`firm paper serve`: every promoted strategy on paper, each from its own book
(`docs/plans/paper-service.md`, step 3c).

`Supervisor` is the management logic, kept apart from the I/O so it can be
tested: each minute `reconcile(specs)` compares the promoted strategies
(`control.deployments`) with what runs.

- **Start.** A new promotion is built (`build(spec, stop)`: strategy, book,
  simulator, worker, feeds) and runs; its first decision is at its next bar
  close. One that can't be built (the deployment gate refuses, the file
  changed, no FX rate) is reported once and not retried until the service
  restarts.
- **Allocations add up.** A strategy whose allocation would take its market
  past the market's share of paper capital (`config/risk`
  `paper_allocation_pct`) is refused with why; the others keep theirs.
- **Veto.** A strategy no longer promoted (the owner vetoed it) is retired:
  target 0 from its next close, so it sells at the next open; it stops once
  its book is flat with nothing working.
- **Isolation.** A deployment whose task fails is stopped and reported; the
  others keep trading.

Every start, refusal, retirement and stop is a MARKET_STATUS event. The live
builder (`PaperService`) wires the desks in-process, as `firm paper run
--no-bus` does: while H's single run uses the bus, a second risk desk there
would compete for its proposals. H's holdings are outside this service's risk
desk until H is retired (DECISIONS 2026-12-14).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import signal
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Protocol

from firm.control.books import open_book, paper_book
from firm.control.deployments import DeploymentSpec, deployments
from firm.control.killswitch import owner_commands
from firm.control.paper import PAPER_CPU_SECONDS, RestBars, Tee, balances_after, venue_rules
from firm.core.config import load_config, load_fee_schedule, load_notify
from firm.core.domain import LedgerEventType
from firm.core.events import EventSink
from firm.core.heartbeat import HeartbeatMonitor
from firm.data.dataset import capture_methods
from firm.data.fetch import Fetcher, Transport, http_get
from firm.data.providers.base import NS
from firm.data.reference import latest_instruments
from firm.data.streams.feed import Feed
from firm.execution.adapter import VenueMode
from firm.execution.deploy import position_fraction, verdict_for_deployment
from firm.execution.portfolio import FxBook, Portfolio, starting_cash
from firm.execution.runner import MarketRunner
from firm.execution.simulator import PaperSimulator, SimConfig
from firm.execution.worker import Deployment, MarketWorker
from firm.ledger.sink import LedgerSink, ledger_path
from firm.ledger.store import Ledger
from firm.notify.alerts import AlertingSink, Outbox, Sender
from firm.risk.desk import RiskDesk
from firm.verify.strategy import load_strategy, private_root, sandbox_policy

STARTED, REFUSED, RETIRING, STOPPED = (
    "deployment_started",
    "refused",
    "retiring",
    "deployment_stopped",
)


class Retirable(Protocol):
    def retire(self) -> None: ...

    async def done(self) -> bool: ...


@dataclass
class Deployed:
    spec: DeploymentSpec
    worker: Retirable
    task: asyncio.Task[Any]  # runs until `stop` is set (or fails)
    stop: asyncio.Event
    retiring: bool = False


Build = Callable[[DeploymentSpec, asyncio.Event], Awaitable[Deployed]]


def _now() -> str:
    return datetime.now(UTC).isoformat()


class Supervisor:
    def __init__(
        self,
        *,
        build: Build,
        sink: EventSink,
        market_allocation_pct: dict[str, float],
        log: Callable[[str], None] = print,
    ) -> None:
        self.build = build
        self.sink = sink
        self.market_allocation_pct = market_allocation_pct
        self.log = log
        self.running: dict[str, Deployed] = {}
        self._refused: set[str] = set()  # reported once; retried only after a restart

    def _emit(self, kind: str, spec: DeploymentSpec, text: str, **extra: Any) -> None:
        self.log(text)
        self.sink.emit(
            LedgerEventType.MARKET_STATUS,
            text,
            {
                "kind": kind,
                "market": spec.market,
                "venue": spec.venue,
                "verdict_id": spec.verdict_id,
                "strategy_id": spec.strategy_id,
                "at": _now(),
            }
            | extra,
        )

    def _refuse(self, spec: DeploymentSpec, why: str) -> None:
        if spec.verdict_id in self._refused:
            return
        self._refused.add(spec.verdict_id)
        self._emit(
            REFUSED, spec, f"{spec.strategy_id} ({spec.verdict_id}) not started: {why}", reason=why
        )

    async def _stop(self, d: Deployed, failure: str | None = None) -> None:
        d.stop.set()
        with contextlib.suppress(Exception, asyncio.CancelledError):
            await d.task
        self.running.pop(d.spec.verdict_id, None)
        self._emit(
            STOPPED,
            d.spec,
            f"{d.spec.strategy_id} ({d.spec.verdict_id}) stopped"
            + (f" by a failure: {failure}" if failure else ""),
            failure=failure,
        )

    async def reconcile(self, specs: list[DeploymentSpec]) -> None:
        wanted = {s.verdict_id: s for s in specs}
        # failures first: a crashed deployment frees its place
        for d in list(self.running.values()):
            if d.task.done() and not d.stop.is_set():
                exc = d.task.exception() if not d.task.cancelled() else None
                self._refused.add(d.spec.verdict_id)  # not restarted until the service is
                await self._stop(d, failure=repr(exc) if exc else "it ended by itself")
        # vetoed: retire, then stop once flat
        for vid, d in list(self.running.items()):
            if vid in wanted:
                continue
            if not d.retiring:
                d.worker.retire()
                d.retiring = True
                self._emit(
                    RETIRING,
                    d.spec,
                    f"{d.spec.strategy_id} ({vid}) vetoed: it sells at the next open",
                )
            elif await d.worker.done():
                await self._stop(d)
        # new promotions, in promotion order, within each market's share
        for vid, s in wanted.items():
            if vid in self.running or vid in self._refused:
                continue
            share = self.market_allocation_pct.get(s.market)
            used = sum(
                d.spec.allocation_pct for d in self.running.values() if d.spec.market == s.market
            )
            if share is None:
                self._refuse(s, f"no paper allocation for market {s.market}")
                continue
            if used + s.allocation_pct > share:
                self._refuse(
                    s,
                    f"{s.market} would hold {used + s.allocation_pct:g}% of paper capital in "
                    f"strategies, above its {share:g}%",
                )
                continue
            stop = asyncio.Event()
            try:
                d = await self.build(s, stop)
            except Exception as exc:  # the gate refused, no FX, a missing file: reported
                self._refuse(s, str(exc)[:300])
                continue
            self.running[vid] = d
            self._emit(
                STARTED,
                s,
                f"{s.strategy_id} ({vid}) trading on paper: {s.venue} {s.instrument} {s.tf}, "
                f"{s.allocation_pct:g}% of paper capital",
                allocation_pct=s.allocation_pct,
            )

    async def close(self) -> None:
        for d in list(self.running.values()):
            await self._stop(d)


# --------------------------------------------------------------------------- the live service


@dataclass
class PaperService:
    """The desks in-process (one risk desk for every book), FX streams shared,
    and one strategy, book, simulator, worker, bar source and trade stream per
    deployment, managed by a `Supervisor` that re-reads the ledger every
    `poll_seconds`."""

    config_root: Path
    jurisdiction: str
    market: str
    data_root: Path
    state_root: Path
    lookback: int = 200
    poll_seconds: float = 60.0
    examples: Path | None = None
    seconds: float | None = None
    transport: Transport = http_get
    log: Callable[[str], None] = print
    notifier: Sender | None = None
    stop: asyncio.Event = field(default_factory=asyncio.Event)

    async def run(self) -> int:
        cfg = load_config(self.config_root, self.jurisdiction, [self.market])
        mp = cfg.markets[self.market]
        ledger = Ledger(ledger_path(self.state_root))
        recorded: EventSink = Tee(LedgerSink(ledger), self.log)
        sink: EventSink = recorded
        tasks: list[asyncio.Task[None]] = []
        outbox: Outbox | None = None
        if self.notifier is not None:
            notify_cfg = load_notify(self.config_root)
            outbox = Outbox(self.notifier, recorded, notify_cfg)
            sink = AlertingSink(recorded, outbox, notify_cfg)
            tasks.append(asyncio.create_task(outbox.run(self.stop)))

        desk = RiskDesk(cfg.risk, sink)
        desk.restore(owner_commands(ledger))  # the owner's kill switches survive a restart
        if desk.halted(self.market):
            self.log(f"kill switch is ON for {self.market}: no new buying until `firm resume`")
        fx_pairs = mp.execution.fx
        fx = FxBook(max_age=timedelta(seconds=min(p.max_age_seconds for p in fx_pairs)))
        pair_of = {(p.provider, p.symbol): (p.base, p.quote) for p in fx_pairs}
        for provider in sorted({p.provider for p in fx_pairs}):

            def on_fx(symbol: str, trade: Any, provider: str = provider) -> None:
                base, quote = pair_of[(provider, symbol)]
                fx.update(
                    base,
                    quote,
                    Decimal(str(trade["price"])),
                    datetime.fromtimestamp(trade["time_ns"] / NS, tz=UTC),
                )

            feed = Feed(
                provider,
                [p.symbol for p in fx_pairs if p.provider == provider],
                root=self.data_root,
                sink=sink,
                on_trade=on_fx,
                stale_after=timedelta(seconds=min(p.max_age_seconds for p in fx_pairs)),
            )
            tasks.append(asyncio.create_task(feed.run(self.stop)))

        portfolio = Portfolio(capital_gbp=cfg.risk.paper_capital_gbp, allocations_pct={})
        workers: dict[str, MarketWorker] = {}

        async def risk_state(now: datetime):  # type: ignore[no-untyped-def]
            return portfolio.risk_state(now, [await w.account() for w in workers.values()], fx)

        async def build(spec: DeploymentSpec, stop: asyncio.Event) -> Deployed:
            loaded = load_strategy(
                spec.strategy_path,
                spec.class_name,
                sandbox=_policy(
                    spec.strategy_path, self.data_root, self.state_root, self.config_root
                ),
                private_root=private_root(self.data_root),
            )
            try:
                worker, runner, trades = await self._deployment(
                    spec, loaded, cfg, ledger, sink, fx, desk, risk_state
                )
            except BaseException:
                loaded.close()
                raise
            workers[spec.verdict_id] = worker

            async def run() -> None:
                try:
                    await asyncio.gather(trades.run(stop), runner.run(stop))
                finally:
                    workers.pop(spec.verdict_id, None)
                    loaded.close()

            return Deployed(spec=spec, worker=worker, task=asyncio.create_task(run()), stop=stop)

        supervisor = Supervisor(
            build=build,
            sink=sink,
            market_allocation_pct={self.market: cfg.risk.markets[self.market].paper_allocation_pct},
            log=self.log,
        )
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, self.stop.set)
        if self.seconds is not None:
            loop.call_later(self.seconds, self.stop.set)
        told: set[str] = set()
        try:
            while not self.stop.is_set():
                found, missing = deployments(
                    ledger, state=self.state_root, data_root=self.data_root, examples=self.examples
                )
                for vid, why in missing:
                    if vid not in told:
                        told.add(vid)
                        self.log(f"{vid} promoted but can't run: {why}")
                await supervisor.reconcile([s for s in found if s.market == self.market])
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self.stop.wait(), timeout=self.poll_seconds)
        finally:
            self.stop.set()
            await supervisor.close()
            await asyncio.gather(*tasks, return_exceptions=True)
            for sig in (signal.SIGINT, signal.SIGTERM):
                loop.remove_signal_handler(sig)
            if outbox is not None:
                await outbox.drain()
        return 0

    async def _deployment(  # type: ignore[no-untyped-def]
        self, spec: DeploymentSpec, loaded, cfg, ledger, sink, fx, desk, risk_state
    ):
        mp = cfg.markets[spec.market]
        fees = load_fee_schedule(self.config_root, mp.costs.fee_schedule_for(spec.venue))
        params = dict(loaded.strategy.default_params) | dict(spec.params)
        report = (self.state_root / "reports" / f"{spec.verdict_id}.json").read_bytes()
        verdict = verdict_for_deployment(  # the deployment gate, before any order
            report,
            code_sha256=loaded.code_sha256,
            params=params,
            venue=spec.venue,
            instrument=spec.instrument,
            tf=spec.tf,
            capture_methods=capture_methods(
                self.data_root, json.loads(report)["data"]["dataset_version"]
            ),
            issued_at=datetime.now(UTC),
        )
        rec = latest_instruments(self.data_root)[(spec.venue, spec.instrument)][1]
        rest_symbol = rec.provider_symbols[spec.venue]
        stream_provider = f"{spec.venue}_ws"
        stream_symbol = rec.provider_symbols.get(stream_provider)
        if stream_symbol is None:
            raise ValueError(
                f"no {stream_provider} symbol for {spec.instrument}: record it with "
                "`firm data add-symbol`"
            )
        rules = await asyncio.to_thread(
            venue_rules, spec.venue, spec.instrument, rest_symbol, rec, self.transport
        )
        opening, fills = paper_book(ledger, spec.verdict_id)
        if opening is None:
            deadline = datetime.now(UTC) + timedelta(seconds=120)
            while (rate := fx.to_gbp(rec.quote, datetime.now(UTC))) is None:
                if datetime.now(UTC) > deadline:
                    raise RuntimeError(f"no live {rec.quote}->GBP rate in 2 minutes")
                await asyncio.sleep(0.5)
            cash = starting_cash(cfg.risk.paper_capital_gbp, spec.allocation_pct, rate)
            opening = open_book(
                ledger,
                sink,
                verdict_id=spec.verdict_id,
                strategy_id=spec.strategy_id,
                market=spec.market,
                venue=spec.venue,
                allocation_pct=Decimal(str(spec.allocation_pct)),
                balances={rec.quote: cash},
                fx_to_gbp=rate,
                at=datetime.now(UTC),
            )
        balances = balances_after(opening, fills, {spec.instrument: rules})
        sim = PaperSimulator(
            VenueMode.PAPER,
            live_trading=cfg.jurisdiction.live_trading,
            config=SimConfig(
                venue=spec.venue,
                rules={spec.instrument: rules},
                maker_bps=Decimal(str(fees.maker_bps)),
                taker_bps=Decimal(str(fees.taker_bps)),
                spread_bps=Decimal(str(mp.costs.spread_bps)),
                slippage_bps=Decimal(str(mp.costs.slippage_bps)),
                participation=mp.execution.participation,
                balances=balances,
            ),
        )
        worker = MarketWorker(
            Deployment(
                verdict=verdict,
                strategy_id=verdict.strategy_id,
                params=params,
                market=spec.market,
                venue=spec.venue,
                instrument=spec.instrument,
                tf=spec.tf,
                quote_currency=rec.quote,
                lookback_bars=self.lookback,
                rebalance_threshold_pct=mp.execution.rebalance_threshold_pct,
                cost_buffer_bps=sim.taker_buffer_bps(),
                position_fraction=position_fraction(report),
                book_allocation_pct=spec.allocation_pct,
            ),
            loaded.strategy,
            sim,
            desk,
            risk_state,
            HeartbeatMonitor(timedelta(seconds=mp.execution.heartbeat_timeout_seconds)),
            sink=sink,
            clock=lambda: datetime.now(UTC),
        )
        bars = RestBars(
            Fetcher(self.data_root, transport=self.transport, log=lambda _: None),
            spec.venue,
            rest_symbol,
            spec.tf,
        )
        worker.warm_up(await asyncio.to_thread(bars.warm_up, datetime.now(UTC), self.lookback))
        runner = MarketRunner(
            worker=worker,
            builder=None,
            symbol=stream_symbol,
            fx=fx,
            fx_pair=None,
            risk_heartbeat=desk.heartbeat,
            stale=lambda now: {},
            bar_source=bars,
            sink=sink,
        )
        trades = Feed(
            stream_provider,
            [stream_symbol],
            root=self.data_root,
            sink=sink,
            on_trade=runner.on_trade,
            on_gap=runner.on_gap,
            stale_after=timedelta(seconds=mp.data.stale_after_seconds),
        )
        runner.stale = trades.check
        return worker, runner, trades


def _policy(path: Path, data_root: Path, state_root: Path, config_root: Path):  # type: ignore[no-untyped-def]
    policy = sandbox_policy(path, data_root=data_root, hidden=(state_root, config_root.parent))
    if policy is not None:  # a long run: the per-call wall clock stops a runaway strategy
        policy = replace(policy, limits=replace(policy.limits, cpu_seconds=PAPER_CPU_SECONDS))
    return policy
