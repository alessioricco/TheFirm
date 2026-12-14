"""Paper books per strategy (`docs/plans/paper-service.md`, step 1).

A strategy in paper trades from its own book: opened once at its allocation
(the promotion gate's share of paper capital, in the venue's quote currency at
the live FX rate), recorded as a MARKET_STATUS `paper_book_opened` event keyed
by its verdict, and rebuilt on every restart from that opening plus every fill
carrying its verdict ID. So P&L, the journal and drift are per strategy.

The market-level account a single `firm paper run` opens (H's) is the other
kind; `paper_account` leaves out every fill of a verdict that has a book, so
the two never mix. A verdict trades from one or the other, never both.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any

from firm.core.domain import Fill, LedgerEventType
from firm.core.events import EventSink
from firm.ledger.store import Ledger

BOOK_OPENED = "paper_book_opened"


def _book_events(ledger: Ledger) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for e in ledger.read():
        p = e.payload
        if e.event_type is LedgerEventType.MARKET_STATUS and p.get("kind") == BOOK_OPENED:
            out.setdefault(p["verdict_id"], dict(p) | {"opened_at_sequence": e.sequence})
    return out


def book_verdicts(ledger: Ledger) -> set[str]:
    """Every verdict that trades from its own book."""
    return set(_book_events(ledger))


def books(ledger: Ledger) -> list[dict[str, Any]]:
    """The books' opening records, oldest first."""
    return sorted(_book_events(ledger).values(), key=lambda b: b["opened_at_sequence"])


def paper_book(ledger: Ledger, verdict_id: str) -> tuple[dict[str, Decimal] | None, list[Fill]]:
    """A book's opening balances (None if never opened) and all its fills."""
    opening: dict[str, Decimal] | None = None
    fills: list[Fill] = []
    for e in ledger.read():
        p = e.payload
        if (
            e.event_type is LedgerEventType.MARKET_STATUS
            and p.get("kind") == BOOK_OPENED
            and p.get("verdict_id") == verdict_id
            and opening is None
        ):
            opening = {c: Decimal(v) for c, v in p["balances"].items()}
        elif e.event_type is LedgerEventType.FILL and p.get("verdict_id") == verdict_id:
            fills.append(Fill.model_validate(p))
    return opening, fills


def open_book(
    ledger: Ledger,
    sink: EventSink,
    *,
    verdict_id: str,
    strategy_id: str,
    market: str,
    venue: str,
    allocation_pct: Decimal,
    balances: dict[str, Decimal],
    fx_to_gbp: Decimal,
    at: datetime,
) -> dict[str, Decimal]:
    """Open the strategy's book once; later calls return the first opening."""
    existing, _fills = paper_book(ledger, verdict_id)
    if existing is not None:
        return existing
    if not balances or any(v <= 0 for v in balances.values()) or allocation_pct <= 0:
        raise ValueError(f"a book needs a positive allocation and balances, not {balances}")
    sink.emit(
        LedgerEventType.MARKET_STATUS,
        f"paper book opened for {strategy_id} ({verdict_id}) on {venue}: "
        + ", ".join(f"{v} {c}" for c, v in balances.items())
        + f" ({allocation_pct}% of paper capital)",
        {
            "kind": BOOK_OPENED,
            "verdict_id": verdict_id,
            "strategy_id": strategy_id,
            "market": market,
            "venue": venue,
            "allocation_pct": str(allocation_pct),
            "balances": {c: str(v) for c, v in balances.items()},
            "fx_to_gbp": str(fx_to_gbp),
            "at": at.isoformat(),
        },
        event_id=f"paper-book:{verdict_id}",
    )
    return dict(balances)
