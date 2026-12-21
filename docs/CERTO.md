# Certo in the firm

[Certo](https://github.com/alessioricco/certo) is the owner's coding-agent
harness: an agent works in a project on a local model, then Certo runs the
project's own tests and checks and gives a verdict. The firm's researcher
agent (milestone 3, M4) uses it to write strategy code.

How it runs (owner, 2026-11-19): **Certo's MCP server, started by the firm
itself** through the launcher `scripts/certo-mcp`, **on the Mac**, with the
**DGX's Ollama** as the model server. It speaks MCP over stdio, so only the
program that starts it can talk to it: no network port, no login needed,
and no Claude Code in between. Code stays on the Mac, in the firm's private
store, where the firm's sandbox applies; the models run on the DGX, at no
cloud cost.

## Contents

1. [Set it up](#1-set-it-up)
2. [Check that it answers](#2-check-that-it-answers)
3. [What the launcher does](#3-what-the-launcher-does)
4. [Rules](#4-rules)
5. [Models](#5-models)
6. [Cost and budgets](#6-cost-and-budgets)
7. [Certo on the DGX](#7-certo-on-the-dgx)
8. [Troubleshooting](#8-troubleshooting)

## 1. Set it up

Once per Mac:

1. **Certo 0.2.4 or later** on the Mac: an existing install
   (`certo --version`), or a checkout of its repository with its own
   environment.
2. **Your settings**, in a git-ignored file (the repository is public, so
   the DGX's address and your paths never go in it):
   ```bash
   cp scripts/certo-mcp.env.example private/certo-mcp.env
   ```
   and edit `private/certo-mcp.env`:
   ```bash
   CERTO_LLM_BASE_URL=http://<dgx-host>:11434   # required: the DGX's Ollama (as LOCAL_LLM_HOST_BACK in .env)
   CERTO_BIN=/path/to/certo                     # if certo isn't on the PATH
   ```
   The other settings have defaults (below); set them here to change them.
3. Nothing else: the research manager starts `scripts/certo-mcp` when it
   needs Certo. (The launcher is executable; after a fresh clone, check with
   `ls -l scripts/certo-mcp`, or `chmod +x scripts/certo-mcp`.)

## 2. Check that it answers

The launcher waits for MCP messages on its input, so running it by hand
only prints its start line on stderr and waits (Ctrl-D or Ctrl-C ends it):

```bash
scripts/certo-mcp
#   Certo MCP server on stdio. Projects: <data root>/research/certo; root: <same>
```

If it prints an error instead, see [Troubleshooting](#8-troubleshooting).
A full check (Certo's version, its model, one small real call to the model
on the DGX) needs an MCP client speaking to it; the research manager's own
check comes with the researcher loop. Checked on 2026-11-19: Certo 0.2.5
answered, and `qwen3.8:27b` on the DGX replied in about 11 seconds at
36 tokens per second, cost £0.

## 3. What the launcher does

`scripts/certo-mcp` reads `private/certo-mcp.env` (or the file named by
`FIRM_CERTO_SETTINGS`, or the environment), then starts
`certo mcp --root <workspace>` with these settings, for this server only
(everything else comes from Certo's usual settings files):

| Setting | Default | Meaning |
| --- | --- | --- |
| `CERTO_LLM_BASE_URL` | required | the DGX's Ollama, `http://<dgx-host>:11434` |
| `CERTO_LLM_MODEL` | `ollama/qwen4:35b-a3b-q4_K_M` | the server's default model: the research role's Ollama model (its fallback; a test keeps them equal). Every task names its model anyway |
| `CERTO_LLM_TIMEOUT_SECONDS` | `1200` | one model call |
| `CERTO_MAX_TASK_SECONDS` | `3600` | one task |
| `CERTO_BIN` | `certo` | the Certo executable |
| `FIRM_CERTO_WORKSPACE` | `<data root>/research/certo` | Certo's projects folder and its only root (also `CERTO_PROJECTS_DIR`) |
| `FIRM_CERTO_SSH` | unset | the Mac only: run Certo on another machine through this SSH host (section 7) |
| `FIRM_CERTO_MODEL_URL` | unset | set by the firm inside the Linux sandbox only: replaces `CERTO_LLM_BASE_URL` with the relay on Certo's own loopback |
| `FIRM_CERTO_EXTRA_MODEL_URLS` | unset | more model servers Certo may reach from its sandbox, a comma list of `http://<host>:<port>[/path]` (e.g. the fast server, section 5): one more open port on macOS, one more relay pair on Linux. Explicit on purpose: never read from Certo's models file, which may list cloud servers |
| `CERTO_MODELS_FILE` | unset | Certo's models file, when it isn't in Certo's settings folder (`~/.config/certo/`); passed to Certo and made readable in its sandbox |
| `LOCAL_LLM_HOST` | unset | where *this* machine reaches the fast OpenAI-compatible server, with its `/v1`: the researcher's own model calls use it, and the floor probes it before each Certo task. Unset: those go to Ollama. Its Ollama fallback is `LOCAL_LLM_HOST_BACK` (in `.env`; `CERTO_LLM_BASE_URL` when unset). The old names `OPENAI_LOCAL_HOST` and `OLLAMA_HOST` still work when the new one is unset |

The workspace is in the private store: git-ignored, backed up with it, one
project folder per research dossier. Nothing goes to stdout but MCP
messages: errors go to stderr.

## How the firm talks to Certo

The research manager is the MCP client (`firm.models.certo.CertoServer`):

- **One server, always.** Before it starts `scripts/certo-mcp` it takes an
  exclusive lock on the workspace (`.firm-certo.lock`); a second server,
  from the same process or another, is refused with a message naming the
  process that holds it. The operating system releases the lock if that
  process dies, so a crash never leaves it stuck.
- **One task at a time**: a local Ollama serves one model at a time, so the
  floor queues Certo tasks even with several researchers.
- **Every task names the local model** and never lets Certo choose or
  escalate (`auto_model`, `escalate`), and runs no independent tests.
- **Every task is recorded** in the ledger when it ends, as a model call for
  its dossier: run ID, verdict, tokens, time. The dossier's budget counts it.
- **A run lives in the server's memory.** If the floor stops mid-task, the
  task stops with it; on restart the floor continues it (`run_resume`)
  rather than starting over.

The server's own messages (stderr) go to `<workspace>/.firm-certo.log`.

## The sandbox Certo runs in

Certo is a guard rail, not a sandbox (its own docs): its agent runs commands
as you. So the firm starts `scripts/certo-mcp` inside the operating
system's sandbox (owner, 2026-11-19; `firm.sandbox.certo`). The rules were
found by running Certo in it and are as tight as Certo allows:

| | Allowed | Everything else |
| --- | --- | --- |
| Network | out to the model server's port (the DGX's Ollama), and name lookup | blocked: no PyPI, no web (Seatbelt filters by port, not host) |
| Writing | the Certo workspace, a private temporary folder, the terminal devices Certo's agent opens, `~/.openhands` (the agent engine's state) | blocked |
| Reading | the workspace, Certo's install and `~/.config/certo`, the launcher and its settings file, the firm's Python packages, and the names (not contents) of the folders above the workspace | your home folder, the repository (and its `.env`), the data store and the state are hidden |

Two things make this work without internet:

- **Each dossier's project is prepared before Certo starts**
  (`firm.research.certo_projects.prepare_project`): a `.venv` linked to the
  firm's own packages (pandas, numpy, pytest), which Certo uses as it is, and
  a `pytest.ini` that stops pytest at the project (it would otherwise climb
  into the hidden repository).
- **The launcher starts Certo inside its workspace**, because Certo reads a
  `.env` in its current folder, and the firm's `.env`, with its keys, is in
  the repository's root. (Found when the sandbox blocked that read.)

Checked live (2026-11-19): a small generic task ran inside the sandbox and
Certo verified it (pytest passed) in 78 s and 104k tokens, recorded as the
dossier's model call.

On Linux (the DGX), bubblewrap can't open one port and close the rest of
the network, so Certo gets **no network at all**, only its own loopback,
and reaches the model server through two small relays of the firm's
(`firm.sandbox.relay`): one inside the sandbox listens on
`127.0.0.1:<model port>`, one outside forwards a Unix socket in Certo's
temporary folder to the model server. They forward bytes and read nothing.
The rest is the same as on the Mac: home, repository, data store and state
hidden (empty and read-only), writes only to the workspace, the temporary
folder and `~/.openhands`. Checked on the DGX (2026-12-12) with a probe:
the planted secret unreadable, writes outside the workspace refused, the
internet blocked, the model reached through the relays. Where no sandbox
works, the firm refuses to start Certo.

## 4. Rules

From [CLAUDE.md](../CLAUDE.md) and [SPEC.md](SPEC.md) ("Certo on the DGX"):

- **Never expose `certo mcp` or `certo serve` on a network port**: neither
  has a login. `certo mcp` speaks over stdio; from another machine, reach it
  over SSH.
- **The workspace holds no secrets**, no risk config, no `.env`, no ledger:
  Certo is not a sandbox. The firm runs it inside the OS sandbox above, and
  never starts it unsandboxed.
- **Local models only.** Certo has no switch forbidding cloud models, and it
  also reads your global `~/.config/certo/models.yaml`. The firm always names
  the local model for a task and never asks Certo to escalate up a ladder
  (the egress gate, firm rule 8).
- **Claude Code never sends Certo private strategy work.** Claude Code runs
  on a cloud model; strategy tasks start only from the firm's own research
  manager.
- **Certo's verdict is about the code** (its tests and build pass). The
  firm's verifier still judges the strategy.

## 5. Models

Pulled on the DGX (2026-11-19; qwen4 added since): `qwen4:35b-a3b-q4_K_M`, `qwen3.8:27b`, `qwen3-coder:30b`,
`devstral-small-2:24b`, `gpt-oss:20b`, `nemotron-3.5-lightning:30b`,
`gemma4:31b`, `gemma3:4b`, `d3:27b`.

The research role uses **`qwen4:35b-a3b-q4_K_M`** (owner, 2026-12-12; it
was `qwen3.8:27b` from 2026-11-19). On the same generic Certo task (two
pandas indicators with tests), run twice on each: qwen4 wrote correct,
verified code both times (6.6 and 7.6 minutes); qwen3.8 once (6.9 minutes),
and once kept writing its tool calls as plain text and stopped with no code.
qwen4 isn't faster: it takes more steps and two to four times the tokens.
The owner prefers reliability over speed. Two runs each is a small sample. The SPEC's
candidate `gpt-oss:120b` isn't pulled; the SPEC also says Certo's benchmark
on the firm's own tasks should pick the final model, so others can be
compared later.

**Reasoning effort (2026-12-14).** Certo sends an Ollama model no reasoning
setting by default, and qwen4 then thinks before every step; on a strategy
task it used Certo's whole 20 minutes thinking, without a tool call, three
times. The research role sets `reasoning_effort: minimal` in
`config/models.yaml`; the firm passes it with every Certo task, and LiteLLM
turns it into Ollama's `think: false` (low, medium and high mean `think:
true`). With it, the generic task above verified twice (4.3 and 8.3 minutes),
both checked against an independent implementation. Remove the line to let
the model think again. A task that runs out of time is resumed up to twice
(`firm research floor --certo-resumes`) before it counts as a failed attempt.

**A faster server first, Ollama as the fallback (owner, 2026-12-18).** The
DGX also serves the same qwen4 on an OpenAI-compatible server on port 8001,
about 110 tokens a second; it answered a one-word prompt in 0.8 s where
Ollama took 16 s. The research role names it first (`provider:
openai_local`, `model: qwen4`, `reasoning_effort: none`, its word for no
thinking) and keeps Ollama as its `fallback` in `config/models.yaml`:

- **Certo tasks** name the fast model by its entry in Certo's models file
  (`certo_model: qwen4-turing-fast`; the entry holds the address, as Certo's
  MCP never takes one from a client; Certo 0.2.7 or later). Before each task
  the floor asks the fast server whether it answers (`GET /v1/models`, the
  model listed and awake) where `LOCAL_LLM_HOST` is set; if it doesn't,
  the task goes to Ollama at once. A run that ends because of its model
  (state `error`, no verdict, or `stuck`), or that Certo refuses, runs again
  on Ollama, and the note says why. A verdict about the code (failed checks,
  out of time) is never retried on the other model. The next task tries the
  fast one again.
- **Ollama is named by its LiteLLM id** (`ollama/qwen4:35b-a3b-q4_K_M`) on the
  launcher's default server, so the fallback works even with no models file.
  A Certo older than 0.2.7 runs every task on it, and the ledger says so.
- **The researcher's own calls** (the hypothesis) go through the gateway to
  the fast server, then to Ollama if the call fails or `LOCAL_LLM_HOST`
  isn't set. Both attempts are MODEL_CALL events. A refusal by the egress
  gate is never routed around.

Certo's models file on the machine that runs Certo (the DGX:
`~/.config/certo/`, readable in the sandbox; or a file named by
`CERTO_MODELS_FILE`). The address is as Certo sees it: on the DGX, its own
loopback, which the Linux sandbox relays:

```yaml
# ~/.config/certo/models_list.yaml: a model Certo's own list doesn't have
models:
  - name: qwen4-turing-fast
    model: hosted_vllm/qwen4      # LiteLLM's provider for a self-hosted OpenAI-compatible server
    reasoning_effort: ''
    timeout_seconds: 900
    context_tokens: 131072
    ratings: {reasoning: 2, precision: 3, code: 3, writing: 3, speed: 3, cost: 5}
```

```yaml
# ~/.config/certo/models.yaml: where it is
models:
  - name: qwen4-turing-fast
    base_url: http://127.0.0.1:8001/v1
```

and in that machine's `private/certo-mcp.env`, the port for the sandbox:
`FIRM_CERTO_EXTRA_MODEL_URLS=http://127.0.0.1:8001/v1`. On the Mac, in its
`private/certo-mcp.env`: `LOCAL_LLM_HOST=http://<dgx-host>:8001/v1`.
Check on the DGX with `certo check`: the model is listed and enabled.

## 6. Cost and budgets

- Local models cost £0 in money, and Certo's accounting says so, which also
  means Certo's money limit (`CERTO_MAX_TASK_COST`) does nothing for them.
  Their real cost is DGX time and tokens.
- So runs are capped by time (`CERTO_MAX_TASK_SECONDS`, and
  `CERTO_LLM_TIMEOUT_SECONDS` per call), and each research dossier by its
  own budget in `config/research.yaml`: trials, hours, tokens, cloud spend
  (£0). Certo reports each run's tokens, which count against the dossier.
- Certo's independent tests roughly double a run's cost: off by default for
  the researcher.
- A local Ollama serves one model at a time: research tasks run one at a
  time.

## 7. Certo on the DGX

Certo can run on the DGX, next to the models, while the research floor stays
on the Mac (owner, 2026-12-12). The floor reaches it over SSH with a key that
may only run the firm's `scripts/certo-host`, which accepts three requests:

| Request | Does |
| --- | --- |
| `serve` | Certo's MCP server on stdio, inside the DGX's OS sandbox (bubblewrap, no network but the relay to the model), one at a time |
| `prepare <project>` | makes the project folder and its `.venv` there |
| `fetch <project>` | sends the project's files back as a tar (not its `.venv`, caches or Certo's checkpoints) |

After each task the floor copies the project back into the Mac's private
store, which stays the copy the firm reads and verifies: Certo's MCP tools
report which files a run changed but can't return their contents. The model
is still named by the Mac on every task, and every task is still recorded in
the Mac's ledger. The DGX holds Certo's projects only: no data store, state,
ledger or keys.

**Set it up (once):**

1. On the DGX, a checkout of the firm (code only), with its environment:
   `git clone ... /path/to/firm && cd /path/to/firm && uv sync --extra dev`
   (the dev extras bring pytest, which Certo's checks run in each project;
   without them `prepare` refuses, as Certo can't install it offline).
2. Its settings, in that checkout's git-ignored `private/certo-mcp.env`
   (the model server is local there):
   ```bash
   CERTO_LLM_BASE_URL=http://127.0.0.1:11434
   CERTO_BIN=/path/to/certo
   ```
3. bubblewrap must be allowed to create user namespaces. On Ubuntu 24.04,
   with `kernel.apparmor_restrict_unprivileged_userns = 1`, it isn't, and
   the firm refuses to start Certo there (`no working OS sandbox`); the
   AppArmor log shows `bwrap` denied `net_admin`. One fix is an AppArmor
   profile for `bwrap` that allows `userns` (your system's choice; needs
   sudo). Check with `bwrap --unshare-all --ro-bind / / true`.
4. On the Mac, a key for this only, and on the DGX its line in
   `~/.ssh/authorized_keys`, restricted to the launcher:
   ```text
   command="/path/to/firm/scripts/certo-host",restrict ssh-ed25519 AAAA... firm-floor
   ```
   and a host alias for it in the Mac's `~/.ssh/config` (say `certo-dgx`).
5. On the Mac, in `private/certo-mcp.env`, keep `CERTO_LLM_BASE_URL` (the
   researcher's own model calls use it) and add:
   ```bash
   FIRM_CERTO_SSH=certo-dgx
   ```
   Without `FIRM_CERTO_SSH`, Certo runs on the Mac as before.

Check it: `ssh certo-dgx prepare check` prints nothing and exits 0;
`ssh certo-dgx shell` is refused.

## 8. Troubleshooting

| Symptom | What to do |
| --- | --- |
| `CERTO_LLM_BASE_URL: set CERTO_LLM_BASE_URL (Ollama on the DGX, ...) in <file>` | Create `private/certo-mcp.env` from `scripts/certo-mcp.env.example` and set the DGX's address. |
| `exec: certo: not found` | Set `CERTO_BIN` in `private/certo-mcp.env` to your Certo executable. |
| `permission denied: scripts/certo-mcp` | `chmod +x scripts/certo-mcp` |
| The model doesn't answer | Is Ollama on the DGX reachable? `curl http://<dgx-host>:11434/api/tags` lists its models; is the research model (`config/models.yaml`) among them? |
| A task stops after an hour | `CERTO_MAX_TASK_SECONDS` (default 3600): split the task, or raise it in `private/certo-mcp.env`. |
