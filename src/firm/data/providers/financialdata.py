"""The owner's FinancialData warehouse, as a provider of already imported bars.

Nothing is downloaded: `firm data import` (firm.data.warehouse) writes one
capture holding a whole series, in the payload format below, and this module
reads it back. The provider symbol is `<source>.<symbol>` (`binance.BTCUSDT`).

Payload (canonical JSON): `source`, `symbol`, `tf`,
`bars` [[open_ns, close_ns, open, high, low, close, volume], ...],
`events` [[kind, ex_ns, ratio or amount], ...].

Prices are as traded. A split inside the bars makes the series unusable until
the firm adjusts for corporate actions: no dataset is built from it.
"""

from __future__ import annotations

import json
import math
from datetime import UTC, datetime
from typing import Any

from firm.core.timeframes import TIMEFRAME_SECONDS
from firm.data.providers.base import BarRow, Provider, ProviderError, Request, closed_only
from firm.data.providers.registry import available, get, register

NAME = "financialdata"
_PRICES = ("open", "high", "low", "close", "volume")


def inconsistent(rows: list[BarRow]) -> list[str]:
    """One line per bar that can't be true, all of them."""
    out, seen = [], set()
    for r in rows:
        why = []
        values = [r[k] for k in _PRICES]  # type: ignore[literal-required]
        if not all(math.isfinite(v) for v in values):
            why.append("missing or non-finite value")
        else:
            lo, hi = r["low"], r["high"]
            if not (lo <= min(r["open"], r["close"]) and max(r["open"], r["close"]) <= hi):
                why.append("open/close outside low..high")
            if r["volume"] < 0:
                why.append("negative volume")
        if r["close_time_ns"] <= r["open_time_ns"]:
            why.append("closes before it opens")
        if r["open_time_ns"] in seen:
            why.append("duplicate open time")
        seen.add(r["open_time_ns"])
        if why:
            when = datetime.fromtimestamp(r["open_time_ns"] / 1e9, tz=UTC).isoformat()
            out.append(f"{when}: {', '.join(why)}")
    return out


def _load(payload: bytes) -> dict[str, Any]:
    try:
        body = json.loads(payload)
        body["bars"], body["events"], body["source"]
    except (ValueError, KeyError, TypeError) as exc:
        raise ProviderError(f"{NAME}: not a warehouse capture: {exc}") from exc
    return body


def bar_rows(body: dict[str, Any]) -> list[BarRow]:
    nan = float("nan")
    return [
        BarRow(
            open_time_ns=b[0],
            close_time_ns=b[1],
            **{k: nan if v is None else float(v) for k, v in zip(_PRICES, b[2:], strict=True)},
        )
        for b in body["bars"]
    ]


class FinancialData(Provider):
    name = NAME
    description = "the FinancialData warehouse (imported with `firm data import`)"
    kinds = frozenset({"bars"})
    timeframes = frozenset(TIMEFRAME_SECONDS)
    max_bars_per_request = None
    min_interval_s = 0.0
    licence = "FinancialData warehouse; each source's terms apply (several: personal use only)"
    downloadable = False
    snapshot = True

    def alignment_of(self, symbol: str, tf: str) -> str:
        """A warehouse series is aligned as its own source aligns its bars."""
        source = symbol.partition(".")[0]
        if source != NAME and source in available():
            return get(source).alignment(tf)
        return self.alignment(tf)

    def bar_requests(
        self, symbol: str, tf: str, *, start: datetime | None, end: datetime
    ) -> list[Request]:
        raise ProviderError(f"{NAME} is never downloaded: use `firm data import`")

    def parse_bars(self, payload: bytes, *, tf: str, captured_at: datetime) -> list[BarRow]:
        rows = bar_rows(_load(payload))
        if bad := inconsistent(rows):
            raise ProviderError(f"{NAME}: {len(bad)} inconsistent bar(s): {'; '.join(bad)}")
        return closed_only(rows, captured_at)

    def check_usable(self, payload: bytes) -> None:
        body = _load(payload)
        opens = [b[0] for b in body["bars"]]
        for kind, ex_ns, _ in body["events"]:
            # an event applies from the first bar with open_time >= ex_time
            if kind == "split" and opens and opens[0] < ex_ns <= opens[-1]:
                when = datetime.fromtimestamp(ex_ns / 1e9, tz=UTC).date()
                raise ProviderError(
                    f"{body['source']}.{body['symbol']} has a split on {when} inside its bars: "
                    "prices are as traded and the firm does not adjust for splits yet, "
                    "so no dataset is built"
                )

    def series_note(self, payload: bytes) -> str | None:
        body = _load(payload)
        if body["source"] != "yahoo":
            return None
        opens = [b[0] for b in body["bars"]]
        paid = sum(
            1
            for kind, ex_ns, _ in body["events"]
            if kind == "dividend" and opens and opens[0] < ex_ns <= opens[-1]
        )
        return (
            "Yahoo (unofficial, personal use only): prices as traded, neither split- nor "
            f"dividend-adjusted; {paid} dividend(s) inside the bars are not credited."
        )


register(FinancialData())
