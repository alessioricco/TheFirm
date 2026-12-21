"""The hidden-period boundary per asset (owner, 2026-12-21).

Once the verifier opens a hidden period on an asset, those bars are no
longer unseen for that asset: a dataset from another venue or in another
quote currency (BTC-USD on Coinbase, BTC-USDT on Binance) carries the same
price path. So every first opening records a boundary for the asset, and a
new verification or research view hides from whichever comes first, its own
split or the earliest boundary. A scope already opened keeps the split it
was opened with, so its replays reproduce the sealed result.

Synthetic data has its own boundaries (`synthetic:<asset>`): a test series'
dates mean nothing for real prices, and the reverse.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal

import pandas as pd

_PAIR = re.compile(r"^([A-Z0-9]{2,10})-[A-Z0-9]{2,10}$")
SYNTHETIC = "synthetic:"

Rule = Literal["fraction", "asset_boundary", "opened_scope"]


def asset_of(instrument: str) -> str:
    """The asset an instrument's prices follow: the base of a crypto pair
    (BTC-USD, BTC-USDT -> BTC), else the instrument itself (a share)."""
    m = _PAIR.match(instrument)
    return m.group(1) if m else instrument


def boundary_keys(
    instruments: Iterable[str], capture_methods: Mapping[str, int]
) -> tuple[str, ...]:
    """Boundary keys for a dataset's instruments. Only an all-synthetic dataset
    gets synthetic keys: mixed or unknown provenance counts as real, which can
    only hide more."""
    synthetic = bool(capture_methods) and set(capture_methods) == {"synthetic"}
    prefix = SYNTHETIC if synthetic else ""
    return tuple(sorted({prefix + asset_of(i) for i in instruments}))


@dataclass(frozen=True)
class Split:
    index: int  # first hidden bar
    rule: Rule
    moved: bool  # the split is earlier than the fraction split

    def report(self, keys: Sequence[str]) -> dict[str, object]:
        """What the report records: stable between a first run and its replays
        (the boundaries' current values are not, so they stay in the vault)."""
        return {"keys": list(keys), "moved_split": self.moved}


def _first_at(bars: pd.DataFrame, at: datetime) -> int:
    hit = bars["open_time"] >= pd.Timestamp(at)
    return int(hit.to_numpy().argmax()) if bool(hit.any()) else len(bars)


def hidden_split(
    bars: pd.DataFrame,
    fraction_index: int,
    *,
    keys: Sequence[str],
    boundaries: Mapping[str, datetime],
    opened: bool,
    opened_from: datetime | None = None,
) -> Split:
    """The first hidden bar of `bars`. A scope already opened keeps the split it
    was opened with: `opened_from` (its first hidden bar) when the opening
    recorded it, else the fraction split (every opening before boundaries).
    Otherwise the fraction split, moved earlier to the earliest boundary of `keys`."""
    if opened:
        index = fraction_index
        if opened_from is not None:
            index = min(_first_at(bars, opened_from), fraction_index)
        return Split(index, "opened_scope", index < fraction_index)
    known = [boundaries[k] for k in keys if k in boundaries]
    if known:
        index = _first_at(bars, min(known))
        if index < fraction_index:
            return Split(index, "asset_boundary", True)
    return Split(fraction_index, "fraction", False)


@dataclass(frozen=True)
class Seed:
    key: str
    hidden_from: datetime
    strategy_id: str
    scope: str
    source: str  # the report or vault event it came from


def seed_candidates(state: Path, data_root: Path) -> tuple[list[Seed], list[str]]:
    """Boundaries implied by hidden periods opened before boundaries were
    recorded: every report whose hidden period was opened, and every scoped
    first opening in the vault. Returns (seeds, unresolved): a source whose
    dataset is gone can't be told real from synthetic and is listed, not guessed."""
    from firm.data.dataset import capture_methods
    from firm.verify.state import OosVault, oos_scope

    methods: dict[str, dict[str, int] | None] = {}

    def keys_for(version: str, instruments: Sequence[str]) -> tuple[str, ...] | None:
        if version not in methods:
            try:
                methods[version] = capture_methods(data_root, version)
            except (FileNotFoundError, LookupError, ValueError, OSError):
                methods[version] = None
        found = methods[version]
        return None if found is None else boundary_keys(instruments, found)

    seeds: list[Seed] = []
    unresolved: list[str] = []
    for path in sorted((state / "reports").glob("v-*.json")):
        body = json.loads(path.read_text())
        oos = next((c for c in body.get("checks", []) if c["name"] == "hidden_out_of_sample"), None)
        data = body.get("data", {})
        if not oos or oos["status"] == "not_run" or not oos.get("metrics"):
            continue  # the hidden period was never opened for this report
        if not data.get("hidden_from"):
            continue
        strategy = body["candidate"]["strategy_id"]
        instruments = data.get("instruments", [])
        keys = keys_for(data["dataset_version"], instruments)
        if keys is None:
            unresolved.append(f"{path.stem} (dataset {data['dataset_version']} not in the store)")
            continue
        scope = oos_scope(strategy, instruments, data.get("timeframe", "?"))
        at = datetime.fromisoformat(data["hidden_from"])
        seeds += [Seed(k, at, strategy, scope, f"report {path.stem}") for k in keys]
    for e in OosVault(state).events():
        if e["event"] != "first_opening" or "scope" not in e or "hidden_from" not in e:
            continue  # older openings don't say where their hidden period began: reports do
        _strategy, instruments, _tf = e["scope"].split("|")
        keys = keys_for(e["dataset_version"], instruments.split("+"))
        if keys is None:
            unresolved.append(
                f"opening {e['scope']} (dataset {e['dataset_version']} not in the store)"
            )
            continue
        at = datetime.fromisoformat(e["hidden_from"])
        seeds += [Seed(k, at, e["strategy_id"], e["scope"], "vault first_opening") for k in keys]
    return seeds, unresolved


def earliest(seeds: Iterable[Seed]) -> dict[str, Seed]:
    out: dict[str, Seed] = {}
    for s in seeds:
        if s.key not in out or s.hidden_from < out[s.key].hidden_from:
            out[s.key] = s
    return out
