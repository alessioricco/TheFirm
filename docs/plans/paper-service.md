# Plan: the paper service (milestone 3 plan M6, part 2)

Owner request 2026-12-14 ("go for it": design it). The promotion gate (M6
part 1, `control/promotion.py`) decides which verified strategies are in
paper; today each one still needs its own hand-started `firm paper run`,
which hosts one strategy with one account per market and venue. This plan
makes paper trading follow the gate. It changes execution and risk; the
owner answered the questions at the end on 2026-12-14 ("go with your
recommendations").

## What exists

- `firm paper run`: one process, one strategy, the desks (risk, execution,
  notifier) on the bus, one ledger writer. Its paper account is opened once
  per market and venue with the market's `paper_allocation_pct` (crypto: 50%
  of paper capital) and rebuilt from the ledger on restart.
- The risk desk already sees total exposure across markets in GBP (rule 10),
  with per-instrument, per-market, per-exchange and firm-wide limits.
- The gate: up to `max_paper_strategies` (3), each with
  `paper_allocation_pct` (10%) of paper capital; who is in paper = PROMOTION
  events, minus the owner's vetoes.

## Design (proposed)

1. **One service, many deployments.** `firm paper serve` (one per machine,
   a lock like the floor's) hosts every deployment: each promoted strategy
   (from the ledger) plus any the owner adds by hand. It re-reads the ledger
   every minute: a new promotion starts a deployment at its next bar close;
   a veto stops one (question 1). `firm paper run` stays for one strategy
   (tests, H).
2. **A book per strategy.** Each deployment has its own paper book, opened
   once at its allocation (the gate's 10% of paper capital, converted at the
   live FX rate) and recorded in the ledger, keyed by its verdict. Every
   order, decision and fill carries the deployment's verdict ID, so P&L,
   the journal and drift are per strategy. Restart rebuilds each book from
   its opening plus its fills, as today.
3. **One risk desk across all of them.** The existing limits apply to the
   sum of the books (per instrument, per market, per exchange, firm-wide,
   drawdown kill switches), plus a new per-strategy cap: a book can't hold
   more than its own equity. Two strategies on one instrument are two books;
   their positions add up against the instrument limit, and the later order
   is shrunk or refused, as today (question 2).
4. **Shared data.** One live trade stream and one bar fetch per (venue,
   instrument, timeframe), fanned out to the deployments that need it; one
   FX stream per currency. A stale feed halts only the deployments on it.
5. **Isolation.** A deployment that raises (its strategy fails in the
   sandbox, a bad signal) is stopped and alerted, never the service; the
   others keep trading. Agent-written strategies run only in the sandbox,
   as in verification.
6. **Allocations add up.** Strategy allocations in a market can't exceed
   that market's `paper_allocation_pct` (crypto 50%: room for the gate's
   3 x 10% plus hand-started runs). The service refuses a deployment that
   would break it, with why, instead of shrinking the others.
7. **Owner control.** `firm paper status` and the dashboard show each
   deployment's book; kill switches stay per market and global (plus the
   veto per strategy); the deployment gate (`verdict_for_deployment`) still
   checks every report before any order.

## Build order (test-first, one PR each, after the owner's answers)

1. Books keyed by deployment: ledger opening + fills tagged by verdict,
   rebuilt on restart; journal and status per strategy (no behaviour change
   for one strategy).
2. Risk: per-strategy cap and the sum of books against the existing limits;
   conformance and invariant tests unchanged or stronger.
3. The service: deployments from the ledger, shared feeds and bars,
   isolation, start at next bar close, stop on veto.
4. Docs, `docs/COMMANDS.md` walkthrough, a scratch-state live check with two
   deployments, then the owner's go for the real state.

## Questions for the owner (answered 2026-12-14: the recommendations)

Decided: (1) a vetoed strategy holding a position sells at the next bar's
open; (2) separate books, positions added up against the instrument limit,
the later order shrunk; (3) H keeps its own run until its exit check, then
is retired; (4) a promoted strategy starts automatically at its next bar
close, with the owner's veto afterwards.


1. **A veto while the strategy holds a position:** sell at the next bar's
   open (recommended: a vetoed strategy shouldn't keep risk), or keep the
   position until the strategy's own exit, with no new buys?
2. **Two strategies on one instrument:** separate books, positions added up
   against the instrument limit, later order shrunk (recommended), or
   refuse a promotion on an instrument already traded in paper?
3. **H's run:** keep it as it is (its own market-level account) until its
   exit check after 2026-12-21, then retire it (recommended), or fold it
   into the service now?
4. **Start on promotion:** automatically at the next bar close with the
   veto afterwards, as the SPEC says (recommended), or wait for the owner's
   confirmation for the first few promotions?
