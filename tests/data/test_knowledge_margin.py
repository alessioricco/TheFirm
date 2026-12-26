"""The knowledge margin (owner, 2026-12-21): a bar is known at close + margin.

Normaliser version 4 stores `known_at_ns` on every bar, from the margin in
`config/data/knowledge.yaml` for the bar's provider and asset class; every
`as_of` read filters on it. A margin-0 dataset means what it always meant
(known at the close), older files without the column read as margin 0, and a
dataset whose bar files disagree on the margin is refused, not guessed.
"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from firm.core.config import KnowledgeConfig, load_knowledge
from firm.data.dataset import build_dataset, open_dataset
from firm.data.normalize import NORMALIZER_VERSION, NormalizedFile, normalize_bars
from firm.data.resample import derive_bars
from firm.data.store import StoreError, sha256_bytes
from firm.data.synthetic import seed_store

REPO = Path(__file__).resolve().parents[2]


def knowledge(margins: dict[str, dict[str, int]] | None = None) -> KnowledgeConfig:
    return KnowledgeConfig(
        knowledge="default",
        rule_version=1,
        default_margin_seconds=0,
        margins=margins or {},
        fills={"vol_lookback_bars": 20},
    )


def _kraken(root: Path, *, margin: int, tf: str = "1d", n: int = 120) -> list[NormalizedFile]:
    seed_store(root, n=n, tf=tf)
    k = knowledge({"kraken": {"crypto": margin}} if margin else None)
    return normalize_bars(root, provider="kraken", provider_symbol="XBTUSD", tf=tf, knowledge=k)


def _known(root: Path, files: list[NormalizedFile]) -> list[tuple[int, int]]:
    paths = [str(root / f.path) for f in files]
    return duckdb.sql(f"SELECT close_time_ns, known_at_ns FROM read_parquet({paths})").fetchall()


def test_the_repo_config_keeps_the_firms_own_downloads_at_zero() -> None:
    k = load_knowledge(REPO / "config")
    for provider in ("kraken", "coinbase", "binance", "yahoo"):
        assert k.margin_seconds(provider, "crypto") == 0
        assert k.margin_seconds(provider, "equity") == 0
    assert k.margin_seconds("financialdata", "crypto") == 60
    assert k.margin_seconds("financialdata", "equity") == 900
    assert k.rule_id == "default-v1"


def test_normaliser_version_4_records_the_rule_and_the_margin(tmp_path: Path) -> None:
    assert NORMALIZER_VERSION == "5"
    files = _kraken(tmp_path, margin=60)
    assert {(f.knowledge_rule, f.margin_s) for f in files} == {("default-v1", 60)}
    rows = _known(tmp_path, files)
    assert rows and all(known == close + 60 * 10**9 for close, known in rows)


def test_as_of_filters_on_the_known_time(tmp_path: Path) -> None:
    ds = open_dataset(
        tmp_path, build_dataset(tmp_path, _kraken(tmp_path, margin=60)).dataset_version
    )
    full = ds.bars("kraken", "BTC-USD", "1d", as_of=ds_far())
    close = full["close_time"].iloc[50].to_pydatetime()
    # at the close the bar is not known yet; a minute later it is
    at_close = ds.bars("kraken", "BTC-USD", "1d", as_of=close)
    assert at_close["close_time"].iloc[-1] == full["close_time"].iloc[49]
    later = ds.bars("kraken", "BTC-USD", "1d", as_of=close + timedelta(seconds=60))
    assert later["close_time"].iloc[-1] == full["close_time"].iloc[50]
    assert ds.margin_seconds() == 60


def test_a_margin_0_dataset_is_known_at_the_close(tmp_path: Path) -> None:
    files = _kraken(tmp_path, margin=0)
    assert {(f.knowledge_rule, f.margin_s) for f in files} == {("default-v1", 0)}
    ds = open_dataset(tmp_path, build_dataset(tmp_path, files).dataset_version)
    full = ds.bars("kraken", "BTC-USD", "1d", as_of=ds_far())
    close = full["close_time"].iloc[50].to_pydatetime()
    assert ds.bars("kraken", "BTC-USD", "1d", as_of=close)["close_time"].iloc[-1] == close
    assert ds.margin_seconds() == 0


def test_without_a_knowledge_config_nothing_changes(tmp_path: Path) -> None:
    seed_store(tmp_path, n=50)
    files = normalize_bars(tmp_path, provider="kraken", provider_symbol="XBTUSD", tf="1d")
    assert {(f.knowledge_rule, f.margin_s) for f in files} == {(None, 0)}


def test_files_from_before_the_column_read_as_margin_0(tmp_path: Path) -> None:
    """A normaliser-3 file has no known_at_ns: its bars are known at their close."""
    files = _kraken(tmp_path, margin=0)
    old: list[NormalizedFile] = []
    for f in files:
        table = pq.read_table(tmp_path / f.path).drop_columns(["known_at_ns"])
        path = tmp_path / f.path.replace("part-", "old-")
        pq.write_table(table, path)
        data = path.read_bytes()
        old.append(
            f.model_copy(
                update={
                    "path": path.relative_to(tmp_path).as_posix(),
                    "sha256": sha256_bytes(data),
                    "knowledge_rule": None,
                }
            )
        )
    assert "known_at_ns" not in pq.read_schema(tmp_path / old[0].path).names
    ds = open_dataset(tmp_path, build_dataset(tmp_path, old).dataset_version)
    full = ds.bars("kraken", "BTC-USD", "1d", as_of=ds_far())
    close = full["close_time"].iloc[30].to_pydatetime()
    assert ds.bars("kraken", "BTC-USD", "1d", as_of=close)["close_time"].iloc[-1] == close


def test_a_dataset_that_mixes_margins_is_refused(tmp_path: Path) -> None:
    margin = _kraken(tmp_path, margin=60)
    seed_store(tmp_path, venue="coinbase", provider_symbol="BTC-USD", n=120)
    zero = normalize_bars(
        tmp_path, provider="coinbase", provider_symbol="BTC-USD", tf="1d", knowledge=knowledge()
    )
    ds = open_dataset(tmp_path, build_dataset(tmp_path, [*margin, *zero]).dataset_version)
    with pytest.raises(StoreError, match="mixes knowledge margins"):
        ds.margin_seconds()


def test_derived_bars_keep_the_margin_of_their_source(tmp_path: Path) -> None:
    files = _kraken(tmp_path, margin=60, tf="1h", n=24 * 10)
    derived = derive_bars(tmp_path, files, to_tf="1d")
    assert {(f.knowledge_rule, f.margin_s) for f in derived} == {("default-v1", 60)}
    rows = _known(tmp_path, derived)
    assert rows and all(known == close + 60 * 10**9 for close, known in rows)


def test_the_parquet_schema_has_the_column() -> None:
    from firm.data.normalize import BAR_SCHEMA

    assert BAR_SCHEMA.field("known_at_ns").type == pa.int64()


def ds_far():
    from datetime import UTC, datetime

    return datetime(2100, 1, 1, tzinfo=UTC)
