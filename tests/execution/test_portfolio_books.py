"""The portfolio with strategy books (paper service plan, step 3b).

A market account can be one strategy's book: its holdings are tagged with the
book's verdict, its equity goes into `book_equity_gbp`, and its P&L is
measured against its own starting capital (its allocation). A market account
without a verdict (H's single run) is valued as before; capital that no
account or book holds is cash in GBP.

Numbers: £10,000 of paper capital; GBP/USD 1.25 (so 1 USD = £0.8); BTC at
$50,000.
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from firm.core.domain import Side
from firm.execution.adapter import Balance, InstrumentRules, Position
from firm.execution.portfolio import FxBook, MarketAccount, Portfolio

D = Decimal
NOW = datetime(2026, 12, 14, 12, tzinfo=UTC)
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


def fx() -> FxBook:
    book = FxBook(max_age=timedelta(minutes=5))
    book.update("GBP", "USD", D("1.25"), NOW)
    return book


def account(usd: str, btc: str = "0", verdict: str | None = None, pct: float | None = None):
    return MarketAccount(
        market="crypto",
        venue="binance",
        balances=(Balance(currency="USD", total=D(usd), available=D(usd)),),
        positions=(Position(instrument="BTC-USD", side=Side.BUY, quantity=D(btc)),)
        if D(btc) > 0
        else (),
        marks={"BTC-USD": D(50_000)},
        rules=RULES,
        verdict_id=verdict,
        allocation_pct=pct,
    )


def test_books_are_valued_tagged_and_measured_against_their_own_capital() -> None:
    p = Portfolio(capital_gbp=D(10_000), allocations_pct={"crypto": 50})
    s = p.risk_state(
        NOW,
        [
            account("1000", "0.01", "v-a", 10),  # $1,000 + 0.01 BTC = $1,500 = £1,200
            account("1250", verdict="v-b", pct=10),  # $1,250 = £1,000 (flat)
        ],
        fx(),
    )
    assert s is not None
    assert s.book_equity_gbp == {"v-a": D(1_200), "v-b": D(1_000)}
    (h,) = s.holdings
    assert h.verdict_id == "v-a" and h.quantity == D("0.01")
    # 80% of capital is in no book and no market account: cash in GBP
    assert s.equity_gbp == D(1_200) + D(1_000) + D(8_000)
    # P&L against each book's own £1,000: +£200 and £0
    assert s.market_pnl_gbp == {"crypto": D(200)}


def test_a_market_account_without_a_verdict_is_valued_as_before() -> None:
    p = Portfolio(capital_gbp=D(10_000), allocations_pct={"crypto": 50})
    s = p.risk_state(NOW, [account("6250")], fx())  # $6,250 = £5,000: half the capital
    assert s is not None
    assert s.book_equity_gbp == {} and s.equity_gbp == D(10_000)
    assert s.market_pnl_gbp == {"crypto": D(0)}


def test_the_market_account_and_books_together() -> None:
    p = Portfolio(capital_gbp=D(10_000), allocations_pct={"crypto": 50})
    s = p.risk_state(NOW, [account("6250"), account("1250", verdict="v-a", pct=10)], fx())
    assert s is not None
    assert s.equity_gbp == D(5_000) + D(1_000) + D(4_000)  # 40% unallocated
    assert s.book_equity_gbp == {"v-a": D(1_000)}


def test_a_book_needs_its_allocation() -> None:
    with pytest.raises(ValueError, match="allocation"):
        account("1250", verdict="v-a")
