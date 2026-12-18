"""The firm's Certo client: one MCP server, one task at a time, local models only.

A fake `certo mcp` (tests/models/fake_certo_mcp.py) speaks the protocol with
Certo's documented shapes, so no network and no model.

- **One server**: a lock on the workspace refuses a second server while the
  first runs (another process included); it is released when the server
  stops or its process dies.
- **One task at a time** (a local Ollama serves one model at a time).
- **The egress gate** (firm rule 8): a task runs only on a local provider's
  model, named explicitly, never escalating up a ladder; a refusal is logged.
- **Every task is a MODEL_CALL** in the ledger, with its dossier, tokens and
  time, so the dossier's budget sees it.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path

import pytest

from firm.core.config import load_models_config
from firm.core.domain import LedgerEventType
from firm.core.events import CollectingSink
from firm.models.certo import CertoBusy, CertoError, CertoModel, CertoServer, model_failed
from firm.models.gateway import EgressRefused
from verify_helpers import REPO

FAKE = [sys.executable, str(Path(__file__).with_name("fake_certo_mcp.py"))]


def server(tmp_path, monkeypatch, *, model="ollama/qwen3.8:27b", sink=None, **env) -> CertoServer:
    log = tmp_path / "calls.jsonl"
    monkeypatch.setenv("FAKE_CERTO_LOG", str(log))
    for k, v in env.items():
        monkeypatch.setenv(f"FAKE_CERTO_{k.upper()}", str(v))
    return CertoServer(
        FAKE,
        tmp_path / "workspace",
        models=load_models_config(REPO / "config"),
        model=model,
        sink=sink or CollectingSink(),
        poll_seconds=0.01,
    )


def calls(tmp_path) -> list[dict]:
    path = tmp_path / "calls.jsonl"
    return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []


def test_it_starts_certo_and_checks_its_version(tmp_path, monkeypatch) -> None:
    async def go():
        async with server(tmp_path, monkeypatch) as s:
            return s.version

    assert asyncio.run(go()) == "0.2.5"

    async def old():
        async with server(tmp_path, monkeypatch, version="0.2.3"):
            pass

    with pytest.raises(CertoError, match=r"0\.2\.4"):
        asyncio.run(old())


def test_only_one_server_per_workspace(tmp_path, monkeypatch) -> None:
    async def go():
        first = server(tmp_path, monkeypatch)
        await first.start()
        with pytest.raises(CertoBusy, match="already running"):
            await server(tmp_path, monkeypatch).start()
        await first.close()
        second = server(tmp_path, monkeypatch)  # free again once the first stopped
        await second.start()
        await second.close()

    asyncio.run(go())


def test_the_lock_is_released_when_its_process_dies(tmp_path, monkeypatch) -> None:
    (tmp_path / "workspace").mkdir()
    holder = subprocess.Popen(
        [sys.executable, "-c",
         "import sys, time; from firm.models.certo import WorkspaceLock;"
         f"WorkspaceLock({str(tmp_path / 'workspace')!r}).acquire(); print('held', flush=True);"
         "time.sleep(60)"],
        stdout=subprocess.PIPE, text=True,
    )  # fmt: skip
    assert holder.stdout.readline().strip() == "held"

    async def blocked():
        await server(tmp_path, monkeypatch).start()

    with pytest.raises(CertoBusy):
        asyncio.run(blocked())
    holder.kill()
    holder.wait()

    async def free():
        s = server(tmp_path, monkeypatch)
        await s.start()
        await s.close()

    asyncio.run(free())


def test_a_task_runs_on_the_named_local_model_and_never_escalates(tmp_path, monkeypatch) -> None:
    sink = CollectingSink()

    async def go():
        async with server(tmp_path, monkeypatch, sink=sink, polls=2) as s:
            run_id = await s.run_task(
                "d-001", "write strategy.py and its tests", dossier_id="d-001"
            )
            with pytest.raises(CertoBusy, match="one task at a time"):
                await s.run_task("d-002", "another", dossier_id="d-002")
            return await s.wait(run_id)

    status = asyncio.run(go())
    assert status["state"] == "finished" and status["result"]["verdict"] == "verified"
    (task,) = [c for c in calls(tmp_path) if c["tool"] == "run_task"]
    args = task["args"]
    assert args["model"] == "ollama/qwen3.8:27b" and args["project"] == "d-001"
    assert not args.get("escalate") and not args.get("auto_model")
    assert not args.get("independent_tests")  # they double a run's cost
    (rec,) = [p for t, _r, p, _i in sink.events if t is LedgerEventType.MODEL_CALL]
    assert (rec["outcome"], rec["dossier_id"], rec["tag"], rec["local"]) == (
        "ok",
        "d-001",
        "private",
        True,
    )
    assert (rec["input_tokens"], rec["output_tokens"], rec["cost_gbp"]) == (10000, 2000, 0.0)
    assert rec["seconds"] == 42.5 and rec["run_id"] and rec["verdict"] == "verified"
    assert "write strategy.py" not in json.dumps(rec)  # only a hash of the task


def test_a_cloud_model_is_refused_before_anything_is_sent(tmp_path, monkeypatch) -> None:
    sink = CollectingSink()

    async def go():
        async with server(tmp_path, monkeypatch, model="anthropic/claude-opus-5-5", sink=sink) as s:
            await s.run_task("d-001", "write code", dossier_id="d-001")

    with pytest.raises(EgressRefused, match="local"):
        asyncio.run(go())
    assert [c for c in calls(tmp_path) if c["tool"] == "run_task"] == []
    (rec,) = [p for t, _r, p, _i in sink.events if t is LedgerEventType.MODEL_CALL]
    assert rec["outcome"] == "refused" and rec["local"] is False


def test_the_ledger_charges_the_dossier(tmp_path, monkeypatch) -> None:
    from firm.ledger.sink import LedgerSink
    from firm.ledger.spend import dossier_model_usage
    from firm.ledger.store import Ledger

    ledger = Ledger(tmp_path / "ledger.sqlite")

    async def go():
        async with server(tmp_path, monkeypatch, sink=LedgerSink(ledger)) as s:
            await s.wait(await s.run_task("d-007", "write code", dossier_id="d-007"))

    asyncio.run(go())
    assert dossier_model_usage(ledger, "d-007") == (12000, 0.0)


def test_events_stream_while_waiting(tmp_path, monkeypatch) -> None:
    seen: list[str] = []

    async def go():
        async with server(tmp_path, monkeypatch, polls=3) as s:
            run_id = await s.run_task("d-001", "task", dossier_id="d-001")
            await s.wait(run_id, on_event=lambda e: seen.append(e["text"]))

    asyncio.run(go())
    assert seen == ["step 0", "step 1", "step 2"]


def test_tool_errors_and_a_dead_server_are_errors(tmp_path, monkeypatch) -> None:
    async def unknown():
        async with server(tmp_path, monkeypatch) as s:
            await s.status("nope")

    with pytest.raises(CertoError, match="no run with id"):
        asyncio.run(unknown())

    async def crash():
        async with server(tmp_path, monkeypatch, die_on="run_status") as s:
            await s.status("r1")

    with pytest.raises(CertoError, match="stopped"):
        asyncio.run(crash())


def test_the_configured_reasoning_effort_goes_with_every_task_and_resume(
    tmp_path, monkeypatch
) -> None:
    """qwen4 on Ollama thinks unless told not to; Certo's default sends nothing.
    The research role's `reasoning_effort` (config/models.yaml) goes with every
    run_task and run_resume ("minimal": LiteLLM sends Ollama `think: false`)."""
    s = server(tmp_path, monkeypatch, polls=1)
    s.reasoning_effort = "minimal"

    async def go():
        async with s:
            await s.wait(await s.run_task("d-001", "write code", dossier_id="d-001"))
            await s.resume("d-001", dossier_id="d-001", instruction="carry on")

    asyncio.run(go())
    sent = [c for c in calls(tmp_path) if c["tool"] in ("run_task", "run_resume")]
    assert [c["args"].get("reasoning_effort") for c in sent] == ["minimal", "minimal"]


def test_without_a_configured_effort_none_is_sent(tmp_path, monkeypatch) -> None:
    async def go():
        async with server(tmp_path, monkeypatch, polls=1) as s:
            await s.wait(await s.run_task("d-001", "write code", dossier_id="d-001"))

    asyncio.run(go())
    (task,) = [c for c in calls(tmp_path) if c["tool"] == "run_task"]
    assert "reasoning_effort" not in task["args"]


def test_the_research_role_turns_thinking_off_on_both_models() -> None:
    role = load_models_config(REPO / "config").roles["research"]
    assert role.reasoning_effort == "none"  # the fast server's word for it
    assert role.fallback is not None and role.fallback.reasoning_effort == "minimal"  # Ollama's


FAST = CertoModel("openai_local", "fast-1", certo_name="fast-certo", reasoning_effort="none")
SLOW = CertoModel("ollama", "slow-1", certo_name="slow-certo", reasoning_effort="minimal")


def named(tmp_path, monkeypatch, *, sink=None, **env) -> CertoServer:
    env.setdefault("version", "0.2.7")
    for k, v in env.items():
        monkeypatch.setenv(f"FAKE_CERTO_{k.upper()}", str(v))
    monkeypatch.setenv("FAKE_CERTO_LOG", str(tmp_path / "calls.jsonl"))
    return CertoServer(
        FAKE,
        tmp_path / "workspace",
        models=load_models_config(REPO / "config"),
        model=FAST,
        fallback=SLOW,
        sink=sink or CollectingSink(),
        poll_seconds=0.01,
    )


def test_tasks_name_the_model_by_its_certo_name_then_the_fallback(tmp_path, monkeypatch) -> None:
    sink = CollectingSink()

    async def go():
        async with named(tmp_path, monkeypatch, sink=sink) as s:
            await s.wait(await s.run_task("d-001", "write code", dossier_id="d-001"))
            assert s.use_fallback() is True and s.use_fallback() is False  # once
            await s.wait(await s.run_task("d-001", "write code", dossier_id="d-001"))
            s.use_primary()
            await s.wait(await s.run_task("d-001", "write code", dossier_id="d-001"))

    asyncio.run(go())
    tasks = [c["args"] for c in calls(tmp_path) if c["tool"] == "run_task"]
    assert [(t["model"], t["reasoning_effort"]) for t in tasks] == [
        ("fast-certo", "none"),
        ("slow-certo", "minimal"),
        ("fast-certo", "none"),
    ]
    assert all(t["auto_model"] is False for t in tasks)
    recs = [p for t, _r, p, _i in sink.events if t is LedgerEventType.MODEL_CALL]
    assert [(r["provider"], r["model"]) for r in recs] == [
        ("openai_local", "fast-1"),
        ("ollama", "slow-1"),
        ("openai_local", "fast-1"),
    ]


def test_a_run_that_ends_in_error_is_a_model_failure(tmp_path, monkeypatch) -> None:
    async def go():
        async with named(tmp_path, monkeypatch, error_model="fast-certo") as s:
            return await s.wait(await s.run_task("d-001", "write code", dossier_id="d-001"))

    status = asyncio.run(go())
    assert model_failed(status)
    assert not model_failed({"state": "finished", "verdict": "verified"})
    assert not model_failed({"state": "finished", "verdict": "retry_exhausted"})  # the code's
    assert not model_failed({"state": "finished", "verdict": "budget_exhausted"})  # resumed
    assert model_failed({"state": "finished", "verdict": "stuck"})
    assert not model_failed({"state": "cancelled", "verdict": None})


def test_an_older_certo_runs_on_the_fallback_alone(tmp_path, monkeypatch) -> None:
    """Naming a model by its models-file entry needs Certo 0.2.7: an older Certo
    still works, on the fallback (named by its LiteLLM id), and the ledger says so."""
    sink = CollectingSink()
    plain = CertoModel("ollama", "slow-1", reasoning_effort="minimal")

    async def go():
        s = named(tmp_path, monkeypatch, sink=sink, version="0.2.6")
        s.fallback = plain
        async with s:
            assert s.model == "ollama/slow-1" and s.reasoning_effort == "minimal"
            assert s.use_fallback() is False  # already there
            await s.wait(await s.run_task("d-001", "write code", dossier_id="d-001"))
            s.use_primary()
            assert s.model == "ollama/slow-1"  # the fast one stays off with this Certo

    asyncio.run(go())
    notes = [r for t, r, _p, _i in sink.events if t is LedgerEventType.MODEL_CALL]
    assert any("0.2.7" in r for r in notes)


def test_an_older_certo_with_no_plain_fallback_is_refused(tmp_path, monkeypatch) -> None:
    async def go():
        async with named(tmp_path, monkeypatch, version="0.2.6"):
            pass

    with pytest.raises(CertoError, match=r"0\.2\.7"):
        asyncio.run(go())


def test_the_gate_reads_the_provider_not_the_certo_name(tmp_path, monkeypatch) -> None:
    cloud = CertoModel("cloudco", "big-1", certo_name="looks-local")

    async def go():
        async with named(tmp_path, monkeypatch) as s:
            s.fallback = cloud
            s.use_fallback()
            await s.run_task("d-001", "write code", dossier_id="d-001")

    with pytest.raises(EgressRefused):
        asyncio.run(go())
