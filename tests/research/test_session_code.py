"""ResearchSession.code: one Certo task in the dossier's prepared project; the
strategy file comes back only with a passing, verified run."""

from __future__ import annotations

import asyncio

from firm.control.research import ResearchSession


class StubServer:
    def __init__(self, workspace, status, write=True):
        self.workspace, self.status, self.write, self.calls = workspace, status, write, []

    async def run_task(self, project, task, *, dossier_id, max_minutes):
        self.calls.append((project, dossier_id, max_minutes))
        if self.write:
            (self.workspace / project / "strategy.py").write_text("class S:\n    pass\n")
        return "run-1"

    async def wait(self, run_id, *, timeout):
        return self.status


def session(tmp_path, status, write=True):
    s = ResearchSession(
        config_root=tmp_path, data_root=tmp_path, state_root=tmp_path, certo_minutes=5
    )
    s._certo = StubServer(tmp_path / "ws", status, write)

    async def no_sanity(*_a):  # the stub code isn't a strategy; the sanity run has its own test
        return None

    s._sanity = no_sanity
    return s


def test_a_verified_run_returns_the_strategy(tmp_path) -> None:
    s = session(
        tmp_path, {"state": "finished", "verdict": "verified", "passed": True, "result": {}}
    )
    r = asyncio.run(s.code("d-001", "write it"))
    assert r.passed and r.code == b"class S:\n    pass\n" and r.verdict == "verified"
    assert s._certo.calls == [("d-001", "d-001", 5)]
    assert (tmp_path / "ws" / "d-001" / ".venv").is_dir()  # prepared before the task


def test_a_failed_run_is_not_passed(tmp_path) -> None:
    s = session(
        tmp_path,
        {
            "state": "finished",
            "verdict": "failed",
            "passed": False,
            "result": {"error": "pytest failed"},
        },
        write=False,
    )
    r = asyncio.run(s.code("d-002", "write it"))
    assert not r.passed and r.code is None and "pytest failed" in r.note


class Resumable(StubServer):
    """Out of time on the task, then each resume either runs out again or verifies."""

    def __init__(self, workspace, outcomes):
        super().__init__(workspace, None, write=False)
        self.outcomes, self.resumed = list(outcomes), []

    async def wait(self, run_id, *, timeout):
        verdict = self.outcomes.pop(0)
        if verdict == "verified":
            (self.workspace / "d-001" / "strategy.py").write_text("class S:\n    pass\n")
        return {
            "state": "finished",
            "verdict": verdict,
            "passed": verdict == "verified",
            "result": {"summary": verdict},
        }

    async def resume(self, project, *, dossier_id, instruction=None):
        self.resumed.append((project, instruction))
        return f"run-r{len(self.resumed)}"


def test_a_run_out_of_time_is_resumed_before_it_counts_as_failed(tmp_path) -> None:
    s = session(tmp_path, None)
    s._certo = Resumable(tmp_path / "ws", ["budget_exhausted", "budget_exhausted", "verified"])
    r = asyncio.run(s.code("d-001", "write it"))
    assert r.passed and r.code is not None
    assert len(s._certo.resumed) == 2 and "write" in s._certo.resumed[0][1]


def test_resumes_are_limited(tmp_path) -> None:
    s = session(tmp_path, None)
    s.certo_resumes = 1
    s._certo = Resumable(tmp_path / "ws", ["budget_exhausted", "budget_exhausted"])
    r = asyncio.run(s.code("d-001", "write it"))
    assert not r.passed and r.verdict == "budget_exhausted" and len(s._certo.resumed) == 1


def test_other_failures_are_not_resumed(tmp_path) -> None:
    s = session(tmp_path, None)
    s._certo = Resumable(tmp_path / "ws", ["inconclusive"])
    r = asyncio.run(s.code("d-001", "write it"))
    assert not r.passed and s._certo.resumed == []


def test_a_verified_strategy_that_never_trades_is_refused_before_any_backtest(
    tmp_path, monkeypatch
) -> None:
    import firm.control.research as research

    s = session(
        tmp_path, {"state": "finished", "verdict": "verified", "passed": True, "result": {}}
    )

    class Store:
        def get(self, _id):
            from types import SimpleNamespace

            return SimpleNamespace(timeframes=["4h"], notes=[])

    s.manager = type("M", (), {"store": Store()})()
    del s._sanity  # the real one
    seen = {}

    def fake_sanity(path, cls, params, tf, **kw):
        seen.update(cls=cls, tf=tf, sandbox=kw.get("force_sandbox", True))
        return "its target never changes"

    monkeypatch.setattr(research, "code_sanity", fake_sanity)
    r = asyncio.run(s.code("d-001", "write it"))
    assert not r.passed and r.code is None and r.verdict == "sanity_failed"
    assert "never changes" in r.note and seen == {"cls": "S", "tf": "4h", "sandbox": True}
