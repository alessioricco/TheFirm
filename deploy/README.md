# Running a paper strategy unattended (Linux box)

The unattended run (milestone 2, phase H) uses `firm paper run` under a systemd
**user** unit on the always-on Linux box. It runs one verified strategy on
one market until stopped, restarts after a crash or a reboot, and records
everything in that machine's ledger.

Nothing here places a real order: `live_trading` is false and the only
adapter is the paper simulator.

## 1. The checkout

```bash
git clone https://github.com/alessioricco/TheFirm.git firm && cd firm
uv sync --frozen
uv run pytest -q                    # must be green on this machine
```

## 2. The stores

The run needs two stores on the box, both outside the repo:

- **Data store** (`FIRM_DATA_ROOT`). The deployment gate checks that the
  verdict's dataset is all real `api` captures, so the box needs that
  dataset's manifest, its normalised files, the raw `*.meta.json` sidecars
  and `reference/` (whose instrument records must name the live stream's
  symbol, e.g. `coinbase_ws`; `firm data add-symbol` records one, and the
  run refuses to start without it). The simplest way is to copy the whole store:
  `rsync -a <mac-store>/ box:<data-root>/`. While the run is going, the
  live feeds add their own captures to it. Raw captures are write-once and
  content-named, so they can later be copied back with `rsync -a --ignore-existing`.
- **State root** (`FIRM_STATE_ROOT`). Start it **empty** except for the one
  report: `<state-root>/reports/<verdict>.json`. The run creates its own
  `ledger.sqlite` there. Don't copy the Mac's ledger: the box's ledger is
  the paper-trading record, and the research ledger (trials, out-of-sample
  openings) stays where research runs. See DECISIONS.md, 2026-11-17.

The verifier report is self-checking (its hash is the verdict ID), so a copy
that was changed in transit is refused.

## 3. Install

The machine running the paper service also needs the NATS server
(`nats-server`, 2.10 or later): a release binary from
github.com/nats-io/nats-server/releases, on the `PATH`. Check with
`nats-server --version`. `firm paper run` talks through the bus by default
and refuses to start without it. The installer also writes
`firm-bus.service` (`firm bus up`); the paper unit wants it and starts after
it. `firm-bus.service` sets its own `PATH`: put nats-server in `~/.local/bin`
or a system folder such as `/usr/local/bin`. (At boot, before anyone logs in,
the user manager's own `PATH` does not include `~/.local/bin`.)


```bash
scripts/install_paper_service.sh crypto
```

This writes `~/.config/systemd/user/firm-paper@.service` and, if missing,
`~/.config/firm/paper-crypto.conf` (mode 600) from
`deploy/paper-run.conf.example`. Fill in the stores, the strategy file, the
verdict ID, the market, venue, instrument and timeframe: exactly what the
verifier passed. The gate refuses anything else.

Try it in the foreground first; the install script prints the command
(`--hours 0.1`, six minutes). That run opens the paper account in the box's
ledger, and the service carries on from it.

## 4. Run

```bash
sudo loginctl enable-linger "$USER"          # keep user units running when logged out
systemctl --user enable --now firm-paper@crypto
journalctl --user -u firm-paper@crypto -f    # what it is doing
```

- **Restarts.** On an error (a network outage at boot, a feed failure) the
  unit restarts after 60 seconds, forever. A gate refusal exits with code 4
  and is **not** retried. `systemctl --user status` shows it; fix the
  settings or the stores, then start it again.
- **Restart safety.** Balances and fills are rebuilt from the ledger. On
  start the history is loaded without deciding, so no bar is decided twice;
  but a bar that closed while the run was down is skipped, not decided late
  (for a daily strategy, being down across 00:00 UTC misses that day). Known gaps (TODO.md, "Paper-run
  follow-ups"): orders still open at a stop are lost, and the average entry
  price isn't rebuilt.
- **No timer.** The unit has no `--hours`, because each restart would reset
  it. Stop it by hand when the run is over.

## 4b. Retention of live trade captures

The paper run captures every trade its streams receive (Coinbase BTC-USD:
about a million a day). `firm-data-retention.timer` runs daily at 01:30 UTC:
`firm data purge --confirm` deletes live trade captures older than
`config/data/retention.yaml` allows (unless a dataset version cites them;
each deletion is listed in `<data root>/purges/`), then `firm data
compress-captures` compresses anything still stored uncompressed. A capture
left unreadable by a sudden power-off is listed in the log and left in place. If
the job fails, the owner is told on Telegram, as in 4c.

```bash
systemctl --user enable --now firm-data-retention.timer
systemctl --user list-timers firm-data-retention.timer
journalctl --user -u firm-data-retention -n 20
```

## 4c. Daily update of the bars

`firm-data-update.timer` runs `firm data update` daily at 06:30 London time,
an hour after the FinancialData warehouse's own sync: each imported series that
changed becomes a new dataset version (`config/data/source.yaml`; nothing is
downloaded with `bars: warehouse`). A series that fails is listed and the unit
ends as failed; running it again is safe. A failed run starts
`firm-alert@firm-data-update.service`, which tells the owner on Telegram
(`firm notify unit-failed`) and tries again every 5 minutes for about an hour if
the message can't be delivered. A run missed while the machine was
off happens at the next boot.

```bash
systemctl --user enable --now firm-data-update.timer
systemctl --user list-timers firm-data-update.timer
journalctl --user -u firm-data-update -n 20
```

**The warehouse's own sync.** If it fails, `firm data update` still succeeds and
finds nothing new. To hear about that too:

```bash
scripts/alert_on_failure.sh fdata-sync      # adds one drop-in; FinancialData's files aren't touched
```

One failed series is enough for an alert, also one the firm doesn't use. After
fixing the cause, run both again: `systemctl --user start fdata-sync`, then
`systemctl --user start firm-data-update`. A sync that never starts (its timer
switched off) doesn't fail, so it raises no alert.

## 4d. The dashboard on the home network

`firm-dashboard.service` serves the dashboard to the machines at home at
`http://<host>.local:<port>` (`FIRM_DASHBOARD_PORT` in `.env`, else 8765): IPv4
only, private addresses only, and the login token is still needed. Never
forward the port on the router. Safety and limits:
[DASHBOARD.md](../docs/DASHBOARD.md#8-from-another-machine).

```bash
systemctl --user enable --now firm-dashboard
.venv/bin/firm dashboard url --home-network     # your login link: keep it private
```

## 5. Stop and check

```bash
systemctl --user stop firm-paper@crypto      # SIGTERM: feeds close, "stopped" recorded
FIRM_STATE_ROOT=<state-root> uv run firm ledger verify   # hash chain intact
FIRM_STATE_ROOT=<state-root> uv run firm ledger show --tail 50
FIRM_STATE_ROOT=<state-root> uv run firm journal build   # one row per trade, from the ledger
FIRM_STATE_ROOT=<state-root> uv run firm journal show
```

Milestone 2's exit check is that every fill traces to a verdict ID. Each
fill names its order, and each order its verdict and risk decision; the
trade journal follows that chain for you, and every trade row carries its
verdict ID and risk decisions (`firm journal export` writes them to CSV or
Parquet, outside the repo).
