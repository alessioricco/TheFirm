"""Wiring the research floor to the verification desk and the ledger (M3, M2).

`firm.research` may not import the verifier (golden rule 12), so the
composition root gives the research manager two callables:

- `backtest`: a research backtest through `verify.research.ResearchBacktester`
  (research view only, the trial counted under the dossier's ID, agent code
  sandboxed);
- `verify`: a submission through `verify.runner.verify_strategy_file`, its
  report written to `<state>/reports/<verdict>.json` like `firm verify`, so
  the deployment gate can find it.

and `model_usage`, a dossier's tokens and cloud spend from the ledger.
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import Callable, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

from firm.core.domain import LedgerEventType
from firm.core.events import NULL_SINK, EventSink
from firm.ledger.spend import dossier_model_usage
from firm.ledger.store import Ledger
from firm.models.certo import CertoError, model_failed
from firm.research.manager import Backtest, ModelUsage, Verify
from firm.verify.research import ResearchBacktester
from firm.verify.runner import verify_strategy_file

SANITY_BARS = 3000  # synthetic bars a new strategy is run on before any counted backtest


def code_sanity(
    path: Path,
    class_name: str,
    params: Mapping[str, Any],
    tf: str,
    *,
    data_root: Path,
    hidden: tuple[Path, ...],
    force_sandbox: bool = True,
) -> str | None:
    """Why a new strategy isn't a strategy, or None (DECISIONS 2026-12-14).

    Its targets on `SANITY_BARS` synthetic bars of its timeframe (regimes up
    and down; no real data, so no trial): a target that never changes (always
    long or always flat) means the rules were not implemented: a turn-of-month
    strategy that held all the time passed Certo's own tests and cost two
    trials. A strategy that fails to load (a disallowed import) or raises here
    is refused too: a failed code attempt, never a failed floor tick. Runs in
    the sandbox."""
    from datetime import UTC
    from datetime import datetime as dt

    import pandas as pd

    from firm.core.timeframes import tf_seconds
    from firm.data.synthetic import synthetic_bars
    from firm.verify.strategy import load_strategy, private_root, sandbox_policy

    rows = synthetic_bars(SANITY_BARS, seed=20261214, start=dt(2020, 1, 1, tzinfo=UTC), tf=tf)
    step = pd.Timedelta(seconds=tf_seconds(tf))
    frame = pd.DataFrame(
        {
            "open_time": pd.to_datetime([b.open_time for b in rows], unit="s", utc=True),
            "open": [b.open for b in rows],
            "high": [b.high for b in rows],
            "low": [b.low for b in rows],
            "close": [b.close for b in rows],
            "volume": [b.volume for b in rows],
        }
    )
    frame["close_time"] = frame["open_time"] + step
    from firm.sandbox.client import SandboxError
    from firm.verify.strategy import SandboxRequired

    policy = sandbox_policy(path, data_root=data_root, hidden=hidden, force=force_sandbox)
    try:
        loaded = load_strategy(
            path, class_name, sandbox=policy, private_root=private_root(data_root)
        )
    except (SandboxError, SandboxRequired):
        raise  # the sandbox's failure or a refusal, not the code's
    except Exception as exc:  # a disallowed import, a syntax error, no such class
        return f"it failed to load: {type(exc).__name__}: {str(exc)[:200]}"
    try:
        p = dict(loaded.strategy.default_params) | dict(params)
        targets = loaded.strategy.signals(frame.copy(), p)
    except Exception as exc:  # its own failure, not the sandbox's (SandboxError propagates)
        if isinstance(exc, SandboxError):
            raise
        return f"it raised on synthetic {tf} bars: {str(exc)[:200]}"
    finally:
        loaded.close()
    values = pd.Series(targets).fillna(0.0)
    if len(values) and values.max() == values.min():
        return (
            f"its target never changes on {SANITY_BARS} synthetic {tf} bars "
            f"(always {values.iloc[0]:g}): the rules aren't implemented"
        )
    return None


RESUME_INSTRUCTION = (
    "You ran out of time. Continue now: write strategy.py and test_strategy.py with the "
    "file tools (call the tools, don't describe the calls), then run the tests."
)


def verification_desk(
    *,
    data_root: Path,
    config_root: Path,
    state: Path,
    now: Callable[[], datetime],
    jurisdiction: str = "uk",
    sink: EventSink = NULL_SINK,
    promote: Callable[[str], object] | None = None,
) -> tuple[Backtest, Verify]:
    """`promote(verdict_id)` runs after every passing verdict (the promotion
    gate, `control.promotion.run_gate`); a gate that fails is recorded as a
    held decision, never lost, and never undoes the verdict."""

    def backtest(
        path: Path,
        class_name: str,
        params: Mapping[str, Any],
        *,
        dossier_id: str,
        market: str,
        dataset_version: str,
        venue: str,
        instrument: str,
        tf: str,
    ) -> Mapping[str, Any]:
        with ResearchBacktester(
            strategy_path=path,
            class_name=class_name,
            experiment_id=dossier_id,
            data_root=data_root,
            dataset_version=dataset_version,
            venue=venue,
            instrument=instrument,
            tf=tf,
            config_root=config_root,
            jurisdiction=jurisdiction,
            market=market,
            state=state,
            now=now(),
            sink=sink,
        ) as bench:
            r = bench.run(params)
        return {"trial_id": r.trial_id, "new_trial": r.new_trial, "metrics": r.metrics}

    def verify(
        path: Path,
        class_name: str,
        params: Mapping[str, Any],
        *,
        market: str,
        dataset_version: str,
        venue: str,
        instrument: str,
        tf: str,
    ) -> tuple[str, str, str]:
        result = verify_strategy_file(
            strategy_path=path,
            class_name=class_name,
            params=params,
            data_root=data_root,
            dataset_version=dataset_version,
            venue=venue,
            instrument=instrument,
            tf=tf,
            config_root=config_root,
            jurisdiction=jurisdiction,
            market=market,
            state=state,
            now=now(),
            sink=sink,
        )
        out = state / "reports" / f"{result.verdict.verdict_id}.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(result.report)
        candidate = json.loads(result.report)["candidate"]["candidate_id"]
        if promote is not None and result.verdict.outcome.value == "pass":
            try:
                promote(result.verdict.verdict_id)
            except Exception as exc:  # recorded; the verdict stands
                sink.emit(
                    LedgerEventType.PROMOTION,
                    f"{result.verdict.strategy_id} ({result.verdict.verdict_id}) held: "
                    f"the promotion gate failed: {exc}",
                    {
                        "verdict_id": result.verdict.verdict_id,
                        "strategy_id": result.verdict.strategy_id,
                        "outcome": "held",
                        "reasons": [f"the promotion gate failed: {str(exc)[:300]}"],
                    },
                )
        return result.verdict.verdict_id, candidate, result.verdict.outcome.value

    return backtest, verify


def ledger_model_usage(ledger: Ledger) -> ModelUsage:
    return lambda dossier_id: dossier_model_usage(ledger, dossier_id)


def open_floor(config_root: Path, data_root: Path, state_root: Path):  # type: ignore[no-untyped-def]
    """The research manager and the ledger for the owner's commands (CLI, API).
    Nothing here runs a researcher yet (M4): backtest and verify refuse."""
    from firm.core.config import load_research_config
    from firm.ledger.sink import LedgerSink, ledger_path
    from firm.research.dossier import DossierStore, FloorBriefs
    from firm.research.manager import ResearchManager

    def not_yet(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("researchers run with the researcher agent (milestone 3, M4)")

    ledger = Ledger(ledger_path(state_root))
    store = DossierStore(data_root, sink=LedgerSink(ledger))
    manager = ResearchManager(
        load_research_config(config_root),
        store,
        backtest=not_yet,
        verify=not_yet,
        model_usage=ledger_model_usage(ledger),
        floor_briefs=FloorBriefs(data_root),
    )
    return manager, ledger


def owner_command(ledger: Ledger, command: str, payload: dict[str, Any], via: str) -> None:
    """Record an owner command (OWNER_COMMAND), and where it came from (cli, dashboard)."""
    from datetime import UTC
    from datetime import datetime as dt

    from firm.core.domain import LedgerEventType

    ledger.append(
        LedgerEventType.OWNER_COMMAND,
        f"owner: research {command} ({via})"[:300],
        {"command": f"research {command}", "via": via, "at": dt.now(UTC).isoformat()} | payload,
    )


def place(manager, dossier_id: str) -> str:  # type: ignore[no-untyped-def]
    running = [d.dossier_id for d in manager.running()]
    waiting = [d.dossier_id for d in manager.waiting()]
    if dossier_id in running:
        return "running"
    if dossier_id in waiting:
        return f"waiting ({waiting.index(dossier_id) + 1} in the queue)"
    return "-"


def dossier_view(manager, d) -> dict[str, Any]:  # type: ignore[no-untyped-def]
    """A dossier for the owner's eyes (CLI, dashboard): everything, with its place
    in the queue and the budget used."""
    u = manager.usage(d)
    return d.model_dump(mode="json") | {
        "place": "paused" if d.paused else place(manager, d.dossier_id),
        "usage": {
            "trials": u.trials,
            "hours": round(u.hours, 4),
            "tokens": u.tokens,
            "cloud_gbp": u.cloud_gbp,
        },
    }


def floor_view(manager) -> dict[str, Any]:  # type: ignore[no-untyped-def]
    dossiers = sorted(manager.store.list(), key=lambda d: (d.opened_at, d.dossier_id))
    brief = manager.floor_briefs.current()
    return {
        "researchers": manager.config.researchers,
        "floor_brief": brief.text if brief else None,
        "dossiers": [dossier_view(manager, d) for d in dossiers],
    }


# --------------------------------------------------------------------------- Certo
def repo_root() -> Path:
    import firm

    return Path(firm.__file__).resolve().parents[2]


def certo_server(
    *,
    config_root: Path,
    data_root: Path,
    state_root: Path,
    sink: EventSink = NULL_SINK,
    repo: Path | None = None,
    poll_seconds: float = 5.0,
):  # type: ignore[no-untyped-def]
    """The firm's one Certo server, on the research role's local model, with its
    host (`server.host`): here, `scripts/certo-mcp` inside its OS sandbox; or, when
    `FIRM_CERTO_SSH` names a host, `scripts/certo-host` there over SSH, each
    project copied back here after its task (firm.control.certo_host)."""
    import shlex

    from firm.control.certo_host import LocalCertoHost, SshCertoHost, certo_launch
    from firm.core.config import load_models_config
    from firm.models.certo import WORKSPACE, CertoModel, CertoServer, certo_settings

    repo = repo or repo_root()
    settings = certo_settings(repo)  # private/<launcher>.env, then the environment
    remote = settings.get("FIRM_CERTO_SSH")
    host: LocalCertoHost | SshCertoHost
    if remote:
        workspace = Path(settings.get("FIRM_CERTO_WORKSPACE") or Path(data_root) / WORKSPACE)
        workspace.mkdir(parents=True, exist_ok=True)
        ssh = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ServerAliveInterval=30"]
        host = SshCertoHost([*ssh, *shlex.split(remote)], workspace)
        command = host.serve_command()
    else:
        command, workspace = certo_launch(
            repo=repo, data_root=data_root, state_root=state_root, settings=settings
        )
        host = LocalCertoHost(workspace)
    models = load_models_config(config_root)
    role = models.roles["research"]
    server = CertoServer(
        command,
        workspace,
        models=models,
        model=CertoModel.from_ref(role),
        fallback=CertoModel.from_ref(role.fallback) if role.fallback else None,
        sink=sink,
        poll_seconds=poll_seconds,
    )
    server.host = host  # type: ignore[attr-defined]
    fast = _openai_local_host(settings)
    if role.fallback is not None and role.provider == "openai_local" and fast:
        # before each task: is the fast server up? If not, the task goes to the
        # fallback at once instead of waiting on a dead server (owner, 2026-12-18)
        import asyncio

        from firm.models.openai_local import answers

        async def probe() -> bool:
            return await asyncio.to_thread(answers, fast, role.model)

        server.probe = probe  # type: ignore[attr-defined]
    return server


def _host_setting(settings: Mapping[str, str], *names: str) -> str | None:
    """The first of `names` set in the environment or the launcher's settings, each
    name in turn (the environment wins for the same name), with a scheme."""
    import os

    for name in names:
        host = os.environ.get(name) or settings.get(name)
        if host:
            return host if "://" in host else f"http://{host}"
    return None


# Model server addresses (owner, 2026-12-21): LOCAL_LLM_HOST is the fast
# OpenAI-compatible server (with its /v1), LOCAL_LLM_HOST_BACK the Ollama fallback.
# The old names are still read when the new one is unset (DECISIONS).
FAST_HOST_NAMES = ("LOCAL_LLM_HOST", "OPENAI_LOCAL_HOST")
BACK_HOST_NAMES = ("LOCAL_LLM_HOST_BACK", "OLLAMA_HOST")


def _openai_local_host(settings: Mapping[str, str]) -> str | None:
    """The fast OpenAI-compatible server's address (with its /v1), as this machine
    reaches it: LOCAL_LLM_HOST in the environment or the launcher's settings."""
    return _host_setting(settings, *FAST_HOST_NAMES)


def model_gateway(config_root: Path, ledger: Ledger, *, repo: Path | None = None):  # type: ignore[no-untyped-def]
    """The egress gate for research models: Ollama on the host in
    LOCAL_LLM_HOST_BACK (or, on the Mac, the one Certo's launcher uses), and the
    fast OpenAI-compatible server where LOCAL_LLM_HOST is set (without it, its role
    goes to its fallback); every call a MODEL_CALL event."""
    from firm.core.config import load_models_config
    from firm.ledger.sink import LedgerSink
    from firm.ledger.spend import cloud_spend_gbp
    from firm.models.certo import certo_settings
    from firm.models.gateway import ModelGateway
    from firm.models.ollama import OllamaProvider
    from firm.models.openai_local import OpenAILocalProvider

    settings = certo_settings(repo or repo_root())
    host = _host_setting(settings, *BACK_HOST_NAMES, "CERTO_LLM_BASE_URL")
    if not host:
        raise ValueError("no model server: set LOCAL_LLM_HOST_BACK (docs/CERTO.md)")
    models = load_models_config(config_root)
    providers: dict[str, Any] = {"ollama": OllamaProvider(host)}
    fast = _openai_local_host(settings)
    if fast:
        effort = next(
            (r.reasoning_effort for r in models.roles.values() if r.provider == "openai_local"),
            None,
        )
        providers["openai_local"] = OpenAILocalProvider(fast, reasoning_effort=effort)
    return ModelGateway(
        models,
        providers,
        sink=LedgerSink(ledger),
        spent_this_month=lambda now: cloud_spend_gbp(ledger, now),
    )


def _fallback(certo: Any) -> bool:
    """Switch the Certo client to its fallback model, if it has one not in use."""
    use = getattr(certo, "use_fallback", None)
    return bool(use and use())


class ResearchSession:
    """The research floor, wired for real researchers (M4): the manager with
    backtests and verification, the model gateway (private work, local models),
    the firm's one Certo server (sandboxed) and the data store's datasets
    (real downloads only, unless `real_data_only` is off for a scratch demo).

        async with ResearchSession(config_root=..., data_root=..., state_root=...) as s:
            await s.manager.atick(ModelResearcher())
    """

    def __init__(
        self,
        *,
        config_root: Path,
        data_root: Path,
        state_root: Path,
        certo_minutes: int = 20,
        certo_resumes: int = 2,
        now: Callable[[], datetime] | None = None,
        real_data_only: bool = True,
        notifier: Any = None,  # firm.notify.alerts.Sender: the owner hears promotions
    ) -> None:
        from datetime import UTC
        from datetime import datetime as dt

        self.config_root, self.data_root, self.state_root = config_root, data_root, state_root
        self.certo_minutes = certo_minutes
        self.certo_resumes = certo_resumes
        self.real_data_only = real_data_only
        self.notifier = notifier
        self._outbox: Any = None
        self._outbox_stop: Any = None
        self._outbox_task: Any = None
        self.now = now or (lambda: dt.now(UTC))
        self.manager: Any = None
        self.ledger: Ledger | None = None
        self._certo: Any = None

    async def __aenter__(self) -> ResearchSession:
        from firm.control.floor import real_datasets
        from firm.core.config import load_research_config
        from firm.core.domain import DataTag
        from firm.data.dataset import find_datasets
        from firm.ledger.sink import LedgerSink, ledger_path
        from firm.research.dossier import DossierStore, FloorBriefs
        from firm.research.manager import ResearchManager

        self.ledger = ledger = Ledger(ledger_path(self.state_root))
        sink = LedgerSink(ledger)
        gateway = model_gateway(self.config_root, ledger)
        self._certo = certo_server(
            config_root=self.config_root,
            data_root=self.data_root,
            state_root=self.state_root,
            sink=sink,
        )
        await self._certo.start()
        research_cfg = load_research_config(self.config_root)
        gate_sink: Any = sink
        if self.notifier is not None:  # promotions reach the owner (they can veto)
            import asyncio

            from firm.core.config import load_notify
            from firm.notify.alerts import AlertingSink, Outbox

            notify_cfg = load_notify(self.config_root)
            self._outbox = Outbox(self.notifier, sink, notify_cfg)
            self._outbox_stop = asyncio.Event()
            self._outbox_task = asyncio.create_task(self._outbox.run(self._outbox_stop))
            gate_sink = AlertingSink(sink, self._outbox, notify_cfg)

        def promote(verdict_id: str) -> object:
            from firm.control.promotion import run_gate

            return run_gate(
                verdict_id,
                state=self.state_root,
                data_root=self.data_root,
                ledger=ledger,
                sink=gate_sink,
                gate=research_cfg.promotion,
            )

        backtest, verify = verification_desk(
            data_root=self.data_root,
            config_root=self.config_root,
            state=self.state_root,
            now=self.now,
            sink=sink,
            promote=promote,
        )

        def think(dossier_id: str, messages: list[dict[str, str]]) -> str:
            reply = gateway.chat(
                role="research", messages=messages, tag=DataTag.PRIVATE, dossier_id=dossier_id
            )
            return str(reply.text)

        self.manager = ResearchManager(
            research_cfg,
            DossierStore(self.data_root, sink=sink),
            backtest=backtest,
            verify=verify,
            model_usage=ledger_model_usage(ledger),
            floor_briefs=FloorBriefs(self.data_root),
            think=think,
            coder=self.code,
            datasets=lambda instrument, tf: (
                real_datasets if self.real_data_only else find_datasets
            )(self.data_root, instrument, tf),
        )
        return self

    async def __aexit__(self, *exc: object) -> None:
        if self._certo is not None:
            await self._certo.close()
        if self._outbox is not None:
            self._outbox_stop.set()
            await self._outbox_task
            await self._outbox.drain()  # the owner hears what was decided

    async def code(self, dossier_id: str, task: str):  # type: ignore[no-untyped-def]
        """One Certo task in the dossier's project; the strategy file's bytes back."""
        from firm.control.certo_host import LocalCertoHost
        from firm.research.agent import STRATEGY_FILE
        from firm.research.manager import CodeResult

        certo = self._certo
        host = getattr(certo, "host", None) or LocalCertoHost(certo.workspace)
        folder = await host.prepare(dossier_id)
        switched = ""  # why this task ran on the fallback model, if it did
        probe = getattr(certo, "probe", None)
        if probe is not None and not await probe() and certo.use_fallback():
            switched = "the fast model's server didn't answer"
        try:
            try:
                status = await self._attempt(dossier_id, task)
            except CertoError as exc:  # e.g. Certo doesn't know the model's name
                if switched or not _fallback(certo):
                    raise
                switched = f"Certo refused the fast model: {exc}"
                status = await self._attempt(dossier_id, task)
            if not switched and model_failed(status) and _fallback(certo):
                why = (status.get("result") or {}).get("error") or status.get("verdict")
                switched = f"the fast model failed: {why or status.get('state')}"
                status = await self._attempt(dossier_id, task)
        finally:
            if hasattr(certo, "use_primary"):
                certo.use_primary()  # the next task tries the fast model again
        await host.collect(dossier_id)  # Certo elsewhere: its files back here
        result = status.get("result") or {}
        file = folder / STRATEGY_FILE
        code = file.read_bytes() if file.is_file() else None
        note = str(result.get("error") or result.get("summary") or status.get("state"))
        if switched:
            note = f"on the fallback model ({switched[:150]}): {note}"
        note = note[:300]
        passed = bool(status.get("passed")) and status.get("verdict") == "verified"
        if passed and code is not None:
            why = await self._sanity(dossier_id, file, code)
            if why is not None:  # verified by its own tests, but not a strategy
                return CodeResult("sanity_failed", False, None, why)
        return CodeResult(status.get("verdict"), passed, code, note)

    async def _attempt(self, dossier_id: str, task: str) -> dict[str, Any]:
        """The task on the current model; resumed while it runs out of time."""
        run = await self._certo.run_task(
            dossier_id, task, dossier_id=dossier_id, max_minutes=self.certo_minutes
        )
        status = await self._certo.wait(run, timeout=self.certo_minutes * 60 + 120)
        resumes = 0
        while status.get("verdict") == "budget_exhausted" and resumes < self.certo_resumes:
            # out of time: continue the same run (it keeps its context) before the
            # researcher counts the attempt as failed
            resumes += 1
            run = await self._certo.resume(
                dossier_id, dossier_id=dossier_id, instruction=RESUME_INSTRUCTION
            )
            if run is None:
                break
            status = await self._certo.wait(run, timeout=self.certo_minutes * 60 + 120)
        return status

    async def _sanity(self, dossier_id: str, file: Path, code: bytes) -> str | None:
        """`code_sanity` on the dossier's locked timeframe, off the event loop."""
        import asyncio

        from firm.research.agent import SERIES_NOTE, class_name, default_params

        dossier = self.manager.store.get(dossier_id)
        tf = dossier.timeframes[0]
        for n in reversed(dossier.notes):
            if n.text.startswith(SERIES_NOTE):
                with contextlib.suppress(ValueError, KeyError, TypeError):
                    tf = json.loads(n.text[len(SERIES_NOTE) :])["tf"]
                break
        try:
            cls = class_name(code)
        except ValueError as exc:
            return str(exc)
        return await asyncio.to_thread(
            code_sanity,
            file,
            cls,
            default_params(code) or {},
            tf,
            data_root=self.data_root,
            hidden=(self.state_root, self.config_root.parent),
        )


# ------------------------------------------------------------ brief proposals
def approve_proposal(
    manager, ledger: Ledger, store, proposal_id: str, *, dossier_id: str | None, via: str
):  # type: ignore[no-untyped-def]
    """The owner approves a senior-quant proposal: a dossier opens with it as its
    brief (CLI and dashboard). Refuses anything not in `proposed`."""
    from firm.research.proposals import ProposalError

    p = store.get(proposal_id)
    if p.status != "proposed":
        raise ProposalError(f"{proposal_id} is already {p.status}")
    d = manager.start(
        brief=p.proposal.as_brief(),
        market=p.proposal.market,
        instruments=p.proposal.instruments,
        timeframes=p.proposal.timeframes,
        dossier_id=dossier_id,
    )
    store.approve(proposal_id, d.dossier_id)
    owner_command(
        ledger, "proposals approve", {"proposal_id": proposal_id, "dossier_id": d.dossier_id}, via
    )
    return store.get(proposal_id), d


def reject_proposal(ledger: Ledger, store, proposal_id: str, reason: str, *, via: str) -> None:  # type: ignore[no-untyped-def]
    store.reject(proposal_id, reason)
    owner_command(ledger, "proposals reject", {"proposal_id": proposal_id, "reason": reason}, via)


def proposal_view(p) -> dict[str, Any]:  # type: ignore[no-untyped-def]
    """A proposal for the owner's eyes: everything, plus the brief it becomes."""
    return p.model_dump(mode="json") | {"brief": p.proposal.as_brief()}
