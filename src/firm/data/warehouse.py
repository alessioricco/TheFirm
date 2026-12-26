"""Importing a series from the owner's FinancialData warehouse.

The warehouse is read through its own library (`fdata`, installed from a
sibling checkout; imported only here and only when used) and never written
to. One import stores the whole series as one raw capture (provider
`financialdata`, capture method `warehouse`) with its provenance, status and
failed checks; `firm.data.providers.financialdata` reads it back.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, Protocol

import pandas as pd

from firm.data.fetch import ensure_instrument
from firm.data.providers.base import closed_only
from firm.data.providers.financialdata import NAME, bar_rows, inconsistent
from firm.data.reference import latest_instruments
from firm.data.store import (
    canonical_json,
    iter_captures,
    sha256_bytes,
    write_capture,
)

ROOT_ENV = "FD_DATA_ROOT"


class WarehouseError(ValueError):
    """The series can't be imported."""


class SeriesNotFound(WarehouseError):
    """The warehouse has no such series."""


@dataclass(frozen=True)
class WarehouseSeries:
    bars: pd.DataFrame  # open_time, close_time (UTC), open, high, low, close, volume
    events: pd.DataFrame  # kind, ex_time, ratio, amount
    card: dict[str, Any]  # status, checks, provenance (fdata.access.series_info)


class Warehouse(Protocol):
    def load(self, source: str, symbol: str, tf: str) -> WarehouseSeries: ...


class FdataWarehouse:
    """The real warehouse, through `fdata`'s read API."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def load(self, source: str, symbol: str, tf: str) -> WarehouseSeries:
        from fdata import access
        from fdata.events import read_events
        from fdata.store import series_dir

        try:
            frame = access.bars(source, symbol, tf, root=self.root)
            card = access.series_info(source, symbol, tf, root=self.root)
        except access.SeriesNotFound as exc:
            raise SeriesNotFound(str(exc)) from exc
        events = read_events(series_dir(self.root, source, symbol, tf))
        return WarehouseSeries(bars=frame, events=events, card=card)


def open_warehouse(root: Path | str | None = None) -> Warehouse:
    where = root or os.environ.get(ROOT_ENV)
    if not where:
        raise WarehouseError(f"set {ROOT_ENV} (.env) or pass --warehouse")
    if not Path(where).is_dir():
        raise WarehouseError(f"no warehouse folder at {where}")
    try:
        import fdata.access  # noqa: F401
    except ImportError as exc:
        raise WarehouseError(
            "fdata is not installed: uv pip install -e ../FinancialData (docs/COMMANDS.md)"
        ) from exc
    return FdataWarehouse(Path(where))


@dataclass(frozen=True)
class Imported:
    key: str
    provider_symbol: str
    rows: int
    new: bool  # False: the same bytes as the latest import
    last_status: str | None
    failed_checks: list[dict[str, Any]]


def refuse_download(provider: str, symbol: str, tf: str, instrument: str) -> str:
    """What to say when bars are asked from a venue but come from the warehouse."""
    return (
        "bars come from the FinancialData warehouse (config/data/source.yaml), nothing is "
        f"downloaded: `firm data import {provider}:{symbol}:{tf} --instrument {instrument}`; "
        "a series the warehouse doesn't have is a request to the owner"
    )


def _ns(column: pd.Series) -> list[int]:
    return column.dt.as_unit("ns").astype("int64").tolist()


def _number(v: float) -> float | None:
    return None if pd.isna(v) else float(v)


def _payload(source: str, symbol: str, tf: str, series: WarehouseSeries) -> dict[str, Any]:
    b, e = series.bars, series.events
    columns = [_ns(b["open_time"]), _ns(b["close_time"])] if len(b) else [[], []]
    columns += [[_number(v) for v in b[c]] for c in ("open", "high", "low", "close", "volume")]
    events = []
    if len(e):
        for kind, ex, ratio, amount in zip(
            e["kind"], _ns(e["ex_time"]), e["ratio"], e["amount"], strict=True
        ):
            events.append([kind, ex, _number(ratio if kind == "split" else amount)])
    return {
        "source": source,
        "symbol": symbol,
        "tf": tf,
        "bars": [list(row) for row in zip(*columns, strict=True)],
        "events": events,
    }


def reimport(
    root: Path,
    warehouse: Warehouse,
    *,
    provider_symbol: str,
    tf: str,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> Imported:
    """Import an already imported series again, as its instrument record describes it."""
    source, _, symbol = provider_symbol.partition(".")
    for (venue, instrument), (_, rec) in latest_instruments(root).items():
        if rec.provider_symbols.get(NAME) == provider_symbol:
            return import_series(
                root,
                warehouse,
                source=source,
                symbol=symbol,
                tf=tf,
                instrument=instrument,
                venue=venue,
                asset_class=rec.asset_class,
                quote=rec.quote,
                clock=clock,
            )
    raise WarehouseError(f"no instrument record for {provider_symbol}: import it by hand once")


def import_series(
    root: Path,
    warehouse: Warehouse,
    *,
    source: str,
    symbol: str,
    tf: str,
    instrument: str,
    venue: str | None = None,
    asset_class: Literal["crypto", "equity"] = "crypto",
    quote: str | None = None,
    listed_at: datetime | None = None,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> Imported:
    """Read one series and store it as a capture, if it differs from the last one."""
    theirs = getattr(warehouse, "root", None)
    if theirs is not None and Path(root).resolve().is_relative_to(Path(theirs).resolve()):
        raise WarehouseError(f"the firm's data store {root} is inside the warehouse {theirs}")
    key = f"{source}:{symbol}:{tf}"
    series = warehouse.load(source, symbol, tf)
    status = series.card.get("status", {})
    if status.get("in_datasets_csv") == "disabled":
        raise WarehouseError(
            f"{key} is disabled in FinancialData's datasets.csv: ask the owner before using it"
        )
    captured_at = clock()
    body = _payload(source, symbol, tf, series)
    rows = bar_rows(body)
    if bad := inconsistent(rows):
        listed = "\n  ".join(bad)
        raise WarehouseError(
            f"{key}: {len(bad)} inconsistent bar(s), nothing imported; report them to "
            f"FinancialData:\n  {listed}"
        )
    closed = {r["open_time_ns"] for r in closed_only(rows, captured_at)}
    body["bars"] = [b for b in body["bars"] if b[0] in closed]
    if not body["bars"]:
        raise WarehouseError(f"{key}: no closed bars")
    failed = [c for c in series.card.get("checks", []) if c.get("status") == "found"]
    provider_symbol = f"{source}.{symbol}"
    venue = venue or source
    # Some venues pad a crypto series with zero-volume bars from before it traded.
    traded = [b[0] for b in body["bars"] if b[6]] if asset_class == "crypto" else []
    first = datetime.fromtimestamp((traded or [body["bars"][0][0]])[0] / 1e9, tz=UTC)
    existing = latest_instruments(root).get((venue, instrument))
    ensure_instrument(
        root,
        provider=NAME,
        symbol=provider_symbol,
        venue=venue,
        instrument=instrument,
        asset_class=asset_class,
        listed_at=None if existing else listed_at or first,
        quote=quote,
        clock=clock,
    )
    payload = canonical_json(body)
    stored = list(
        iter_captures(root, provider=NAME, kind="bars", provider_symbol=provider_symbol, tf=tf)
    )
    new = not stored or stored[-1].meta.sha256 != sha256_bytes(payload)
    if new:
        write_capture(
            root,
            payload,
            provider=NAME,
            kind="bars",
            provider_symbol=provider_symbol,
            tf=tf,
            fmt="json",
            captured_at=captured_at,
            request={
                "series": key,
                "provenance": series.card.get("provenance", {}),
                "status": status,
                "failed_checks": failed,
            },
            via="fdata",
            licence="FinancialData warehouse; the source's terms apply",
            capture_method="warehouse",
            compression="zstd",
        )
    return Imported(
        key=key,
        provider_symbol=provider_symbol,
        rows=len(body["bars"]),
        new=new,
        last_status=status.get("last_status"),
        failed_checks=failed,
    )
