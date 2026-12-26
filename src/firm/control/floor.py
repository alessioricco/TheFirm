"""`firm research floor`: the research floor, run unattended (M3 plan, M4 part 3).

One process steps every running dossier's researcher, one tick at a time,
until no dossier is left to run (or, with `wait`, keeps polling for new
ones). It decides nothing itself: the manager schedules and enforces
budgets, the researcher acts through its tools, the verifier judges.

- **Owner direction applies at the next tick.** Pause, close, redirect and
  new dossiers are read from the dossier store before every tick, so the
  owner steers a running floor from the CLI or the dashboard; a paused or
  closed dossier is simply not stepped again.
- **One floor at a time**: a lock in the state root (Certo's own lock also
  allows one server per workspace).
- **Failures don't spin**: a tick that raises (model server down, Certo
  gone) is logged and retried after a back-off; after `max_errors` failures
  in a row the floor stops with exit code 1, so a supervisor or the owner
  sees it.
- **Everything is logged** to `<state>/logs/research-floor.log`: every
  change of stage, trial count, verdict, pause and the last note.
"""

from __future__ import annotations

import asyncio
import fcntl
import os
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

LOCK_FILE = "research-floor.lock"
LOG_FILE = "research-floor.log"


class FloorBusy(RuntimeError):
    """Another `firm research floor` holds the lock."""


@contextmanager
def floor_lock(state_root: Path) -> Iterator[None]:
    """Hold the floor's lock for the whole run; refuse if another floor holds it."""
    path = Path(state_root) / LOCK_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise FloorBusy(f"another research floor is running (lock {path})") from exc
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode())
        yield
    finally:
        os.close(fd)  # closing releases the lock


def _state(d: Any) -> tuple[Any, ...]:
    last = d.notes[-1].text if d.notes else None
    verdict = (d.verdicts[-1].verdict_id, d.verdicts[-1].outcome) if d.verdicts else None
    return (str(d.stage), len(d.trial_ids), len(d.code), d.paused, verdict, last)


def describe(d: Any) -> str:
    stage, trials, code, paused, verdict, _ = _state(d)
    parts = [f"{d.dossier_id}: {stage}", f"trials {trials}/{d.budget.trials}", f"code {code}"]
    if paused:
        parts.append("paused")
    if verdict:
        parts.append(f"verdict {verdict[0]} {verdict[1]}")
    if d.closed_reason:
        parts.append(f"closed: {d.closed_reason}")
    return "  ".join(parts)


@dataclass
class FloorRun:
    manager: Any  # firm.research.manager.ResearchManager
    researcher: Any  # firm.research.manager.Researcher
    log: Callable[[str], None]
    wait: bool = False
    poll_seconds: float = 60.0
    max_ticks: int | None = None
    max_errors: int = 3
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    ticks: int = field(default=0, init=False)

    def _snapshot(self) -> dict[str, tuple[Any, ...]]:
        return {d.dossier_id: _state(d) for d in self.manager.store.list()}

    def _report(self, before: dict[str, tuple[Any, ...]]) -> dict[str, tuple[Any, ...]]:
        now = self._snapshot()
        for d in sorted(self.manager.store.list(), key=lambda d: (d.opened_at, d.dossier_id)):
            old, new = before.get(d.dossier_id), now[d.dossier_id]
            if old == new:
                continue
            self.log(("new  " if old is None else "     ") + describe(d))
            if new[5] is not None and (old is None or old[5] != new[5]):
                self.log(f"     note: {new[5][:300]}")
        return now

    async def run(self) -> int:
        """Run until idle (or `max_ticks`); 0 when done, 1 after repeated failures."""
        m = self.manager
        self.log(
            f"research floor: {m.config.researchers} researcher(s) at once; "
            f"{len(m.running())} running, {len(m.waiting())} waiting"
            + ("; waiting for new dossiers when idle" if self.wait else "")
        )
        seen = self._snapshot()
        for d in m.running() + m.waiting():
            self.log("     " + describe(d))
        errors = 0
        idle_logged = False
        while self.max_ticks is None or self.ticks < self.max_ticks:
            if not m.running():
                if not self.wait:
                    self.log("no dossier left to run: the floor stops")
                    return 0
                if not idle_logged:
                    self.log(f"idle: no dossier to run; checking every {self.poll_seconds:g} s")
                    idle_logged = True
                await self.sleep(self.poll_seconds)
                seen = self._report(seen)
                continue
            idle_logged = False
            try:
                await m.atick(self.researcher)
                errors = 0
            except Exception as exc:  # the model server or Certo failed: back off, then stop
                errors += 1
                self.log(f"tick failed ({errors}/{self.max_errors}): {type(exc).__name__}: {exc}")
                if errors >= self.max_errors:
                    self.log("the floor stops: too many failed ticks in a row")
                    return 1
                await self.sleep(min(self.poll_seconds * errors, 600.0))
            self.ticks += 1
            seen = self._report(seen)
        self.log(f"stopped after {self.ticks} tick(s) (--max-ticks)")
        return 0


def real_datasets(root: Path, instrument: str, tf: str) -> list[tuple[str, str, int]]:
    """`find_datasets`, keeping only versions built entirely from real downloads
    (`REAL_CAPTURE_METHODS`): a real run never researches on synthetic or legacy
    data, and a verdict on them couldn't be deployed anyway."""
    from firm.data.dataset import capture_methods, find_datasets
    from firm.data.store import REAL_CAPTURE_METHODS

    out = []
    real: dict[str, bool] = {}
    for version, venue, rows in find_datasets(root, instrument, tf):
        if version not in real:
            methods = capture_methods(Path(root), version)
            real[version] = bool(methods) and set(methods) <= REAL_CAPTURE_METHODS
        if real[version]:
            out.append((version, venue, rows))
    return out
