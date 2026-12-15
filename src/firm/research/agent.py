"""The researcher agent (M3 plan, M4): one dossier, from idea to one submission.

It acts only through `ResearchTools`, one step per manager tick, and keeps
no state of its own: everything it knows is in the dossier (hypothesis,
code, trials, notes), so a restart picks up where it stopped.

0. **Data first**: the brief's series (every instrument x timeframe) that a
   dataset holds, each with its best dataset (clean first, then the longest
   history: `find_datasets`). If none has data, it gives up before any model
   call or Certo task.
1. **Hypothesis** (model, through the egress gate, private): from the brief,
   the market, the floor brief and the published methods matching the brief
   (`firm.research.methods`), a hypothesis and why the edge should
   exist, written before any backtest, and the **one series** to test it on,
   chosen from that list (an unusable choice falls back to the first series
   with data). The choice is locked in the dossier's notes: every backtest
   and the submission use it. One series on purpose: each extra series is
   more trials and another hidden period opened.
2. **Code** (Certo, sandboxed, local model): a strategy file that follows the
   firm's contract, with its own tests; Certo's verdict is about the code.
   The task carries the contract, the hypothesis and the brief's title and
   rules only (`code_brief`): short tasks keep the local model making tool
   calls.
   The bytes go to the private store. A failed attempt is noted; after
   `code_attempts` the researcher gives up.
3. **Research backtests** (counted trials, research view only), few on
   purpose: every one raises the bar for every strategy the firm verifies.
   The first runs the strategy's own `default_params` (read from the source,
   never run; Certo is told to take them from the brief); the model proposes
   any further set, seeing the code and the results so far. `backtests` runs
   at most (default 2), within the budget.
4. **One submission**: the defaults, unless a variant's research-view Sharpe
   beats theirs by more than `margin`; then the best variant. (Without
   readable defaults: the best by Sharpe.) The verifier decides; the
   researcher never judges its own result.

Model answers are data: the researcher reads them as JSON and checks every
field; anything else is noted and retried, never run. The strategy code is
never imported here: it runs only in the verifier's sandbox.
"""

from __future__ import annotations

import ast
import json
import re
from collections.abc import Mapping
from typing import Any

from firm.research.manager import BudgetSpent, GiveUp, ResearchTools
from firm.research.methods import search
from firm.sandbox.policy import DEFAULT_IMPORTS

STRATEGY_FILE = "strategy.py"
TRIAL_NOTE = "trial "  # notes starting with this hold one backtest's JSON
CODE_FAILED_NOTE = "code attempt failed: "
HYPOTHESIS_FAILED_NOTE = "hypothesis answer unreadable: "
HYPOTHESIS_IN_TASK = 1200  # characters of the hypothesis in a Certo task
BRIEF_IN_TASK = 3000  # characters of a brief without a rules paragraph
SERIES_NOTE = "series "  # the locked series: JSON {instrument, tf, dataset_version, venue}

CONTRACT = f"""\
Write `{STRATEGY_FILE}` in this folder: one trading strategy for the firm's
backtester, plus `test_strategy.py` with pytest tests for it (synthetic bars
built in the test; no network, no files).

The contract (the backtester refuses anything else):
- Exactly one class. Class attributes: `name` (a short string) and
  `default_params` (a dict of parameter name -> int or float).
- A method `signals(self, bars, params)` returning a pandas Series with one
  value per row of `bars`: the target position, a float in [0, 1]
  (0 = flat, 1 = fully long; no shorting, no leverage). NaN means flat.
- `bars` is a pandas DataFrame, oldest first, with a plain integer index
  (0, 1, 2, ...; never rely on it) and columns open_time and close_time
  (pandas UTC timestamps: when the bar opened and closed; use them for any
  calendar or time-of-day rule), open, high, low, close, volume.
  `params` is a mapping like `default_params`.
- Causal: the value at row i may use rows 0..i only. Never shift by a
  negative amount, never use future rows, never centre a window.
- Validate `params` and raise ValueError on nonsense values.
- Import only these modules (the sandbox refuses any other, e.g. calendar,
  time or os): {", ".join(sorted(DEFAULT_IMPORTS - {"__future__"}))}.
  No network, no files, no randomness without a fixed seed.
"""


def _json_object(text: str) -> dict[str, Any] | None:
    """The first JSON object in a model's answer, or None."""
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    candidates = [fence.group(1)] if fence else []
    start = text.find("{")
    while start != -1:
        depth = 0
        for i in range(start, len(text)):
            depth += {"{": 1, "}": -1}.get(text[i], 0)
            if depth == 0:
                candidates.append(text[start : i + 1])
                break
        start = text.find("{", start + 1)
    for c in candidates:
        try:
            value = json.loads(c)
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    return None


def class_name(code: bytes) -> str:
    """The strategy class's name, read from the source (never imported)."""
    names = re.findall(rb"^class\s+([A-Za-z_][A-Za-z0-9_]*)\s*[:(]", code, re.M)
    if len(names) != 1:
        raise ValueError(f"expected exactly one class, found {len(names)}")
    return names[0].decode()


def default_params(code: bytes) -> dict[str, int | float] | None:
    """The strategy class's `default_params`, read from the source as a plain
    literal (`ast.literal_eval`: nothing is run), or None."""
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError):
        return None
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef):
            continue
        for stmt in node.body:
            target = (
                stmt.targets[0]
                if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1
                else stmt.target
                if isinstance(stmt, ast.AnnAssign) and stmt.value is not None
                else None
            )
            if isinstance(target, ast.Name) and target.id == "default_params":
                try:
                    value = ast.literal_eval(stmt.value)  # type: ignore[union-attr,arg-type]
                except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
                    return None
                return _clean_params(value)
    return None


def code_brief(brief: str) -> str:
    """What Certo needs from the brief to write the code: its title and its
    rules (with the parameter defaults). A brief without a "Rules to test:"
    paragraph is sent whole, capped. The rationale, sources and cost notes
    stay out: a long task made the local model stop making tool calls
    (2026-12-14: no file written in two attempts)."""
    paragraphs = [p.strip() for p in brief.split("\n\n") if p.strip()]
    rules = [p for p in paragraphs if p.startswith("Rules to test:")]
    if rules and paragraphs:
        return f"Brief: {paragraphs[0]}\n{rules[0]}"
    return f"Brief: {brief[:BRIEF_IN_TASK]}"


def _methods(brief: str) -> str:
    """Published methods matching the brief (the methods library, plan M5)."""
    cards = search(brief, k=3)
    if not cards:
        return ""
    return (
        "Published methods that may fit (methods, not answers; well-known effects "
        "are often weaker today):\n" + "\n".join(f"- {c.prompt()}" for c in cards) + "\n"
    )


def trials(tools: ResearchTools) -> list[dict[str, Any]]:
    """The backtests this researcher recorded in its notes, oldest first."""
    out = []
    for n in tools.dossier.notes:
        if n.text.startswith(TRIAL_NOTE):
            try:
                out.append(json.loads(n.text[len(TRIAL_NOTE) :]))
            except ValueError:
                continue
    return out


def _clean_params(value: Any) -> dict[str, int | float] | None:
    if not isinstance(value, Mapping) or not value or len(value) > 20:
        return None
    out: dict[str, int | float] = {}
    for k, v in value.items():
        if not (isinstance(k, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,40}", k)):
            return None
        if isinstance(v, bool) or not isinstance(v, int | float) or v != v:
            return None
        out[k] = v
    return out


class ModelResearcher:
    def __init__(
        self,
        *,
        backtests: int = 2,
        code_attempts: int = 3,
        hypothesis_attempts: int = 2,
        param_attempts: int = 2,
        margin: float = 0.25,
    ) -> None:
        self.backtests, self.code_attempts = backtests, code_attempts
        self.margin = margin
        self.hypothesis_attempts, self.param_attempts = hypothesis_attempts, param_attempts

    async def step(self, tools: ResearchTools) -> None:
        d = tools.dossier
        if d.hypothesis is None:
            menu = self._menu(tools)  # no data for the brief: give up before any model work
            return self._hypothesis(tools, menu)
        if not d.code:
            return await self._code(tools)
        done = trials(tools)
        budget_left = d.budget.trials - len(d.trial_ids)
        if len(done) < self.backtests and budget_left > 0:
            return self._backtest(tools, done)
        return self._submit(tools, done)

    # ------------------------------------------------------------ hypothesis
    def _hypothesis(self, tools: ResearchTools, menu: list[dict[str, Any]]) -> None:
        d = tools.dossier
        failed = sum(n.text.startswith(HYPOTHESIS_FAILED_NOTE) for n in d.notes)
        if failed >= self.hypothesis_attempts:
            raise GiveUp(f"no usable hypothesis after {failed} answers")
        data = "\n".join(
            f"- {m['instrument']} {m['tf']}: {m['bars']} bars ({m['venue']})" for m in menu
        )
        prompt = (
            "You are a quantitative researcher. Propose ONE testable trading "
            "hypothesis for a long-only, no-leverage strategy decided on closed bars.\n"
            f"Brief: {d.brief}\nMarket: {d.market}\nInstruments: {', '.join(d.instruments)}\n"
            f"Timeframes: {', '.join(d.timeframes)}\n"
            + (f"Floor brief from the owner: {tools.floor_brief}\n" if tools.floor_brief else "")
            + _methods(d.brief)
            + f"Series with data (test on exactly one; choose the one that fits the "
            f"hypothesis):\n{data}\n"
            "Answer with a JSON object only: "
            '{"hypothesis": "<one sentence>", "rationale": "<why the edge should exist>", '
            '"series": "<instrument> <timeframe>"}'
        )
        answer = _json_object(tools.think([{"role": "user", "content": prompt}])) or {}
        h, r = answer.get("hypothesis"), answer.get("rationale")
        if not (isinstance(h, str) and isinstance(r, str) and h.strip() and r.strip()):
            tools.note(f"{HYPOTHESIS_FAILED_NOTE}no hypothesis and rationale strings")
            return
        tools.write_hypothesis(h.strip()[:1000], r.strip()[:2000])
        wanted = answer.get("series")
        chosen = next(
            (
                m
                for m in menu
                if isinstance(wanted, str) and wanted.split() == [m["instrument"], m["tf"]]
            ),
            None,
        )
        self._lock(tools, chosen or menu[0], "chosen by the model" if chosen else "default")

    # ------------------------------------------------------------------ code
    async def _code(self, tools: ResearchTools) -> None:
        d = tools.dossier
        failed = sum(n.text.startswith(CODE_FAILED_NOTE) for n in d.notes)
        if failed >= self.code_attempts:
            raise GiveUp(f"no working strategy code after {failed} Certo tasks")
        where = self._where(tools)
        task = (
            f"{CONTRACT}\nThe strategy tests this hypothesis: "
            f"{(d.hypothesis or '')[:HYPOTHESIS_IN_TASK]}\n"
            f"It trades {where['instrument']} on {where['tf']} bars.\n"
            f"{code_brief(d.brief)}\n"
            "Use the brief's rules, and its parameter defaults as `default_params` "
            "(numbers only: a list of values becomes one parameter each)."
        )
        result = await tools.write_code(task)
        why = None
        if not result.passed or result.code is None:
            why = f"Certo verdict {result.verdict}: {result.note}"[:300]
        else:
            try:
                class_name(result.code)
            except ValueError as exc:
                why = str(exc)
        if why:
            tools.note(CODE_FAILED_NOTE + why)
            return
        assert result.code is not None
        tools.save_code(result.code, stem="strategy")

    # ------------------------------------------------------------- backtests
    def _menu(self, tools: ResearchTools) -> list[dict[str, Any]]:
        """Every series of the brief that a dataset holds, in the brief's order,
        each with its best dataset (`find_datasets`: clean, then longest)."""
        d = tools.dossier
        menu = []
        for instrument in d.instruments:
            for tf in d.timeframes:
                found = tools.datasets(instrument, tf)
                if found:
                    version, venue, rows = found[0]
                    menu.append(
                        {
                            "instrument": instrument,
                            "tf": tf,
                            "dataset_version": version,
                            "venue": venue,
                            "bars": rows,
                        }
                    )
        if not menu:
            series = ", ".join(f"{i} {tf}" for i in d.instruments for tf in d.timeframes)
            raise GiveUp(f"no dataset holds any series of the brief ({series})")
        return menu

    @staticmethod
    def _lock(tools: ResearchTools, m: dict[str, Any], why: str) -> dict[str, str]:
        where = {k: str(m[k]) for k in ("dataset_version", "venue", "instrument", "tf")}
        tools.note(SERIES_NOTE + json.dumps(where | {"why": why}, sort_keys=True))
        return where

    def _where(self, tools: ResearchTools) -> dict[str, str]:
        """The dossier's locked series; a dossier from before series were
        chosen locks the first series with data now, before its next step."""
        for n in reversed(tools.dossier.notes):
            if n.text.startswith(SERIES_NOTE):
                try:
                    s = json.loads(n.text[len(SERIES_NOTE) :])
                    return {k: str(s[k]) for k in ("dataset_version", "venue", "instrument", "tf")}
                except (ValueError, KeyError, TypeError):
                    break
        return self._lock(tools, self._menu(tools)[0], "default (locked late)")

    def _backtest(self, tools: ResearchTools, done: list[dict[str, Any]]) -> None:
        d = tools.dossier
        ref = d.code[-1]
        code = tools.read_code(ref.file)
        params = None
        defaults = default_params(code)
        if not done and defaults is not None:  # the strategy's own defaults first
            return self._run(tools, ref.file, code, defaults)
        for _ in range(self.param_attempts):
            prompt = (
                f"Hypothesis: {d.hypothesis}\nStrategy code:\n```python\n"
                f"{code.decode(errors='replace')[:12000]}\n```\n"
                f"Backtests so far (params and research-view metrics): "
                f"{json.dumps([{k: t[k] for k in ('params', 'metrics')} for t in done])}\n"
                "Propose the next parameter set to try: a different one, informed by "
                "the results; keep it plausible, not curve-fit. Answer with a JSON "
                'object only: {"params": {<name>: <number>, ...}}'
            )
            answer = _json_object(tools.think([{"role": "user", "content": prompt}])) or {}
            params = _clean_params(answer.get("params"))
            if params is not None and all(t["params"] != params for t in done):
                break
            params = None
        if params is None:
            if done:  # nothing new to try: submit the best so far
                return self._submit(tools, done)
            raise GiveUp("the model proposed no usable parameters")
        self._run(tools, ref.file, code, params)

    def _run(self, tools: ResearchTools, file: str, code: bytes, params: dict[str, Any]) -> None:
        """One counted research backtest; its result goes in the notes."""
        where = self._where(tools)
        try:
            r = tools.backtest(file, class_name(code), params, **where)
        except BudgetSpent:
            raise
        except Exception as exc:  # the strategy failed on real bars: a trial, noted
            tools.note(
                TRIAL_NOTE
                + json.dumps({"params": params, "metrics": None, "error": str(exc)[:300]})
            )
            return
        metrics = {
            k: float(v)
            for k, v in dict(r.get("metrics") or {}).items()
            if isinstance(v, int | float)
        }
        tools.note(
            TRIAL_NOTE
            + json.dumps({"params": params, "metrics": metrics, "trial_id": r.get("trial_id")})
        )

    # ---------------------------------------------------------------- submit
    def _submit(self, tools: ResearchTools, done: list[dict[str, Any]]) -> None:
        scored = [t for t in done if t.get("metrics") and "sharpe" in t["metrics"]]
        if not scored:
            raise GiveUp("no backtest produced metrics: nothing to submit")
        ref = tools.dossier.code[-1]
        code = tools.read_code(ref.file)
        best = max(scored, key=lambda t: t["metrics"]["sharpe"])
        defaults = default_params(code)
        base = next((t for t in scored if t["params"] == defaults), None)
        if (
            base is not None
            and best["metrics"]["sharpe"] <= base["metrics"]["sharpe"] + self.margin
        ):
            best = base  # a variant must be clearly better to replace the defaults
        tools.submit_candidate(ref.file, class_name(code), best["params"], **self._where(tools))
