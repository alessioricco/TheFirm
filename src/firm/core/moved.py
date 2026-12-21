"""One writer per store: a state or data root that moved elsewhere refuses writes.

When the firm moves to another machine (owner, 2026-12-21: the Mac to the DGX),
the old copy gets a `FIRM_MOVED` file in each root it holds (state, data). From
then on the ledger, the verifier's state and the data store refuse to write
anywhere below it, so a stray run on the old machine can't fork the ledger or
the trial count. Reads still work, to compare the copies until the old one is
deleted. The marker is written once and never removed by code.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

MOVED_FILE = "FIRM_MOVED"


class StoreMovedError(RuntimeError):
    """A write was attempted in a store that moved to another machine."""


def _marker(path: Path) -> Path | None:
    for folder in (path, *path.parents):
        candidate = folder / MOVED_FILE
        if candidate.is_file():
            return candidate
    return None


def moved_to(path: Path | str) -> str | None:
    """Where the store holding `path` moved to, or None if it didn't."""
    marker = _marker(Path(path).absolute())
    if marker is None:
        return None
    try:
        return str(json.loads(marker.read_text())["moved_to"])
    except (ValueError, KeyError):
        return "another machine (unreadable marker)"


def refuse_if_moved(path: Path | str) -> None:
    """Raise if `path` lies in a store that moved: the other copy is the writer now."""
    where = moved_to(path)
    if where is not None:
        raise StoreMovedError(
            f"refusing to write {path}: this store moved to {where}; "
            "run the firm there (this copy is read-only)"
        )


def mark_moved(root: Path | str, *, to: str, at: datetime) -> Path:
    """Mark `root` as moved to `to` (a description, e.g. host and folder)."""
    root = Path(root)
    marker = root / MOVED_FILE
    if marker.exists():
        raise StoreMovedError(f"{root} is already marked as moved ({moved_to(root)})")
    if at.tzinfo is None:
        raise ValueError("`at` must be timezone-aware")
    marker.write_text(json.dumps({"moved_to": to, "at": at.isoformat()}, sort_keys=True) + "\n")
    return marker
