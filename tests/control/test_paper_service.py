"""The paper service's management of deployments (paper service plan, step 3c).

Each minute the service compares the promoted strategies (from the ledger)
with what it runs:

- a new promotion starts (its first decision is at its next bar close);
- one whose allocation would take its market past the market's share of
  paper capital is refused, with why, and the others keep theirs;
- a vetoed one is retired (sells at the next open) and stopped once flat;
- a deployment that fails is stopped and reported; the others keep trading,
  and it isn't restarted until the service is.
Every start, refusal and stop is a MARKET_STATUS event in the ledger.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from firm.control.deployments import DeploymentSpec
from firm.control.paper_service import Deployed, Supervisor
from firm.core.domain import LedgerEventType
from firm.core.events import CollectingSink


def spec(v: str, pct: float = 10.0, market: str = "crypto") -> DeploymentSpec:
    return DeploymentSpec(
        verdict_id=v,
        strategy_id=f"s-{v}",
        market=market,
        venue="binance",
        instrument="BTC-USDT",
        tf="4h",
        params={},
        code_sha256="0" * 64,
        strategy_path=Path("s.py"),
        class_name="S",
        allocation_pct=pct,
    )


class FakeWorker:
    def __init__(self) -> None:
        self.retiring = False
        self.flat = False

    def retire(self) -> None:
        self.retiring = True

    async def done(self) -> bool:
        return self.retiring and self.flat


class Builder:
    def __init__(self) -> None:
        self.started: list[str] = []
        self.fail: set[str] = set()

    async def __call__(self, s: DeploymentSpec, stop: asyncio.Event) -> Deployed:
        self.started.append(s.verdict_id)
        worker = FakeWorker()

        async def run() -> None:
            if s.verdict_id in self.fail:
                raise RuntimeError("strategy crashed in the sandbox")
            await stop.wait()

        return Deployed(spec=s, worker=worker, task=asyncio.create_task(run()), stop=stop)


def supervisor(**kw):
    sink = CollectingSink()
    builder = Builder()
    sup = Supervisor(
        build=builder,
        sink=sink,
        market_allocation_pct={"crypto": 30.0},
        log=lambda _m: None,
        **kw,
    )
    return sup, builder, sink


def kinds(sink) -> list[tuple[str, str]]:
    return [
        (p["kind"], p["verdict_id"])
        for t, _r, p, _id in sink.events
        if t is LedgerEventType.MARKET_STATUS
    ]


def test_new_promotions_start_and_a_veto_retires_then_stops() -> None:
    async def go():
        sup, builder, sink = supervisor()
        await sup.reconcile([spec("v-a"), spec("v-b")])
        assert builder.started == ["v-a", "v-b"] and set(sup.running) == {"v-a", "v-b"}
        await sup.reconcile([spec("v-a"), spec("v-b")])  # nothing new
        assert builder.started == ["v-a", "v-b"]
        await sup.reconcile([spec("v-b")])  # v-a vetoed
        a = sup.running["v-a"].worker
        assert a.retiring and "v-a" in sup.running  # still holding: sells at the next open
        a.flat = True
        await sup.reconcile([spec("v-b")])
        assert "v-a" not in sup.running
        await sup.close()
        assert ("retiring", "v-a") in kinds(sink) and ("deployment_stopped", "v-a") in kinds(sink)

    asyncio.run(go())


def test_allocations_never_exceed_the_markets_share() -> None:
    async def go():
        sup, builder, sink = supervisor()
        await sup.reconcile([spec("v-a", 20), spec("v-b", 20), spec("v-c", 10)])
        # 30% for crypto: v-a (20) and v-c (10) fit, v-b (20) would make 40
        assert builder.started == ["v-a", "v-c"]
        assert ("refused", "v-b") in kinds(sink)
        await sup.reconcile([spec("v-a", 20), spec("v-b", 20), spec("v-c", 10)])
        assert kinds(sink).count(("refused", "v-b")) == 1  # said once, not every minute
        await sup.close()

    asyncio.run(go())


def test_a_failing_deployment_is_stopped_and_the_others_keep_trading() -> None:
    async def go():
        sup, builder, sink = supervisor()
        builder.fail = {"v-a"}
        await sup.reconcile([spec("v-a"), spec("v-b")])
        await asyncio.sleep(0)  # let v-a's task fail
        await sup.reconcile([spec("v-a"), spec("v-b")])
        assert set(sup.running) == {"v-b"} and builder.started == ["v-a", "v-b"]
        failed = [p for t, _r, p, _id in sink.events if p.get("kind") == "deployment_stopped"]
        assert failed[0]["verdict_id"] == "v-a" and "crashed" in failed[0]["failure"]
        await sup.close()
        assert ("deployment_stopped", "v-b") in kinds(sink)

    asyncio.run(go())


def test_a_deployment_that_cant_be_built_is_reported_and_skipped() -> None:
    async def go():
        sup, _builder, sink = supervisor()

        async def broken(s, stop):
            raise ValueError("deployment refused: the strategy file changed")

        sup.build = broken
        await sup.reconcile([spec("v-a")])
        assert sup.running == {}
        (p,) = [p for t, _r, p, _id in sink.events if p.get("kind") == "refused"]
        assert "changed" in p["reason"]
        await sup.reconcile([spec("v-a")])  # not retried every minute
        assert len([1 for _t, _r, p, _i in sink.events if p.get("kind") == "refused"]) == 1
        await sup.close()

    asyncio.run(go())
