"""Paper books per strategy (paper service plan, step 1).

Each strategy in paper gets its own book: opened once at its allocation,
recorded in the ledger keyed by its verdict, rebuilt on restart from that
opening plus the fills carrying its verdict ID. The market-level account a
`firm paper run` opens (H) never counts a book's fills, so the two never mix.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from factories import T0
from firm.control.books import books, open_book, paper_book
from firm.control.paper import OPENED, balances_after, paper_account
from firm.control.status import describe, paper_status
from firm.core.domain import Fill, LedgerEventType, Side
from firm.execution.adapter import InstrumentRules
from firm.ledger.sink import LedgerSink
from firm.ledger.store import Ledger

D = Decimal
RULES = {
    "BTC-USD": InstrumentRules(
        instrument="BTC-USD",
        base_currency="BTC",
        quote_currency="USD",
        tick_size=D("0.01"),
        lot_size=D("0.00000001"),
        min_quantity=D("0.00000001"),
        min_notional=D("1"),
    )
}


def fill(n: int, verdict: str, side: Side, qty: str, price: str, fee: str = "1") -> Fill:
    return Fill(
        fill_id=f"f-{n}",
        client_order_id=f"c-{n}",
        intent_id=f"i-{n}",
        verdict_id=verdict,
        risk_decision_id=f"r-{n}",
        venue="coinbase",
        instrument="BTC-USD",
        side=side,
        quantity=D(qty),
        price=D(price),
        fee=D(fee),
        fee_currency="USD",
        filled_at=T0 + timedelta(minutes=n),
    )


def record(ledger: Ledger, f: Fill) -> None:
    ledger.append(LedgerEventType.FILL, "fill", f.model_dump(mode="json"), event_id=f.fill_id)


def _open(ledger: Ledger, verdict: str, usd: str = "1250") -> dict[str, Decimal]:
    return open_book(
        ledger,
        LedgerSink(ledger),
        verdict_id=verdict,
        strategy_id=f"s-{verdict}",
        market="crypto",
        venue="coinbase",
        allocation_pct=D("10"),
        balances={"USD": D(usd)},
        fx_to_gbp=D("0.8"),
        at=T0,
    )


def test_a_book_is_opened_once_and_rebuilt_from_its_own_fills(tmp_path: Path) -> None:
    ledger = Ledger(tmp_path / "ledger.sqlite")
    assert paper_book(ledger, "v-a") == (None, [])
    assert _open(ledger, "v-a") == {"USD": D("1250")}
    assert _open(ledger, "v-a", usd="9999") == {"USD": D("1250")}  # once: a restart carries on
    _open(ledger, "v-b")
    record(ledger, fill(1, "v-a", Side.BUY, "0.01", "50000"))
    record(ledger, fill(2, "v-b", Side.BUY, "0.02", "50000"))
    opening, fills = paper_book(ledger, "v-a")
    assert [f.fill_id for f in fills] == ["f-1"]
    assert balances_after(opening, fills, RULES) == {"USD": D("749"), "BTC": D("0.01")}
    assert [b["verdict_id"] for b in books(ledger)] == ["v-a", "v-b"]
    (b,) = [b for b in books(ledger) if b["verdict_id"] == "v-a"]
    assert b["strategy_id"] == "s-v-a" and b["allocation_pct"] == "10"


def test_the_market_account_never_counts_a_books_fills(tmp_path: Path) -> None:
    ledger = Ledger(tmp_path / "ledger.sqlite")
    ledger.append(
        LedgerEventType.MARKET_STATUS,
        "opened",
        {"kind": OPENED, "market": "crypto", "venue": "coinbase", "balances": {"USD": "6000"}},
    )
    record(ledger, fill(1, "v-h", Side.BUY, "0.01", "50000"))  # the market run (H)
    record(ledger, fill(2, "v-a", Side.BUY, "0.01", "50000"))  # a book's, before it opened?
    _open(ledger, "v-a")
    record(ledger, fill(3, "v-a", Side.BUY, "0.01", "50000"))
    _opening, fills = paper_account(ledger, "crypto", "coinbase")
    assert [f.fill_id for f in fills] == ["f-1"]  # any fill of a verdict with a book is its
    status = paper_status(ledger)
    (acc,) = status["accounts"]
    assert acc["fills"] == 1 and acc["balances"] == {"USD": "5499", "BTC": "0.01"}
    (book,) = status["books"]
    assert book["verdict_id"] == "v-a" and book["fills"] == 2
    assert "book v-a" in "\n".join(describe(status))


def test_a_book_needs_a_positive_allocation(tmp_path: Path) -> None:
    ledger = Ledger(tmp_path / "ledger.sqlite")
    with pytest.raises(ValueError, match="positive"):
        _open(ledger, "v-a", usd="0")
