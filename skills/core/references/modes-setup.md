# Mycelium Core Modes — Setup, Maintenance & Ingestion

Detailed step-by-step protocols referenced from `skills/core/SKILL.md`. Resolve
paths starting with `skills/`, `network/`, or `todo/` relative to the Mycelium
plugin root.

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
4d. **Claude Science core plugin (Claude Code only; ask only when it is enabled)**: Once the scaffold exists, run `python3 skills/core/scripts/setup_claude_science.py status` from the repository root (Claude Code only; skip this step on Codex and Antigravity). Exit 0 means there is nothing to ask. Exit 2 means the Claude Science core plugin (`claude-science@claudeai-claude-science`) is enabled in this repository. It runs analysis in its own cells, which Mycelium's hooks, lineage record and Stop check do not see, and it tells the agent to keep analysis out of the shell. Explain that to the user and ask, **strongly recommending off**. Record the answer with `python3 skills/core/scripts/setup_claude_science.py choose off` (turns the plugin off for this repository only; it stays on in the user's other projects) or `choose keep`, and commit `.living/claude-science.json`. Never run `choose off` without the user's yes, and after it say that the change applies from the next session. Its domain plugins (`sci-*`) are not part of the question. See `skills/core/references/claude-science.md`.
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
8. Run the post-action hook protocol (see `skills/core/SKILL.md`).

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
   14 of `init` above), fully exit Codex, and restart it.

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
4. Verify the knowledge system is functional: check `~/.mycelium/knowledge/.last-audit` exists, confirm domain file count, report summary.

**Notes**:
- This mode is **global** — it sets up `~/.mycelium/knowledge/` which is shared across all projects.
- Safe to run multiple times. Existing domain files and their entries are never overwritten.
- The weekly audit (triggered by `mycelium-health.sh`) handles ongoing maintenance: staleness checks, INDEX.md regeneration, skills sync, dedup.
- Domain files start empty (header + trigger only). Entries accumulate through the post-action protocol's knowledge promotion step and the crystallize mode.

**References to consult**:
- `skills/core/templates/knowledge/domains.yaml` — domain registry (single source of truth for domain definitions)
- `skills/core/templates/knowledge/domain-table.md` — MEMORY.md routing table template
- `skills/core/templates/knowledge/entry-template.md` — entry format reference
