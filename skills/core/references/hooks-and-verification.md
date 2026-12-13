# Automated Enforcement, Subagent Sessions, Verification & Troubleshooting

Reference details for `skills/core/SKILL.md`. Resolve paths starting with
`skills/` relative to the Mycelium plugin root.

---

## Automated Enforcement (Claude Code, Codex, and Antigravity Hooks)

Mycelium ships shared hook scripts in `skills/core/hooks/`. `init_repo.py`
registers Claude hooks in `.claude/settings.local.json`. Codex discovers thirteen
plugin-bundled command hooks from `hooks/hooks.json`; their dispatcher uses
Codex's dynamic `PLUGIN_ROOT` and no-ops outside repositories with `.living/`.
Antigravity loads root `hooks.json` from the installed plugin and translates
native `PreInvocation`, `PreToolUse`, `PostToolUse`, `PostInvocation`, and
`Stop` events into the same base hooks.

| Hook | Event | Purpose |
|------|-------|---------|
| `mycelium-health.sh` | SessionStart | Loads `.mycelium/last-session.md` for session resume (agent + user); warns if `.living/` is missing or incomplete; records session timestamp; on `startup`, surfaces active-recall escalations, hardening queue items, and low-yield `scilintr` telemetry alerts; after its output, launches `knowledge_audit.py` detached, which checks the global store and, when `~/.mycelium/knowledge/.last-audit` is >24h old, unreadable, or in the future (the stamp is the first token of line 1, e.g. `1791826296 daily-audit`), runs the daily knowledge audit in code (promotion candidates by exact title, staleness, INDEX counts, an `.audit-log.md` entry, then the stamp); the next start shows its notice, which asks for a background subagent to promote the listed candidates that apply beyond their project by id (`record_living_entry.py global --candidates-file … --candidate <id>`); a missing store gets a notice naming `init_knowledge.py`, and nothing is created |
| `mycelium-post-action.sh` | PostToolUse (shell) | Detects code execution, appends each run to the session log, and once per work cycle gives the agent this session's facts and the post-action completion criterion |
| `mycelium-stop-check.sh` | Stop | Consolidates data lineage synchronously, checks `.living/` was updated after significant work, and warns if the session summary was not written |

**Post-action enforcement**: The PostToolUse hook detects Python/R/Jupyter execution and pipeline runs (`bash run.sh`, `./run.sh`, `snakemake`, `sbatch`, `nextflow run`) in Bash calls (excluding tests, linting, pip, one-liners, and dry runs). For every such run it appends the time, the repo-relative path of the script it ran (never its arguments) and the exit status to the session log. On the first such run of a work cycle it also gives the active agent the facts and completion criterion of the Post-Action Hook Protocol in `SKILL.md`; it then stays silent until a `.living/` update starts a new cycle. The Stop hook serves as a safety net for non-analysis sessions.

**Stop hook logic**: SessionStart snapshots the repository's existing dirty state, so Stop reports only paths changed during the current session. The stop hook checks if `mycelium-post-action.sh` fired during the session (indicated by the presence of `.mycelium/mycelium-reminded.tmp`). If `.living/` was not updated afterward, it blocks immediately—even for a short session—and preserves its work timestamp so repeated Stop attempts cannot bypass enforcement. The one bound: the plain ".living/ not updated" block is given at most three times per transaction (for example because the user asked the agent not to update `.living/`); the fourth Stop accepts whatever changed in between, tells the user why, what it costs and what to do, marks the session log footer, and leaves a note the next session start shows once. A `.living/` update, an accepted Stop or a new work cycle resets the count; only a change set verified against the session baseline is released, so a missing baseline, a failed comparison, unrecorded work or any other block reason never is, and nothing is written into the knowledge files. If `.living/` was updated, it emits a non-blocking reminder to enhance the deterministic session summary. When the session works inside a subproject that keeps its own `.living/`, an update to that folder also satisfies Stop: baselines record the `.living/` folders on the path from the session's folder up to the repository root (symlinked `.living` folders and folders inside a nested repository do not count). Read-only sessions, config-only sessions, and sessions without meaningful activity are never checked.

Codex requires each exact plugin command hook to be reviewed and trusted, and
it binds each approval to the installed plugin's contents, so after first
install and after every plugin upgrade or reinstall, the user approves all
thirteen Mycelium hooks and restarts Codex, in the order of step 14 of
`Mode: init` in `modes-setup.md` (open the app once before trusting). Until
then Codex skips the hooks without any warning inside the task, and an
incomplete approval can look complete in `/hooks`. The generated
`MYCELIUM.md` therefore tells the root agent to check once, at the start of the
task, for the `SESSION HANDOFF PATH:` line that SessionStart injects and to
warn the user when it is missing. When the `mycelium` GitHub marketplace tracks
`main`, a mid-thread auto-refresh can also reset hook trust while a long-lived
thread is open; `MYCELIUM.md` instructs the agent to watch recognized script or
pipeline runs (excluding inline one-liners, and accounting for post-action
context debouncing), check `hooks/list`, and warn the user to re-trust rather
than silently writing manual session logs.
Codex matches shell and unified-exec work under `Bash`, and its activity tracker
parses `apply_patch` headers. The plugin registry and dispatcher resolve the
live `PLUGIN_ROOT` and refresh `.mycelium/plugin-root` automatically, so cache
replacement does not leave dead hook paths in repositories. Read-access
telemetry remains Claude-only because Codex does not expose internal file reads
to `PostToolUse`. Data-lineage extraction follows preceding shell `cd` commands,
so relative script and data paths are resolved from the directory where the
analysis actually ran.

---

## Subagent-Driven Sessions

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
| Codex hooks stopped firing mid-thread (recognized script/pipeline runs stop appending to `.living/log/` or first run of a work cycle gets no post-action directive) | Usually an upstream merge to `main` triggered a Codex marketplace auto-refresh, flipping hook trust from `trusted` to `modified` (inline one-liners such as `python -c` are intentionally excluded, and post-action context is debounced after the first recognized run per cycle while `.living/log/` appends still occur on every recognized run). Check `codex app-server` `hooks/list` to confirm `trustStatus`, then ask the user to re-trust only `mycelium@mycelium` using the four-step procedure in step 14 of `Mode: init` in `modes-setup.md` (quit/reopen desktop app, trust only `mycelium@mycelium`, quit/reopen desktop app and restart open CLI sessions, confirm `trustStatus` `trusted` via `hooks/list`, and start a fresh task) instead of writing manual session logs; optionally pin the marketplace with `--ref mycelium--v<X.Y.Z>` (see `README.md`). |
