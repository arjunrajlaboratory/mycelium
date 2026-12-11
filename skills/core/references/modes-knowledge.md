# Mycelium Core Modes — Knowledge, Crystallization & Network

Detailed step-by-step protocols referenced from `skills/core/SKILL.md`. Resolve
paths starting with `skills/`, `network/`, or `todo/` relative to the Mycelium
plugin root.

---

## Mode: `crystallize`

**Trigger**: "crystallize learnings", "review learnings", "extract patterns"

**Purpose**: Review accumulated learnings and propose new conventions.

**Steps**:
1. Consult `skills/core/references/skill-generation-guide.md`.
2. Consult `skills/core/templates/learning-entry.md` for the entry format used in `learnings.md` (entries start with `### [YYYY-MM-DD]` and have **Category**, **Tags**, **mitigation_type**, and **structural_mitigation_candidate** fields — use Tags for pattern clustering, and `mitigation_type` for recurrence-risk assessment).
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
