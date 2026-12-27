# Architecture

How each module works and its gotchas. Read the section before touching a
module; update it when you change one. Status: milestone 1 (data plane and
verifier) built; later desks are interfaces only.

## Layout

```
src/firm/
  core/         typed domain objects, config profiles, bus messages (no deps on other desks)
  bus/          message bus client: in-memory and NATS JetStream transports (M2, F)
  sandbox/      runs untrusted strategy code in a locked-down worker (M3, R2)
  models/       the model gateway: every model call, the data-egress gate (M3, R3)
  data/         data plane: store, providers, normalizer, datasets, reference  (M1)
  verify/       verification desk: backtest, 5 checks, verifier, state       (M1)
  risk/         risk desk                               (M2)
  execution/    VenueAdapter interface + paper simulator (M2)
  ledger/       append-only hash-chained ledger          (M2)
  markets/      one asyncio worker per market            (M2)
  research/     Certo integration, experiment manager    (M3)
  control/      control API + CLI                        (M4; CLI stub now)
  notify/       notifier                                 (M4)
  judge/        d3 decision model calls                  (M5)
  scout/        opportunity scout
config/
  jurisdictions/uk.yaml                     (agents: no access)
  markets/crypto.yaml, markets/us_equities.yaml (agents: read)
  risk/default.yaml                         (agents: no access)
deploy/              systemd unit + runbook for the unattended paper run
examples/strategies/  ma_crossover.py (clean), lookahead_ma.py (planted lookahead)
scripts/
  download_data.py                 owner-run: any registered provider -> raw captures (= firm data fetch)
  ari_golden/generate_baseline.py  one-off; ran with the old repo's venv
tests/
  invariants/   one test per SPEC firm rule
  conformance/  shared VenueAdapter suite, parametrised over adapters
  core/ config/ execution/ control/
  features/     feature-library tests (ari golden fixture integrity now)
  fixtures/ari_golden/  MANIFEST of the frozen ari_signals baseline (data is in the store)
  repo/         guard: no data files in the public repo tree
  factories.py  valid example objects (on pytest's pythonpath)
```

Each desk package has an `interface.py` with `Protocol`s; implementations
arrive in the milestone shown.

## Data store (`$FIRM_DATA_ROOT`, default `<repo>/data/`, git-ignored)

**The repo is public. No market data, derived prices, datasets or models are
ever committed** (`tests/repo/test_no_data_in_repo.py` fails if one appears
in the tree; `.gitignore` blocks the common formats). The store is backed up
separately from git. It does not depend on the host: any machine, any path.

Zones, each written once and never edited:

```
data/
  raw/         exactly what the provider sent: one file + .meta.json per capture
  normalized/  Parquet in the firm schema, rebuilt from raw by versioned code
  datasets/    ds-<sha12>.json: frozen file lists + checksums that backtests cite
  reference/   instrument master: symbology, listings, delistings, corporate actions
  golden/      frozen test baselines (e.g. golden/ari_signals-03a8b8d/)
  purges/      purge-<stamp>.json: what retention deleted (append-only list, checksums)
  research/    the private strategy store (milestone 3, see "research")
```

Paths are Hive-style `key=value` (DuckDB / pyarrow read them directly):

```
raw/provider=<p>/kind=<k>/symbol=<provider symbol>/tf=<tf>/<YYYYMMDDTHHMMSSZ>_<sha8>.<ext>
raw/.../<YYYYMMDDTHHMMSSZ>_<sha8>.meta.json
normalized/kind=<k>/venue=<v>/instrument=<firm id>/tf=<tf>/year=<YYYY>/part-<sha8>.parquet
datasets/ds-<sha12>.json
```

- Keys lowercase; values keep their case. Times UTC, compact ISO
  (`20261116T100200Z`), no colons or spaces. `/` in a provider symbol
  becomes `-` in the path; the exact symbol is in `.meta.json`.
- `tf` vocabulary: `1m 5m 15m 1h 4h 1d 1w`. `kind`: `bars`, `trades`, `book`,
  `funding`, `corporate_actions`, ...
- **provider** = who delivered the bytes (binance, kraken, yahoo, eodhd);
  **venue** = where trading happened (binance, kraken, xnas). raw is keyed
  by provider, normalized by venue.
- **Firm instrument IDs**: crypto `BASE-QUOTE` (`BTC-USDT`); shares
  `TICKER.MIC` (`NVDA.XNAS`). Provider symbols appear only in raw; the
  instrument master maps them, with validity dates (point-in-time).
- `.meta.json` per capture: provider, via (library), provider_symbol, kind,
  tf, request/endpoint, captured_at (null for legacy imports), sha256,
  bytes, rows, price_adjustment, licence, tag (`private`), compression
  (`none` | `zstd`: the data file is then `<name>.<fmt>.zst`; `sha256` and
  `bytes` are always the payload as received).
- Rows carry bar open and close time (UTC); `as_of` filters on close time.
  Rows carry `captured_at`.
- **Unadjusted prices only** in normalized; corporate actions in
  `reference/`; adjustment happens at query time as of the request
  (adjusted history is lookahead). Yahoo's adjusted series are raw-only.
- Corrections are new captures → new dataset version. No overwrite, no
  delete except an explicit purge tool. Delisted instruments stay.
- Tests use synthetic data generated in code. Tests that need the store
  skip with an `UNVERIFIED: ... data store absent` reason.

## core

- `base.py`: `FirmModel` (frozen, `extra="forbid"`), constrained types `Id`,
  `Reason`, `Sha256`, `CurrencyCode`, `Probability`.
- `risk_state.py`: `RiskState`, `Holding`: what execution tells risk when it
  asks for a decision (in core so execution needn't import the risk desk).
- `domain.py`: the SPEC components' interfaces: `StrategyCandidate`
  (+`StrategySpec`, `TrialRecord`), `ModelArtifact` (+`TrainingRecord`),
  `JudgeCall` (+questions/answers, labels checked), `OpportunityNote`,
  `Verdict` (+`CheckResult`), `OrderProposal`, `RiskDecision`,
  `OrderIntent`, `OrderUpdate`, `Fill`, `Notification`, `LedgerEvent`.
  Also the order lifecycle (`OrderStatus`, `ORDER_TRANSITIONS`,
  `can_transition`) and `build_intent`.
- Order path: `Verdict` → `OrderProposal` (`order.proposed`) →
  `RiskDecision` (`risk.decision`, names the proposal) → `build_intent()` →
  `OrderIntent` (`order.intent`) → adapter → `OrderUpdate` / `Fill`.
- `moved.py`: one writer per store. `mark_moved(root, to=, at=)` writes a
  `FIRM_MOVED` file (once); `refuse_if_moved(path)` raises `StoreMovedError`
  for any path below a marked root. Called by `Ledger.append`, the verifier
  state's `_append` and the data store's `write_once`, so a copy left on the
  old machine can be read but never written (`firm state mark-moved`).
- `config.py`: `JurisdictionProfile` (+`VenueStatus`), `MarketProfile`,
  `RiskProfile`, `FirmConfig`, `load_config(root, jurisdiction, markets,
  risk="default")`. Raises `ConfigError`. No clock access.
- `messages/`: `Subject`, `Service`, `PUBLISHERS` (exactly one owner per
  subject), `PAYLOADS`, `SCHEMA_VERSIONS`, `Envelope`, `wrap()`. Alerts are
  `alert.<level>.<service>`; the notifier subscribes to `alert.>` and
  `digest.>` and fans out to connectors (Telegram first).

Gotchas:
- pydantic wraps validator exceptions: a forbidden sender surfaces as
  `ValidationError` with "permission denied", not a custom exception.
- `OrderIntent` validates price fields against `order_type` (limit needs
  `limit_price`, stop needs `stop_price`, market neither).
- `Verdict.outcome` must agree with its checks or construction fails.
- `LedgerEvent.prev_hash` is `None` only at `sequence == 0`. The hashing
  function itself comes with the ledger in M2.
- `Notification` has no recipient field on purpose (firm rule 10).
- Never construct `OrderIntent` directly outside tests; use `build_intent`.
  (An invariant test enforcing this lands with the execution desk, M2.)
- YAML dates (`as_of: 2026-11-15`) are parsed by PyYAML into `date`.

## data (milestone 1)

- `store.py`: `data_root()`, path rules (`partition`, `path_value`,
  `stamp`), `write_once` (atomic, refuses different bytes), raw captures
  (`write_capture`, `iter_captures`, `CaptureMeta`).
- `providers/`: one contract (`base.Provider`) and a registry
  (`providers.get(name)`, `available()`). A provider declares its kinds,
  timeframes, page size, politeness interval, licence and raw price
  adjustment; turns a request into a plan of URLs (`bar_requests`, cursor-paged
  `trade_request`/`next_trade_cursor`); and parses bytes into canonical rows,
  closed bars only, unadjusted. Built in: `kraken`, `coinbase`, `binance`
  (data-api.binance.vision), `yahoo` (unofficial; undoes split adjustment
  with the split events in the same response). No I/O inside providers.
  To add one: a module that `register()`s an instance, imported in
  `providers/__init__.py`, plus tests with synthetic payloads in its format.
- `fetch.py`: the only network code. `http_get` (retries transient errors
  only), `Fetcher(root, transport, clock, sleep)` runs a provider's plan and
  stores each response as a capture; `ensure_instrument` creates/extends the
  instrument record. Transport, clock and sleep are injectable for tests.
- `update.py`: what the store holds and bringing it current.
  `stored_series(root)` groups bar captures per provider/symbol/tf and
  reads each one's reach with the provider's own parser (closed bars only;
  legacy and malformed captures are skipped, not parsed). `fetch_series`
  (first download, shared with `scripts/download_data.py`),
  `plan_update`/`update_series` (from `OVERLAP_BARS` = 2 bars before the
  last stored close to now; no request if the next bar hasn't closed; only
  all-`api` series), `build_series` (normalise + freeze one series),
  `gaps` (missing bars on a fixed grid). CLI: `control/data_cli.py`
  (`firm data list|fetch|update`; `_fetcher`/`_now` are the test seams).
- `warehouse.py` (2026-12-24): `import_series` reads one series of the
  FinancialData warehouse (`FdataWarehouse`, through `fdata.access`; `fdata`
  is imported lazily and installed by hand, see COMMANDS) and writes it as one
  capture: provider `financialdata`, symbol `<source>.<symbol>`, method
  `warehouse`, with provenance, status and failed checks in its sidecar. Tests
  use a `Warehouse` fake (`tests/warehouse_fakes.py`). Gotchas: the provider
  is a `snapshot` (only the latest capture is normalised) and not
  `downloadable`; alignment is the source's (`alignment_of`); `check_usable`
  refuses a split inside the bars; corporate actions stay in the capture,
  nothing consumes them yet.
- Where bars come from is `config/data/source.yaml` (`load_bar_source`,
  2026-12-26). With `warehouse`, `firm data fetch`, the dashboard's download and
  `scripts/download_data.py` refuse (`warehouse.refuse_download`), and
  `run_update` imports `warehouse` series again (`reimport`, which takes venue,
  asset class and quote from the instrument record) and never downloads. The
  paper run's `RestBars` doesn't read this setting: it needs each bar at its
  close, so it still asks its venue and stores those captures as `api`.
- "Real data" is `store.REAL_CAPTURE_METHODS` (`api`, `warehouse`): the
  deployment gate, the promotion gate and the research floor all use it.
- `compact.py` (2026-12-21): `compress_captures(root, kind=, provider=,
  dry_run=)` stores older captures zstd-compressed (pyarrow's codec, level
  10, deterministic): payload checked, `.zst` written once and read back,
  sidecar replaced (`compression: zstd`; `sha256`/`bytes` stay the
  payload's), old file deleted. The only rewrite in `raw/`, and the payload
  never changes. `Capture.read()` decompresses; live feeds write `zstd`.
- `retention.py` (2026-12-21): `purge_live_trades(root, rule, now=,
  dry_run=)` deletes stream-provider trade captures older than
  `live_trades_keep_days`, except those whose `sha256[:8]` appears in a
  dataset's trade files (`cited_captures`); writes
  `purges/purge-<stamp>.json` (write once) before deleting. Bars and REST
  captures are never touched. Daily on the DGX via
  `deploy/systemd/firm-data-retention.timer`.
- `reference.py`: `InstrumentRecord` (firm ID, provider symbols, listed /
  delisted, `status(as_of)`), versioned files, `resolve(provider, symbol)`.
- `normalize.py`: captures → Parquet (`BAR_SCHEMA`, `TRADE_SCHEMA`), merge
  overlapping captures, count revisions. `NORMALIZER_VERSION` is part of
  every dataset version: bump it when output bytes change. Version 4
  (2026-12-22): every bar carries `known_at_ns` = close + the knowledge margin
  of `config/data/knowledge.yaml` for its provider and asset class
  (`normalize_bars(..., knowledge=)`); each file records `knowledge_rule` and
  `margin_s`. Without `knowledge` the margin is 0 and no rule is recorded.
  `firm data build-dataset | fetch | update` pass the repo's rule, under which
  the firm's own downloads stay at 0.
- `resample.py`: `derive_bars(root, files, to_tf)` builds coarser bars on the
  canonical grid (complete buckets only, `derived_from` set, UTC-aligned
  sources only); `aggregate()` is the pure core. A derived bar is known when
  its last source bar is (same margin, same rule).
- `dataset.py`: `build_dataset` → `ds-<sha12>.json`; `open_dataset` (verifies
  checksums) → `Dataset.bars/trades/universe` with `as_of` (`bars(...,
  derived_from=None)` reads native bars; name the source tf for derived
  ones); `Dataset.alignment(venue, instrument, tf)`;
  `Dataset.capped(hidden_from)` → `CappedDataset` raising
  `HiddenPeriodError` (the research view). `as_of` filters bars on
  `known_at_ns` (files from before normaliser 4 have no column and read as
  known at their close). `Dataset.margin_seconds()`: the one margin of all its
  bar files, or `StoreError` when they disagree; the verifier, the research
  view and backfill call it before counting anything, so a mixed dataset is
  refused, never half-charged.
- `streams/` (milestone 2): live data. `base.StreamProvider` (URL, subscribe
  messages, `parse(message)` → `(symbol, TradeRow)` with the TAKER's side,
  `parse_capture` for stored captures; no I/O) and a registry. Built in:
  `kraken_ws` (v2 trade channel), `coinbase_ws` (`matches`; its side is the
  maker's), `binance_ws` (aggTrade on data-stream.binance.vision; `m` true =
  taker sold). `feed.Feed(provider, symbols, root=, sink=, on_trade=,
  on_gap=, connect=, clock=, sleep=)` connects, resubscribes with backoff
  (1, 2, 4 … 60 s), de-duplicates replayed trades by ID, writes one raw
  capture per symbol every `flush_interval` (JSON lines `{received_at,
  message}`, `via: websockets`), and emits `FEED_STATUS` events (connected /
  disconnected / stale / fresh, on change only). `check()` reports staleness
  (`stale_after_seconds` in the market profile). A refused subscription
  (`StreamError`) stops the feed; garbage is logged, not fatal.
  `bars.BarBuilder(tf, started_ns=)` makes closed bars from trades: emitted
  only once their period is over, only if watched start to end (bars begun
  before the stream joined or across a disconnect, via `mark_gap`, are
  dropped and counted), late trades dropped, no invented bars.
  `normalize_trades` reads stream captures like REST ones; the instrument
  record needs the stream's symbol (`provider_symbols: {kraken_ws: BTC/USD}`).
- `quality.py`: `implausible_bars(bars, rule)`: a bar is implausible when any
  price is more than `max_price_ratio` x away from the last ACCEPTED close, or
  its volume more than `max_volume_ratio` x the highest of the last
  `volume_lookback_bars` accepted bars
  (point-in-time; a bad bar is never a reference). `normalize_bars(...,
  quality=)` leaves them out and lists them in `NormalizedFile.quarantined`
  with `quality_rule`; `firm data build-dataset` applies
  `config/data/quality.yaml` and prints each one. Normaliser version 3.
  With `drop_no_trade_bars`, crypto bars with zero volume are left out too
  (counted in `NormalizedFile.no_trade`, normaliser 5): they are gaps, not
  implausible, so the verifier doesn't refuse older datasets holding them.
  A derived bar needs all its finer bars, so a gap drops the derived bar.
- `synthetic.py`: deterministic synthetic bars and trades in provider
  formats; `seed_store` / `seed_trades` write an instrument + overlapping
  captures. Tests use only this.

Gotchas: alignment is per provider (`Provider.day_boundary`, `week_start`)
and checked by the normaliser; `firm.core.timeframes` holds the grid helpers.
Capture names hash payload + request (identical bytes from two
requests in the same second must not collide); the meta's `sha256` is the
payload's own checksum. DuckDB queries take bound parameters (`$files`, `$as_of`); timestamps
are int64 ns until the reader converts them; `as_of` must be timezone-aware.

## verify (milestone 1)

- Checks run in order: `data_quality` first (the runner applies the rule to
  the window; any implausible bar → every check NOT_RUN, UNVERIFIED, and the
  runner records NO trial), then the five checks below. Reports state the
  rule and how many bars the normaliser quarantined.

- `strategy.py`: the `Strategy` protocol (`name`, `default_params`,
  `signals(bars, params)` → target in [0, 1]) and `load_strategy(path, cls,
  sandbox=Policy | None, private_root=...)`: with a policy it starts a
  `SandboxedStrategy` on the exact bytes it hashed, otherwise it imports the
  file, and it refuses (`SandboxRequired`) a file under the private store
  without a sandbox. `sandbox_policy(path, data_root=, hidden=, force=)`
  decides: always for the private store, else only on `--sandbox`; it
  hides the data store, state and repo. `LoadedStrategy.close()` stops the
  worker; the runner, the paper run and replay call it in `finally`.
- Sandbox failures (`SandboxError`) pass through every check's own error
  handling (`lookahead`, `sensitivity` re-raise it) to `verify()`, which
  keeps the results so far, marks the rest NOT_RUN ("sandbox failed") and
  forces UNVERIFIED, even over a FAILED check. A sandbox that can't start
  raises before anything is judged or counted (CLI: exit 2).
- The OOS check records its opening trial as soon as the vault grants the
  first opening, before computing signals: if that then fails, a retry is a
  replay (which seals but never records a trial), so the trial would be
  lost otherwise.
- `backtest.py`: `run_backtest` (decide at close, fill at next open,
  cost per unit traded; `position=` scales a target of 1 to that share of
  equity), `metrics`, `SignalError`. The verifier sizes at
  `config/verify/*.yaml` `sizing.position_pct` (20, the risk profile's
  per-instrument cap; a test keeps them equal) and records it in the report
  as `sizing`. Sharpe-based checks are unchanged by the size; returns,
  drawdowns and exposure are not. `delay=FillDelay(margin_s, bar_s,
  lookback)` (data with a knowledge margin): each unit traded also pays
  `delay_costs`, sqrt(2/pi) x sigma x sqrt(margin / bar length), sigma the
  std of the last `fills.vol_lookback_bars` close-to-close returns known at
  the decision; scaled by the cost check's multiplier (0 for gross). The
  verifier builds it with `verifier.fill_delay_for` (None for margin 0, so
  margin-0 reports keep their bytes); a margin enters the OOS config key and
  the report (`data.knowledge_margin_s`, `costs.margin_cost`). `firm paper
  replay` refuses margin datasets for now (the simulator fills at the open
  with no margin cost, so the two sides would differ by design).
- `stats.py`: `deflated_sharpe`, `expected_max_sharpe`, `probabilistic_sharpe`,
  `rescale_sharpe(sr, from_periods, to_periods)` (per-bar Sharpe on another
  bar frequency: x sqrt(from / to)).
- Trial Sharpes on one scale (2026-11-19): each manual trial records
  `periods_per_year` next to `sharpe_per_bar`; the trial-count check calls
  `TrialRegistry.scaled_sharpes(candidate_ppy, ctx.trial_periods)` so the
  variance is taken on the candidate's bar frequency. Older trials get their
  scale from their dataset (`trial_scale.periods_from_dataset`: one bar
  timeframe in the manifest, `session` alignment = exchange calendar, else
  24x7); unknown ones are left out of the variance, still counted in n, and
  reported (`trial_sharpes_unscaled`, plus `scale_periods_per_year`).
- Buy and hold (2026-12-14, `checks/benchmark.py`, NAME `buy_and_hold`): with
  a `benchmark` block in the verifier config, the in-sample net Sharpe must be
  strictly above holding the instrument (all-1 targets through `run_backtest`,
  same bars, sizing and costs) plus `min_excess_sharpe`. Runs after cost
  realism; `verifier.in_sample_checks(config)` leaves it out when the block is
  absent (older configs judge as before).
- Effective trials (2026-12-13, `effective.py`): with `trials.effective` in
  the verifier config, the trial-count check clusters the trials by the
  correlation of their returns (`correlation_matrix`: same bar frequency,
  shared close times, at least `min_overlap_bars`; else NaN = unlinked;
  `complete_linkage`: deterministic, ties by trial ID) and compares the
  candidate with `effective_benchmark` (best of the clusters + best of the
  largest cluster's variants). Raw-count numbers stay in the report
  (`raw_*`, `n_trials_raw`). Returns come from `TrialRegistry.attach_returns`
  / `returns()`: `trial_returns/<sha256>.json` (write-once) and the index
  `trial_returns.jsonl` (first line per trial counts; a file failing its hash
  is reported and the trial left alone). `record(trial, returns=...)` attaches
  them before counting, so the same backtest run again gives an older trial
  its returns. Gotcha: `scaled_sharpes` keeps every record (old behaviour);
  `scaled_sharpes_by_id` keys by canonical ID for the clusters.
- `backfill.py` (2026-12-14, `firm state backfill-returns`): returns for
  trials counted before they were kept. Re-runs every recorded trial of one
  strategy on the windows its recording path used (research view as of
  `recorded_at`; whole series / as of `recorded_at` / as of a stored report's
  end), on each bar series of its dataset; attaches only when the trial ID
  *and* the recorded Sharpe (1e-10) match. Never calls `record`: counts
  nothing. `TrialRegistry.canonical(id)` follows aliases.
- `state.py`: `state_root()`, `TrialRegistry` (counts canonical IDs; legacy
  IDs linked via `trial_aliases.jsonl`), `OosVault` (JSON lines; `alias`
  events link pre-content keys to content keys, and, with a `reason`, an
  opened candidate to the same candidate on cleaned bars; aliases resolve
  along whole chains (`resolve`), and a new link always starts at a chain's
  end, so each key is linked at most once;
  openings keyed by `oos_scope(strategy, instruments, tf)`, seals per
  `config_key`; `opening_trial_id()` for openings counted as trials),
  `STATE_SCHEMA_VERSION` (stamped in `STATE_VERSION` on first write; other
  versions are refused), `state_summary()`. New first openings record
  `hidden_from` (their first hidden bar); `opening(strategy, scope)` returns it
  (None for older openings, all fraction splits). Asset boundaries live in
  their own log, `oos_boundaries.jsonl` (`record_boundary` only ever moves a
  key earlier; `boundaries()` is the earliest per key; mirrored to the ledger
  as OOS_VAULT events), so the openings log keeps exactly rule 4's events.
- `boundary.py` (2026-12-21): the hidden-period boundary per asset.
  `asset_of` (BTC-USD, BTC-USDT -> BTC; a share is itself), `boundary_keys`
  (`synthetic:<asset>` only for an all-synthetic dataset; mixed or unknown
  counts as real, which only hides more), `hidden_split` (an opened scope keeps
  its split; else the fraction split moved earlier to the earliest boundary),
  `seed_candidates` for `firm state seed-boundaries` (from reports whose hidden
  period was opened and from openings that recorded `hidden_from`; a dataset no
  longer in the store is listed, never guessed). Used by `verify()` (through
  `resolve_split`), the runner (the trial's in-sample split must be the same)
  and the research view. The report's `data.boundary` holds only what a replay
  reproduces: the keys and whether the split moved.
- `context.py`: `VerifyContext` (frozen inputs, cached in-sample backtests).
- `checks/`: `lookahead`, `costs`, `sensitivity`, `trials`, `oos`; each
  exposes `NAME` and `run(ctx)`.
- `verifier.py`: `verify(...)` → `VerificationResult(verdict, report)`;
  `bars_fingerprint` and `candidate_key` (code + params + bars content);
  `legacy_candidate_key` only to recognise pre-2026-11-16 vault entries;
  `EXIT_CODES`; `cost_bps` (taker fee of the venue's schedule + half spread +
  slippage); `split_in_sample`. The report's `costs` block names the fee
  schedule, its source and date.
- `research.py` (M3, R4): `ResearchBacktester(strategy_path=, class_name=,
  experiment_id=, ...)`, a context manager holding one strategy (sandboxed
  for the private store) for many `run(params)` calls, i.e. a parameter
  search. Researchers can't backtest themselves (their code is sandboxed,
  without the data store), so this is the only backtest they get:
  - reads the research view only: `hidden_from` is where the verifier's
    hidden period starts on the dataset as of now (last `oos.fraction`),
    read through `Dataset.capped` with `as_of` just before it; with more
    data later the hidden period only moves later;
  - records the trial (its `experiment_id`, `sharpe_per_bar`,
    `periods_per_year`) in the `TrialRegistry`, so the ledger, **before**
    returning; a failed record returns nothing;
  - trial ID = code, params and bars, as for manual trials: the same
    backtest again isn't a new trial (`new_trial=False`);
  - implausible bars refuse the run, with no trial.
- `runner.py`: `verify_strategy_file(...)` wires files, config, dataset,
  trial recording and the verifier (used by the CLI and tests).
  `quarantine_equivalents(...)`: for each opening in the scope, rebuilds the
  bars it saw from the dataset it cited (up to its hidden period's end; they
  must hash to the opened key) and drops the bars today's quality rule finds
  implausible; if that equals the bars read now, the opening is the same
  candidate: the vault links it (`equivalent_keys`) and its trial is linked
  too, so the count doesn't grow. A longer window is a different candidate:
  pass `firm verify --as-of <end of the opening>`. A missing old dataset
  proves nothing (refused as before).

Gotchas: the in-sample frame is everything before the hidden period and is
all the lookahead/cost/sensitivity/trial checks ever see; only `checks/oos`
touches the tail, after the vault allows it. Changing anything that alters
report bytes (rounding, keys) changes every verdict ID.

## ledger (milestone 2)

- `store.py`: `Ledger(path)`: SQLite WAL, `append(type, reason, payload,
  event_id=)` (idempotent on event_id), `read(from_sequence)`, `head()`,
  `count()`, `verify_chain()` → `ChainReport`. Triggers refuse UPDATE and
  DELETE; each hash covers content + previous hash.
- `writer.py`: `LedgerWriter`: the single writer; producers `await submit()`.
- `sink.py`: `LedgerSink` (an `EventSink` writing to a ledger),
  `ledger_path(state)`, `state_history(state)` for the one-off import.
- `journal.py`: the trade journal. `trades_from_ledger(ledger)` walks the
  ledger once: proposals and intents are indexed, and each fill is traced
  fill -> intent -> proposal (a missing link raises `JournalError`, as does a
  sell larger than the holding or a fee not in the quote currency). A trade
  is one round trip per (venue, instrument): it opens on the buy from flat and
  closes when sells bring it back to flat; every fill in between belongs to it.
  Prices are quantity-weighted; slippage is in bps against the proposal's
  `reference_price`, positive when it cost us. `build_journal` writes a new
  DuckDB file (`trades` + `journal_meta`) and `os.replace`s it in: never
  edited. Each row has `ledger_sequence` / `ledger_hash`. `export_journal`
  filters on decision time ([from, to)), CSV or Parquet. Fields not yet
  known are NULL (see TODO "Journal follow-ups"). Gotcha: fetching a
  TIMESTAMPTZ into Python needs `pytz`, which we don't depend on; format
  timestamps in SQL (`strftime`) or export instead.

Desks emit through `firm.core.events.EventSink` (`NULL_SINK` by default); the
composition root (`firm.control`) wires the ledger. Use deterministic event
IDs for facts that can be emitted twice.

## risk (milestone 2)

- `desk.py`: `RiskDesk(profile, sink)`. `decide(verdict, proposal, state)`
  → `RiskDecision` (see the module doc for the order of checks);
  `halted(market)`, `command(owner_cmd)` (KILL / RESUME), `resume()`,
  `heartbeat(now)`. `RiskState` (equity, peak, day-start equity, holdings,
  market P&L and peaks, FX to GBP) and `Holding` are its inputs.
- Limits come only from `RiskProfile` (frozen); the desk has no setter.
- A kill switch (owner KILL or a drawdown trip) rejects every buy until the
  owner's RESUME, but a sell still goes through, capped at what is held: it
  can only reduce exposure. It still needs its passing verdict.

- `service.py` (F3): `RiskService(desk, client, verdicts=, state=,
  heartbeat_seconds=, max_age=)`, the desk on the bus. Reads
  `order.proposed` (consumer `risk-proposals`), answers each with
  `risk.decision`; computes its own `RiskState` at decision time (what
  execution saw is not trusted); an unknown verdict or no state is a
  recorded reject; a proposal older than `max_age` is not decided at all
  (execution gave up; deciding it on today's state could contradict the
  ledger). `run(stop)` publishes `risk.heartbeat`; message IDs carry a boot
  ID so a restarted desk's sequence 0 isn't a duplicate. A failing
  heartbeat publish is logged once per outage.

Gotchas: everything is valued in GBP via `state.fx_to_gbp`; a missing rate
rejects. Market drawdown is measured on that market's P&L below its peak,
as a % of current equity. `firm.core.heartbeat.HeartbeatMonitor` is the
execution-side check.

Strategy books (2026-12-14, paper service plan step 2): `Holding.verdict_id`
names the book holding it (None: a market account, H's) and
`RiskState.book_equity_gbp` gives each book's equity. For a proposal whose
verdict has a book, a buy gets one more cap, "book" (its equity minus its
holdings), and a sell is capped at that book's own holdings; a verdict
without a book sells only holdings that belong to no book. Every other limit
still sums all holdings. Both fields default empty, so a single paper run is
decided exactly as before. The paper service (step 3) fills them.
`execution/portfolio.py` (step 3b): a `MarketAccount` with `verdict_id` and
`allocation_pct` is a strategy's book; `risk_state` tags its holdings,
reports its equity in `book_equity_gbp`, measures its P&L against its own
allocation, and counts book allocations as allocated capital. Accounts
without a verdict are valued exactly as before.

## execution

- `adapter.py`: `VenueAdapter` ABC. Constructor runs the live-mode gate and
  checks the mode is in `capabilities().modes`. Methods (async): `submit`
  (idempotent on `client_order_id`), `cancel`, `order_status`, `open_orders`,
  `positions`, `balances`, `reconcile`, `instrument_rules`. Sync:
  `capabilities()`. Supporting types: `VenueMode`, `VenueCapabilities`,
  `RateLimitPolicy`, `InstrumentRules`, `Position`, `Balance`,
  `ReconciliationSnapshot`, `LiveTradingRefused`.
- `bus_risk.py` (F3): `BusRisk(client, timeout=, on_beat=)`, the risk desk
  as execution reaches it over the bus. `decide` publishes the proposal and
  waits for the `risk.decision` naming it; no answer (or the bus down)
  raises `RiskUnavailable` and the worker skips the bar with that reason:
  execution never invents a decision. Heartbeats go to `on_beat`
  (`HeartbeatMonitor.accept`: never raises, ignores replays, takes a
  restarted desk's lower sequence when its time is newer). The worker's
  `RiskDecider.decide` may return a decision or an awaitable of one.
- `runner.py` heartbeat watch: `watch_heartbeat(now)` each tick records
  `MARKET_STATUS heartbeat_lost` (once, after the monitor's timeout, also
  if risk was never heard) and `heartbeat_restored`; the notifier alerts on
  both. `risk_heartbeat=None` when heartbeats arrive on the bus.
- `simulator.py`: `PaperSimulator(mode, live_trading=, config=SimConfig)`,
  paper mode only. `on_market(MarketTrade | MarketBar)` drives fills and
  returns the updates/fills it caused; `fills()`, `history(client_order_id)`.
  Fill model in the module doc and DECISIONS.md.
- `ratelimit.py`: `TokenBucket(policy)`: `await acquire()` backs off when the
  venue's rate limit is reached.
- `worker.py`: `MarketWorker(deployment, strategy, adapter, risk, risk_state,
  heartbeat, sink=, clock=)`. Inputs only: `on_bar(BarRow)` (decides),
  `on_market(MarketTrade | MarketBar)` (feeds the paper venue, records fills),
  `on_feed_status(stale)`, `on_heartbeat(beat)`; no method accepts an order.
  Per closed bar: halts (stale feed, lost heartbeat, no risk state) → target
  from `signals` over the last `lookback_bars` (NaN = flat) → size against
  the market account's equity with a cost buffer, lot-rounded, skip under
  the rebalance threshold, one working order at a time → `OrderProposal` →
  `risk.decide` → `build_intent(..., lot_size=)` → `adapter.submit`; each step
  a ledger event. IDs derive from (verdict, venue, instrument, bar close), so
  a replayed bar resubmits the same client order ID. `Deployment` requires a
  passing verdict for the same strategy; its `position_fraction` (from the
  report's `sizing`) is the share of equity a target of 1 asks for.
- `runner.py`: `MarketRunner` is one market's asyncio loop: `on_trade` (the
  feed callback) queues; `run(stop)` updates FX on the FX pair, closes bars
  BEFORE the closing trade reaches the venue (no fill on a trade the order
  saw), and ticks each second (risk heartbeat, staleness, bars closed by
  time). An exception records `MARKET_STATUS` and stops this market only,
  with no final tick.
- `portfolio.py`: `FxBook` (latest live price per pair; to GBP directly or
  through one other currency, e.g. USDT → USD → GBP; any link older than
  `max_age` means no rate), `MarketAccount`, `Portfolio.risk_state(now, accounts, fx)`
  → the `RiskState` risk reads (equity, peak, UTC day start, P&L per market vs
  its allocation; unallocated capital counts as GBP cash), or `None` when
  anything can't be valued. `starting_cash()` from the allocation.
- `deploy.py`: `verdict_for_deployment(report, code_sha256=, params=, venue=,
  instrument=, tf=, capture_methods=)`: the report must hash to its verdict
  ID, pass, match the code and params, the venue/instrument/tf, and rest only
  on `api` captures (`firm.data.dataset.capture_methods`).
  `position_fraction(report)`: the size the verdict was judged at (1 for
  reports from before 2026-11-18, which were judged fully invested).

To add a venue: implement `VenueAdapter`, register a factory in
`tests/conformance/conftest.py::ADAPTERS`, pass the suite (`/add-venue-adapter`).

## notify (milestone 2: minimal notifier)

- `telegram.py`: `TelegramNotifier(token, chat_id)`: `send(notification)`
  posts to the one owner chat (no recipient argument, firm rule 10);
  `chat_ids(token)` (getUpdates, the owner's one-off helper);
  `telegram_from_env(env)` -> notifier or None and why. Errors are rebuilt
  without the token (it sits in the API URL); the repr hides it.
- `alerts.py`: `alert_for(event_type, reason, payload, cfg)` (urgent: feed
  stale/disconnected, risk halt, market crash; action: run started/stopped,
  feed recovered); `AlertingSink` (an `EventSink`: records first, then
  queues; throttles the same urgent key to once per `throttle_seconds`; a
  recovery is sent only if its alert was); `Outbox` (async worker `run(stop)`,
  sends in a thread with retries, `drain()` at shutdown; every send is a
  `NOTIFICATION` ledger event with `delivered`, `attempts`,
  `latency_seconds`, `error`). A dead channel never raises into trading.
- `bus.py` (F3): `BusAlerts`, the `AlertQueue` the desks' `AlertingSink`
  feeds when the bus is on: publishes each alert on its desk's subject
  (`route`: a risk halt on `alert.urgent.risk` as risk; everything else as
  execution, urgent or action), in a background task; a publish that keeps
  failing is recorded as an undelivered `NOTIFICATION`. `NotifierService`
  reads `alert.>` (consumer `notifier-alerts`) into the `Outbox`; `settle`
  waits at shutdown for the last alerts. `AlertingSink.put(n, source)` passes
  the raising event type so alerts can be routed.
- Config: `config/notify.yaml` (`load_notify`). Secrets: `TELEGRAM_BOT_TOKEN`,
  `TELEGRAM_OWNER_CHAT_ID` from the environment; `firm.core.env` fills unset
  keys from `.env` at CLI start (`FIRM_DOTENV=0` turns it off; the tests do).
  Gotcha: `scripts/check_repo.py` flags `NAME_WITH_TOKEN = "<16+ chars>"`
  as a secret, even an environment variable's name.

## bus (milestone 2, phase F)

Schemas, subjects and who may publish what live in `core/messages/`
(`Envelope`, `PUBLISHERS`, `PAYLOADS`); `bus/` moves envelopes.

- `client.py`: `BusClient(transport, service)`, one per desk, bound to its
  identity. `publish(subject, payload, message_id=)` refuses a subject the
  service does not own and wraps the typed payload. `subscribe(pattern,
  consumer, handler)` decodes into a validated `Envelope`; a message that
  fails its schema, is forged (sender not the subject's owner) or arrives on
  another subject than it names is rejected (`rejected`, `on_reject`) and
  acknowledged, never handed over; a message ID already handled is skipped
  (bounded memory of IDs, per subscription); a handler that raises leaves it
  unacknowledged, so it comes again. Durable name: `<service>-<consumer>`.
- `memory.py`: `MemoryBus`, JetStream's semantics in one process (stream
  log, publish dedupe by ID, durable cursors, no ack on raise, `*`/`>`
  wildcards). Tests use it; no server, no socket.
- `nats.py`: `NatsBus.connect(cfg, user=, password=)` or
  `NatsBus.for_service(cfg, state, service)`: one file-backed stream
  (`FIRM`) holding exactly the firm's subjects, created or updated only by
  the admin (`ensure_stream`); publish with `Nats-Msg-Id` (server-side dedupe window, 2 minutes
  by default); durable push consumers with manual ack, `nak(delay)` on a
  failing handler. Imported only where a server is used.
- `auth.py` (F2): the server-side copy of the permission table. One NATS
  user per `Service`, allowed to publish exactly its own subjects plus the
  JetStream client calls on the firm's stream (stream info, create/look up
  consumers, ack); no service may create, update, delete or purge a stream.
  `firm-admin` manages the stream and publishes no firm subject. Every user
  receives only under its own inbox prefix, `_INBOX.<user>.>` (its JetStream
  deliveries and replies; `NatsBus.connect` sets the prefix).
  Passwords: random, generated once into `<state>/bus/credentials.json`
  (600), kept across runs, never printed; `login(state, service)`.
  `write_server_config` writes `<state>/bus/nats-server.conf` (JSON, 600).
- `server.py`: `start(cfg, state, log_file)` checks the config with
  `nats-server -t`, refuses a port already in use, starts the server, waits
  for it. CLI: `firm bus up` (foreground; SIGINT/SIGTERM stop the server
  too; creates or updates the stream as admin) and `firm bus status`.
  Config: `config/bus.yaml` (`load_bus`): host (loopback), port, stream,
  retention, duplicate window, redelivery delay, publish timeout. The
  stream is `deny_delete` and `deny_purge`.
- `consumers.py` (F3): `CONSUMERS`, every durable consumer declared once
  (name, service, filter, start `all`/`new`): `risk-proposals`,
  `execution-decisions`, `execution-heartbeat`, `notifier-alerts`. The admin
  creates them at `firm bus up` (`NatsBus.ensure_consumers`, existing ones
  untouched so they keep their position), each delivering to
  `_INBOX.<service>.c.<name>`. Services can only look up and acknowledge
  their own (`auth.client_api`) and bind with `subscribe_bind`; they cannot
  create a consumer. `BusClient.subscribe(name, handler)` refuses another
  service's consumer. To add a reader: declare it here, restart `firm bus up`.
- `scripts/bus_smoke.py`: starts a throwaway server exactly as `firm bus up`
  does (on a free port, temp state) and checks the client behaviour plus
  enforcement by the server: an agent login can't publish `order.intent`
  even raw, a service can't delete or purge the stream, a wrong password is
  refused. Run it after changing `bus/`. Needs `nats-server` (README).
- Logging: the same client error is logged at most once a minute;
  disconnects and reconnects once each (not on our own `close()`).
- Gotcha: a refused publish surfaces as a JetStream ack timeout (the server
  drops it and reports a permissions violation to the connection's error
  callback, which logs it). A wrong password reconnects until timed out.
- Gotcha: the client's ID memory is in-process; after a restart a durable
  consumer resumes after its last ack, and the ledger refuses an event ID
  twice, so a replay still can't make a desk act twice.

## research (milestone 3)

Being built in the order of `docs/plans/milestone-3.md`. So far:

- **Private strategy store** (`research/store.py`, R1). Agent-written
  strategies never go in git: `save_strategy(root, dossier, code, stem=)`
  writes `<data root>/research/strategies/<dossier>/<stem>-<sha12>.py` once,
  named by content, so a changed strategy is a new file and a new
  candidate. Dossier IDs and stems are plain names (letters, digits, `-`,
  `_`), so nothing can write outside the store. `firm verify` and
  `firm paper run` take a path there like any other `PATH:CLASS`, and the
  verdict report cites the code's SHA-256 and file name, never its text or
  folder.
- `scripts/check_repo.py` refuses strategy code (a `def signals(` method in
  a `.py` or `.ipynb` file) anywhere except `examples/strategies/`, `src/`
  and `tests/`.
- Code in the store runs only in the sandbox (see `sandbox` and
  `verify/strategy.py`): loading it in-process is refused.
- Backtests during research go through the verification desk
  (`verify/research.py`), which counts each one as a trial (R4).
- **Config** (`config/research.yaml`, `core.config.load_research_config`, M1):
  `researchers` (running at once), per-dossier `budgets` (trials,
  wall-clock hours, tokens, cloud spend) and the `promotion` gate (max
  paper strategies, max correlation, paper allocation %). Strict; refuses a
  dossier cloud budget above models.yaml's monthly cloud budget, and a gate
  whose strategies together would exceed 100% of paper capital. Read by
  deterministic code only; agent code (sandboxed) can't read `config/`.
- **Dossiers** (`research/dossier.py`, M1): `DossierStore(data_root, sink=,
  clock=)` keeps one append-only log per dossier,
  `<data root>/research/dossiers/<id>.jsonl`; `get()` folds it into a
  `Dossier` (brief, market, instruments, timeframes, the budget given at
  opening, hypothesis and rationale, code by hash, trial IDs, submitted
  candidate, verdicts, notes, stage). Stages: draft → hypothesis → research
  → submitted → passed | failed (final) | research (unverified); any open
  stage → closed. No code or trial before the hypothesis; the hypothesis
  can be revised until the first trial, never after. Every stage change is
  a DOSSIER ledger event (IDs, stages, reason), never the hypothesis,
  rationale or notes. Also: `pause` / `resume` (not stages: a paused
  dossier keeps its stage), `rebrief` (drafts only), `log_work` (seconds
  charged), `redirected_from`. `FloorBriefs`: the owner's standing brief for
  every researcher, `research/floor_briefs.jsonl`, last one counts.
- **Manager** (`research/manager.py`, M2): `ResearchManager(config, store,
  backtest=, verify=, model_usage=)`. `queue()` = open, unpaused dossiers by
  age; `running()` = the first `researchers`; `waiting()` = the rest.
  `tick(researcher)` enforces budgets, gives each running dossier one step
  (time charged with `log_work`), enforces again. `over_budget`: hours
  (charged time), tokens and cloud spend (`model_usage(dossier_id)`, from the
  ledger's MODEL_CALL events with that `dossier_id`); the trial budget is
  checked by `ResearchTools.backtest` before each backtest (so a researcher
  can still submit after its last one). `redirect`: a draft gets the new
  brief; a started dossier is closed and a linked one opened.
  `ResearchTools` is all a researcher can touch: the dossier (read), the
  floor brief, `write_hypothesis`, `save_code` (its own folder in the
  private store), `backtest` / `submit_candidate` (only its own code, instruments and
  timeframes; through the injected verification desk), `note`, and (M4)
  `datasets(instrument, tf)`, `read_code(file)` (its own file, as bytes,
  never run), `think(messages)` (one model call through the injected gateway,
  charged to the dossier) and `async write_code(task)` (one Certo task, after
  the hypothesis). No budget or config is reachable from it. `atick` is
  `tick` for async researchers; a `GiveUp` from a step closes the dossier
  with its reason, like `BudgetSpent`.
- **Researcher agent** (`research/agent.py`, M4): `ModelResearcher(
  backtests=2, margin=0.25, code_attempts=2, ...)`, stateless: each step
  reads the dossier and does the next thing: hypothesis (model, JSON
  answer, checked) -> code (Certo task with the strategy contract
  `CONTRACT` and the brief, whose defaults become `default_params`; the file
  `strategy.py` must pass Certo's checks and hold exactly one class, read by
  regex, never imported) -> research backtests: first the strategy's own
  defaults (`default_params(code)`: `ast.literal_eval` of the class
  attribute, nothing run), then sets the model proposes from the code and
  the results so far; each result is a `trial {json}` note, which is how a
  restart knows them -> `submit_candidate` with the defaults, unless a
  variant's research Sharpe beats theirs by more than `margin` (then the
  best variant; without readable defaults, the best by Sharpe). Unreadable answers and failed code are noted and retried a
  bounded number of times, then `GiveUp`. Series (2026-12-14): `_menu` lists
  every instrument x timeframe of the brief that a dataset holds, each with
  its best dataset (`find_datasets`: clean versions first, i.e. every bar
  file went through the data-quality rule; then most rows; then version
  name). The model picks one in the hypothesis answer (`"series":
  "<instrument> <tf>"`); an unusable pick falls back to the first. The choice
  is a `series {json}` note, written once and read by every later step
  (`_where`), so the dataset can't change mid-dossier; a dossier from before
  this locks the first series at its next step ("locked late").
- **Methods library** (`research/methods.py` + `methods.yaml`, plan M5,
  2026-12-14): public, generic cards of published method families (family
  from `proposals.FAMILIES`, idea, how the firm can test it, pitfalls,
  references; `testable: false` cards say `why_not`), plus the out-of-scope
  families (must equal `proposals.OUT_OF_SCOPE`). Strict loader, cached.
  `search(query, k=3, testable_only=True)`: word overlap (lower case, 3+
  letters, stop words out, crude singular), name/family matches x3, ties by
  library order; deterministic. The researcher puts the top cards for the
  brief in the hypothesis prompt (`agent._methods`). Gotcha: quote YAML
  references that contain ": ".
- **Brief proposals** (`research/proposals.py`): ideas from the senior
  quant (a Claude Code subagent, `.claude/agents/senior-quant.md`, with web
  tools only, outside the firm). `parse_proposal(yaml, markets=)` is strict
  (`BriefProposal`: unknown keys, out-of-scope families, unknown timeframes
  or markets refused, at least one dated source). `ProposalStore(data_root)`:
  `<data root>/research/proposals/<id>.jsonl`, append-only (proposed ->
  approved | rejected); the same content twice is one proposal (sha256).
  Approving opens a dossier with `as_brief()` as its brief.
  `context_pack(...)`: the senior quant's whole view (firm limits, market
  costs, real series without versions, past proposals; `outcomes()` only on
  request: stage, verdict outcome, names of checks not passed, read from
  `<state>/reports/`). `firm research proposals ...` in `research_cli.py`;
  `context --outcomes` records the cloud egress as an OWNER_COMMAND. Approve and reject go through
  `control.research.approve_proposal` / `reject_proposal` (CLI and the
  dashboard's `/api/proposals/...`, `via` cli or dashboard); the page's
  Proposals panel and drawer are in `web/js/research.js`.
- **Certo projects** (`research/certo_projects.py`): `prepare_project(
  workspace, project)` makes `<workspace>/<project>` with a `.venv` whose
  `firm_packages.pth` points at the firm's site-packages (Certo uses an
  existing `.venv` as it is, so nothing is downloaded) and a `pytest.ini`
  (pytest's root stays inside the project). Idempotent.
- **Wiring** (`control/research.py`): `verification_desk(...)` returns the
  `backtest` (a `ResearchBacktester` with `experiment_id` = the dossier ID)
  and `verify` (`verify_strategy_file`, report written to
  `<state>/reports/`) the manager needs, since research can't import the
  verifier; `ledger_model_usage(ledger)`. `certo_server(config_root=,
  data_root=, state_root=, sink=)` is the only way the firm starts Certo: it
  reads the launcher's settings (`certo_settings`: `private/certo-mcp.env`,
  then the environment), finds Certo's install (two levels above its
  executable) and the model's port, and returns a `CertoServer` whose
  command is `firm.sandbox.certo.certo_command(...)` around
  `scripts/certo-mcp`, on the research role's model. With `FIRM_CERTO_SSH` set it
  runs Certo on another machine instead (`control/certo_host.py`): the
  command is `ssh -T -o BatchMode=yes <host> serve`, and `server.host` is an
  `SshCertoHost` (`prepare` there, `collect` = `fetch` a tar back, extracted
  with tarfile's `data` filter); otherwise a `LocalCertoHost`. The other
  machine runs `scripts/certo-host` as the SSH key's forced command
  (`host_main`: `serve | prepare <p> | fetch <p>` from `SSH_ORIGINAL_COMMAND`,
  anything else exits 2); `serve` builds the sandboxed launcher
  (`certo_launch`) and runs it through `firm.models.certo.serve_stdio` (lock,
  stdio passed through): only `firm.models` starts Certo (rule 8). `model_gateway(
  config_root, ledger)`: the egress gate with Ollama at `LOCAL_LLM_HOST_BACK` (or
  the launcher's `CERTO_LLM_BASE_URL`). `ResearchSession` (async context
  manager): the manager wired with all of it plus `real_datasets` (only
  versions built entirely from `api` captures; `real_data_only=False` for
  scratch demos falls back to `find_datasets`); its
  `code(dossier_id, task)` prepares the project, runs one Certo task and
  returns `CodeResult(verdict, passed, strategy.py bytes, note)`. `control/research_cli.py`: the
  `firm research` commands; each change is an OWNER_COMMAND event. Only
  `floor` runs researchers: `control/floor.py` `FloorRun(manager,
  researcher, log)` calls `manager.atick` until `running()` is empty (or
  polls with `wait`), re-reading the dossier store each tick so owner
  pause/close/redirect apply at the next one; a raising tick is logged and
  retried after `poll_seconds × n` (max 600 s), and `max_errors` in a row
  return 1; changes of stage, trials, code, verdict and the last note are
  logged by diffing snapshots. `floor_lock(state)` (flock on
  `<state>/research-floor.lock`) allows one floor; SIGTERM becomes an
  interrupt (exit 130). Gotcha: never name a method `submit`
  outside order submission: rule 1's invariant test treats every `.submit(`
  call in `src/` as an order (dossiers use `record_submission`).
- **Deployments** (`control/deployments.py`, paper service step 3a):
  `deployments(ledger, state=, data_root=, examples=None)` -> (specs, [(verdict,
  why not)]): `paper_strategies` (promoted, not vetoed) with the latest
  promoted PROMOTION payload (venue, instrument, timeframe, parameters, code
  hash, allocation), the market from the report's `costs.market`, the file
  found by its SHA-256 among `<data root>/research/strategies/*/*-<sha12>.py`
  (then `examples`), the class by `research.agent.class_name` (regex, never
  imported). One instrument per deployment.
- **Code sanity** (2026-12-14, `control/research.py` `code_sanity`): after a
  verified Certo run, `ResearchSession.code` runs the strategy (sandboxed,
  default params) on `SANITY_BARS` (3,000) synthetic bars of the dossier's
  locked timeframe; a constant target, an exception, or a failure to load
  (a disallowed import, a syntax error) returns
  `CodeResult("sanity_failed", False, None, why)`, a failed attempt. Only a
  `SandboxError` or `SandboxRequired` propagates. No real data, so no trial.
  The research CONTRACT lists the sandbox's allowed imports
  (`sandbox.policy.DEFAULT_IMPORTS`).
- **Fast model, Ollama fallback** (2026-12-18): `ModelRef.fallback` (one
  level) and `certo_model` (the name in Certo's models file). `CertoModel`
  (provider, model, certo name, effort) is what `CertoServer` names:
  `primary`, `fallback`, `current`; `use_fallback()` / `use_primary()`;
  Certo before 0.2.7 drops a named model for a plain one (a "skipped"
  MODEL_CALL). `models.certo.model_failed(status)`: state `error`, or
  finished with no verdict or `stuck`. `ResearchSession.code` probes
  (`server.probe`, set by `certo_server` from `LOCAL_LLM_HOST`), runs
  `_attempt` (task + resumes), retries once on the fallback after a model
  failure or a `CertoError`, then goes back to the primary.
  `ModelGateway.chat` with no explicit target tries the role's model then its
  fallback (an `openai_local` with no adapter counts as unavailable; an
  egress refusal raises). `models.openai_local`: the adapter
  (`/chat/completions`, `reasoning_effort`) and `answers()` (the probe).
  `sandbox.certo`: `CertoSandbox.extra_models` from
  `FIRM_CERTO_EXTRA_MODEL_URLS`: one Seatbelt port each, one relay pair each
  on Linux (`inside_relays` chains them; sockets `model-<port>.sock`).
- **Certo's effort and retries** (2026-12-14): `CertoServer.reasoning_effort`
  (set by `certo_server` from the research role's `reasoning_effort` in
  `config/models.yaml`) goes with every `run_task` and `run_resume`; "minimal"
  reaches Ollama as `think: false` through LiteLLM. `ResearchSession.code`
  resumes a `budget_exhausted` run up to `certo_resumes` times (default 2,
  `RESUME_INSTRUCTION`) before returning; the researcher has 3 code attempts.
- **Paper service** (`control/paper_service.py`, `firm paper serve`, step 3c):
  `Supervisor(build, sink, market_allocation_pct)`: `reconcile(specs)` each
  poll: failed tasks stopped first (not restarted until the service is), specs
  gone (vetoed) retired via `worker.retire()` then stopped when
  `await worker.done()`, new specs started in order if the market's strategy
  allocations stay within its `paper_allocation_pct`, else refused once.
  MARKET_STATUS kinds: `deployment_started`, `refused`, `retiring`,
  `deployment_stopped`. `PaperService`: desks in-process (one `RiskDesk`,
  kill switches restored), FX feeds shared, `Portfolio(allocations_pct={})`
  over every worker's book account; per deployment `_deployment`: the
  deployment gate, venue rules, `paper_book` or `open_book` (waits up to 2
  min for FX), simulator with the book's balances, `MarketWorker` with
  `book_allocation_pct`, REST bars, trade `Feed`, `MarketRunner`. Gotcha:
  not on the bus while H's `firm paper run` uses it (a second risk consumer
  would take H's proposals).
- **Paper books** (`control/books.py`, 2026-12-14, paper service plan step 1):
  a strategy in the paper service trades from its own book, a MARKET_STATUS
  `paper_book_opened` event (event ID `paper-book:<verdict>`, once: `open_book`
  returns the first opening on a restart) with its allocation, balances and
  FX. `paper_book(ledger, verdict)` = that opening + every FILL with its
  verdict ID (fills already carry it). `paper_account` (the market-level
  account of one `firm paper run`, H's) leaves out every fill of a verdict
  with a book, so a verdict trades from one or the other, never both;
  `paper_status` shows `books` next to `accounts`. Not wired into a run yet
  (step 3, the service).
- **Promotion gate** (`control/promotion.py`, 2026-12-14, plan M6 part 1):
  `decide_promotion(...)` is the pure decision (passing verdict only; held
  unless real data, not already in paper, fewer than `max_paper_strategies`,
  returns known and `verify.effective.correlation` with each paper strategy
  known and <= `max_correlation`; across bar frequencies the finer series is
  compounded onto the coarser bars). `run_gate(verdict_id, ...)` loads the
  stored report (refused unless it hashes to its ID), the candidate's stored
  in-sample returns (its trial's `trial_returns`), `capture_methods`, and
  emits a PROMOTION event (outcome, reasons, correlations, allocation, where,
  parameters, code hash). `paper_strategies(ledger)` = promoted minus
  OWNER_COMMAND `veto_promotion`; `veto(...)` refuses a verdict not in paper.
  It lives in `control` because it reads the verifier's state (rule 4's
  invariant: only `verify` and `control` import `firm.verify`).
  `verification_desk(promote=...)` calls it after every pass; a gate that
  raises becomes a held PROMOTION event and the verdict stands.
  `ResearchSession(notifier=...)` wraps the gate's sink in an `AlertingSink`
  with its own `Outbox` (drained at exit), so the owner hears each decision
  (`alert_for`: PROMOTION -> ACTION). Starting the promoted strategy's paper
  run is still by hand (`firm paper run`) until the paper service hosts
  several deployments (M6 part 2).

## sandbox (milestone 3, R2; Certo: M4)

`certo.py`: the sandbox Certo's MCP server runs in. `seatbelt_profile(box)`
builds the profile from a `CertoSandbox` (workspace, private tmp, model
port, hidden roots, readable and writable extras): `(allow default)`, all
network denied but outbound to `*:<model port>` and the mDNS socket, writes
only to the workspace, tmp, `/dev/null|tty|fd`, the pty devices and the
extras, reads of the home folder and the hidden roots denied except the
readable ones, plus `literal` (names only) for each folder from the
workspace up to home (Certo lists them). `certo_command(box, launcher)`
writes the profile into tmp and returns the `sandbox-exec` argv (with
`TMPDIR` set to tmp) on macOS. On Linux with working bubblewrap
(`policy.detect()`) it writes the box as JSON into tmp and returns
`python -m firm.sandbox.certo <box.json> -- <launcher>`; that wrapper starts
the outside relay (`<tmp>/model.sock` -> `model_host:model_port`, a thread),
then runs `bubblewrap_args(box)` + the inside relay
(`python -I -m firm.sandbox.relay --listen tcp:127.0.0.1:<port> --to
unix:<sock> -- <launcher>`: it binds, forks the relay off stdio, and execs
the launcher), with `FIRM_CERTO_MODEL_URL` pointing the launcher at the
inside relay. `bubblewrap_args`: `--unshare-all` (no network but loopback),
`/` read-only, home and the hidden roots as empty tmpfs (shortest first),
the readable extras read-only and the writable ones, workspace and tmp
read-write on top, the symlinks met on the way to each interpreter
(`_links`: uv's `cpython-3.14-...` -> `cpython-3.14.7-...` sits in the
hidden home) recreated, then the hidden roots remounted read-only. The
socket path must stay under ~100 bytes (tmp comes from `mkdtemp` in
`/tmp`). Anywhere else, or with no working sandbox, `CertoSandboxError`
(fail closed). `relay.py`: `relay(listen, target)` forwards bytes between
TCP and Unix sockets, both ways, and reads nothing. Gotchas found live: Certo reads `.env` in its cwd (the
launcher `cd`s into the workspace); its terminal needs `/dev/ptmx` and
`/dev/ttys*`; OpenHands keeps state in `~/.openhands`; pytest climbs to the
nearest `pyproject.toml` unless the project has a `pytest.ini`.



Agent-written strategy code never runs inside a firm process.
`SandboxedStrategy(path, class_name, Policy(hidden=(repo, data, state)))`
starts one worker (`python -I -m firm.sandbox.worker`) and looks like any
strategy (`name`, `default_params`, `signals`); every call crosses a pipe.
One worker serves a whole verification (hundreds of `signals` calls).

- **OS sandbox** (`policy.py`): `sandbox-exec` with a generated Seatbelt
  profile on macOS, `bubblewrap --unshare-all` on Linux. No network, no
  reading under the home folder or the `hidden` roots (except the Python
  install, the venv and the firm's source), writes only in the worker's
  temporary folder. macOS also forbids exec and fork; on Linux `/run` is
  empty, and a started program is in the same namespaces. `detect()` tries each backend for
  real; with none working `start()` raises `SandboxError` and nothing
  runs (fail closed).
- **Environment**: rebuilt from scratch (`clean_env`): no keys, no hosts,
  `HOME` and `TMPDIR` are the work folder, BLAS pinned to one thread.
- **Limits**: CPU (`RLIMIT_CPU`, over the worker's life), file size, wall
  clock per call (the parent kills the process group), memory. macOS
  refuses every memory rlimit (a Python process already maps hundreds of
  GB of address space), so a watchdog thread polls the group's resident
  memory with `ps` every 0.25 s and kills it; Linux also sets `RLIMIT_AS`.
- **Imports**: the strategy's builtins get a guarded `__import__` that
  allows only `DEFAULT_IMPORTS` (numpy, pandas, a few stdlib modules), and
  lose `open`, `exec`, `eval`, `compile`. Hygiene and a clear early error,
  not the boundary: Python can't sandbox Python, the OS sandbox does.
- **Protocol** (`protocol.py`): length-prefixed frames; a JSON header, then
  bars as an Arrow IPC stream or signals as raw float64. The worker's own
  stdout is moved to stderr so a `print` can't corrupt the stream.
- **Errors**: `StrategyError` (a `ValueError`: the code raised, a forbidden
  import, wrong number of signals; the worker keeps serving) vs
  `SandboxError` (no sandbox, crash, a limit; the worker is gone). Callers
  must keep them apart: a broken sandbox is not a failed strategy.
- Gotchas: Seatbelt paths must be real paths (`/var` is a symlink to
  `/private/var`). macOS can't nest sandboxes, so inside another sandbox
  (a Claude Code session) `detect()` returns None and the tests skip as
  UNVERIFIED; run them unsandboxed. CI sets `FIRM_REQUIRE_SANDBOX=1` so they
  fail there instead, and installs bubblewrap on Linux (Ubuntu 24.04 needs
  `kernel.apparmor_restrict_unprivileged_userns=0`).
- Used by `verify.strategy.load_strategy` (R2b): the verifier, `firm paper
  run` (CPU budget raised to 24 h for a long run; a sandbox that dies stops
  that market, like any strategy error) and `firm paper replay`.

## models (milestone 3, R3)

Every model call goes through `ModelGateway.chat(role=, messages=, tag=,
target=None, opt_in=None)` (firm rule 8). A shared library: imports only
`core`; desks use it, the composition root builds it.

- The role's model comes from `config/models.yaml`; `target=Target(provider,
  model)` names another one (a ladder step). `tag` is a required `DataTag`.
- The gate, before anything is sent: an adapter must exist for the
  provider; `private` work on a provider not in `egress.local_providers`
  needs an `OwnerOptIn(run_id, reason)` (refused outright under
  `private_to_cloud: never`); any cloud call needs this month's cloud spend
  below `cloud_spend_budget_gbp` (default 0: no cloud calls). Cost is known
  only after a call, so the last call of a month can overshoot; the next is
  refused.
- Every call is one MODEL_CALL ledger event: outcome `ok` / `refused` /
  `error`, role, provider, model, `local`, tag, opt-in run and reason,
  tokens, `cost_gbp`, seconds, and `messages_sha256`. Never the messages.
- Month spend survives restarts: the gateway takes `spent_this_month(now)`,
  wired to `firm.ledger.spend.cloud_spend_gbp(ledger, now)`, and adds its own
  calls.
- `ollama.py`: `OllamaProvider(host)`, one non-streaming `/api/chat`
  request, tokens from `prompt_eval_count` / `eval_count`, cost £0. The host
  comes from `LOCAL_LLM_HOST_BACK` via the caller, never code.
- `certo.py` (M4): `CertoServer(command, workspace, models=, model=, sink=)`,
  the firm's Certo client. Certo calls a model itself, so it lives here and
  passes the same gate. `start()` takes an exclusive `flock` on
  `<workspace>/.firm-certo.lock` (`WorkspaceLock`) **before** launching
  `scripts/certo-mcp`, so there is only ever one Certo server per workspace
  (`CertoBusy` otherwise; the OS releases the lock if the process dies),
  then speaks MCP over stdio (JSON-RPC, one message per line; stdout line
  limit 32 MiB for long results), checks `serverInfo` is Certo >= 0.2.4.
  `run_task(project, task, dossier_id=)`: local provider only (else
  `EgressRefused` and a refused MODEL_CALL), always `model=` the research
  model, never `auto_model`/`escalate`, no independent tests, **one task at
  a time** (`CertoBusy`). `wait(run_id, on_event=)` polls `run_status` (and
  streams `run_events`), then records one MODEL_CALL (`via: certo`, run ID,
  verdict, prompt/completion tokens, seconds, `cost_gbp` 0, a hash of the
  task) that `ledger.spend.dossier_model_usage` charges to the dossier.
  `resume(project, ...)` continues a project's last run after a stop. The
  server's stderr goes to `<workspace>/.firm-certo.log`.
- `tests/invariants` rule 8 also scans `src/firm`: outside `models/`, no
  model-server endpoint (`/api/chat`, `/v1/chat`, ...), no model SDK
  import, and no launching of Certo (`"certo"`, `"certo-mcp"` as code
  strings; docstrings aside) may appear. Certo runs (M4) will pass the same gate before they
  start.

## control
- `api.py` (M3a): `create_app(config_root=, data_root=, state_root=)`, the
  control API (FastAPI). Token in `<state>/dashboard/token` (0600,
  `load_or_create_token`); `/login?token=` sets an HttpOnly SameSite=Strict
  cookie; `/api/*` takes the cookie or a bearer header (compared with
  `hmac.compare_digest`). Changes need `Content-Type: application/json`
  (415 otherwise: no cross-site form posts). Research endpoints call the
  same helpers as `firm research` (`control/research.py`: `open_floor`,
  `owner_command(..., via=)`, `floor_view`, `dossier_view`); `DossierError`
  maps to 404 (no dossier) or 409. `/api/paper` = `status.paper_status`;
  `/api/ledger` pages events; WebSocket `/api/live` polls the ledger and
  pushes events after the head it saw on connect. No route touches orders,
  risk, config or budgets (a test checks the route names). Docs, OpenAPI
  and Swagger are off. `firm dashboard serve` (without `--home-network`, see
  `network.py`: IPv4, private clients, own host names) refuses any host but
  loopback. Page support: `/static/<path>` (behind the token, only files
  inside `web/` with a known type), `/api/meta` (market and timeframe
  names), `/api/commands` (`command_catalog(build_parser())`: every CLI
  command and option, so the page's reference can't drift),
  `/api/layouts/<view>` (validated panel layouts in
  `<state>/dashboard/layouts/`), `/api/paper/chart` (`run_chart`: the bars of
  the dataset the run's verdict cites, plus its fills from the ledger; never
  the venue), `/api/ledger?before=` (page backwards). A middleware adds a
  strict CSP (scripts only from 'self'; styles may be inline because the
  chart and grid libraries size elements that way), nosniff, no-referrer,
  DENY framing, no-store.
- `data_api.py` + `data_jobs.py` (the Data view): `GET /api/data`
  (`update.series_view` per series, providers, recent jobs),
  `POST /api/data/update|fetch` (validated bodies: symbol, instrument, day
  patterns; provider and timeframe checked against the registry), `GET
  /api/data/jobs/<id>`. Downloads run as `DataJobs` jobs: a thread each,
  at most one running (`JobBusy` → 409), output lines kept in memory (last
  20 jobs; gone on restart), the same `firm.data.update` functions as the
  CLI. Each start is an OWNER_COMMAND "data update|fetch" via dashboard.
  `create_app(data_fetcher=, data_background=)` are the test seams.
- `web/` (the page, M3a part 2): `index.html` (no inline script),
  `app.css` (dark and light themes as CSS variables, system fonts),
  `js/` as ES modules: `app.js` (views, live WebSocket with backoff, clock,
  theme, layout editing), `research.js` (KPIs, dossier table with budget
  meters, details drawer, every steering command as forms), `trading.js`
  (run, account, P&L, Lightweight Charts candles + fill markers, feeds,
  risk), `ledger.js`, `data.js` (Data view: series table,
  update/download dialogs, polls the running job), `commands.js`, `layout.js` (GridStack grids, locked
  unless editing, saved per view), `ui.js` (modals with focus trap,
  confirmations, toasts, drawer), `activity.js`, `api.js`, `dom.js` (an
  `h()` helper: data is only ever inserted as text). `vendor/`: Lightweight
  Charts 5.2.1 and GridStack 14.1.0, pinned, SHA-256 in `VENDOR.md` and
  checked by a test; TradingView attribution in `NOTICE`, the chart's logo
  and the page footer. Gotcha: CSS `display` beats the `hidden` attribute,
  so `app.css` sets `[hidden] { display: none !important }`.
- `killswitch.py` (M3b): the owner's kill switch. `new_command(kind,
  market=|None, reason=)` -> `OwnerCommand`; `issue(ledger, cmd, publish=,
  via=)` records an OWNER_COMMAND (`request:<id>`, `requested: true`) first,
  then publishes on `control.command` as the control service
  (`bus_publisher`); False when it is only recorded. `owner_commands(ledger)`
  (deduplicated by command ID, oldest first) feeds `RiskDesk.restore` at
  paper-run start; `kill_state(ledger)` (latest per scope) feeds the CLI and
  the dashboard; `wait_applied` watches for the desk's own record (RISK_HALT
  "owner kill: <reason>", or OWNER_COMMAND `cmd:<id>` for a resume).
  `kill_cli.py`: `firm kill | resume` (`--confirm` required). The API's
  `POST /api/killswitch` needs `confirm` = the market or `ALL`.
- `status.py`: `paper_status(ledger, data_root)` from the ledger alone:
  accounts (opening + fills), runs (last start/stop), latest feed status,
  heartbeat, halts, trades and net P&L via `journal.trades_from_ledger` (a
  ledger the rebuild refuses reports its error instead of failing);
  `describe()` for `firm paper status`.
- `verdicts.py`: `verdict_summaries(state_root, config_root)` for `firm
  verdicts`: per report, numbers, statuses and IDs only (never parameters,
  code hashes, trial IDs or a check's `detail`, which can name a parameter).
  Thresholds are looked up by the report's `config_sha256`: the current
  `config/verify/<name>.yaml`, then its git history, else `unknown`. Adding a
  check means adding its config section to `_SECTION`.
- `paper.py`: `PaperRun` (`firm paper run`), the composition root for one
  market on paper. With `bus` (the CLI default; `--no-bus` turns it off)
  risk, execution and the notifier each log in as themselves and talk only
  through the bus (`RiskService`, `BusRisk`, `BusAlerts`, `NotifierService`);
  the CLI refuses to start (exit 1, says how) when the bus isn't running,
  after the deployment gate. One process, one ledger writer. Then:
  deployment gate on the stored report; instrument rules
  from the venue (`Provider.rules_url` / `parse_rules`); `RestBars` (the
  venue's closed REST bars, fetched into the store: warm-up for the lookback,
  then each bar once its close + 10 s grace has passed, retried every 30 s,
  every missed bar after downtime); trades and FX streams; `paper_account`
  + `balances_after` (opening balances recorded once as `MARKET_STATUS
  paper_account_opened`, rebuilt from fills on restart); everything into the
  ledger, the interesting events to the terminal (`Tee`). `progress.py`
  (display only) prints each bar's outcome as it happens and a status line
  every `--status-every` seconds (price, holding, cash, equity, trades
  received, time to the next close); the CLI tees every line to
  `<state>/logs/paper-<market>-<venue>.log`. A refusal by the
  gate (or a missing report) exits 4 (`EXIT_REFUSED`), apart from errors (3),
  so a supervisor retries errors but never a refusal. Unattended runs:
  `deploy/` (systemd user unit `firm-paper@<name>`, settings outside the repo
  in `~/.config/firm/paper-<name>.conf`, runbook `deploy/README.md`);
  `tests/control/test_deploy_unit.py` keeps the unit in step with the CLI.
  `venue_rules` (shared with replay) fetches the venue's published rules.
- `replay.py`: `firm paper replay`. Feeds a dataset's closed bars through
  the same worker, risk desk and simulator as `paper run` (each bar: the
  simulator sees it, filling the previous order at its open; then the worker
  decides at its close, the backtest's timing) and compares with
  `run_backtest` on the same bars (signals masked to flat before the first
  decided bar, as the paper account starts flat): signal mismatches per bar,
  backtest trades without a paper order (with the worker's or risk's
  reason), extra paper orders, return and exposure. Default window: the
  report's hidden period; FX: the paper account's opening rate. Events go to
  a scratch ledger (`<state>/replays/...` or `--out`), never the firm's.
  Exit 1 if the signals disagree (lookback too short, or not causal).

- `cli.py`: `firm version`; `firm data synthetic`; `firm data build-dataset
  --bars P:S:TF [--bars ...] [--trades P:S ...]` (one dataset version across
  venues and kinds; legacy `--provider/--symbol/--tf` still accepted);
  `firm data add-symbol --venue --instrument --provider --symbol` (how one
  more provider, e.g. a live stream, spells an existing instrument: a new
  record version, never a remap); `firm state show [--json]` (read-only); `firm paper run --strategy P:C
  --verdict v-... --market --venue --instrument --tf [--hours N]`; `firm feed watch --provider P
  --symbol S [--seconds N] [--no-store]` (a live stream for a while: prints
  closed bars and status changes; needs network); `firm verify --strategy PATH:CLASS
  --dataset ds-... --venue --instrument --tf --market` (exit 0 pass, 1 fail,
  2 unverified, 3 error; report to `<state>/reports/<verdict>.json`).

## Tests

- `uv run pytest` runs everything; no network, no model.
- Placeholders are `xfail(strict=True)`: when you implement the behaviour,
  remove the marker or the run fails with XPASS.
- `tests/core/test_bus.py::test_permission_table_snapshot` pins who may
  publish what; edit it deliberately alongside `PUBLISHERS`.
- `tests/core/test_import_boundaries.py` fails if one desk imports another
  (desks may import `core`, `data`, `bus` and `sandbox`; only `control`
  imports desks).
- `tests/conftest.py` blocks sockets: any network use fails the test.
- `scripts/check_repo.py` (no data, secrets, machine paths, big files) runs
  in `.githooks/pre-commit`, in `tests/repo/` and in CI
  (`.github/workflows/ci.yml`).
- `tests/verify/test_exit_check.py` is the milestone 1 exit check.
