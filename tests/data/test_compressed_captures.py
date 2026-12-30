"""Raw captures may be stored zstd-compressed, losslessly (owner, 2026-12-21).

Live trade captures grew to about 360 MB a day. A capture is still "exactly
as received": its `sha256` and `bytes` are the payload's own, and reading it
decompresses and checks that checksum. `compress_captures` compresses the
captures already stored, one by one, and the normalised files and dataset
versions built from them stay byte-identical.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime

import pyarrow as pa
import pytest

from firm.core.moved import StoreMovedError, mark_moved
from firm.data.compact import compress_captures
from firm.data.dataset import build_dataset
from firm.data.normalize import normalize_trades
from firm.data.store import StoreError, iter_captures, sha256_bytes, write_capture, write_once
from firm.data.synthetic import seed_trades

AT = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
PAYLOAD = b"".join(
    b'{"received_at": "2026-12-21T11:59:00+00:00", "n": %d}\n' % i for i in range(500)
)


def _capture(root, *, compression="none", payload=PAYLOAD):
    return write_capture(
        root,
        payload,
        provider="kraken_ws",
        kind="trades",
        provider_symbol="BTC/USD",
        tf=None,
        fmt="jsonl",
        captured_at=AT,
        request={"url": "wss://example"},
        via="websockets",
        licence="test",
        compression=compression,
    )


def test_a_compressed_capture_reads_back_exactly_as_received(tmp_path) -> None:
    cap = _capture(tmp_path, compression="zstd")
    assert cap.path.name.endswith(".jsonl.zst")
    assert cap.path.stat().st_size < len(PAYLOAD) / 5
    assert cap.meta.compression == "zstd"
    assert (cap.meta.sha256, cap.meta.bytes) == (sha256_bytes(PAYLOAD), len(PAYLOAD))
    (found,) = iter_captures(tmp_path, provider="kraken_ws", kind="trades")
    assert found.path == cap.path and found.read() == PAYLOAD
    # a standard zstd frame: any zstd tool reads it
    codec = pa.Codec("zstd")
    assert codec.decompress(cap.path.read_bytes(), len(PAYLOAD), asbytes=True) == PAYLOAD


def test_a_damaged_compressed_capture_is_refused(tmp_path) -> None:
    cap = _capture(tmp_path, compression="zstd")
    good = cap.path.read_bytes()
    cap.path.write_bytes(pa.Codec("zstd").compress(PAYLOAD[:-2] + b"x\n", asbytes=True))
    (found,) = iter_captures(tmp_path)
    with pytest.raises(StoreError, match="checksum"):
        found.read()
    cap.path.write_bytes(good)


def test_compressing_the_store_keeps_every_normalised_file_and_dataset_identical(tmp_path) -> None:
    seed_trades(tmp_path, n=3_000)
    before = normalize_trades(tmp_path, provider="kraken", provider_symbol="XBTUSD")
    version = build_dataset(tmp_path, before).dataset_version
    raw = {c.meta.sha256: c.read() for c in iter_captures(tmp_path, kind="trades")}

    dry = compress_captures(tmp_path, kind="trades", dry_run=True)
    assert dry.compressed == len(raw) and all(
        c.meta.compression == "none" for c in iter_captures(tmp_path, kind="trades")
    )

    report = compress_captures(tmp_path, kind="trades")
    assert report.compressed == len(raw) and report.bytes_after < report.bytes_before
    caps = list(iter_captures(tmp_path, kind="trades"))
    assert {c.meta.compression for c in caps} == {"zstd"}
    assert {c.meta.sha256: c.read() for c in caps} == raw  # lossless
    assert not list((tmp_path / "raw").glob("**/*.jsonl"))  # the old files are gone
    assert not list((tmp_path / "raw").glob("**/*.tmp"))

    after = normalize_trades(tmp_path, provider="kraken", provider_symbol="XBTUSD")
    assert [f.sha256 for f in after] == [f.sha256 for f in before]
    assert build_dataset(tmp_path, after).dataset_version == version
    assert compress_captures(tmp_path, kind="trades").compressed == 0  # nothing left to do


def test_a_capture_that_fails_its_checksum_is_left_alone_and_reported(tmp_path) -> None:
    cap = _capture(tmp_path)
    cap.path.write_bytes(PAYLOAD.replace(b'"n": 7', b'"n": 8'))
    report = compress_captures(tmp_path, kind="trades")
    assert report.compressed == 0 and len(report.refused) == 1
    assert cap.path.is_file() and not cap.path.with_name(cap.path.name + ".zst").exists()


def test_a_damaged_sidecar_is_reported_and_the_rest_still_compressed(tmp_path, capsys) -> None:
    cap = _capture(tmp_path)
    broken = cap.path.with_name("20260101T000000Z_00000000.meta.json")
    broken.write_bytes(b"")
    report = compress_captures(tmp_path, kind="trades")
    assert report.compressed == 1
    (why,) = report.damaged
    assert not report.refused and why.startswith(f"{broken}: unreadable sidecar")
    assert broken.exists()
    from firm.control.cli import main

    # the nightly job reports it every time but doesn't end as failed
    assert main(["data", "compress-captures", "--root", str(tmp_path)]) == 0
    assert f"left alone: {broken}" in capsys.readouterr().out


def test_a_file_is_on_disk_before_it_gets_its_name(tmp_path, monkeypatch) -> None:
    """A sudden power-off must not leave an empty file under the final name."""
    path, seen = tmp_path / "a.json", []
    monkeypatch.setattr("os.fsync", lambda fd: seen.append((os.fstat(fd).st_size, path.exists())))
    write_once(path, b"payload")
    assert seen == [(7, False)] and path.read_bytes() == b"payload"


def test_a_moved_store_is_not_compressed(tmp_path) -> None:
    _capture(tmp_path)
    mark_moved(tmp_path, to="otherhost", at=AT)
    with pytest.raises(StoreMovedError):
        compress_captures(tmp_path, kind="trades")
