# Claim Ledger (`.living/claims.json`)

A **strongly recommended** (opt-in), deterministic state layer for multi-step
and multi-session Mycelium projects. It tracks which scientific conclusions have
been reviewed, which human-accepted assumptions or upstream caveats they rest
on, and which claims go stale when an upstream script, prose section, or shared
data asset changes.

Setup (`init`) strongly recommends enabling `.living/claims.json`, and
`analyze`, `report`, and `crystallize-findings` suggest enabling it for
multi-conclusion analyses when absent. Existing Mycelium repositories without
`.living/claims.json` continue unchanged.

## Epistemic states

Each claim declares `declared_state` (`asserted`, `conjecture`, or `retracted`)
and evaluates deterministically to one of five effective states:

| Effective state | Meaning | Crystallizable? |
| --- | --- | --- |
| `standing` | Reviewed, hash-synced to prose/scripts/tables/assets, zero open epistemic blockers, all upstream premises standing. | Yes |
| `contingent` | Otherwise cleared, conditioned on one or more **human-accepted** assumptions (own or inherited from an upstream claim). | Yes — **must carry caveats verbatim** |
| `conjecture` | Explicitly exploratory / unasserted (asserted downstream dependents stay `open` until promoted). | Yes (labeled exploratory), unless it, or any claim upstream of it at any depth, has missing, unsafe, or unreadable evidence, a flagged `data_asset`, an open epistemic finding, or is retracted |
| `open` | Unreviewed, hash-drifted, missing files/assets, open epistemic finding, unaccepted or edited assumption, flagged `data_asset`, or `open`/`retracted`/`conjecture` upstream premise. | **Blocked** |
| `retracted` | Withdrawn conclusion (automatically dirties downstream dependents). | **Blocked** |

## Safety invariants

- **Transactional locking & containment:** Every `--write` command holds a single
  durable POSIX lock around load → mutate → atomic replace, and rejects symlinks,
  special files, and out-of-repo paths for the ledger, artifacts, and review reports.
  An artifact or data-asset path that is a symlink, passes through a symlinked
  directory, or is a special file is never read: it becomes a
  `missing:unsafe_path:` reason on the claims that use it, and other claims are
  unaffected. Track data kept behind a symlinked directory by `column` and
  `description` (or a checksum file inside the repository) instead of by `path`.
  Likewise, a file that cannot be read or a report with an unclosed code fence
  becomes a `missing:unreadable:` reason on the claims that use it.
- **Dry runs:** Every mutating command (`plan-review`, `ingest-review`,
  `accept-assumption`, `resolve`, `flag-asset`, `unflag-asset`, `run-checks`,
  `sync-declared-deps`) saves nothing without `--write` and says so (on stderr
  under `--json`).
- **Human-only `contingent` sign-off bound to exact wording:** Run
  `accept-assumption` and `unflag-asset` only after the user has explicitly
  accepted that exact caveat, or released that flag, in the conversation, and
  pass the user's own name to `--by`. Never sign on the user's behalf or
  infer acceptance from silence. The name check is a guard against obvious
  agent identities, not proof of a human. Automated or agent
  signer identifiers are rejected by `accept-assumption --by`, open refuting
  findings (`refutes_assumption`) block sign-off, editing an assumption's text or
  kind invalidates its prior sign-off, and `resolve --status accepted_contingent`
  requires `--assumption <id>` pointing to a currently valid human-accepted caveat.
- **Structured review sidecar (`<report>.meta.json`) preferred over prose parsing:**
  When `<report-stem>.meta.json` (`schema_version: "mycelium-review-meta/0.1"`)
  exists next to a review report, `validate_review_report.py` and
  `claim_ledger.py ingest-review` validate it strictly (contained regular file,
  no duplicate JSON keys, exact schema/enums, exact `report_sha256` match to
  `<report>.md`, and 1-to-1 `F1..Fk` ID/category/severity parity) and read
  `snapshot`, `scope`, `dispatch`, and per-finding `claims`/`blocking`/`boundary`
  solely from the sidecar (enforcing sidecar scope on both claim clearance and
  coverage, and folding sidecar finding bindings into `finding_hash`). When the
  sealed sidecar already sets `claims` and `blocking` for every finding, omit
  redundant `--bind` flags on `ingest-review` — pass `--bind` only to override
  the sidecar or attach a human `--waive-hygiene-by` waiver (note that any
  `--bind F<n>=<C>:epistemic` makes `F<n>` blocking regardless of severity or
  sidecar `blocking: false`). A stale, malformed, or symlinked sidecar fails
  closed — ingestion never silently falls back to Markdown parsing when a
  sidecar file exists. Legacy reports without a sidecar continue using the
  Markdown metadata parser unchanged; pass `--require-sidecar` on
  `validate_review_report.py` or `ingest-review` to require a sealed sidecar.
- **Validated review ingestion & evidence binding:** `ingest-review` validates
  `## Findings`, consecutive `F1..Fk` IDs, no misplaced findings or unclosed
  fences, and the `## Finding tally` table before modifying the ledger. It
  ignores metadata inside fenced code blocks, preserves explicit `--bind`
  bindings on re-ingestion, reopens revised findings and hygiene TODOs whose
  content changed under a reused ID, and refuses to clear claims or record
  `--full` passes from stale reviews or without a review-time evidence snapshot.
- **Review-time snapshot in the report:** Run `plan-review --write` before the
  review and put its snapshot in the review report header as
  `**Claim ledger snapshot:** <sha256>`. Only that header can clear claims;
  `--snapshot` on `ingest-review` is a cross-check that must match it. If
  ingestion says the evidence changed since the snapshot, re-run the review.
  Never take a new snapshot or edit the header to make an old review fit.
- **Untagged Major findings block clearing:** Bind every Major finding either
  inline in the finding body (`**Claims**: C1, C2` and optional `**Blocking**:
  yes|no` — colons inside or outside bold and backticked IDs are accepted; bare
  parentheticals in `##### F<n>.` headings like `(C1)` are not auto-parsed) or
  explicitly with `--bind F<n>=<claim>:epistemic`, or `--bind F<n>=:hygiene`
  when it affects no conclusion. Until then the finding is stored in
  `unmapped_findings`, `check` exits non-zero, and no claim can be cleared or
  crystallized.
- **Epistemic blockers vs. hygiene TODOs (human waiver required for epistemic Majors):**
  Only `epistemic` findings block a claim or crystallization. Mechanical-category
  items (`Documentation & schema fidelity`, `Code quality`) and `Minor` findings
  may route to `hygiene_todos` or carry `**Blocking:** no` without human sign-off.
  `Major` findings in the five epistemic categories (`Empirical claims & results`,
  `Statistics & causal inference`, `Data pipeline & leakage`, `Bioinformatics`,
  `LLM coding antipatterns`) **cannot** be routed to `:hygiene` or downgraded via
  inline `**Blocking:** no` unless explicitly selected via `--bind F<n>=...:hygiene`
  with `--waive-hygiene-by "<Human Name>"` (same human-signer check and nonempty
  `finding_hash` binding as `accept-assumption --by`; waivers apply only to
  explicitly bound findings, survive unchanged re-ingestion even over inline
  `**Claims:**` tags, and expire automatically if the finding wording changes).
- **Verified `--full` passes:** `ingest-review --full` resets `last_full_review_hash`
  only when the unfenced report header (including indented continuation lines)
  includes both a whole-analysis / whole-repository `**Scope**:` line covering
  this ledger's analysis (rejecting incremental diff/PR/commit/working-tree
  reviews, wrong-analysis scopes, and `focus:` / `cleared:` markers) and a
  `**Sub-agents run**:` line documenting all applicable specialists with no
  skipped applicable specialists and a positive independent sub-agent dispatch
  count (`<N> specialists in <K> sub-agents` with `K >= 1`), rejecting
  voluntary `in-line` or zero-subagent self-reviews unless the header
  explicitly notes that sub-agents are unavailable on this host or hit the
  thread limit; allowing
  explicit `0 skipped` / `skipped: none`,
  the documented `bioinformatics self-skipped: no biology here` N/A self-skip on
  non-biology analyses, and `results-and-claims self-skipped: no empirical ...` on
  6-category pure-software reports). Targeted re-reviews (e.g., 2-agent
  verification passes or in-line verification re-reviews of prose fixes) should
  run `ingest-review --clear` **without `--full`** so dirty claims still clear
  cleanly while `full_pass_due` stays honest until a full specialist pass runs.
  `plan-review` also reports `recommended_dispatch` (`subagents` whenever any
  dirty claim lacks a verified independent sub-agent review matching its
  current non-prose evidence hash or has substantive check, provenance,
  missing-artifact, or flagged-asset blockers, vs. `verification_re_review`
  only when every dirty claim already matches a verified independent sub-agent
  review's non-prose evidence — such as prose-only fixes or finding
  confirmations — with no substantive drift or missing proof).
- **Executable proof obligations (`depends_on.checks`) & snapshot-bound receipts (`run-checks`):**
  Claims may optionally list ordinary project-native falsifier, known-answer, or
  tripwire files under `depends_on.checks` (e.g., `tests/test_invariant.py`,
  `scripts/08_tripwires.py`, `.R` checks). Check files are hashed into
  `evidence_hash` alongside `scripts` and `tables` (omitted when empty so
  existing ledgers keep byte-identical hashes) and checked for containment,
  symlink safety, and post-review mtime freshness. Run
  `claim_ledger.py run-checks --write` to execute declared checks (without
  `shell=True`, isolated temp pytest cache & JUnit XML result capture,
  `PYTHONDONTWRITEBYTECODE=1`, isolated process-group teardown, and full
  transitive artifact + ledger SHA-256/`lstat` identity snapshotting so checks
  that temporarily modify and restore evidence or run zero passing tests fail
  closed as `mutated`/`failed`). Receipts stored under `check_receipts` require
  the full runner-specific schema and positive pass counts for pytest/unittest;
  because `.living/claims.json` is an editable project file, receipts are
  snapshot-bound execution records (like `cleared_hash`), not cryptographic
  anti-forgery attestations — re-run `claim_ledger.py run-checks` directly when
  independent re-execution is needed. User-space check execution provides
  best-effort process-group, sentinel-pipe, and environment-marker descendant
  cleanup for project-owned tests; it is not an OS container/cgroup sandbox
  against intentionally adversarial checks. Opt-in enforcement via
  `verification.check_receipts` (`"advisory"` default vs `"required"`, at ledger
  or claim level): in `"advisory"` mode missing/stale receipts warn while an
  actively failing or mutating receipt on the current `evidence_hash` blocks
  clearance and crystallization; in `"required"` mode a fresh passing receipt
  matching `evidence_hash` is mandatory.
- **Read-only mechanical provenance & report-value verification (`verify`):**
  `claim_ledger.py verify` (and opt-in `verification.provenance`, at ledger or
  claim level) cross-checks each claim's `tables` against freshly read,
  symlink-safe, non-blocking lineage sources (`.living/log/data-lineage/*.json`,
  `.mycelium/io/obs/`, and Snakemake/DVC `.living/log/declared-steps/`, bypassing
  any cached index) and its linked `numbers.json` / `.manifest.json` values
  (`depends_on.value_files` or auto-discovered value files, matched across
  filesystem case aliases and pinned into review snapshots under opt-in
  enforcement) via `check_report_values.py`, strictly separating three verdicts:
  `verified` (either **Tier-1** tool-verified DVC `matches-run` output — authoritative
  over ambient hook noise and verifiable same-session before `Stop`, with live
  MD5/SHA-256, intact `.dir` membership, `matches-run` inputs, and lock-bound
  `params-match` parameters — or a **Tier-2** sole isolated single-stage observed
  write — verified pre-redaction via `call_isolation: "single-stage"` when
  command arguments are redacted, or directly parseable as a single-script
  command when unredacted — by a declared
  transitive script whose pre-run-proven `script_sha256` matches disk, including
  Snakemake `at-export` runs after `Stop` flushes the lineage manifest; see
  `workflow-guide.md` for Snakemake 9's `workflow_file: null` and `Rscript --vanilla`
  requirements, plus fresh linked report values), `unverified` (incomplete/lossy records such as missing observation
  stores, compound/truncated/redacted-unproven shell calls, `hook-post` or
  `stop-backfill` or legacy script digests not proven pre-run,
  overlapping/background runs, or `at-export`/`declared-at-export` — never
  misclassified as a contradiction), and
  `contradiction` (positive proof of drift or mismatch: `stale-value`,
  `changed-outside-record`, undeclared isolated observed producer,
  `producer_script_drifted`, direct file-edit overwrite of a table, or drifted
  declared workflow output/input/parameter). Modes: `"advisory"` (default,
  surfaces contradictions without blocking), `"no-contradictions"` (blocks
  positive contradictions while keeping `unverified` visible as flags in
  `check`, `plan-review`, `gate-crystallize`, and `verify`), and `"strict"`
  (requires full mechanical `verified` proof).
- **Opt-in cohort & split verification (`access_checks`, `claim_access_binding.py`):**
  Claims may declare an optional `access_checks` list targeting `mycelium.access.v1`
  records (`<repo-rel/access.json>#<name>`) written by `record_ids` / `record_disjoint`:
  - `{"kind": "same_set", "records": [...]}` (≥2 refs): asserts identical `axis`,
    `id_set_sha256`, and `distinct`, plus live `source.sha256` freshness on each
    referenced record that carries a `source`.
  - `{"kind": "same_order", "records": [...]}` (≥2 refs): adds `order_sha256` and
    `count` equality (missing `order_sha256` yields `unverified`).
  - `{"kind": "count_equals_value", "record": "<path>#<name>", "value_key": "<key>", "value_file": "<optional>", "field": "distinct"|"count"}`:
    asserts the recorded count matches the registered integer scalar in
    `numbers.json` / `.manifest.json` and checks that value's backing sources.
  - `{"kind": "disjoint_certified", "left": "<path>#<name>", "right": "<path>#<name>", "attestation_file": "<optional>"}`:
    verifies a matching `record_disjoint` attestation whose `left_id_set_sha256`,
    `right_id_set_sha256`, `left_distinct`, and `right_distinct` match both live
    records and whose `overlap_count == 0`.
  Missing `access.json` files, missing records, missing `order_sha256`, or missing
  attestations yield `unverified` (blocking `strict`, warning in
  `no-contradictions`/`advisory`); active mismatches, `overlap_count > 0`, stale
  attestations, stale record sources, or tampered `access.json` files yield
  `contradiction` (blocking `no-contradictions` and `strict`). Referenced
  `access.json` files are hashed into `evidence_hash` and pinned into review
  snapshots under enforcing provenance modes.
- **Citation & dataset-metadata grounding (`dataset_source_check.py`):**
  When a repository includes structured `data/metadata/<dataset>/source.json`
  sidecars (`mycelium.dataset_source.v1`, or explicit `data_assets[*].source_file`),
  `claim_ledger.py verify` checks citations 100% offline against those records:
  - Cross-checks explicit `<!-- cite:<asset_id_or_accession> -->...<!-- /cite -->`
    Markdown spans, `data_assets[*].description` / `caveat`, single-accession
    GFM table rows, and directly paired prose attributions (same parenthetical or
    immediately adjacent to a registered accession) for author, year, DOI, and
    PMID disagreements (`contradiction`), while ignoring unrelated method
    citations elsewhere in the same sentence.
  - Flags unregistered public study accessions (`GSE`, `GDS`, `PRJNA/E/D`,
    `SRP/ERP/DRP`, `E-*`, `phs`, `EGAS/EGAD`, `PXD`) as `unverified`.
  - Surfaces documented `metadata_overrides` (known upstream sample-label traps)
    in `claim_ledger.py plan-review` output so reviewers inherit them automatically.
  - Repositories without `source.json` remain a silent no-op.
- **Declared-step DAG verification, sync, blast radius & workflow coverage
  (`claim_declared_dag.py`, `sync-declared-deps`, `blast-radius`):** When
  committed Snakemake/DVC records exist under `.living/log/declared-steps/`,
  Mycelium walks the declared workflow graph in both directions strictly
  read-only (symlink-safe, bounded, cycle-safe):
  - **Multi-hop transitive staleness (`verify`):** Walks chained declared steps
    upstream across intermediate artifacts (including diamond DAGs), catching
    upstream input, parameter, output, and inter-step handoff drift
    (`declared_upstream_input_drifted`, `declared_upstream_param_drifted`,
    `declared_upstream_output_drifted`, `declared_chain_handoff_mismatch`),
    while degrading unexported clean DVC reruns, upstream `at-export` steps,
    cycles, and ambiguous multi-producers honestly to `unverified`.
  - **Backward dependency audit & sync (`check`, `sync-declared-deps`):** Walks
    upstream from each claim's `depends_on.tables` to surface undeclared
    scripts/workflow files, registered `data_assets`, upstream claims (via
    intermediate tables), and upstream data/parameter inputs as non-blocking
    `dependency_warnings` in `check` (collapsing multi-file dataset directories
    with 3+ sibling undeclared inputs into one bounded directory summary per
    step/script, matching observed-lineage input warnings). Run
    `claim_ledger.py sync-declared-deps`
    (dry-run default; `--write` to apply atomically) to populate missing
    `depends_on.scripts`, `depends_on.data_assets`, and acyclic
    `depends_on.claims` without duplicating edges already covered by upstream
    claims or deleting manual edges.
  - **Forward blast radius (`blast-radius`, `flag-asset`, `check`):** Walks
    downstream from any `data_asset` ID, repo-relative file path, or DVC
    parameter selector (`params.yaml` or `params.yaml:<dotted.key>` /
    `--param <dotted.key>`, narrowed via live `dvc.lock` when readable and
    conservatively file-level otherwise) to report every affected declared
    step, downstream output, and impacted claim (direct, declared-workflow, and
    transitive downstream via `depends_on.claims`). Flagging a `data_asset`
    with a `path` automatically propagates `flagged_data_asset` into claims
    whose tables lie downstream in `.living/log/declared-steps/`, even if the
    asset was omitted from `claim.depends_on.data_assets`.
  - **Declared-workflow coverage (`.living/workflow.json`):** When
    `.living/workflow.json` declares `"snakemake"` or `"dvc"`, claim tables not
    produced by any declared step (or containing declared directory output) are
    flagged as `table_not_in_declared_workflow` (`unverified` in `verify`,
    blocking `strict` and warning in `no-contradictions`/`advisory`, and an
    advisory warning in `check`), even if produced by an ad-hoc observed script
    run. Repositories with `"none"` or no `.living/workflow.json` are
    unaffected.
- **Non-blocking missing-edge & lineage warning floor:** `check`, `plan-review`,
  and `gate-crystallize` scan declared Python `scripts`/`checks` via `ast` for
  undeclared in-repo local `.py` imports (including `importlib.import_module`
  literals and nonempty ancestor/enclosing package `__init__.py` initializers for
  dotted and relative imports, skipping stdlib/third-party, `if TYPE_CHECKING:`,
  empty `__init__.py` markers, and paths already covered by transitive upstream
  claims) and cross-check `.living/log/data-lineage/*.json` for undeclared table
  producers (requiring isolated `created`/`modified` script-output evidence for
  observed producer warnings and labeling unobserved, overlapping, background, or
  multi-script-ambiguous outputs as inferred), possible undeclared in-repo inputs
  of declared `scripts`/`checks` (labeled inferred), and provenance gaps
  (`skipped`, unavailable/missing observations across both `actions` and
  `data_commands`, unresolved calls, or malformed/unreadable/symlinked
  manifests). These surface as advisory `dependency_warnings` and
  `lineage_warnings` without blocking `standing` claims.
- **Stable prose anchors & full-report passes:** Link claims via invisible HTML
  comments (`<!-- claim:C4 -->`) or conclusion-scoped numbered prefixes (`### 4.`,
  `4. **...**`), never exact heading prose. Reportless claims hash their `title`.
  `plan-review` emits `/mycelium:review <dir> --focus <dirty> --cleared <cleared>`
  between edits (using `/mycelium:review`'s scoped-review protocol; if running an
  older review skill without `--focus`, pass the dirty claim list in the prompt)
  and triggers `full_report_pass` whenever any tracked or untracked prose in a
  linked report changes.

## Minimal `.living/claims.json`

```json
{
  "schema_version": "mycelium-claims/0.1",
  "analysis": "replication-and-robustness",
  "data_assets": {
    "skcm_mut_count": {
      "column": "MUTATION_COUNT",
      "status": "ok"
    }
  },
  "claims": [
    {
      "id": "C1",
      "title": "MSK panel coverage 24/25",
      "report": "analysis/replication-and-robustness/REPLICATION_AND_ROBUSTNESS_RESULTS.md",
      "section": "1",
      "declared_state": "asserted",
      "depends_on": {
        "scripts": ["analysis/replication-and-robustness/scripts/01_msk_panel_coverage.py"],
        "tables": ["analysis/replication-and-robustness/outputs/tables/msk_panel_coverage.csv"],
        "checks": ["tests/test_panel_coverage_invariants.py"]
      }
    },
    {
      "id": "C8",
      "title": "Melanoma UV dose and metastatic site",
      "report": "analysis/replication-and-robustness/REPLICATION_AND_ROBUSTNESS_RESULTS.md",
      "section": "8",
      "declared_state": "asserted",
      "depends_on": {
        "scripts": ["analysis/replication-and-robustness/scripts/06_melanoma_burden_drivers.py"],
        "tables": ["analysis/replication-and-robustness/outputs/tables/melanoma_tumor_features.csv"],
        "data_assets": ["skcm_mut_count"]
      }
    }
  ]
}
```

## Common commands

Run these from the **project repository root** (so `--repo` defaults to the
project's `.living/claims.json`) via Mycelium's intact repository launcher
`.mycelium/helper.py` (`# mycelium-helper-shim:v1`, no `$MYCELIUM_PLUGIN_ROOT`
or `$(cat .mycelium/plugin-root)` shell variables needed). In a fresh clone or
standalone terminal without a managed `.mycelium/helper.py` (or if dispatch
fails on stderr), invoke
`python3 "$MYCELIUM_PLUGIN_ROOT/skills/core/scripts/claim_ledger.py" <subcommand>`
directly instead:

```bash
python3 .mycelium/helper.py claim_ledger init --analysis my-analysis
python3 .mycelium/helper.py claim_ledger check
python3 .mycelium/helper.py claim_ledger run-checks --write
python3 .mycelium/helper.py claim_ledger verify --provenance-mode no-contradictions
python3 .mycelium/helper.py claim_ledger sync-declared-deps --write
python3 .mycelium/helper.py claim_ledger blast-radius params.yaml:model.alpha
python3 .mycelium/helper.py claim_ledger plan-review --analysis-dir analysis/my-analysis --write
# run the review; its report header carries **Claim ledger snapshot:** sha256:...
python3 .mycelium/helper.py claim_ledger ingest-review .living/outputs/reviews/YYYY-MM-DD-review.md \
  --bind F1=C8:epistemic --bind F15=:hygiene --clear C1 --write
# Waiving a Major epistemic-category finding as :hygiene requires explicit human sign-off:
python3 .mycelium/helper.py claim_ledger ingest-review .living/outputs/reviews/YYYY-MM-DD-review.md \
  --bind F7=:hygiene --waive-hygiene-by "PI Name" --write
python3 .mycelium/helper.py claim_ledger accept-assumption C8 a1 --by "PI Name" --write
python3 .mycelium/helper.py claim_ledger resolve C8 F1 --status accepted_contingent --assumption a1 \
  --review .living/outputs/reviews/YYYY-MM-DD-review.md --write
python3 .mycelium/helper.py claim_ledger flag-asset skcm_mut_count --caveat "44% 8-oxoG artifact" --by "PI Name" --write
python3 .mycelium/helper.py claim_ledger unflag-asset skcm_mut_count --by "PI Name" \
  --note "re-called with the artifact filter" --write
python3 .mycelium/helper.py claim_ledger gate-crystallize C1 C8
```

The first `ingest-review` of a report pins the evidence of every claim whose
evidence matches the review-time snapshot, so after `accept-assumption` and
`resolve --status accepted_contingent` you can rerun the same `ingest-review`
with `--clear C8` to clear C8 without a new review. Unflagging an asset
restores the claims that depended on it only if nothing else about the asset
changed since they were cleared; if its file changed, they need review again.
