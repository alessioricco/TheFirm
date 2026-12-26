"""A fake FinancialData warehouse for tests: synthetic bars in `fdata.access`'s shapes."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pandas as pd

from firm.data.warehouse import SeriesNotFound, WarehouseSeries

START = datetime(2024, 1, 1, tzinfo=UTC)
DAY = timedelta(days=1)


def bars(n: int = 30, *, start: datetime = START, step: timedelta = DAY) -> pd.DataFrame:
    rows = []
    for i in range(n):
        o = 100.0 + i
        rows.append(
            {
                "open_time": pd.Timestamp(start + i * step),
                "close_time": pd.Timestamp(start + (i + 1) * step),
                "open": o,
                "high": o + 2,
                "low": o - 2,
                "close": o + 1,
                "volume": 10.0,
            }
        )
    return pd.DataFrame(rows)


def events(*rows: tuple[str, datetime, float]) -> pd.DataFrame:
    """(kind, ex_time, ratio or amount)."""
    return pd.DataFrame(
        {
            "kind": [k for k, _, _ in rows],
            "ex_time": pd.to_datetime([t for _, t, _ in rows], utc=True),
            "ratio": [v if k == "split" else float("nan") for k, _, v in rows],
            "amount": [v if k == "dividend" else float("nan") for k, _, v in rows],
        }
    )


class FakeWarehouse:
    def __init__(self) -> None:
        self.series: dict[tuple[str, str, str], WarehouseSeries] = {}

    def put(
        self,
        key: tuple[str, str, str],
        frame: pd.DataFrame,
        *,
        ev: pd.DataFrame | None = None,
        listed: str = "enabled",
        checks: list[dict[str, Any]] | None = None,
    ) -> None:
        self.series[key] = WarehouseSeries(
            bars=frame,
            events=events() if ev is None else ev,
            card={
                "status": {"in_datasets_csv": listed, "last_status": "ok"},
                "checks": checks or [],
                "provenance": {"content_sha256": "0" * 64, "fdata_version": "0.0.1"},
            },
        )

    def load(self, source: str, symbol: str, tf: str) -> WarehouseSeries:
        try:
            return self.series[(source, symbol, tf)]
        except KeyError:
            raise SeriesNotFound(f"no series {source}:{symbol}:{tf} in the warehouse") from None
