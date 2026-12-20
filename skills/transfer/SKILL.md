---
name: transfer
description: >
  Cross-pollinate learnings across a meta-project's subprojects by scanning recent
  .living/learnings.md entries and identifying actionable knowledge transfers.
  Use when user says "transfer knowledge", "cross-pollinate", "sync learnings",
  or "knowledge transfer".
---

# Mycelium — Knowledge Transfer

Resolve bundled `skills/` paths relative to the Mycelium plugin root (two
directories above this `SKILL.md`). Resolve project and `.living/` paths
relative to the repositories being scanned. Confirm `.mycelium/helper.py` is
Mycelium's intact `# mycelium-helper-shim:v1` shim. If missing, modified, or
dispatch fails, use the bundled script.

Scan recent learnings across all subprojects, identify actionable cross-pollination opportunities, and **automatically apply** transfers to target projects' `.living/learnings.md` files. Generates an audit report afterward. This command is designed to run AS a subagent (background task), not in the main context.

**Total runtime target: <2 minutes.**

## Steps

### 1. Inventory projects

Glob for all `.living/learnings.md` files under the meta-project root:

```bash
find {meta-project-root} -path "*/.living/learnings.md" -not -path "*/node_modules/*"
```

The meta-project is found by walking up from the current repo to find the nearest parent directory that contains a `.living/` folder. If the current directory IS the meta-project (it has its own `.living/` and at least two subprojects that each have one), use it directly. A plain folder of repositories without its own `.living/` is not a meta-project: stop and say so.

List all subproject learnings files found. The meta-project's own `.living/learnings.md` is the baseline of already-transferred knowledge — treat it separately.

### 2. Read recent learnings (context-efficient)

- Read each subproject's `.living/INDEX.md` first to understand project context and entry counts.
- Use `tail -80` via Bash on each subproject's `learnings.md` to get only recent entries — **NEVER read full files** (some are 300KB+).
- Read the meta-project's `.living/learnings.md` last 100 lines as the baseline of already-transferred knowledge.

```bash
# For each subproject:
tail -80 {subproject}/.living/learnings.md

# For meta-project baseline:
tail -100 {meta-project}/.living/learnings.md
```

### 3. Cross-reference for transfer opportunities

For each recent learning in each subproject, evaluate:

- Does this apply to any **other** subproject? (shared infrastructure, similar analysis patterns, common pitfalls)
- Is it **already** in the meta-project's cross-project learnings (baseline check)?
- Would transferring this **concretely prevent a future issue** or **improve a workflow**?

Focus ONLY on actionable transfers:
- Debugging patterns that prevent bugs in similar code
- API/infrastructure insights affecting shared dependencies
- Workflow patterns improving similar processes
- Scientific methodology insights relevant to related analyses

IGNORE:
- Project-specific implementation details with no generalizable lesson
- Learnings already transferred to the meta-project (present in baseline)
- Trivial or obvious connections without concrete benefit
- Theoretical similarities without an actionable outcome

### 4. Apply transfers

For each identified transfer, **automatically append** the learning to the target project's `.living/learnings.md` using the learning entry template format. Derive `mitigation_type` by the rule in `skills/core/templates/learning-entry.md`: `structural` if a shipped test, assertion, type constraint, frozenset, or schema validation enforces it; otherwise `convention` if a `.living/conventions.md` entry covers it; otherwise `ambient-awareness`. Judge enforcement in the target project (see the rules below):

```markdown
### [YYYY-MM-DD] [Short Learning Title]

**Category**: [gotcha|edge-case|insight|failure|tip]

**Rule**: [One-line actionable rule to follow in this project]

**Applies when**: [Optional — concrete trigger or scope]

**Does NOT apply when**: [Optional — explicit exclusion boundary]

**What happened**: [Adapted description — rewritten for the target project's context, not copy-pasted verbatim from source]

**Why it matters**: [Why this is relevant to THIS project specifically]

**Resolution**: [The fix or pattern to apply]

**Tags**: [relevant, tags, for, searchability]

**mitigation_type**: [structural|convention|ambient-awareness — derived in the target, see below]

**structural_mitigation_candidate**: [The concrete test or check that would catch this in the target project, adapted from the source's]

source: [source project name] (auto-transferred by mycelium)
```

**Transfer rules**:
- Rewrite the learning for the target project's context — don't dump the source project's jargon
- Keep each field to one or two sentences; the entry still carries every field above, including both mitigation fields and `source:`
- Derive `mitigation_type` by the rule in `skills/core/templates/learning-entry.md`: `structural` if a shipped test, assertion, type constraint, frozenset, or schema validation enforces it; otherwise `convention` if a `.living/conventions.md` entry covers it; otherwise `ambient-awareness`. Judge enforcement in the **target** project, never the source: search the target's code (not only its tests) for a shipped check of any of those kinds, and read the target's own `.living/conventions.md`. A check the source shipped does not protect the target.
- The `source:` field with `(auto-transferred by mycelium)` tag makes transfers auditable and distinguishable from manual entries
- Also append each transfer to the meta-project's `.living/learnings.md` if not already present there (the cross-project aggregate), judging enforcement in the meta-project the same way. Derive `mitigation_type` by the rule in `skills/core/templates/learning-entry.md`: `structural` if a shipped test, assertion, type constraint, frozenset, or schema validation enforces it; otherwise `convention` if a `.living/conventions.md` entry covers it; otherwise `ambient-awareness`.
- Use `printf >> file` to append. Don't read the whole target file; `tail -30` is enough for the near-duplicate check

### 5. Generate report

Write an audit report to:
```
{meta-project}/.living/outputs/knowledge-transfers/YYYY-MM-DD.md
```

Use the template at `skills/core/templates/knowledge-transfer-report.md`.

If the output directory does not exist, create it:
```bash
mkdir -p {meta-project}/.living/outputs/knowledge-transfers/
```

The report serves as an **audit trail** of what was transferred and why. It is written AFTER transfers are applied.

Report constraints:
- **Max 50 lines** unless there are exceptional findings
- If no transfers are found, write a brief "all clear" report — this is expected most days
- Mark each transfer as `APPLIED` in the report

### 6. Update timestamp

```bash
date -u +"%Y-%m-%dT%H:%M:%SZ" > {meta-project}/.living/outputs/knowledge-transfers/.last-run
```

## Grounded Global Promotion & Hygiene

Alongside subproject cross-pollination, copy objectively verified, portable learnings into `~/.mycelium/knowledge/{domain}.md` and triage/audit global health. Promotion is deliberately conservative:

- `promote --apply` writes `Status: unreviewed`. An unreviewed global entry is never pushed unprompted; it appears only on a confirmed failure whose message matches it, labelled as not verified.
- A local candidate needs at least two exact re-run credits in its own project (the same failing command passed again after a real change) and no repeat failures. Cross-project candidates are similar learnings in two or more sibling projects; the umbrella's own `.living/`, transferred or promoted copies, learnings that name a sibling project as their origin, and near-verbatim copies of the same rule do not count as independent.
- Only `triage-global --apply` upgrades an entry to `Status: auto-verified`, and only when the global ledger shows exact re-run credits from at least two distinct projects (checkouts sharing a path, git directory or first-parent root commit count as one; projects that merged the same third-party history, and a shallow clone, count separately) with no repeat failures. Expect this to be rare: credit needs a plain single command (or a test run piped into `tail`/`head`) that fails, is fixed, and passes again.
- Both write commands refuse unless `MYCELIUM_GLOBAL_RECALL=1` is set or `--confirm` is passed. The global store is shared by every project on the machine, so `--confirm` is the user's consent, not yours: when a command reports `global_writes_disabled`, show the user what would be written (run it without `--apply` first) and ask. Pass `--confirm` only after the user explicitly agrees in this conversation, and never to get past the refusal on your own.
- Promotion refuses an entry whose title, rule, scope or tags name an absolute or home-relative path (`/mnt/...`, `~/...`, `C:\...`), and a cross-project entry whose text names one of the projects. Global entries carry project counts, never project names.
- Cross-project candidates come from sibling projects only when `MYCELIUM_FEDERATED_RECALL=1` is set or `--siblings-root` is given.
- `auto-verified` stamped by an older similarity rule counts only as an unreviewed hint; `triage-global --apply` relabels it. If the global ledger cannot be read, triage and audit report entries as unmeasured and change nothing. User-set statuses (rejected, contradicted, invalidated, on hold, superseded) are never re-promoted.
- `release` lifts a pause only; released failures still block verified-helpful, promotion and `auto-verified`.

```bash
# Preview objective local & cross-project promotion candidates (read-only):
python3 .mycelium/helper.py federated_recall promote --repo . --json

# Apply deduplicated promotions into ~/.mycelium/knowledge/ as Status: unreviewed
# (refuses unless MYCELIUM_GLOBAL_RECALL=1, or --confirm after the user explicitly agrees):
python3 .mycelium/helper.py federated_recall promote --repo . --apply --json

# Classify ~/.mycelium/knowledge/ by status, scope, portability and evidence (read-only by default);
# --apply upgrades only entries with exact re-run credits from 2+ projects (same guard as above):
python3 .mycelium/helper.py federated_recall triage-global --json

# Audit global entries against global-recall-ledger.json:
python3 .mycelium/helper.py federated_recall audit-global --json
```

## Constraints

- Total runtime target: <2 minutes
- NEVER read full learnings files — always use `tail -80`
- Use `printf >> file` to append entries. Don't read the target's whole learnings file: `tail -30` for the near-duplicate check below is enough (reading its `.living/conventions.md` and grepping its tests to derive `mitigation_type` is expected)
- Keep transferred entries concise: one or two sentences per field, with every field of the entry format above
- The `(auto-transferred by mycelium)` tag in the source field makes transfers auditable
- If a transfer would be a near-duplicate of an existing recent entry in the target (check with `tail -30`), skip it

## When this runs

- **Automatic**: Dispatched as a background capable subagent at session start when >24h since last run (triggered by `mycelium-health.sh` checking `.last-run`)
- **Manual**: User invokes `/mycelium:transfer` or says "transfer knowledge", "cross-pollinate", "sync learnings", or "knowledge transfer"
