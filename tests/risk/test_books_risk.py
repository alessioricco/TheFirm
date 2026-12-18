"""Risk across strategy books (paper service plan, step 2).

Several strategies trade from their own books behind the one risk desk. The
existing limits still apply to the sum of every book (holdings add up); on top:

- a book never holds more than its own equity (the per-strategy cap);
- a strategy sells only what its own book holds, never another book's coins;
- a proposal from a verdict without a book (a single `firm paper run`, H's)
  is decided exactly as before.

Numbers as in test_desk.py: equity £10,000, BTC at $50,000, USD->GBP 0.8, so
0.01 BTC = £400; position limit 20% (£2,000), single order 10% (£1,000).
"""

from decimal import Decimal
from pathlib import Path

import pytest

from factories import T0, order_proposal, verdict
from firm.core.config import load_risk
from firm.core.domain import RiskAction, Side
from firm.core.risk_state import Holding, RiskState
from firm.risk.desk import RiskDesk

PROFILE = load_risk(Path(__file__).resolve().parents[2] / "config" / "risk" / "default.yaml")
D = Decimal


def btc(qty: str, book: str | None) -> Holding:
    return Holding(
        market="crypto",
        venue="binance",
        instrument="BTC-USD",
        quantity=D(qty),
        mark_price=D(50_000),
        quote_currency="USD",
        verdict_id=book,
    )


def state(holdings=(), books=None) -> RiskState:
    return RiskState(
        as_of=T0,
        equity_gbp=D(10_000),
        peak_equity_gbp=D(10_000),
        day_start_equity_gbp=D(10_000),
        holdings=tuple(holdings),
        market_pnl_gbp={},
        market_peak_pnl_gbp={},
        fx_to_gbp={"USD": D("0.8")},
        book_equity_gbp=books or {},
    )


def ask(desk, book: str, qty: str, side=Side.BUY, s=None):
    p = order_proposal(
        proposal_id=f"p-{book}-{qty}-{side.value}",
        verdict_id=book,
        strategy_id=f"s-{book}",
        venue="binance",
        quantity=D(qty),
        side=side,
    )
    return desk.decide(verdict(verdict_id=book, strategy_id=f"s-{book}"), p, s)


@pytest.fixture
def desk() -> RiskDesk:
    return RiskDesk(PROFILE)


def test_a_book_never_holds_more_than_its_own_equity(desk) -> None:
    # book v-a has £1,000 of equity and already holds 0.02 BTC (£800): £200 of room
    s = state([btc("0.02", "v-a")], {"v-a": D(1_000)})
    d = ask(desk, "v-a", "0.01", s=s)  # asks £400
    assert d.action is RiskAction.RESIZE and d.approved_quantity == D("0.005")
    assert "book" in d.reason
    full = state([btc("0.025", "v-a")], {"v-a": D(1_000)})
    assert ask(desk, "v-a", "0.01", s=full).action is RiskAction.REJECT


def test_the_firm_wide_limits_see_every_book_together(desk) -> None:
    # two books on one instrument: 0.03 + 0.015 BTC = £1,800 of the £2,000 position limit
    s = state([btc("0.03", "v-a"), btc("0.015", "v-b")], {"v-a": D(5_000), "v-b": D(5_000)})
    d = ask(desk, "v-b", "0.02", s=s)  # asks £800; only £200 left on the instrument
    assert d.action is RiskAction.RESIZE and d.approved_quantity == D("0.005")
    assert "position" in d.reason


def test_a_strategy_sells_only_its_own_books_coins(desk) -> None:
    s = state([btc("0.03", "v-a"), btc("0.01", "v-b")], {"v-a": D(2_000), "v-b": D(2_000)})
    d = ask(desk, "v-b", "0.02", side=Side.SELL, s=s)
    assert d.action is RiskAction.RESIZE and d.approved_quantity == D("0.01")
    none = state([btc("0.03", "v-a")], {"v-a": D(2_000), "v-b": D(2_000)})
    assert ask(desk, "v-b", "0.01", side=Side.SELL, s=none).action is RiskAction.REJECT


def test_a_verdict_without_a_book_is_decided_as_before(desk) -> None:
    # H's market-level account: no book, no per-strategy cap, sells what the venue holds
    s = state([btc("0.01", None)], {"v-a": D(500)})
    assert ask(desk, "v-h", "0.01", s=s).action is RiskAction.APPROVE
    assert ask(desk, "v-h", "0.01", side=Side.SELL, s=s).action is RiskAction.APPROVE


def test_books_hold_positive_equity() -> None:
    with pytest.raises(ValueError):
        state(books={"v-a": D(0)})
