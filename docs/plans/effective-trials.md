# Plan: an effective number of trials

Owner request 2026-12-12 ("discuss the effective trials", then "plan it ...
take decisions"). Real numbers from the verdict that prompted it are in
`private/TODO.md`; this file is public and holds none.

## Problem

The trial-count check deflates the candidate's Sharpe ratio against SR0, the
best Sharpe expected from N trials by luck alone (Bailey and López de Prado,
2014). SR0 grows with N and with the spread of the trials' Sharpe ratios. The
formula assumes the N trials are **independent**. Ours aren't:

- a researcher's variants of one idea (a parameter nudged) correlate almost
  perfectly with each other;
- the same backtest on re-processed data is linked by an alias, but other
  near-repeats are not;
- hand-written tests on other datasets and timeframes add spread.

So every new strategy pays for every earlier variant as if each were a new
idea, and the bar only rises. The fat tails of the returns are not the cause:
with normal tails the result barely moves.

## What was decided (2026-12-13, in autonomy, for the owner's review)

1. **Cluster trials by the correlation of their returns**; N becomes the
   number of clusters (López de Prado 2019, "A data science solution to the
   multiple-testing crisis in financial research"). Every trial is still
   recorded and counted (firm rule 5); this changes only the deflation.
2. **Deterministic clustering**: complete linkage at a fixed correlation (0.9,
   in `config/verify/default.yaml`): two clusters merge only if every pair
   across them correlates at least that much. Ties break by trial ID. No
   random restarts (the ONC algorithm uses k-means), so the report, and the
   verdict ID, stay reproducible.
3. **Unlinked unless proved similar**: a pair is compared only on shared bar
   close times at the same bar frequency, with at least 100 shared bars.
   Otherwise, and for any trial without stored returns (older trials, OOS
   openings, a file that fails its hash), it is its own cluster: as
   conservative as the raw count.
4. **Two-stage benchmark**: SR0 = the expected best of K clusters (variance
   of the clusters' mean Sharpes, or the null 1/(T-1) with fewer than two)
   **plus** the expected best of the largest cluster's variants (the pooled
   variance inside clusters). The first null simulation showed why the
   second term is needed: with one cluster and no second term, pure noise
   passed 12% of searches of twenty variants. Exact copies add nothing.
5. **Families are measured, never declared**: an agent can't split one idea
   into several families to dodge the penalty, because the verifier computes
   the clusters from returns it ran itself.
6. **Returns kept per trial**: the verifier keeps each trial's per-bar net
   returns (write-once, named by their SHA-256, `state/trial_returns/`, with
   an append-only index `state/trial_returns.jsonl`). They are results,
   tagged private like the rest of the state, never in git.
7. **Older trials get returns only by running the same backtest again**: the
   trial ID is a hash of code, parameters and bars, so the same ID proves the
   same trial. Nothing is estimated or back-dated.
8. **The raw numbers stay in the report** (`raw_dsr`, `n_trials_raw`, ...) so
   the two methods can be compared on every verdict.
9. **The threshold stays**: min DSR 0.95 is unchanged.

## Measured before claiming (rule 13)

`tests/verify/test_effective_trials.py`, seeded:

- pure-noise searches (ideas x variants: 5x6, 1x20, 12x1, 2x15 near the
  threshold) pass at most ~5% (test bound 8%, two standard errors). A longer
  run of 1x20 at 2,000 searches gave 4.75%; a single honest trial gives 4.6%;
- a real edge among variants passes more than three times as often as under
  the raw count (in the exploratory run: about 27–43% against about 1%);
- with no stored returns the effective check gives the raw count's DSR;
- the report reproduces byte for byte from a copy of the state.

Also found: the raw count is itself not conservative when every trial is a
near-copy (the trials' Sharpe variance is then tiny); the effective method
uses the null variance there, and in that case can be *stricter* than the
raw count.

## Phases

- [x] **1. This PR.** Return store, clustering, two-stage benchmark, check
      wired behind `trials.effective` in the verifier config (on in
      `default.yaml`; remove the block to go back), tests, docs. Merging it is
      the owner's approval of the verifier change.
- [x] **2. Returns for older trials** (owner: "build phase 2", 2026-12-14):
      `firm state backfill-returns` (`firm.verify.backfill`). A command that re-runs
      a recorded trial **without counting anything** and attaches its returns
      only if the recomputed trial ID matches the recorded one (exact window,
      code, parameters). It must never re-run a research trial with a later
      `now`: a different window is a different trial and would be counted.
      It also requires the recomputed Sharpe to equal the recorded one (costs,
      sizing and the split aren't in the ID). Tries the research view as of the
      trial's time and the manual windows (whole series, as of the trial's
      time, as of each stored report's end) on every bar series of the
      trial's dataset. Trials it can't reproduce stay their own cluster.
- [ ] **3. Re-verifying an earlier candidate (owner decides).** A candidate
      that failed only the trial-count check never opened its hidden period;
      verifying it again under the new config would open it for the first
      time. That is allowed by firm rule 4, but it is a real look at the
      hidden data: run it only on the owner's word.
- [ ] **4. Later.** Trials on other bar frequencies are never linked today
      (an hourly and a daily variant of one idea stay apart): compare them
      on the coarser frequency. Mirror each trial's returns hash into the
      ledger with its TRIAL event. Calibrate the 0.9 threshold once there are
      many real trials (the simulations say 0.9 is safe, not that it is best).
      Also review then, on many trials and never on one candidate's result:
      the within-cluster variance is pooled over all clusters, so one pair of
      highly correlated trials with very different net Sharpes (e.g. different
      turnover, so different costs) raises the bar for every candidate.
