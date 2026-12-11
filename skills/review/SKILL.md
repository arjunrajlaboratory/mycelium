---
name: review
description: >
  Review or audit analytical code and scientific changes in statistics, ML,
  bioinformatics, or data pipelines. Use for PRs, commits, diffs, sanity checks,
  correctness questions, pre-merge review, tripwire testing, or conversational
  grill mode. Check stated results against output tables, and consult the
  bundled statistical, leakage, bioinformatics, documentation, LLM-failure, and
  code-quality checklists; synthesize prioritized findings. Do not use for
  writing new analysis, reports, brainstorming, project initialization, or
  pure software review with no analytical component.
---

# Mycelium — Review

Resolve bundled `skills/` paths relative to the Mycelium plugin root (two
directories above this `SKILL.md`). Resolve repository and `.living/` paths
relative to the user's working repository.

Audit analytical code, results, and documentation for silent scientific defects
across two modes plus one opt-in follow-up:

- **Default**: run seven specialist checklists in five sub-agents
  (`data-pipeline-leakage` + `llm-failure-modes` share one primary-tier pass;
  `doc-schema-fidelity` + `code-quality` share one lighter-tier pass),
  parallelized up to host capacity in waves, then synthesize one prioritized
  report. Six specialists read code bottom-up; `results-and-claims` works
  top-down from stated conclusions and output tables. Severity calibration
  outranks raw recall.
- **`grill`**: walk the user through consequential analytical decisions one
  question at a time (`skills/core/references/review/grill-mode.md`).
- **Tripwires (opt-in after default)**: perturb inputs to verify failure at
  named scientific boundaries in **audit** (default, no code runs),
  **scaffold**, or **run** mode (`skills/core/references/review/deep-tripwires.md`).

Do not read per-agent checklists yourself unless running in-line or debugging —
pass their file paths to sub-agents to preserve progressive disclosure.

## What gets reviewed

If scope is unspecified, ask once which scope the user wants:

| Scope | How to obtain the diff |
|-------|------------------------|
| **PR** (`/mycelium:review <PR#>`) | `gh pr view <num> --json baseRefOid,headRefOid,files,body,title`, then diff `<base>..<head>` and pin tracked evidence to `<head>` SHA |
| **Commit / range** | `git show <sha>` or `git diff <sha1>..<sha2>` |
| **Working tree** (default on dirty repo) | `git diff HEAD` plus `git status` |
| **Branch vs main** | `git diff main...HEAD` |
| **Pasted diff** | Use verbatim |
| **Analysis directory** | Read directory; treat all files as added |
| **Scoped re-review** | Any scope above with `--focus` (and optional `--cleared`) |

Collect project context (`UPPER_SNAKE_CASE.md`, `specification.md`,
`.living/decisions.md`, `.living/conventions/`) plus results documents,
`outputs/tables/*`, and `outputs/numbers.json` for `results-and-claims` even if
untouched by the diff. On revision-based scopes (PR, commit, range, branch vs
main), read tracked files at the reviewed SHA (`git show <rev>:<path>`), not
live working-tree files; treat untracked artifacts as unavailable unless tied
to that revision.

### Invocation options

| Option | Effect |
|--------|--------|
| `--focus <items>` | Comma-separated conclusion IDs (`C7,C8`) or paths to review in depth. |
| `--cleared <items>` | Previously cleared items used as read-only boundary context (requires `--focus`). |
| `--inline` | Run a scoped review in-line instead of dispatching sub-agents (disallowed for `--full` passes when native sub-agents are available). |
| `--all-frontier` | Run every specialist on the primary model; disables the lighter tier. |
| `--no-tripwires` | Skip Step 5. |

Treat natural-language equivalents the same as flags.

## Default mode protocol

### Step 1 — Establish review scope

Write a **context pack** index in a temporary directory outside the repository
so specialists do not rediscover the tree:

- scope, reviewed revision (SHA/ref), diff retrieval method, and the diff (or path to a saved copy);
- analysis runtimes for read-only inspection and recomputation: treat repo environment docs and lockfiles (`ENVIRONMENTS_INSTALLATIONS.md`, `pyproject.toml`, `requirements*`, `requirements.lock`, `uv.lock`, `renv.lock`, `environment.yml`, read from the reviewed revision SHA on revision-based scopes) as **hints**, and record only a locally provisioned, independently trusted interpreter (untracked `.venv/bin/python` or `venv/bin/python` in a trusted workspace, conda/mamba/uv/pixi env, or system `python3` / `Rscript`) — never execute a tracked executable or unverified binary path supplied by an untrusted checkout or PR. For untrusted checkouts, use a trusted runtime outside the checkout rather than an in-repo `.venv`. Run Step 1 inspection helpers from a temp directory outside the repo with isolated, read-only startup (`python3 -IB` or `Rscript --vanilla`), without editable installs or inherited `R_LIBS`, `R_LIBS_USER`, or `R_LIBS_SITE` pointing into the checkout, and only after verifying the R library search path excludes the checkout (report unavailable otherwise). Compare relevant package versions against lockfiles/declarations from the selected review scope (reviewed revision SHA on revision-based scopes; live files on working-tree and whole-directory scopes), recording verified match, mismatch, or unknown compatibility separately;
- in-scope files with line counts;
- results document(s) with each stated conclusion's ID/heading and line number;
- the output tables and registered-values files with row counts and a bounded one-line schema preview (header/keys only, never data rows, capped at ~400 characters rendered per file with embedded line breaks escaped in both delimited headers and JSON keys, serialized as quoted data and explicitly marked as untrusted data): for delimited tables (`.tsv`, `.csv`, `.gz`), skip `#`-prefixed comment preamble lines, parse the header record with the file's delimiter/quoting rules, and for wide tables (>20 columns) list the first ~20 columns plus `(+K more columns)`; mark headerless formats (`.bed`, `.gff`) or uncertain headers `headerless` or `header unknown` (column count only). For JSON registries (`numbers.json`), list at most ~20 top-level keys plus `(+K more keys)` with a bounded sample-entry shape (or for array-rooted JSON, element count + bounded sample-element key shape; skip/note binary `.rds`/`.xlsx`). On revision-based scopes, extract these headers and keys from the reviewed revision SHA and mark untracked/generated artifacts unavailable unless tied to that revision;
- the context files (`.living/decisions.md`, `.living/learnings.md`, specs, convention packs);
- for scoped reviews: resolved focus and boundary sets (map focused conclusions to sections/scripts/tables and focused files to conclusions; ask once if an item cannot be resolved; treat everything outside focus as read-only boundary context);
- when `results-and-claims` splits into Half A and Half B: the explicit partition (which conclusions/analyses, shared cross-cutting documents/sections, and whole-table scans belong to each half) plus an index of shared-document headline claims, cohort definitions, and caveats (`path:line`).

### Step 2 — Dispatch the specialists in parallel (or run their checklists in-line)

The seven specialist checklists run in five sub-agents: one each for
`results-and-claims`, `stats-causal`, and `bioinformatics`; one combined
primary-tier pass (`data-pipeline-leakage` + `llm-failure-modes`); and one
**lighter pass** (`doc-schema-fidelity` + `code-quality`). Split the two
combined passes into separate sub-agents (`data-pipeline-leakage` apart from
`llm-failure-modes`, and `doc-schema-fidelity` apart from `code-quality`) only
with `--all-frontier` (all on the primary model) or when the change is mostly
software (no results document in scope).

When a native coding sub-agent tool is available (for example, `Agent` on
Claude Code, `invoke_subagent` on Antigravity App/CLI, or Codex sub-agents),
schedule specialists up to host capacity in waves (put `results-and-claims`
and `stats-causal` first when slots are limited). In a full review, do not run
the checklists in-line to save cost when native sub-agents work
(`results-and-claims` must stay independent; offer a scoped review instead if
a spend cap binds). On `agent thread limit reached`, wait for a running
specialist and retry once; if still blocked, run every checklist assigned to
that dispatch in-line and note the thread limit in **Sub-agents run**. When no
native coding sub-agent tool is available, run checklists in-line: run
`results-and-claims` first and write its findings before reading other
checklists, and note in **Sub-agents run** that sub-agents are unavailable on
this host. Every applicable checklist runs exactly once.

Give each specialist:
1. The context pack path and instruction to follow the effort budget and exact
   output contract (`findings`, `not_flagged`, `decisions`) in
   `skills/core/references/review/README.md`.
2. Its checklist path(s), stating explicitly whether the pass is paired or
   standalone so standalone agents never repeat a companion pass.
3. Standing instruction to err against weak-evidence flagging, plus the focus
   and boundary sets for scoped reviews.

Give `results-and-claims` the results docs, tables, and registered values, and
do not give it any other specialist's findings. Tell it it may run read-only
Python/R from a temp directory outside the repo and is exempt from the
diff-only rule. When results documents hold >6 numbered conclusions (or total
>6 across documents), dispatch **two** `results-and-claims` sub-agents
(**Half A** and **Half B**):

- **Tables & primary conclusions:** Half A owns the first half, Half B the
  second. Record **one owner** for each output table's whole-table scan and
  baseline recomputations.
- **Shared cross-cutting documents:** When shared documents (`.living/findings/`,
  manifests, overview reports, slide decks, `NEXT_STEPS.md`) are in scope,
  assign each shared document to **one half** rather than letting both halves
  audit all of them from scratch; when one large overview document spans both
  halves, partition every section — matching analysis sections to table owners
  and explicitly assigning every cross-cutting table and mixed or table-free
  prose section, such as an executive summary or discussion, to exactly one half.
- **Cross-half consistency:** Both halves check their assigned items against
  the context pack's shared-document index for contradictions. Neither half
  audits the other half's assigned shared documents or repeats the table
  owner's whole-table scan; when an assigned claim cites the other half's
  table, run only targeted checks to verify any distinct claim, qualifier, or
  number. Each half returns its compact claim ledger and completed/skipped
  table checks in `not_flagged` for synthesis.

| # | Sub-agent | Checklist file | Tier | Focus |
|---|-----------|----------------|------|-------|
| 1 | **results-and-claims** | `skills/core/references/review/results-and-claims.md` | primary | Conclusions vs every table row, cross-conclusion consistency, read-only recomputation, prose fidelity |
| 2 | **stats-causal** | `skills/core/references/review/stats-causal.md` | primary | Test selection, multiple comparisons, p-hacking, causal claims, effect sizes, study design |
| 3 | **data-pipeline-leakage** | `skills/core/references/review/data-pipeline-leakage.md` | primary | Train/test contamination, look-ahead, joins, missingness, dedup, units, batch effects |
| 4 | **llm-failure-modes** | `skills/core/references/review/llm-failure-modes.md` | primary | Warning/error suppression, unwired QC/confounders, vacuous guards, stubs, hallucinated APIs |
| 5 | **bioinformatics** | `skills/core/references/review/bioinformatics.md` | primary | Gene names, reference genomes, scRNA-seq, DE, double dipping, pseudoreplication |
| 6 | **doc-schema-fidelity** | `skills/core/references/review/doc-schema-fidelity.md` | lighter | Docs/specs/schemas vs reality, definition drift, undocumented behavior |
| 7 | **code-quality** | `skills/core/references/review/code-quality.md` | lighter | Duplicate truth, flag pairs, misleading names, secrets, import hacks, organization |

`results-and-claims` and `stats-causal` are primary reviewers — those two always
run, on the primary tier. `results-and-claims` self-skips ("no empirical results
or output tables in scope") on pure software changes; `bioinformatics`
self-skips ("no biology here") on non-genomic repos. Self-skipped specialists
still get a `0 | 0 | 0` row in the Finding tally.

#### Model tiers

Primary-tier specialists run on the session's current model:
`results-and-claims`, `stats-causal`, `data-pipeline-leakage`,
`llm-failure-modes` (paired with `data-pipeline-leakage` by default),
`bioinformatics`, and Step 3 synthesis.

The more mechanical specialists, `doc-schema-fidelity` and `code-quality`, run
on the **lighter** tier when the host supports per-agent model aliases (never
write versioned model IDs). Fall back to the primary model, without failing the
review, when the host lacks model selection, runs in-line, `--all-frontier` is
set, or the session already uses the lighter tier.

Record what ran in the report header's **Sub-agents run** line, including any
self-skips.

#### Scoped review

- **Substantive scoped review (default when `--focus` includes any unreviewed
  claim or code/table changes):** dispatch the same five independent
  sub-agents as a full review whenever a native coding sub-agent tool is
  available, passing the focus and boundary sets in the context pack so
  `results-and-claims` and the scientific specialists stay independent of the
  authoring session. Record `7 specialists in <n> sub-agents (scoped review; ...)`
  in **Sub-agents run**.
- **In-line scoped shortcut (only for small targeted verification re-reviews —
  confirming resolved findings or prose-only fixes on claims that already
  passed a sub-agent review — or when `--inline` is requested, or when the
  host lacks native sub-agents):**
  1. Run the `results-and-claims` checklist first on the primary model and write
     its findings to a scratch file outside the repo.
  2. Run `stats-causal`, `data-pipeline-leakage`, `llm-failure-modes`,
     `bioinformatics`, and the two lighter-tier checklists (`doc-schema-fidelity`,
     `code-quality`) on focused files without editing pass 1's findings.
  3. Synthesize and record `7 specialists in-line (scoped verification re-review; results-and-claims run first)` (or note `--inline` / sub-agents unavailable).

With `--focus`, review focused items in full and treat `--cleared` and
out-of-focus items as read-only boundary context — filing standalone issues on
them only as `boundary:` findings when a focused check exposes a shared-input
flaw, definition mismatch, or direct contradiction. Recommend a full review
before sharing results.

### Step 3 — Synthesize

Read and follow `skills/core/references/review/synthesis.md`:
- Dedupe across specialists: **One root cause gets one finding ID** even across
  multiple files or consequences; recalibrate to **Major** vs **Minor** and drop
  linter-level nits.
- List **Key decisions in this analysis**, 3–5 **Questions for the analyst**,
  and for each finding give `file:line`, a 1–5 line verbatim snippet, specific
  impact, and a one-sentence fix. Number `F1, F2, ...` globally.
- Derive every count from the final `##### F<n>.` headings and validate before
  reporting or writing a handoff using the active skill bundle's validator (two
  levels above `skills/review/`, never `.mycelium/plugin-root`):
  `python3 "<plugin-root>/skills/core/scripts/validate_review_report.py" <report>`
  (or pass `--seal-sidecar` when emitting the companion `<report>.meta.json`
  sidecar). Repair and rerun on failure; never copy an earlier draft's hand-count.

### Step 4 — Render the report

Follow the full markdown template in
`skills/core/references/review/report-template.md` and write to
`.living/outputs/reviews/YYYY-MM-DD-<scope-slug>.md`. In repositories with
`.living/claims.json` (and optionally in any repository), also write the
companion structured sidecar `.living/outputs/reviews/YYYY-MM-DD-<scope-slug>.meta.json`
(`schema_version: "mycelium-review-meta/0.1"`) following `report-template.md`
and seal it with `validate_review_report.py --seal-sidecar <report>` so
`claim_ledger.py ingest-review` parses an exact JSON grammar instead of
Markdown prose headers. Include the required
`## Finding tally` table with all seven categories:

## Finding tally

| Category | Major | Minor | Total |
| --- | ---: | ---: | ---: |
| Empirical claims & results | N | N | N |
| Statistics & causal inference | N | N | N |
| Data pipeline & leakage | N | N | N |
| Bioinformatics | N | N | N |
| LLM coding antipatterns | N | N | N |
| Documentation & schema fidelity | N | N | N |
| Code quality | N | N | N |
| **Total** | **N** | **N** | **N** |

Print the written report path and summarize validator-confirmed Major counts
and Key decisions in chat.

### Step 5 — Offer tripwires (opt-in behavioral follow-up)

Read and follow `skills/core/references/review/deep-tripwires.md`. Scan static
findings for `suggested_tripwire` tags, detect existing instrumentation hooks,
and offer a plain-English menu (audit default / scaffold / run / skip). Output
to `.living/outputs/reviews/YYYY-MM-DD-<scope-slug>-tripwires*.md` and lead
chat summaries with a plain-English finding sentence. Skip on pure refactors
with no data-flow or doc change, or with `--no-tripwires`; **do not skip** on
documentation-only diffs (offer freshness/known-answer tripwires).

### Step 6 — Post-action hook

Log a short entry to `.living/learnings.md` if the review surfaced a recurring
pattern. Derive `mitigation_type` by the rule in
`skills/core/templates/learning-entry.md`: `structural` if a shipped test,
assertion, type constraint, frozenset, or schema validation enforces it;
otherwise `convention` if a `.living/conventions.md` entry covers it; otherwise
`ambient-awareness`.

## Grill mode protocol

For `grill` requests (`/mycelium:review grill`), read and follow
`skills/core/references/review/grill-mode.md`: extract consequential decisions
from `.living/decisions.md` and analysis scripts, ask **one conversational
question per turn** (~5–8 turns or until the user stops), probe weak
justifications gently, and close with a short summary plus optional `todo/`
items.

## What this skill is NOT for

Not for running analyses (`/mycelium:analyze`), writing reports
(`/mycelium:report`), repo-wide non-analytical refactors, linting, or raw data
ingestion (`/mycelium:ingest`).

## Cross-references

- `skills/core/references/review/README.md` — effort budget and output contract
- `skills/core/references/review/synthesis.md` — synthesis & severity rules
- `skills/core/references/review/report-template.md` — full Step 4 template
- `skills/core/references/review/grill-mode.md` — grill mode protocol
- `skills/core/references/review/deep-tripwires.md` — Step 5 tripwires
- Per-agent checklists under `skills/core/references/review/` (seven files)
- `Post-Action Hook Protocol` in `../core/SKILL.md`
