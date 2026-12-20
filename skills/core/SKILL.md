---
name: core
description: >
  Initialize and maintain Mycelium living repositories. Use when the user
  mentions Mycelium, living repos, crystallizing learnings or findings,
  recording decisions or settling which past decision still binds, installing
  conventions, tracking todo ideas, migrating an older Mycelium project, or
  managing the .living knowledge layer. Do not use for report writing, generic
  refactoring, brainstorming, git initialization, or ordinary folder
  organization.
---

# Mycelium — Living Repository Skill (Core)

## Bundled paths

In an initialized repository whose `.mycelium/helper.py` is Mycelium's intact
launcher shim (`# mycelium-helper-shim:v1`, matching the bundled shim), prefer
running bundled Mycelium helper scripts from the repository root via
`python3 .mycelium/helper.py <helper> [args...]` (for example,
`python3 .mycelium/helper.py recall_lessons --living-dir .living/ ...`;
no `P=$(cat .mycelium/plugin-root)` shell variables needed). If `.mycelium/helper.py`
is absent, modified/user-authored, or exits with a launcher/missing-dispatcher
diagnostic on stderr (which also returns exit 2 — never treat a launcher error
as a `status` helper's exit-2 answer, and never retry a helper's own post-dispatch
failure), fall back to `python3 "<plugin-root>/skills/core/scripts/<helper>.py" ...`
from the active skill bundle. Always resolve non-script paths beginning with
`skills/`, `network/`, or `todo/` (as well as pre-init `init_repo.py`,
`migrate_existing_repos.py`, `validate_review_report.py`, and convention upgrades)
relative to the active Mycelium plugin root—two directories above this `SKILL.md`
(the directory holding `skills/`, `.claude-plugin/`, `.codex-plugin/`, or
`plugin.json`)—not relative to the user's working repository. Keep `.living/`,
`.mycelium/`, and project manifest paths relative to the user's repository.

When invoked, identify the mode the user needs, read its full protocol reference
when indicated, and follow it.

For dedicated workflows, route to the companion skills:
- `/mycelium:analyze` or `$mycelium:analyze` — start or continue an analysis
- `/mycelium:report` or `$mycelium:report` — generate a structured report
- `/mycelium:ideas` or `$mycelium:ideas` — brainstorm with disciplinary personas
- `/mycelium:transfer` or `$mycelium:transfer` — cross-pollinate learnings across sibling projects
- `/mycelium:harden` or `$mycelium:harden` — turn one learning's `structural_mitigation_candidate` into a shipped test and mark it `structural`
- `/mycelium:review` or `$mycelium:review` — scientific review of code/analysis changes (supports `grill` mode)
- `/mycelium:codex-review` or `$mycelium:codex-review` — address Codex PR review comments branch-wide

---

## Mode Router

Read the linked reference file before executing a mode so every step and edge
case is followed faithfully.

### Mode: `init`
- **Trigger**: "set up mycelium", "initialize living repo", "restructure this repo"
- **Protocol**: Read `skills/core/references/modes-setup.md` (`Mode: init`).
- **Antigravity IDE, App or CLI**: Follow `skills/core/references/antigravity-init.md` for the authorized initial scaffold; for existing repos, audit and confirm the plan first.
- **Required opt-in prompts after scaffold**: scientific linters (`setup_linters.py`, recommend yes), workflow tool (`setup_workflow.py status`), and **claim ledger** (strongly recommend enabling `.living/claims.json` via `claim_ledger.py init`; see `skills/core/references/claim-ledger.md`; log opt-out in `.living/decisions.md` if declined).
- **Claude Code only**: after the scaffold, run `python3 .mycelium/helper.py setup_claude_science status` (`setup_claude_science.py`); when it exits 2, ask about the Claude Science core plugin as step 4d of `modes-setup.md` says, and never turn the plugin off without the user's yes.
- **Codex only**: Never write versioned cache paths into `.codex/hooks.json`; tell the user to trust all thirteen `mycelium@mycelium` plugin hooks in the Codex desktop app after its first start, then quit and restart Codex.

### Mode: `ingest`
- **Trigger**: "ingest dataset", "add data", "import data"
- **Protocol**: Read `skills/core/references/modes-setup.md` (`Mode: ingest`) and `skills/core/references/data-ingest-conventions.md`, place raw data in `data/raw/[dataset-name]/`, generate metadata, update `data/DATA_MANIFEST.md`, and run the Post-Action Hook Protocol.

### Mode: `install-convention`
- **Trigger**: "install convention", "add bioinformatics conventions", "install convention pack"
- **Protocol**: Read `skills/core/references/modes-setup.md` (`Mode: install-convention`) and `skills/core/references/marketplace-guide.md`. Install packs with `skills/core/scripts/install_convention.py`; never hand-edit `.living/conventions/ACTIVE_CONVENTIONS.yaml`.

### Mode: `crystallize`
- **Trigger**: "crystallize learnings", "review learnings", "extract patterns"
- **Protocol**: Read `skills/core/references/modes-knowledge.md` (`Mode: crystallize`) and `skills/core/references/skill-generation-guide.md`. Run `python3 .mycelium/helper.py detect_recurrence --living-dir <path>` to surface clusters (3+ related entries) and draft project conventions in `.living/generated-conventions/[name]/`.
5. **Promote transferable knowledge**: Follow step 5 of `Mode: crystallize` in `skills/core/references/modes-knowledge.md` via `python3 .mycelium/helper.py record_living_entry global` (generalized evidence only; never append to `~/.mycelium/knowledge/` directly).
6. Draft project-specific conventions in `.living/generated-conventions/[name]/` with `ORIGIN.md` and ask whether to contribute back.

### Mode: `crystallize-findings`
- **Trigger**: "crystallize findings", "extract findings", "log findings"
- **Protocol**: Read `skills/core/references/modes-knowledge.md` (`Mode: crystallize-findings`). Before writing to `.living/findings/`, run `claim_ledger.py gate-crystallize <claim_ids>` when `.living/claims.json` exists (or strongly recommend initializing it per `skills/core/references/claim-ledger.md`). Upsert rows via `upsert_table_row.py` and rebuild indices with `crystallize_findings.py`.

### Mode: `transfer`
- **Trigger**: "transfer knowledge", "cross-pollinate", "sync learnings", "knowledge transfer"
- **Protocol**: Dormant unless in a meta-project layout (parent `.living/` with ≥2 sibling `.living/` projects). Read `skills/core/references/modes-knowledge.md` (`Mode: transfer`) and delegate to `../transfer/SKILL.md` as a background subagent.

### Mode: `contribute` & `file-issue`
- **Trigger**: "contribute convention", "share back", "file issue", "report convention gap"
- **Protocol**: Manual workflows; read `skills/core/references/modes-knowledge.md` (`Mode: contribute` / `Mode: file-issue`).

### Mode: `recall`
- **Trigger**: "what do we know about X", "find learnings tagged Y", "fetch entry L-42", "/recall"
- **Protocol**: Run `python3 .mycelium/helper.py recall_lessons --living-dir .living/ [--tag T | --term 'text' | --id L-42 | --since YYYY-MM-DD | --follow]` instead of reading whole `.living/` logs. See `skills/core/references/modes-knowledge.md` (`Mode: recall`) for flags and `.living/INDEX.md` tag discovery.

## Mode: `decision-status`
- **Trigger**: "which decision is current", "what did we decide about X", "is this decision still binding", or ≥2 `.living/decisions.md` entries on one choice.
- **Protocol**: Follow `skills/core/references/decision-status.md`. The newest entry never wins by recency alone: resolve by explicit supersession, scope match, then compatible entries; ask the user about contested points only (one per message, max three per session), then append a `Resolution:` entry with `**Supersedes**:` and `**Resolved-by**:`. Never edit existing entries.

### Mode: `migrate`
- **Trigger**: "migrate this repo", "upgrade mycelium", "this is an old repo"
- **Protocol**: Read `skills/core/references/modes-setup.md` (`Mode: migrate`). Preview with `python3 skills/core/scripts/migrate_existing_repos.py --repo . --dry-run`, then run without `--dry-run` (idempotent).

### Mode: `todo-idea`
- **Trigger**: "todo idea", "add todo", "I have an idea", "track this for later", "/todo-idea"
- **Protocol**: Read `skills/core/references/modes-setup.md` (`Mode: todo-idea`). Create `todo/[kebab-name].md` from `todo/TODO_ITEM_TEMPLATE.md` and upsert `todo/TODO_REGISTRY.md` via `skills/core/scripts/upsert_table_row.py`.

### Mode: `knowledge-init`
- **Trigger**: "knowledge init", "set up knowledge", "initialize knowledge system", "progressive disclosure"
- **Protocol**: Read `skills/core/references/modes-setup.md` (`Mode: knowledge-init`) and run `skills/core/scripts/init_knowledge.py` + `generate_index.py`.

---

## Post-Action Hook Protocol

This section is the one full description of what to record after significant work (an analysis step, data ingestion, an algorithm, a report). The post-action hook does not repeat it: after the first analysis run of each work cycle it gives the facts only this session knows (the writer and registry commands, the session log and handoff paths, the session's start) plus the completion criterion, and points here.

**Completion criterion.** Before the turn ends, `.living/` reflects what the work taught and the handoff covers the session: the next session starts from these files, and Stop checks that `.living/` changed. When to write them is up to you; once the results are known is usually right, not after every command. A subagent records learnings, decisions and findings only (items 3 to 5), since it saw what the analysis showed; the agent that started it does the rest.

The session log the post-action hook names (`.living/log/<date>-<nnn>-<project>.md`) is hook-owned and append-only: append to it; never rewrite it (Stop needs its header). Rewriting it with a whole-file write drops the YAML frontmatter Stop finalizes, and Stop then blocks until the header is restored. The hook appends each analysis run's time, the repo-relative path of the script it ran (never its arguments) and its exit status (`pending (background job)` for a background launch, `unknown` when the host reports none; Claude's failed runs are only in the lineage record); add a one-line note of what the runs showed.

Write `.living/` entries with `python3 .mycelium/helper.py record_living_entry learning` (or the `decision` or `finding` subcommand; `--help` on each lists its fields): it validates the fields, takes the file lock, and appends without rewriting the file. The templates in `skills/core/templates/` remain the format reference for anything written by hand. Routing: how the tool, pipeline or code behaves goes to `.living/learnings.md`; what the data or analysis showed about the domain goes to `.living/findings/{topic}.md`; a design choice goes to `.living/decisions.md`.

What the criterion covers, as applicable:

1. **Update manifests**: Update the relevant manifest (`ANALYSIS_MANIFEST.md`, `DATA_MANIFEST.md`, etc.) with new/changed entries.
2. **Update documentation**: Update or create the `UPPER_SNAKE_CASE.md` file in the affected subfolder with current status, key findings, and open questions.
3. **Log decisions**: If a non-obvious choice was made, append to `.living/decisions.md` using the decision log template. Set `**Status**:`. If the choice replaces an earlier entry, name that entry in `**Supersedes**:` by date and exact heading title, never by a positional `D-N` ID; never edit the earlier entry. If entries on the choice disagree, settle them with `decision-status` first.
4. **Log learnings**: If something unexpected was learned (gotcha, edge case, failure), append to `.living/learnings.md` using the learning entry template. Set `mitigation_type` (`structural | convention | ambient-awareness`) and `structural_mitigation_candidate` (concrete test/invariant). Derive `mitigation_type` by the rule in `skills/core/templates/learning-entry.md`: `structural` if a shipped test, assertion, type constraint, frozenset, or schema validation enforces it; otherwise `convention` if a `.living/conventions.md` entry covers it; otherwise `ambient-awareness`. A candidate that has not shipped does not count; `$mycelium:harden` ships the test and then marks the entry `structural`. **Knowledge promotion**: For transferable learnings, also record with `python3 .mycelium/helper.py record_living_entry global`, keeping the learnings.md title verbatim (the daily knowledge audit matches promoted learnings to their source by title, ignoring only case and punctuation, so a reworded title is offered again), with a generic `--evidence` and `--when-useful` (it refuses paths, non-public URLs, and project names). Never append to `~/.mycelium/knowledge/` directly. <!-- develop-lint: allow copied-rule -->
5. **Log findings**: For a scientific finding (an empirical observation, a validated or invalidated hypothesis, a quantitative result, or a methodological discovery about the domain; not tooling), record it in `.living/findings/{topic}.md` with the `finding` subcommand, reusing a topic from `.living/findings/INDEX.md` when one fits, and upsert its row in `.living/findings/FINDINGS_REGISTRY.md` with `python3 .mycelium/helper.py upsert_table_row`.
6. **Log todos**: Create `todo/[item].md` files as needed and update `todo/TODO_REGISTRY.md` only through `python3 .mycelium/helper.py upsert_table_row`.
7. **Validate**: After changing manifests or folder structure, run `python3 .mycelium/helper.py validate_structure` to confirm the repo still conforms.
8. **Crystallize conventions**: When three or more learnings share a theme (not on every action): if an equivalent convention exists in `.living/conventions.md`, append `Source:` citations and refine only if materially improved; otherwise add a new convention with `Source:` citations. For each newly cited learning: Derive `mitigation_type` by the rule in `skills/core/templates/learning-entry.md`: `structural` if a shipped test, assertion, type constraint, frozenset, or schema validation enforces it; otherwise `convention` if a `.living/conventions.md` entry covers it; otherwise `ambient-awareness`. Do not create near-duplicate conventions. Note whether any active convention packs were helpful or had gaps.
9. **Update LOG_REGISTRY**: Use `python3 .mycelium/helper.py upsert_registry_row` with the exact Session ID from the post-action context (`session_id:` in the active session log). Never invent a session ID; if none is known, leave the row to Stop. Replace the filename-stub Summary with a 1-sentence past-tense summary and fill Key Outputs with semicolon-separated concrete artifacts, metrics, or decisions.
10. **Write session summary**: Write or update the exact handoff path supplied by the lifecycle hook (`.mycelium/run/<host>/<session-id>/last-session.md` for identified roots; `.mycelium/last-session.md` for legacy hosts) with a cumulative 5-section summary covering ALL work since session start (`git log --since=@<epoch>`, with the session start the post-action context gives, and `git diff --stat`):

   ```markdown
   SESSION RESUME — Last session (YYYY-MM-DD HH:MM):

   ## What was worked on
   - [Semantic summary of accomplishments — what was built/fixed/analyzed, not file lists]

   ## Key decisions made
   - [Decision]: [rationale] (see .living/decisions.md for full context)

   ### Locked decisions
   - [Optional. Decision the next session must not reopen without new evidence or the user's agreement] ([decisions.md date and exact heading])

   ## Blockers & surprises
   - [Resolved/Unresolved]: [what happened, resolution or current status]

   ### Dead ends — do not redo
   - [Optional. Approach tried and abandoned]: [why it failed, with the evidence or path]

   ## Current state
   - Branch: X | Tests: N passing | [environment notes]
   - [Key metrics, uncommitted changes, data state]

   ## Next steps
   - [Actionable items with specific commands where relevant]
   ```

   Keep exactly these five `##` headings in order, with at least one bullet in each section (a `###` heading alone is not content; write `- None.` under an empty subsection). The `### Locked decisions` subsection (under `## Key decisions made`) and the `### Dead ends — do not redo` subsection (under `## Blockers & surprises`) are optional; Stop accepts a handoff without them. Stop replaces malformed handoffs with a generic fallback.

---

## Automated Enforcement, Verification & Troubleshooting

For hook mechanics across Claude Code, Codex, and Antigravity (including Stop
block limits, Codex desktop-app hook trust, subagent-driven crystallization,
system verification checks, and troubleshooting), read
`skills/core/references/hooks-and-verification.md`.
