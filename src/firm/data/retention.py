"""Retention of raw live trade captures (owner, 2026-12-21).

The raw zone is written once and kept; the one exception is the live streams'
trade captures (`kind=trades` from a stream provider), which grow by hundreds
of MB a day and are read back by nothing today. `purge_live_trades` deletes
those older than `live_trades_keep_days` (config/data/retention.yaml), except
any whose trades are in a dataset version (a dataset must stay rebuildable
from raw). Before anything is deleted, an append-only purge log is written
under `<data root>/purges/`, listing each capture with its checksum, so the
store still says what it once held.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

import pyarrow.parquet as pq

from firm.core.config import RetentionConfig
from firm.core.moved import refuse_if_moved
from firm.data import streams
from firm.data.store import Capture, canonical_json, iter_captures, stamp, write_once


@dataclass
class PurgeReport:
    purged: list[Capture] = field(default_factory=list)
    kept_cited: int = 0
    bytes_freed: int = 0  # on disk (compressed where it was)
    log: Path | None = None
    damaged: list[str] = field(default_factory=list)  # "<path>: why"; left in place


def cited_captures(root: Path) -> set[str]:
    """Capture checksums (first 8 hex) behind every trade file of every dataset version."""
    import json

    cited: set[str] = set()
    for manifest in sorted((root / "datasets").glob("ds-*.json")):
        for f in json.loads(manifest.read_text())["files"]:
            if f["kind"] == "trades":
                column = pq.read_table(root / f["path"], columns=["capture_sha8"])["capture_sha8"]
                cited.update(column.to_pylist())
    return cited


def purge_live_trades(
    root: Path, rule: RetentionConfig, *, now: datetime, dry_run: bool = False
) -> PurgeReport:
    """Delete live trade captures older than the rule allows (see the module docstring)."""
    refuse_if_moved(root / "raw")
    cutoff = now - timedelta(days=rule.live_trades_keep_days)
    live = set(streams.available())
    cited = cited_captures(root)
    report = PurgeReport()
    for cap in iter_captures(root, kind="trades", damaged=report.damaged):
        if cap.meta.provider not in live or cap.meta.captured_at is None:
            continue
        if cap.meta.captured_at >= cutoff:
            continue
        if cap.meta.sha256[:8] in cited:
            report.kept_cited += 1
            continue
        report.purged.append(cap)
    if dry_run or not report.purged:
        return report
    log = root / "purges" / f"purge-{stamp(now)}.json"
    write_once(
        log,
        canonical_json(
            {
                "at": now.isoformat(),
                "rule": rule.model_dump(mode="json"),
                "captures": [
                    {
                        "path": cap.path.relative_to(root).as_posix(),
                        "provider": cap.meta.provider,
                        "provider_symbol": cap.meta.provider_symbol,
                        "captured_at": cap.meta.captured_at.isoformat()
                        if cap.meta.captured_at
                        else None,
                        "sha256": cap.meta.sha256,
                        "bytes": cap.meta.bytes,
                    }
                    for cap in report.purged
                ],
            }
        ),
    )
    report.log = log
    for cap in report.purged:
        stem = cap.path.name.split(".", 1)[0]
        for path in (cap.path, cap.path.with_name(f"{stem}.meta.json")):
            refuse_if_moved(path)
            if path == cap.path:
                report.bytes_freed += path.stat().st_size
            path.unlink()
    return report
