---
description: Review the planning docs against the code and each other; fix stale facts, file the rest as issues in the tracker.
---

Review the project's docs for drift. Read `CLAUDE.md`, `docs/SPEC.md`,
`TODO.md`, `ARCHITECTURE.md`, `DECISIONS.md`, `README.md`, `SKILLS.md`,
`docs/tasks/*.md`, `.claude/commands/*.md`, `.env.example`, and skim
`src/`, `tests/`, `config/`, `scripts/`.

Look for:

1. **Stale facts**: docs that describe code, files, commands or numbers
   that no longer exist or changed (test counts, paths, CLI flags, module
   names, milestone status).
2. **TODO.md hygiene**: items already done but unticked, done items whose
   follow-ups are missing, duplicates, contradictions with DECISIONS.md.
3. **SPEC deltas**: decisions in DECISIONS.md that differ from
   `docs/SPEC.md`. The SPEC is owner-only: list them for me, don't edit it.
4. **Missing decisions**: non-obvious behaviour in code with no
   DECISIONS.md entry.
5. **Public-repo hygiene**: anything in docs that reveals data, results,
   personal details or machine paths.
6. **Rules without tests**: golden rules or firm rules that tests don't
   enforce yet and that neither the tracker nor TODO.md tracks.

Fix plainly stale facts directly (one commit). Create an issue in the
tracker for everything else, with "Docs review" in the title. Files you can't write
(`.claude/`) become "Owner:" issues. Report what you fixed and what
you listed.
