"""`firm data import`: a FinancialData series becomes a raw capture and a dataset.

Bars from the warehouse are real data known a margin after their close. What
the firm can't use correctly is refused, never repaired: inconsistent bars,
disabled series, and share series with a split inside their bars.
"""

from __future__ import annotations

import hashlib
from datetime import timedelta
from pathlib import Path

import pytest

from firm.core.config import load_data_quality, load_knowledge
from firm.data.dataset import capture_methods, open_dataset
from firm.data.providers import ProviderError
from firm.data.reference import latest_instruments
from firm.data.store import REAL_CAPTURE_METHODS, iter_captures
from firm.data.update import build_series, stored_series
from firm.data.warehouse import (
    SeriesNotFound,
    WarehouseError,
    import_series,
    open_warehouse,
)
from warehouse_fakes import DAY, START, FakeWarehouse, bars, events

REPO = Path(__file__).resolve().parents[2]
KEY = ("binance", "BTCUSDT", "1d")
NOW = START + 100 * DAY


def _import(root, wh, key=KEY, *, now=NOW, instrument="BTC-USDT", **kw):
    source, symbol, tf = key
    return import_series(
        root,
        wh,
        source=source,
        symbol=symbol,
        tf=tf,
        instrument=instrument,
        clock=lambda: now,
        **kw,
    )


def _build(root):
    (s,) = stored_series(root)
    return build_series(
        root, s, load_data_quality(REPO / "config"), load_knowledge(REPO / "config")
    )


def test_a_series_becomes_a_warehouse_capture_and_a_dataset(tmp_path) -> None:
    wh = FakeWarehouse()
    wh.put(KEY, bars(30), checks=[{"check": "gaps", "status": "found", "severity": "warning"}])
    done = _import(tmp_path, wh)
    assert done.new and done.rows == 30 and len(done.failed_checks) == 1
    (cap,) = iter_captures(tmp_path)
    assert cap.meta.provider == "financialdata"
    assert cap.meta.provider_symbol == "binance.BTCUSDT"
    assert cap.meta.capture_method == "warehouse"
    assert cap.meta.request["provenance"]["content_sha256"] == "0" * 64
    assert cap.meta.request["status"]["in_datasets_csv"] == "enabled"
    assert cap.meta.request["failed_checks"][0]["check"] == "gaps"

    manifest, files = _build(tmp_path)
    assert {(f.venue, f.instrument, f.margin_s) for f in files} == {("binance", "BTC-USDT", 60)}
    ds = open_dataset(tmp_path, manifest.dataset_version)
    last_close = START + 30 * DAY
    # known a minute after its close, not at it
    assert len(ds.bars("binance", "BTC-USDT", "1d", as_of=last_close)) == 29
    later = last_close + timedelta(seconds=60)
    assert len(ds.bars("binance", "BTC-USDT", "1d", as_of=later)) == 30
    methods = capture_methods(tmp_path, manifest.dataset_version)
    assert methods == {"warehouse": 30} and set(methods) <= REAL_CAPTURE_METHODS


def test_a_forming_bar_is_left_out(tmp_path) -> None:
    wh = FakeWarehouse()
    wh.put(KEY, bars(30))
    assert _import(tmp_path, wh, now=START + 29 * DAY + timedelta(hours=1)).rows == 29


def test_importing_the_same_bars_again_stores_nothing(tmp_path) -> None:
    wh = FakeWarehouse()
    wh.put(KEY, bars(30))
    _import(tmp_path, wh)
    assert not _import(tmp_path, wh, now=NOW + DAY).new
    assert len(list(iter_captures(tmp_path))) == 1


def test_the_latest_import_replaces_the_series(tmp_path) -> None:
    """An import is the whole series: a bar the warehouse dropped is gone."""
    wh = FakeWarehouse()
    wh.put(KEY, bars(30))
    _import(tmp_path, wh)
    first, _ = _build(tmp_path)
    wh.put(KEY, bars(30).drop(index=5))
    _import(tmp_path, wh, now=NOW + DAY)
    _, files = _build(tmp_path)
    assert sum(f.rows for f in files) == 29
    assert open_dataset(tmp_path, first.dataset_version)  # the old version still opens


def test_every_inconsistent_bar_is_listed_and_nothing_is_stored(tmp_path) -> None:
    frame = bars(10)
    frame.loc[2, "high"] = 1.0
    frame.loc[5, "volume"] = -1.0
    frame.loc[7, "close"] = float("nan")
    wh = FakeWarehouse()
    wh.put(KEY, frame)
    with pytest.raises(WarehouseError) as err:
        _import(tmp_path, wh)
    for day in ("2024-01-03", "2024-01-06", "2024-01-08"):
        assert day in str(err.value)
    assert not list(iter_captures(tmp_path))


def test_missing_and_disabled_series_say_why(tmp_path) -> None:
    wh = FakeWarehouse()
    with pytest.raises(SeriesNotFound, match="binance:BTCUSDT:1d"):
        _import(tmp_path, wh)
    wh.put(KEY, bars(10), listed="disabled")
    with pytest.raises(WarehouseError, match="disabled"):
        _import(tmp_path, wh)


def _shares(wh, ev) -> tuple[str, str, str]:
    key = ("yahoo", "NVDA", "1d")
    wh.put(key, bars(10, start=START + timedelta(hours=14, minutes=30)), ev=ev)
    return key


def test_shares_get_the_long_margin_and_the_yahoo_note(tmp_path) -> None:
    wh = FakeWarehouse()
    key = _shares(wh, events(("dividend", START + 4 * DAY, 0.5)))
    _import(
        tmp_path, wh, key, instrument="NVDA.XNAS", venue="xnas", asset_class="equity", quote="USD"
    )
    _, files = _build(tmp_path)
    assert {f.margin_s for f in files} == {900}
    note = files[0].note
    assert note and "as traded" in note and "1 dividend" in note


def test_a_split_inside_the_bars_refuses_the_dataset(tmp_path) -> None:
    """Prices are as traded and the firm can't adjust them yet: no dataset."""
    wh = FakeWarehouse()
    key = _shares(wh, events(("split", START + 4 * DAY, 2.0)))
    done = _import(
        tmp_path, wh, key, instrument="NVDA.XNAS", venue="xnas", asset_class="equity", quote="USD"
    )
    assert done.new  # the capture is kept
    with pytest.raises(ProviderError, match="split"):
        _build(tmp_path)


def test_a_split_before_the_first_bar_does_not_matter(tmp_path) -> None:
    wh = FakeWarehouse()
    key = _shares(wh, events(("split", START - 5 * DAY, 4.0)))
    _import(
        tmp_path, wh, key, instrument="NVDA.XNAS", venue="xnas", asset_class="equity", quote="USD"
    )
    _build(tmp_path)


def test_the_firm_never_writes_inside_the_warehouse(tmp_path) -> None:
    wh = FakeWarehouse()
    wh.put(KEY, bars(10))
    wh.root = tmp_path  # type: ignore[attr-defined]
    with pytest.raises(WarehouseError, match="inside the warehouse"):
        _import(tmp_path / "data", wh)


def test_the_real_fdata_reads_a_folder_and_leaves_it_as_it_was(tmp_path) -> None:
    pytest.importorskip("fdata", reason="UNVERIFIED: fdata not installed (docs/COMMANDS.md)")
    import pyarrow as pa
    import pyarrow.parquet as pq
    from fdata.bars import SCHEMA

    warehouse = tmp_path / "warehouse"
    frame = bars(20).assign(captured_at=START + 40 * DAY, revision=0)
    frame["revision"] = frame["revision"].astype("int32")
    path = warehouse / "series/source=binance/symbol=BTCUSDT/tf=1d/bars/year=2024/part-0.parquet"
    path.parent.mkdir(parents=True)
    pq.write_table(pa.Table.from_pandas(frame, schema=SCHEMA, preserve_index=False), path)

    def snapshot() -> dict[str, str]:
        return {
            p.relative_to(warehouse).as_posix(): (
                hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else "dir"
            )
            for p in warehouse.rglob("*")
        }

    before = snapshot()
    done = _import(tmp_path / "data", open_warehouse(warehouse))
    assert done.rows == 20 and snapshot() == before
    with pytest.raises(SeriesNotFound):
        _import(tmp_path / "data", open_warehouse(warehouse), ("binance", "ETHUSDT", "1d"))


def test_the_command_imports_and_builds(tmp_path, monkeypatch, capsys) -> None:
    from firm.control.cli import main
    from firm.data import warehouse

    wh = FakeWarehouse()
    wh.put(KEY, bars(30))
    monkeypatch.setattr(warehouse, "open_warehouse", lambda root: wh)
    args = [
        "data", "import", "binance:BTCUSDT:1d", "--instrument", "BTC-USDT",
        "--root", str(tmp_path), "--config", str(REPO / "config"),
    ]  # fmt: skip
    assert main(args) == 0
    out = capsys.readouterr().out
    assert "30 bars stored" in out and "dataset ds-" in out and "margin=60s" in out
    assert main(args) == 0
    assert "nothing stored" in capsys.readouterr().out


def _untraded(frame, *rows: int):
    frame = frame.copy()
    for i in rows:
        frame.loc[i, ["open", "high", "low", "close"]] = 100.0
        frame.loc[i, "volume"] = 0.0
    return frame


def test_crypto_bars_without_trades_become_gaps_and_are_counted(tmp_path) -> None:
    wh = FakeWarehouse()
    wh.put(KEY, _untraded(bars(30), 0, 1, 12))
    done = _import(tmp_path, wh)
    assert done.rows == 30  # the capture keeps what the warehouse sent
    manifest, files = _build(tmp_path)
    assert sum(f.rows for f in files) == 27 and sum(f.no_trade for f in files) == 3
    ds = open_dataset(tmp_path, manifest.dataset_version)
    got = set(ds.bars("binance", "BTC-USDT", "1d", as_of=NOW)["open_time"])
    assert START + 12 * DAY not in got and START + 13 * DAY in got
    # filler from before the first trade is not the listing date
    ((_, rec),) = latest_instruments(tmp_path).values()
    assert rec.listed_at == START + 2 * DAY


def test_share_bars_without_volume_are_kept(tmp_path) -> None:
    key = ("yahoo", "XYZ", "1d")
    wh = FakeWarehouse()
    wh.put(key, _untraded(bars(30), 12))
    _import(
        tmp_path, wh, key, instrument="XYZ.XNAS", venue="xnas", asset_class="equity", quote="USD"
    )
    _, files = _build(tmp_path)
    assert sum(f.rows for f in files) == 30 and all(f.no_trade == 0 for f in files)
    assert all("no_trade" not in f.model_dump() for f in files)  # older manifests: same bytes
