# Commands

Every `firm` command, what it does, its options, and worked examples. Run
everything from the repository folder through `uv run` (for example
`uv run firm bus status`). `uv run firm <command> --help` prints the same
options. A test (`tests/control/test_commands_doc.py`) fails the build if a
command or option is missing here, so this page stays complete.

IDs in the examples are placeholders: `ds-xxxxxxxxxxxx` is a dataset
version, `v-xxxxxxxxxxxxxxxx` a verdict. Use the ones your own runs print.

## Contents

- [Before you start](#before-you-start)
- [Walkthrough: verify a strategy, then paper-trade it unattended](#walkthrough-verify-a-strategy-then-paper-trade-it-unattended)
- Reference: [data](#firm-data) · [verify](#firm-verify) · [state](#firm-state) ·
  [ledger](#firm-ledger) · [journal](#firm-journal) · [feed](#firm-feed) ·
  [paper](#firm-paper) · [kill / resume](#firm-kill) · [bus](#firm-bus) · [notify](#firm-notify) ·
  [research](#firm-research) · [dashboard](#firm-dashboard) · [version](#firm-version)
- [Scripts](#scripts)
- [Exit codes](#exit-codes) · [Where things are written](#where-things-are-written)

## Before you start

- Python 3.12+, [uv](https://docs.astral.sh/uv/), then `uv sync --extra dev`.
- The NATS server for anything that trades (`firm bus up`, `firm paper run`):
  `brew install nats-server` on macOS, a release binary on Linux.
- Telegram alerts (optional): `TELEGRAM_BOT_TOKEN` and
  `TELEGRAM_OWNER_CHAT_ID` in `.env` (see [notify](#firm-notify)).
- Two folders, both git-ignored: the **data store** (`$FIRM_DATA_ROOT`,
  default `./data`) and the **state** (`$FIRM_STATE_ROOT`, default
  `./state`: ledger, verifier reports, bus logins, logs). Every command takes
  `--root` / `--state-root` to point elsewhere, for example a scratch copy.
- Configuration lives in `config/` (`--config`, default `config`):
  jurisdiction, markets, risk, fees, verifier thresholds, data quality, bus,
  notifications. It is read, never written, by these commands.

## Walkthrough: verify a strategy, then paper-trade it unattended

This is how milestone 2's unattended run is done, using the hand-written
example strategy `examples/strategies/ma_crossover.py` on Coinbase BTC-USD
daily bars.

**1. Download the bars and freeze a dataset version** (public data, no keys;
with `bars: warehouse` in `config/data/source.yaml` run
`firm data import coinbase:BTC-USD:1d --instrument BTC-USD` instead):

```bash
uv run firm data fetch --provider coinbase --symbol BTC-USD \
    --instrument BTC-USD --tf 1d --since 2017-01-01 --listed-at 2015-01-26
#   -> dataset ds-xxxxxxxxxxxx  ... bars
```

**2. Verify the strategy on it.** Only a PASS can be deployed:

```bash
uv run firm verify \
    --strategy examples/strategies/ma_crossover.py:MovingAverageCrossover \
    --dataset ds-xxxxxxxxxxxx --venue coinbase --instrument BTC-USD \
    --tf 1d --market crypto
#   -> PASS v-xxxxxxxxxxxxxxxx  (report in state/reports/v-....json)
```

**3. (Optional) Replay its history through the paper path**, in minutes, to
see that paper trading reproduces the backtest's signals:

```bash
uv run firm paper replay \
    --strategy examples/strategies/ma_crossover.py:MovingAverageCrossover \
    --verdict v-xxxxxxxxxxxxxxxx --market crypto --venue coinbase \
    --instrument BTC-USD --tf 1d
```

**4. Check alerts reach your phone** (once):

```bash
uv run firm notify test
```

**5. Start the bus** in its own terminal, and leave it open:

```bash
caffeinate -is uv run firm bus up        # macOS: keep the Mac awake while it runs
```

**6. Start the paper run** in a second terminal:

```bash
caffeinate -is uv run firm paper run \
    --strategy examples/strategies/ma_crossover.py:MovingAverageCrossover \
    --verdict v-xxxxxxxxxxxxxxxx \
    --market crypto --venue coinbase --instrument BTC-USD --tf 1d
```

It checks the verdict (the deployment gate), opens the paper account the
first time (recorded in the ledger; a restart carries on from it), warms up
on the venue's own closed bars, and then decides on every bar close
(00:00 UTC for daily bars). Every order goes execution → risk → paper venue
over the bus. You get "started" and "stopped" on Telegram, and urgent alerts
for a stale feed, a risk halt, a crash or a lost risk heartbeat.

**7. Watch it** from a third terminal, or check on it any time:

```bash
tail -f state/logs/paper-crypto-coinbase.log   # status line every minute, every decision
uv run firm bus status                          # messages and consumers on the bus
uv run firm ledger show --tail 20               # the latest recorded events
uv run firm journal build && uv run firm journal show   # trades so far
```

**8. Stop it** with Ctrl-C in the paper terminal, then in the bus terminal.
For milestone 2 the run lasts at least 7 closed bars of the timeframe (a
week on daily bars, 7 hours on 1h bars).

Notes for a laptop: keep it plugged in (`caffeinate -is` stops sleep on
power); closing the lid can still sleep it. A Wi-Fi drop shows up as a
"feed stale" alert and no orders until the feed is back. Stopping the bus
during a run is safe: the run says "risk heartbeat lost: no new orders",
and "back" when you start `firm bus up` again.

---

## firm data

The data store: what it holds, downloads and updates, synthetic test data,
dataset versions, instrument spellings.

### firm data compress-captures

Stores raw captures zstd-compressed, losslessly (owner, 2026-12-21: live
trade captures grew to about 360 MB a day). Live feeds already write new
captures compressed; this brings the older ones to the same form. For each
capture it reads the payload (its checksum checked), writes `<name>.jsonl.zst`,
checks that the new file decompresses to the same checksum, updates the
sidecar (`compression: zstd`; the payload's `sha256` and `bytes` stay the
same) and deletes the uncompressed file. Normalised files and dataset
versions built from the captures come out byte-identical. A capture that fails
its checksum is listed and left exactly as it is (exit 1). Safe to run again:
it compresses only what is left, and tidies up after an interrupted run.

```bash
uv run firm data compress-captures --dry-run      # how many, how big
uv run firm data compress-captures                # live trade captures
uv run firm data compress-captures --provider coinbase_ws
```

| Option | Meaning |
| --- | --- |
| `--kind` | kind of capture (default `trades`; `all` for every kind) |
| `--provider` | only this provider, e.g. `coinbase_ws` |
| `--dry-run` | count only, change nothing |
| `--root` | data store (default `$FIRM_DATA_ROOT` or `./data`) |

### firm data purge

Deletes raw **live** trade captures (the streams' trades, written by the
paper run) older than `live_trades_keep_days` in `config/data/retention.yaml`
(owner, 2026-12-21: 30 days). A capture whose trades are in a dataset version
is kept, so every dataset stays rebuildable from raw. REST captures, bars
and everything else are never touched. Before deleting, it writes a purge
log, `<data root>/purges/purge-<time>.json`, listing each capture with its
checksum. Without `--confirm` it only says what it would delete. On the
DGX, `firm-data-retention.timer` runs it daily (`deploy/README.md`).

```bash
uv run firm data purge              # dry run: what would go, and how many MB
uv run firm data purge --confirm
```

| Option | Meaning |
| --- | --- |
| `--confirm` | delete (without it: dry run) |
| `--config` | config root (`data/retention.yaml`; default `config`) |
| `--root` | data store (default `$FIRM_DATA_ROOT` or `./data`) |

### firm data list

Lists every bar series in the store (one per provider, provider symbol and
timeframe): the instrument it maps to, how it was captured (`api`,
`synthetic`, `legacy_import`), the number of captures, the first bar, the
close of the last closed bar and how long ago that was. Read-only, no
network.

| Option | Meaning |
| --- | --- |
| `--root` | data store |
| `--provider`, `--symbol`, `--tf` | only matching series |
| `--config` | config root: where bars come from decides what an update would do |
| `--json` | machine-readable output |

```bash
uv run firm data list
uv run firm data list --provider coinbase --json
```

### firm data fetch

Refused (exit 3, with the import command to run) while bars come from the
warehouse: `bars: warehouse` in `config/data/source.yaml`, the default. In a
clone without a warehouse set `bars: download` there. Then it downloads one series from a public provider (no keys), the first time or as
a backfill, then normalises it into a new dataset version. Every response is
stored exactly as received; downloading again never edits old captures.

| Option | Meaning |
| --- | --- |
| `--provider` | `binance`, `coinbase`, `kraken`, `yahoo` (`scripts/download_data.py --providers` lists them with their timeframes) |
| `--symbol` | as the provider spells it: `XBTUSD`, `BTC-USD`, `BTCUSDT`, `NVDA` |
| `--instrument` | firm ID: `BTC-USD`, `NVDA.XNAS` |
| `--tf` | timeframe (default `1d`) |
| `--venue` | where it trades (default: the provider; shares: e.g. `xnas`) |
| `--asset-class`, `--quote` | `crypto` (default) or `equity`; shares need `--quote` |
| `--since`, `--until` | first and last day (default: the provider's latest page, now) |
| `--listed-at` | listing date, needed the first time an instrument is recorded |
| `--trades-pages N` | also fetch N pages of recent trades |
| `--no-build` | don't build a dataset version |
| `--config` | config root, for the data quality rule (default `config`) |
| `--root` | data store |
| `--dry-run` | print the requests, download nothing |

```bash
uv run firm data fetch --provider binance --symbol ETHUSDT \
    --instrument ETH-USDT --tf 1d --since 2017-08-17 --listed-at 2017-08-17
uv run firm data fetch --provider yahoo --symbol NVDA --instrument NVDA.XNAS \
    --venue xnas --asset-class equity --quote USD --since 2015-01-01 \
    --listed-at 1999-01-22 --dry-run
```

### firm data import

Reads one bar series from the owner's FinancialData warehouse (read-only, no
network) and stores the whole series as one capture (`warehouse`), then builds
a dataset version. The bars count as real data and are known a margin after
their close (`config/data/knowledge.yaml`: 1 minute crypto, 15 minutes
shares). Importing unchanged data stores nothing; importing changed data
replaces the series in later versions (older versions keep theirs).

Needs the warehouse's library, installed once from the sibling checkout
(`uv sync` removes it, so run this again after one; `uv run` keeps it):

```bash
uv pip install -e ../FinancialData
```

It refuses: a series that isn't there (ask the owner to add it in
FinancialData), a disabled one, any inconsistent bar (all listed; nothing is
stored), and a data store inside the warehouse. A share series with a split
inside its bars is captured but gets no dataset: the firm doesn't adjust for
splits yet. Dividends are not credited.

| Option | Meaning |
| --- | --- |
| `SOURCE:SYMBOL:TF` | as the warehouse names it: `binance:BTCUSDT:1h`, `yahoo:NVDA:1d` |
| `--instrument` | firm ID: `BTC-USDT`, `NVDA.XNAS` |
| `--venue` | where it trades (default: the source; shares: e.g. `xnas`) |
| `--asset-class`, `--quote` | `crypto` (default) or `equity`; shares need `--quote` |
| `--listed-at` | listing date (default: the first bar), used only for a new instrument |
| `--warehouse` | warehouse folder (default `$FD_DATA_ROOT`, from `.env`) |
| `--no-build` | don't build a dataset version |
| `--config` | config root (data quality, knowledge) |
| `--root` | data store |

```bash
uv run firm data import binance:BTCUSDT:1h --instrument BTC-USDT
uv run firm data import coinbase:BTC-USD:1d --instrument BTC-USD --no-build
```

### firm data update

Brings every series up to date. Where from is `bars` in
`config/data/source.yaml`:

- `warehouse` (the default): every imported series is read from the
  FinancialData warehouse again, without the network; one that changed becomes
  a new dataset version. Series downloaded before the switch stay as they are.
- `download`: described below; imported series are skipped.

For each `api` series it asks
only for the bars after the last stored close, re-reading the last two
closed bars (a venue that changed one shows up as `revisions`). A series
whose next bar hasn't closed yet makes no request. Synthetic and imported
series are skipped. Each updated series becomes a new dataset version,
printed with its bar count, `gaps` (missing bars on a fixed grid,
quarantined ones included), `revisions` and `quarantined`. A failed series
is reported and the others carry on (exit 3); rerunning is safe. On the
DGX, `firm-data-update.timer` runs it daily at 06:30 (`deploy/README.md`). Kraken
serves only its last 720 bars, so a Kraken series left longer than that
keeps a gap (the dry run says so).

| Option | Meaning |
| --- | --- |
| `--provider`, `--symbol`, `--tf` | only matching series |
| `--warehouse` | warehouse folder (default `$FD_DATA_ROOT`, from `.env`) |
| `--no-build` | don't build dataset versions |
| `--config` | config root, for the data quality rule (default `config`) |
| `--root` | data store |
| `--dry-run` | show each series' plan and requests, download nothing |

```bash
uv run firm data update --dry-run
uv run firm data update
uv run firm data update --provider coinbase --tf 1h
```

### firm data synthetic

Writes synthetic captures in a provider's format (no network, no real data),
for trying the firm out or for tests. Never mix with real data in one store.

| Option | Meaning |
| --- | --- |
| `--root` | data store (default `$FIRM_DATA_ROOT` or `./data`) |
| `--instrument` | firm instrument ID |
| `--symbol` | provider symbol |
| `--bars` | how many bars |
| `--seed` | random seed (same seed, same data) |

```bash
export FIRM_DATA_ROOT=./data-demo FIRM_STATE_ROOT=./data-demo/state
uv run firm data synthetic
```

### firm data build-dataset

Normalises captures into the firm's schema, leaves implausible bars out
under the data-quality rule (listed in the manifest), stamps each bar with
the time it became known (close + the knowledge margin in
`config/data/knowledge.yaml`; 0 for the firm's own downloads), and freezes a
content-addressed **dataset version** that verdicts cite. `firm data fetch`
and `update` apply the same rules, and their summary shows `margin=60s` when a
series has one.

| Option | Meaning |
| --- | --- |
| `--root` | data store |
| `--config` | config root (the data-quality and knowledge rules) |
| `--bars PROVIDER:SYMBOL:TF` | a bar series to include; repeat for several |
| `--trades PROVIDER:SYMBOL` | a trade series to include; repeat |
| `--derive FROM:TO` | also derive TO bars from every FROM series (e.g. `1m:1h`, `1d:1w`; days 00:00 UTC, weeks Monday) |
| `--provider`, `--symbol`, `--tf` | legacy form: one provider, repeated `--symbol`, one timeframe |

```bash
uv run firm data build-dataset --bars coinbase:BTC-USD:1d
uv run firm data build-dataset --bars coinbase:BTC-USD:1d --bars kraken:XBTUSD:1d --derive 1d:1w
```

### firm data add-symbol

Records how another provider (typically a live stream) spells an existing
instrument, as a new version of its record. `firm paper run` reads it to
find the stream symbol.

| Option | Meaning |
| --- | --- |
| `--root` | data store |
| `--venue` | the venue the instrument trades on |
| `--instrument` | firm ID, e.g. `BTC-USD` |
| `--provider` | e.g. `coinbase_ws` |
| `--symbol` | as that provider spells it |

```bash
uv run firm data add-symbol --venue coinbase --instrument BTC-USD \
    --provider coinbase_ws --symbol BTC-USD
```

## firm verify

Runs a strategy against an exact dataset version and returns **pass**,
**fail** or **unverified** (never "pass" for something it couldn't check):
data check, lookahead truncation, costs, parameter sensitivity, trial count
(deflated Sharpe), and the hidden out-of-sample period, opened once per
strategy, instrument and timeframe. The report is written to the state, its
hash is the verdict ID, and the trial is counted in the ledger. Re-verifying
the identical candidate replays the sealed result.

| Option | Meaning |
| --- | --- |
| `--strategy PATH:CLASS` | the strategy file and class |
| `--params` | JSON object overriding the strategy's `default_params` |
| `--dataset` | dataset version (`ds-...`) |
| `--venue`, `--instrument`, `--tf` | what to trade, on which timeframe |
| `--market` | market profile (costs, calendar), e.g. `crypto` |
| `--jurisdiction` | jurisdiction profile (default `uk`) |
| `--config` | config root |
| `--verifier` | verifier thresholds profile |
| `--root` | data store |
| `--state-root` | state (trials, out-of-sample log, reports) |
| `--report` | where to write the report (default `<state>/reports/<verdict>.json`) |
| `--as-of` | only bars closed by then (ISO time with zone): verify over the window an earlier opening used |
| `--sandbox` | run the strategy in the sandbox; always on for a file in the private store |

**Agent-written strategies** live in the private store
(`<data root>/research/strategies/<dossier>/`) and are always run in the
sandbox: a separate process under the OS sandbox (`sandbox-exec` on macOS,
`bubblewrap` on Linux), with no network, none of your files and no keys.
The verdict is the same as running the file directly. If no OS sandbox
works, or the sandbox fails mid-way, nothing more is judged and the result
is **unverified** (exit 2), never pass or fail. Inside another sandbox
(e.g. a Claude Code session on macOS) the OS sandbox can't start: run it
from your own terminal.

```bash
uv run firm verify --strategy examples/strategies/ma_crossover.py:MovingAverageCrossover \
    --dataset ds-xxxxxxxxxxxx --venue coinbase --instrument BTC-USD --tf 1d --market crypto
# planted lookahead, rejected on purpose:
uv run firm verify --strategy examples/strategies/lookahead_ma.py:LookaheadCrossover \
    --dataset ds-xxxxxxxxxxxx --venue coinbase --instrument BTC-USD --tf 1d --market crypto
# an agent-written strategy from the private store (sandboxed automatically):
uv run firm verify \
    --strategy data/research/strategies/d-001/ma_cross-xxxxxxxxxxxx.py:MovingAverageCrossover \
    --dataset ds-xxxxxxxxxxxx --venue coinbase --instrument BTC-USD --tf 1d --market crypto
```

Exit code: 0 pass, 1 fail, 2 unverified (including a sandbox that failed), 3 error.

## firm verdicts

Each verdict's metrics, read-only (owner, 2026-12-21: Cimento may read them).
For every report in `<state>/reports`: outcome, dataset, period (window,
hidden-period start, bar counts), headline metrics (net, gross and stressed
Sharpe, return, max drawdown, turnover, excess over buy and hold, deflated
Sharpe, out-of-sample Sharpe, return and drawdown), every check with its
status, numeric metrics and the thresholds it was held to, the failed and
not-run checks, the trial count it was deflated for, and whether the hidden
period was opened. It never shows strategy code, parameters, trial IDs or
check details. `trades` is null: reports don't record a trade count. Return,
drawdown and excess over holding come from the buy-and-hold check, so they are
null in reports issued before it existed (2026-12-14).

Thresholds come from the verifier config the report's `config_sha256` names:
the current file if it matches (`thresholds_source: current_config`), else the
matching version in its git history (`git:<commit>`), else `unknown` and null
thresholds. `untrusted_text` lists the fields written by research agents
(`strategy_id`).

| Option | Meaning |
| --- | --- |
| `--state-root` | state folder |
| `--config` | config root, for the thresholds (default `config`) |
| `--json` | machine-readable output (schema `firm.verdicts/1`) |

```bash
uv run firm verdicts
uv run firm verdicts --json | jq '.verdicts[] | {verdict_id, outcome, failed_checks}'
```

## firm state

### firm state show

The verifier's state (read-only): trials counted, out-of-sample openings,
reports.

| Option | Meaning |
| --- | --- |
| `--state-root` | state folder |
| `--json` | machine-readable output |

### firm state seed-boundaries

Hidden-period boundaries per asset for openings made before boundaries were
recorded (owner, 2026-12-21; see DECISIONS). It reads every report whose hidden
period was opened, plus openings that recorded where their hidden period began,
and proposes one boundary per asset key (`BTC`, or `synthetic:BTC` for
all-synthetic data): the earliest. A report whose dataset is no longer in the
store is listed and skipped, never guessed. Without `--confirm` it only says
what it would record; it counts no trial and changes no verdict. Boundaries
only ever move earlier, so running it again records nothing new.

| Option | Meaning |
| --- | --- |
| `--state-root` | state folder |
| `--root` | data store, to tell real from synthetic datasets |
| `--confirm` | write the boundaries (default: dry run) |

```bash
uv run firm state seed-boundaries            # dry run
uv run firm state seed-boundaries --confirm
```

### firm state mark-moved

Marks this machine's copy of the store as moved to another machine (owner,
2026-12-21: the firm moved from the Mac to the DGX). It writes a `FIRM_MOVED`
file in the state root and in the data root. From then on the ledger, the
verifier's state and the data store refuse every write below them, so a stray
run on the old machine can't fork the ledger or the trial count. Reads still
work, to compare the two copies until the old one is deleted. Without
`--confirm` it only says what it would mark. The markers are never removed by
code.

```bash
uv run firm state mark-moved --to "dgx:<firm folder>"            # dry run
uv run firm state mark-moved --to "dgx:<firm folder>" --confirm
```

| Option | Meaning |
| --- | --- |
| `--to` | where the store moved (a description: host and folder) |
| `--confirm` | write the markers (without it: dry run) |
| `--root` | data store (default `$FIRM_DATA_ROOT` or `./data`) |
| `--state-root` | default `$FIRM_STATE_ROOT` or `./state` |

### firm state backfill-returns

Gives a strategy's older trials their per-bar returns, which the effective
trial count clusters on (`docs/plans/effective-trials.md`, phase 2). Each
recorded trial of the strategy is run again on the windows its recording path
uses. Its returns are attached only when the recomputed trial ID **and** the
recorded Sharpe both match. **No trial is counted.** Trials it can't
reproduce are listed and left alone (`no_match`, `sharpe_differs`); OOS
openings have no Sharpe and stay alone (`no_sharpe`).

```bash
uv run firm state backfill-returns --dry-run \
    --strategy examples/strategies/ma_crossover.py:MovingAverageCrossover --market crypto
uv run firm state backfill-returns \
    --strategy data/research/strategies/d-001/strategy-xxxxxxxxxxxx.py:MyStrategy --market crypto
```

| Option | Meaning |
| --- | --- |
| `--strategy` | `PATH:CLASS`, the code the trials ran (another version matches nothing) |
| `--market` | market profile (costs, calendar) |
| `--dry-run` | report what would be attached, attach nothing |
| `--sandbox` | run the strategy in the sandbox (always on for the private store) |
| `--jurisdiction` | default `uk` |
| `--config` | config folder (default `config`) |
| `--verifier` | verifier config (default `default`) |
| `--root` | data store |
| `--state-root` | state folder |

## firm ledger

The append-only, hash-chained record of every proposal, decision, order,
fill, alert and status change (`<state>/ledger.sqlite`).

### firm ledger show

The latest events, one line each.

| Option | Meaning |
| --- | --- |
| `--state-root` | state folder |
| `--tail` | how many (default 20) |

### firm ledger verify

Checks the hash chain end to end. Exit 1 if it is broken.

| Option | Meaning |
| --- | --- |
| `--state-root` | state folder |

### firm ledger import-state

Records existing verifier state (trials, openings, reports from before the
ledger existed) as ledger events. Idempotent: running it twice adds nothing.

| Option | Meaning |
| --- | --- |
| `--state-root` | state folder |

## firm journal

The trade journal: one row per paper trade (flat → long → flat), rebuilt
from the ledger into `<state>/journal.duckdb`. Never edited by hand; every
row carries its verdict, risk decisions and the ledger position it was built
from. Private: keep exports out of the repo.

### firm journal build

Rebuilds the journal from the whole ledger.

| Option | Meaning |
| --- | --- |
| `--state-root` | state folder |

### firm journal show

A summary and the latest trades.

| Option | Meaning |
| --- | --- |
| `--tail` | how many trades |
| `--state-root` | state folder |

### firm journal export

Trades decided in `[--from, --to)` to CSV or Parquet.

| Option | Meaning |
| --- | --- |
| `--from` | first day, `YYYY-MM-DD` (UTC), inclusive |
| `--to` | last day, `YYYY-MM-DD` (UTC), exclusive |
| `--format` | `csv` or `parquet` |
| `--out` | output file (outside the repo) |
| `--state-root` | state folder |

```bash
uv run firm journal build
uv run firm journal export --from 2026-11-01 --to 2026-12-01 --format csv --out ~/trades.csv
```

## firm feed

### firm feed watch

Runs a live trade stream for a while and prints its bars and status (needs
network). Useful to check a venue's stream and spelling before a paper run.

| Option | Meaning |
| --- | --- |
| `--provider` | `kraken_ws`, `coinbase_ws` or `binance_ws` |
| `--symbol` | as the stream spells it (`BTC/USD`, `BTC-USD`, `BTCUSDT`); repeat |
| `--seconds` | how long |
| `--tf` | bars to print (default `1m`) |
| `--stale-after` | seconds without a trade before it is called stale |
| `--root` | data store (captures are written there) |
| `--no-store` | don't write captures |

```bash
uv run firm feed watch --provider coinbase_ws --symbol BTC-USD --seconds 120
```

## firm paper

### firm paper run

Paper-trades one verified strategy on one market against live data, until
Ctrl-C or `--hours`. See the [walkthrough](#walkthrough-verify-a-strategy-then-paper-trade-it-unattended).
The deployment gate refuses (exit 4) anything but a passing, intact report
for the same code, parameters, venue, instrument and timeframe on real data.
Needs the bus (`firm bus up`) unless `--no-bus`.

| Option | Meaning |
| --- | --- |
| `--strategy PATH:CLASS` | the verified file and class |
| `--params` | JSON overrides; must equal the verified parameters |
| `--verdict` | verdict ID (`v-...`) of a passing report |
| `--market`, `--venue`, `--instrument`, `--tf` | exactly what was verified |
| `--lookback` | bars of history for the strategy (default 200) |
| `--hours` | stop after this long (default: until Ctrl-C) |
| `--stream-symbol` | as the live stream spells it, if not on record (`firm data add-symbol`) |
| `--no-notify` | no Telegram alerts |
| `--no-bus` | desks call each other in one process, no NATS |
| `--status-every` | seconds between status lines (default 60; 0 = off) |
| `--sandbox` | run the strategy in the sandbox; always on for a file in the private store. If the sandbox dies mid-run, that market stops (no further orders) |
| `--jurisdiction`, `--config` | profiles |
| `--root` | data store |
| `--state-root` | state and ledger |

The terminal shows each decision and a status line; everything is also
written to `<state>/logs/paper-<market>-<venue>.log` (the run prints the
`tail -f` command) and to the ledger.

### firm paper status

Accounts, runs, feeds, risk heartbeat, halts and P&L, from the ledger alone
(read-only; it never talks to a running paper run, so it works during a
run, after one, or on a copy of the state). A run killed before it could
record its stop still shows as "running (last start has no stop)".

| Option | Meaning |
| --- | --- |
| `--state-root` | the paper ledger |
| `--root` | data store (for each instrument's currencies) |
| `--json` | machine-readable output |

```bash
uv run firm paper status
```

### firm paper serve

Runs every strategy the promotion gate put in paper and the owner didn't
veto (`firm paper promotions`), each from its own book: opened once at its
allocation and rebuilt from its own fills on a restart. It re-reads the
promotions every `--poll-seconds`: a new one starts (its first decision is at
its next bar close; refused, with why, if strategy allocations would exceed
the market's `paper_allocation_pct`); a vetoed one sells at the next open and
stops once flat; one that fails is stopped and the others keep trading. One
risk desk sees every book together. The desks run in-process, not on the
bus, while a single `firm paper run` (H) uses the bus; H's holdings are
outside this service's risk desk until H is retired. Logs to
`<state>/logs/paper-serve-<market>.log`.

| Option | Meaning |
| --- | --- |
| `--market` | market profile, e.g. `crypto` |
| `--lookback` | bars of history per strategy (default 200) |
| `--hours` | stop after this long (default: until Ctrl-C) |
| `--poll-seconds` | how often it re-reads the promotions (default 60) |
| `--no-notify` | no alerts to the owner |
| `--jurisdiction`, `--config`, `--root`, `--state-root` | as for `firm paper run` |

```bash
caffeinate -is uv run firm paper serve --market crypto
tail -f state/logs/paper-serve-crypto.log
```

### firm paper promote

Runs the promotion gate (SPEC "Research floor" step 5) on a passing verdict;
the research floor runs it by itself after every pass, and this command
runs it again (after a hold, or for a hand-verified strategy). Deterministic:
the verdict must rest on real data, fewer than `max_paper_strategies` may be
in paper, and its returns' correlation with every strategy in paper must be
known and at most `max_correlation` (`config/research.yaml`). Promoted, it
gets `paper_allocation_pct` of paper capital; otherwise it is held, with
why. Every decision is a PROMOTION event in the ledger and goes to the
owner's Telegram when it is set up. A running `firm paper serve` starts it
at its next bar close.

| Option | Meaning |
| --- | --- |
| `verdict` | the verdict ID; its report must be in `<state>/reports/` |
| `--config` | config folder (the gate's numbers) |
| `--root` | data store (to check the data is real) |
| `--state-root` | verifier state and ledger |

```bash
uv run firm paper promote v-xxxxxxxxxxxxxxxx
```

### firm paper veto

The owner takes a promoted strategy out of paper (an OWNER_COMMAND in the
ledger); it no longer counts towards the gate's limits.

| Option | Meaning |
| --- | --- |
| `verdict` | the promoted verdict ID |
| `--reason` | why (recorded) |
| `--state-root` | ledger |

```bash
uv run firm paper veto v-xxxxxxxxxxxxxxxx --reason "too close to what I already run"
```

### firm paper promotions

The strategies in paper (promoted, not vetoed) and every gate decision and veto.

| Option | Meaning |
| --- | --- |
| `--state-root` | ledger |

```bash
uv run firm paper promotions
```

### firm paper replay

Runs a verified strategy's history through the paper path (risk desk, paper
venue, ledger) in minutes and compares it with the backtest. Exit 1 if their
signals disagree. Writes to a scratch folder; the real ledger is only read.

| Option | Meaning |
| --- | --- |
| `--strategy`, `--params`, `--verdict` | as for `paper run` |
| `--market`, `--venue`, `--instrument`, `--tf` | as for `paper run` |
| `--lookback` | bars of history (default 200) |
| `--start` | first decided bar, `YYYY-MM-DD` (default: the hidden period) |
| `--gbp-per-quote` | FX rate (default: the paper account's opening rate) |
| `--out` | scratch folder (default `<state>/replays/<verdict>-<time>`) |
| `--jurisdiction`, `--config` | profiles |
| `--root` | data store |
| `--state-root` | reports and the paper ledger (read only) |

## firm kill

The owner's **kill switch**: the paper run's risk desk stops all new buying
on a market (`--market`) or on every market (`--all`), at once and until
`firm resume`. Sells that reduce a position still go through; nothing
already filled is undone. The same as the dashboard's Kill button
([DASHBOARD.md](DASHBOARD.md#kill-switch)).

What happens:

1. It is recorded in the ledger (an OWNER_COMMAND, "via cli").
2. It is sent on the bus (`control.command`; only the control service may
   send it) to the running paper run's risk desk, which applies it, records
   the halt and raises your urgent alert.
3. The command waits up to `--wait` seconds for that record and says
   "confirmed: the risk desk has killed ...".

A kill **survives a restart**: the paper run's risk desk replays the
owner's commands from its ledger when it starts. If the bus isn't running
(or with `--no-bus`), the kill is recorded and applies when the run next
starts; to stop a running run at once, Ctrl-C in its terminal (or
`systemctl --user stop firm-paper@<name>`).

| Option | Meaning |
| --- | --- |
| `--market` | the market to kill, e.g. `crypto` |
| `--all` | every market (global) |
| `--reason` | why (required, recorded) |
| `--confirm` | required: without it, nothing happens |
| `--wait` | seconds to wait for the risk desk's confirmation (default 10) |
| `--no-bus` | only record it (applies at the run's next start) |
| `--config` | config root (`bus.yaml`) |
| `--state-root` | the paper run's state and ledger |

```bash
uv run firm kill --market crypto --reason "feed looks wrong" --confirm
uv run firm kill --all --reason "going offline" --confirm
```

Exit code: 0 confirmed by the risk desk; 1 recorded but not confirmed (no
bus, or no running paper run answered); 3 refused (no `--confirm`, missing
reason).

## firm resume

Releases a kill switch (the only way to). Same path as `firm kill`: the
ledger, the bus, the risk desk's confirmation, an alert. Refused if no kill
switch is on for that market (or for all markets).

| Option | Meaning |
| --- | --- |
| `--market` | the market to resume |
| `--all` | release the global kill switch |
| `--reason` | why (required, recorded) |
| `--confirm` | required |
| `--wait` | seconds to wait for the risk desk's confirmation (default 10) |
| `--no-bus` | only record it |
| `--config` | config root |
| `--state-root` | the paper run's state and ledger |

```bash
uv run firm resume --market crypto --reason "checked: feed fine" --confirm
```

## firm bus

The message bus between desks (NATS with JetStream). Settings in
`config/bus.yaml`: loopback host and port, stream, retention, heartbeat and
decision timeouts.

### firm bus up

Starts a local `nats-server` in the foreground (Ctrl-C or SIGTERM stops it).
The first time it generates one login per desk into
`<state>/bus/credentials.json` (mode 600, never printed). Each desk may
publish only its own subjects and read only its own consumers; the server
enforces it. It creates the stream and the declared consumers, refuses to
start if the port is in use, and logs to `<state>/logs/bus.log`.

| Option | Meaning |
| --- | --- |
| `--config` | config root (`bus.yaml`) |
| `--state-root` | state folder (logins, JetStream store, log) |

### firm bus status

The stream (messages, bytes, sequence range) and each consumer (pending,
unacknowledged, redelivered). Says so if the bus isn't running.

| Option | Meaning |
| --- | --- |
| `--config` | config root |
| `--state-root` | state folder |

```bash
uv run firm bus status
```

## firm notify

Urgent alerts to the owner on Telegram: one chat, no commands read.

### firm notify chat-id

Lists the chats that wrote to your bot, to find your own chat ID. Send the
bot any message first. Needs `TELEGRAM_BOT_TOKEN` in `.env`; never prints it.

```bash
uv run firm notify chat-id     # then put TELEGRAM_OWNER_CHAT_ID=<id> in .env
```

### firm notify test

Sends a test urgent alert, prints how long delivery took, and records it in
the ledger.

| Option | Meaning |
| --- | --- |
| `--config` | config root (`notify.yaml`) |
| `--state-root` | ledger |

### firm notify unit-failed

Tells the owner that a systemd unit failed: one urgent alert with the command
that shows its log, recorded in the ledger. systemd runs it
(`deploy/systemd/firm-alert@.service`) when the daily data update fails. Exit 1:
not delivered; 2: no Telegram settings.

| Option | Meaning |
| --- | --- |
| `UNIT` | the unit's name, e.g. `firm-data-update` |
| `--config` | config root (`notify.yaml`) |
| `--state-root` | ledger |

```bash
uv run firm notify unit-failed firm-data-update
```

## firm research

The research floor (milestone 3, being built): dossiers, the owner's
briefs, and budgets. A **dossier** is one researcher's record for one
strategy, from brief to verdict, kept in the private store
(`<data root>/research/dossiers/`, never in git). Up to `researchers`
dossiers (`config/research.yaml`) run at once, oldest first; the rest wait.
Each keeps the budget it was opened with (trials, hours, tokens, cloud
spend) and is closed when it has spent one.

Only `firm research floor` runs researchers (a local model, Certo and
counted backtests); the other commands read or steer the floor.
Every change is an OWNER_COMMAND event in the ledger, and every stage change
a DOSSIER event (never the hypothesis or notes).

All take `--config` (config root, for `research.yaml`), `--root` (data
store) and `--state-root` (ledger).

### firm research start

Opens a dossier (stage `draft`) with a brief; it joins the queue. Prints its
ID and whether it runs or waits.

| Option | Meaning |
| --- | --- |
| `--brief` | the brief, as text |
| `--brief-file` | the brief, from a file (keep it out of the repo) |
| `--market` | market profile, e.g. `crypto` |
| `--instrument` | firm ID, e.g. `BTC-USD`; repeat for several |
| `--tf` | timeframes, e.g. `1d` or `1h,1d`; repeat |
| `--id` | dossier ID (default `d-<date>-<random>`) |
| `--config`, `--root`, `--state-root` | as above |

```bash
uv run firm research start --brief "momentum on BTC after breakouts" \
    --market crypto --instrument BTC-USD --tf 1h,1d
```

### firm research list

Every dossier: stage, running / waiting / paused, budget used against
budget, the brief; then the floor brief.

| Option | Meaning |
| --- | --- |
| `--config`, `--root`, `--state-root` | as above |

### firm research show

One dossier in full: brief, budget used, hypothesis and why, code (by
hash), trials, verdicts, notes, why it closed.

| Option | Meaning |
| --- | --- |
| `DOSSIER` | the dossier ID |
| `--config`, `--root`, `--state-root` | as above |

```bash
uv run firm research show d-xxxxxxxx-xxxxxx
```

### firm research pause

Stops a dossier from running; it gives up its place to the next in the
queue. Its budget doesn't run while paused.

| Option | Meaning |
| --- | --- |
| `DOSSIER` | the dossier ID |
| `--reason` | why (recorded) |
| `--config`, `--root`, `--state-root` | as above |

### firm research resume

Lets a paused dossier run again (it goes back in the queue by age).

| Option | Meaning |
| --- | --- |
| `DOSSIER` | the dossier ID |
| `--config`, `--root`, `--state-root` | as above |

### firm research redirect

A new brief. A dossier still in `draft` just takes it. A started one is
closed ("redirected to ...") and a new, linked dossier opens with the new
brief, because a hypothesis is locked once research starts.

| Option | Meaning |
| --- | --- |
| `DOSSIER` | the dossier ID |
| `--brief`, `--brief-file` | the new brief |
| `--config`, `--root`, `--state-root` | as above |

### firm research close

Closes a dossier for good, with a reason.

| Option | Meaning |
| --- | --- |
| `DOSSIER` | the dossier ID |
| `--reason` | why (required, recorded) |
| `--config`, `--root`, `--state-root` | as above |

### firm research brief

Shows the floor brief (the owner's standing direction for every
researcher, e.g. "stay uncorrelated with the daily MA strategy"), or sets or
clears it. The last one set counts.

| Option | Meaning |
| --- | --- |
| `--text` | the new floor brief |
| `--file` | the new floor brief, from a file |
| `--clear` | remove it |
| `--config`, `--root`, `--state-root` | as above |

```bash
uv run firm research brief --text "prefer 1h and 4h; stay uncorrelated with the daily MA"
uv run firm research brief            # show it
```

### firm research floor

Runs the researchers: one tick at a time, each running dossier's researcher
takes one step (hypothesis through the local model, code through Certo in
its sandbox, counted research backtests, then one submission to the
verifier). Backtests are few on purpose, since each one raises the bar for
every strategy: the strategy's own defaults (from the brief) first, then
what the model proposes; the defaults are submitted unless a variant's
research Sharpe is higher by more than 0.25. Every passing verdict goes
through the promotion gate (`firm paper promote`, below) and the owner hears
its decision. It stops when no dossier is left to run, or keeps waiting with
`--wait`. Owner commands (`pause`, `close`, `redirect`, `start`, the
dashboard's buttons) apply at the next tick, so a running floor is steered
from another terminal. Only one floor runs at a time (a lock in the state
root); a second one exits with code 3. A tick that fails (model server or
Certo down) is retried after a growing pause; after three failures in a row
the floor stops with exit code 1, and the dossiers keep their state.
Ctrl-C or SIGTERM stop it (exit 130). Researchers see only datasets built
entirely from real downloads, unless `--synthetic-ok` (for a scratch demo;
a verdict on synthetic data can never deploy).

Needs Certo's settings (`private/certo-mcp.env`, [CERTO.md](CERTO.md)) and
the model server. Everything goes to `<state>/logs/research-floor.log`.

| Option | Meaning |
| --- | --- |
| `--wait` | when idle, keep waiting for new dossiers |
| `--poll-seconds` | how often an idle floor checks (default 60; also the back-off step) |
| `--max-ticks` | stop after this many ticks |
| `--certo-minutes` | time limit of one Certo code task (default 20) |
| `--certo-resumes` | times a Certo task that ran out of time is resumed, keeping its context, before the attempt counts as failed (default 2) |
| `--code-attempts` | Certo code tasks per dossier before the researcher gives up (default 3) |
| `--backtests` | research backtests per dossier before it submits (default 2: the strategy's own defaults first, then one variant the model proposes; each is a trial for the whole firm) |
| `--synthetic-ok` | also research on synthetic data (scratch demos only) |
| `--no-notify` | don't send the promotion gate's decisions to the owner's Telegram (sent when `TELEGRAM_BOT_TOKEN` and `TELEGRAM_OWNER_CHAT_ID` are set) |
| `--config`, `--root`, `--state-root` | as above |

```bash
caffeinate -is uv run firm research floor
tail -f state/logs/research-floor.log       # in another terminal
uv run firm research pause d-20261209-1a2b3c --reason "enough for today"
```

### Brief proposals from the senior quant

The **senior quant** is a Claude Code subagent (`.claude/agents/senior-quant.md`,
run with `/senior-quant` in Claude Code) that reads the web and the published
literature and proposes strategies for the floor to test. It changes nothing
itself: its proposals are YAML files the coding session saves under
`private/briefs/proposals/` (git-ignored). These commands check them, record
them in the private store (`<data root>/research/proposals/`) and turn the
ones you approve into dossiers. Every change is an OWNER_COMMAND. The
dashboard's Proposals panel does the same: read, approve, reject
([DASHBOARD.md](DASHBOARD.md#research)).

### firm research methods

The methods library: published method families with references, how the
firm can test each one, and their pitfalls (methods, not answers). Without a
query it lists every testable card and the families out of scope; with one,
the best matches by full text. Researchers get the matching cards for their
brief in the hypothesis prompt.

| Option | Meaning |
| --- | --- |
| `query` | words to search for (default: every card) |
| `--all` | also the cards not testable yet (and why) |
| `--limit` | cards for a query (default 5) |

```bash
uv run firm research methods
uv run firm research methods "volatility regime" --limit 2
```

### firm research proposals import

Checks proposal files strictly (unknown keys, an out-of-scope family such as
market making, an unknown market or timeframe are refused, with the reason)
and records the good ones. The same content twice is the same proposal.
Exit code 2 if any file was refused.

| Option | Meaning |
| --- | --- |
| `PATHS` | proposal files, or folders of `*.yaml` |
| `--config`, `--root`, `--state-root` | as above |

```bash
uv run firm research proposals import private/briefs/proposals/
```

### firm research proposals list

Every proposal: ID, status (`proposed`, `approved`, `rejected`), family,
market, timeframes, title, and the dossier it became.

| Option | Meaning |
| --- | --- |
| `--status` | only `proposed`, `approved` or `rejected` |
| `--config`, `--root`, `--state-root` | as above |

```bash
uv run firm research proposals list --status proposed
```

### firm research proposals show

One proposal in full, as the brief the researcher would read.

| Option | Meaning |
| --- | --- |
| `PROPOSAL` | the proposal ID |
| `--config`, `--root`, `--state-root` | as above |

### firm research proposals approve

Opens a dossier (stage `draft`) with the proposal as its brief, on the
proposal's market, instruments and timeframes; it joins the queue.

| Option | Meaning |
| --- | --- |
| `PROPOSAL` | the proposal ID |
| `--id` | dossier ID (default `d-<date>-<random>`) |
| `--config`, `--root`, `--state-root` | as above |

```bash
uv run firm research proposals approve p-20261120-xxxxxxxx
```

### firm research proposals reject

Turns a proposal down. The reason is recorded and the senior quant sees it
next time, so it doesn't propose the same thing again.

| Option | Meaning |
| --- | --- |
| `PROPOSAL` | the proposal ID |
| `--reason` | why (required) |
| `--config`, `--root`, `--state-root` | as above |

### firm research proposals context

Prints everything the senior quant may know: what the firm can test (spot,
bars, the verifier's checks), each market's costs (public fee schedules),
which real series the store holds (instrument, timeframe, venue; no dataset
versions), and past proposals with their status. With `--outcomes` it adds,
for each approved proposal, the dossier's stage, each verdict's outcome and
the names of the checks that didn't pass; nothing else (no metrics,
parameters or code). That is private data going to a cloud model, under the
owner's standing opt-in (DECISIONS.md, 2026-11-20), and each such run is an
OWNER_COMMAND recording the egress.

| Option | Meaning |
| --- | --- |
| `--outcomes` | add the outcomes of approved proposals (logged egress) |
| `--config`, `--root`, `--state-root` | as above |

```bash
uv run firm research proposals context --outcomes
```

## firm dashboard

The owner's web dashboard: the research floor (see and steer dossiers), the
paper run (account, P&L, price chart with fills, feeds, risk), the ledger
and this command reference, with live updates and panels you can arrange.
Loopback only, unless you serve it with `--home-network`. Its only trading action is the owner's **kill switch** (and
its release), the same as `firm kill` / `firm resume`; it can't place, size
or cancel an order or change risk limits. **How to turn it on,
log in and use each view: [DASHBOARD.md](DASHBOARD.md).** To preview it on
synthetic data: `scripts/dashboard_demo.py` ([Scripts](#scripts)).

Login is a token in `<state>/dashboard/token` (mode 600, made on first use).
Open the URL `firm dashboard url` prints: it sets the token as an HttpOnly
cookie and opens the page. Scripts can send `Authorization: Bearer <token>`.

### firm dashboard serve

Serves the dashboard in the foreground (Ctrl-C stops it).

| Option | Meaning |
| --- | --- |
| `--host` | loopback only (default `127.0.0.1`); anything else is refused |
| `--home-network` | answer other machines at home at `http://<host>.local:<port>`: IPv4, private addresses only, login still needed ([limits](DASHBOARD.md#8-from-another-machine)) |
| `--port` | default `$FIRM_DASHBOARD_PORT` (in `.env`), else 8765 |
| `--config` | config root (`research.yaml`) |
| `--root` | data store (dossiers, instrument records) |
| `--state-root` | state: ledger, token |

```bash
uv run firm dashboard serve
uv run firm dashboard serve --home-network
```

API (all need the token): `GET /api/research`, `GET /api/research/<id>`,
`POST /api/research` (start), `POST /api/research/<id>/pause | resume |
redirect | close`, `PUT /api/research/brief`, `GET /api/paper`,
`GET /api/paper/chart?market=&venue=`, `GET /api/ledger?after=<seq> |
before=<seq>&limit=<n>`, `GET /api/meta`, `GET /api/commands`,
`GET | PUT /api/layouts/<research|trading>`, `GET | POST /api/killswitch`
(state; kill or resume, with `confirm` repeating the market or `ALL`),
WebSocket `/api/live` (new
ledger events as they are written). Changes need a JSON body; research
changes are OWNER_COMMAND events in the ledger, "via dashboard".

### firm dashboard url

Prints the one-click login URL, which **contains the token**: open it in
your browser, don't paste it anywhere else.

| Option | Meaning |
| --- | --- |
| `--home-network` | the link for other machines at home (`<host>.local`) |
| `--port` | the port `serve` uses (default `$FIRM_DASHBOARD_PORT`, else 8765) |
| `--state-root` | state (where the token is) |

```bash
uv run firm dashboard url
```

## firm version

Prints the version (also `firm --version`).

---

## Scripts

Run with `uv run python scripts/<name>` (shell scripts directly).

| Script | What it does |
| --- | --- |
| `download_data.py` | The original downloader; `firm data fetch` does the same and builds the dataset version. Both refuse while bars come from the warehouse (`config/data/source.yaml`, read from `--config`). Public market data from a provider into the data store, with a sidecar per download. `--providers` lists them. Options: `--provider`, `--symbol` (as the provider spells it), `--instrument` (firm ID), `--venue`, `--asset-class crypto\|equity`, `--quote`, `--tf`, `--since`, `--until`, `--listed-at` (needed the first time), `--trades-pages N`, `--root`, `--dry-run`. |
| `certo-mcp` | Starts Certo's MCP server for the firm on stdio (the research manager runs it; run by hand to check it starts): the model on the DGX, rooted in `<data root>/research/certo`. Settings in `private/certo-mcp.env` (from `certo-mcp.env.example`). See [CERTO.md](CERTO.md). Run directly: `scripts/certo-mcp`. |
| `certo-host` | On the machine that runs Certo for a floor elsewhere (the DGX): the SSH key's forced command. Accepts only `serve` (the sandboxed Certo MCP server on stdio), `prepare <project>` and `fetch <project>` (the project's files as a tar). Set `FIRM_CERTO_SSH` on the floor's machine to use it. See [CERTO.md](CERTO.md) section 7. Run through SSH: `ssh certo-dgx prepare check`. |
| `dashboard_demo.py` | Builds a demo for the dashboard from synthetic data only (a store, a real verification of the example strategy, a paper-run history with fills, dossiers in every stage). `--out DIR` (default `data-demo-dashboard`, git-ignored), `--force` to replace it. Prints the `firm dashboard serve` command for it. See [DASHBOARD.md](DASHBOARD.md#2-try-it-on-demo-data-first). |
| `bus_smoke.py` | Starts a throwaway `nats-server` (a free port, a temporary folder: never your running bus) exactly as `firm bus up` does and checks the bus end to end: the order path, heartbeats, durable delivery, alerts, the kill switch (a kill sent while risk was down still arrives; only control may send one), and that the server refuses what the permission table forbids. Run after changing `src/firm/bus/`. |
| `check_repo.py` | The public-repo guard: no data, secrets, machine paths, big files, or strategy code outside `examples/strategies/`, `src/` and `tests/` (agent strategies live in the private store). `--staged` (pre-commit hook) or `--all` (CI). |
| `firm-remote <firm args>` | From a development machine: runs `uv run firm <args>` in the firm's folder on the machine that holds the firm, over ssh, every argument quoted intact. Host alias and folder in `private/firm-host.env` (from `firm-host.env.example`). The `/firm-*` console commands use it when that file exists. Run directly: `scripts/firm-remote paper status`. |
| `install_paper_service.sh <name>` | Linux only: installs the `firm-paper@<name>` systemd user unit and its config file, the bus unit and the daily data timers (see `deploy/README.md`). Starts nothing. |
| `alert_on_failure.sh <unit>` | Linux only: a Telegram alert when that systemd user unit fails, e.g. `scripts/alert_on_failure.sh fdata-sync` for the warehouse's daily sync. Adds one drop-in; starts nothing (see `deploy/README.md`, 4c). |

```bash
uv run python scripts/download_data.py --providers
uv run python scripts/download_data.py --provider kraken --symbol XBTUSD \
    --instrument BTC-USD --tf 1d --dry-run
```

## Exit codes

| Code | Meaning |
| --- | --- |
| 0 | success (verify: pass) |
| 1 | failure (verify: fail; ledger verify: broken chain; replay: signals differ; paper run: stopped by a failure, or the bus isn't running) |
| 2 | verify: unverified; other commands: missing input (e.g. no Telegram token, a journal that was never built) |
| 3 | error (bad input, missing file, config problem) |
| 4 | paper run refused by the deployment gate: a supervisor must not retry |

## Where things are written

| Path | What |
| --- | --- |
| `$FIRM_DATA_ROOT` (`./data`) | `raw/`, `normalized/`, `datasets/`, `reference/`, `golden/` |
| `<state>/ledger.sqlite` | the ledger |
| `<state>/reports/` | verifier reports (`v-....json`) |
| `<state>/journal.duckdb` | the trade journal |
| `<state>/bus/` | bus logins, server config, JetStream store |
| `<state>/logs/` | `paper-<market>-<venue>.log`, `bus.log` |
| `<state>/replays/` | `firm paper replay` scratch folders |
| `<state>/dashboard/token` | the dashboard login token (mode 600) |
| `<state>/dashboard/layouts/` | the dashboard's panel layouts, per view |
| `$FIRM_DATA_ROOT/research/` | private store: `strategies/<dossier>/`, `dossiers/<id>.jsonl`, `floor_briefs.jsonl` |
