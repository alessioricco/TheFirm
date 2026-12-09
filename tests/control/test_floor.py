"""`firm research floor` (M4 part 3): the unattended loop around the manager.

The manager and the dossier store are real; the researcher is a fake that
moves a dossier one step per tick. Checked: the floor runs until nothing is
left, owner pauses and closes apply at the next tick, an idle floor waits
when asked, failures back off then stop it, one floor at a time, and a real
run sees only real-data datasets.
"""

from __future__ import annotations

import asyncio

import pytest

import firm.data.dataset as dataset_mod
from firm.control.floor import FloorBusy, FloorRun, floor_lock, real_datasets
from firm.core.config import load_research_config
from firm.core.events import CollectingSink
from firm.research.dossier import DossierStore, Stage
from firm.research.manager import GiveUp, ResearchManager
from verify_helpers import REPO


class StepCounter:
    """A researcher that notes each step and gives up after `steps` of them."""

    def __init__(self, steps=3, fail=0):
        self.steps, self.fail, self.calls = steps, fail, []

    def step(self, tools):
        self.calls.append(tools.dossier.dossier_id)
        if self.fail:
            self.fail -= 1
            raise ConnectionError("model server down")
        done = sum(n.text.startswith("step ") for n in tools.dossier.notes)
        if done >= self.steps:
            raise GiveUp("done for the test")
        tools.note(f"step {done + 1}")


def make_manager(tmp_path, researchers=1):
    cfg = load_research_config(REPO / "config")
    store = DossierStore(tmp_path, sink=CollectingSink())
    return ResearchManager(
        cfg.model_copy(update={"researchers": researchers}),
        store,
        backtest=lambda *a, **k: {},
        verify=lambda *a, **k: ("v", "c", "pass"),
        model_usage=lambda _id: (0, 0.0),
    )


def start(manager, dossier_id):
    return manager.start(
        brief="trend on BTC",
        market="crypto",
        instruments=["BTC-USD"],
        timeframes=["1d"],
        dossier_id=dossier_id,
    )


class Clock:
    def __init__(self):
        self.slept = []

    async def __call__(self, seconds):
        self.slept.append(seconds)


def floor(manager, researcher, **kw):
    lines = []
    run = FloorRun(manager, researcher, lines.append, sleep=Clock(), **kw)
    return run, lines


def test_runs_every_dossier_until_none_is_left(tmp_path) -> None:
    m = make_manager(tmp_path)
    start(m, "d-a")
    start(m, "d-b")
    run, lines = floor(m, StepCounter(steps=2))
    assert asyncio.run(run.run()) == 0
    assert all(d.stage is Stage.CLOSED for d in m.store.list())
    assert run.ticks == 6  # 3 per dossier, one researcher at a time
    log = "\n".join(lines)
    assert "d-a: closed" in log and "d-b: closed" in log
    assert "note: step 2" in log
    assert lines[-1] == "no dossier left to run: the floor stops"


def test_owner_pause_and_close_apply_at_the_next_tick(tmp_path) -> None:
    m = make_manager(tmp_path, researchers=2)
    start(m, "d-a")
    start(m, "d-b")
    researcher = StepCounter(steps=10)
    run, lines = floor(m, researcher, max_ticks=1)
    asyncio.run(run.run())
    assert researcher.calls == ["d-a", "d-b"]
    m.store.pause("d-a", "owner")
    m.store.close("d-b", "owner closed it")
    run, lines = floor(m, researcher)
    assert asyncio.run(run.run()) == 0
    assert researcher.calls == ["d-a", "d-b"]  # neither stepped again
    assert "no dossier left to run" in lines[-1]


def test_an_idle_floor_waits_for_new_dossiers_when_asked(tmp_path) -> None:
    m = make_manager(tmp_path)
    researcher = StepCounter(steps=1)
    slept, lines = [], []

    async def owner_starts_one(seconds):  # while the floor sleeps, the owner starts one
        slept.append(seconds)
        if not m.store.list():
            start(m, "d-new")

    run = FloorRun(
        m,
        researcher,
        lines.append,
        wait=True,
        poll_seconds=30,
        max_ticks=2,
        sleep=owner_starts_one,
    )
    assert asyncio.run(run.run()) == 0
    assert slept == [30]
    assert researcher.calls == ["d-new", "d-new"]
    assert any(line.startswith("idle:") for line in lines)
    assert any(line.startswith("new  d-new") for line in lines)


def test_failures_back_off_then_stop_the_floor(tmp_path) -> None:
    m = make_manager(tmp_path)
    start(m, "d-a")
    run, lines = floor(m, StepCounter(fail=5), poll_seconds=10, max_errors=3)
    assert asyncio.run(run.run()) == 1
    assert run.sleep.slept == [10, 20]  # back-off grows, then it stops
    assert "the floor stops: too many failed ticks in a row" in lines[-1]
    assert m.store.get("d-a").stage is not Stage.CLOSED  # the dossier keeps its state


def test_a_failure_then_success_resets_the_count(tmp_path) -> None:
    m = make_manager(tmp_path)
    start(m, "d-a")
    run, _ = floor(m, StepCounter(steps=1, fail=2), max_errors=3)
    assert asyncio.run(run.run()) == 0


def test_one_floor_at_a_time(tmp_path) -> None:
    with floor_lock(tmp_path), pytest.raises(FloorBusy), floor_lock(tmp_path):
        pass
    with floor_lock(tmp_path):  # released when the first one ends
        pass


def test_a_real_run_sees_only_real_data(tmp_path, monkeypatch) -> None:
    found = [("ds-synth", "kraken", 9000), ("ds-real", "coinbase", 4000), ("ds-mixed", "x", 10)]
    methods = {
        "ds-synth": {"synthetic": 9000},
        "ds-real": {"api": 4000},
        "ds-mixed": {"api": 5, "legacy_import": 5},
    }
    monkeypatch.setattr(dataset_mod, "find_datasets", lambda root, i, tf: found)
    monkeypatch.setattr(dataset_mod, "capture_methods", lambda root, v: methods[v])
    assert real_datasets(tmp_path, "BTC-USD", "1d") == [("ds-real", "coinbase", 4000)]
