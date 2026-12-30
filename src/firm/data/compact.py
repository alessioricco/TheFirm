"""Compress raw captures already in the store, losslessly (owner, 2026-12-21).

Live trade captures are large (about 360 MB a day for Coinbase BTC-USD), and
new ones are written zstd-compressed. `compress_captures` brings the older
ones to the same form, one capture at a time:

1. read the capture (its checksum is verified: a damaged one is reported and
   left exactly as it is, and so is one whose sidecar can't be read);
2. write the compressed file next to it (`<name>.jsonl.zst`, written once);
3. read that file back and check it decompresses to the same checksum;
4. replace the sidecar with one that says `compression: zstd` (the same
   payload `sha256` and `bytes`, so normalised files and dataset versions
   built from it are unchanged);
5. delete the uncompressed file.

This is the one place that rewrites a raw sidecar: the payload itself is
never changed, only how it is stored. A crash between steps leaves either
the old capture intact (plus a stray `.zst`, rewritten identically on the
next run) or the new one plus the old file, which the next run removes.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from firm.core.moved import refuse_if_moved
from firm.data.store import (
    StoreError,
    canonical_json,
    capture_suffix,
    iter_captures,
    replace_file,
    sha256_bytes,
    write_once,
    zstd_decompress,
)
from firm.data.store import zstd_compress as _compress


@dataclass
class CompactReport:
    compressed: int = 0
    bytes_before: int = 0
    bytes_after: int = 0
    refused: list[str] = field(default_factory=list)  # "<path>: why"
    leftovers_removed: int = 0
    damaged: list[str] = field(default_factory=list)  # unreadable sidecar; left in place


def compress_captures(
    root: Path, *, kind: str | None = "trades", provider: str | None = None, dry_run: bool = False
) -> CompactReport:
    """Compress every uncompressed capture of `kind` (and `provider`) under `root`."""
    refuse_if_moved(root / "raw")
    report = CompactReport()
    for cap in iter_captures(root, kind=kind, provider=provider, damaged=report.damaged):
        if cap.meta.compression != "none":
            old = cap.path.with_name(
                cap.path.name.removesuffix(capture_suffix(cap.meta.format, cap.meta.compression))
                + capture_suffix(cap.meta.format, "none")
            )
            if old.is_file() and not dry_run:  # a run stopped after step 4
                refuse_if_moved(old)
                old.unlink()
                report.leftovers_removed += 1
            continue
        try:
            payload = cap.read()
        except (OSError, StoreError) as exc:
            report.refused.append(f"{cap.path}: {exc}")
            continue
        report.compressed += 1
        report.bytes_before += len(payload)
        if dry_run:
            continue
        packed = _compress(payload)
        new_path = cap.path.with_name(cap.path.name + ".zst")
        write_once(new_path, packed)
        if sha256_bytes(zstd_decompress(new_path.read_bytes(), len(payload))) != cap.meta.sha256:
            raise StoreError(f"{new_path}: does not decompress to the capture's payload")
        meta = cap.meta.model_copy(update={"compression": "zstd"})
        stem = cap.path.name.removesuffix(capture_suffix(cap.meta.format, "none"))
        refuse_if_moved(cap.path)
        replace_file(
            cap.path.with_name(f"{stem}.meta.json"), canonical_json(meta.model_dump(mode="json"))
        )
        cap.path.unlink()
        report.bytes_after += len(packed)
    return report
