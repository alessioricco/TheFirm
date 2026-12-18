# Skills for developing the firm

Claude Code commands and skills used to build this repository. They help the
coding session; they are not part of the firm. (The firm's own agents get
their skills through Certo.)

## Project commands (in git, `.claude/commands/`)

| Command | What it does |
|---|---|
| `/next-milestone [N]` | Plans, builds and checks one SPEC milestone, then stops and reports. |
| `/check-point-in-time PATH` | Audits code for lookahead and survivorship leaks. Changes no file. |
| `/add-market-profile NAME` | Adds a market (calendar, data, costs, broker) without touching core code. |
| `/add-venue-adapter VENUE` | Adds a broker or exchange behind the adapter interface; must pass the conformance suite. |
| `/certo-task WHAT` | Writes a Certo task file (`docs/tasks/`) with script-checkable acceptance criteria; no private data. |
| `/add-strategy NAME HYPOTHESIS` | Writes a strategy from the template, verifies it on synthetic then real data, reports the verdict as is; warns that every run is a trial. |
| `/firm-data [FILTER]` | What the data store holds: every series, its last closed bar and age, and what an update would fetch. Read-only. |
| `/firm-data-update [PROVIDER] [SYMBOL] [TF]` | Brings the downloaded series up to date (only new bars), builds their dataset versions, reports gaps and revisions. |
| `/firm-data-fetch PROVIDER SYMBOL INSTRUMENT [TF] [SINCE]` | Downloads a new series (dry run first; asks for the listing date rather than guessing) and builds its dataset version. |
| `/pre-push [TARGET]` | Checks everything about to be pushed to the public repo (guard, tests, lint, types, outgoing diff, commit emails). Never pushes. |
| `/firm-status` | The console's summary: what needs the owner, paper runs and P&L, the floor, bus and feeds. Read-only. See docs/CLAUDE_CODE.md. |
| `/firm-paper VERDICT [HOURS] [here]` | Preflight a verified strategy (verdict, file by hash, bus) and launch its paper run: commands for the owner's terminal, or a background run with `here`. |
| `/firm-dashboard [stop]` | Starts (or stops) the dashboard in the background; the owner gets the login link in their own terminal. |
| `/firm-floor [REQUEST]` | Shows the research floor and steers it on the owner's words (pause, close, redirect, approve a named proposal). |
| `/senior-quant [FOCUS]` | Asks the senior quant subagent (`.claude/agents/senior-quant.md`, web tools only) for strategy proposals, saves them under `private/briefs/proposals/` and imports them for the owner to approve. |
| `/review-docs` | Reviews the docs against the code: fixes stale facts, lists SPEC deltas and the rest in TODO.md. |

## Skills from Anthropic (downloaded, git-ignored)

From `anthropics/skills`, at a pinned commit, into `.claude/skills/`,
with `uv run python scripts/fetch_claude_skills.py` (the same script as
Certo's; the session sandbox can't write `.claude/`, so the owner runs it):

| Skill | License | Why, and when |
|---|---|---|
| `skill-creator` | Apache-2.0 | Writing and testing skills for the firm's research agents. Milestone 3. |
| `webapp-testing` | Apache-2.0 | Testing the web UI in a browser with Playwright. Milestone 4. |
| `mcp-builder` | Apache-2.0 | Building the read-only MCP endpoint on the control API. Milestone 4. |
| `frontend-design` | check license | A clean, non-generic look for the web UI. Milestone 4. |

Add a skill only when current work needs it. Check each skill's license at
the pinned commit before adding it.
