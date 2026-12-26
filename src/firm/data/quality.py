"""Implausible bars: found point-in-time, quarantined, never silently trusted.

A venue's own candles can be corrupt (a bar opening at ~0, a low of ~0).
Raw captures keep them exactly as received; this module decides which bars
are too implausible to judge a strategy on, under a versioned rule from
`config/data/quality.yaml`:

    a bar is implausible when any of its prices is more than `max_price_ratio`
    times above or below the last ACCEPTED close, or when its volume is more
    than `max_volume_ratio` times the highest of the last
    `volume_lookback_bars` accepted bars (no check until there are that many).

Only the past is used (previous accepted bars), so whether a bar is
quarantined never depends on data from after it. The first bar of a series
is checked against its own close. A quarantined bar's close is not used as a
reference, so one bad bar can't make the next good one look bad.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime

from firm.core.config import DataQualityConfig

PRICES = ("open", "high", "low", "close")


@dataclass(frozen=True)
class Implausible:
    open_time_ns: int
    reason: str

    def as_dict(self) -> dict[str, str]:
        when = datetime.fromtimestamp(self.open_time_ns / 1e9, tz=UTC).isoformat()
        return {"open_time": when, "reason": self.reason}


def implausible_bars(
    bars: Iterable[Mapping[str, object]], rule: DataQualityConfig, *, time_key: str = "open_time_ns"
) -> list[Implausible]:
    """Bars breaking the rule, oldest first. `bars` must be in time order."""
    out: list[Implausible] = []
    ref: float | None = None
    r = rule.max_price_ratio
    volumes: deque[float] = deque(maxlen=rule.volume_lookback_bars)
    for bar in bars:
        prices = {k: float(bar[k]) for k in PRICES}  # type: ignore[arg-type]
        base = ref if ref is not None else prices["close"]
        bad = []
        for k, v in prices.items():
            if v <= 0 or base <= 0:
                bad.append(f"{k} {v:g} is not a positive price")
            elif max(v / base, base / v) > r:
                bad.append(f"{k} {v:g} is {max(v / base, base / v):.4g}x the reference {base:g}")
        volume = float(bar.get("volume", 0.0))  # type: ignore[arg-type]
        if rule.max_volume_ratio is not None and len(volumes) == volumes.maxlen:
            top = max(volumes)
            if top > 0 and volume / top > rule.max_volume_ratio:
                bad.append(
                    f"volume {volume:g} is {volume / top:.4g}x the highest of the last "
                    f"{len(volumes)} bars ({top:g})"
                )
        if bad:
            t = bar[time_key]
            ns = int(t.value) if hasattr(t, "value") else int(t)  # type: ignore[arg-type,call-overload]
            out.append(Implausible(ns, "; ".join(bad) + f" (rule {rule.rule_id})"))
        else:
            ref = prices["close"]
            volumes.append(volume)
    return out
