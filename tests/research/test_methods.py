"""The methods library (milestone 3 plan M5): published method families,
searched by full text, given to researchers as methods, not answers."""

from __future__ import annotations

import pytest
import yaml

from firm.control.cli import main
from firm.research.methods import LIBRARY, MethodsLibrary, load_library, search
from firm.research.proposals import FAMILIES, OUT_OF_SCOPE


def test_the_library_is_valid_and_lists_what_is_out_of_scope() -> None:
    lib = load_library()
    assert len(lib.methods) >= 10
    assert {c.family for c in lib.methods} <= set(FAMILIES)
    assert {o.family for o in lib.out_of_scope} == set(OUT_OF_SCOPE)
    assert all(c.references for c in lib.methods)
    # every family the floor works from has at least one card
    assert set(FAMILIES) <= {c.family for c in lib.methods}


@pytest.mark.parametrize(
    ("change", "error"),
    [
        (lambda d: d["methods"][0].update(family="market_making"), "unknown family"),
        (lambda d: d["methods"][0].update(why_not="because"), "why_not"),
        (lambda d: d["methods"].append(dict(d["methods"][0])), "duplicate"),
        (lambda d: d["out_of_scope"].pop(), "out_of_scope"),
        (lambda d: d["methods"][0].update(surprise=1), "surprise"),
    ],
)
def test_the_loader_is_strict(change, error) -> None:
    data = yaml.safe_load(LIBRARY.read_text())
    change(data)
    with pytest.raises(ValueError, match=error):
        MethodsLibrary.model_validate(data)


def test_search_finds_the_matching_methods_first() -> None:
    assert search("Donchian breakout ensemble on BTC daily")[0].id == "breakout_trend"
    assert search("volatility managed long BTC")[0].id == "volatility_managed"
    assert search("mean reversion after large drops")[0].id == "short_term_reversal"
    assert search("zzz qqq") == []
    assert search("trend", k=1) == search("trend", k=1)  # deterministic


def test_methods_not_testable_yet_are_left_out_unless_asked() -> None:
    assert all(c.testable for c in search("pairs trading spread statistical arbitrage", k=10))
    assert "pairs_trading" in [
        c.id for c in search("pairs trading spread", k=10, testable_only=False)
    ]


def test_the_command(capsys) -> None:
    assert main(["research", "methods"]) == 0
    out = capsys.readouterr().out
    assert "time_series_momentum" in out and "out of scope: market_making" in out
    assert "pairs_trading" not in out
    assert main(["research", "methods", "pairs", "--all", "--limit", "1"]) == 0
    assert "pairs_trading" in capsys.readouterr().out
