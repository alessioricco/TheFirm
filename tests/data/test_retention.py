"""Retention of raw live trade captures (owner, 2026-12-21).

Live trade captures (the streams' `kind=trades`, written by `firm paper run`)
are kept `live_trades_keep_days` (config/data/retention.yaml) and then
deleted by `firm data purge`, unless a dataset version cites them. REST
captures, bars and everything else are never touched. Every deletion is
listed in an append-only purge log under `<data root>/purges/`, with each
capture's checksum, so the store still says what it once held.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from firm.core.config import ConfigError, RetentionConfig, load_retention
from firm.core.moved import StoreMovedError, mark_moved
from firm.data.dataset import build_dataset
from firm.data.normalize import normalize_trades
from firm.data.reference import InstrumentRecord, write_instrument
from firm.data.retention import purge_live_trades
from firm.data.store import StoreError, iter_captures, write_capture
from firm.data.synthetic import seed_trades

NOW = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
CFG = RetentionConfig(retention="default", live_trades_keep_days=30)


def _record(root) -> None:
    write_instrument(
        root,
        InstrumentRecord(
            venue="kraken",
            instrument="BTC-USD",
            asset_class="crypto",
            base="BTC",
            quote="USD",
            provider_symbols={"kraken": "XBTUSD", "kraken_ws": "BTC/USD"},
            listed_at=datetime(2013, 1, 1, tzinfo=UTC),
            known_at=datetime(2013, 1, 1, tzinfo=UTC),
        ),
    )


def _live(root, captured_at: datetime, trade_id: int):
    t = captured_at - timedelta(seconds=5)
    message = json.dumps(
        {
            "channel": "trade",
            "type": "update",
            "data": [
                {
                    "symbol": "BTC/USD",
                    "side": "buy",
                    "price": 100.0 + trade_id,
                    "qty": 1.0,
                    "ord_type": "market",
                    "trade_id": trade_id,
                    "timestamp": t.isoformat().replace("+00:00", "Z"),
                }
            ],
        }
    )
    line = json.dumps({"received_at": t.isoformat(), "message": message})
    return write_capture(
        root,
        (line + "\n").encode(),
        provider="kraken_ws",
        kind="trades",
        provider_symbol="BTC/USD",
        tf=None,
        fmt="jsonl",
        captured_at=captured_at,
        request={"symbols": ["BTC/USD"], "n": trade_id},
        via="websockets",
        licence="test",
        compression="zstd",
    )


def test_old_live_trade_captures_go_and_recent_ones_stay(tmp_path) -> None:
    _record(tmp_path)
    old = [_live(tmp_path, NOW - timedelta(days=40 + i), i) for i in range(3)]
    recent = _live(tmp_path, NOW - timedelta(days=2), 99)

    dry = purge_live_trades(tmp_path, CFG, now=NOW, dry_run=True)
    assert sorted(c.path for c in dry.purged) == sorted(c.path for c in old)
    assert len(list(iter_captures(tmp_path, kind="trades"))) == 4  # nothing deleted

    done = purge_live_trades(tmp_path, CFG, now=NOW)
    assert len(done.purged) == 3
    (left,) = iter_captures(tmp_path, kind="trades")
    assert left.path == recent.path
    for cap in old:
        assert not cap.path.exists()
        assert not cap.path.with_name(cap.path.name.split(".")[0] + ".meta.json").exists()
    (log,) = (tmp_path / "purges").glob("purge-*.json")
    body = json.loads(log.read_text())
    assert body["rule"] == {"retention": "default", "live_trades_keep_days": 30}
    assert sorted(e["sha256"] for e in body["captures"]) == sorted(c.meta.sha256 for c in old)
    assert purge_live_trades(tmp_path, CFG, now=NOW).purged == []  # nothing more to do


def test_a_capture_a_dataset_cites_is_kept(tmp_path) -> None:
    _record(tmp_path)
    cited = _live(tmp_path, NOW - timedelta(days=60), 1)
    files = normalize_trades(tmp_path, provider="kraken_ws", provider_symbol="BTC/USD")
    build_dataset(tmp_path, files)
    uncited = _live(tmp_path, NOW - timedelta(days=50), 2)  # arrived after the dataset
    report = purge_live_trades(tmp_path, CFG, now=NOW)
    assert [c.path for c in report.purged] == [uncited.path]
    assert report.kept_cited == 1 and cited.path.exists()


def test_rest_trade_pages_and_bars_are_never_purged(tmp_path) -> None:
    seed_trades(tmp_path, n=2_000, start=datetime(2019, 1, 1, tzinfo=UTC))  # REST, years old
    before = sorted(p for p in (tmp_path / "raw").rglob("*") if p.is_file())
    assert purge_live_trades(tmp_path, CFG, now=NOW).purged == []
    assert sorted(p for p in (tmp_path / "raw").rglob("*") if p.is_file()) == before


def test_a_moved_store_is_not_purged(tmp_path) -> None:
    _record(tmp_path)
    _live(tmp_path, NOW - timedelta(days=40), 1)
    mark_moved(tmp_path, to="otherhost", at=NOW)
    with pytest.raises(StoreMovedError):
        purge_live_trades(tmp_path, CFG, now=NOW)


def test_the_rule_is_strict_configuration(tmp_path) -> None:
    from verify_helpers import REPO

    assert load_retention(REPO / "config").live_trades_keep_days >= 1
    bad = tmp_path / "data"
    bad.mkdir()
    (bad / "retention.yaml").write_text("retention: default\nlive_trades_keep_days: 30\nx: 1\n")
    with pytest.raises(ConfigError):
        load_retention(tmp_path)
    (bad / "retention.yaml").write_text("retention: default\nlive_trades_keep_days: 0\n")
    with pytest.raises(ConfigError):
        load_retention(tmp_path)


def test_a_damaged_sidecar_is_reported_and_the_rest_still_purged(tmp_path, capsys) -> None:
    """A sudden power-off left a capture with empty files; the daily purge stopped on it."""
    from firm.control.cli import main
    from verify_helpers import REPO

    _record(tmp_path)
    long_ago = datetime.now(UTC) - timedelta(days=400)
    bad = _live(tmp_path, long_ago, 1)
    old = _live(tmp_path, long_ago + timedelta(days=1), 2)
    sidecar = bad.path.with_name(bad.path.name.split(".")[0] + ".meta.json")
    sidecar.write_bytes(b"")
    bad.path.write_bytes(b"")

    config = str(REPO / "config")
    assert main(["data", "purge", "--confirm", "--root", str(tmp_path), "--config", config]) == 0
    out = capsys.readouterr().out
    assert "deleted 1 live trade capture(s)" in out
    assert f"left alone: {sidecar}: unreadable sidecar" in out
    assert not old.path.exists()
    assert sidecar.exists() and bad.path.exists()

    with pytest.raises(StoreError, match="unreadable sidecar"):  # readers of the data still stop
        list(iter_captures(tmp_path, kind="trades"))
