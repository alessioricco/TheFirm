"""The researcher agent (M4): hypothesis -> code -> counted backtests -> one submission.

A fake model and a fake Certo stand in; the manager, the dossier store and
the private store are real. Checked: the order of the steps, that every
backtest is a counted trial, that model answers are data (bad JSON is noted
and retried, never run), that it gives up cleanly, and that it submits the
best parameters once.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from firm.core.config import load_research_config
from firm.core.events import CollectingSink
from firm.research.agent import (
    ModelResearcher,
    _json_object,
    class_name,
    default_params,
    trials,
)
from firm.research.dossier import DossierStore, Stage
from firm.research.manager import CodeResult, ResearchManager
from verify_helpers import EXAMPLES, REPO

CODE = (EXAMPLES / "ma_crossover.py").read_bytes()


class FakeModel:
    def __init__(self, answers):
        self.answers, self.prompts = list(answers), []

    def __call__(self, dossier_id, messages):
        self.prompts.append(messages[-1]["content"])
        return self.answers.pop(0) if self.answers else '{"params": {"fast": 10, "slow": 40}}'


class FakeCerto:
    def __init__(self, results):
        self.results, self.tasks = list(results), []

    async def __call__(self, dossier_id, task):
        self.tasks.append(task)
        return self.results.pop(0)


class Desk:
    """The verification desk: backtests score fast/slow; verify records the call."""

    def __init__(self):
        self.trials, self.submitted = 0, []

    def backtest(self, path, class_name, params, *, dossier_id, **where):
        self.trials += 1
        return {
            "trial_id": f"t-{self.trials:016x}",
            "new_trial": True,
            "metrics": {"sharpe": params["fast"] / 10.0, "bars": 100.0},
        }

    def verify(self, path, class_name, params, **where):
        self.submitted.append((class_name, dict(params), where))
        return ("v-xxxxxxxxxxxxxxxx", "c-xxxxxxxxxxxxxxxx", "pass")


def floor(
    tmp_path,
    model,
    certo,
    *,
    datasets=True,
    trials=50,
    instruments=("BTC-USD",),
    timeframes=("1d",),
):
    desk = Desk()
    cfg = load_research_config(REPO / "config")
    store = DossierStore(tmp_path, sink=CollectingSink())
    ticks = iter(range(10**6))
    manager = ResearchManager(
        cfg.model_copy(
            update={"researchers": 1, "budgets": cfg.budgets.model_copy(update={"trials": trials})}
        ),
        store,
        backtest=desk.backtest,
        verify=desk.verify,
        model_usage=lambda _id: (0, 0.0),
        monotonic=lambda: float(next(ticks)),
        think=model,
        coder=certo,
        datasets=(
            datasets
            if callable(datasets)
            else (lambda i, tf: [("ds-xxxxxxxxxxxx", "kraken", 4000)])
            if datasets
            else None
        ),
    )
    d = manager.start(
        brief="trend on BTC",
        market="crypto",
        instruments=list(instruments),
        timeframes=list(timeframes),
    )
    return manager, store, desk, d.dossier_id


def run(manager, researcher, ticks=20):
    async def go():
        for _ in range(ticks):
            if not manager.running():
                return
            await manager.atick(researcher)

    asyncio.run(go())


HYPOTHESIS = 'Sure! ```json\n{"hypothesis": "trends persist", "rationale": "momentum"}\n```'
PARAMS = [json.dumps({"params": {"fast": f, "slow": 40}}) for f in (5, 20, 12)]


def test_from_idea_to_one_submission(tmp_path) -> None:
    model = FakeModel([HYPOTHESIS, *PARAMS])
    certo = FakeCerto([CodeResult("verified", True, CODE)])
    manager, store, desk, did = floor(tmp_path, model, certo)
    run(manager, ModelResearcher(backtests=3))
    d = store.get(did)
    assert d.hypothesis == "trends persist" and d.rationale == "momentum"
    assert "trends persist" in certo.tasks[0] and "[0, 1]" in certo.tasks[0]
    assert len(d.code) == 1 and len(d.trial_ids) == 3 == desk.trials
    # defaults first (fast=10: 1.0), then fast=5 (0.5) and fast=20 (2.0): the
    # variant is clearly better (by more than the margin), so it is submitted, once
    assert desk.submitted == [
        (
            "MovingAverageCrossover",
            {"fast": 20, "slow": 40},
            {
                "market": "crypto",
                "dataset_version": "ds-xxxxxxxxxxxx",
                "venue": "kraken",
                "instrument": "BTC-USD",
                "tf": "1d",
            },
        )
    ]
    assert d.stage is Stage.PASSED
    # the defaults needed no model call; the model saw their result before proposing
    assert len(model.prompts) == 3
    assert '"sharpe": 1.0' in model.prompts[1]


def test_the_first_backtest_is_the_strategys_own_defaults(tmp_path) -> None:
    model = FakeModel([HYPOTHESIS])
    certo = FakeCerto([CodeResult("verified", True, CODE)])
    manager, _store, desk, _did = floor(tmp_path, model, certo)
    run(manager, ModelResearcher(backtests=1))
    assert desk.trials == 1 and len(model.prompts) == 1  # the hypothesis only
    assert desk.submitted[0][1] == {"fast": 10, "slow": 40}


def test_two_backtests_by_default(tmp_path) -> None:
    model = FakeModel([HYPOTHESIS, *PARAMS])
    certo = FakeCerto([CodeResult("verified", True, CODE)])
    manager, _store, desk, _did = floor(tmp_path, model, certo)
    run(manager, ModelResearcher())
    assert desk.trials == 2


def test_the_defaults_win_unless_a_variant_is_clearly_better(tmp_path) -> None:
    near = '{"params": {"fast": 12, "slow": 40}}'  # 1.2 vs the defaults' 1.0
    model = FakeModel([HYPOTHESIS, near])
    certo = FakeCerto([CodeResult("verified", True, CODE)])
    manager, _store, desk, _did = floor(tmp_path, model, certo)
    run(manager, ModelResearcher(backtests=2, margin=0.25))
    assert desk.trials == 2 and desk.submitted[0][1] == {"fast": 10, "slow": 40}


def test_without_readable_defaults_the_model_proposes_the_first_set(tmp_path) -> None:
    code = CODE.replace(b"default_params", b"starting_params")
    model = FakeModel([HYPOTHESIS, PARAMS[0]])
    certo = FakeCerto([CodeResult("verified", True, code)])
    manager, _store, desk, _did = floor(tmp_path, model, certo)
    run(manager, ModelResearcher(backtests=1))
    assert desk.trials == 1 and desk.submitted[0][1] == {"fast": 5, "slow": 40}


def test_certo_gets_the_brief_and_its_defaults(tmp_path) -> None:
    certo = FakeCerto([CodeResult("verified", True, CODE)])
    manager, _store, _desk, _did = floor(tmp_path, FakeModel([HYPOTHESIS]), certo)
    run(manager, ModelResearcher(backtests=1))
    assert "Brief: trend on BTC" in certo.tasks[0]
    assert "defaults" in certo.tasks[0]


def test_default_params_are_read_without_running_the_code() -> None:
    assert default_params(CODE) == {"fast": 10, "slow": 40}
    assert default_params(b"class A:\n    default_params = {'a': 1.5}\n") == {"a": 1.5}
    # anything that isn't a plain literal is not evaluated
    assert default_params(b"class A:\n    default_params = make()\n") is None
    assert default_params(b"class A:\n    default_params = {'a': [1, 2]}\n") is None
    assert default_params(b"not python (") is None


def test_unreadable_answers_are_noted_then_it_gives_up(tmp_path) -> None:
    model = FakeModel(["I think trends persist.", "no json here either"])
    manager, store, desk, did = floor(tmp_path, model, FakeCerto([]))
    run(manager, ModelResearcher())
    d = store.get(did)
    assert d.stage is Stage.CLOSED and "gave up" in d.closed_reason
    assert d.hypothesis is None and desk.trials == 0


def test_failed_code_is_retried_then_it_gives_up(tmp_path) -> None:
    certo = FakeCerto(
        [
            CodeResult("failed", False, None, "pytest failed"),
            CodeResult("verified", True, b"x = 1\n"),
        ]
    )
    manager, store, _desk, did = floor(tmp_path, FakeModel([HYPOTHESIS]), certo)
    run(manager, ModelResearcher(code_attempts=2))
    d = store.get(did)
    assert len(certo.tasks) == 2 and not d.code  # nothing unusable reaches the store
    assert d.stage is Stage.CLOSED and "no working strategy code" in d.closed_reason
    assert any("pytest failed" in n.text for n in d.notes)


def test_repeated_or_bad_params_end_the_search_with_a_submission(tmp_path) -> None:
    same = '{"params": {"fast": 10, "slow": 40}}'  # the defaults again
    model = FakeModel([HYPOTHESIS, same, same, '{"params": {"fast": true}}', "{}"])
    certo = FakeCerto([CodeResult("verified", True, CODE)])
    manager, _store, desk, _did = floor(tmp_path, model, certo)
    run(manager, ModelResearcher(backtests=5))
    assert desk.trials == 1 and len(desk.submitted) == 1


def test_no_dataset_means_no_backtest(tmp_path) -> None:
    certo = FakeCerto([CodeResult("verified", True, CODE)])
    model = FakeModel([HYPOTHESIS])
    manager, store, desk, did = floor(tmp_path, model, certo, datasets=False)
    run(manager, ModelResearcher())
    d = store.get(did)
    assert d.stage is Stage.CLOSED and "no dataset" in d.closed_reason and desk.trials == 0
    # checked before any work: no model call, no Certo task, no hypothesis
    assert model.prompts == [] and certo.tasks == [] and d.hypothesis is None


def test_helpers() -> None:
    assert _json_object('x {"a": {"b": 1}} y') == {"a": {"b": 1}}
    assert _json_object("[1, 2]") is None
    assert class_name(CODE) == "MovingAverageCrossover"
    with pytest.raises(ValueError):
        class_name(b"class A:\n    pass\nclass B:\n    pass\n")


def test_trials_are_read_back_from_notes(tmp_path) -> None:
    manager, _store, _desk, did = floor(tmp_path, FakeModel([]), FakeCerto([]))
    tools = manager.tools(did)
    tools.note("trial " + json.dumps({"params": {"a": 1}, "metrics": {"sharpe": 1.0}}))
    tools.note("trial not json")
    assert trials(tools) == [{"params": {"a": 1}, "metrics": {"sharpe": 1.0}}]


def test_the_trial_budget_caps_the_search(tmp_path) -> None:
    model = FakeModel([HYPOTHESIS, *PARAMS])
    certo = FakeCerto([CodeResult("verified", True, CODE)])
    manager, store, desk, did = floor(tmp_path, model, certo, trials=2)
    run(manager, ModelResearcher(backtests=6))
    assert desk.trials == 2 and len(store.get(did).trial_ids) == 2
    # defaults (1.0), then fast=5 (0.5): the defaults are submitted
    assert desk.submitted[0][1] == {"fast": 10, "slow": 40}


# ------------------------------------------------------------ which series


def _some_data(instrument, tf):
    """BTC daily and ETH daily and 4h have data; BTC 4h has none."""
    return {
        ("BTC-USD", "1d"): [("ds-btc1d000000", "coinbase", 4100), ("ds-old00000000", "kraken", 9)],
        ("ETH-USD", "1d"): [("ds-eth1d000000", "coinbase", 3000)],
        ("ETH-USD", "4h"): [("ds-eth4h000000", "binance", 15000)],
    }.get((instrument, tf), [])


def _wide_floor(tmp_path, model, certo, datasets=_some_data):
    return floor(
        tmp_path,
        model,
        certo,
        datasets=datasets,
        instruments=("BTC-USD", "ETH-USD"),
        timeframes=("1d", "4h"),
    )


def test_the_model_chooses_one_series_of_the_brief_and_everything_uses_it(tmp_path) -> None:
    hypothesis = json.dumps({"hypothesis": "h", "rationale": "r", "series": "ETH-USD 4h"})
    model = FakeModel([hypothesis, *PARAMS])
    certo = FakeCerto([CodeResult("verified", True, CODE)])
    manager, store, desk, did = _wide_floor(tmp_path, model, certo)
    run(manager, ModelResearcher(backtests=2))
    # the model saw every series with data (and only those), with its best dataset
    prompt = model.prompts[0]
    for line in ("BTC-USD 1d: 4100 bars (coinbase)", "ETH-USD 1d", "ETH-USD 4h: 15000 bars"):
        assert line in prompt
    assert "BTC-USD 4h" not in prompt
    assert "trades ETH-USD on 4h bars" in certo.tasks[0]
    ((_cls, _params, where),) = desk.submitted
    assert where == {
        "market": "crypto",
        "dataset_version": "ds-eth4h000000",
        "venue": "binance",
        "instrument": "ETH-USD",
        "tf": "4h",
    }
    notes = [n.text for n in store.get(did).notes if n.text.startswith("series ")]
    assert len(notes) == 1 and "chosen by the model" in notes[0]


@pytest.mark.parametrize("answer", ["BTC-USD 4h", "DOGE-USD 1d", 7, None])
def test_an_unusable_choice_falls_back_to_the_first_series_with_data(tmp_path, answer) -> None:
    hypothesis = json.dumps({"hypothesis": "h", "rationale": "r", "series": answer})
    model = FakeModel([hypothesis])
    certo = FakeCerto([CodeResult("verified", True, CODE)])
    manager, store, desk, did = _wide_floor(tmp_path, model, certo)
    run(manager, ModelResearcher())
    ((_cls, _params, where),) = desk.submitted
    assert (where["instrument"], where["tf"], where["dataset_version"]) == (
        "BTC-USD",
        "1d",
        "ds-btc1d000000",
    )
    notes = [n.text for n in store.get(did).notes if n.text.startswith("series ")]
    assert len(notes) == 1 and '"why": "default"' in notes[0]


def test_no_series_of_the_brief_with_data_means_no_work(tmp_path) -> None:
    model = FakeModel([HYPOTHESIS])
    certo = FakeCerto([])
    manager, store, _desk, did = _wide_floor(tmp_path, model, certo, datasets=lambda i, tf: [])
    run(manager, ModelResearcher())
    d = store.get(did)
    assert d.stage is Stage.CLOSED and "BTC-USD 1d, BTC-USD 4h" in d.closed_reason
    assert model.prompts == [] and certo.tasks == []


def test_a_dossier_from_before_series_were_chosen_locks_one_before_its_next_step(
    tmp_path,
) -> None:
    model = FakeModel([])
    certo = FakeCerto([CodeResult("verified", True, CODE)])
    manager, store, desk, did = _wide_floor(tmp_path, model, certo)
    manager.tools(did).write_hypothesis("h", "r")  # as an older researcher left it
    run(manager, ModelResearcher(backtests=1))
    notes = [n.text for n in store.get(did).notes if n.text.startswith("series ")]
    assert len(notes) == 1 and "locked late" in notes[0]
    assert desk.submitted[0][2]["instrument"] == "BTC-USD"


def test_the_hypothesis_prompt_offers_published_methods_matching_the_brief(tmp_path) -> None:
    model = FakeModel([HYPOTHESIS])
    manager, _store, _desk, _did = floor(tmp_path, model, FakeCerto([]))
    run(manager, ModelResearcher(), ticks=1)
    prompt = model.prompts[0]
    assert "Published methods that may fit" in prompt
    assert "trend" in prompt.lower() and "References:" in prompt


def test_certo_gets_only_the_rules_of_a_long_brief() -> None:
    from firm.research.agent import code_brief

    brief = (
        "Drop reversal [mean_reversion]\n\nHypothesis: h\n\nWhy the edge should exist: "
        + "essay " * 500
        + "\n\nRules to test: buy when z <= -k; k = 2.5\n\nData needed: 4h bars\n\n"
        "Sources:\n- a paper (https://example.org, read 2026-12-14)"
    )
    sent = code_brief(brief)
    assert sent == "Brief: Drop reversal [mean_reversion]\nRules to test: buy when z <= -k; k = 2.5"
    assert code_brief("x" * 5000) == "Brief: " + "x" * 3000  # no rules paragraph: capped


def test_the_certo_task_stays_short(tmp_path) -> None:
    long_hypothesis = json.dumps({"hypothesis": "h" * 5000, "rationale": "r" * 5000})
    certo = FakeCerto([CodeResult("verified", True, CODE)])
    manager, _store, _desk, _did = floor(tmp_path, FakeModel([long_hypothesis]), certo)
    run(manager, ModelResearcher(backtests=1))
    assert "r" * 100 not in certo.tasks[0]  # the rationale stays out
    assert len(certo.tasks[0]) < 4000


def test_the_contract_tells_certo_where_the_time_is() -> None:
    """A calendar strategy needs the bar times: Certo assumed a DatetimeIndex
    (2026-12-14), which the backtester doesn't give (a RangeIndex with
    open_time and close_time columns)."""
    from firm.research.agent import CONTRACT

    assert "open_time" in CONTRACT and "close_time" in CONTRACT and "UTC" in CONTRACT
    assert "integer index" in CONTRACT


def test_the_contract_lists_the_imports_the_sandbox_allows() -> None:
    """The contract said "the standard library", but the sandbox allows a short
    list: Certo's turn-of-month code imported calendar and was refused at load
    (2026-12-14). The list comes from the sandbox's own policy."""
    from firm.research.agent import CONTRACT
    from firm.sandbox.policy import DEFAULT_IMPORTS

    assert "standard library" not in CONTRACT
    for module in DEFAULT_IMPORTS - {"__future__"}:
        assert module in CONTRACT
    assert "calendar" in CONTRACT  # named as refused
