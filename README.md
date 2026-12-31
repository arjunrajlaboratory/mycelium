<p align="center">
  <img src="docs/figures/mycelium-logo.png" alt="Mycelium" width="600"/>
</p>

<!-- Badges -->
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![Validate Skill](https://img.shields.io/badge/CI-validate--skill-blue.svg)](.github/workflows/validate-skill.yml)

**A self-documenting, self-improving framework for analytical projects.**

Most analytical work disappears. You spend weeks figuring out the right normalization for a tricky dataset, discover that a particular clustering method fails silently on sparse data, or learn that a specific file format needs a workaround — and none of that knowledge is captured anywhere durable. The next person (or you, six months later) starts from scratch.

Mycelium changes this. It gives every analytical project a memory — a structured layer that records decisions, captures hard-won insights, and tracks what was done and why. Install the Mycelium plugin in Claude Code or Codex, point it at any project, and it scaffolds a living analytical framework. Every analysis, dataset, and decision is registered. Learnings accumulate. Domain-specific best practices flow in from the network.

**The bigger vision:** analytical projects shouldn't be isolated silos. A lab that works on RNA-seq, image analysis, and spatial transcriptomics is generating overlapping knowledge across all of those efforts — but that knowledge stays trapped in individual folders and the heads of the people who did the work. Mycelium is building toward a world where projects are nodes in a knowledge network: insights discovered in one project flow automatically to others that need them, domain expertise is packaged and shared, and the collective intelligence of a research group compounds over time instead of evaporating.

## Philosophy

Mycelium is named after the underground fungal networks that connect trees in a forest — sharing nutrients, signaling danger, and building collective resilience. Similarly, mycelium-enabled projects are nodes in a knowledge network:

- **Each project carries its own memory.** Decisions, learnings, and conventions are recorded as structured traces in the `.living/` directory, so every session starts with the accumulated intelligence of all previous sessions.
- **Projects grow smarter over time.** Gotchas encountered once are never forgotten. Patterns detected in learnings crystallize into conventions. The project evolves.
- **The network shares nutrients.** Domain-specific best practices (bioinformatics, image analysis, and more) are packaged as convention packs that any project can install. When one project discovers something generally useful, it can contribute back.

## Mycelium in practice

<p align="center">
  <img src="docs/figures/panel-a-workflow.png" alt="Mycelium workflow" width="900"/>
</p>

<em>Mycelium ingests research output, crystallizes it into structured learnings, decisions, and findings, and re-surfaces it to inform downstream work via the mycelial network. Knowledge that would otherwise evaporate between sessions compounds across them.</em>

## Claim Verification & Provenance

Beyond project memory, Mycelium includes a **hybrid verification compiler for scientific claims** — closer to a build system, test harness, and auditable review state machine than formal theorem proving. Claims remain in plain scientific prose anchored inside reports (`<!-- claim:C1 -->`) and are wrapped by three cooperating layers:

- **Deterministic mechanical kernel (`.living/claims.json`):** Content-hashes anchored prose, declared scripts, output tables, value manifests, and upstream claims so byte-level drift automatically reopens downstream claims. Opt-in enforcement modes (`verification.provenance`: `no-contradictions` or `strict`; `verification.check_receipts`: `required`; both default to `advisory`) also block clearance on DVC/Snakemake provenance contradictions, CSV/JSON locator or Markdown `val`/`spec`/`param`/`cite` mismatches, privacy-preserving cohort/split checks (`record_ids`, `record_disjoint`), and stale or missing `pytest`/R check receipts.
- **Independent adversarial review oracle (`/mycelium:review`):** Dispatches seven specialist checklists in cold-read sub-agents by default (with explicit host-fallback or scoped `--inline` support tracked in metadata) with raw-data recomputation to catch open-ended scientific and pipeline confounders, emitting sealed `<review>.meta.json` sidecars that block clearance on open epistemic blockers and unmapped Major findings.
- **Human governance & crystallization checks:** Scientific judgement calls and open caveats stay explicitly human-owned (`accept-assumption --by`, `--waive-hygiene-by`), while `claim_ledger.py gate-crystallize <IDs>` checks per-claim eligibility before promoting conclusions into `.living/findings/` (permitting `standing`, `contingent`, and eligible exploratory `conjecture` claims, and rejecting `open`, drifted, or blocked claims).

Across four live research repositories (bioinformatic analysis, theory development, benchmarking, and genetics/proteomics), this workflow has governed 61 claim ledgers, 195 cleared claims, 85 snapshot-bound test receipts, 90 DVC declared-step exports, and 71 independent subagent reviews, catching and resolving 43 distinct Major findings before crystallization.

Read the full architecture, DAG anatomy, and field summary in **[`docs/claim-verification.md`](docs/claim-verification.md)** (and the CLI specification in [`skills/core/references/claim-ledger.md`](skills/core/references/claim-ledger.md)).

## Quickstart

### 1. Install the plugin

**Claude Code:**

```bash
# Add the mycelium marketplace (one-time)
claude plugin marketplace add arjunrajlaboratory/mycelium

# Install the plugin
claude plugin install mycelium@mycelium
```

This permanently registers the mycelium plugin with your Claude Code
installation. Its shared skills—including the analysis, reporting, review,
development, and lifecycle-audit workflows—become available as namespaced slash
commands in all sessions.

**Codex:**

```bash
codex plugin marketplace add arjunrajlaboratory/mycelium
codex plugin add mycelium@mycelium
```

After approving the hooks (below), start a new task. Codex can invoke the
bundled skills implicitly, through the plugin picker, or explicitly by skill
name.

Before the first Mycelium task, approve all thirteen Mycelium plugin hooks with
the four steps under "Approve after the first start" below, so the approved
`SessionStart` hook is present from process startup. The hooks are bundled
with the plugin and resolve through Codex's dynamic `PLUGIN_ROOT`; they do not
embed a versioned cache path into your repositories.

Current Codex binds each hook approval to the installed plugin's contents, a
hash of every file in the installed plugin. Repeat the review after every
Mycelium upgrade or reinstall, including a downgrade or a reinstall of the same
version. Until you do, Codex skips all Mycelium hooks without warning inside
the task: no SessionStart context, no reminders, no Stop enforcement.

**Where to approve (observed on Codex 0.169.0, one machine, November 2026).**
Trusting the hooks in the terminal CLI's `/hooks` saved an incomplete approval
(no plugin-content hash). Afterwards `/hooks` may show the hooks as trusted or
active with nothing to review while Codex still skips every one of them. The
only complete approvals were saved while the Codex desktop app was running, so
for now approve the Mycelium hooks from the desktop app. In the desktop app
(ChatGPT.app, November 2026), approval is in **Settings → Hooks**, where the
Mycelium hooks are listed under **From Plugins** with a **Trust all** button,
or in a project chat's composer through the **Review hooks · N need approval**
chip. Approve only Mycelium's hooks: if other hooks are pending too, select the
`mycelium@mycelium` ones and use **Allow selected** rather than **Allow all**,
which would also approve unrelated commands. It is not on the plugin's own
page. Do not take `/hooks`
alone as proof. The reliable check is the `hooks/list` request to
`codex app-server`: every `mycelium@mycelium` hook must report `trustStatus`
`trusted`. Initialized projects also tell the agent to check, at the start of
each task, for the `SESSION HANDOFF PATH` line that SessionStart adds to its
context and to warn you when the line is missing.

**Approve after the first start, not right after installing (observed on
Codex 0.169.0, one machine, November 2026).** With the GitHub marketplace, the first time
the desktop app (or `codex app-server`) started after an install or upgrade,
Codex added a `.codex-marketplace-install.json` record to the installed plugin.
That changed the installed contents and voided any approval given before it.
So, after `codex plugin add`:

1. Fully quit the desktop app if it is running, then open it.
2. Trust the thirteen Mycelium hooks, and only those (see "Where to approve").
3. Fully quit and reopen the app, and restart any open Codex CLI sessions.
4. Confirm that the Mycelium hooks are still trusted: in Settings → Hooks, the
   Mycelium hooks under From Plugins should need no review (other hooks you
   left pending don't matter), and `hooks/list` from `codex app-server` for
   your project should list all thirteen `mycelium@mycelium` hooks, each with
   `trustStatus` `trusted`.

In that observation, the installed copy then stayed the same across restarts
and the approval held.

**Keep the marketplace on GitHub.** If the marketplace source is a local
folder, such as a Mycelium working checkout, every desktop-app launch re-copies
the plugin from that marketplace source, uncommitted files included. A change
since you approved to any file that gets copied into the plugin, even an
uncommitted edit, then changes the installed copy and voids the approval. If you once added a local folder as the
`mycelium` marketplace, switch it back:

```bash
codex plugin marketplace remove mycelium
codex plugin marketplace add arjunrajlaboratory/mycelium
codex plugin add mycelium@mycelium
```

Then follow the four approval steps above.

**Tracking `main` vs. pinning a release ref.** When the `mycelium` marketplace
tracks `main` (the default), Codex can auto-refresh the installed plugin in
place whenever commits merge to `main`, changing
`.codex-marketplace-install.json` and resetting all thirteen hooks from
`trusted` to `modified` even mid-thread. To avoid unscheduled trust resets
between releases, pin the marketplace to a release tag (`mycelium--v<X.Y.Z>`)
with `--ref` (if `mycelium` is already configured, remove it first with
`codex plugin marketplace remove mycelium`):

```bash
codex plugin marketplace add arjunrajlaboratory/mycelium --ref mycelium--v0.13.1
codex plugin add mycelium@mycelium
```

Follow the four approval steps above, and update the pinned ref when you choose
to upgrade. If you stay on `main`, re-trust the `mycelium@mycelium` hooks using
the four steps above whenever upstream merges refresh the plugin. Already-initialized
projects pick up the updated `MYCELIUM.md` mid-thread hook check after running
`migrate_existing_repos.py` (see "Updating Mycelium in Codex" below).

**Local Claude development install:**

```bash
git clone https://github.com/arjunrajlaboratory/mycelium.git
claude --plugin-dir /path/to/mycelium
```

Replace `/path/to/mycelium` with the actual path where you cloned it. This loads the plugin for a single session only.

**Antigravity App (development preview, separate from the IDE):**

The standalone App package is installed into one Git project at a time:

```bash
python3 tools/antigravity.py install --profile app \
  --destination /absolute/project/.agents/plugins/mycelium --python /absolute/python3
python3 tools/antigravity.py doctor --profile app \
  --destination /absolute/project/.agents/plugins/mycelium
```

Open the project in the App under the Default permission mode, start a new
conversation, and ask it to set up Mycelium. Then rerun `doctor` with
`--workspace /absolute/project` to confirm opt-in. The adapter reads the App's
step record in the shape of App 2.31.0, which live audits confirmed on App
2.32.1 and 2.33.0. A newer App version needs fresh native verification before
you rely on it. See the [App section](docs/antigravity-ide.md#standalone-antigravity-app-separate-profile)
for updates, removal and limitations.

**Antigravity CLI (`agy`, development preview, separate profile):**

The CLI package is also workspace-local, with its own profile:

```bash
python3 tools/antigravity.py install --profile cli \
  --destination /absolute/project/.agents/plugins/mycelium --python /absolute/python3
python3 tools/antigravity.py doctor --profile cli \
  --destination /absolute/project/.agents/plugins/mycelium
```

Run `agy --sandbox` from the project and ask it to set up Mycelium. Then rerun
`doctor` with `--workspace /absolute/project` to confirm opt-in. See the [CLI section](docs/antigravity-ide.md#antigravity-cli-agy-separate-profile)
for its limits.

**Antigravity IDE (development preview):**

From a clone of this repository, with Python 3.11 or newer:

```bash
python3 tools/antigravity.py install --dry-run
python3 tools/antigravity.py install
python3 tools/antigravity.py doctor
```

Open a new Antigravity IDE conversation after installation. The native package
contains the eleven base Mycelium skills and lifecycle hooks. It uses the model
selected in the IDE; it does not require another coding-agent CLI or provider
key. See [installation, model support, and validation status](docs/antigravity-ide.md)
for workspace installation, updates, removal, and the limits of this preview.

### 2. Initialize your project

Open your coding agent in a project directory and say:

> "Set up mycelium" or "Initialize living repo"

This scaffolds the living repository structure, manifests, the `.living/`
memory layer, canonical `MYCELIUM.md` guidance, and thin `CLAUDE.md` and
`AGENTS.md` adapters. **Core convention packs** (`robust-analysis`,
`report-generator`, and `idea-generator`) are installed automatically.

Setup also offers a declared workflow tool for analysis steps: Snakemake, DVC,
or neither. With one chosen, results that are kept come from steps whose
inputs and outputs are declared and that are run through the tool, so what a
result depends on is stated, and only out-of-date steps rerun. The answer is
recorded in `.living/workflow.json`; see
[`workflow-guide.md`](skills/core/references/workflow-guide.md). After each
run, the tool's own record of what each step read and wrote is exported to
`.living/log/declared-steps/`, which Mycelium's lineage index reads.

Setup also asks whether the project should use Mycelium's scientific linters
([`scilintr`](https://github.com/arjunrajlaboratory/scilintr) for Python and R
analysis code, `scitexlintr` for reports), recommends yes, and installs them on
yes. The answer is recorded in `.living/linters.json`; projects set up earlier
are asked the first time an analysis or report runs.

Setup also strongly recommends enabling the **Claim Ledger** (`.living/claims.json`;
overview in [`docs/claim-verification.md`](docs/claim-verification.md), CLI reference in
[`skills/core/references/claim-ledger.md`](skills/core/references/claim-ledger.md)),
which tracks reviewed scientific conclusions, upstream script/table/data-asset
staleness, human-accepted `contingent` caveats, and crystallization gates so
unreviewed or invalidated conclusions are not silently promoted into
`.living/findings/`. Existing projects without `.living/claims.json` continue
unchanged and are prompted once when starting a multi-conclusion analysis,
report, or findings crystallization.

**Claude Science (Claude Code only).** Anthropic's Claude Science plugins
for Claude Code come in two kinds. The domain plugins (`sci-bio-*`,
`sci-chem-*`, `sci-biochem-*`) add skills for particular databases and
methods, and Mycelium leaves them alone. The core plugin,
`claude-science@claudeai-claude-science`, does not fit a Mycelium project. It runs analysis in its own cells and tells the agent to keep
analysis out of the shell, while Mycelium's hooks, lineage record and Stop
check see only shell commands and file edits. Work done in cells is therefore
missing from Mycelium's record, and both tools use `analysis/<name>/`. We
strongly recommend turning the core plugin off in Mycelium projects. When
setup, an analysis, or a session that has the plugin loaded finds it enabled,
Mycelium explains this and asks once.
On yes it turns the plugin off for that project only, so it stays on in your
other projects. The answer is recorded in `.living/claude-science.json`; see
[`claude-science.md`](skills/core/references/claude-science.md) for the
reasons, the command, and what has and has not been tested.

**Codex hook approval:** if you did not approve the plugin hooks during
installation, trust all thirteen Mycelium command hooks now with the four steps
under "Approve after the first start" above, and confirm with `hooks/list`.
You can open `/hooks` in a current CLI (run `codex update` if it is absent) to
look at them, but on Codex 0.169.0 approving there saved incomplete approvals
(see "Where to approve" above). Codex deliberately skips untrusted command
hooks. Approve again after every plugin upgrade or reinstall: Codex invalidates
the approval whenever the installed plugin's files change, even though
repositories no longer retain a cache path. If your marketplace tracks `main`,
an upstream merge can also trigger an automatic refresh mid-thread (see
"Tracking `main` vs. pinning a release ref" above).

### 3. Install domain conventions (optional)

Once mycelium is running, install domain-specific convention packs by telling the active agent:

> "Install bioinformatics conventions" or "Install image-analysis conventions"

This uses mycelium's built-in `install-convention` mode to copy domain conventions into your project's `.living/conventions/` directory.

### 4. Start working

Work normally — analyze data, write code, build algorithms. Claude exposes the
actions as `/mycelium:*` commands; Codex namespaces the same shared skills
under the plugin name:

- `/mycelium:analyze` or `$mycelium:analyze` — start or continue an analysis (offers a short planning discussion first, then routes to installed conventions)
- `/mycelium:report` or `$mycelium:report` — generate a structured report
- `/mycelium:ideas` or `$mycelium:ideas` — brainstorm with disciplinary personas
- `/mycelium:ingest` or `$mycelium:ingest` — import new data with metadata and provenance
- `/mycelium:review` or `$mycelium:review` — analysis-aware code review for PRs, commits, or working-tree changes
- `/mycelium:harden` or `$mycelium:harden` — turn a learning's mitigation candidate into a test that proves it guards something, then mark the learning structural
- `/mycelium:codex-review` or `$mycelium:codex-review` — address Codex review comments and audit the whole branch for the same error pattern in one pass
- `/mycelium:transfer` or `$mycelium:transfer` — cross-pollinate learnings across sibling projects
- `/mycelium:develop` or `$mycelium:develop` — change the Mycelium plugin itself with cross-host TDD, pattern sweeps, and the release checklist
- `/mycelium:lifecycle-audit` or `$mycelium:lifecycle-audit` — black-box SessionStart/PostToolUse/Stop behavior through a real Claude Code or Codex task

Mycelium's hooks check, before a turn that did significant work ends, that the post-action protocol was followed:

- Manifests are updated
- Documentation reflects current status
- Decisions are logged with rationale
- Learnings capture gotchas and insights
- Scientific findings are routed to topic-based evidence ledgers
- Recurring patterns crystallize into conventions
- Transferable knowledge is promoted to global domain files

## Updating Mycelium in Claude Code

Update the installed marketplace plugin, then restart Claude Code so the new
skills and hooks are loaded:

```bash
claude plugin update mycelium@mycelium
```

## Updating Mycelium in Codex

Refresh the marketplace snapshot and install the version it now advertises:

```bash
codex plugin marketplace upgrade mycelium
codex plugin add mycelium@mycelium
```

The first command refreshes the configured Git marketplace. When the snapshot
changed, Codex 0.169.0's upgrade may already reinstall the plugin; the second
command is an explicit reinstall that makes sure the installed copy matches.
Then check and, if needed, approve the `mycelium@mycelium` hooks again,
using the four steps under "Approve after the first start" above. When the
installed files changed, Codex skips the updated plugin's hooks until you do,
even if `/hooks` shows them as active; a reinstall of identical files can keep
the approval.
Start a new task afterward so Codex picks up the updated skills and hooks.
You can confirm the installed version with:

```bash
codex plugin list --json
```

Existing Claude-backed Mycelium repositories continue to work without an
immediate migration because SessionStart and Stop supply the authoritative
private handoff path. Re-running migration after this update is nevertheless
recommended so static `MYCELIUM.md` guidance is refreshed from the legacy
shared handoff path. Repositories created with the early Codex preview may
contain `.codex/hooks.json` entries with a versioned cache path; run the
idempotent migration once after this update to remove those obsolete entries
in favor of the plugin-bundled hooks. To migrate, open a new task in that
repository and ask:

> Use `$mycelium:core` to migrate this existing Mycelium repository. Show me the
> dry run first.

Migration is idempotent, so it is safe to run again after future updates. It
preserves project-specific guidance and existing `.living/` knowledge.

## What a Mycelium-Enabled Project Looks Like

After initialization, your project has this structure:

```
project-root/
├── MYCELIUM.md                   # Canonical living-repository protocol
├── CLAUDE.md                     # Claude Code routing adapter
├── AGENTS.md                     # Codex routing adapter
├── ENVIRONMENTS_INSTALLATIONS.md # Environment setup and dependencies
├── todo/                         # Future work tracking
│   ├── TODO_REGISTRY.md          # Master registry of all items
│   └── [item].md                 # Detailed writeup per item
├── .mycelium/                    # Provider-neutral local session state
│   ├── plugin-root               # Machine-local bundled-resource pointer
│   ├── last-session.md           # Most recently accepted resume context
│   ├── locks/                    # Durable shared-writer locks
│   └── run/                      # Independent live root transactions
│       ├── claude/[session-id]/
│       └── codex/[session-id]/
├── .claude/settings.local.json   # Claude hook registrations
├── .living/                      # The memory layer
│   ├── INDEX.md                  # Knowledge summary with cluster routing
│   ├── claims.json               # Claim ledger (strongly recommended): reviewed conclusions & staleness DAG
│   ├── decisions.md              # Why choices were made
│   ├── learnings.md              # Gotchas, surprises, insights
│   ├── conventions.md            # Project-specific conventions (crystallized from learnings)
│   ├── conventions/              # Installed convention packs
│   ├── generated-conventions/    # Conventions packaged for contribution
│   ├── log/                      # Session-by-session event log
│   │   ├── LOG_REGISTRY.md       # Scannable registry with semantic summaries
│   │   └── YYYY-MM-DD-NNN-*.md   # Individual session logs
│   ├── findings/                 # Scientific findings by topic
│   │   ├── FINDINGS_REGISTRY.md
│   │   └── {topic-slug}.md       # Evidence ledger per topic
│   └── outputs/
│       └── knowledge-transfers/  # Cross-project transfer audit trail
├── algorithms/                   # Reusable methods (with ALGORITHM_MANIFEST.md)
├── analysis/                     # Analytical work (with ANALYSIS_MANIFEST.md)
├── data/                         # Data assets (with DATA_MANIFEST.md)
│   ├── raw/                      # Immutable originals
│   ├── processed/                # Transformed data
│   └── metadata/                 # Schemas, provenance
└── reference_material/           # External references (with REFERENCE_MANIFEST.md)
```

Every directory has a descriptive manifest — a registry of its contents with structured metadata. Nothing is orphaned. Every subdirectory has a documentation file named in UPPER_SNAKE_CASE of the folder name (e.g., `analysis/snp-analysis/SNP_ANALYSIS.md`), making documents instantly discoverable in search.

## Hooks — Automated Enforcement

Mycelium ships eleven hook scripts and registers the supported subset for each host:

| Hook | Event | Purpose |
|------|-------|---------|
| `mycelium-health.sh` | SessionStart | Loads session resume context, refreshes INDEX.md counts, injects knowledge summaries, runs the daily knowledge audit in code and notes learnings that could be promoted, notes a due cross-project transfer, and on `startup` surfaces anomaly-only low-yield `scilintr` rule telemetry alerts when enabled (`MYCELIUM_ADAPTIVE_HEALTH=0` or `MYCELIUM_AUTO_LINT=0` to disable); on `source="compact"`, resets active-recall dedupe/budget and re-injects the active session log pointer and compact knowledge map in place of the resume handoff, session-log rows, findings index, and counts (the per-start directives, such as the handoff path and any due audit or transfer, still appear) |
| `mycelium-active-recall.sh` | UserPromptSubmit; PreToolUse; PostToolUse (errors & recovery); PostToolUseFailure; Stop | Retrieves relevant repo rules/lessons via FTS5/BM25 (off by default; on after `active_recall.py install-hooks --repo-root .`, see below, or with `MYCELIUM_ACTIVE_RECALL=1`), attributes outcomes into `.mycelium/recall-ledger.json`, and supports opt-in parent/global recall |
| `mycelium-post-action.sh` | PostToolUse (shell) | Detects code execution (Python/R/Jupyter, plus shell-script, Snakemake, DVC, Slurm `sbatch`, and Nextflow runs) appends each run (time, the repo-relative script path without arguments, exit status) to the session log, and once per work cycle gives the agent the post-action facts and completion criterion. |
| `mycelium-activity-tracker.sh` | PostToolUse (file edits) | Silently tracks file modifications so edit-only sessions are also enforced |
| `mycelium-auto-lint.sh` | PostToolUse (file edits) | Runs diff-scoped `scilintr` on edited `.py`/`.R`/`.r` analysis files when opted in via `.living/linters.json` (`setup_linters.py enable`) and installed (`MYCELIUM_AUTO_LINT=0` or `setup_linters.py disable` to disable). Fails open |
| `mycelium-read-tracker.sh` | PostToolUse (Read) | Logs `.living/` file access for consumption telemetry |
| `mycelium-stop-check.sh` | Stop | Serializes data-lineage consolidation, auto-finalizes session logs, blocks session end if `.living/` wasn't updated after significant work, reminds about session summary |
| `mycelium-io-observer.sh` | PreToolUse (shell, file edits); PostToolUse (file edits; Claude also PostToolUseFailure) | Before each shell call, takes a stat snapshot of the watched repository scope; the shell PostToolUse (and, on Claude, PostToolUseFailure) diffs it to record which files were created, modified, or deleted during the call, for data lineage. These are changes observed while the call ran, not proof that it caused them; overlapping hooked calls are flagged. File-edit calls are only journaled (start and end), so overlapping calls can be flagged; they get no snapshot. Silent; never blocks a tool call. |
| `mycelium-data-tracker.sh` | PostToolUse (shell; Claude also PostToolUseFailure) | Captures analysis data-lineage events, joining each with the file observation for that call |
| `mycelium-antigravity-pre.sh` | PreToolUse (Antigravity IDE, App and CLI: `run_command`, file edits) | Runs the I/O observer's pre-snapshot through the Antigravity adapter, then always prints `{"decision": "allow"}` (which defers to the host's own approval policy) and exits 0, even if the observer crashes or hangs (a watchdog ends it in about 2 s). Never approves, denies or rewrites a call. |
| `mycelium-data-lineage-stop.sh` | Internal Stop phase | Consolidates session data-lineage events synchronously inside `mycelium-stop-check.sh`; it is not registered as a sibling command hook |

The hardening queue (`hardening_queue.py`) has its own switch. When
`.living/learnings.md` exists, each accepted Stop refreshes
`.mycelium/hardening-queue.json`, and a `startup` SessionStart shows its top
pending items in one line of at most 400 characters. `MYCELIUM_HARDENING_QUEUE=0`
turns off both the refresh and that line; `MYCELIUM_ACTIVE_RECALL=0` and
`MYCELIUM_AUTO_LINT=0` do not. The SessionStart telemetry alert about
low-yield `scilintr` rules (`adaptive_health.py`) is off when either
`MYCELIUM_ADAPTIVE_HEALTH=0` or `MYCELIUM_AUTO_LINT=0` is set. It judges only
recent history: the newest 20 session lint logs changed in the last 30 days,
and it reads at most 2 MiB of them, newest first, so an old noisy stretch stops
alerting. `MYCELIUM_TELEMETRY_WINDOW_SESSIONS` and
`MYCELIUM_TELEMETRY_WINDOW_DAYS` change the window (`0` removes that limit), and
`MYCELIUM_TELEMETRY_MAX_BYTES` changes the read cap.

Each identified Claude Code or Codex root receives a private runtime directory
and an exact handoff path in lifecycle context. Concurrent roots share durable
knowledge and registries through locked writers; accepted Stop publishes only
that root's completed handoff to `.mycelium/last-session.md`.

Claude hooks are registered per repository by `init_repo.py`. Codex hooks are
bundled once with the plugin in `hooks/hooks.json`; a small dispatcher no-ops
outside Mycelium repositories, refreshes `.mycelium/plugin-root`, and invokes
the shared scripts through Codex's dynamic `PLUGIN_ROOT`. Codex users must
trust all thirteen Mycelium command hooks (from the desktop app on Codex 0.169.0,
after its first start following the install; see "Approve after the first
start"), and repeat this after every Mycelium upgrade or reinstall. Codex exposes shell and unified-exec work
under the `Bash` matcher and file edits as `apply_patch`; read telemetry is
Claude-only because Codex does not expose its internal file reads to
`PostToolUse`. Codex reports both failed and passing shell runs through
`PostToolUse`. Its `tool_response` carries only the output text, so active
recall reads a shell run's exit status from Codex's own session transcript
(the record matching the hook's `tool_use_id`; only files under
`$CODEX_HOME/sessions` are read). That read happens only when the hook starts
Python: for a `PostToolUse` whose input shows no error text, with no recovery
pending for the session, the dispatcher returns first, so a run that fails
without printing error text (for example `test -f` or `grep -q`) is not seen.
Claude reports failures separately through `PostToolUseFailure`. On
Antigravity (`--profile ide`, `--profile app`, or `--profile cli`), local
active recall (off by default; see below to opt in) runs once
per turn at `PreInvocation` (prompt and prior transcript tool errors) and
attributes outcomes at `Stop`. The adapter forwards each edit it has verified
finished (in the native step store on the App and CLI, or the finished edit
call on the IDE) to recall in step order with the failures and re-runs, so a
failure, then an edit, then the identical command passing earns
`verified_crash_resolved` credit, as on Claude Code and Codex; an exit-0 re-run
with no verified edit before it is logged as a pass without credit.

SessionStart snapshots any pre-existing dirty or untracked work. Stop therefore
records only files changed during the current task, blocks immediately when
meaningful work has not been reflected into `.living/`, and cannot be bypassed
by retrying Stop. Data-lineage tracking also follows preceding shell `cd`
commands when resolving relative analysis and data paths.

For filesystem safety, `.mycelium/` and `.living/` must be real directories
inside the repository, not symlinks. Hooks safely no-op when either tree
contains a symlink, preventing a repository-controlled path from redirecting a
globally trusted hook outside the project. Replace the symlink with a local
directory and rerun structure validation before relying on lifecycle hooks.

## Progressive Disclosure Knowledge System

Mycelium includes a three-tier knowledge system that routes agents to the right information at the right time:

1. **Agent guidance routing** — `CLAUDE.md` and `AGENTS.md` point to the canonical protocol and project index.
2. **INDEX.md summaries** (injected at session start) — knowledge clusters per project, refreshed automatically. The default is a fast heuristic regenerated at every SessionStart in <1s; an opt-in LLM mode produces richer cluster narratives when desired. That mode uses a local Claude or Codex CLI; set `MYCELIUM_AGENT_CLI` to choose one explicitly.
3. **Global domain files** (`~/.mycelium/knowledge/`) — provider-neutral cross-project knowledge organized by domain. Legacy `~/.claude/knowledge/` files are migrated without overwriting newer files.
4. **Active Recall & Opt-In Grounded Federation** (`active_recall.py`, `memory_index.py`, `federated_recall.py`, `recall_attribution.py`) — local SQLite FTS5/BM25 retrieval surfaces compact Stage-1 pills on user prompts, allowlisted commands/edits, and shell errors, with on-demand expansion via `recall_lessons.py --expand ID ...` (default `--living-dir .living`). Local repo active recall is **off by default** until a controlled trial shows it helps. Turn it on for a repository by running `python3 "$(cat .mycelium/plugin-root)/skills/core/scripts/active_recall.py" install-hooks --repo-root .` from the project root (it records `{"active_recall": true}` in `.living/active-recall.json`, which is committed, so it applies to everyone working in the repository), or for one environment with `MYCELIUM_ACTIVE_RECALL=1`. `MYCELIUM_ACTIVE_RECALL=0` turns it off everywhere, and `uninstall-hooks` records the opt-out. Parent federation (`MYCELIUM_FEDERATED_RECALL=1` for ancestor `.living/` lookup) and global recall (`MYCELIUM_GLOBAL_RECALL=1` for `~/.mycelium/knowledge/` lookup) are **off by default**.

**Privacy & Cross-Project Data Boundaries:** Local active recall (off by default; on after `install-hooks` or with `MYCELIUM_ACTIVE_RECALL=1`) uses the repository's own `.living/` files as its memory, reads project files to detect changes and, on Codex, the tail of Codex's own session transcript (under `$CODEX_HOME/sessions`) for exit statuses. It writes state only under `.mycelium/`, plus one short-lived temp file in `$TMPDIR` that the shell hook removes. Enabling `MYCELIUM_FEDERATED_RECALL=1` or `MYCELIUM_GLOBAL_RECALL=1` allows ancestor `.living/` directories or `~/.mycelium/knowledge/*.md` to inject matching rules into prompts and records anonymized per-key injection/recovery counts in `~/.mycelium/global-recall-ledger.json`. Proactive global injection is gated by `Status` (`owner-confirmed`, `active`, `auto-verified`) and `Scope`; unreviewed global entries and entries with a free-text `Scope` never fire proactively (only on matching confirmed failures, labelled), and entries containing project-restricted scopes or user home paths are excluded. A lesson earns crash-recovery credit only when the exact failing command passes again, by an explicit exit status, after an observed change (an in-repo file's content changed, or a package/git step reported a change in its output); a plain retry, a no-op git step or a response with no readable exit status earns nothing. Quarantine counts only failures of the same command, either a repeat failure after the lesson was shown or a failure right after a warning shown before exactly that command (a later verified pass cancels them), pauses only unprompted reminders, and can be lifted with `recall_attribution.py release <id>`; released failures still count against promotion.

This replaces the naive approach of loading all `.living/` files at session start, which doesn't scale past the first few sessions.

## Architecture

Mycelium separates **skills** (actions) from **conventions** (reference material):

- **Skills** are shared Agent Skills under `skills/<name>/SKILL.md`. Claude exposes them as namespaced slash commands; Codex discovers them through the Mycelium plugin.
- **Convention packs** are collections of markdown files that skills consult for methodology guidance. They're swappable — different report conventions, different analysis approaches.
- **Hooks** enforce the framework automatically — detecting code execution, tracking file edits, and ensuring `.living/` stays current without manual intervention.

Skills route to whatever conventions are installed. Adding a new report style or analysis methodology is just adding markdown files — no plugin changes needed.

## The Network

Mycelium includes a marketplace of convention packs — some core (auto-installed), some domain-specific (opt-in):

### Core Packs (batteries included)

These are installed automatically during `mycelium init`:

| Convention Pack | Description |
|----------------|-------------|
| [robust-analysis](network/conventions/robust-analysis/) | Defensive execution, validation checks, sensitivity sweeps, null hypothesis testing |
| [report-generator](network/conventions/report-generator/) | Structured report generation with provenance — LaTeX PDF, or a self-contained HTML report with a companion slide deck and an optional review copy (needs [SpotCheck](https://github.com/arjunrajlaboratory/spotcheck)) |
| [idea-generator](network/conventions/idea-generator/) | Persona-based creative ideation for new analysis directions |

### Domain Packs (opt-in)

Install these for field-specific conventions:

| Convention Pack | Description |
|----------------|-------------|
| [bioinformatics](network/conventions/bioinformatics/) | RNA-seq, single-cell, genomics workflows |
| [image-analysis](network/conventions/image-analysis/) | Segmentation, quantification, microscopy QC |

Install a domain convention pack:

> "Install bioinformatics conventions"

Domain conventions layer on top of core conventions, providing specialized guidance for your field.

### Contributing Convention Packs

Have domain expertise? You can contribute convention packs:

1. Work in a mycelium-enabled project — learnings accumulate naturally
2. Run `crystallize` mode to extract patterns into conventions
3. Run `contribute` mode to package them for the network
4. Open a PR — the community reviews and merges

See [CONTRIBUTING.md](CONTRIBUTING.md) for details.

## The Living Loop

```
Accumulate -> Crystallize -> Transfer -> Contribute
```

1. **Accumulate**: As you work, log decisions and learnings. The project's `.living/` directory grows. Scientific findings are captured in topic-organized files with evidence tracking.
2. **Crystallize**: Periodically review accumulated intelligence. Recurring patterns become formal conventions. Transferable knowledge is promoted to global domain files (`~/.mycelium/knowledge/`).
3. **Transfer**: Cross-pollinate learnings across sibling projects. Insights discovered in one project are automatically adapted and applied to others that would benefit (`/mycelium:transfer`).
4. **Contribute**: Conventions that are generally useful get packaged and shared back to the network.

This is how the ecosystem improves: individual projects learn, patterns are extracted, knowledge flows across projects, and the community benefits.

## Companion Projects

- **[mycelium-extra](https://github.com/mdmanurung/mycelium-extra)** by Mikhael Manurung. Use it to approve an analysis plan before it runs and to check the runs against that plan afterwards, enforced by hooks. Mycelium's own hooks record work and remind you to log it, but they never block a run. mycelium-extra adds:
  - a planning skill (`grill`) that produces a sourced plan;
  - an approval gate that blocks covered scripts and commands until you approve the plan by its hash, and pins the input files the plan reads;
  - a `verify` skill that checks the record of what ran against the approved plan.

  It works in Claude Code and Codex, alongside Mycelium or in an ordinary repository. Mycelium's `harden` skill and data contract check were adapted from it. See its [documentation](https://mdmanurung.github.io/mycelium-extra/).

## Repository Structure

- **[`docs/`](docs/)** — Architecture guides and maintainer documentation, including [`claim-verification.md`](docs/claim-verification.md).
- **[`skills/`](skills/)** — Shared Claude/Codex skills. `core/` is the orchestrator; the other folders provide dedicated workflows.
- **[`skills/core/`](skills/core/)** — Shared resources used by the skills:
  - `hooks/` — provider-aware lifecycle hooks and compatibility helpers
  - `scripts/` — Python scripts for initialization, validation, index generation, findings crystallization, knowledge bootstrap
  - `templates/` — Templates for manifests, metadata, findings, conventions, reports, knowledge entries
  - `references/` — Reference docs for analysis, data ingestion, environment setup, and more
- **[`network/`](network/)** — The marketplace of convention packs.

## License

[MIT](LICENSE)
