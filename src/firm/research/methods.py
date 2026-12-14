"""The methods library (milestone 3 plan M5): published method families.

A short, public list (`methods.yaml`, next to this module) of what the
literature offers, with references, how the firm can test each method
(long-only, one series, closed bars), its usual pitfalls, and the families
that are out of scope. Researchers get the cards that match their brief in
the hypothesis prompt: methods, not answers.

Search is plain full text, deterministic: words of the query (lower case,
3+ letters, minus a few stop words) scored against each card's text, a match
in the name or family counting more. No embeddings (TODO "Ask the firm":
only if full text falls short).
"""

from __future__ import annotations

import re
from functools import cache
from pathlib import Path

import yaml
from pydantic import Field, model_validator

from firm.core.base import FirmModel
from firm.research.proposals import FAMILIES, OUT_OF_SCOPE

LIBRARY = Path(__file__).with_name("methods.yaml")
_WORD = re.compile(r"[a-z][a-z0-9]{2,}")
_STOP = frozenset(
    [
        "the",
        "and",
        "for",
        "with",
        "that",
        "this",
        "from",
        "are",
        "its",
        "not",
        "was",
        "but",
        "can",
        "all",
        "any",
        "has",
        "have",
        "into",
        "only",
        "over",
        "when",
        "then",
        "than",
        "they",
        "them",
        "their",
        "which",
        "while",
        "what",
        "will",
        "would",
        "bars",
        "bar",
        "strategy",
        "strategies",
        "trading",
        "trade",
    ]
)


class MethodCard(FirmModel):
    id: str = Field(pattern=r"^[a-z][a-z0-9_]{1,40}$")
    family: str
    name: str
    idea: str
    firm_version: str
    pitfalls: str
    references: tuple[str, ...] = Field(min_length=1)
    testable: bool
    why_not: str | None = None

    @model_validator(mode="after")
    def _consistent(self) -> MethodCard:
        if self.family not in FAMILIES:
            raise ValueError(f"{self.id}: unknown family {self.family!r}")
        if self.testable == (self.why_not is not None):
            raise ValueError(f"{self.id}: an untestable card says why_not, a testable one doesn't")
        return self

    def text(self) -> str:
        return " ".join(
            (self.name, self.family, self.idea, self.firm_version, self.pitfalls, *self.references)
        )

    def prompt(self) -> str:
        return (
            f"{self.name} [{self.family}]: {self.idea} For the firm: {self.firm_version} "
            f"Pitfalls: {self.pitfalls} References: {'; '.join(self.references)}"
        )


class OutOfScope(FirmModel):
    family: str
    why: str


class MethodsLibrary(FirmModel):
    methods: tuple[MethodCard, ...] = Field(min_length=1)
    out_of_scope: tuple[OutOfScope, ...]

    @model_validator(mode="after")
    def _unique_and_complete(self) -> MethodsLibrary:
        ids = [m.id for m in self.methods]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate method IDs")
        if {o.family for o in self.out_of_scope} != set(OUT_OF_SCOPE):
            raise ValueError(f"out_of_scope must list exactly {OUT_OF_SCOPE}")
        return self


@cache
def load_library(path: Path = LIBRARY) -> MethodsLibrary:
    return MethodsLibrary.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))


def _words(text: str) -> set[str]:
    out = set()
    for w in _WORD.findall(text.lower().replace("-", " ").replace("_", " ")):
        if w not in _STOP:
            out.add(w[:-1] if w.endswith("s") and len(w) > 4 else w)  # plural -> singular
    return out


def search(
    query: str, *, k: int = 3, testable_only: bool = True, library: MethodsLibrary | None = None
) -> list[MethodCard]:
    """The `k` cards that best match `query`, best first (ties: library order).
    Cards with no word in common are left out."""
    lib = library or load_library()
    q = _words(query)
    scored = []
    for i, card in enumerate(lib.methods):
        if testable_only and not card.testable:
            continue
        head = _words(f"{card.name} {card.family}")
        score = 3 * len(q & head) + len(q & _words(card.text()))
        if score:
            scored.append((-score, i, card))
    return [c for _s, _i, c in sorted(scored)[:k]]
