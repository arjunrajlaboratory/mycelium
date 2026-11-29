---
name: analyze
description: >
  Run computational analysis using the repository's registered datasets,
  conventions, and validation requirements. Use for clustering, PCA/UMAP,
  differential expression, survival or time-series models, statistical tests,
  sensitivity analysis, continuing prior analyses, or debugging unexpected
  analytical results. Do not use for merely previewing data, ingesting files,
  writing reports, brainstorming, repository setup, or unrelated code fixes.
---

# Mycelium — Analyze

Resolve bundled `skills/` and `network/` paths relative to the Mycelium plugin
root—the ancestor containing `.codex-plugin/` and `.claude-plugin/`. Resolve
analysis and `.living/` paths relative to the user's repository.

Start a new analysis or continue an existing one, routing to the appropriate convention packs installed in this repository.

## Steps

1. **Read manifests** to understand the project:
   - `analysis/ANALYSIS_MANIFEST.md` — existing analyses
   - `data/DATA_MANIFEST.md` — available data
   - `algorithms/ALGORITHM_MANIFEST.md` — available algorithms

2. **Continuing existing**: Navigate to `analysis/[name]/` and read its documentation file (UPPER_SNAKE_CASE of folder name, e.g., `SNP_ANALYSIS.md`).

3. **Offer a planning discussion before the first run.** For a new analysis, or new work (a new question, or a new method for its question) in an analysis whose `**Planning**:` record is missing or `pending`, ask once in plain text whether the user wants a short planning discussion: at most 5 questions, one at a time, each with the evidence found and a recommended answer, ending in a sourced plan to confirm before anything runs. Yes is the recommended default. If the user skips, ask no planning questions and go straight to the analysis with a short plan built from the request, repository evidence, and labelled defaults. Planning is read-only until the plan is confirmed or skipped. Full procedure: `skills/analyze/references/planning.md`.

4. **New analysis**: Create `analysis/[name]/` with documentation file (UPPER_SNAKE_CASE.md), `scripts/`, `outputs/`, `reports/`. If building on a parent analysis, record the lineage in the manifest entry. Record the planning outcome and the plan in the documentation file's `## Plan` section.

5. **Route to installed conventions**:
   - Read `.living/conventions/ACTIVE_CONVENTIONS.yaml` to see what's installed.
   - **Always consult** the core references: `skills/core/references/analysis-conventions.md` (structure) and `skills/core/references/statistical-conventions.md` (methodology). These are the baseline.
   - **If `robust-analysis` is installed** (check `.living/conventions/robust-analysis/`): Follow its conventions as the primary execution guide. Read `.living/conventions/robust-analysis/analysis-conventions.md` as the entry point — it links to detail files for strict execution, validation checks, sensitivity sweeps, null hypothesis testing, and adversarial probing. These conventions are non-negotiable when installed.
   - **If a domain convention is installed** (e.g., `bioinformatics`, `image-analysis`): Consult its `analysis-conventions.md` for domain-specific methodology. Domain conventions layer on top of robust-analysis.
   - **If multiple conventions apply**, follow the cascade: repo-local (`.living/conventions.md`) > domain > core.

6. **Check the data assumptions before running.** This step runs either way, whether the planning discussion happened or was skipped. When a statistical test or model depends on the sample table's structure (cohort sizes, unit of replication, pairing across timepoints, batch versus contrast), write those assumptions as a contract in `analysis/<name>/data_contract.json` and run `skills/core/scripts/data_contract_check.py` on it before the first analysis run. Take the contract's values from the plan's rows (step 3) or the repository, never from a first look at the data. A blocking alert stops the analysis until the user decides. **Never loosen the contract to make it pass** (drop a check, change a threshold, add a filter, switch the unit column) without the user's agreement, and log any agreed change to `.living/decisions.md`. Re-run it when the data changes. Full guide, contract format, and run command: `skills/core/references/data-contract-check.md`.

7. **Execution standards**:
   - Use marimo for exploratory work, plain Python scripts for reproducible pipelines.
   - Every analysis must have a `run.sh` or `run.py` that reproduces final outputs.
   - **Use the repository's workflow tool for kept results.** Once per session, run `python3 skills/core/scripts/setup_workflow.py --target-dir <repository root> status`. Exit 2 means the repository never chose: ask the user, record the answer with the same command ending in `choose snakemake`, `choose dvc`, or `choose none`, and commit `.living/workflow.json`. With `snakemake` or `dvc`, ask the user before the repository's first run through the tool (when it has no `Snakefile` or `dvc.yaml` yet): say that you will install the tool if it is missing, create its workflow files, and, for DVC, run `dvc init`, which stages files in git. Do not ask again if they chose the tool in this conversation after hearing that. Then follow `skills/core/references/workflow-guide.md`: every result the analysis writes under `analysis/<name>/outputs/` or `data/processed/` that a report, a registered value, or a later step will use comes from a declared step that lists its inputs (data, the script, config) and outputs, and is run through the tool. `run.sh` then calls the tool from the repository root, as the guide shows. Quick looks and scratch work need no step. Only one step per analysis may write `numbers.json` or `access.json`; the guide says where the `register_value` and `record_ids` calls below then go. With `none`, this item does not apply.
   - **Register reportable values with `register_value`** at the site that computes them. Any number or short phrase the analysis would expect a future report to quote (sample counts, thresholds, contrast phrases, headline metrics) goes through `skills/core/scripts/register_value.py`. The call writes `analysis/<name>/outputs/numbers.json`; the report's Phase-1 merge picks up the fragment automatically, and `scitexlintr` then catches drift between the manifest value and any quoted snapshot in the `.tex` source. When the number is read from a file the analysis wrote, pass `source={"path": ..., "locator": ...}` after writing and closing that file. The number is then hash-linked to those bytes, and the report gates flag it `stale-value` if the file changes. When the number also depends on a config file that the table does not reflect, such as a threshold, list both files: a threshold change can leave the table byte-identical. At filter, subset and split steps, also call `record_ids` (same file; R: `record_access.R`) to record which rows or features the step used or dropped. Only counts and fingerprints are stored. Full guide: `skills/core/references/report-values-guide.md`. Skip this only for values the report will never cite.
   - **Track conclusions in `.living/claims.json` (strongly recommended).** For any analysis with multiple conclusions, scripts, or sessions, maintain `.living/claims.json` (`skills/core/references/claim-ledger.md`). If `.living/claims.json` does not exist yet and no opt-out is logged in `.living/decisions.md`, ask once in plain text whether to initialize it now — **strongly recommending yes** — with `python3 skills/core/scripts/claim_ledger.py init --analysis <name>` (if the user declines, record the opt-out in `.living/decisions.md` so later sessions do not re-ask). Link each conclusion via `<!-- claim:C1 -->` anchors (or conclusion-scoped numbered headings) to its scripts, tables, upstream claims, and shared `data_assets`. Before `/mycelium:review`, run `python3 skills/core/scripts/claim_ledger.py plan-review --analysis-dir analysis/<name> --write` to record the review-time snapshot and scoped focus list, and put that snapshot in the review report header as `**Claim ledger snapshot:** <sha256>`; after review, bind every Major finding to a claim (or to `:hygiene`), clear every reviewed unblocked claim, and record full passes with `python3 skills/core/scripts/claim_ledger.py ingest-review <review_md> --bind F<n>=<claim>:epistemic ... --clear <claim_ids> [--full] --write`. If ingestion reports the evidence changed since the snapshot, re-run the review rather than taking a new snapshot so upstream edits and flagged inputs automatically surface stale downstream claims.

8. **Lint with `scilintr` after writing or modifying analysis code** (non-negotiable). This is a fast static analyzer that flags silent scientific commitments — things that look like ordinary software (broad `except`, positional indexing, unchecked joins, unannotated filters, label leakage, magic thresholds, unseeded RNGs, etc.). The core principle is: *scientifically meaningful choices must not be anonymous.* Read `skills/core/references/scilintr-guide.md` before invoking it the first time in a session — it explains the philosophy, the rule catalogue, and (critically) the `ANALYSIS_OK[category]: explanation` waiver mechanism. Workflow:
   - **Confirm the repository uses the linters, once per session**: `python3 skills/core/scripts/setup_linters.py status`. Exit 2 means the repository never chose: ask the user, recommending yes, and record the answer with `setup_linters.py enable` or `disable`. Check the entry for the analysis language: `scilintr` for Python, `scilintr-r` for R. If it is disabled, skip the linting steps below and say so in the analysis notes. If it is enabled, install it when missing without asking again.
   - **Check the version once per session**, for the implementation the analysis uses. Python: `python3 skills/core/scripts/check_linter_versions.py scilintr` reports the installed version and the latest on PyPI; it never installs, and if it is missing, install with `pip install scilintr`. R: the Python check does not apply (the R package runs as `Rscript -e 'scilintr::main()'`); `Rscript -e 'packageVersion("scilintr")'` gives the installed version, and `Rscript -e 'op <- old.packages(repos = "https://cloud.r-project.org"); cat(if ("scilintr" %in% rownames(op)) paste("update available:", op["scilintr", "ReposVer"]) else "no newer CRAN release", "\n")'` checks CRAN without installing; if it is missing, install with `install.packages("scilintr")`. If an update is available, tell the user and offer the upgrade — run it only with their agreement, since a newer linter can add rules and change what passes mid-analysis.
   - **After every code write or edit**, run `scilintr <file_or_dir>` on the touched files. The CLI is fast (sub-second on most files), so there is no reason to defer.
   - **Drive findings to zero**, either by fixing the pattern (preferred — most findings have a cleaner code path) or by adding a structured waiver (`# ANALYSIS_OK[category]: explanation; where the check/assertion lives`). A waiver must answer *what / why scientifically valid / where it is recorded*. Vacuous waivers (`# ANALYSIS_OK: fine`) are not acceptable.
   - **Before declaring the analysis complete**, run `scilintr` on the full analysis directory (e.g., `scilintr analysis/<name>/`) to catch cross-file rules (duplicate-parameter-source, shadow-overwrite, definition drift).
   - This is complementary to `/mycelium:review`, not a substitute. Lint catches structural patterns cheaply; review catches semantic and statistical issues.

9. **Run the post-action hook protocol** after significant steps (see `/mycelium:core` for the full protocol):
   - Update `analysis/ANALYSIS_MANIFEST.md`
   - Update the analysis documentation file
   - Log decisions to `.living/decisions.md`
   - Log learnings to `.living/learnings.md`. Derive `mitigation_type` by the rule in `skills/core/templates/learning-entry.md`: `structural` if a shipped test, assertion, type constraint, frozenset, or schema validation enforces it; otherwise `convention` if a `.living/conventions.md` entry covers it; otherwise `ambient-awareness`.
   - Run `skills/core/scripts/validate_structure.py`
