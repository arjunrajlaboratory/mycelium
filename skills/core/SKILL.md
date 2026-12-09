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

Resolve paths beginning with `skills/`, `network/`, or `todo/` relative to the
Mycelium plugin root—the ancestor containing `.codex-plugin/` and
`.claude-plugin/`—not relative to the user's working repository. Keep
`.living/`, `.mycelium/`, and project manifest paths relative to the user's
repository.

When invoked, determine which mode the user needs based on their request, then follow the corresponding protocol.

For analysis, report generation, idea brainstorming, and code review, direct the user to the dedicated skills:
- `/mycelium:analyze` or `$mycelium:analyze` — start or continue an analysis
- `/mycelium:report` or `$mycelium:report` — generate a structured report
- `/mycelium:ideas` or `$mycelium:ideas` — brainstorm with disciplinary personas
- `/mycelium:transfer` or `$mycelium:transfer` — cross-pollinate learnings across sibling projects
- `/mycelium:harden` or `$mycelium:harden` — turn one learning's `structural_mitigation_candidate` into a test that fails when the problem is present and passes on current code, then mark the learning `structural`
- `/mycelium:review` or `$mycelium:review` — review code/analysis changes (PR, commit, or diff) for the kinds of mistakes that matter in scientific work; supports `grill` mode for conversational interrogation of analytical decisions
- `/mycelium:codex-review` or `$mycelium:codex-review` — respond to Codex review comments on a PR: fix the flagged instance and audit the whole branch for other instances of the same error pattern, with an access-gated `@codex review` re-trigger

---

## Mode: `init`

**Trigger**: "set up mycelium", "initialize living repo", "restructure this repo"

**Purpose**: Scaffold a new or existing repo into a mycelium-enabled living repository.

**Antigravity IDE, App or CLI**: Use the short, executable sequence in
`skills/core/references/antigravity-init.md` for an authorized initial scaffold.
The shared initializer already creates the structure, manifests, guidance,
core convention packs and skillpacks directory listed below; do those once.
For an existing repo, step 3 still applies: audit, propose the plan, and get
the user's confirmation before running the sequence. Complete the remaining
knowledge and optional domain steps below after the base scaffold succeeds.

**Steps**:
1. Check if repo already has mycelium structure (look for `.living/` directory).
2. **New repo**: Run full scaffold using `skills/core/scripts/init_repo.py`.
3. **Existing repo**: Run in restructure mode — audit current structure, propose migration plan, ask user to confirm before proceeding.
4. **Auto-install core convention packs**: Scan `network/conventions/*/CONVENTION_PACK.yaml` for packs with `core: true` and install each one using `skills/core/scripts/install_convention.py`. Currently the core packs are `robust-analysis`, `report-generator`, and `idea-generator`. These provide batteries-included practices every repo should have.
4a. **Scientific linters (ask, recommend yes)**: Mycelium lints analysis code with `scilintr` (Python, or the CRAN package for R) and reports with `scitexlintr`, from https://github.com/arjunrajlaboratory/scilintr. Ask the user whether to use them in this repository, recommending yes, and record the answer with `python3 skills/core/scripts/setup_linters.py enable` or `... disable` (it writes `.living/linters.json`; commit it). On yes, install what is missing now: `python3 skills/core/scripts/check_linter_versions.py scilintr "scitexlintr>=0.2"` prints the install command for each missing package; for R code, `install.packages("scilintr")`.
4b. **Workflow tool (ask)**: Offer to track analysis steps with a declared workflow tool: Snakemake (declared rules; standard in genomics, handles cluster runs), DVC (declared stages with content hashes in a committed lock file), or neither. Once the scaffold exists, run `python3 skills/core/scripts/setup_workflow.py status` from the repository root. Exit 0 means the repository already chose: keep that answer and do not ask again. On exit 2, if the output says the repository already has files for one tool, propose that tool, and otherwise present the three without pressing. Record the answer with `python3 skills/core/scripts/setup_workflow.py choose snakemake` (or `choose dvc`, or `choose none`); it writes `.living/workflow.json`, which you commit. On Snakemake or DVC, install the tool in the project environment and follow `skills/core/references/workflow-guide.md`.
4c. **Claim ledger (ask in plain text, strongly recommend yes)**: Mycelium tracks scientific conclusions, upstream script/table/data-asset dependencies, human-accepted `contingent` caveats, and crystallization gates in `.living/claims.json` (see `skills/core/references/claim-ledger.md`). If `.living/claims.json` already exists, preserve it without prompting or reinitializing. Otherwise, ask the user in plain text whether to enable `.living/claims.json` in this repository, **strongly recommending yes** — it prevents unreviewed or stale conclusions from crystallizing into `.living/findings/` and drives scoped re-reviews after upstream edits. On yes, run `python3 skills/core/scripts/claim_ledger.py init` (with `--repo <project-root>`) and commit `.living/claims.json`. If the user declines, note the opt-out in `.living/decisions.md` so later sessions do not re-ask.
5. **Set up skillpacks directory**: Create `skillpacks/` with `.gitignore` and `README.md`. This is where external skill repos (bioSkills, scientific-agent-skills, Autonomous-Science) are cloned for use by the `skill-bridge` convention. The repos are inert reference libraries — never installed as agent skill packs. Prompt the user to clone the repos:
   ```bash
   cd skillpacks/
   git clone https://github.com/K-Dense-AI/scientific-agent-skills.git
   git clone https://github.com/GPTomics/bioSkills.git
   git clone https://github.com/arjunrajlaboratory/Autonomous-Science.git
   ```
6. Ask which **domain** conventions to install from the network (e.g., bioinformatics, image-analysis, skill-bridge). Domain packs are those without `core: true`.
7. Generate canonical `MYCELIUM.md` guidance plus thin `CLAUDE.md` and `AGENTS.md` adapters using `skills/core/scripts/init_repo.py`.
8. Generate `ENVIRONMENTS_INSTALLATIONS.md` at repo root.
9. Create descriptive manifests in each top-level directory (`ANALYSIS_MANIFEST.md`, `DATA_MANIFEST.md`, `ALGORITHM_MANIFEST.md`, `REFERENCE_MANIFEST.md`).
10. Initialize `.living/` with empty `decisions.md`, `learnings.md`, `conventions.md`; create `.living/log/LOG_REGISTRY.md` (session log registry — tracks work across sessions). Create `.living/outputs/knowledge-transfers/` for cross-project transfer audit trail.
11. **Bootstrap knowledge system**: If `~/.mycelium/knowledge/` does not exist, run `skills/core/scripts/init_knowledge.py` to set up the global progressive disclosure knowledge system. The script also appends the Global Knowledge Domains routing table to every `~/.claude/projects/*/memory/MEMORY.md` (idempotent — skips files where the header is already present). Generate `.living/INDEX.md` for the newly scaffolded project using `skills/core/scripts/generate_index.py --summary-heuristic`.
12. Create `todo/` directory with `TODO_REGISTRY.md` (registry table) and `TODO_ITEM_TEMPLATE.md` (template for individual items). Copy these from the mycelium `todo/` directory.
13. After completion: run `skills/core/scripts/validate_structure.py` to confirm everything is correct.
14. **Codex only**: Mycelium's thirteen command hooks are bundled with the plugin and use
    Codex's dynamic `PLUGIN_ROOT`; initialization must not write versioned
    plugin-cache paths into `.codex/hooks.json`. Codex binds hook approval to
    the installed plugin's contents, so after every plugin install, upgrade, or
    reinstall tell the user to review and trust the thirteen plugin hooks, fully
    exit Codex, and restart it so the approved hook set is loaded at
    SessionStart. On Codex 0.169.0, terminal `/hooks` was observed to save an
    incomplete approval (the hooks show as trusted but are still skipped);
    only approvals made while the Codex desktop app was running were complete,
    so point the user to the desktop app for now (Settings → Hooks, Mycelium
    under From Plugins; approve only the `mycelium@mycelium` hooks, not other
    pending ones). Also on 0.169.0, the first desktop-app start after a GitHub-marketplace
    install or upgrade changed the installed plugin and voided earlier
    approval, so the user should fully quit the app if it is running and open
    it again, then trust, then quit and reopen it (the README's "Approve after
    the first start" steps).

**References to consult**:
- `skills/core/references/folder-structure.md` — canonical target structure
- `skills/core/references/environment-setup.md` — environment setup conventions

---

## Mode: `ingest`

**Trigger**: "ingest dataset", "add data", "import data"

**Purpose**: Pull a new dataset into the analytical framework.

**Steps**:
1. Consult `skills/core/references/data-ingest-conventions.md`.
2. Determine data type, source, and format.
3. If a domain convention is active, check its conventions for domain-specific validation.
4. Place raw data in `data/raw/[dataset-name]/`.
5. Generate metadata in `data/metadata/[dataset-name]/` using templates: `skills/core/templates/schema.yaml` for column definitions, `skills/core/templates/provenance.md` for source documentation, and `skills/core/templates/summary_stats.md` for statistical overview.
6. Update `data/DATA_MANIFEST.md` with new entry (use `skills/core/templates/dataset-manifest-entry.yaml`).
7. Log any decisions about data cleaning or exclusion to `.living/decisions.md`.
8. Run the post-action hook protocol (see below).

---

## Mode: `install-convention`

**Trigger**: "install convention", "add bioinformatics conventions", "install convention pack"

**Purpose**: Install a convention pack from the mycelium network into the current repo.

**Context**: Core packs (`robust-analysis`, `report-generator`, `idea-generator`) are auto-installed during `init`. This mode is primarily for adding domain packs after initialization, but can also be used to manually install or reinstall any pack.

**Steps**:
1. Consult `skills/core/references/marketplace-guide.md`.
2. List available conventions from `network/conventions/`, noting which are core (already installed) and which are domain (available to add).
3. User selects which to install.
4. Run `skills/core/scripts/install_convention.py` to copy conventions into `.living/conventions/[name]/`.
5. The script registers the pack in `.living/conventions/ACTIVE_CONVENTIONS.yaml` (a bare YAML list of entries); do not hand-edit that file.
6. Confirm `MYCELIUM.md` references the new convention pack (the script adds it).

---

## Mode: `crystallize`

**Trigger**: "crystallize learnings", "review learnings", "extract patterns"

**Purpose**: Review accumulated learnings and propose new conventions.

**Steps**:
1. Consult `skills/core/references/skill-generation-guide.md`.
2. Consult `skills/core/templates/learning-entry.md` for the entry format used in learnings.md (entries start with `### [YYYY-MM-DD]` and have **Category**, **Tags**, **mitigation_type**, and **structural_mitigation_candidate** fields — use Tags for pattern clustering, and `mitigation_type` for recurrence-risk assessment).
3. Read `.living/learnings.md` and `.living/decisions.md`.
4. Identify recurring patterns using the thresholds defined in `skill-generation-guide.md` — minimum 3 related entries sharing tags or themes. See the worked example in that guide for the complete input→output transformation. To surface near-duplicate entries automatically, run `python3 skills/core/scripts/detect_recurrence.py --living-dir <path>` — it flags clusters of `ambient-awareness` learnings that are strong candidates for convention promotion or structural mitigation.
5. **Promote transferable knowledge**: For patterns that apply beyond the current project, record each with `python3 skills/core/scripts/record_living_entry.py global --domain {domain} --title ... --what ... --evidence ... --when-useful ...` (it writes the What/Evidence/When useful/Scope/Status/Last validated entry to `~/.mycelium/knowledge/{domain}.md` with `status: unreviewed`; the audit confirms it). Describe the evidence generically: the shared store refuses text that names a filesystem path, a non-public URL or a project, so generalize and rerun when it does. Never append to the global files directly.
6. Propose new convention documents or checklists for project-specific patterns.
7. Draft them in `.living/generated-conventions/[name]/` using the template at `skills/core/templates/generated-convention.md`.
8. Include `ORIGIN.md` linking back to the learnings that spawned it.
9. Ask user if they want to contribute it back to the network.

---

## Mode: `crystallize-findings`

**Trigger**: "crystallize findings", "extract findings", "log findings"

**Purpose**: Extract scientific findings from recent work and organize them into topic-based files.

**Steps**:
1. Dispatch a capable subagent with the following instructions:
2. Read the current project's recent session log (`.living/log/` most recent file) and any generated analysis outputs.
3. Identify scientific findings — empirical observations, validated/invalidated hypotheses, quantitative results, or methodological discoveries about the domain. **NOT** tooling/process insights (those go to `learnings.md`).
4. **Claim-ledger gate (strongly recommended)**: If the repository maintains `.living/claims.json` (see `skills/core/references/claim-ledger.md`), run `python3 skills/core/scripts/claim_ledger.py gate-crystallize <claim_ids>` for the tracked claim(s) behind each finding before writing to `.living/findings/`. Do not crystallize `open` or `retracted` claims — surface their blocking reasons to the user instead. For `contingent` claims, carry every printed `required_caveats` entry verbatim into the finding entry; for `conjecture` claims, label the finding exploratory. Run `accept-assumption` (or `unflag-asset`) only after the user explicitly accepts that exact caveat (or releases that flag) in the conversation, with the user's own name as `--by`; never sign on their behalf. If `.living/claims.json` is absent and no prior opt-out is recorded in `.living/decisions.md`, **strongly recommend** initializing it (`python3 skills/core/scripts/claim_ledger.py init`) and tracking the conclusions before promoting findings from multi-step or multi-session analyses; if the user declines, log the opt-out in `.living/decisions.md` so later sessions do not re-ask.
5. For each finding, check for existing topics:
   a. Walk up from repo root to find meta-project (parent dir with `.living/`).
   b. Read `{meta-project}/.living/findings/INDEX.md` if it exists.
   c. Semantically match the finding against existing topics.
6. Route each finding:
   - **Existing topic match** → append to `{project}/.living/findings/{topic-slug}.md` using the entry template from `skills/core/templates/findings-entry.md`.
   - **No match** → create new `{project}/.living/findings/{topic-slug}.md` using the topic template from `skills/core/templates/findings-topic.md`.
7. **Topic naming principle**: Prefer broad scientific questions. No project names, organ names, species names, or method names in slugs. Test: "Would a researcher in a different system recognize this as relevant?"
8. **After writing each finding**, upsert a row in `.living/findings/FINDINGS_REGISTRY.md`. If the file doesn't exist, create it from `skills/core/templates/findings-registry.md`, then run `python3 skills/core/scripts/upsert_table_row.py .living/findings/FINDINGS_REGISTRY.md F-NNN '| F-NNN | ... |'`. This locked helper matches the finding ID exactly and preserves concurrent rows. Columns: ID, Claim, Status, Topic (link to topic file), Implications, Tags, Last Updated.
9. Run `python3 skills/core/scripts/crystallize_findings.py` to rebuild the cross-project INDEX.md and regenerate all per-project FINDINGS_REGISTRY.md files from the topic file source of truth.
10. **Consolidation pass** (if invoked explicitly): Scan all topics across all projects, flag potential duplicates (overlapping tags or similar descriptions), and suggest merges to the user.
11. Return single-line summary: "Added N findings to M topics (N new topics created)."

---

## Mode: `transfer`

**Trigger**: "transfer knowledge", "cross-pollinate", "sync learnings", "knowledge transfer"

> **Dormant by design — requires meta-project layout.** This mode only fires when the current repo sits inside a parent directory that itself has `.living/` (the "meta-project"), or when the current repo *is* the meta-project with ≥2 sibling projects each having `.living/`. Sibling repos at the same parent level (e.g. `~/code/projA/`, `~/code/projB/`) do NOT qualify. If your repos are siblings, either (a) nest them under a common meta-project directory and `init` the parent, or (b) skip this mode entirely.

**Purpose**: Cross-pollinate learnings across sibling projects in a meta-project. Identifies insights from one project that would benefit others and **automatically applies** them to target projects' `.living/learnings.md` files.

**Steps**:
1. This mode delegates to the dedicated transfer skill. Read and follow `../transfer/SKILL.md`.
2. The transfer skill is designed to run as a background subagent. Use a capable available model and do not block on results.
3. Transfers are auto-applied to target projects' `.living/learnings.md` with `source: {project} (auto-transferred by mycelium)` for auditability.
4. Audit reports are written to `{meta-project}/.living/outputs/knowledge-transfers/YYYY-MM-DD.md`.

**When this runs**:
- **Automatic**: `mycelium-health.sh` checks `.living/outputs/knowledge-transfers/.last-run` at session start. If >24h old, missing, unreadable (line 1 must be a `YYYY-MM-DDTHH:MM:SSZ` UTC stamp), or in the future, it adds a one-line notice that the transfer is due, naming this skill; the agent mentions it to the user or runs it when it fits.
- **Manual**: User invokes `/mycelium:transfer` or says "transfer knowledge", "cross-pollinate".

**Lifecycle position**: This phase sits between crystallization (patterns → conventions) and contribution (conventions → network). Crystallize extracts patterns within a project; transfer propagates relevant patterns across projects; contribute shares generalized patterns with the network.

**Notes**:
- Transfers are context-adapted for the target project, not copy-pasted verbatim
- Near-duplicate entries in the target are skipped automatically
- "All clear" reports (no transfers needed) are normal and expected most days

---

## Mode: `contribute`

**Trigger**: "contribute convention", "share back", "submit to network"

> **Dormant by design — manual workflow.** This mode does not fire automatically. It runs only when a user explicitly asks to contribute a convention back to the network, and requires that `crystallize` mode has previously produced a `.living/generated-conventions/[name]/` to package. Most projects never reach this stage; that is normal.

**Purpose**: Package a repo-local generated convention for PR to the mycelium network.

**Steps**:
1. Verify the generated convention exists in `.living/generated-conventions/[name]/` — if not, run `crystallize` mode first.
2. Read the convention and its `ORIGIN.md` provenance document.
3. **Generalize** the convention for broader use:
   - Replace repo-specific paths, dataset names, and project references with parameterized placeholders
     (e.g., `/home/user/hospital-x/data/` → `[data-source-path]`, "Hospital X CSV exports" → "external tabular data sources")
   - Abstract project-specific context while preserving the core convention
   - Ensure examples are generic enough to apply outside the original project
   - See the encoding validation example in `skills/core/references/skill-generation-guide.md` for reference
4. **Expand into pack structure** if the convention is complex:
   - Simple conventions: the generated convention.md becomes `analysis-conventions.md` directly
   - Complex conventions: split into a hub file (`analysis-conventions.md`) that links to detail files covering specific aspects
   - See `network/conventions/robust-analysis/` for an example of a multi-file pack
5. Create the convention pack directory at `network/community-contributed/[name]/`:
   - `CONVENTION_PACK.yaml` — use template at `skills/core/templates/convention-pack.yaml`
   - `analysis-conventions.md` — the generalized convention (hub file with progressive disclosure)
   - `qc-checklist.md` — quality control checklist for applying the convention correctly
   - Additional reference files for complex conventions (e.g., `statistical-conventions.md`)
   - `templates/` — reusable templates if applicable
6. Generate a PR description with:
   - What the convention covers and why it's useful
   - Anonymized provenance (number of learnings, time span, but no project names)
   - Which domains or workflows benefit
7. Present the pack to the user for review before committing.

---

## Mode: `file-issue`

**Trigger**: "file issue", "report convention gap", "report bug in convention"

> **Dormant by design — manual workflow.** Fires only when a user explicitly asks to file a network-side issue. No automation routes to this mode.

**Purpose**: Report a convention gap or error to the mycelium network.

**Steps**:
1. Capture context: what went wrong, what convention was involved.
2. Draft a structured GitHub issue using the appropriate template.
3. Categorize as `convention-gap`, `convention-improvement`, or `new-domain-request`.
4. Present to user for review before filing.

---

## Mode: `recall`

**Trigger**: "what do we know about X", "find learnings tagged Y", "fetch entry L-42", "/recall"

**Purpose**: Targeted lookup of `.living/learnings.md` and `.living/decisions.md` entries by tag, ID, or date — without pulling whole files into context.

**Steps**:
1. Identify the filter the user wants:
   - **Tag-based**: `--tag <tag>` (repeatable for ANY-match)
   - **Text-based**: `--term '<text>'` (case-insensitive literal match on the entry's heading and body; repeatable for ANY-match; keep the quotes so a multiword value stays one argument). Reaches untagged entries.
   - **Follow citations**: `--follow` also returns every later entry that cites a returned entry by heading title (such as a `**Supersedes**:` line), repeatedly, so a supersession chain comes back whole.
   - **ID-based**: `--id L-42` or `--id D-7` (repeatable)
   - **Date-based**: `--since YYYY-MM-DD`
2. Run `python3 skills/core/scripts/recall_lessons.py --living-dir .living/ [filters]`.
3. The script prints only the matching entry blocks, sorted most-recent-first, capped at `--max 20` by default. A capped result says so on stderr; pass `--max 0` when you need every match, and `--count-only` always reports the uncapped total.
4. Use the printed entries directly — the script substitutes for whole-file reads of `learnings.md`/`decisions.md`.

**Discovery**: Tag → ID maps live in `.living/INDEX.md` under the **By tag** subsection (regenerated by the SessionStart hook). Use it to find candidate IDs before recall.

---

## Mode: `decision-status`

**Trigger**: "which decision is current", "what did we decide about X", "is this decision still binding"; or a task depends on a choice that has two or more `.living/decisions.md` entries

**Purpose**: Settle which past decision binds the current task when the append-only decision log holds several entries on the same choice. The newest entry never wins by recency alone.

**Steps**:
1. Follow `skills/core/references/decision-status.md`: retrieve only the entries the task touches, then resolve each decision point by explicit supersession, then scope match, then compatible entries (a `rejected`, `shelved`, or `held` entry about a different option leaves the active choice binding), and treat anything else as contested.
2. Ask the user about contested points only — one question per message, at most three per session — quoting the competing entries by date and exact heading.
3. After the user confirms, append a `Resolution:` entry with `**Supersedes**:` and `**Resolved-by**:` lines. Never edit an existing entry.

---

## Mode: `migrate`

**Trigger**: "migrate this repo", "upgrade mycelium", "this is an old repo"

**Purpose**: Bring a repo started on an earlier Mycelium version up to current spec — creates canonical `MYCELIUM.md` guidance and a Codex `AGENTS.md` adapter, migrates runtime state to `.mycelium/`, tops up Claude hooks, removes obsolete project-local Codex hook paths in favor of the plugin bundle, repairs a legacy-shaped `ACTIVE_CONVENTIONS.yaml`, regenerates the heuristic SUMMARY block, and preserves Claude MEMORY.md routing where available.

**Steps**:
1. Run `python3 skills/core/scripts/migrate_existing_repos.py --repo .` (or `--scan <parent-dir>` to migrate every child).
2. Each action is idempotent — re-running on an already-migrated repo is a no-op.
3. Use `--dry-run` first to preview changes.
4. **Codex only**: after a real migration following plugin install or upgrade,
   tell the user to review and trust all thirteen Mycelium plugin hooks (from the
   Codex desktop app, after its first start following the install; see step
   14 of init), fully exit Codex, and restart it.

---

## Mode: `todo-idea`

**Trigger**: "todo idea", "add todo", "I have an idea", "track this for later", "/todo-idea"

**Purpose**: Capture a future work item, idea, or planned improvement in the project's `todo/` directory.

**Steps**:
1. Ask the user (if not already provided):
   - **Title**: Brief name for the item
   - **Description**: What is this about?
   - **Priority**: critical, high, medium, low, or idea (default: idea)
   - **Category**: e.g., validation, feature, refactor, analysis, infrastructure
   - **Motivation**: Why is this worth doing?
2. Generate a kebab-case filename from the title (e.g., "Compare Public Data" -> `compare-public-data.md`).
3. Create `todo/[filename].md` using the template at `todo/TODO_ITEM_TEMPLATE.md`. Fill in all fields from user input. Set status to `open`. Set date to today. Set author to the user's name (ask if unknown).
4. Add or update the registry row with `python3 skills/core/scripts/upsert_table_row.py todo/TODO_REGISTRY.md '<item title>' '| <item title> | ... |'`. The title is the exact first-column key. Include priority, status, category, date, author, and a link to the file in the remaining cells.
5. Confirm the item was added and show the user the registry entry.

**Notes**:
- If `todo/` or `todo/TODO_REGISTRY.md` doesn't exist yet, create them first (use the structure from the mycelium `todo/` directory as reference).
- Users can also update existing items by asking to change their status or priority — edit both the item file and registry row.

---

## Mode: `knowledge-init`

**Trigger**: "knowledge init", "set up knowledge", "initialize knowledge system", "progressive disclosure"

**Purpose**: Bootstrap the global progressive disclosure knowledge system (`~/.mycelium/knowledge/`).

**Steps**:
1. Run `skills/core/scripts/init_knowledge.py` to create domain files from templates. Existing files are preserved (idempotent).
2. For each project with a `.living/` directory: run `skills/core/scripts/generate_index.py` to create/update `.living/INDEX.md`.
3. Check each project's MEMORY.md (in `~/.claude/projects/*/memory/`). If missing the "Global Knowledge Domains" table, append it from `skills/core/templates/knowledge/domain-table.md`.
4. Verify the knowledge system is functional: confirm the domain file count and report a summary. The first daily audit writes `~/.mycelium/knowledge/.last-audit` at the next session start.

**Notes**:
- This mode is **global** — it sets up `~/.mycelium/knowledge/` which is shared across all projects.
- Safe to run multiple times. Existing domain files and their entries are never overwritten.
- The weekly audit (triggered by `mycelium-health.sh`) handles ongoing maintenance: staleness checks, INDEX.md regeneration, skills sync, dedup.
- Domain files start empty (header + trigger only). Entries accumulate through the post-action protocol's knowledge promotion step and the crystallize mode.

**References to consult**:
- `skills/core/templates/knowledge/domains.yaml` — domain registry (single source of truth for domain definitions)
- `skills/core/templates/knowledge/domain-table.md` — MEMORY.md routing table template
- `skills/core/templates/knowledge/entry-template.md` — entry format reference

---

## Post-Action Hook Protocol

**This is what makes the repo "living."** This section is the one full description of what to record after significant work (an analysis step, data ingestion, an algorithm, a report). The post-action hook does not repeat it: after the first analysis run of each work cycle it injects the facts only this session knows (the writer and registry commands, the session log and handoff paths, the session's start time) plus the completion criterion below, and points here.

**Completion criterion.** Before the turn ends, `.living/` reflects what the work taught and the handoff covers the session: the next session starts from these files, and the Stop hook checks that `.living/` changed. When to write them is up to you; once the results are known is usually the right time, not after every command. A subagent records learnings, decisions and findings only (items 3 to 5); the agent that started it does the rest. A subagent that ran the analysis is the one that saw what it showed, so it records the finding.

The session log the post-action hook names (`.living/log/<date>-<nnn>-<project>.md`) is hook-owned and append-only: append to it; never rewrite it (Stop needs its header). Rewriting it with a whole-file write drops the YAML frontmatter Stop finalizes, and Stop then blocks until the header is restored. The hook appends each analysis run's time, the repo-relative path of the script it ran (never its arguments) and its exit status itself (`pending (background job)` for a background launch, `unknown` when the host reports none; Claude's failed runs are not in it, only in the lineage record); add a one-line note of what the runs showed under the latest entries.

Write `.living/` entries with `python3 skills/core/scripts/record_living_entry.py learning` (or the `decision` or `finding` subcommand; `--help` on each lists its fields): it validates the fields, takes the file lock, and appends without rewriting the file. The templates in `skills/core/templates/` remain the format reference for anything written by hand.

Routing: how the tool, pipeline or code behaves goes to `.living/learnings.md`; what the data or analysis showed about the domain goes to `.living/findings/{topic}.md`; a design choice goes to `.living/decisions.md`.

What the criterion covers, as applicable to the work:

1. **Update manifests**: Update the relevant manifest (`ANALYSIS_MANIFEST.md`, `DATA_MANIFEST.md`, etc.) with new/changed entries.
2. **Update documentation**: Update or create the UPPER_SNAKE_CASE.md file in the affected subfolder with current status, key findings, open questions.
3. **Log decisions**: If a non-obvious choice was made, append to `.living/decisions.md` using the decision log template. Set `**Status**:`. If the choice replaces an earlier entry, name that entry in `**Supersedes**:` by date and exact heading title, never by a positional `D-N` ID; never edit the earlier entry. If entries on the choice disagree, settle them with the `decision-status` mode first.
4. **Log learnings**: If something unexpected was learned (gotcha, edge case, failure), append to `.living/learnings.md` using the learning entry template. **Required field**: set `mitigation_type` to one of `structural | convention | ambient-awareness` (see template comments for definitions). Also fill `structural_mitigation_candidate` with the concrete test or invariant that would catch it. Derive `mitigation_type` by the rule in `skills/core/templates/learning-entry.md`: `structural` if a shipped test, assertion, type constraint, frozenset, or schema validation enforces it; otherwise `convention` if a `.living/conventions.md` entry covers it; otherwise `ambient-awareness`. A candidate that has not shipped does not count; `$mycelium:harden` ships the test and then marks the entry `structural`. **Knowledge promotion**: If the learning is transferable (would help in any project), also record it with `python3 skills/core/scripts/record_living_entry.py global`, using the learnings.md title verbatim (the daily knowledge audit matches promoted learnings to their source by title, ignoring only case and punctuation, so a reworded title is offered again), a generic `--evidence` and a `--when-useful` trigger condition; it refuses paths, non-public URLs and project names. Never append to `~/.mycelium/knowledge/` directly.
5. **Log findings**: If the work produced a scientific finding (an empirical observation, a validated or invalidated hypothesis, a quantitative result, or a methodological discovery about the domain; not tooling), record it in `.living/findings/{topic}.md` with the `finding` subcommand or the `findings-entry.md` and `findings-topic.md` templates. Reuse a topic from the meta-project's `.living/findings/INDEX.md` when one fits, and upsert its row in `.living/findings/FINDINGS_REGISTRY.md` with `skills/core/scripts/upsert_table_row.py`.
6. **Log todos**: If future work is identified during the action, create detailed `todo/[item].md` files as needed and mutate `todo/TODO_REGISTRY.md` only through `skills/core/scripts/upsert_table_row.py` so concurrent rows are preserved.
7. **Validate**: After changing manifests or folder structure, run `skills/core/scripts/validate_structure.py` to confirm the repo still conforms.
8. **Crystallize conventions**: When three or more learnings share a theme (not on every action), check whether an equivalent convention already exists in `.living/conventions.md` — if so, append new `Source:` citations and refine the text only if materially improved. If no equivalent exists, add a new convention with `Source:` citations linking to the originating learnings. Then, for each newly cited learning: Derive `mitigation_type` by the rule in `skills/core/templates/learning-entry.md`: `structural` if a shipped test, assertion, type constraint, frozenset, or schema validation enforces it; otherwise `convention` if a `.living/conventions.md` entry covers it; otherwise `ambient-awareness`. Do not create near-duplicate conventions. If any installed convention pack practices were relevant, note whether they were helpful or had gaps.
9. **Update LOG_REGISTRY**: Use `skills/core/scripts/upsert_registry_row.py` to update the LOG_REGISTRY.md row for this session, using the exact Session ID and command the post-action context names (the `session_id:` field of the active session log). Never invent a session ID; if none is known, leave the registry to Stop, which writes the row. Replace the filename-stub Summary with a 1-sentence past-tense description of what was accomplished (no filenames unless the artifact is the primary output). Fill Key Outputs with semicolon-separated concrete artifacts, metrics, or decisions. Summary and Key Outputs must not duplicate each other.
10. **Write session summary**: Write or update the exact handoff path supplied by the lifecycle hook (`.mycelium/run/<host>/<session-id>/last-session.md` for identified roots; `.mycelium/last-session.md` for legacy hosts) with a 5-section summary covering ALL work since session start. Use the session summary template:

   ```markdown
   SESSION RESUME — Last session (YYYY-MM-DD HH:MM):

   ## What was worked on
   - [Semantic summary of accomplishments — what was built/fixed/analyzed, not file lists]

   ## Key decisions made
   - [Decision]: [rationale] (see .living/decisions.md for full context)

   ### Locked decisions
   - [Decision the next session must not reopen without new evidence or the user's agreement] ([decisions.md date and exact heading])

   ## Blockers & surprises
   - [Resolved/Unresolved]: [what happened, resolution or current status]

   ### Dead ends — do not redo
   - [Approach tried and abandoned]: [why it failed, with the evidence or path]

   ## Current state
   - Branch: X | Tests: N passing | [environment notes]
   - [Key metrics, uncommitted changes, data state]

   ## Next steps
   - [Actionable items with specific commands where relevant]
   ```

   Keep exactly these five `##` headings, in this order, with at least one bullet in each section. A `###` heading on its own is not content. Stop replaces a handoff that breaks this shape with a generic fallback, losing what you wrote. Under **Locked decisions**, list choices the user confirmed or that later work builds on, citing each `.living/decisions.md` entry by date and exact heading. Under **Dead ends — do not redo**, list approaches tried and abandoned this session with the reason, so the next session does not retry them. Write `- None.` under a subsection that has nothing to record. (These two subsections are adapted from the `handoff` skill in Mikhael Manurung's [mycelium-extra](https://github.com/mdmanurung/mycelium-extra), MIT.)

   **Full-session coverage**: Run `git log --since=@<epoch>` (the post-action context gives the session's start epoch, read from `session-start-ts.tmp` in the session's state directory) and `git diff --stat` to capture all work since session start. Each write rebuilds the summary covering the entire session (cumulative, not incremental), so it gets more expansive as the session progresses.

### Automated Enforcement (Claude Code and Codex Hooks)

Mycelium ships shared hook scripts in `skills/core/hooks/`. `init_repo.py`
registers Claude hooks in `.claude/settings.local.json`. Codex discovers thirteen
plugin-bundled command hooks from `hooks/hooks.json`; their dispatcher uses
Codex's dynamic `PLUGIN_ROOT` and no-ops outside repositories with `.living/`.

| Hook | Event | Purpose |
|------|-------|---------|
| `mycelium-health.sh` | SessionStart | Loads `.mycelium/last-session.md` for session resume (agent + user); warns if `.living/` is missing or incomplete; records session timestamp; runs the daily knowledge audit in code (`knowledge_audit.py`: promotion candidates by exact title, staleness, INDEX counts, then the stamp) if `~/.mycelium/knowledge/.last-audit` is >24h old, unreadable, or in the future (the stamp is the first token of line 1, e.g. `1791826296 daily-audit`), and notes any candidates for the agent; creates a missing store's domain files |
| `mycelium-post-action.sh` | PostToolUse (shell) | Detects code execution, appends each run to the session log, and once per work cycle gives the agent this session's facts and the post-action completion criterion |
| `mycelium-stop-check.sh` | Stop | Consolidates data lineage synchronously, checks `.living/` was updated after significant work, and warns if the session summary was not written |

**Post-action enforcement**: The PostToolUse hook detects Python/R/Jupyter execution and pipeline runs (`bash run.sh`, `./run.sh`, `snakemake`, `sbatch`, `nextflow run`) in Bash calls (excluding tests, linting, pip, one-liners, and dry runs). For every such run it appends the time, the command (redacted with the data-lineage commit allowlist) and the exit status to the session log. On the first such run of a work cycle it also gives the active agent the facts and completion criterion of the Post-Action Hook Protocol above; it then stays silent until a `.living/` update starts a new cycle. The Stop hook serves as a safety net for non-analysis sessions.

**Stop hook logic**: SessionStart snapshots the repository's existing dirty state, so Stop reports only paths changed during the current session. The stop hook checks if `mycelium-post-action.sh` fired during the session (indicated by the presence of `.mycelium/mycelium-reminded.tmp`). If `.living/` was not updated afterward, it blocks immediately—even for a short session—and preserves its work timestamp so repeated Stop attempts cannot bypass enforcement. The one bound: the plain ".living/ not updated" block is given at most three times per transaction (for example because the user asked the agent not to update `.living/`); the fourth Stop accepts whatever changed in between, tells the user why, what it costs and what to do, marks the session log footer, and leaves a note the next session start shows once. A `.living/` update, an accepted Stop or a new work cycle resets the count; only a change set verified against the session baseline is released, so a missing baseline, a failed comparison, unrecorded work or any other block reason never is, and nothing is written into the knowledge files. If `.living/` was updated, it emits a non-blocking reminder to enhance the deterministic session summary. When the session works inside a subproject that keeps its own `.living/`, an update to that folder also satisfies Stop: baselines record the `.living/` folders on the path from the session's folder up to the repository root (symlinked `.living` folders and folders inside a nested repository do not count). Read-only sessions, config-only sessions, and sessions without meaningful activity are never checked.

Codex requires each exact plugin command hook to be reviewed and trusted, and
it binds each approval to the installed plugin's contents, so after first
install and after every plugin upgrade or reinstall, approve all thirteen Mycelium
hooks in order: fully quit the desktop app if it is running and start it again,
trust only the `mycelium@mycelium`
hooks, then fully exit and restart it (on 0.169.0 the first start after a
GitHub-marketplace install changed the plugin and voided earlier approval). Until then Codex skips the hooks
without any warning inside the task. On Codex 0.169.0 (observed on one machine),
trusting in the terminal CLI's `/hooks` saved an incomplete approval: `/hooks`
showed every hook as active while Codex still skipped them. Approvals saved
while the Codex desktop app was running were complete. The generated
`MYCELIUM.md` therefore tells the root agent to check once, at the start of the
task, for the `SESSION HANDOFF PATH:` line that SessionStart injects and to
warn the user when it is missing.
Codex matches shell and unified-exec work under `Bash`, and its activity tracker
parses `apply_patch` headers. The plugin registry and dispatcher resolve the
live `PLUGIN_ROOT` and refresh `.mycelium/plugin-root` automatically, so cache
replacement does not leave dead hook paths in repositories. Read-access
telemetry remains Claude-only because Codex does not expose internal file reads
to `PostToolUse`. Data-lineage extraction follows preceding shell `cd` commands,
so relative script and data paths are resolved from the directory where the
analysis actually ran.

### Subagent-Driven Sessions

When work is dispatched to subagents (main context = coordination only):

1. **Subagents do not need mycelium awareness** — they focus on their implementation task and report results back.
2. **After all subagent batches complete**, the main context dispatches a crystallization subagent that:
   - Reviews the summary of what was accomplished
   - Appends entries to `.living/learnings.md` and `.living/decisions.md`. For each learning: Derive `mitigation_type` by the rule in `skills/core/templates/learning-entry.md`: `structural` if a shipped test, assertion, type constraint, frozenset, or schema validation enforces it; otherwise `convention` if a `.living/conventions.md` entry covers it; otherwise `ambient-awareness`.
   - Writes the exact handoff path supplied by the current lifecycle context using the 5-section session summary template (covering ALL work since session start, not just the latest batch — run `git log --since=@<epoch>` with the session start the post-action context gives, and `git diff --stat`, to ground the summary in facts)
   - Checks cross-project relevance (if applicable)
3. **The Stop hook enforces this** — it blocks session end if `.living/` wasn't updated after significant work, catching sessions where the crystallization step was forgotten.

---

## How to verify the system is working

Quick checks an agent or human can run to confirm mycelium is wired correctly:

| Check | Command / location | Expected |
|-------|--------------------|----------|
| Claude hooks installed | `cat .claude/settings.local.json` | SessionStart, PreToolUse, PostToolUse, PostToolUseFailure, and Stop registrations present |
| Codex hooks bundled | Inspect the installed plugin's `hooks/hooks.json` | Thirteen `PLUGIN_ROOT`-based SessionStart, UserPromptSubmit, PreToolUse, PostToolUse, and Stop command hooks present (active recall runs on UserPromptSubmit, PreToolUse Bash/apply_patch, and PostToolUse Bash; auto-lint runs on PostToolUse apply_patch) |
| Codex hooks trusted | Send `hooks/list` to `codex app-server` (terminal `/hooks` can show hooks as active while they are skipped) | Every `mycelium@mycelium` hook reports `trustStatus` `trusted`; recheck after every plugin upgrade or reinstall |
| Hooks dispatching | Start a fresh root task in the project | Its context contains a `SESSION HANDOFF PATH:` line from SessionStart |
| INDEX.md has knowledge summary | `grep "BEGIN KNOWLEDGE SUMMARY" .living/INDEX.md` | Match present |
| Read-access being logged | `tail .mycelium/mycelium-read-access.log` | Entries appearing when Claude reads `.living/` files |
| MEMORY.md routing table present | `grep "Global Knowledge Domains" ~/.claude/projects/*/memory/MEMORY.md` | At least one match |
| Heuristic clusters populating | `python3 skills/core/scripts/generate_index.py --living-dir .living/ --summary-heuristic --dry-run` | Tag clusters with ≥2 entries shown |
| recall_lessons.py works | `python3 skills/core/scripts/recall_lessons.py --living-dir .living/ --tag <known-tag>` | Matching entries printed |

If any check fails, run `python3 skills/core/scripts/migrate_existing_repos.py --repo .` to bring the repo up to spec.

---

## Troubleshooting

| Problem | Solution |
|---------|----------|
| `validate_structure.py` fails after init | Check that all four top-level directories exist and each has its manifest (`ANALYSIS_MANIFEST.md`, etc.). Re-run init if needed. |
| Domain conventions conflict with core | Domain conventions take precedence. Update `.living/conventions.md` to document the override. |
| `.living/` directory missing | Run `init` mode to scaffold the living layer. Never create it manually — the script sets up required files. |
| Manifest entry format errors | Check `skills/core/templates/dataset-manifest-entry.yaml` or `skills/core/templates/analysis-manifest-entry.yaml` for the correct format. |
| `ENVIRONMENTS_INSTALLATIONS.md` not found | Run `init` mode or create it manually following `skills/core/references/environment-setup.md`. |
| Crystallize finds no patterns | This is normal for young repos. Continue logging learnings and decisions — patterns emerge over time. |
| Install-convention can't find a domain | Check `network/conventions/` for available packs. File a `new-domain-request` issue if your domain isn't covered. |
