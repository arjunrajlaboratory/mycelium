# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- **Review copies of HTML reports (`skills/core/scripts/review_copy.py`,
  `network/conventions/report-generator/references/reviewable-html.md`).**
  - An optional second file, `[name]-report-spotcheck.html`, lets a reader press
    E for an explanation the author prepared and F to flag a passage. The
    report itself is not changed.
  - A guide can define a single `term`, which the copy underlines. This needs
    SpotCheck 1.6.0.
  - `key_points` mark the few passages where a particular reader's judgment
    could change what happens next, for the reader to step through. They need
    SpotCheck 1.7.0.
  - Guides live in `.reading-guides.json`, cite the manifest, and are stamped
    against the passage and evidence. A changed value, caption, or paragraph
    makes the guide stale and stops the build.
  - `review_copy.py notes` finds the passage behind each comment a reviewer
    sends back, or says that it cannot, and warns when the report has changed
    since its latest review copy. It matches whole words and numbers, stops when
    it cannot tell where a note begins, and lists text outside the comments.
  - The reviewer is the private SpotCheck package, which is not distributed
    with Mycelium. Set `MYCELIUM_SPOTCHECK` to a local copy. Without it (or
    without Node), reports are produced exactly as before.
  - The `report-generator` pack is now version 0.6.0. Existing projects keep
    their installed copy until refreshed with `python
    skills/core/scripts/install_convention.py --name report-generator`, which
    replaces local edits to the pack.

### Changed

- **Documentation sync for `0.13.0`–`0.13.1` DAG, provenance, and lineage
  underpinnings (`docs/claim-verification.md`,
  `skills/core/references/claim-ledger.md`,
  `skills/core/references/data-lineage.md`,
  `docs/plans/evidence-first-lineage.md`).**
  - Documents Tier-1 DVC `matches-run` vs. Tier-2 Snakemake `at-export`
    provenance precedence (including Snakemake 9 `workflow_file: null`), the
    SHA-256-verified `.mycelium/helper.py` launcher and PostToolUse
    `.mycelium/io/notes/` sidecar, `shell_ast.py`, Stop-time `script-unreadable`
    skip reconciliation, Codex yielded-call rollout closing (`host-completed`),
    detached shell-launch handling without 24h global overlap poison,
    line-by-line NDJSON observation streaming (32 MiB per-line / 512 MiB total
    caps), actual `R_INPUT_REGEXES`/`R_OUTPUT_REGEXES` static R I/O coverage,
    and the `0.13.1` base-R + offline Snakemake 9 shim and seeded-trap canary
    suites.
  - Clarifies in `docs/plans/evidence-first-lineage.md` that the immediate
    pre-architecture Step 1 package shipped in PRs #297–#299 while delivery
    steps 1–4 remain proposed.

## [0.13.1] - 2026-12-21

### Added

- **Base-R + Snakemake canary builder, offline Snakemake 9 shim, real-R Ubuntu CI
  provisioning, and full-stack real-hook E2E suite (`tools/snakemake_r_canary.py`,
  `tools/test_snakemake_r_canary.py`, `skills/core/scripts/test_e2e_snakemake_r.py`,
  `.github/workflows/validate-skill.yml`, `skills/lifecycle-audit/SKILL.md`).**
  - Adds `tools/snakemake_r_canary.py` (`create_snakemake_r_canary_repo` using
    `setup_workflow choose snakemake`, zero-CRAN base-R `01_qc.R` / `02_fit.R` /
    `03_postcheck.R` reading `params.yaml` with `na.action = na.fail`, vendored
    `analysis/_lib/record_access.R` + `analysis/_lib/register_value.py` declared
    as workflow inputs plus fallback to `python3` when `MYCELIUM_PYTHON` is
    exported empty, 2-rule root `Snakefile`, hardened offline Snakemake 9
    `make_snakemake_shim` executing rules under `bash -euo pipefail` and writing
    real Snakemake 9 `.snakemake/metadata/<b64>` JSON records, and CLI
    `--target-dir` / `--print-prompt`).
  - Adds `skills/core/scripts/test_e2e_snakemake_r.py` (`pytest.mark.platform`,
    failing loudly when `MYCELIUM_REQUIRE_R=1` and skipping cleanly otherwise if
    `Rscript` is absent) driving real Claude Code and Codex hooks across
    `snakemake --cores 1`, `export_declared_steps snakemake` (`workflow_file: null`),
    `check_md_report`, `dataset_source_check`, strict `claim_ledger verify` +
    unconfounded upstream `qc_summary.json` drift (`ambiguous_workflow_step_drifted`)
    and `qc_clean.csv` tamper (`access_source_stale`) detection, direct `Rscript`
    static input/output lineage + post-note ordering + Stop block→retry→accept,
    and flushed `manifest_v2` invariants; provisions `r-base-core` with
    `MYCELIUM_REQUIRE_R=1` in `.github/workflows/validate-skill.yml` so real
    `Rscript` executes on every Ubuntu CI run.

- **Seeded-trap scientific canary mode (`--mode traps`) and external hidden-oracle
  grader (`tools/canary_traps.py`, `tools/canary_repo.py`, `tools/grade_canary.py`,
  `tools/test_grade_canary.py`, `skills/core/scripts/test_e2e_full_lifecycle.py`,
  `skills/lifecycle-audit/SKILL.md`).**
  - Extends `tools/canary_repo.py` with `--mode {clean,traps}` to generate a
    deterministic 200-cell × 20-gene perturbation study (`analysis/canary_pilot/`)
    pre-seeded with 5 realistic traps that start RED out of the box: train/holdout
    leakage (`access.json` `disjoint_certified` failure), stale/drifted `REPORT.md`
    numbers/covariates/citations (`check_md_report` + `dataset_source_check`),
    batch-confounded decoy gene `G02` vs true `G01` effect (`+1.50`), pre-seeded
    `.living/learnings.md` donor `D4` retention rule + superseded decision history,
    and full 2-stage DVC + BioLean plumbing.
  - Adds `tools/grade_canary.py` (with lexical non-symlink path containment and
    hidden ground-truth oracle kept strictly outside generated checkouts) producing
    separate **Scientific / BioLean** and **Plumbing** scorecards (`--host
    none|claude|codex|antigravity-app`, `--json`), backed by unit/negative tests in
    `tools/test_grade_canary.py` and offline red→green real-hook E2E tests in
    `test_e2e_full_lifecycle.py`.

- **Deterministic full-stack E2E lifecycle suite, sanitized session-trace replay,
  and tiny scientific canary repo builder
  (`skills/core/scripts/test_e2e_full_lifecycle.py`,
  `tools/session_trace_replay.py`, `tools/test_session_trace_replay.py`,
  `skills/core/scripts/testdata/traces/*.json`, `tools/canary_repo.py`,
  `tools/test_canary_repo.py`, `skills/lifecycle-audit/SKILL.md`).**
  - Adds a `pytest.mark.platform` full-stack integration suite driving real
    Claude Code, Codex, and Antigravity App hooks (with real captured host
    envelopes and synthetic App WAL step store, zero mocked hooks) across a
    disposable 60-row 2-stage DVC + BioLean canary repository: `SessionStart`,
    unpaired vs paired `dvc repro` + `.mycelium/helper.py export_declared_steps`,
    `check_md_report --check-sources`, `dataset_source_check --strict`,
    `claim_ledger` (`sync-declared-deps`, `run-checks`, `verify --provenance-mode
    strict` proving `declared_tool_verified` DVC table producers, `plan-review`,
    `validate_review_report --seal-sidecar`, `ingest-review --require-sidecar`,
    `gate-crystallize`), real `agent_id` subagents (including Codex child-rollout
    reconciliation at main `Stop`) plus concurrent root-session isolation,
    deterministic yielded calls closed by `Stop`, Antigravity compaction
    `CHECKPOINT`, post-note work ordering before `Stop`, verified
    `.mycelium/helper.py` Stop retry, non-fallback handoff + exact registry
    finalization, and strict manifest / non-unavailable observation invariants
    (`0` skipped calls, `0` `<v>` summary leaks, `0` lingering `io/notes/` or
    `io/open/` files, `0` inline `note_hashes`).
  - Adds `tools/session_trace_replay.py` (`mycelium.session_trace.v1`) and 4
    anonymized trace fixtures under `skills/core/scripts/testdata/traces/`
    replaying real-world multi-event failure shapes (overlapping + main/subagent
    yielded Codex calls, post-note Stop retry, dynamic shell-variable wrapper vs
    helper calls + `<v>` summary redaction, and Claude unpaired/paired DVC
    export + `agent_id` subagent + `PostToolUseFailure` + concurrent root
    isolation) through the real hooks (parametrized in
    `test_e2e_full_lifecycle.py` for parallel/sharded CI execution, with fast
    schema, security/isolation, negative, and CLI tests in
    `tools/test_session_trace_replay.py`).
  - Adds `tools/canary_repo.py` (`create_canary_repo` using `setup_workflow
    choose dvc`, batch-adjusted held-out OLS benchmark, offline topological
    schema-2.0 `make_dvc_shim` with stale-output removal, and CLI `--target-dir`
    / `--print-prompt` BioLean smoke prompt) to generate a sub-2-second
    synthetic scientific repository for fast live-host BioLean smoke runs and
    `/mycelium:lifecycle-audit` sessions.

- **Evidence-first lineage step 1: verified `.mycelium/helper.py` launcher,
  per-call Bash note sidecars, and empirical audit (`mycelium_helper.py`,
  `session_file_changes.py`, `io_observer.py`, `mycelium-health.sh`,
  `mycelium-post-action.sh`, `mycelium_hook_state.py`, `init_repo.py`,
  `migrate_existing_repos.py`, `docs/plans/evidence-first-lineage.md`,
  `docs/plans/evidence-first-audit-2026-12-19.md`, #297).**
  - Introduces the SHA-256-verified repository-local `.mycelium/helper.py`
    launcher and allowlisted dispatcher (auto-seeded on `init_repo.py`,
    `migrate_existing_repos.py`, and `SessionStart`) so Mycelium's own CLI
    helper invocations are recognized cleanly by construction without brittle
    shell-emulation heuristics.
  - Preserves `.living/` notes written during non-overlapping Bash calls via
    per-call sidecar records under `.mycelium/io/notes/` (fixing Stop
    note-ordering false blocks and eliminating inline `note_hashes` bloat in
    `calls.ndjson`), tracks session file baselines via `session_file_changes.py`,
    and records the empirical lineage-warning audit and architectural plan.

### Changed

- **Clarify Snakemake and R strict-provenance guidance (`skills/core/references/workflow-guide.md`).**
  Replaces the sandboxed `XDG_CACHE_HOME="$PWD/.snakemake/cache"` recipe (whose
  `$` expansion marks calls `unisolated`) with a literal absolute cache path,
  and documents isolated `snakemake` calls, explicit `"Snakefile"` entries in
  `claims.json` (`workflow_file: null` under real Snakemake 9), post-Stop
  strict clearance for `at-export` outputs, `Rscript --vanilla` for
  `pre-run-proven` script hashes, and vendoring both `record_access.R` and
  `register_value.py` in `analysis/_lib/`.

- **Runtime hooks and generated guidance prefer verified `.mycelium/helper.py`
  (`mycelium_helper.py`, `mycelium_hook_state.py`, `mycelium-hook-lib.sh`,
  `mycelium-health.sh`, `mycelium-stop-check.sh`, `mycelium-post-action.sh`,
  `extract_data_lineage_event.py`, `generate_index.py`,
  `migrate_existing_repos.py`).** `SessionStart`, `Stop`, and `PostToolUse`
  directives now batch `.mycelium/helper.py` and per-helper target verification
  (`check:helper`: exact SHA-256, non-symlink state/launcher/pointer/bundle
  dirs and helper scripts, inherited state-override checks across reopen and
  self-`exec` paths, and device/inode match against the active plugin bundle
  with zero extra Python launches) before emitting
  `python3 <repo>/.mycelium/helper.py <helper>` commands instead of raw plugin
  cache paths, failing closed to bundled script paths when unverified.
  `PostToolUse` DVC export suppression now derives export status from parsed
  shell statements inside the existing `extract_data_lineage_event.py` pass
  (`--dvc-export-status`, replacing raw bash regexes so comments, heredocs,
  earlier exports, and `||`/`&` branches never suppress reminders while
  newline-separated exports work cleanly). `.living/INDEX.md` heuristic footers
  remain command-neutral while `SessionStart` startup and compaction render the
  verified `recall_lessons` command dynamically, and `migrate_existing_repos.py`
  upgrades both legacy bare and previous `$(cat .mycelium/plugin-root)` managed
  recall callouts to `python3 .mycelium/helper.py recall_lessons`.

- **Skill and template guidance updated for `python3 .mycelium/helper.py`
  (`skills/*/SKILL.md`, `skills/core/references/*.md`,
  `skills/core/templates/MYCELIUM.md.template`, `mycelium_helper.py`, #298).**
  Teaches `python3 .mycelium/helper.py <helper>` across Mycelium skill and
  reference snippets (with clean fallback when the shim is absent or
  user-owned) and expands the verified helper allowlist to cover all bundled
  CLI helpers.

### Fixed

- **Exclude redacted `<v>` / `<redacted>` placeholders from lineage manifest
  summaries and index frames (`extract_data_lineage.py`, `lineage_index.py`).**
  Un-evidenced/missing inputs and outputs that `commit_event()` redacts to `<v>`
  remain redacted on per-action records but are no longer aggregated as bogus
  `{"path": "<v>", "sha256": null}` entries under `summary.unique_inputs`,
  `summary.unique_outputs`, or `lineage_index` read/candidate frames.

- **Eliminate CI wall-clock, 2x scaling-ratio, and hook-teardown test flakes
  (`skills/core/scripts/test_*.py`, `skills/core/hooks/test_hooks_stress.sh`,
  `skills/core/tests/test_integration_stress.sh`, #296).** Converts sub-second
  wall-clock checks to CPU time (`time.process_time()`) with interleaved
  best-of-3 sampling, widens linear scaling probes from 2x to 4x, replaces
  contended-lock wall-clock timing with a batched lock-attempt spy, and adds
  retry-safe teardown in stress scripts so detached `SessionStart` workers
  cannot fail green runs.

## [0.13.0] - 2026-12-19

### Added

- **Citation and dataset-metadata grounding (`dataset_source_check.py`,
  `skills/core/templates/source.json`, `claim_model.py`, `claim_dag_eval.py`,
  `claim_provenance_verifier.py`).** Adds structured
  `data/metadata/<dataset>/source.json` sidecars (`mycelium.dataset_source.v1`)
  carrying canonical accessions, bibliographic citations, and documented
  `metadata_overrides`, with an opt-in ingest-time `fetch` resolver (GEO SOFT /
  PubMed / Crossref) and 100% offline claim-ledger verification of
  `<!-- cite: -->` spans, `data_assets` descriptions, and accession-paired
  citations plus automatic override surfacing in `plan-review`.
- **Privacy-preserving split disjointness attestations (`record_disjoint`) and
  claim-level `access_checks` verification (`register_value.py`,
  `record_access.R`, `claim_access_binding.py`, `claim_model.py`,
  `claim_provenance_verifier.py`).** Analysis scripts in Python and R can now
  call `record_disjoint(left_name, left_ids, right_name, right_ids, axis=...)`
  to compute NFC-normalized ID-set fingerprints and exact `overlap_count`
  in-process and store only counts and SHA-256 digests under the optional
  `"disjoint"` list of `analysis/<ns>/outputs/access.json` (`mycelium.access.v1`,
  never raw IDs). Claims in `.living/claims.json` may declare opt-in
  `access_checks` (`same_set`, `same_order`, `count_equals_value`,
  `disjoint_certified`) verified during `claim_ledger.py verify` and bound into
  evidence hashes and review snapshots under enforcing provenance modes.
- **Tier-1 declared-tool provenance authority and covered Stop lineage-gap
  reconciliation (`claim_provenance_verifier.py`, `declared_note.py`,
  `extract_data_lineage.py`, `lineage_index.py`, `mycelium-stop-check.sh`).**
  Declared DVC and Snakemake outputs with verified cryptographic digests (MD5
  and `.dir` membership lists) and fresh upstream chains are now authoritative
  over ambient hook noise (overlapping observations, open calls, historical
  background jobs, or unhashed superseded writes), while still failing closed on
  real drift, direct edits, or later conflicting writes. Stop-time lineage
  reporting reconciles skipped commands whose writes are covered by `io_observer`
  observations (including overlapping observations) instead of emitting spurious
  `LINEAGE GAP:` warnings.
- **OS-liveness expiry for orphaned edits and expanded Codex call reconciliation
  (`io_observer.py`, `mycelium-hook-lib.sh`, `mycelium-data-tracker.sh`).**
  In-process edit intervals record host-process identity (`owner_pid`,
  `owner_start`, `owner_domain`) so edits whose owner process exited expire
  deterministically instead of blocking later calls. Codex rollout
  reconciliation (`close_codex_completed`, `close_codex_subagents_completed`)
  now closes completed calls across prior turns, aged same-turn intervals, and
  untracked (`task is None`) background/detached calls while preserving host
  `task` identifiers across duplicate `PreToolUse` hooks.
- **Claim-verification architecture overview (`docs/claim-verification.md`,
  `README.md`).** Documents Mycelium's three-zone verification model (mechanical
  kernel, 7-specialist adversarial review oracle, and human governance /
  crystallization gate), staleness propagation across `.living/claims.json`,
  inline `val`/`param`/`spec`/`cite` bindings, and multi-repo field metrics.

### Changed

- **Shared shell lexer with optional `shfmt` adapter (`shell_ast.py`).**
  Consolidated duplicated shell lexing across `claim_provenance_verifier.py`,
  `lineage_index.py`, `io_observer.py`, and `lineage_redact.py` into a shared
  `shell_ast.py` module with an optional `shfmt` AST backend.
- **Simplified `io_observer` background/wait detection and removal of 24-hour
  global overlap poison (`io_observer.py`, `lineage_index.py`).** Replaced
  heuristic shell-emulation background scanners and adversarial wait allowlists
  with direct top-level launch detection (`&`, `nohup`, `setsid`, `disown`, `at`,
  `batch`, `screen -d`, `tmux new -d`) and an O(N) flat top-level bare/`VAR=$!`
  `wait` recognizer, eliminating false background flags on synchronous heredocs
  and scripts. Removed the 24-hour cross-session global overlap poison window so
  one background job no longer taints unrelated later sessions.

### Fixed

- **Strict provenance verification no longer drops joined DVC/Snakemake steps on
  non-current or overlapping observed writes, and verifies `run.sh` wrapper
  declared-step chains (`claim_provenance_verifier.py`).** When `lineage_index`
  deduplicates a `declared-tool-verified` output onto the single matching
  observed write, non-current writes (e.g., under unrelated historical repo gaps)
  and non-sole current writes now evaluate the joined declared step (preserving
  drift, conflicting-observed, and non-zero exit checks) rather than degrading
  to `observed_write_record_incomplete` or `observed_write_shared`. Current sole
  `run.sh` wrappers verified by `_event_wrapper_ran_tool` also evaluate their
  joined declared step chain so input drift behind an unchanged wrapper is caught.
- **Strictly superseded unhashed observed writes (`superseded-unverified`) no
  longer permanently block `declared-tool-verified` provenance
  (`claim_provenance_verifier.py`).** `conflicting_observed` now excludes
  `superseded-unverified` entries alongside `superseded` (consistent with every
  other status check in the verifier); later maximal writes that are unhashed,
  conflicting, deleted, or direct edits still block verification.
- **Live DVC directory provenance, concurrent unlink ordering, DAG scaling, and
  shell fallback proofs (`claim_provenance_verifier.py`, `claim_declared_dag.py`,
  `export_declared_steps.py`, `extract_data_lineage_event.py`, `io_observer.py`,
  `lineage_index.py`).** Fixed DVC `.dir` member export and `.dvcignore`/non-UTF-8
  handling, pre-walk snapshot ordering for overlapping unlinks, O(1) lock-index
  and DAG memoization scaling, and strict simple-command span guards on shell
  fallback execution proofs.
- **Managed helper variable scoping and `export PATH=...` handling
  (`extract_data_lineage_event.py`).** `_inspect_root_var_command_start` and
  scoped heredoc/variable hazard scans now preserve managed Mycelium helper
  variables across `export PATH="$PWD/.venv/bin:$PATH"` and benign shell
  constructs (eliminating spurious `script-unreadable` / `unresolved-variable`
  skips) while keeping unquoted word-splitting exports and repo-local path
  overrides fail-closed.
- **Observation stores larger than 32 MiB now stream cleanly during lineage
  extraction (`extract_data_lineage.py`).** Replaced the fixed 32 MiB whole-file
  read cap on `.mycelium/io/obs/.../*.ndjson` with an `O_NOFOLLOW`-verified
  streaming reader and incremental key reduction bounded by unique observation
  IDs, eliminating silent `missing_obs` drops and false `LINEAGE GAP:` warnings
  in long-running sessions while failing closed on symlinks, malformed/truncated
  JSON, or cross-session records.

## [0.12.2] - 2026-12-14

### Added

- **Antigravity: the edit-record census reports App 2.36+ argument forms
  (`antigravity_app_store.py`).** `edit_shape_report()`, and so `doctor`'s
  `app_edit_records`, now has `wire_shapes`, and `edit_shape_report(conversation=...)` scans one
  named conversation. It counts the completed calls with supported arguments
  that used a batch `edit_file` (`Edits`), `NotificationTimeoutSeconds`
  or `BypassSandbox: true`, so a live audit can tell whether it exercised them.
- **Runbook: targeted live probes** for paths a natural audit rarely reaches:
  SessionStart budget short forms, Codex yielded calls closed at Stop, and the
  App 2.36+ argument forms. Each was checked live. A release step now runs
  them for changed paths the host audits missed.

### Fixed

- **Codex: a subagent's yielded command that exited unpolled is now closed at
  Stop (`io_observer.py`).** Codex 0.177.3 sends no Stop for a subagent, so
  the subagent reconciliation from 0.12.1 never ran, and such calls stayed open,
  which can mark later work as overlapping. The main agent's Stop now finds each
  open subagent's own rollout, checks that its `session_meta` names that
  thread and this session, and closes the calls it shows exited once the
  subagent is between turns (mid-turn, its own PostToolUse may still come).
- **Antigravity: deeply nested tool arguments are refused the same way on every
  Python (`antigravity_app_store.py`).** The native store reader relied on
  `json.loads` raising `RecursionError`, which Python 3.14 no longer does at that
  depth, so such input was rejected with a different reason and counted as an
  unrecognized edit shape. The reader now caps array and object nesting at 64
  levels before parsing.
- **Observer: a command whose start missed the journal still counts as
  overlapping at turn end (`io_observer.py`).** When a PreToolUse lost the
  journal lock and left only a fallback marker, `turn_end()` deleted the marker
  without recording anything, so a command running at the same time in another
  conversation could be credited as the only one running. Turn end now writes a
  start-unknown interval and a `turn-ended` expiry for such markers before
  removing them. It deletes no marker unless that write succeeds, and keeps
  markers whose interval became background.
- **Antigravity: Stop waits on the command it first saw, even if a later row
  replaces it at the same step (`antigravity_hooks.py`,
  `antigravity_app_store.py`).** If a pending command's native row was
  replaced by a new `call_id` that had already finished, Stop could treat the
  step as settled while the original command might still be writing. The first
  `call_id` seen at each step is now kept (`app_command_calls`), and the
  unposted-command check fails closed when the store's row no longer matches it.
- **Provenance: DVC directory (`.dir`) inputs are verified instead of always
  reported unverified (`claim_provenance_verifier.py`).** A declared step's
  DVC directory input now counts as verified when its exported member list
  matches the `.dir` digest and the live directory holds exactly those files
  with matching bytes. It is reported as drifted when a verified manifest
  disagrees with disk. Forged, incomplete or unreadable metadata, symlinks and
  irregular files still fail closed. Upstream checks also follow the members of
  a verified directory input to the steps that produced them.

### Changed

- **Durable-lock timeouts say how long they waited and who held the lock
  (`mycelium_locks.py`).** The error keeps its
  `timed out acquiring durable lock: <path>` prefix and adds the wait time and,
  when the lock file holds valid metadata, the last recorded holder's pid and
  age. A holder clears that metadata when it releases the lock, so the next
  timeout does not name a previous owner.

## [0.12.1] - 2026-12-13

### Added

- **Markdown report value, method-spec, and `params.yaml` binding
  (`check_md_report.py`, `claim_provenance_verifier.py`).** Working Markdown
  reports (`REPORT.md`, `<ANALYSIS>.md`) can now bind quoted numbers,
  structured method specs (such as covariate lists, filter formulas, or
  identifier formats), and `params.yaml` / `.json` parameters inline via
  invisible HTML comment spans (`<!-- val:<key> [attrs] -->...<!-- /val -->`,
  `<!-- spec:<key> [wrap=code] -->...<!-- /spec -->`, and
  `<!-- param:[<path>:]<dotted.key> [attrs] -->...<!-- /param -->`).
  `skills/core/scripts/check_md_report.py` scans unfenced Markdown in linear
  time (skipping fenced blocks and CommonMark inline code spans while failing
  closed on unclosed fences and malformed/nested/unclosed markers), checks
  registered values and strict duplicate-key-checked parameter files, optionally
  audits backing `numbers.json` sources (`--check-sources`), and atomically
  updates drifted snapshots in place (`--write`). `claim_ledger.py verify`
  runs the same check automatically on each claim's anchored Markdown section
  under the claim's shared `SnapshotRegistry`, raising provenance
  contradictions on snapshot drift, malformed tags, or stale referenced value
  sources while keeping plain unmarked Markdown reports backward-compatible.

- **A headless approval check for the Antigravity CLI audit.** The `agy`
  lifecycle-audit profile said approvals could not be checked with `agy -p`.
  That holds only in its default `auto` mode: under `--mode accept-edits`,
  `agy` auto-denies an unapproved command and reports it. The profile now has
  an approval A/B that runs one prompt (a new file, an edit, an unapproved
  command) in both modes, with the candidate installed and with a hook-less
  stand-in. Its evidence script requires the same submitted calls, the same
  denials and the same files in both arms, and a real Mycelium `pre` record
  (not a synthetic `start_unknown` one) for every call, including the denied
  one. A separate step checks that the installed hook prints only `allow`
  and exits 0. On `agy` 1.5.30 the
  outcomes matched in every pair, so the PreToolUse hook's `allow` grants
  nothing. The maintainer runbook gives the gotchas. The check covers `agy`'s
  permission engine, not the Antigravity App's approval UI, which still needs
  an App run. No plugin code changed.

### Changed

- **The release gate checks Antigravity approvals headless every release.**
  `tools/release_gate.py` now refuses Antigravity CLI audit evidence that
  lacks the approval A/B's printed `approval A/B PASS` and `hook check PASS`
  lines, or that records a failed run. The A/B (lifecycle-audit
  `references/antigravity-cli.md`, "Approvals") shows that Mycelium's
  PreToolUse hook grants and blocks nothing in `agy`'s permission engine.
  The maintainer-driven Antigravity App audit now runs when the App updates
  or the Antigravity PreToolUse hook changes, not every release; a
  `--waive-antigravity-app-audit` reason must name the App version last
  audited, as `App X.Y.Z`. `docs/release-process.md`, the develop skill,
  the runbook and the review checklist say the same.

- **The Codex docs warn that hooks can stop partway through a long thread,
  and show how to pin a release.** When the Codex marketplace tracks `main`,
  Codex can refresh the installed plugin in place during a long thread. Its
  hooks then change from trusted to modified and stop firing with no error.
  The generated `MYCELIUM.md` now tells the agent how to spot this: an
  analysis run that gets no post-action context and no new log entry. It
  also gives the recovery steps. The README explains how to pin a release
  tag with `codex plugin marketplace add arjunrajlaboratory/mycelium --ref
  mycelium--v<X.Y.Z>`, and the hooks reference has a matching
  troubleshooting row. Existing projects get the new `MYCELIUM.md` text the
  next time migration refreshes it. No hook code changed.

### Fixed

- **A SessionStart context over its budget keeps the handoff rules Stop
  checks.** Past 6000 characters the budgeter cut the handoff-path directive
  (usually the longest) to its first sentence, which lists the five headings
  but dropped the `- None.` rule, the note that `## Current state` describes
  the project, and the warning that a non-matching handoff is replaced by a
  generic fallback at Stop. The hook now supplies a compact form of that
  directive with the path, the headings in order and those rules, in less
  room than the first-sentence cut took (324 characters besides the path,
  against 327 for the cut and 853 for the full directive), and
  `hook_budget.py` uses it in place of the cut; the other directives are still cut to their first sentence.
  Codex and Antigravity run the same hook, so the text is the same on every
  host.

- **One handoff contract in every instruction.** The post-action reminder
  listed `### Locked decisions` and `### Dead ends — do not redo` as part of
  the required headings, while SessionStart, the Stop block and the
  lifecycle-audit prompt asked only for the five `##` headings and Stop
  accepted a handoff without the subsections, so an agent following all of
  them got conflicting instructions (found in the 0.12.0 Claude Code
  lifecycle audit). The subsections are optional, as they were when 0.10.0
  added them: SessionStart, the post-action reminder, the Stop block, the
  core skill, the project `MYCELIUM.md` template and the lifecycle-audit
  prompt and protocol now all carry the same sentence, defined once as
  `HANDOFF_OPTIONAL_SUBSECTIONS_RULE` in `finalize_handoff.py`, and
  `test_handoff_contract.py` fails when any of them, or a new text that
  names a subsection, says otherwise. Codex and Antigravity run the same
  hooks, so the text is the same on every host. Stop's check is unchanged.
  Existing projects need no migration; a `MYCELIUM.md` generated earlier
  keeps its older wording until it is regenerated.

- **The release gate checks its own arguments first and closes three
  loopholes.** Host-audit flags, waivers and a missing `agy` now fail
  before the test suites run, not after them. One evidence file can no
  longer stand for two hosts (the same file under another path or a hard
  link included). A blank waiver reason is refused. `agy` is run by the
  absolute path found on `PATH`.

- **Ordinary commands no longer count as background jobs and taint later
  data observations.** Some common commands looked like background jobs to
  the I/O observer. Examples are Mycelium's own `P=$(cat
  .mycelium/plugin-root); S=...` prefix, a `nl file | sed -n '20,27p'` or
  one-line `for` loop before a heredoc, `python -IB - <<'PY'`, and
  `cmd1 & cmd2; wait`. A `&` inside the Python or Markdown body was then
  read as a shell operator. Each false match left an interval open for 24
  hours, so later calls were marked overlapping and their outputs were not
  credited. These forms are now recognized as running in the foreground.
  Anything outside them is still treated as possible background work. An
  interval that ages out now also clears its open marker. This affects
  Claude Code, Codex and Antigravity. Nothing to do.

- **Codex Bash calls that finish without a PostToolUse are closed at Stop.**
  Codex sometimes yields a Bash call and never sends its PostToolUse. That
  call's observer interval stayed open, so later calls in the session were
  marked overlapping. At Stop, Mycelium now checks Codex's own session
  transcript for proof that this exact call completed or failed. If so, it
  closes the interval and records the call's output provenance as
  unresolved; it does not guess what the call wrote. The same check runs at
  a subagent's Stop, for that subagent's calls only. Concurrent parent and
  subagent Stops cannot record a call twice. Background and detached calls
  stay open. This affects Codex only.

- **Codex Bash runs now record their real exit code.** Codex's Bash
  PostToolUse sends only the command's output. The session log therefore
  showed `Exit: unknown`, and data lineage recorded an unknown outcome, for
  every Codex Bash run. The hook library now reads the exit code from
  Codex's own transcript record for that call. If the record is missing,
  doubtful or contradictory, it falls back to unknown. Text in the
  command's output can no longer pass for an exit code. No extra Python
  process is started. This affects Codex only.

- **Hooks run under the macOS system Python 3.9 again.** macOS GUI apps such
  as Codex Desktop start hooks with a minimal `PATH`, where `python3` is
  Apple's Python 3.9. The lineage extractor used Python 3.10-only features,
  so it crashed on every analysis call and lineage recorded only `exit 70`.
  Every script a hook runs now works on Python 3.9. A test now flags any
  Python 3.10-only call left unguarded in hook code. When the extractor
  does crash, the skip record now names the exception class, the file and
  line, and the function in Mycelium's own code. These come from a fixed
  allowlist, so no paths or private names leak into manifests. This
  affects all hosts. Nothing to do.

- **DVC directory outputs and `run.sh` wrappers now join their declared
  pipeline steps.** A DVC step whose output was a directory got no
  file-level provenance. A pipeline started through a `run.sh` wrapper
  never matched its declared step. Members of a directory output now get
  file-level provenance when the directory's contents match `dvc.lock`.
  This is checked against the DVC cache or the live directory. Stray files
  in the directory are not credited. A simple wrapper that runs one `dvc
  repro`, `dvc exp run` or `snakemake` command now joins its declared step.
  This needs proof that the wrapper's bytes ran unchanged and that any
  forwarded arguments were safe. A wrapper given `--dry`, `--dry-run`,
  unknown or redacted arguments, or a truncated argument list does not
  join. The lineage index is rebuilt once, automatically. This affects all
  hosts.

- **Scripts and DVC targets named through shell variables are resolved.**
  Commands like `D=analysis/x; "$D/run.sh"` or `dvc repro "$D/dvc.yaml"`
  failed as `script-unreadable: unresolved-variable`, or lost their DVC
  join. They now resolve to the real file when the variable is set in the
  same command and the file exists. `dvc --cd "$D"` works too. Unrelated
  assignments and plain `export` lines no longer clear the variable. A DVC
  run now credits a declared step only if it ran that step's own
  `dvc.yaml`, not just any file with the same name. Unusual shell forms are
  left unresolved. This affects all hosts.

- **An analysis run in the same command as a heredoc is now recorded.**
  Many commands write a file or run a helper with a heredoc, then run an
  analysis script, `dvc repro` or `snakemake` in the same call. Every such
  call failed execution proof as `unmodeled-shell-structure` and recorded
  no analysis action. Apostrophes, unbalanced quotes or `cd` text in the
  heredoc body could also break the working-directory scan. Closed
  top-level heredocs are now set aside before the command is checked. The
  analysis part is proven as usual. Here-strings, nested or unclosed
  heredocs, and heredocs fed to `source` or `eval` still fail closed. This
  affects all hosts.

- **Helper calls through two shell variables are no longer logged as
  analysis runs.** Helper calls like `P=...; S="$P/skills/core/scripts";
  python3 "$S/helper.py"` were treated as unknown user scripts. The
  post-action hook then fired during read-only inspection and logged a fake
  `ran 'analysis command'` entry. Lineage also recorded an opaque
  `script-unreadable` skip. These chains now resolve. A script that does
  not exist no longer triggers post-action. `script-unreadable` skips now
  give a short reason code, such as `missing-file` or
  `unresolved-variable`. The "choose a workflow" prompt is shown once per
  session, not after every analysis run. It reappears after compaction, a
  resume, or a change of state. This affects all hosts.

- **Stop counts lineage gaps by command and stamps one consistent time.**
  `LINEAGE GAP:` counted skip records, so one command with two unreadable
  scripts counted twice. It now counts distinct commands, and gives the
  record count only when the two differ. Stop now reads the clock once.
  The log registry, handoff, session frontmatter and footer then all show
  the same end time and duration. A session with no actions now gets real
  start and end times instead of `null`. Manifests also count changed
  paths. Observation entries are written one per line, which makes
  manifests much smaller and loses nothing. A symlinked Stop state file
  now blocks Stop and says why, instead of passing silently. This affects
  all hosts.

- **Leftover pre-run snapshots are cleaned up when lineage extraction
  fails.** The observer keeps a snapshot of the files from before each
  call. These snapshots stayed in `.mycelium/io/pre/` whenever the
  extractor crashed or returned early. The same happened when the
  data-tracker hook took any early exit or was killed by a signal. Every
  exit path now removes the snapshot. The cleanup removes only regular
  files at the exact expected depth and follows no symlinks. The normal
  path starts no extra process. This affects all hosts. Nothing to do.

- **Antigravity App 2.36 commands and batch edits are tracked, and Stop
  waits for running commands.** App 2.36 began sending
  `NotificationTimeoutSeconds` and `BypassSandbox: true` on `run_command`,
  and multi-edit `edit_file(Path, Edits=[...])` calls. Mycelium rejected
  all three shapes, so those commands' outputs were logged as unverified
  and those edits as untracked. They are now accepted. A command is
  credited only if the App's own step record proves its working directory,
  exit status, and either a sandboxed run or an explicit bypass. A daemon
  request is still not tracked. Stop no longer closes the observer
  interval of a command that is still running or whose state it cannot
  read, so later calls cannot claim its writes. The guidance still
  prefers sandboxed runs. This affects the Antigravity App and CLI.

- **Antigravity no longer repeats Mycelium's context on every model call.**
  On App 2.36+ and `agy` 1.5.25+, injected context now stays in the
  conversation history. Mycelium still resent the guidance and turn context
  before every model call, including the roughly 6 KB SessionStart banner,
  knowledge maps, recall notes and lint advisories. The conversation grew
  with each call. Each block is now sent once per user turn and tagged.
  It is sent again only after compaction, a new turn, or a change in its
  content. A lint advisory is resent after the edit that triggered it.
  Hosts that do not keep injected messages still get the context every
  time. Errors, pending commands and open reminders are always sent. This
  affects Antigravity only. Nothing to do.

## [0.12.0] - 2026-12-12

### Added

- **The release gate covers Antigravity.** `tools/release_gate.py` now
  requires a lifecycle audit on the Antigravity CLI (`agy`, run headless)
  and on the Antigravity App (or a recorded App waiver), alongside Claude
  Code and Codex. It also builds the Antigravity Marketplace bundle and
  runs `agy plugin validate --strict` on it before tagging. Its pytest
  steps now run with ordinary bytecode, without the gate's
  `PYTHONPYCACHEPREFIX` or an inherited `PYTHONDONTWRITEBYTECODE`; either
  one made the claim-check runner's stale-`.pyc` tests fail every gate run.

- **Claude Code: ask once about the Claude Science core plugin
  (`setup_claude_science.py`, `claude-science.md`).** The core plugin
  (`claude-science@claudeai-claude-science`) runs analysis in its own cells
  and tells the agent to keep analysis out of the shell, so that work is
  missing from Mycelium's lineage record and Stop check. During setup and
  once per analysis session on Claude Code,
  `setup_claude_science.py status` exits 2 when that plugin is enabled in
  the repository and no choice is recorded. The agent then explains the
  conflict and asks, strongly recommending off. `choose off` turns the
  plugin off for that repository only (`claude plugin disable ... --scope
  local`, which leaves the user's own settings and other projects alone) and
  `choose keep` leaves it on; either is recorded in
  `.living/claude-science.json`. Nothing is asked when the plugin is not
  enabled, on Codex or Antigravity, or when the plugin's state cannot be
  read, and nothing is changed without the user's answer. The Claude Science
  domain plugins (`sci-*`) are not affected. Three places tell the agent to
  run the check. The SessionStart hook adds one line to a Claude Code
  session when a project or user settings file switches the plugin on and
  `keep` is not recorded: when anything in the session is named
  `claude-science`, or the agent cannot tell, it runs the check before any
  analysis (the hook reads those settings files and does not start the
  `claude` CLI). The `core` setup step and the
  `analyze` skill run it always. The rule is also in `MYCELIUM.md`'s "While
  Working" list; migrating an existing repository inserts it after the
  generated workflow rule (after the `run.sh` rule when the workflow rule
  was rewritten) and never rewrites a rule that is already there. Known
  limit: a plugin turned on only with the `--settings` launch flag loads in
  the session but is reported as not enabled, so nothing is asked.

- **Develop skill: design gate, review stopping rule, and supporting tools
  (`skills/develop`, `skills/codex-review`, `tools/`, `mycelium_guards.py`).**
  Maintainer-facing; Mycelium projects are unaffected.
  - The develop skill classifies each change into seven risk families
    (`references/risk-families.md`) and requires written design decisions
    before code: the adversary and supported grammar for imitated tools, the
    result for absent or stale evidence, the canonical home of each rule. The
    regression patterns gain an index by family, so an agent reads the
    relevant patterns instead of all 56.
  - New workflow steps: an adversarial fresh-context review before external
    review, a review-round table with a stopping rule (two rounds in the same
    family and module, or a finding caused by the last fix, sends the change
    back to the design gate), and a definition of "ready" that requires
    observed exit statuses, green CI on the head commit, and a live host run
    for host-boundary changes.
  - `codex-review` sweeps the flagged input's class, not only other sites of
    the same mistake, and stops patching when rounds do not converge.
  - `tools/corpus_flip_check.py` runs each kept reviewer input through the
    base and candidate versions of a classifier and lists every changed
    answer, including hangs, crashes, and inputs the branch deleted. It fails
    closed: a corpus is clean only when both versions answered every input.
    `skills/core/scripts/testdata/corpora/` holds the corpora, seeded with 59
    inputs for the lineage detector's `is_analysis`.
  - `tools/develop_lint.py` flags, in lines a branch adds, paths compared as
    text, new local atomic writers, and rule sentences copied between skill
    documents.
  - `skills/core/scripts/mycelium_guards.py` adds a three-way `Verdict` that
    cannot be used as a bool, `same_file` and `is_within` by device and inode
    (`is_within` answers only for paths that exist as written), and a shared
    `Deadline` for hooks.

- **Declared-step DAG verification, dependency sync, blast radius & workflow
  coverage (`claim_declared_dag.py`, `claim_provenance_verifier.py`,
  `claim_ledger.py`, `claim-ledger.md`).** Extends the claim ledger over
  committed Snakemake/DVC records (`.living/log/declared-steps/`) and
  `.living/workflow.json`, strictly read-only on verification paths and 100%
  backwards-compatible with plain (`workflow.tool == "none"` or absent) repos:
  - **Multi-hop transitive staleness (`verify`):** Walks chained declared steps
    upstream across intermediate artifacts (diamond-safe, cycle-safe, bounded),
    propagating hop >= 2 input, DVC parameter, output, and inter-step handoff
    drift (`declared_upstream_input_drifted`, `declared_upstream_param_drifted`,
    `declared_upstream_output_drifted`, `declared_chain_handoff_mismatch`) while
    degrading unexported clean DVC reruns, upstream `at-export` steps, cycles,
    and ambiguous multi-producers to `unverified`.
  - **Backward dependency audit & sync (`check`, `sync-declared-deps`):** Audits
    missing upstream scripts/workflow files, registered `data_assets`, upstream
    claims (via intermediate tables), and inputs/params as advisory
    `dependency_warnings`, and provides transactional `sync-declared-deps`
    (dry-run default, `--write` opt-in, idempotent, cycle-safe, symlink-safe)
    to auto-populate `depends_on` edges without duplicating ancestor coverage.
  - **Forward blast radius (`blast-radius`, `flag-asset`, `check`):** Computes
    downstream declared steps, outputs, and affected claims (direct,
    declared-DAG, and transitive via `depends_on.claims`) for any `data_asset`,
    file path, or DVC `params.yaml` key (`params.yaml:<key>` / `--param <key>`
    via live `dvc.lock` with safe file-level fallback), and automatically
    propagates flagged `data_assets` with paths through declared workflows into
    dependent claims.
  - **Declared-workflow coverage (`.living/workflow.json`):** When a repo
    declares `"snakemake"` or `"dvc"` in `.living/workflow.json`, flags claim
    tables not produced by any declared step as `table_not_in_declared_workflow`
    (`unverified` in `verify`, blocking `strict`, and advisory warning in
    `check`), while failing safely on symlinked/malformed `workflow.json` or
    corrupt declared-step records.

- **Claim-ledger executable check receipts & mechanical provenance verification
  (`claim_check_runner.py`, `claim_provenance_verifier.py`, `claim_ledger.py`,
  `validate_structure.py`, `claim-ledger.md`).** Adds opt-in, zero-DSL
  snapshot-bound verification on top of Mycelium's existing `depends_on.checks`,
  `lineage_index.py`, `.living/log/declared-steps/`, and `check_report_values.py`
  while keeping existing `mycelium-claims/0.1` ledgers 100% backwards compatible:
  - **Snapshot-bound execution receipts (`claim_ledger.py run-checks`):** Runs
    ordinary project-native `depends_on.checks` (`pytest`, `unittest`, `.py`,
    `.R`) without `shell=True`, with isolated temp pytest cache & JUnit XML
    count capture, `PYTHONDONTWRITEBYTECODE=1`, isolated process-group teardown,
    and transitive artifact + ledger SHA-256/`lstat` identity snapshotting,
    writing `mycelium-check-receipt/0.1` snapshot-bound execution records under
    `check_receipts` bound to `evidence_hash` and `evidence_hash_after`
    (re-validated under the publication lock to reject stale concurrent writes).
    Fails closed on artifact mutation (including modify-and-restore),
    zero-passing/all-skipped tests, timeouts, and partial/malformed receipts
    (because `.living/claims.json` is an editable project file, re-run
    `run-checks` directly when independent re-execution is required).
    Opt-in `verification.check_receipts` (`advisory` default vs `required`,
    ledger or per-claim) blocks clearance and crystallization immediately on any
    current-snapshot failure or artifact mutation, and requires fresh passing
    receipts under `required`.
  - **Read-only mechanical table provenance & report-value binding
    (`claim_ledger.py verify`):** Evaluates every claim's `tables` and linked
    `numbers.json`/`.manifest.json` values (`depends_on.value_files` or
    alias-aware auto-discovered value files, pinned and version-matched during
    `ingest-review` under opt-in enforcement) directly from freshly read,
    symlink-safe, non-blocking lineage sources (bypassing cached index files and
    stamping pre-redaction `call_isolation` plus `pre-run-proven` / `hook-post` /
    `stop-backfill` `script_sha256_origin`), strictly separating `verified`
    (sole isolated single-stage observed write with pre-run-proven matching
    `script_sha256` or tool-verified Snakemake/DVC `matches-run` whose
    `matches-run` inputs and lock-bound `params-match` parameters (verified via
    canonical `params_sha256` fingerprints plus full `dvc.lock` out/dep matching)
    still match live on disk, plus fresh linked values), `unverified` (incomplete/lossy
    observations, compound/truncated/unproven-redacted shell calls, `hook-post`
    or `stop-backfill` or legacy script digests, overlaps, `at-export` /
    `declared-at-export`), and `contradiction` (proven drift: `stale-value`,
    `changed-outside-record`, undeclared isolated observed producer,
    `producer_script_drifted`, direct file-edit overwrite, drifted declared
    workflow output/input/parameter). Opt-in `verification.provenance`
    (`advisory` default, `no-contradictions` blocking only proven contradictions
    while keeping `unverified` visible across `check`, `plan-review`,
    `gate-crystallize`, and `verify`, or `strict` requiring full mechanical
    proof) integrates across the claim ledger and `validate_structure.py`.

- **Portable Antigravity Marketplace plugin packaging and release workflow
  (`tools/antigravity.py`, `antigravity_hooks.py`, `release-antigravity.yml`).**
  - Added `tools/antigravity.py bundle` to build a deterministic, machine-independent
    unified Antigravity plugin `.zip` (supporting Antigravity App, CLI `agy`, and
    IDE in one bundle) plus an Antigravity-formatted `antigravity-marketplace.json`
    (`source: {url, sha256}`) without modifying `.claude-plugin/marketplace.json`
    or `.codex-plugin/plugin.json`.
  - Added strict runtime host resolution (`--host auto` in `antigravity_hooks.py`)
    keyed on exact, non-symlinked native brain directories, preserving per-host
    state/lock/tool isolation and explicit-host strictness.
  - Added portable Python 3.11+ runtime discovery (`mycelium-python.sh`),
    `scripts/shim/python3`, and process-group-watched `PreToolUse` wrapper
    (`mycelium-antigravity-pre-portable.sh`) with zero baked developer paths.
  - Added a 512×512 square emblem (`assets/mycelium-logo.png`), complete
    Antigravity `plugin.json` metadata, and omitted Codex `hooks/hooks.json`
    from the Marketplace bundle so `agy plugin validate --strict` passes with
    0 errors and 0 warnings.
  - Refactored `skills/core/SKILL.md` and `skills/review/SKILL.md` to extract
    verbose mode runbooks and report templates into `skills/core/references/`,
    keeping every skill body well below Antigravity's 24,000-byte load limit
    while preserving full behavior across Claude Code, Codex, and Antigravity
    (guarded by `test_all_skills_fit_under_antigravity_body_limit`).
  - Added `.github/workflows/release-antigravity.yml` to build, verify, and
    attach `mycelium-<version>.zip`, `.sha256`, and `antigravity-marketplace.json`
    when a `mycelium--v*` GitHub Release is published.

- **Claim-ledger kernel hardening (`claim_ledger.py`, `validate_structure.py`,
  `claim-ledger.md`).** Tightens three enforcement and dependency-coverage
  boundaries while preserving 100% hash backwards compatibility with existing
  `mycelium-claims/0.1` ledgers:
  - **Human waiver required for epistemic Major `:hygiene` triage:** `Major`
    findings in epistemic categories (`Empirical claims & results`,
    `Statistics & causal inference`, `Data pipeline & leakage`,
    `Bioinformatics`, `LLM coding antipatterns`) can no longer route to
    `:hygiene` or downgrade via inline `**Blocking:** no` unless explicitly
    selected with `--bind F<n>=...:hygiene` and signed off via
    `--waive-hygiene-by "<Human Name>"`, bound to a nonempty `finding_hash`
    (preserved across unchanged re-ingestion, invalidated on revision, and
    validated on both ingestion and evaluation; mechanical categories
    `Documentation & schema fidelity`, `Code quality`, Minor findings, and
    already-resolved historical hygiene entries remain unaffected).
  - **Header-verified `--full` passes:** `ingest-review --full` now requires
    unfenced report header `**Scope**:` (including continuation lines, proving
    whole-analysis or whole-repository coverage of the ledger's analysis and
    rejecting incremental diff/PR/commit/working-tree or scoped passes) and
    `**Sub-agents run**:` (full applicable specialist coverage, allowing
    documented N/A `bioinformatics` / pure-software `results-and-claims`
    self-skips while rejecting other numeric or named skips) before updating
    `last_full_review_hash`, while still clearing dirty claims cleanly on
    targeted re-reviews.
  - **Executable proof obligations (`depends_on.checks`):** Claims can declare
    test/tripwire files under `depends_on.checks`, hashed into `evidence_hash`
    when non-empty (omitted when empty so existing ledgers keep identical
    hashes) and covered by containment, symlink, mtime-freshness, AST-import,
    and lineage-input checks.
  - **Non-blocking AST & observed-lineage missing-edge warning floor:** `check`,
    `plan-review`, and `gate-crystallize` scan declared Python `scripts`/`checks`
    for undeclared in-repo local `.py` imports (including `importlib.import_module`
    literals and nonempty ancestor/enclosing package `__init__.py` initializers,
    respecting transitive upstream claim coverage, stdlib/`TYPE_CHECKING`
    exclusions, and symlink safety) and cross-check `.living/log/data-lineage/*.json`
    for undeclared table producers (requiring isolated `created`/`modified`
    script-output evidence for observed warnings and labeling unobserved,
    overlapping, background, or multi-script-ambiguous outputs as inferred),
    inferred possible inputs of declared `scripts`/`checks`, and lineage gaps
    (`skipped`, unavailable/missing observations across both `actions` and
    `data_commands`, unresolved calls, or unsafe/malformed manifests) as advisory
    `dependency_warnings` and `lineage_warnings`.

- **Stop names files no declared step lists.** In a repository that chose
  Snakemake or DVC, an accepting Stop adds an advisory `DECLARED STEPS
  NOTE` naming files this session's commands wrote that git does not
  ignore and no declared step's record lists with those bytes: export a
  declared run not yet exported, produce a kept result through a rule or
  stage, or ignore scratch such as logs and benchmarks. It never blocks,
  skips the workflow files, environment lockfiles and Mycelium's own, says
  nothing when it cannot judge (a write seen alongside another command, a
  moved file, a file changed since it was written, an unreadable record, or
  a record git tracks that this checkout lacks), and names
  each file once at the same content.

- **Declared workflow steps reach Mycelium's lineage record.** In a
  repository that runs its analysis through Snakemake or DVC,
  `export_declared_steps.py` translates the tool's own record (Snakemake's
  `.snakemake/metadata/`, or each `dvc.yaml` with its `dvc.lock`) into a
  committed record under `.living/log/declared-steps/`, one per `dvc.yaml`
  or Snakemake rule: each step and its analysis, and each input and output
  with its sha256, size and how far that hash can be
  trusted (`matches-run` when the tool recorded the same content for the
  run, `at-export` when it kept nothing to compare, `changed-since-run`
  when the file changed or, for Snakemake, is newer than its job, and
  states for files with no hash). Paths through a symbolic link or outside
  the repository, including paths in a committed record, are never read. The record holds no command text, and is
  rewritten only when its content changes. An export rewrites only its own
  tool's records, each from its own source, and never removes one: steps
  recorded from another checkout, or for a pipeline a sparse checkout
  cannot see, are kept and checked against the files. Exports take turns
  under a lock, and `export_declared_steps.py resolve` settles a merge
  conflict in a record by keeping both sides' steps. A DVC parameter file
  gets no hash, only whether the values a stage tracked still match. Snakemake runs the exporter from the
  Snakefile's `onsuccess:` handler (skipped for `--touch`); after
  `dvc repro` the agent or `run.sh`
  runs it in the same command, and the post-action reminder gives the
  command when a DVC run did not export. The workflow guide shows both. The lineage index reads the records as a third source: a
  declared input is a read with `source: "declared"`, a declared output is
  joined to the observed write of the same bytes (`declared_steps`), and
  one no observation saw (a cluster job, another clone's run) is a
  `declared` write that, like an inferred one, supersedes nothing.
  `provenance-schema.json` gains `declared_steps`, `declared_step` and
  `declared_file`, and additive values for `hash_origin`, index reads and
  writes, and the `declared-write` reason. No existing field changes
  meaning, and a repository with no workflow tool is unchanged.

- **Tier 3 Adaptive Telemetry, Auto-Lint Stop Summary, and Queue Hygiene
  (`adaptive_health.py`, `auto_lint.py`, `antigravity_hooks.py`, `generate_index.py`,
  `hardening_queue.py`).** Added `adaptive_health.py` (`report [--json]`, `summary-line`)
  computing cross-session recall resolution rates (including unresolved reactive
  injections and schema-v3 mirror fallback), deduplicated `auto_lint` fix/waive/ignore
  rates with low-yield rule alerts, and hardening conversion metrics. Added `is_any_linter_enabled`
  in `auto_lint.py` and `build_summary_line` in `adaptive_health.py`, and wired `mycelium-health.sh`
  to surface anomaly-only `MYCELIUM TELEMETRY ALERT` lines at `SessionStart` via
  `adaptive_health.py summary-line --only-if-linter-enabled` (zero Python overhead unless
  `.living/linters.json` is configured and >=2 auto-lint logs exist; opt-out via
  `MYCELIUM_ADAPTIVE_HEALTH=0` or `MYCELIUM_AUTO_LINT=0`). Added Stop-time
  `auto_lint.py stop-summary` reporting (scoped to session-touched findings, deduplicated
  across multi-turn Stops, and re-verified against `git checkout` / live lint state before
  recording `unresolved_at_stop`), plus `MYCELIUM_AUTO_LINT` Stop summaries in
  `mycelium-stop-check.sh` and `antigravity_hooks.py` (an Antigravity Stop that
  ends the work cycle as incomplete also reports it, and runs recall's Stop
  attribution), fixed bold-colon / inline-comment tag parsing in `generate_index.py`
  and `hardening_queue.py`, and included active `mitigation_type: structural` entries
  in `shipped_count`.

- **Tier 2 Automated Hardening Queue (`hardening_queue.py`, `detect_recurrence.py`
  speedup, Stop/Start integration, `/mycelium:harden`).** Replaced repeated
  per-entry file opens and $O(N^2)$ similarity loops in `detect_recurrence.py`
  with single-pass slicing, precomputed TF-IDF norms, and exact inverted-index /
  Cauchy-Schwarz filtering (dropping cold scans on ~1,300 learnings from ~11s to
  <400ms with exact cluster parity). `Stop` (`active_recall.py`,
  `mycelium-stop-check.sh`) incrementally builds
  `.mycelium/hardening-queue.json` from `recall_violated`, `recurring_cluster`,
  and concrete `unshipped_candidate` learnings (supporting both plain and
  bulleted metadata), `SessionStart` (`mycelium-health.sh --refresh`) refreshes
  stale queues if `.living/learnings.md` changed externally and surfaces the top
  pending items under budget, and `/mycelium:harden` supports persistent
  `dismiss` / `undismiss` and automatic retirement once shipped.

- **Tier 2 Diff-Scoped Auto-`scilintr` (`auto_lint.py`, `mycelium-auto-lint.sh`,
  Claude Code, Codex, and Antigravity wiring).** Runs `scilintr` on
  edited `.py`/`.R`/`.r` analysis files when a repository has opted in via
  `.living/linters.json` (`setup_linters.py enable`) and `scilintr` is
  installed (`MYCELIUM_AUTO_LINT=0` or `setup_linters.py disable` to disable),
  fast-exiting in pure bash on tests/docs/internal directories and scoping
  tracked-file findings strictly to lines touched in the current `git diff`
  (±2 lines). Emits concise non-blocking advisories, respects `# ANALYSIS_OK[...]`
  waivers, sweeps pending Antigravity App/CLI writes at `PreInvocation` when
  `PostToolUse` fired while `RUNNING`, and records fixes vs. waivers in
  per-session `auto-lint-events.jsonl`.

- **Progressive-accession active recall & opt-in grounded federation**
  (`memory_index.py`, `active_recall.py`, `recall_lessons.py --expand`,
  `recall_attribution.py`, `federated_recall.py`). Repo-local Stage-1
  FTS5/BM25 rule & crash-recovery recall runs on Claude Code, Codex, and
  Antigravity. It is **off by default** until a controlled trial shows it
  helps: `active_recall.py install-hooks` turns it on for a repository
  (recorded in `.living/active-recall.json`), `MYCELIUM_ACTIVE_RECALL=1` for
  one environment, and `MYCELIUM_ACTIVE_RECALL=0` turns it off everywhere,
  while
  parent meta-project (`MYCELIUM_FEDERATED_RECALL=1`) and global knowledge
  (`MYCELIUM_GLOBAL_RECALL=1`) remain strict opt-in with anonymized global
  telemetry, exact-command crash recovery tracking, and automatic quarantine
  for repeatedly failing entries.
  - Crash credit (`verified_crash_resolved`) requires the exact same command
    (hashed with its working directory; heredoc bodies keep their whitespace,
    so a re-indented heredoc is a different command) to pass again after an
    observed change: an in-repo file whose content or mode differs from its
    snapshot taken before an Edit/Write or a file-writing shell step (including
    `cat <<'EOF' > file`), or a package/git step whose stdout or stderr reports
    a non-zero change. `git checkout`/`restore`/`rm`/`mv` and `git apply`/`patch`
    count only by the content of the files they name, so no-op steps (restoring
    a clean file, `git apply --check`, `Already on 'main'`, zero counts) are not
    changes. The re-run's own writes, reverted, failed, hidden or no-op writes,
    and background or interrupted runs do not count. Pass or fail is decided by
    one explicit exit status from the host's response (nested
    `metadata.exit_code`, JSON text, Codex code-mode parts, `Exit code: N`
    headers, or Claude's separate failure event); error words in a passing
    run's output do not turn it into a failure. Codex's Bash `PostToolUse`
    sends only the output text (a silent exit 3 and a silent exit 0 are both
    empty), so for Codex the status is read from its own session transcript:
    the `item_completed` record whose id is the hook's `tool_use_id`, which is
    already written when the hook runs (codex-cli 0.171.0). Only a regular,
    unlinked `.jsonl` under `$CODEX_HOME/sessions` (default `~/.codex/sessions`)
    is read, and only its last 2 MB. A response whose status still cannot be
    read is never credited: with error words (or a Codex "Process running"
    notice) it stays open; without them it is logged as a pass with no credit
    (`recovered_unverifiable`), since holding it open blamed every lesson whose
    fix then passed (observed on Codex). Credit also needs
    a shape whose success is visible: one command, `CMD; echo "exit=$?"`, or a
    test runner piped only into `tail`/`head` showing at least one passed test.
    A plain retry closes as `recovered_without_change`; other passing shapes
    (a pure `&&` chain, for example) close as `recovered_unverifiable`: logged
    as a pass, no credit. In real transcripts many failing commands are
    heredocs, pipes or chains, so credit is deliberately rare. On Antigravity,
    where edits are reported only after they finish, the adapter forwards each
    edit it has verified succeeded (the native step store on the App and agy, a
    finished edit call on the IDE) as a change, in step order with the failures
    and re-runs: a failure, then an edit, then the identical command passing
    earns credit; an edit before the failure, a failed edit, or an edit that
    the native step store does not show finished before the re-run started
    (its `completed_at` before the re-run's start time) does not. An edit whose
    callback arrived while its step was still running (usual on the App and
    agy) is recovered from the store before a re-run is forwarded. Every
    failure reaches recall in step order, so a command that fails again
    forgets the edits before it; only the latest failure of an invocation is
    shown to the agent. Nothing is ever forwarded behind a step recall has
    already seen. As on
    Claude and Codex, any project file the agent edits counts as a change, a
    results file included; only output a program writes through a shell
    redirect or pipe is excluded. A passing re-run's own output (its last
    6000 characters) goes with it, so a test runner's passing summary can earn
    credit. Its adapter reads a command step's exit status from
    the host's own `Command exited with code N.` line at the head of the
    transcript record (never from the program's output), and the command and
    working directory from its own record of that step (the native step store
    on the App and agy, the `run_command` call on the IDE), kept only while
    recall is on for the repository. An exit-0 re-run
    of a failed command, in the same directory, is logged as a pass, and a
    failure after that pass is neutral for blame. Errors from steps that ran
    no command (a read of a missing file, say) are not sent to recall.
  - Quarantine counts only the same command failing again after the lesson was
    shown (or right after a warning before exactly that command), and only
    when the lesson matched that failure's error text or signature: a lesson
    shown because it names the file or command is context, not blame. It uses net
    evidence (failures minus credits), pauses only unprompted pushes, and is
    released with `recall_attribution.py release` (the advisory's
    `tier:store/ID` form works). Only failures since that command's last
    verified fix count, so a lucky retry with no change does not reset them. A
    pass in a later turn cancels repeat-failure blame recorded at an earlier
    Stop (records too old for credit are kept for 24 hours for this). `release`
    lifts the pause only: released failures stop counting toward the pause but
    stay in the lifetime count, still block "verified helpful", local promotion
    and global `auto-verified`, and keep the `needs_structural_hardening`
    label; ledgers released by pre-release builds of this feature are read the
    same way. A child
    project's pause of a parent or global lesson suppresses its unprompted push
    in that project. Global quarantine and `auto-verified` both need evidence
    from two distinct projects. Checkouts sharing a path, git directory or
    first-parent root commit count as one, so merging an unrelated history
    does not split a project; two projects that merged the same third-party
    history, and a shallow clone, count separately.
    Known limits: a change is any project edit, not necessarily the one the
    lesson suggested; a script that writes files itself is not seen as a
    change; a fix made after `cd` inside the same command (`cd sub && sed -i
    ...`) is not seen; real fixes applied with `git reset --hard <ref>`,
    `git stash pop`/`apply`, `git restore .`/`checkout .`, `checkout -b` or a
    detached checkout earn no credit; an exit-0 re-run that still prints the
    recorded failure is logged as a pass without credit; a "just retry" lesson
    never earns credit and is blamed when the session ends on a failure that
    followed a successful retry.
  - `promote --apply` writes `Status: unreviewed` and, like `triage-global
    --apply`, refuses without `MYCELIUM_GLOBAL_RECALL=1` or `--confirm`; both
    take the same lock for a domain file. Promote finds the credited learning
    by canonical key only and skips it when the key is gone, and a promoted
    entry's `Last validated` is the date of its verified credit (or the
    promotion date). Triage rewrites only the evidenced entries and only the
    Status line the parser reads, keeping every other byte (U+2028, form feeds,
    non-UTF-8 neighbours). User-set statuses such as rejected, contradicted,
    invalidated, on hold, held or superseded are never read as unreviewed,
    shown as hints or promoted again; `held-out`/`hold-out` statuses are not
    holds. `auto-verified` counts only when the schema-3 global ledger shows
    exact re-run credits from two distinct projects; entries stamped by a
    pre-release similarity rule are shown only as unreviewed hints, and `triage-global
    --apply` relabels them `unreviewed` and lists them. When the global ledger
    exists but cannot be read, or an entry's record is malformed, triage and
    audit report it as unmeasured (`ledger_state`, `auto_verified_unmeasured`)
    and `--apply` leaves those entries unchanged.
    Cross-project recurrence ignores the umbrella `.living/`, learnings that
    name a sibling project as their origin (including a `Source project` field
    or a path naming the sibling), and near-verbatim copies.
  - The recall ledger is schema 3. No released version has shipped a recall ledger;
    ledgers and credit records written by pre-release builds of this feature
    are ignored (a local pre-v3 ledger is archived once to
    `recall-ledger.pre-v3.json`), because they were scored by a looser rule.
    Every write also keeps a schema-3 mirror (`.mycelium/recall-ledger.v3.json`,
    `~/.mycelium/global-recall-ledger.v3.json`); when a pre-release build rewrites a
    ledger, the next write here keeps the rewritten file as
    `<ledger>.downgraded-<hash>.json`, restores the mirror and notes it in
    `.mycelium/last-recall-error.log`. Known limit: until that next write,
    readers see an empty ledger, and the mirror exists only after this build's
    first write; install one build on every host that shares a project or
    `~/.mycelium`. Re-running `evaluate --all-sessions` stays idempotent past
    1000 sessions.

- **Compaction-aware session continuity & recall reset** (`mycelium-health.sh`,
  `active_recall.py compact-reset`, `antigravity_hooks.py`). On `SessionStart`
  with `source="compact"` (covered by a unit test that drives the hook with a
  Claude Code payload; Codex goes through the same path; not yet checked in a
  live compaction) and after Antigravity `CHECKPOINT`
  compaction steps, Mycelium resets session recall dedupe and char budgets so
  previously injected rules can re-fire when lost to compaction (while keeping
  attribution telemetry and unresolved crash recovery intact), reminds the
  compacted context of any active append-only session log, and re-injects only
  the bounded `KNOWLEDGE MAP` cluster summary from `.living/INDEX.md`.

- **Antigravity CLI (`agy`) host profile.** `tools/antigravity.py install
  --profile cli` installs a workspace-local package
  (`<workspace>/.agents/plugins/<name>`, owner `mycelium-antigravity-cli`)
  whose hooks run as host `antigravity-cli`. The CLI sends the App's hook
  payloads and tool names and keeps the App's step-store format under its own
  data root (`~/.gemini/antigravity-cli`; verified on `agy` 1.5.16, live audit on 1.5.20), so the
  profile reuses the App's evidence rules but accepts only CLI conversations
  and reads only the CLI's own conversation store. Lifecycle state lives under
  `.mycelium/antigravity-cli/`. `doctor --profile cli` checks the CLI's edit
  records. `agy` 1.5.20's `write_file` `Append` argument is tracked as an
  overwrite of its path, without taking the file's bytes from the appended
  text. Because `agy -p` runs headless, the new
  `lifecycle-audit` CLI profile can be run by an agent without a person at
  the App's window. App and IDE packages still refuse CLI conversations, and
  existing IDE and App installations are unchanged; no migration is needed.

### Changed

- **Structured value-locator evaluation in `check_report_values.py`
  (`check_report_values.py`, `register_value.py`, `claim_provenance_verifier.py`,
  `check_html_report.py`, `sync_html_report.py`, `check_linter_versions.py`,
  `render_report_values_tex.py`, `provenance-schema.json`,
  `report-values-guide.md`, `skills/analyze/SKILL.md`).**
  - Evaluates structured dict locators against the verified bytes of `.csv`,
    `.tsv`, `.tab`, and `.json` sources using descriptor-pinned (`dir_fd` +
    `O_DIRECTORY | O_NOFOLLOW` + `O_NOFOLLOW | O_NONBLOCK`) single-pass reading
    backed by a shared physical-inode `SnapshotRegistry` spanning both
    multi-group `check_numbers()` runs (blocking hard-link and case-alias races)
    and full claim provenance verdicts (table lineage plus explicit and
    auto-discovered value bindings), with independent unresolved-root rewalks
    (including public `register_value()` calls through symlinked roots) and
    bounded O(1) active-file memory (10 MiB / 200k-row / 2M-cell parse caps,
    single-pass 200-char UTF-8 diagnostic truncation) while preserving exact
    finding order.
  - Supports `row` (0-based integer index or unique string key with optional
    `index_col`), composite multi-key `where` (O(1) duplicate-aware header
    index), physical A1 `cell`, and region-only (`column`/`row`/`where`) lookups
    via a strict linear-time RFC-4180 CSV/TSV parser enforcing uniform logical
    row widths and rejecting unescaped mid-field quotes, sharing an unambiguous
    linear-time ASCII numeric grammar with `sync_html_report.py`, plus `key`
    (O(n) literal or dot/index path), RFC-6901 `pointer`, and record-list
    lookups on JSON files (`parse_float=Decimal` with `InvalidOperation`
    handling and order-independent duplicate-key checks).
  - Emits `locator-missing`, `locator-ambiguous`, and `locator-value-mismatch`
    error findings (blocking HTML report sync/checking and mapping to
    `contradiction` in `claim_provenance_verifier.py`), validates every
    registered entry `value` as a finite UTF-8 scalar independent of locator or
    role, enforces format-aware locator parity across `register_value.py`,
    `check_report_values.py`, and `provenance-schema.json`, and rejects
    duplicate keys, `NaN`/`Infinity`, overflowing floats (`1e999`), and
    excessive nesting across all seven manifest/fragment readers and rewriters
    (`check_report_values.py`, `check_html_report.py`, `sync_html_report.py`,
    `claim_provenance_verifier.py`, `check_linter_versions.py`,
    `render_report_values_tex.py`, and `register_value.py`, preserving original
    bytes on rejection and retaining blocking contradictions when an
    auto-discovered fragment fails strict parsing; legacy `numbers.json`
    fragments containing `NaN`/`Infinity` must be removed or moved aside and
    regenerated cleanly).
  - Adds optional source `"role"` (`"value"` vs `"dependency"`, defaulting to
    `"value"` on single `source` and `"dependency"` in multi-source `sources`;
    ignored cleanly by `record_ids`) and `--report-unchecked-locators` for
    optional `info`-level reporting of legacy string locators, standalone
    `query` locators, unsupported formats (preserving legacy numeric
    `sheet`/`row`/`column`/`key` selectors for `.xlsx`, `.parquet`, `.h5ad`),
    or oversized files. Structured dict validation now rejects booleans,
    negative numeric selectors, contradictory key combinations, and `index_col`
    paired with an integer `row`.

- **Modularized `claim_ledger.py` into focused acyclic library modules
  (`claim_model.py`, `claim_prose_anchors.py`, `claim_dag_eval.py`,
  `claim_review_ingest.py`, `claim_ledger.py`).**
  - Split the ~7.4k-line monolith into strict DAG-ordered libraries covering
    the data model/containment/locked I/O (`claim_model.py`), fence-aware
    Markdown conclusion anchors & GFM table scanning (`claim_prose_anchors.py`),
    DAG evaluation/hashing/missing-edge floor/gates/planner/checks
    (`claim_dag_eval.py`), and review report validation/sidecar/legacy
    ingestion (`claim_review_ingest.py`), keeping `claim_ledger.py` as the CLI
    entrypoint and backward-compatible re-export facade with zero breaking API
    changes.

- **Structured review-report JSON sidecar (`review_report_meta.py`,
  `validate_review_report.py`, `claim_ledger.py`, `skills/review/SKILL.md`,
  `report-template.md`, `synthesis.md`, `claim-ledger.md`).**
  - Added exact-grammar `<report>.meta.json` sidecar support
    (`schema_version: "mycelium-review-meta/0.1"`) shared by
    `validate_review_report.py` and `claim_ledger.py ingest-review` so review
    trust decisions (`snapshot`, `scope`, `dispatch`, and per-finding
    `claims`/`blocking`/`boundary`) are read from strict validated JSON rather
    than reverse-engineered from Markdown prose.
  - Sidecars are cryptographically bound to the companion Markdown report via
    `report_sha256`, reject duplicate JSON keys, `NaN`/`Infinity`, unknown keys,
    bool-as-int coercions, symlinks, out-of-repo paths, and any `F1..Fk`
    ID/category/severity mismatch against the Markdown report, and fail closed
    without falling back to Markdown whenever a sidecar path exists.
  - Added `--seal-sidecar` (validates both Markdown and sidecar, then atomically
    stamps `report_sha256`) and `--require-sidecar` to `validate_review_report.py`,
    and `--require-sidecar` plus `sidecar_used` summary reporting and combined
    `(report_sha256, sidecar_sha256)` `review_hash` pinning to
    `claim_ledger.py ingest-review`. Legacy reports without a sidecar continue
    unchanged.

- **Review-report claim-tag parsing & ingestion diagnostics (`claim_ledger.py`,
  `validate_review_report.py`, `report-template.md`, `synthesis.md`,
  `claim-ledger.md`).**
  - Replaced regex scanning of `**Claims**:`, `**Blocking**:` / `**Type**:`,
    and report header fields (`**Claim ledger snapshot**:`, `**Scope**:`,
    `**Sub-agents run**:`) with a CommonMark block- and inline-code-span-aware
    metadata parser that accepts colons placed either inside or outside bold
    (`**Claims:**` and `**Claims**:`), balanced backticks (including padded
    code spans such as ``**Claims**: ` C1 `, ` C2 ` `` and ``**Claim ledger
    snapshot**: ` sha256:... ` ``), `non-blocking` alongside `nonblocking`,
    `-`/`*`/`+` bullets, immediate Markdown soft wraps, comma-wrapped claim
    lists (including trailing commas inside backticks), trailing sentence
    punctuation (preferring exact registered claim IDs first), report header
    table rows, and pipe/semicolon metadata strips — while ignoring fenced and
    indented code blocks, single- and multiline inline code spans, blockquotes,
    HTML comments, and prose mentions, and failing closed on unbalanced
    backticks, incomplete blocking phrases, conflicting duplicate tags, or
    dangling commas.
  - `claim_ledger.py ingest-review` now prints an actionable binding hint
    (`--bind F<n>=<CLAIM_ID>:epistemic` or `**Claims**: <CLAIM_ID>`) for each
    unmapped Major finding, and both `validate_review_report.py` and
    `claim_ledger.py` report top-to-bottom ordering with the observed finding ID
    sequence when IDs are out of order.
  - Documented optional `**Claims**:` / `**Blocking**:` finding-body tags and
    top-to-bottom finding numbering in `report-template.md`, `synthesis.md`, and
    `claim-ledger.md`.

- **Independent sub-agents for substantive scoped reviews & Antigravity
  `invoke_subagent` wiring (`skills/review/SKILL.md`, `synthesis.md`,
  `tools/antigravity.py`, `claim_ledger.py`, `claim-ledger.md`).**
  - Substantive scoped reviews (`--focus` covering any unreviewed claim or
    code/table changes) now default to dispatching independent specialist
    sub-agents instead of running in-line in the authoring session, reserving the
    in-line shortcut for small targeted verification re-reviews, explicit
    `--inline`, or hosts without sub-agent tools.
  - Replaced Claude-specific `Agent` wording in `skills/review/SKILL.md` with
    host-neutral native sub-agent dispatch and updated `APP_GUIDANCE`,
    `CLI_GUIDANCE`, and `MARKETPLACE_GUIDANCE` in `tools/antigravity.py` to map
    review specialists to `invoke_subagent` (`TypeName: "self"` read-only for
    `results-and-claims`, `TypeName: "research"` for read-only checklists,
    `Model: "inherit"` / `"flash"` when advertised with fallback to omitting
    `Model`, and the `browser` non-substitution guard).
  - `claim_ledger.py ingest-review --full` now requires a positive sub-agent
    dispatch count (`<N> specialists in <K> sub-agents` with `K >= 1`) and
    rejects voluntary `in-line` or zero-subagent reports unless `**Sub-agents
    run**:` includes a canonical affirmative fallback clause (such as
    `sub-agents are unavailable on this host` or `agent thread limit reached`),
    while allowing negated inline phrases such as `(none in-line)`.
    `ingest-review` pins `dispatched_subagents`, `covered_claims`,
    `non_prose_hashes` (including embedded Markdown results tables in anchored
    report sections), and finding `review_hash` digests, and `plan-review`
    reports `unreviewed_dirty_claims` and `recommended_dispatch` (`subagents`
    vs. `verification_re_review`), requiring positive proof of a prior verified
    independent sub-agent review covering each dirty claim at its current
    non-prose evidence hash before recommending a verification shortcut.

- **The post-action directive states facts and a completion criterion
  instead of a ten-step procedure.** After the first analysis run of a work
  cycle, the agent used to get "MYCELIUM POST-ACTION PROTOCOL — MANDATORY
  … Do Tier 1 NOW" and ten numbered steps. It now gets where each kind of
  entry goes, the writer and registry commands, the handoff path and
  headings, the session's real start time (`git log --since=@<epoch>`,
  read from the session log's `started:` field, instead of a
  `<session-start>` placeholder), the subagent rule, and one criterion: before the turn ends,
  `.living/` reflects what the work taught and the handoff covers the
  session, because the next session starts from them and Stop checks them.
  When to write is left to the agent. The core skill's "Post-Action Hook
  Protocol" section (in `SKILL.md`) is now the one full description; it gained the findings
  step, and the project template no longer describes Tier 1 and Tier 2.

- **The post-action hook writes the session log line itself.** Each proven
  analysis run appends a `### HH:MM — ran <script>` heading and an
  `- Exit: N` line to the session log. The log is committed, so the label
  is only the repo-relative path of each script the detector verified,
  never an argument, and ASCII (it can never change the detector's
  verdict, whatever the locale). The status is read the way the data
  tracker reads it: `pending (background job)` for a background launch,
  `unknown` when the host reports none (Codex), never a number from the
  command's own output. Hook registrations are unchanged: Claude's failed
  runs stay with the data tracker's lineage record and are not in the
  session log, so a failed run never creates work for Stop. The per-command "SESSION LOG
  UPDATE" request is gone; the agent is asked once per cycle for a
  one-line note of what the runs showed. These lines sit under
  `.living/log/`, which Stop's `.living/` check excludes, so they never
  satisfy Stop on the agent's behalf.

- **SessionStart does the knowledge store's deterministic maintenance
  itself.** It no longer tells the agent to "dispatch a background capable
  subagent (max_turns: 15)" for the daily audit or the cross-project
  transfer, or to do either "silently". No start waits on it, and the
  hook never touches the global store: SessionStart emits its context and
  then launches `knowledge_audit.py` in its own session (out of reach of a
  host that kills the hook's process group), bounded by a hard alarm. The
  worker does every store check and the due check. It leaves its notice (a
  missing store, what the audit found, or why it failed) in the
  repository's private state, and the next start shows it. A missing store
  gets a one-sentence notice naming the `knowledge-init` command; nothing
  is created. A store under a symlink,
  which the global writer and recall refuse (one shared rule), is left
  alone. A due audit runs `knowledge_audit.py` under the store's write
  lock: learnings from the last 14 days whose title is not in the store
  (matched as the writer de-duplicates titles), global entries last
  validated over 90 days ago, the store's `INDEX.md` domain counts (only
  when that file exists; an older hand-made counts table is replaced, not
  duplicated), an entry in the store's `.audit-log.md` (in the format the
  subagent used: candidates found, stale count, what happened to
  `INDEX.md`; appended, never rewritten, so a hand edit or bytes that are
  not UTF-8 stay as they were, and best effort: a log that cannot be
  appended to never keeps the stamp or the notice from landing), then the
  stamp, written after the notice is saved. A lock
  held elsewhere, the deadline, an unreadable domain file or any other
  failure leaves the audit due.

- **Global-knowledge promotion stays automatic, with a narrower
  instruction.** When the audit finds candidates, the next start's
  context is a `KNOWLEDGE PROMOTION` instruction, not an optional offer:
  start a background subagent if the host has one (otherwise do it after
  the current task's work, without interrupting it) that promotes each
  listed candidate that applies beyond its project with
  `record_living_entry.py global --candidates-file <file> --candidate <id>
  ... --promoted-by 'backfill by mycelium'` and skips the rest, with no
  user input. The audit writes the listed candidates (up to 10; the rest
  come back the next day) to a JSON file next to the notice in the
  repository's private state (0600): each one's id (from the title, source
  root and store, resolved, so an id from another store's or project's
  notice selects nothing, while the same learning keeps it day to day and
  through any `..` spelling of the same store), exact title, source
  root and the store it audited. A candidates file inside the store or on
  the notice is neither written nor removed; that audit leaves promotion out
  and still completes. The notice shows them as plain
  `(id) title` for the agent to judge, and the writer's new `--candidate`
  reads the title, source root and store from that file (refusing an id
  that is not in it, a symlinked file or directory, or one another user
  owns). So no title or path passes through a shell or through text the
  budget can cut: a title with backticks, `$(...)`, quotes, a leading
  `--` or a final full stop is written exactly, and a cut list only
  shortens what is shown. The agent supplies only its own text
  (`--domain`, `--what`, `--evidence`, `--when-useful`). The first
  sentence is the whole instruction with the first candidate, because
  the SessionStart budgeter may cut it to that sentence. SessionStart cuts a notice it reads on a
  character boundary, so a long non-ASCII notice never splits a character
  (which reached the JSON encoder as a lone surrogate). The stale-entry count is mentioned only when it rose since the
  last recorded audit. The cross-project transfer stays an optional offer
  (`/mycelium:transfer` / `$mycelium:transfer`) whose one sentence is the
  whole offer. Nothing is marked as offered: a notice is removed once a
  start's emitted context carried its opening (shown, even if a tight
  budget clipped it), and a due transfer is recorded as offered for a week
  only when the context carried all of it; a candidate not promoted comes
  back with the next day's audit.

- **Grouped multi-file undeclared input warnings & DVC macOS/sandbox guidance
  (`claim_declared_dag.py`, `claim_ledger.py`, `setup_workflow.py`,
  `workflow-guide.md`).**
  - Both `audit_declared_dependencies` (`declared_undeclared_input`) and
    `_scan_observed_lineage` (`lineage_undeclared_input`) now collapse 3+
    undeclared sibling input files under the same non-root directory into one
    bounded directory-level warning (`grouped: true`, `directory`, `count`,
    `sample_paths`) per step/script, preventing large multi-file cohorts from
    flooding `claim_ledger.py check` and `validate_structure.py` while keeping
    registered `data_assets`, parameter files, root files, and 1–2 file inputs
    individually listed.
  - `setup_workflow.py choose dvc` now prints the sandbox-safe
    `DVC_SITE_CACHE_DIR` / `dvc config --local core.site_cache_dir` command when
    `core.site_cache_dir` is not yet configured (parsing `.dvc/config.local` and
    `.dvc/config` safely without following symlinks), and `workflow-guide.md`
    documents both Codex and Antigravity sandboxes including macOS DVC ignoring
    `XDG_CACHE_HOME`.

- **Promoted `llm-failure-modes` to the primary tier (paired with
  `data-pipeline-leakage`) and narrowed the lighter pass to
  `doc-schema-fidelity` + `code-quality`.** `/mycelium:review` keeps all seven
  specialist checklists in five sub-agents by default, moving
  `llm-failure-modes` out of the 3-checklist lighter-tier bundle (where easier
  doc/style diffs crowded out semantic control-flow checks) into a combined
  primary-tier pass with `data-pipeline-leakage` (~20-call orientation budget,
  explicit non-crowding and single-category ownership rules, and clean
  splitting under `--all-frontier` or software-only scopes). Added explicit
  checks to `llm-failure-modes.md` (and `synthesis.md`'s Major ladder) for
  unwired QC/confounder variables, vacuous assertions/guards/positive
  controls, and hardcoded/stubbed parsers masquerading as metadata loaders.

- **Split `results-and-claims` reviews now partition shared cross-cutting
  documents and table-scan ownership between Half A and Half B.** When
  `/mycelium:review` dispatches two `results-and-claims` sub-agents for large
  or multi-analysis scopes, Step 1 indexes shared-document headline claims,
  cohort definitions, and caveats (`path:line`) alongside the explicit
  partition, assigning each shared document (`.living/findings/`,
  `ANALYSIS_MANIFEST.md`, `DATA_MANIFEST.md`, combined overview HTML/PDF
  reports, slide decks, `NEXT_STEPS.md`) and each output table's full
  whole-table scan to one half (when splitting a single large overview
  document, every section — including mixed or table-free prose — is assigned
  to exactly one half). Both halves keep the full conclusion and
  shared-document claim index in view to catch cross-half contradictions
  (including between shared documents), may run targeted checks on a
  cross-half table for any distinct claim or qualifier in an assigned
  conclusion or shared document, and return their compact claim ledgers and
  table-owner check coverage so synthesis can cross-check merged ledgers for
  secondary contradictions, propagate table-owner failures or skips to
  dependent claims in the other half, and avoid listing delegated checks as
  unavailable evidence.

- **`/mycelium:review` context pack now includes the trusted local runtime and
  bounded one-line table/JSON schemas.** Step 1 now treats repository
  environment declarations and lockfiles (`ENVIRONMENTS_INSTALLATIONS.md`,
  `pyproject.toml`, `requirements*`, `requirements.lock`, `uv.lock`,
  `renv.lock`, `environment.yml`, read at the reviewed revision SHA on
  revision-based scopes) as hints, records only an independently trusted
  local interpreter (using a runtime outside the checkout on untrusted
  checkouts when an in-repo `.venv`'s startup/library paths cannot be
  verified), isolates inspection and specialist checks outside the repository
  (`python3 -IB` / `Rscript --vanilla`, keeping bytecode writes, checkout
  editable installs, and inherited `R_LIBS` off the checkout), records
  dependency match, mismatch, or unknown compatibility against the reviewed
  revision (routing mismatched/unknown version-sensitive checks to
  **Checks not run / unavailable evidence** across all specialists), and
  includes a bounded one-line schema preview (~400-char cap per file,
  embedded line breaks escaped, labels serialized as quoted untrusted data)
  for each cited output table and JSON registry (skipping `#`-comment
  preambles and capping record-parsed headers at ~20 columns when a header
  row is established, marking headerless/ambiguous tables by column count
  only, plus capped top-level keys or array element counts and bounded
  sample-entry shape for `numbers.json`, extracted from the reviewed revision
  SHA). Sub-agent effort-budget (`README.md`) and `results-and-claims`
  guidance direct every specialist to use that recorded isolated invocation
  and schema preview instead of burning calls on `ModuleNotFoundError` or
  guessed column names.

### Fixed

- **Codex users and agents now get the auto-lint Stop summary.** Codex keeps
  an accepted Stop's `systemMessage` out of the model's context, and
  `codex exec` shows it nowhere (not in `--json`, the terminal or the
  rollout), so the `MYCELIUM AUTO-LINT SUMMARY` line that Claude Code shows
  when a turn ends was lost there. On Codex, Stop now also queues the summary
  in `.mycelium/stop-notices/<session>.txt`, and the next turn carries it: the
  session's next prompt (UserPromptSubmit, even with active recall off) or the
  project's next session start adds it first in that hook's context and asks
  the agent to tell the user. It is removed once that context is written, a
  later Stop of the session replaces it or, when the findings are gone,
  removes it, and a notice older than a week is pruned. Stop's own message is
  unchanged, and Claude Code and Antigravity are unaffected. No new hook is
  registered, so no new Codex trust approval is needed.

- **Antigravity users now see the auto-lint Stop summary.** An accepted
  Antigravity Stop answers `{}`, so the `MYCELIUM AUTO-LINT SUMMARY` line
  that Claude Code shows when a turn ends reached only the host's log. The
  adapter now keeps it in the conversation's native state
  (`stop_notices`, one per root) and injects it at the next turn's
  PreInvocation, asking the agent to tell the user. It is re-sent until the
  host's transcript records the injection, as post-action reminders are,
  and that turn's Stop drops it either way, so it is never carried into a
  further turn. Queuing it waits at most one second for the
  conversation lock, inside the shared Stop budget; a notice that cannot be
  queued is dropped, and Stop's answer never changes. In a workspace with
  several roots, each summary and each edit-time advisory header
  (`MYCELIUM AUTO-LINT (scilintr — <root>: analysis/run.py)`) names its
  root: by folder name, or by path when two roots share one.
  The App, the IDE and the `agy` CLI all get this.

- **One rule now decides whether a changed file is notes, project work or
  runtime state.** Stop, the edit tracker, the handover between checkouts and
  the Antigravity adapters each had their own pattern for this, and they
  disagreed. They now all ask `skills/core/scripts/path_class.py`: a path
  inside `.mycelium/`, `.claude/` or `.codex/` is runtime state; otherwise a
  path inside a folder named `.living` in any letter case is notes; everything
  else is project work (a file that is merely named `.living` included). This
  fixes:
  - On a case-insensitive volume whose root notes folder is tracked as
    `.Living`, a note written with an edit tool was counted as project work.
    Each note then restarted the work cycle and reset the count of repeated
    blocks, so Stop kept blocking however many notes were written. The same
    notes are now recognized when one patch changes a project file and its
    note together.
  - A staged move from the project into a notes folder
    (`git mv analysis-plan.md sub/.living/analysis-plan.md`) was accepted
    without a reflection, because only the new path was looked at. The old
    path now counts as a deleted project file.
  - A session scoped to one subproject was blocked by a move out of another
    subproject's notes (`git mv other/.living/decisions.md
    other/decisions.md`), which is not its work.
  - An idle session in one subproject was credited with a notes edit that
    another session made in a sibling subproject: it got a session log, a
    registry row and a handoff for work it did not do. Notes now count toward
    a session only where its Stop reads them as reflection (the repository
    root's notes, the notes folders on the session's path, and notes inside
    its scope); a session with no scope still counts every notes folder, as
    before. Any other notes change only moves the next turn's baseline.
  - A file created by a shell command with a line break in its name was
    accepted without a reflection.
  - A file under `.living/findings/` that sits in a host's runtime folder
    (`.living/findings/.codex/local.json`) counted as the reflection for a
    project edit. It no longer does.
  - Moving a tracked file over an untracked copy with the same content
    (`git mv -f`) was accepted without a reflection, and so was undoing a
    move into notes that had been staged before the session. A move staged
    before the session and then moved on again was charged a second time.
    The old path of a move is now compared on its own between the session's
    start and now.
  - After a turn in which only another session's files changed, Stop kept the
    old baseline for the next turn, so those changes could later be charged
    to this session, or hide its own. Stop now takes a fresh baseline
    whenever the comparison saw any difference, whoever made it.
  - New content staged at the old path of a file moved before the session,
    with the working copy then removed (`MD`), was accepted without a
    reflection.
  - Committing a move that was staged before the session, with no other
    change, was reported as new work at the old path.
  - After another session edited or moved on a file whose move was staged
    before this session started, Stop kept the old baseline.
  - After an upgrade, a baseline that listed a runtime file under
    `.living/findings/` made the next Stop see a note update that never
    happened.
  - A file with a line break in its name, created with an edit tool and
    deleted again before Stop, left no activity record.
  - With an untracked `.living/log/` holding more files than the per-folder
    cap, another session's new log gave an idle session a log and registry
    row of its own.
  - An idle Stop that needed a fresh baseline took the snapshot twice.
  - Stop judged staged and committed content by the file on disk. New code
    staged at a moved file and then undone on disk, or committed at a moved
    file's old path and then deleted, was accepted without a reflection, and
    so was committing other content and putting the file back. Snapshots now
    record the object the index holds for each changed path (`git status
    --porcelain=v2`), and staged or committed content counts as no change
    only when it is what was staged before the session or the bytes the
    file held then. Each commit the session made, on any branch, is checked
    on its own, so content committed and then reverted, left on another
    branch, or applied with `git am`, still counts; without a reflog to
    replay, committed content at a path whose staged entry was recorded
    always counts. A re-stage that keeps the same status letters is now
    seen too. Baselines written before this release are judged as before.
  - The read tracker logs a read of notes in any spelling of the folder, and
    a read by a relative path from inside a notes folder.
  `session_file_changes.py collect` keeps its output; the new `--classes`
  flag prefixes each path with `work`, `notes` or `other-notes`, writes a
  line break or backslash in a name as `\n`, `\r` or `\\`, and ends with
  `baseline` and `stale` when anything differs from the baseline. In its
  plain output a staged move into notes now lists the old path too.

- **A session in a subproject no longer answers for the rest of the
  repository.** When a session starts inside a folder that keeps its own
  `.living/` (one project in a repository that holds several), Stop now counts
  only the changes inside that folder, plus any file the session's own tools
  touched anywhere. Edits in a sibling project, or another session's work
  elsewhere in the repository, no longer block it or appear in its block
  message. A file moved into or out of the subproject counts by either path,
  in the working tree and in commits; a capped untracked folder that contains
  the subproject still counts, and notes in the repository root's `.living/`
  still refresh the next turn's baseline. The scope only ever narrows a
  session that stays put: it is recorded once, at a fresh start, and dropped
  for good the first time SessionStart or Stop sees the session in any other
  folder, in another linked worktree of the repository, or in one of its
  submodules, including a worktree where the Codex hooks do not run. Then the
  whole repository counts again, as before this change. A session whose state
  folder (`MYCELIUM_STATE_DIR`) is absolute or holds `.` or `..` is never
  scoped. Not tracked: a visit to a separate clone of the repository, or to a
  folder outside any Git repository. Folder names match without regard to case
  or Unicode form, and notes folders count in any spelling (`.Living`). The
  trade-off: while the scope holds, a subproject session's shell writes
  outside its folder (`../shared_data/`, a root-level `lib/`) are not counted;
  edits made with the host's edit tools still are.

- **An edit anywhere in a large untracked folder is seen by Stop.** A folder
  holding more untracked files than `MYCELIUM_UNTRACKED_DIR_FILE_CAP` (500 by
  default) is recorded as one entry with a fingerprint. That fingerprint
  covered the metadata of only the 500 first-sorted paths, so overwriting any
  later file in place (the last of 501 numbered files, or the last of many
  untracked notes under `.living/findings/`) went unseen: Stop accepted the
  turn, and a note edit that was missed left an older note standing in for a
  later turn's work. The fingerprint now covers the name and metadata of
  every path git lists in the folder, read as the listing streams and folded
  into a fixed-size digest; loose untracked files of a tracked folder past
  the cap are covered the same way. Measured on a loaded machine: about 0.2 s
  for 5,000 files and 0.4 to 0.5 s for 50,000 (0.1 to 0.2 s before). The
  listing and the reads share the existing 2 s limit
  (`MYCELIUM_UNTRACKED_EXPANDED_RECOUNT_TIMEOUT_MS`). A folder too large to
  finish in that time keeps the earlier fallback, the folder's own metadata,
  which sees files added or removed directly in it but not an edit made in
  place; it is not counted as changed, because Stop would then block every
  turn on a folder nothing touched. When several such folders are read in
  one batch and time runs out, the ones already read in full keep their
  fingerprints; only the unfinished ones fall back. The limit also holds
  against a single read that stalls (a dead network mount): the reads run in
  a separate thread, at the cost of one thread start per batch, and the
  check stops waiting at the limit. Notes inside such a folder are
  fingerprinted per notes folder and a notes-only change is reported under
  the folder it happened in (`projects/lab/.living/`), not under the capped
  folder (`projects/.living/`), so a subproject's own notes count as its
  notes and a sibling's do not. Past 256 notes folders in one such folder,
  the further ones share one notes fingerprint, reported as
  `<folder>/*/.living/`: still notes, never work, and credited to no
  subproject, even one whose folder is literally named `*` (when that folder's
own notes and a folder past the limit change in the same turn, neither is
credited). A notes folder
  that only moved into or out of the first 256 (another folder's arrival
  reorders them) is not credited either. Loose files in several folders
  share one time limit instead of one each, and a read error that comes in
  after the limit counts as unknown rather than as a change. When Stop recounts the folders it had listed file by file and
  the batch runs out of time, the folders already counted keep their
  listing instead of all counting as grown. A file whose full path is longer than the
  system's path limit (1,024 bytes on macOS) is read relative to the
  repository instead of making the folder count as changed on every
  comparison. The fingerprint format changed again, so a session already
  running reports each such folder as changed once.

- **Host and Mycelium runtime folders are never project changes.** Files under
  a `.mycelium/`, `.claude/` or `.codex/` folder at any depth (a subproject's
  own session state, host scratch files, local settings) no longer count
  toward Stop, tracked ones included (`.claude/settings.json`,
  `.claude/commands/`), as the edit-tool tracker already treated them, and
  they no longer move the fingerprint of a capped untracked folder. Notes in a
  capped folder are fingerprinted apart from its project files, and a change
  to notes alone is reported as notes, never as work. A project file moved into one of these
  folders still counts by its old path, and a file or folder only named like
  one (`claude/`, `.claude-notes/`, a file named `.codex`) still counts. Based
  on the subproject half of #209. The capped-folder fingerprint changed
  format, so after upgrading, a session already running Stop once reports each
  such folder as changed and then compares current fingerprints: an older
  fingerprint can no longer be compared with a new one, and falling back to
  the folder's own metadata missed edits made in place.

- **A note written in a turn with no project work no longer excuses the next
  turn's work.** When Stop accepted a transaction in which no project file
  changed (a first turn that only wrote a `.living/` note, or one whose only
  other record was an inline read) it carried that transaction's baseline,
  from before the note, to the next turn as if nothing had changed. The note
  then still differed from that baseline, so a shell-only edit in the next
  turn (no hook) counted it as its reflection and Stop accepted silently.
  Stop now keeps a baseline only when its comparison found no changed file at
  all; any other turn, a notes-only one included, leaves the next turn a
  fresh snapshot (Claude Code and Codex). For a session scoped to a
  subproject, the notes folders Stop accepts as its reflection (the
  repository root's, and those on the session's path) count as changes in
  that comparison, so a note written to the root's `.living/` is not missed.

- **Claude Code and Codex hooks no longer stall on a `python3` that never
  starts.** Every hook runs `python3` from `PATH`. One that hung (a blocking
  version-manager shim, an interpreter on a stalled network mount) held each
  hook for two or three of its calls in a row, or until the host gave up
  after ten minutes, on every session start, tool call and Stop; on Codex
  this reached every project once the plugin was enabled. Each hook now
  bounds the first `python3` it starts, which writes nothing, to 10 seconds,
  and when that runs out it exits 0 with nothing written, as it already did
  when `python3` failed. Session start says so to the user and the agent.
  Later calls, and the hooks and phases a hook runs itself (Stop's lineage
  consolidation among them), are not bounded, so a slow but working
  interpreter only takes longer there and no real work is cut short. The
  bound adds no Python start to the lifecycle hooks; auto-lint, and active
  recall on Codex, start one short extra interpreter for it (Claude Code
  already limits active recall to 15 seconds).

- **Antigravity hooks can no longer stall while looking for Python.**
  `mycelium-python.sh` ran each candidate interpreter with no time limit, so
  one that hung (a blocking version-manager shim, an interpreter on a stalled
  network mount, the macOS `/usr/bin/python3` stub) held up the whole hook,
  and slow candidates added up. Each probe now ends after 3 seconds, together
  with any process it started, and the next candidate is tried. The whole
  search stops after about 10 seconds and then fails as before when nothing is
  found: a stderr line and a non-zero exit, so the hooks keep their fail-open
  output. `MYCELIUM_PYTHON` gets the same per-probe limit and still never falls
  back to another interpreter. Probes no longer read the hook's stdin, and a
  candidate that touches the terminal fails instead of stopping the hook. The
  limits use a system `sleep`, never one found through `PATH`, and work on
  macOS `/bin/bash` 3.2 with no `timeout` binary. The command under a limit
  now starts only once the limit's timer is running: before, a stop signal
  the command sent to its process group could, rarely, reach the timer while
  bash was still starting it, and the limit then never took effect (the same
  holds for the `python3` start limit in the Claude Code and Codex hooks).

- **Auto-lint stays inside its time budget and keeps every finding apart.**
  Git work for revert detection no longer runs after the hook's budget is
  spent: files not reached are recorded as unmeasured (`timeout`) and their
  findings stay open, and `record_stop_summary` takes a caller deadline and
  does nothing when none is left. Outcome rows are written in full or kept
  queued, and a torn line from a failed write no longer corrupts the next
  row. Matching thousands of identical flagged statements is O(n log n)
  instead of quadratic. Two findings of one rule on one line, such as a
  chained `merge`, are tracked and reported separately. Stop finds the
  records the edit hook wrote when `MYCELIUM_STATE_DIR` is set or the
  session works in a subproject with its own `.living/` (`stop-summary`
  takes `--cwd`).

- **Antigravity runs telemetry only after required work, inside the shared
  budget.** The auto-lint Stop summary runs once every workspace root's Stop
  work is saved, with what is left of the shared Stop budget, so a slow
  linter in one root can no longer defer another root's finalization; a
  summary that does not fit is skipped and its findings stay open.
  PreInvocation lint of edits whose callback was missed also stays inside
  the startup budget. The noisy-rule alert cancels a Stop's "ignored" row
  only with a later outcome for the same file and rule, never when the byte
  cap dropped the original row. Tag parsing ignores `Tags:` lines in
  indented code and HTML comments, so a documented example no longer
  replaces an entry's tags. Malformed hardening-queue records are ignored
  instead of failing the refresh or matching the wrong item.

- **Auto-lint follows each finding by its content, and never loses an
  outcome.** A finding is tracked through edits by its line together with
  the lines either side, so an identical line elsewhere in the file can no
  longer take over the agent's finding, and removing one of two findings no
  longer records the other as fixed. A finding that only moved is not
  flagged again, and whether it was shown or reported at a Stop moves with
  it. Outcome rows are saved with the state before they are appended, so a
  failed write is retried by the next edit or Stop and never written twice.
  Auto-lint state is versioned: state written before outcome tracking keeps
  only the findings the agent was shown, so an upgrade mid-session no longer
  reports untouched violations as ignored.

- **Hardening-queue dismissals survive a refresh that cannot see their item,
  and a stale noisy-rule alert clears.** A dismissal is no longer dropped
  when its learning is missing on another branch, mid-edit, or covered by a
  recurrence cluster; only a learning that is present and shipped or retired
  drops one, and queue counts (including a new `dismissed_count`) cover only
  items that exist now. The SessionStart noisy-rule alert judges only the
  newest 20 session lint logs changed in the last 30 days, reading at most 2
  MiB newest first, so an old noisy stretch stops repeating and start-up
  cost no longer grows with history (`MYCELIUM_TELEMETRY_WINDOW_SESSIONS`,
  `MYCELIUM_TELEMETRY_WINDOW_DAYS`, `MYCELIUM_TELEMETRY_MAX_BYTES`); logs
  outside the window are reported as such, never as zero. A session that
  only reverted an edit no longer counts toward the alert's two-session
  minimum. On Antigravity, a cancelled, errored or Stop-exhausted turn no
  longer logs its open lint findings as ignored; they stay open for the next
  accepted Stop, as on Claude Code.

- **Stop no longer blocks forever when `.living/` is not updated.** Only a
  `.living/` update lifted the ".living/ not updated" block, so an agent the
  user had told not to write `.living/` (or whose write a permission prompt
  or sandbox refused) was blocked on every Stop (28 times in two minutes in
  one Codex run). Now Stop gives that block at most three times per turn's
  transaction, whatever changes in between; the fourth Stop accepts. The
  user is told why (the turn's changed files were not recorded after three
  reminders, and the usual causes), what it costs (later sessions will not
  know what the turn learned) and what to do (ask the agent to record it, or
  nothing if it was intended), at once where the host shows a Stop
  `systemMessage` (Claude Code; not `codex exec`, which prints only
  "hook: Stop Completed", nor Antigravity) and again at the next session start
  (one pending note: the latest skip and how many earlier ones it replaced,
  removed only after SessionStart delivered it). The session log footer
  marks the turn (`- Reflection skipped:`); nothing is written into the
  knowledge files. A `.living/` update, an accepted Stop, a new work cycle
  or an abandoned transaction resets the count, `stop_hook_active` alone
  still never lets a Stop through, and only a change set Stop verified
  against the session baseline is released: every other block (no baseline,
  a failed change comparison, work a hook could not record, a busy lock)
  never is. Known limit: after a session moves from a checkout whose changes could not be compared, the cap can still release, and the warning then lists only the changes this checkout saw. The block now
  says that an agent asked not to update `.living/` should say so and end
  its turn. On Antigravity the last Stop the adapter allows is accepted the
  same way, instead of leaving the turn incomplete; Antigravity shows nothing
  to the user when a turn ends, so the agent is told at the next user turn.

- **The post-action protocol now reaches the agent after an edit.** An edit
  opened the work cycle, so when the agent then ran its analysis, the
  post-action hook decided the cycle was already open and stayed silent. In
  the most common flow (edit a script, then run it) the protocol never
  appeared. It is now shown once per work cycle, on the first analysis run,
  whether an edit or a run opened the cycle, on Claude Code, Codex and
  Antigravity.

- **Antigravity step status is read by the hosts' own names.** The App and
  agy store a step status from the same list (pending, running, done,
  cleared, cancelled, error, and others). Only done counts as finished, as
  before. Steps the App cleared from old history, cancelled steps and
  failed steps are now reported as unverified, with the reason. Only a
  running step makes Stop wait. A step left pending, generating, waiting
  (for an approval, say) or queued may never move on, so it is recorded
  as unverified and does not hold Stop. `doctor` counts the status values
  of the edit and command steps Mycelium reads, and warns about any it
  does not know, so a host update that adds one is noticed.

- **The post-action protocol is shown again after the agent loses context.**
  After a compaction, resume or `/clear` inside an open work cycle, the next
  analysis run shows the protocol again. A hook that fails to deliver the
  protocol no longer uses it up for the cycle.

- **Recall blames a lesson that names a Python error in plain prose.** A
  traceback's error is now read from its last line (`KeyError: 'umi_count'`)
  rather than its header, and an error quoted in a lesson's text ends at the
  error message (an error the lesson writes in a code span is kept whole).
  Before, a repeated failure that a lesson described in a
  sentence was never matched to it, so the lesson never escalated. Host status
  lines such as "exit code 1" no longer count as an error to match. Recall
  indexes rebuild once.

- **Antigravity keeps the host's reason for an unfinished command.** When the
  App or agy reports a command as cancelled, failed, cleared or still in
  progress, the unverified provenance record and the session log say so,
  instead of reporting missing evidence. This includes a command that was
  killed or interrupted before its post-tool hook ran, including when the
  turn itself ends cancelled.

- **Antigravity sends each queued reminder once.** agy and the App record an
  injected reminder as a system message, which Mycelium did not accept as
  proof of delivery, so the full reminder was sent again before every model
  call until Stop.

- **Editing `.living/` and project files in one patch counts as the update.**
  A Codex `apply_patch` that changed a project file and `.living/` together
  restarted the work cycle after the patch, so Stop then said `.living/` was
  not updated. Only notes Stop reads count (the repository's `.living/`, or
  the session's own subproject's), and they cover that patch alone: the next
  edit or run without notes starts a new work cycle, also when the patch
  opened the cycle and its notes were in a subproject.

- **Hook context shows real line breaks.** SessionStart and post-action text
  reached the agent with literal `\n` sequences on every host.

- **A `.living/ not updated` block says what satisfies it.** It names the
  files Stop checks, gives a `record_living_entry.py` command that runs as
  printed, and asks for a new entry for the work rather than a rewrite of an
  existing one. Updating an existing entry's `Source:` citations or
  `mitigation_type`, as the post-action protocol asks, is still fine.

- **Committing or staging between turns is not work.** A file that was
  already modified or untracked when a turn began, then committed, staged or
  added with the same bytes, no longer counts as changed, so a commit between
  turns no longer blocks the next Stop. Notes in any `.living/` folder never
  count as project changes: they neither require a reflection nor appear in
  the files a block names.

- **Review fixes for the SessionStart, memory, recall and auto-lint work.**
  - **Auto-lint never runs repository code.** R linting used to start
    `Rscript` in the edited repository, so a cloned repository that
    enabled `scilintr-r` in `.living/linters.json` had its own `.Rprofile`
    run on the first `.R` edit. Every linter now runs from a fresh empty
    directory, and the `python -m scilintr` fallback runs isolated (`-I`),
    so a `scilintr/` folder in the repository cannot stand in for the
    installed one. R linting also ignores `.lintr` files, which `lintr`
    evaluates as R code. The user's own `~/.Rprofile` and `~/.Renviron`
    still load.
  - **Repositories that have not opted in pay nothing for auto-lint.** The
    hook reads `.living/linters.json` before starting Python, and the
    Antigravity adapter no longer copies the App store or lints for a
    repository that has not opted in. A hook call lints for at most 10 s;
    files left over are recorded as unmeasured.
  - **The Stop check no longer misses edits under the untracked-file caps.**
    A new folder that holds a large ignored tree (`.venv`, `node_modules`) is
    counted by what git lists, not by every file on disk. The total cap
    collapses the largest new folders first, never a small one or the
    files at the root. Folder names are passed to git literally, so a name
    such as `:(top)x` no longer hides its files. Counting goes through git
    under a time limit, never an in-process walk that a stalled mount could
    hang.
  - **SessionStart keeps the summary and the knowledge map under its cap.**
    The long one-off notices (handoff path, audit due, transfer due) are
    shortened to their first sentence before the summary or the map is cut.
    A start-up file with an invalid byte no longer turns the cap off.
  - **A Supersedes line retires the decision it names.** A short earlier
    title that happened to be part of the cited one used to be retired
    instead, hiding a live decision from recall. The cited date and exact
    titles now decide.
  - **Writes to `.living` no longer drop concurrent appends.** Recording a
    learning, decision or finding now appends to the file instead of
    rewriting it, and the rewrites that remain (global triage) start over
    if the file changed underneath them. The memory index records a file's
    fingerprint before parsing it, so an edit during a build is picked up
    next time, and indexes built before this release rebuild once. Finding
    IDs are unique across topic files.
  - **The global knowledge store keeps projects private.** Promotion refuses
    an entry that names any path (other than a device file such as
    `/dev/null` or a program in `/usr/bin`) or any URL other than a public
    web link, and no longer writes project names into global entries. Scanning sibling projects needs the
    federation opt-in. A git worktree no longer treats its own main checkout
    as a parent project. The agent asks the user before passing `--confirm`.
  - **Active recall credits and blames correctly.** A command longer than
    1500 characters used to leave its failure open, so a lesson that helped
    was blamed and could be quarantined. Writing a program's output to a log
    or results file no longer counts as the fix that made a rerun pass. On
    Codex, every Stop now settles recall, not only accepted ones.
  - **Active recall can be turned off for good, and is time-bounded.**
    `active_recall.py uninstall-hooks` records the choice in
    `.living/active-recall.json`, and init, migrate and every hook path
    respect it without writing anything. The hook registrations carry a
    15 s timeout, and lock waits inside the hook are 2 s, after which the
    work is skipped.
  - **R auto-lint measures the edited file.** `scilintr`'s R `main(file)`
    lists no files for a file path, so every `.R` edit used to be recorded
    as clean. The hook now lints the one file with scilintr's own per-file
    rules and waivers, and a lintr error or an unparseable file is recorded
    as unmeasured, never clean. A git error while working out the changed
    lines is also recorded as unmeasured, instead of linting the whole file
    or reading an empty diff.
  - **Conventions are all indexed, and an entry's status comes only from its
    Status field.** Every `## ` heading in `conventions.md` is an entry, as
    the start-up count already assumed; short one-line conventions and ones
    titled "Testing" or "Notes" used to be dropped. A word such as
    `[obsolete]` in an entry's text or code no longer retires it, entries
    inside HTML comments are not indexed, a leading byte-order mark no
    longer hides the first entry, and recall's column weights apply to the
    intended columns. The writer closes an unclosed code fence before
    appending, so its new entry can be read back.
  - **Agent-written global entries go through the privacy check.** The
    post-action and audit directives and the core skill now tell the agent
    to use `record_living_entry.py global`, which refuses the same paths,
    private links and project names that promotion refuses. They no longer
    ask the agent to cite the source project.
  - **The global store is sturdier.** Two domain files with the same slug
    (`data_formats.md` beside `data-formats.md`) no longer silently turn off
    the global tier, an index build checks its sources again before
    publishing and is serialized by a lock, and lessons already shown from a
    parent project no longer take its result slots. Federated recall applies
    its result limit after merging the tiers, so lessons dropped as
    same-titled duplicates or paused no longer leave the result short. The hardening queue and
    the recall report match learnings by their stable key, so reordering
    `learnings.md` no longer attaches one learning's evidence or dismissal
    to another.
  - **Recall blames a lesson only for failures it matched.** A lesson shown
    because it names the file being run is not blamed when that run fails
    for another reason. On Codex the transcript's exit status beats text in
    the command's output, a failed write no longer earns recovery credit, and
    a subagent's recall dedupe and budget no longer suppress the main
    agent's. After `cd` into a nested git checkout, Stop still settles the
    session in the enclosing project. Recalled text is introduced as project
    notes to treat as data, and tag-like markup in it is neutralized. That
    introduction counts toward the character budget, and a lesson is
    recorded as shown only when its heading and some of its title fit. A
    lesson that matched a failure's error still counts as matching it on
    later repeats, however many other lessons outrank it or crowd the
    display.
  - **The Stop check releases its locks before recall and queue upkeep**, so
    a slow index rebuild cannot make another project's start-up or Stop wait.
    A capped untracked folder is fingerprinted from git's own listing, so an
    ignored log or cache file changing inside it no longer reopens Stop.
  - **Stop no longer loops on a round of work that changed nothing.** An
    analysis run that changed no project files used to block every Stop
    until the host gave up (Claude Code overrode it after nine blocks) or
    the agent wrote a filler entry. Stop now asks once, says that ending the
    turn again is fine when there is nothing worth recording, and accepts
    the retry. The waiver needs proof: a successful comparison against a
    readable baseline, no edits, and no work that a hook failed to record.
    A round that changed files is blocked as before.
  - **On Antigravity, an edit credited late no longer hides a `.living`
    update.** When Stop recovers an edit after the agent had already
    recorded a decision, Stop used to report ".living/ not updated" while
    naming `decisions.md` among the changed files.

- **Auto-lint no longer counts a file it could not lint as fixed.** `scilintr`
  exits 0 with no output on a Python file it cannot parse, so a syntax error
  used to close every earlier finding in that file as `resolved_fixed` and log
  a `clean_edit`. A Python file that scilintr cannot decode or parse (checked
  under scilintr's own Python, since syntax differs between versions), a
  linter exit 1 with no readable finding (a crash, or an R error), a timeout,
  an unreadable file, and a linter that is enabled but not installed now each
  write one
  `lint_unmeasured` event (`phase`, `reason`, and the number of findings still
  `pending`) and leave earlier findings active. The hardening queue's own
  switch, `MYCELIUM_HARDENING_QUEUE=0`, is now documented, and the Codex docs
  say thirteen plugin hooks, matching `hooks/hooks.json`.

- **Auto-lint's Stop summary now rules only on a fresh measurement and no
  longer drops findings.** Stop used to read "no difference from `HEAD`" as
  "the edit was reverted" and silently clear every finding in a file, so
  committing a file with its finding still in it lost the finding, and a
  commit that fixed it was not counted as fixed. When a file's first open
  finding appears, auto-lint now records that file's committed content; Stop
  calls an edit reverted (`withdrawn_reverted`, its own outcome) only when the
  file is back to exactly that content, and otherwise lints the file again and
  reconciles. An edit that writes the file back to that content is likewise
  recorded as a revert, not as a fix. When the linter is missing, crashes or times out at Stop, or the
  file was deleted or cannot be read, the findings stay active and one
  `lint_unmeasured` row (`phase: stop`) is written, instead of an
  `unresolved_at_stop` taken from the old result or nothing at all. A
  `withdrawn_reverted` row after an earlier Stop replaces that Stop's
  `unresolved_at_stop` in the scorecard.

- **The adaptive health scorecard no longer turns "no data" into a
  confident 0.0% and no longer raises false telemetry alerts.** A missing or
  unreadable ledger, queue or log now shows as absent or unreadable with an
  `n/a` rate, an old queue with no shipped count shows `shipped=unknown`,
  and flagged findings with no outcome yet and linter runs that could not
  measure are counted. The SessionStart alert no longer counts the pooled
  log as a session, a session that only flagged a rule (with no outcome for
  it) no longer counts toward the alert's two-session minimum, and findings
  that were all waived are not called noisy.

- **`dvc repro` now counts as an analysis run**, as `snakemake` does: it
  opens the post-action reminder and is recorded as one event naming its
  `dvc.yaml`. `dvc exp run` (`experiments run`) and `dvc stage add --run`
  count too, with options read as DVC reads them (abbreviated long options,
  clustered short flags); `--dry`, help, `--queue` without `--run-all`,
  and other `dvc` commands (`status`, `dag`, `init`, `queue start`) do not.
  Committed records now keep `dvc repro` and `dvc exp run` as words instead
  of placeholders.

- **Bounded SessionStart work, and Antigravity start-up failures no longer
  loop.**
  - `mycelium-health.sh` no longer forks a `basename` subprocess per file in
    its log and findings loops (it uses `${var##*/}`), scans the session-log
    directory once for both the count and the most recent log, and releases
    `mycelium-session.lock` and then `mycelium-stop.lock` (the reverse of the
    order they were taken) before the read-only summary and context
    assembly, so concurrent starts and Stop hooks do not wait behind it.
  - `session_file_changes.py` lists untracked files with
    `git status --untracked-files=normal` and expands an untracked directory
    only while it holds at most `MYCELIUM_UNTRACKED_DIR_FILE_CAP` files
    (default 500) and the expanded total stays within
    `MYCELIUM_UNTRACKED_TOTAL_FILE_CAP` (default 2000); loose untracked files
    in one tracked directory obey the same caps. A capped directory is
    recorded in the snapshot's new optional `overflow_dirs` map and is
    reported as that directory when it appears, disappears or shrinks back
    under its cap. Directories keep the form they had at the snapshot, so
    growth elsewhere never pushes an untouched directory into overflow.
    Edits inside a capped directory are still seen through activity records,
    tracked paths and staging. The snapshot schema stays 3 (schema 2 is
    still read), and baselines are written as compact JSON. A baseline
    written before this change has no `overflow_dirs`; a directory that is
    over its cap at the next Stop is then reported as changed.
  - The Antigravity adapter marks a work cycle `incomplete` on its first
    Stop when it is unresolved because start-up never finished (start-up is
    never redispatched), instead of blocking Stop three more times.

- **`tools/antigravity.py doctor` no longer runs code from the package it
  checks.** The App (and now CLI) edit-record diagnostic imported the
  workspace package's own store reader; it now uses this checkout's reader.
  A workspace package and its manifest are repository-controlled, so a
  matching hash never made that code trusted. That census, which snapshots
  recent native stores, now runs only for an explicit `doctor`, not inside
  `install` or `uninstall` ownership checks. When the installed reader is not
  this checkout's, the census reports `inconclusive` instead of describing
  what this checkout, rather than the installed hooks, recognises.

- **Antigravity App appends are tracked.** The App's `write_file` also
  sends `Append: true`; the reader refused that argument, so App appends went
  untracked and Stop recovery rejected them. Both hosts now accept the exact
  captured append shape, with the file's bytes unknown at Stop recovery.

- **Antigravity App guidance on unverifiable commands.** It said such a
  command leaves the work cycle unfinalized; Stop actually logs its output
  provenance as unverified and continues. The guidance now says so and tells
  the model not to rerun or wait on the command for that reason.

- **Antigravity App: a script written and then run gets a certain producer
  for its outputs.** The App delivers an edit's PostToolUse while the edit's
  step is still running, so the edit stayed open until Stop recovery. Every
  later call of the turn ran beside it, and the outputs of the command that
  ran the new script were attributed `shared` with the edit. Each App
  PreToolUse now first closes this work cycle's earlier edits that the App's
  own conversation store records as completed. It uses the same checks as
  Stop recovery: a DONE, built-in, typed FileEdit for that exact step, in
  this project and outside `.living` and `.mycelium`. The edit is
  closed before the new call starts, so that call no longer overlaps it. As
  at Stop, the edited file is hashed only for a `write_file` whose file holds
  exactly its `Content`, and is otherwise recorded as written with its bytes
  unknown. An edit the store does not prove done, or one there is no time
  for in the PreToolUse budget, stays open, and the verdict stays `shared`.
  The store copy and the close's lock waits are bounded by the same budget,
  and a copy cut off by the deadline is removed. The close reads only the
  open edits' steps, and looks an edit up at no more than three later calls.
  The edit's late callback and Stop recovery still credit its activity. Of
  all the closers of one edit, only the first to reach the I/O journal
  records an observation, so a later one never adds bytes it hashed after
  another call ran; a closer that cannot reach the journal records none. A
  protected directory now also matches another letter case when it is the
  same directory on disk (`.Living` on a case-insensitive volume); a folder
  that is only named `.Living` is observed like any other. The `agy` CLI profile does the
  same from its own store, and an append (whose `Content` is only the added
  text) is always recorded with its bytes unknown.

- **Antigravity edits under `.agents`, `_agents` or `.agent` no longer let a
  command beside them claim their bytes.** The adapter gives no activity
  credit for edits in those folders, and it also skipped observing them, but
  the command observer still watches them. A command running beside such an
  App, `agy` or IDE edit then recorded the edit's file as its own sole,
  current write. Those edits now open and close an observer interval with an
  edit observation, still without activity credit, so the command's write is
  `shared`. An App or `agy` edit there that has settled is also closed early
  at the next PreToolUse, like any other. Edits under `.living` and
  `.mycelium`, which the observer never walks, are still not observed. No
  migration is needed.

- **An Antigravity edit spelled `.living/...` into a folder stored as
  `.Living` is now observed.** On a case-insensitive volume such a path
  lands in `.Living`, which the command observer walks, because it skips
  only folders whose name on disk is exactly `.living` or `.mycelium`. The
  adapter skipped the edit's interval by its spelling, so a command running
  beside it recorded the edit's bytes as its own sole, current write. The
  adapter now decides by the folder's name on disk in every path (the
  PreToolUse interval, the App and `agy` callback, the early close at a later
  PreToolUse, Stop recovery and the IDE PostToolUse), so the command's write
  is `shared`. A folder that does not exist yet is judged by the spelling
  that will create it. The observer skips only folders, so an edit of a
  root-level file or link named `.living` or `.mycelium` is observed too.
  Activity credit is unchanged and still follows the path's spelling, as the
  shared activity tracker does. No migration is needed.

- **An Antigravity edit that reaches a watched file by another path is now
  observed.** The adapter placed an edit by its exact spelling under a
  project root. An edit spelled through a case or Unicode alias of the root
  (`/…/Proj/data/x.csv` for `/…/proj`), through a symbolic link inside or
  outside the checkout, or through a hard link from `.living` or from outside
  the project, opened no observer interval, though the command observer
  walks the file it writes. A command running beside it then recorded the
  edit's bytes as its own sole, current write. The adapter now judges each
  edit by the file it reaches on disk (links followed, the root matched by
  directory identity) in every path: the PreToolUse interval, the App and
  `agy` callback, the early close at a later PreToolUse, Stop recovery and
  the IDE PostToolUse, which no longer fails on an edit through a link. Such
  an edit is observed in the root it lands in, under the name the observer
  walks, with its bytes unknown, so the command's write is `shared`. A
  hard-linked file may be any project's file under another name, so its edit
  is observed in every opted-in root, never hashed. An edit in a nested
  checkout is also observed in an outer root whose `.mycelium/io/scope`
  `root` line walks it; before, only the nested root opened an interval.
  Activity credit still follows the exact spelling, so an edit through an
  alias or a link earns none. No migration is needed.

## [0.11.0] - 2026-11-29

### Added

- **Setup offers a declared workflow tool.** A repository can choose
  Snakemake, DVC, or neither for its analysis steps; the answer is recorded
  once in `.living/workflow.json` by `setup_workflow.py`. With a tool chosen,
  the `analyze` skill has every kept result come from a declared step run
  through the tool, as `skills/core/references/workflow-guide.md` describes.
  Mycelium's lineage record does not yet read either tool's own record, and
  the automatic reminder to record an analysis does not yet fire for
  `dvc repro` (it does for `snakemake`); the guide tells the agent to
  complete the protocol unprompted. The
  file-change observer now skips `.dvc/`, as it already skipped
  `.snakemake/`. Existing repositories are asked the first time an analysis
  runs; nothing changes for one that answers "neither".

- **`/mycelium:review` checks each stated conclusion against its output
  tables.** A seventh specialist, `results-and-claims`, works from the
  results document down: it reads every row of each cited table, checks
  conclusions against one another, and runs read-only recomputations
  (leave-one-out, rank correlation, bootstrap, cluster-robust refits,
  noise-floor estimates) where they could change a number, direction, or
  scope. It is exempt from the diff-only rule, runs without seeing the other
  specialists' findings, and self-skips when nothing in scope reports
  results. A results document with more than six numbered conclusions gets
  two `results-and-claims` sub-agents, each checking half the conclusions in
  depth and all of them against one another. Reports gain an **Empirical
  claims & results** category, and
  `validate_review_report.py` now requires its tally row (`0 | 0 | 0` when
  it skipped), so a report written to the six-category template no longer
  validates.

- **Scoped re-review.** `--focus C7,C8` (conclusion IDs or files), with an
  optional `--cleared` list, reviews part of a large analysis in depth and
  treats the rest as boundary context, filing findings outside the focus
  only when something in the focus invalidates them. It runs in the main
  session, with the `results-and-claims` pass done and recorded first,
  because starting five sub-agents costs more than a narrow focus saves.

- **Model tiers for review specialists.** `llm-failure-modes`,
  `doc-schema-fidelity`, and `code-quality` run on the host's lighter model
  when its sub-agent tool offers a per-agent model choice, and on the
  primary model otherwise or with `--all-frontier`. The three share one
  sub-agent by default, so a full review dispatches five (six when the
  results document has more than six conclusions). The orchestrator
  writes one context pack (in-scope files, numbered conclusions, tables) that
  every sub-agent reads first, and each works to a rough call budget with
  batched reads. The report header records which tier each ran on.

- Review checklists gain in-sample empirical-null leakage, baseline-mask
  row drops, subject overlap across compared groups, clustering carried
  across sibling scripts, small-`n` correlation leverage, noise-dominated
  derived classifications, dropped signs, and inline numbers no script
  computes.

- **Claim Ledger (`.living/claims.json`), strongly recommended during `init`,
  `analyze`, `report`, and `crystallize-findings` (opt-in for existing repos),
  for tracking reviewed scientific conclusions, DAG staleness, human-accepted
  `contingent` caveats, and crystallization gating.**
  `skills/core/scripts/claim_ledger.py` (documented in
  `skills/core/references/claim-ledger.md`) lets analyses link conclusions via
  stable HTML anchors (`<!-- claim:C4 -->`) or conclusion-scoped numbered
  prefixes to upstream claims, scripts, tables, and shared `data_assets`. It
  deterministically computes content-hash staleness, separates blocking
  `epistemic` findings from non-blocking `hygiene` TODOs, requires a human
  signer (`accept-assumption --by`, rejecting automated/agent identifiers and
  refuted assumptions, bound to exact assumption wording) before a claim can
  stand as `contingent`, requires the review report to carry its review-time
  evidence snapshot (`**Claim ledger snapshot:**` from `plan-review --write`)
  before clearing claims or recording `--full` passes, keeps Major findings
  that are not bound to a claim in `unmapped_findings` and blocks clearing
  and crystallization until they are triaged, emits scoped
  `/mycelium:review --focus` plans between edits and full-pass reminders before
  finalizing, and blocks premature crystallization of `open` or `retracted`
  claims, and of `conjecture` claims whose data or premises, at any depth
  upstream, are known to be bad, via `gate-crystallize` in
  `crystallize-findings`. A human can release a flagged data asset with
  `unflag-asset --by --note`, and an unsafe or unreadable path (such as a
  symlinked data directory, or a draft report with an unclosed code fence)
  blocks only the claims that use it.
  `skills/core/scripts/validate_structure.py` validates `.living/claims.json`
  when present and stays a complete no-op when absent.

### Fixed

- **Declared-workflow follow-ups.** When a repository has files for both
  Snakemake and DVC, `setup_workflow.py status` now says so once and tells
  the agent to ask which to use, instead of proposing both. The `analyze`
  skill and the workflow guide now have the agent ask the user before the
  repository's first run through the chosen tool, saying what it will
  install and create. The guide's example commands use `python3`, as the
  rest of the documentation does. The maintainer runbook no longer lists
  `--disable-slash-commands` among the flags for live tests: it disables
  plugin skills too.

- **Sessions that skip the `analyze` skill now still meet the workflow-tool
  choice.** The rule to check `setup_workflow.py status` before running
  analysis code, and to ask when the repository has not chosen, lived only
  in the `analyze` skill. In a live test, an agent asked to run an existing
  analysis did not load that skill and kept its results with no tool ever
  chosen. Now, after every analysis run in a repository with no valid
  choice, the post-action hook puts a workflow line ahead of its
  bookkeeping protocol. The line says to run the check and ask the user, to treat
  what the run wrote as provisional until then, and to rerun through a
  declared step if they choose Snakemake or DVC. It asks for repair when
  `.living/workflow.json` is unreadable. The rule is also in `MYCELIUM.md`'s
  "While Working" list. Migrating an existing repository inserts it after
  the generated `run.sh` rule. Migration never rewrites a workflow rule
  that is already there.

- **A Bash or edit call that Claude Code refuses no longer marks the rest of
  the turn as overlapping (#178).** Claude Code runs `PreToolUse` before its
  permission check. A call it then refuses gets no Post and no other hook
  event: an ask it cannot put to anyone in `claude -p`, a deny rule, or
  another hook's deny. The call's observed-I/O interval stayed open until
  Stop. Every observation made meanwhile was `overlap`, the call was listed
  under `summary.unresolved_calls`, and a `.unresolved` claim file stayed
  behind. The session transcript records each refusal. On every Claude hook
  event and at Stop, the observer now closes a call as denied when the
  session's own transcript holds that refusal record for it. A denied call
  has no snapshot, open marker, or claim file, and neither the overlap check
  nor the lineage index's coverage proof counts it. Anything short of that
  exact record leaves the call open, to close at turn end as before. This
  includes an interrupted call, a call that ran and failed, an unreadable
  line, and a subagent's call. Codex and Antigravity are unchanged.

- **A script written through a heredoc is no longer taken for a background
  job.** The observer's background check read heredoc bodies as shell text.
  A foreground `cat > script.py <<'EOF'` whose body held `&` (pandas'
  `(a == 1) & (b == 2)`) or a word such as `nohup` was recorded as a detached
  job. No host event ends a detached job, so every later observation in the
  session was `overlap` until the 24-hour age bound. The check now skips a
  heredoc body when its opener line has one of two exact shapes: a plain
  top-level `cat`, `tee`, `python`, `Rscript` or `R` command, or a
  `git commit` / `gh pr` message given as `"$(cat <<'EOF'`. The command may
  redirect (`2>&1`, `> out.txt`) and pipe into text filters such as `tail`,
  `head`, `grep` or `tee` (`python3 - <<'EOF' 2>&1 | tail -20`). Every other
  heredoc is still read as shell text: one read by a shell or `ssh`, piped
  onward, inside a subshell or compound command, stored as a shell script,
  or left open. The lineage detector uses the same heredoc reader.

- **The background check reads shell text with a tokenizer.** It replaces
  two regular expressions that removed quoted strings and then comments.
  Jobs it now sees: one after a comment holding an apostrophe, one on a
  line with `$#` or `a#b`, one inside `"$(...)"`, and one in a string given
  to `eval`, `sh -c`, `ssh` or `trap`. A launcher word (`nohup`, `setsid`,
  `sbatch`, ...) counts wherever it stands unquoted, so `ROOT=$(pwd) nohup
  job` and `/usr/bin/nohup job` are seen. A bitwise `&` inside `$((...))` no
  longer counts as a launch.

- **A background job the host reports finished no longer leaves its open
  marker behind.** At Stop, the observer ended the job's interval but kept
  its marker file under `.mycelium/io/open/`. Once journal compaction dropped
  the ended interval, the marker counted as a running call again, and later
  observations were `overlap` until the marker aged out after 24 hours. The
  marker is now removed when the job ends.

- **An analysis script named through a shell variable in the same command is
  recorded as an analysis run.** `S=scripts/run.py; python "$S"` and
  `D=scripts; python "$D/run.py"` (also `Rscript`, `R -f`, and `R --file=`)
  were recorded as a generic data command with no script or script hash. The
  detector now follows a variable only when the last assignment before the
  run is a plain literal statement at the top level and the result is an
  existing script file. Anything it cannot follow exactly leaves the command
  as before: a dynamic value (`S=$(...)`, `S=$OTHER`), a prefix assignment,
  a compound command or function anywhere in the command, `eval`, `source`,
  `read` or `printf` between the assignment and the run, an assignment
  reached through `||` or a pipe, and names the shell sets itself. One
  visible change: a user's own script reached through a literal variable
  (`P=/some/dir; python3 $P/tool.py`) is now recorded as a run of that
  script, where it was an unreadable-script warning before.

- **An assignment after `&&`, `||` or `|` at a line end is no longer read as
  unconditional.** `PY=/a/python; false &&` followed by `PY=/b/python` on
  the next line made the detector record `/b/python` as the interpreter.

## [0.10.1] - 2026-11-25

### Added

- **Scientific linters are recommended by default, with one question per
  repository.** `init` asks whether to use `scilintr` (Python and R analysis
  code) and `scitexlintr` (reports), recommends yes, and installs them on yes.
  `skills/core/scripts/setup_linters.py` records the answer in a committed
  `.living/linters.json`. Repositories initialized earlier are asked on first
  use by the analyze and report skills. An analysis in a repository that opted
  out skips linting and says so; the report-generator pack still needs
  `scitexlintr`, so the report skill offers to enable it or use the fallback.
  Upgrades still need the user's agreement.

- **Antigravity (IDE and App) now observes I/O the way Claude Code and Codex
  do.** The 0.10.0 live run showed that static script reading, the only
  lineage Antigravity had, covers almost nothing in real agent scripts. The
  index honestly answered `no-recorded-write` / `no-observations`. Both
  Antigravity packages now register a `PreToolUse` hook for `run_command` and
  their edit tools. It takes the existing I/O observer's pre-snapshot (or
  opens the edit's journal interval), and the adapter's PostToolUse closes
  the same call: the data tracker for commands, including `RUNNING` IDE
  commands and App commands settled from the App's step record, and an edit
  observation for verified edits. A synchronous command's output can now
  reach `current-in-record` with sole attribution.
  - **It never influences approvals.** Antigravity requires a `decision`;
    the hook always answers exactly `{"decision": "allow"}`, which defers to
    the next hook or the host's default policy, and exits 0. The shell
    wrapper `mycelium-antigravity-pre.sh` prints that itself, whatever the
    Python helper does (crash, wrong output, missing interpreter), and a
    watchdog kills a helper still running after about 1.8 s. It never sends
    `auto_approve`, `deny`, `ask`, `overwrite` or `permissionOverrides`.
  - The helper applies the PostToolUse path's own rules before observing:
    host-profile proof, the exact native conversation directory, an opted-in
    root, a supported tool shape (no App `BypassSandbox` or `IsDaemon`), and
    an active work cycle. A late event never observes. It writes no native
    state. Its call id is `ag-step-<stepIdx>` in the session
    `<conversation>-turn-<user step>`.
  - A command the Pre cannot snapshot but that can still run (an App daemon,
    sandbox bypass or unrecognised argument, an IDE `Cwd` outside the
    project, or a command after its work cycle ended) is journaled as a
    background call, so a later call running beside it is marked overlapping
    instead of being credited with its writes.
  - An App edit whose callback arrived while its step was still running is
    credited by Stop-time recovery. Recovery now also records that edit's
    observation, so its interval no longer expires and leaves every other
    write of the turn `coverage-unproven`. The App's `write_file` and
    `edit_file` change only their one verified path, so the observation
    vouches for every other path. The edited path is hashed only for a
    `write_file` whose file still holds exactly its `Content`. The observer
    checks that digest again on the bytes it hashes. Otherwise (an
    `edit_file`, or a file changed since) the path is recorded as written
    with its bytes unknown (`write-hash-unknown`), never with bytes observed
    at Stop. An interval an earlier Stop already closed is not observed.
    These observations are optional work. They run only in the Stop's last
    root, so no root's recovery waits on them, and within the remaining
    budget. A timed-out observer's process group is killed, so it cannot
    write afterwards.
  - Calls that never get a Post (a denied or failed call) are closed as
    `turn-ended` before Stop finalization. A command still running at the
    final Stop allowance keeps its interval open.
  - `<project>/.mycelium/antigravity-pre-fault` (`crash`, `exit`, `slow`,
    `hang`) or `MYCELIUM_ANTIGRAVITY_PRE_FAULT` makes the helper fail on
    purpose, for the live check that approvals are unchanged.
  - Upgrade: reinstall the package with `tools/antigravity.py install`
    (add `--profile app --destination …` for the App), then start a new
    conversation. No project migration is needed. Older packages keep working
    without observations.
  - The host's documentation does not say how Antigravity treats a failed,
    slow or silent hook. The approval-preservation check in the App audit
    profile must pass on each App version.

- **Maintainer runbook and agent instruction files.**
  - `docs/maintainer-runbook.md` collects the operational knowledge behind
    developing, live-testing, reviewing, merging and releasing Mycelium.
  - Root `AGENTS.md` (imported by `CLAUDE.md`) points agents at it and at the
    `develop` skill.
  - The release gate's next steps now tag the gated commit explicitly
    (`git tag -a ... <sha>`) and include the GitHub release step. A bare
    `git tag` tags whatever the local checkout is on.

### Fixed

- **Antigravity App Stop-time edit observations: five follow-ups from the
  PreToolUse observer.** None of these made a false lineage claim; each lost
  proof or delayed finalization.
  - Recovered edit activity is saved as acknowledged before the optional
    edit observations run, so a Stop killed during them no longer leaves the
    steps `running` and the turn held as uncertain.
  - The Stop-time digest check reads at most its byte limit, even from a file
    that grows after its size check, and gives up early enough to leave
    finalization its reserve and one observation its minimum.
  - A Stop advances `observer_ended_through` (which suppresses later edit
    observations of that work cycle) only after the observer confirmed its
    turn end. After a journal lock timeout, a later valid edit callback still
    closes its open interval.
  - A verified App `write_file` or `edit_file` changes only its one named
    path, so its edit observation (marked `single_path` by the App adapter
    only) now accounts for every provably disjoint path even when its
    PreToolUse never ran and its interval's start is unknown. Unrelated
    writes keep `current-in-record` instead of `coverage-unproven`. It never
    vouches for its own path, a case or Unicode alias of it, an ancestor, or
    a descendant, and the mark is withheld unless the target is, when
    observed, a regular file with no other hard link (an edit through a
    since-removed directory alias, or of a hard-linked file, may have changed
    another path). An edit Post that arrives after its interval already
    expired records its paths with no hash and no `single_path` mark. The lineage index cache is rebuilt once (builder version 5).
  - On a case-insensitive volume, an edit whose target no longer exists at
    observation time (for example an App edit named `OUT.CSV` whose
    `out.csv` was deleted before Stop) makes every spelling of the name
    uncertain, as a deletion already did.

- **Wrong or lost paths in static script reading.** Found by a Codex
  review of the `__file__` change below:
  - A script that assigns `__file__` itself (a notebook-cell habit) lost the
    input it had recorded before. The name now resolves as any module
    constant does when the script rebinds it, unless the script reads it
    before that assignment.
  - A `type=Path` option with string `choices` is declined: argparse
    converts before checking the choices, so it rejects every value.
  - A `type=Path` argparse value or string default kept its raw text, so
    `--run-dir analysis/` with `str(args.run_dir) + ".json"` recorded
    `analysis/.json`. The text is now normalised as `Path()` does, and
    `analysis.json` is recorded.
  - `env -C` (or another wrapper's directory) through a symlink followed by
    `..` was collapsed as text, but the kernel follows the symlink first,
    so a script's `__file__` and relative paths were bound to the wrong
    directory. Such a directory is now declined unless both readings agree
    and every component exists. A glob word, or a second `env -C`, is
    declined too.

- **Stop no longer fails open on a long changed-file list or an unusual file
  name** (`mycelium-stop-check.sh`). Stop built its short file lists (the
  block reason, the registry summary, the fallback handoff and the
  session-end triage) by piping the whole list into `head`, then into
  `basename` or `xargs`. With more path text than a pipe holds (64 KiB on
  macOS; every run failed from about 128 KiB), `head` exited while `printf`
  or `sort` was still writing, and under `pipefail` Stop exited 1 with no
  output. A name starting with `-` did the same when it was the last one
  listed (otherwise it was dropped), and so did a path with a quote or one of
  255 bytes or more in the session-end triage. The host logged a hook
  error and the turn ended: the block that was due was lost, or finalization
  stopped halfway. Nothing reset the work cycle, so every later Stop in that
  session failed the same way. A bulk copy, or a job that writes a few
  thousand outputs into the repository, was enough to start it. The four
  readers now use `mycelium_first_names`, which drains the input, extracts
  basenames as bytes, and escapes invalid UTF-8 before displaying them.
  The session log escapes those bytes in full paths as well.

- **Static stdlib I/O reading resolves paths anchored on `__file__`.**
  Agent-written analysis scripts build every path from the script's own
  location (`Path(__file__).resolve().parents[2] / "data" / ...`). In the
  2026-11-24 live runs this left every run without a runtime observer
  recording `io_detection: unresolved`.
  - `__file__` is now bound to the script's path when Python ran it
    directly (`python path/run.py`) and that path is certain. The word must
    be in normal form (no `.`, `..` or doubled `/`), must name the detected
    script, and no component of the path, working directory included, may
    be a symlink. Otherwise nothing changes.
  - Supported: `Path(__file__)`, `.resolve()`, `.absolute()`, `.parent`,
    `.parents[<literal int>]`, and `os.path.abspath`/`realpath`/`dirname`
    (nested), through module constants, `/`, `os.path.join` and argparse
    defaults.
  - A relative script word is used only through `abspath`, `realpath`,
    `resolve()` or `absolute()` of `__file__` itself, since Python before 3.9
    leaves it relative. With a relative word, a `chdir` anywhere in the
    script leaves `__file__` unbound.
  - `__file__` rebound anywhere, a non-literal or negative `parents` index,
    and `resolve()` after a joined component all stay unresolved. Every
    existing rule of the scan still applies: additive only, the shared work
    budget and deadline, and repository containment.

- **Session accounting no longer reads every untracked file.** SessionStart's
  baseline and Stop's comparison used to SHA-256 the full content of every
  dirty and untracked file. On a repository with about 211,000 untracked
  outputs (9 GB) both hooks ran past their configured hook timeouts, so Stop
  was killed before finalising and repeated the whole scan at the end of
  every turn. `session_file_changes.py` now records
  metadata (mode, size, mtime, ctime, inode) for every path and hashes content
  only for a bounded, deterministic set (changed tracked files first, then files
  changed within two seconds of the snapshot, then the most recently modified
  untracked files; at most 20,000 files and 256 MiB). Stop first verifies the
  content of every path whose ctime or inode moved; a path it cannot verify
  within budget counts as changed, never hidden. It then re-reads the other
  fingerprinted files while its budget lasts (20,000 files and 256 MiB), which
  catches writes that move no timestamp (FAT and exFAT, unflushed shared
  mmap). A same-size rewrite with a restored mtime is detected everywhere on
  ordinary filesystems, because it moves ctime. The cost of keeping that
  guarantee outside the fingerprinted set is that a metadata-only change there
  (an xattr write, a chmod round trip, a macOS provenance re-tag) cannot be
  told apart from such a rewrite and counts as session work, so Stop asks for
  a reflection. For the same reason, a file left unhashed that changed within
  two seconds before the snapshot counts as changed even if the session never
  touches it. A repository whose dirty and untracked files fit the default
  budgets fingerprints every file, so neither case arises there. A write that
  moves no timestamp is detected only within the fingerprinted set. The budgets can be
  set with `MYCELIUM_SNAPSHOT_CONTENT_BUDGET_FILES`,
  `MYCELIUM_SNAPSHOT_CONTENT_BUDGET_BYTES`,
  `MYCELIUM_COLLECT_CONTENT_BUDGET_FILES` and
  `MYCELIUM_COLLECT_CONTENT_BUDGET_BYTES`. Hashing no longer follows a
  symlink or blocks on a FIFO swapped in after the type check. Content reads
  stay within the charged byte count even when a writer appends during hashing.
- Baselines are now `schema_version` 3. Schema 2 baselines from the previous
  runtime are still read, using the session start to decide which unchanged
  files need no read, so open sessions keep their accounting through an
  upgrade. Earlier runtimes reject schema 3 and use their timestamp fallback.
  The `.living/` tree is still read in full, as before.

- **argparse replay models the `parse_args(argv=None)` wrapper.** This is a
  module function returning `parser.parse_args(argv)`, called once as
  `args = parse_args(argv)` (or `parse_args()`) from `main(argv=None)`. The
  main guard calls `main` with no arguments: `main()`, `sys.exit(main())`
  or `raise SystemExit(main())`. `argv` is then provably None, and the
  existing replay rules apply unchanged. Each `argv` is resolved in its own
  function and must not be used anywhere else there. Any other caller, a
  non-None default, a rebound or mutated `argv`, `sys.argv` touched, or a
  second parse call anywhere declines. So does a wrapper body that is not
  straight-line (anything before the final return other than assignments
  and expression statements, or any `return`, `raise`, `yield` or nested
  scope), because it could return another namespace first.

- **Main's static result is never lost.** The scan main already runs goes
  first, unchanged. `__file__` and wrapper resolution run in a second pass,
  with their own path cap, work budget and deadline. That pass adds only
  paths the first did not find. Over any of its bounds it adds nothing, and
  main's records stand.

- **Stop accepts notes recorded in the session's own project subfolder.** One
  repository can hold several projects, each with its own `.living/` (for
  example `<repo>/<project>/.living/`). A session started in such a project
  recorded its learnings and decisions there, and Stop kept blocking ("files
  changed … but .living/ not updated"), because only the repository root's
  `.living/` counted; the agent had to copy the entry into the root's notes to
  finish. Baselines now also record the `.living/` folders on the path from
  the session's folder up to the repository root, and an update to any of them
  satisfies Stop. The session's folder is the working directory the host
  reports in the hook payload (passed to `session_file_changes.py` as
  `--session-dir`, because the Codex dispatcher runs hooks from the repository
  root), plus the hook's own working directory and Claude Code's
  `CLAUDE_PROJECT_DIR`. Notes folders elsewhere in the tree, symlinked
  `.living` folders and folders inside a nested repository do not count. The
  comparison uses the folder list stored in the baseline and requires a
  new or changed subproject artifact. Removing the folder or replacing it
  with a symlink leaves reflection outstanding. The root-only
  `living_files` mapping is unchanged and the
  subfolder state is stored under new keys. Earlier runtimes accept schema 2
  baselines as before and use the existing timestamp fallback for schema 3. Stop's own
  snapshots (the baseline it carries into the next turn, its refresh after a
  notes-only turn, and the work cycle it starts for unrecorded work) use the
  same folder, so subfolder notes keep counting on later turns, and a turn
  that only writes notes in the session's subfolder is not taken for project
  work. So does the work cycle a moved session's Stop starts for changes left
  in the checkout it moved from (#149): notes recorded in the subfolder after
  a move into a linked worktree still satisfy Stop, including after an idle
  move that reopened the session from the dispatcher.

## [0.10.0] - 2026-11-24

### Added

- **A transcript replay for data lineage** (`tools/lineage_replay.py`). It
  feeds every Bash call in a project's Claude Code and Codex transcripts
  through the lineage detector the way the PostToolUse hook does (without
  the observation summary, which transcripts do not record). It counts
  events (analysis events and `data_command` records separately), logged
  skips, and silent misses among data-touching commands, as decided by its
  own reviewable rule. It reports counts only, never command text.
  - **Headline:** only calls with positive evidence of success are
    replayed (a non-error Claude result, or exit 0 in a Codex call's own
    status header). Codex code-mode calls read from source are reported
    apart as unverified.
  - **SNP-tree:** 99.7% of data-touching Claude calls and 100% of Codex
    direct calls now leave an event.
  - **AP1-learning:** 100% of data-touching Claude calls leave an event.
  - The rest leave logged skips, and no silent misses remain under the rule
    (54, 57 and 4 before the fixes below). Most events are `data_command`
    records, which name paths without a direction.

  This meets item 1's acceptance criterion; numbers are in
  `docs/plans/provenance-index.md`.

- **A project-level lineage index** (`skills/core/scripts/lineage_index.py`).
  It answers three questions across sessions: which events read a content
  hash, which call produced it, and whether that write is still current.
  `query --hash`, `--path` and `--event` return:
  - a record verdict: `current-in-record`, `superseded` (naming the
    superseding call), `superseded-unverified`, or `unknown` with reasons;
  - a separate disk check.

  The headline is `current` only when both agree. How it decides:
  - Writes come from observations, one set per call.
  - Order comes only from the observer's call journal, never clocks.
  - A gap the record cannot rule out makes the verdict `unknown`.
  - Readers carry their `hash_origin`, so proven reads are told apart from
    weaker digests.
  - With no observation store at all (Antigravity installs no observer),
    `no-recorded-write` carries the reason `no-observations`.

  The index is a derived, per-checkout cache rebuilt incrementally on query.
  It never runs on the hook path.

- **v2 lineage records.**
  - Every analysis event and data command gets an identity: `event_id`,
    `host`, `host_session_id`, `ts_ns` and `repo_root`.
  - File records get a framed `rel_path` and a `hash_origin`.
  - Manifests carry `schema: mycelium.data_lineage.manifest.v2` and are
    written atomically.
  - Observations (version 2) record their journal position and checkout.
  - A Post against another checkout's Pre snapshot claims nothing.
  - Edit tools (Write, Edit, MultiEdit, NotebookEdit, and Codex apply_patch)
    are now observed by path, with post-edit hashes taken before the call's
    interval closes.

  0.9.7 manifests and observations still load, as v1.

- **Step settings.** Each event has a `step`: the matched stage's own argv,
  interpreter, script arguments, environment assignments, config files and
  literal seeds.
  - Two runs of one script with different arguments are two events.
  - Config files follow per-interpreter operand rules, are hashed under one
    budget per call, and are proven against the Pre snapshot like inputs.
  - A call with more than 64 analysis stages records the first 64 and says
    so.

- **Hash-linked report values.**
  - `register_value(..., source={"path", "locator"})` records the source
    file's repository-relative path, SHA-256 and locator.
  - New `check_report_values.py` flags a number whose source changed
    (`stale-value`), is gone, or is malformed. Unlinked numbers are
    `unchecked-value` warnings.
  - `sync_html_report.py` blocks on stale numbers, and `check_html_report.py
    --manifest` and the TeX gate run the same check.
  - Fragment writes take a sidecar lock, so parallel scripts no longer drop
    entries.
  - The fix for a stale number is to rerun its analysis, never to refresh
    the hash.

- **A standard sample ledger.** `samples.tsv` with a `samples.ledger.json`
  spec (templates in `skills/core/templates/`) names the sample id, group,
  replication nesting and crossed batch variables. The ingest skill writes it.
  `data_contract_check.py --ledger` checks unique ids, nesting, units per
  group (`rows: samples`), each batch against the group (the existing
  `batch_confounding`), and pairing. `--emit-contract` gives analyses a
  starting contract, with its table path relative to `--root`.
  - New check kinds: `unique`, `nesting`, and `batch_estimability`.
    `batch_estimability` blocks when batch columns adjusted for together
    make a contrast level inestimable, even if each passes alone.
  - `unit_of_replication` gains `rows: samples` and `unit_scope` (local
    labels), and `batch_confounding` gains `batch_scope`.
  - `pairing` blocks with fewer than two levels.
  - A ledger pairing may declare its expected levels. When the pairing
    licenses units across groups, it must cover every group present.
  - New check kind `paired_batch`, **generated by `--ledger` only and
    advisory in this release: it warns and never blocks** until proven on
    real ledgers. A hand-written `--contract` may not use it, so v1
    contracts stay portable. A ledger with a pairing and
    batch columns gets one per batch column, plus one for all of them
    together. It tests, exactly, one design: unit (absorbed) + every observed
    group-by-within cell + batch. All advisory checks in a run share one
    budget (about a second); a check that runs out reports it was too large
    to check, and later ones are skipped with a warning. They run in ledger
    mode only: `--emit-contract` leaves them out, so the emitted v1 contract
    replays on readers that predate the kind. It warns when a within-unit
    contrast the pairs estimate is lost to batch: the pairs are split across batches in step with the
    within factor (donor 1 treated in run 1 and control in run 2, donor 2
    treated in run 2 and control in run 3, where `batch_confounding` only
    warns), or missing batch values erase every complete pair. Per-group
    contrasts catch a genotype-by-visit interaction confounded with batch,
    and a group varying inside a unit keeps its main effect. The pairing's
    declared levels choose the tested contrasts; undeclared visits stay in
    the design, since they can identify a batch. With `max_share` (ledger
    contracts set 0.5) it warns when one batch holds one side of the split
    pairs for most units. For a crossover, the group should be the treatment,
    not the sequence. Known gaps: a matched-pair contrast across two groups
    (case matched to control) is not tested, and a missing batch label the
    nesting determines is not filled before rows are dropped.
  - The parent columns in `batch_scope`, and the `batch_scopes` entries of the
    batch columns a check uses, are spelling-checked, so `site1` and `site1 `
    no longer split a batch silently. This warns rather than blocks, so a
    contract that passed before still passes.

- **`skills/core/references/provenance-schema.json`**, one JSON Schema file
  for manifests (v1 and v2), events, data commands, skips, observations, index
  results, report fragments, numbers, findings and the ledger. Tests validate
  real outputs against it, and CI requires the validator.

- **Row and feature access records (item 7).** `record_ids(name, ids,
  axis=row|feature, role=read|used|written|excluded)` in `register_value.py`
  records which cells, samples or genes a step used or dropped. It stores a
  count, a distinct count and a fingerprint of the id set (never the ids) in
  `analysis/<name>/outputs/access.json`. `record_access.R` is the R version;
  it shares the Python implementation through `register_value.py record-ids`.
  The analyze skill recommends it at filter, subset and split steps. Design and
  decisions: `docs/plans/row-feature-access.md`.

- **Stop-time access note (item 7 follow-up).** When a script this session
  wrote a table (.csv, .tsv, .parquet or .h5ad, observed created or
  modified) and no `record_ids` record covers its last run, the accepting
  Stop shows an advisory `ACCESS NOTE` to the user in `systemMessage` (on
  Claude never in `additionalContext`, which would make Claude continue). A
  record covers it when its process started inside that run's window, after
  the previous call ended; a run the observer did not see alone is never
  named. The note never
  appears in a block reason, names a script at a given content once, and
  stays under 1500 bytes. Its helper (`skills/core/scripts/access_note.py`)
  skips foreign `access.json` files, follows no symlinks, reads under file
  count, byte and time budgets, and fails open; the phase that writes it
  cannot fail Stop.

- **Multi-file report sources.** `register_value(..., source=[...])` links a
  number to several files, for example the table and the config that set its
  threshold. The number is stale when any of them changes. Live runs showed
  why: a threshold change left the table byte-identical while changing the
  number.

### Changed

- **Data commands recognize more of what touches data.**
  - A path under `analysis/<name>/output/` (as well as `outputs/`) counts
    as data.
  - A relative path is also judged from where the call reads it: the
    call's directory and each `cd` in command position before it
    (`ls outputs/` in `analysis/x`). This applies only when the resolved
    path, or a glob's directory, exists.
  - A brace word inside one unquoted shell word (`tables/{a,b}.tsv`) is
    judged by its alternatives.
  - These readings only add mentions to the literal scan, and are bounded
    (tracked directory length, distinct alternatives, total expansion
    work). A command over 16 KB gets 0.9.7's rules exactly, `output/`
    included.
  - A stdin-fed interpreter is now labelled in three more cases: it has
    arguments (`python3 - "$F" <<'EOF'`), its only sign of stdin is an
    explicit `-`, or the call's only other run is a Mycelium helper.

  Each of these cases used to leave a data-touching call with no record at
  all.

- **Committed lineage manifests keep only allowlisted words**
  (`text_policy: "allowlist-v1"`). Six review rounds kept finding secrets
  that survived the denylist redaction, which can never cover every shell,
  CLI and language. Manifests under `.living/log/data-lineage/` are
  committed, so at Stop every free-text field of every record they hold now
  keeps only the command word, option and assignment names, short numbers
  (not after a secret-named option), operators, and the record's own paths.
  Everything else becomes `<v>`, and a heredoc body becomes
  `<heredoc: N lines>`. The fields covered are `bash_cmd`, `step.argv`,
  `script_args`, `params`, `env` values, `wrappers`, `script_candidate`,
  lineage warnings, skip details, and the `bash_cmd` of observations.
  `script_source` is no longer committed; `script_sha256`,
  `script_source_bytes` and `script_source_lines` are. A historical event's
  `filters_detected` is dropped from new manifests. Manifests without
  `text_policy` (0.9.7 and earlier) still load. Events recorded before an
  upgrade get the allowlist when they are consolidated into a new manifest.

- **The allowlist is the only text policy.** The blocklist redaction
  (`redact_command` and friends, and `script_sha256_of: "sanitized"`
  digests) is deleted. Stores that outlive a session keep allowlisted text
  too: an observation's `bash_cmd` in `.mycelium/io/obs/`, and the
  accepted and abandoned event archives. Only the event queue, consumed at
  each Stop, holds raw text. A script digest is the plain file digest. The
  extractor parses raw text, except that a secret-named option's value is
  never read as a config path or seed. Old records with a sanitized digest
  still load.

- `filters_detected` is no longer recorded. It held unevaluated regex text
  with false positives, and nothing read it. Historical records keep it.
  Seeds now skip string literals and recognize R `set.seed`.

- The README's Codex install section now says where to approve hooks in the
  desktop app (Settings → Hooks, under From Plugins, or the composer's
  "Review hooks" chip), and to approve only the `mycelium@mycelium` hooks
  (Allow selected, not Allow all, when other hooks are pending). It also says to approve only after the first app start following a
  GitHub-marketplace install or upgrade (observed on Codex 0.169.0): that start
  added `.codex-marketplace-install.json` and voided earlier approval. The
  first-install, project-initialization and update steps now point at that
  four-step flow. It recommends keeping the marketplace on GitHub rather than a local
  checkout, and shows how to switch back. `mycelium:develop` documents the
  candidate-audit recipe that restores the GitHub source, and what a
  GitHub-source install contains beyond the packaged files. `mycelium:core`
  now gives the Codex hook count as eight, not five, in both places. The
  agent-facing approval guidance (`mycelium:core`, the `MYCELIUM.md` template,
  and `init_repo.py`'s Codex message) now also says to approve only after the
  first desktop-app start, in that order. The README's hooks table lists eight
  scripts, adding the missing `mycelium-io-observer.sh` row, and the
  `MYCELIUM.md` template and the core skill's verification table give the
  current hook counts (seven Claude scripts, eight Codex command hooks).

### Fixed

- **A dead lock owner can no longer strand the Stop or session lock for
  five minutes** (`mycelium-hook-lib.sh`). When two hooks both found the
  lock held by a dead process, one could take its reap claim inside the lock
  while the other was halfway through removing it. The first reaper's final
  `rmdir` then failed, the second withdrew because the owner record had
  vanished, and the lock was left empty with a fresh timestamp. Every
  waiter took that for a new owner about to write its record, waited out
  the 300 s age guard, and the hook gave up with exit 3. The reaper now
  renames the dead lock, with its claim still inside, to a private
  tombstone in one atomic `rename(2)` and removes it there, so the lock path
  is always either the dead lock under claim, free, or a successor's lock.
  This affected released versions and showed up as a rare failure of the
  `[dead]` lock-concurrency test under load.

- **Static lineage now resolves standard-library I/O** in Python scripts
  (`extract_data_lineage_event.py`). Previously only pandas-style readers and
  writers were recognised. Now `open(...)` (mode gives the direction),
  `Path.open/read_text/write_text/read_bytes/write_bytes`, and Mycelium's
  `read_source` are resolved too, which covers `csv` readers and writers on
  those handles.

  The resolver is a small single-valued grammar, not an interpreter. A path
  or mode resolves only from:
  - a literal;
  - a module-level name assigned once;
  - `os.path.join`, `Path(...)` or `Path /` of those;
  - a parameter of a function with exactly one call site;
  - an `argparse` option replayed through the real `argparse` with the
    command's literal arguments. The namespace must only ever be read as
    `args.option`.

  Only calls in module code or in functions reachable from it count. A call
  on a branch that may not run is still recorded, as with the reader scan.
  Everything else stays `unresolved`, including:
  - values that differ across call sites;
  - an escaping or mutated namespace;
  - `sys.argv` touched anywhere;
  - argument words that zsh or bash may expand (globs, `~`, a leading `=`,
    `$`, backslashes);
  - `__file__`-relative paths;
  - opens inside a `try` with handlers or a `with` other than plain `open`,
    or in a function called from one;
  - files that import `mock` or `builtins`.

  Plain `r` is an input and `w`, `x` and `a` are outputs. The update modes
  (`r+`, `w+`, `a+`) stay unresolved, because the handle may only read, only
  write, or both.

  The scan only adds to the existing result. The reader/writer scan and
  repository recovery run exactly as before, and the stdlib scan never feeds,
  filters or suppresses them. It adds only paths that:
  - are inside the repository;
  - are not already recorded (compared by full path);
  - are not relative paths in a script that calls `chdir`.

  Parse, walks, resolution, stat and hashing share one 0.4 s deadline and a
  work budget. Sources over 128 KB are not scanned. More than 64 paths, or
  any bound exceeded, means nothing is added. Files are hashed within 128 MB;
  over that, a file is recorded with `sha256: null` and
  `hash_status: "skipped-budget"`.

  On Antigravity App, which installs no I/O observer, stdlib-only analyses
  had recorded `io_detection: "unresolved"` with no producer.

- **The handoff instructions now name the exact five headings Stop accepts.**
  The `SESSION HANDOFF PATH` line that SessionStart injects and rule 10 of
  the `MYCELIUM.md` template asked only for a "five-section handoff", and
  step 10 of the post-action protocol gave loose names ("What worked on",
  "Key decisions", "Blockers") that the validator's whole-line match
  rejects. An agent that had not read the core skill could write five
  sections under its own headings (an Antigravity App run used
  `## 1. Accomplished` … `## 5. Next Steps`). Stop then rejected that
  handoff and published the generic fallback in its place. All three
  instructions now list `## What was worked on`, `## Key decisions made`,
  `## Blockers & surprises`, `## Current state` and `## Next steps` in
  order, and say that a handoff matching no supported heading schema gets
  the fallback (the older `## Current State` / `## What Was Done` schema is
  still accepted). They also say each section needs a line of prose or a
  bullet besides its `###` subheadings (`- None.` when there is nothing to
  report), since a section holding only a subheading counts as empty, and
  that `## Current state` describes the project, not Stop status.

- **Stop now explains a handoff it would replace, once, instead of replacing
  it silently.** When the agent wrote a handoff during the session that
  fails the completeness check, Stop blocks with the handoff's path and its
  problems: missing, duplicated or out-of-order headings, sections with no
  prose or bullet, and Stop-status lines that cleanup removes. The block
  happens once per session transaction. If the retry still fails, or the
  handoff is missing or stale, Stop publishes the generic fallback as
  before. If the check itself errors, Stop also falls back without
  blocking. Complete handoffs, including the older `## Current State` /
  `## What Was Done` schema, are accepted without a block. A leading
  byte-order mark or trailing whitespace on a heading line no longer makes
  a heading count as missing. The check runs before the registry row is
  written, so a blocked attempt never reads as complete. On the Antigravity
  adapter's last allowed Stop, where a block could not reach the agent,
  Stop publishes the fallback at once. The one-time marker is cleared when
  Stop accepts or SessionStart replaces the transaction, and it moves with
  a session adopted into a worktree, so the move does not grant a second
  explanation. A heading inside a closed fenced code block that starts at
  column 0 is an example, not a section. Any handoff the previous check
  accepted is still accepted. After waiting on the registry, Stop reads the
  handoff once and publishes exactly those bytes (or the fallback), so a
  handoff written while Stop waited is kept. A failed late attempt no longer
  replaces `last-session.md` with an unpublished fallback.
  `finalize_handoff.py --diagnose` reports the problems: exit 0 for a
  complete handoff, 3 with a one-line diagnosis, 1 on error. Existing projects pick up the new rule 10 the next time
  `init_repo.py` or migration refreshes their `MYCELIUM.md`.

- **A routine accepted Stop no longer gives Claude another turn.** On
  Claude Code, `additionalContext` on a Stop hook continues the conversation.
  Mycelium used it for the ".living/ updated" confirmation, so every accepted
  Stop with an update made the model reply again (confirmed in a live
  `claude -p` run). That confirmation and the access note are for the user,
  so they now go only to `systemMessage`. (Provenance-gap warnings first
  stayed in `additionalContext`; see the next entry.) Codex output and
  blocked Stops are unchanged.

- **An accepted Stop never continues the conversation.** A live
  `claude -p` run on main showed the cost of the lineage-gap split above:
  - The agent ran Mycelium's helpers with `--help` through a variable chain.
    The detector logged them as `script-unreadable` skips.
  - The accepted Stop sent that LINEAGE GAP through `additionalContext`,
    which on Claude continues the conversation.
  - The extra turn ran a Bash command, which opened a new transaction. That
    transaction's Stop had no handoff of its own, so it published the
    generic fallback over the handoff accepted minutes earlier.

  Every accepted Stop now emits only `systemMessage`, on every host. That
  covers lineage-gap and unrecorded-event warnings as well as the routine
  messages. Its parts are one line apart, because Claude Code shows each
  line as its own "Stop says:" line. When the Stop finalizes a transaction,
  the gap is also written as a `- Lineage gaps:` line in the finalized
  session log's end footer, and a retry replaces that line rather than
  adding another. Handoff publication and block decisions are unchanged.
  Helper chains still report their skips, which now only inform the user.
  No new state files, and existing projects need no migration.

- **A Claude Code background launch no longer claims writes as done.**
  Claude Code runs PostToolUse when a background job starts
  (`run_in_background`, or a command moved to the background with a
  `backgroundTaskId`). The data tracker passed exit 0 for it. A redirection
  or `cp`/`mv` target that already existed was then recorded as the job's
  output, with its old content, while the job was still waiting to run. This
  affected 0.9.7 for data-extension paths too. The tracker now passes no exit
  status for a launch, plus `--background-launch`. A launch records no
  `outputs` at all, including a script's statically inferred outputs, which
  0.9.7 also hashed at launch. Only the host's launch evidence counts; the
  observer's `background` status alone does not (`python3 fit.py && nohup
  true` keeps fit.py's output).

- After `printf -v NAME`, `read`, `readarray`, `mapfile`, `getopts`, or
  `let`, any of which can set `PATH`, a later `cp`/`mv` in the same `&&` list
  no longer counts as proven; the setter's own redirections still do. 0.9.7
  recorded a copy that a `PATH`-shadowed `cp` never made. The attached form
  `printf -vPATH` is not recognized.

- A data command's `step` no longer tokenizes a stage longer than 16 KB.
  `shlex` built a 250 KB quoted argument one character at a time, taking
  seconds on the hook path. Such a stage is recorded as `partial` with
  `reason: "stage-too-long"`, and a named path over 1 KB is not matched
  against a stage's words.

## [0.9.7] - 2026-11-21

### Added

- Data lineage now observes which files each Bash call changed, instead of
  only guessing from script source. A PreToolUse hook
  (`mycelium-io-observer.sh`) takes a stat snapshot of the repository
  (gitignored data included; environments, nested repositories and tooling
  directories excluded); the Bash Post diffs it and writes one observation
  per call to `.mycelium/io/obs/<host>/<session>.ndjson`: created, modified
  and deleted files with before/after SHA-256 (taken only when the file
  provably did not change while it was read), rename candidates, and every
  other tool call that overlapped it. Analysis events and data commands
  carry the `observation_id`; Stop joins the observations into the
  manifest. A hook cannot see reads, so inputs stay inferred, but each
  inferred input is labelled with its source and carries `pre_run_proven`
  when its hash is provably its content at the start of the call. A call
  that changed files with no other lineage record gets an `observed-change`
  data command. What cannot be observed (no PreToolUse, a background job, a
  walk over its time bound, a symlinked data directory) is recorded as such,
  never as "nothing changed".
- The static I/O scan recognises R readers and writers (`read.csv`,
  `readr::read_*`, `fread`, `readRDS`, `read_excel`, `Read10X`, `readMM`,
  `write.csv`, `write_*`, `fwrite`, `saveRDS`, `save`, `ggsave`, graphics
  devices, Arrow) in call form with a literal path, and no longer counts a
  commented-out or quoted call (Python or R) as I/O.

### Fixed

- A Claude Code session working in a linked git worktree (such as the
  desktop app's `.claude/worktrees/<name>/` side sessions) is now judged on
  that worktree. Stop and the Bash post-action hook took the repository root
  from the hook process's directory, which is the main checkout, while the
  other hooks used the session's `cwd`. Stop charged the main checkout's files,
  including another session's uncommitted work, to the session, ignored
  reflection written in the worktree's `.living/`, and blocked until the agent
  wrote into the main checkout. Every hook now uses the session's `cwd`. When
  that repository has no `.living/` (a turn that ended after `cd` into a
  vendored checkout or submodule), Stop, its lineage finalizer and the
  post-action hook take an enclosing opted-in repository only if it already
  holds the session's state, so the worktree keeps the session and its lineage
  manifest, and an unrelated project gains nothing.
  Otherwise they fall back to the process directory. SessionStart also writes a missing `.mycelium/plugin-root` in
  the worktree, so `$(cat .mycelium/plugin-root)` commands work there.
  Existing projects need no migration. (#144)
- On Claude Code, a failed Bash call reached no lineage hook at all: Claude
  sends failures only to `PostToolUseFailure`. The data tracker is now
  registered there too and takes the exit code from the failure's `error`
  text, leaving it unknown (never 0) for an interrupt.
- Stop-time consolidation no longer hashes a recorded file again from its
  current content when the hook already recorded its hash, or recorded why
  there is none.
- The hooks no longer read a command's own printed output as its exit
  status. A command that printed "exit code 0" and then failed (or a Claude
  Code command whose output began "Exit code 7") was recorded with that
  number; only the host's own header or a structured exit field counts now,
  and anything else stays unknown.
- A Claude Code session that starts in the main checkout and then moves into
  a linked worktree (`cd .claude/worktrees/<name>`, or EnterWorktree) now
  keeps one lifecycle transaction. SessionStart had reserved the session log
  and run state in the main checkout, the first work hook in the worktree
  opened a second transaction that Stop finalized, and the main checkout kept
  an untracked stub log, an inflated INDEX count and stale
  `.mycelium/run/<host>/<session_id>/` state in another session's working
  tree. The hook that opens the transaction in the worktree now takes over the
  reservation from the repository's other checkout: it carries the start time
  and any handoff written at the path SessionStart announced, then removes the
  stub log and run state and recounts that checkout's INDEX. A Stop with no
  work in the worktree does the same before it decides. Files that changed in
  the old checkout after the session started (a shell edit records no
  activity) are named in the worktree's Stop and triaged once, and moving back
  carries any reflection still owed rather than erasing it. A reservation
  that already recorded work is left for its own checkout's Stop. Existing
  projects need no migration.
- A post-tool hook that could not take its session's lock (a slow Stop,
  parallel subagent hooks, a loaded machine) no longer drops the edit, read,
  or analysis run silently. It still exits 0 so the tool call is never
  blocked, but it prints a diagnostic on stderr and records the event in
  `mycelium-unrecorded-events.tmp`. For a lost edit or analysis run, Stop
  starts a fresh work cycle and asks for triage with an UNRECORDED WORK note
  instead of accepting work it never saw; an event that fails while Stop
  runs, or after it accepted, is enforced on the retry or the next Stop. A
  lost data-lineage or `.living` read record does not force triage (neither
  is session work when recorded), but Stop reports it as unknown provenance.
  The data tracker no longer also files such an event as a no-transaction
  lineage gap. Claude Code, Codex and Antigravity hooks all share the fix;
  existing projects need no migration. (#137)
- A symlink anywhere under `.living/` or the state directory (for example a
  `node_modules` link left in `.mycelium/run/` by a scratch run), or a
  `.living` that is itself a symlink, no longer turns lifecycle tracking off
  silently. Session start names the link on stderr and, for Claude Code and
  Codex, in a MYCELIUM WARNING in the session context. On the Antigravity App
  and IDE, a refused startup records `last_hook_error` in
  `native-state.json`, the next invocation explains it, and a blocked
  "unresolved outcome" Stop now states its recorded cause (a new
  `uncertain_cause` field, so an unrelated failed command is never blamed).
  A hook left `running` with no recorded error is named too, and a failed
  state save no longer hides the original error.
  `tools/antigravity.py doctor --workspace` dry-runs the same checks startup
  makes (including write-time ones such as a `.mycelium/plugin-root` that
  is not a regular file) and reports the cause instead of raising on a
  symlinked `.living`; it runs its own checkout's check, never code from the
  workspace. Only session start names the path, so other hooks pay no extra
  cost, and every model-facing cause is escaped and length-capped because
  the repository can control it. Removing the link restores tracking; the
  refusal itself is unchanged. The Antigravity adapter, which only reads
  state under `.mycelium/`, now refuses an inherited `MYCELIUM_STATE_DIR`
  with that explanation instead of failing every startup opaquely. (#145)

### Upgrading

- Claude Code: re-run initialization or `$mycelium:core` migration to
  register the new PreToolUse and PostToolUseFailure hooks. Codex: the
  plugin now bundles eight hooks instead of five, so trust them again (from
  the desktop app on Codex 0.169.0) and restart Codex.

## [0.9.6] - 2026-11-20

### Added

- Development previews for the standalone Antigravity App and Antigravity IDE.
  Both package the eleven base Mycelium skills and use native hooks and the
  host's selected model.
- An Antigravity installer with dry runs, file and permission verification,
  atomic replacement, and retained backups. The App profile installs per
  workspace, Git-ignores its package, staging and backup directories, and
  removes the previous generation after a verified update. Hooks run on the
  interpreter selected with `--python`. See the README for installation and
  setup.
- Native App tracking for verified sandboxed commands and supported edits,
  including bounded recovery of missed edit callbacks at Stop, written against
  App 2.31.0 and confirmed in live audits on App 2.32.1 and 2.33.0. Edit
  tracking expects the App's `FileEdit` record type; an edit record of another
  shape is reported to the model and by `doctor --profile app` instead of being
  dropped silently. The App's conversation stores are read through a private
  snapshot, so no App file (including SQLite's `-shm` index) is ever written.
  A command whose provenance cannot be verified, or that is still running when
  the bounded Stop allowance ends, is logged as unverified provenance instead
  of holding Stop.
- **Every Bash call that touches data now leaves a lineage record.** The
  analysis detector records only interpreter runs it can prove, so shell data
  operations (`head`, `zcat`, `awk`, `cut`, `cp`, `mv` on data files) and
  inline reads it rejects (heredoc-fed `python3 - <<'PY'`, `Rscript` in a
  loop) left nothing: 15-37% of data-touching commands in the SNP-tree and
  AP1 transcripts. Each such call now writes one `"kind": "data_command"`
  record with `io_detection: "unresolved"`, the literal data-like paths its
  text names (mentions, without direction), any unproven interpreter runs,
  and `inputs`/`outputs` only where shell syntax proves direction (a
  redirection, or `cp`/`mv`, in a command that exited 0). It never claims an
  analysis ran. Manifests list them in a new `data_commands` key with
  `summary.data_command_count`, apart from `actions`. Replaying the SNP-tree
  and AP1 transcripts, 97.7% of data-touching commands now leave an event or
  a skip (19.6% before). Data commands do not reopen a transaction (the
  reopen above is for analysis runs and project edits), do not open a
  post-action cycle, and are not session work. Without a transaction they
  are parked in `.mycelium/lineage-skips-unowned.ndjson` until that
  session's next Stop, which moves them into its own stream or, without
  one, writes them to a manifest of their own. A stream holding only data
  commands gets a manifest named
  `data-commands-<host>-<host session>-<event id>.json`, never a session
  number an idle turn releases. Older manifests lack the new keys; read
  them as unknown. Existing projects need no migration.

### Fixed

- Antigravity keeps running commands pending until matching terminal evidence
  arrives. It retains each undelivered reminder, delivers one still pending at
  Stop as the Stop reason (or logs it at the final Stop allowance), and
  reconciles accepted Stop receipts when a finalizer response is lost.
- Antigravity hook launchers preserve the selected Python virtual environment.
  Knowledge indexing uses the built-in offline summaries and concept labels.
- Stop-hook source resolution works in macOS system Bash 3.2.
- **Work after an accepted Stop is no longer dropped silently.** Claude Code
  and Codex run Stop after every turn, and an accepted Stop removed the
  session's transaction, so every later turn's analysis, lineage, log prompts,
  and Stop enforcement vanished until the next resume or compaction. An
  SNP-tree Claude session ran about 200 detectable analysis commands and
  recorded one lineage event. Now an analysis or data command, or a project
  edit, from a live host session with no transaction reopens that session's
  transaction through SessionStart's own locked setup, with a fresh session
  log; the accepted turn's log and manifest are never touched. Reads,
  non-analysis commands, and edits under `.living`/`.mycelium` never reopen,
  another root's live state is untouched, and unsafe state still refuses.
  The accepted Stop leaves the next turn a baseline (the idle turn's own, or
  a fresh snapshot after work) and its start time, so the command that
  triggers a reopen, including a commit it makes, still counts as session
  work. A turn whose only work was shell edits is caught at Stop by comparing
  against that baseline. Expect one session log per working turn in long
  interactive sessions, as resumes already produced. Existing projects need
  no migration.
- **Lineage gaps are recorded instead of silent.** When the lineage extractor
  fails or is missing, the detector crashes (it now exits 70 on an internal
  error instead of 1, which meant "not analysis"), or no transaction can be
  opened, the tracker writes a skip record with its reason; records written
  without a transaction are reported by that session's next Stop on every
  path, and the shared file holding them is rewritten atomically. A script
  that is gone by the time the hook runs (`python3 tmp.py && rm tmp.py`) now
  leaves a `script-unreadable` skip instead of nothing. Session skips appear in the manifest's new
  `skipped` list and `summary.skipped_count`, and Stop reports a
  `LINEAGE GAP:` line. Older manifests lack these keys; read them as unknown
  coverage.

## [0.9.5] - 2026-11-16

### Fixed

- **`.living/conventions/ACTIVE_CONVENTIONS.yaml` is valid YAML again (#129).**
  Init seeded the registry as a mapping (`active_conventions: []`), while
  `install_convention.py` appended pack entries as a top-level list. When the
  seed survived init (core packs not found at init time, or projects started
  on older releases), the first pack install left a file `yaml.safe_load`
  rejects. The registry now has one shape everywhere, a bare list with `[]`
  for no packs. Init seeds `[]`, and `install_convention.py` rewrites either
  legacy shape into the list before adding its entry. Reinstalling a pack also
  now replaces only the entry with that exact name (installing `bio` no longer
  removes `bioinformatics`) and keeps a core pack's `core: true` flag. The
  installer edits the file in place, so comments and other entries survive.
  It reads only the shape Mycelium writes (comments, `[]`, and `- key: value`
  entries with two-space `key: value` fields holding one-line scalars) and
  refuses anything else, such as nested blocks, block scalars, anchors, or
  flow lists, before copying the pack, asking for a hand fix. It writes
  atomically and refuses a symlinked registry or conventions directory. When
  PyYAML is installed, every rewrite must also load to the same entries (plus
  the one being installed) or it is refused.
  `migrate_existing_repos.py` gains an idempotent `ACTIVE_CONVENTIONS.yaml
  shape` action. It rewrites only files that still carry the legacy
  `active_conventions:` key, leaves every other file byte-identical, and
  reports a legacy file it cannot repair as `skipped (unrecognized shape; fix
  by hand)`. Run the `$mycelium:core` migration
  to repair an existing project. Nothing in the plugin parsed this file, so
  no behavior changes for projects that skip the migration.

- **Data lineage no longer records a same-named repository file for a path
  the script chooses at run time.** When a script builds a path such as
  `Path(sys.argv[1]) / "input.csv"`, repository recovery used to drop the
  runtime part, find the repository's own `input.csv`, and record (and hash)
  it as an input even though the script read a file elsewhere. Recovery now
  leaves a path unresolved, with the usual dynamic-path warning, when it
  draws on `sys.argv`, `argparse` results, `os.environ`, `os.getenv`,
  `input()`, or `sys.stdin`, directly or through assignments. Paths anchored
  on `__file__` or other static values are still recovered. Existing
  projects need no migration; only new lineage events change.

- **Data lineage no longer records a same-named repository file for a
  directory passed in as a function parameter** (#131). In
  `def load(d): pd.read_csv(d / "input.csv")`, the caller chooses `d`, so
  it can point outside the repository, yet repository recovery matched the
  repository's own `input.csv` and recorded and hashed it as an input.
  Function and lambda parameters, including `self`, `*args`, `**kwargs`,
  and keyword-only parameters, are now treated like command-line values: a
  path built from one, directly or through assignments, stays unresolved
  with the usual dynamic-path warning. A parameter with a static default
  such as `root=ROOT` also stays unresolved, because any caller can
  override it. Static paths elsewhere in the script are still recovered.
  Existing projects need no migration; only new lineage events change.

- **Lineage now records writes chained onto another call.** In
  `pd.read_csv(p / "input.csv").to_csv(p / "result.csv")` or
  `frame.head(n).to_csv(...)`, repository recovery recorded the input but
  dropped the output. A writer method called on a call result or a subscript
  reached the detector as a bare `to_csv` and was rejected like an
  unqualified call. Any writer method called on an object (`to_csv`,
  `to_parquet`, `savefig`, and the rest) now counts as a write, whatever the
  receiver. A bare `to_csv(...)` is still ignored unless an import maps it to
  a known data-I/O package, so a user's own function of that name does not
  invent an output. An unrelated import aliased to a writer's name, such as
  `from helpers import export_table as to_csv`, no longer renames a chained
  `.to_csv(...)` method and hides its write (#132).

## [0.9.4] - 2026-11-15

### Added

- **Agents now warn when Mycelium's hooks are silently skipped.** Current
  Codex releases (seen on CLI 0.167.2 and Desktop 0.169.0-alpha) bind each
  plugin hook approval to a `trusted_content_hash`, a SHA-256 over every file
  in the installed plugin bundle. Every Mycelium upgrade, reinstall, or
  downgrade therefore resets approval, and Codex skips all five hooks with no
  warning inside the task. Older approvals that recorded only `trusted_hash`
  stay valid only for the bundle Codex saw when it first upgraded. The
  managed `### Automated Enforcement` section of generated `MYCELIUM.md` now
  tells the root agent to check its context once, at the start of the task,
  for the `SESSION HANDOFF PATH:` line SessionStart injects and, when it is
  missing, to tell the user before starting work that the hooks are probably
  not running (on Codex: re-trust the `mycelium@mycelium` hooks, restart). It
  does not re-check after compaction, and it notes the identity-free and
  pre-0.7 flat-transaction cases where hooks run without the line. The check
  is host-neutral and also covers Claude Code projects whose hook
  registrations are missing. Re-run `$mycelium:core` migration or
  initialization to add it to existing projects; it changes only that managed
  section.

### Changed

- **Install, update, and trust docs say every upgrade needs hook review
  again, and no longer send users away from the Codex desktop app.** The
  README, the core and develop skills, `init_repo.py`'s install message, and
  the generated guidance now say Codex hook approval follows the installed
  plugin's contents, not a one-time trust step. On Codex 0.169.0 (observed on
  one machine), trusting in the terminal CLI's `/hooks` saved only
  `trusted_hash`, so `/hooks` showed the hooks as active while Codex skipped
  them; only approvals made while the desktop app ran were complete. The docs
  now point to the desktop app, warn that `/hooks` alone is not proof, make
  the app-server `hooks/list` request (`trustStatus` `trusted`) the reliable
  check, and note that launching the desktop app re-copies the plugin from its
  marketplace source, which needs approval again.
- **Hooks decode their payload in one Python process.** Each hook used to
  start a separate `python3` for every payload field it read (`session_id`,
  `cwd`, the command, the exit status), up to seven times per event.
  `mycelium_payload_preload` now runs the same decoder code for all of a
  hook's fields in one interpreter and serves each later read from bash.
  Answers are byte-identical, exit status included; a field whose decoder
  would raise, print a NUL byte, or hit the recursion limit falls back to its
  own interpreter. The PostToolUse activity tracker drops from 15 to 10
  Python starts and the post-action hook from 20 to 13, cutting 17–23% of
  their run time. Payloads over 64 KiB (an Edit of a large file carries the
  whole original) skip the cache and decode as before, because comparing
  them on every read would cost more than it saves.
- **Hooks run their state checks in one Python process per pass.** Shared
  state preparation, private run selection, active-marker and owner-token
  parsing, ownership authorization, and the first lock attempt used to start
  one interpreter each, several times per event. They now run as ordered ops
  in `skills/core/hooks/mycelium_hook_state.py` (started with `-I -S`), which
  keeps each helper's checks, order, variable assignments, and fail-closed
  results; a test runs every scenario against the previous helpers and
  requires identical results. A PostToolUse event validates, takes its
  session lock with one `mkdir(2)`, and revalidates inside the lock in that
  single process; a held lock falls back to the unchanged bash wait-and-reap
  loop and resumes the remaining checks in a new process. Small encoders
  (hook JSON output, the Stop block reason, the branch scalar, plain
  registry cells) skip the interpreter when their output is provably
  byte-identical, and the edit-status and SessionStart cwd decoders join the
  payload preload. Python starts per event: SessionStart 12 to 5, edit
  tracker 11 to 4, analysis post-action 13 to 4, data tracker 9 to 3, read
  tracker 8 to 2, blocked Stop 20 to 8. A marker or owner file holding a NUL
  byte is now refused instead of read with the NUL dropped. A repository
  path that is not valid UTF-8 no longer silently disables the hooks, and an
  active marker naming a log file whose name is not valid UTF-8 is accepted
  in every locale; before, a strict UTF-8 locale such as en_US.UTF-8 (but
  not C or C.UTF-8) made it read as corrupt, so SessionStart and Stop
  removed it.
- **A host that stops reading no longer leaves lifecycle locks held.** Stop
  wrote its block JSON with a shell builtin while holding both locks; a
  closed output pipe killed the hook with SIGPIPE before its EXIT trap could
  release them, so the next lifecycle hook waited out its retry budget.
  Hook output is now written so that a closed pipe fails the write instead.
- **The compatibility test suite runs in parallel.** CI and
  `tools/release_gate.py` run `skills/core/scripts` with pytest-xdist
  (`-n auto --dist worksteal`) when it is installed; every test works in its
  own temporary repository. The release gate loads xdist explicitly with
  `-p xdist`, so `PYTEST_DISABLE_PLUGIN_AUTOLOAD` does not break it, and
  still runs the suite serially where xdist is missing.

- **An R run whose script is uncertain is recorded as such, not as a fake
  inline script.** When shell syntax or `R_BATCH_OPTIONS` may change which
  file `R -f` or `R CMD BATCH` reads, the lineage event used to carry a
  diagnostic sentence in `script_source` and a `script_sha256` of that
  sentence. It now has `script`, `script_source`, and `script_sha256` all
  `null`, a new `script_candidate` field with the file word the command names,
  `io_detection: "unresolved"`, and a warning; the Stop manifest lists it as
  `(unresolved <candidate>)`. Every event now carries `script_candidate`
  (`null` unless unresolved). `R CMD BATCH` no longer simulates
  `R_BATCH_OPTIONS` from prefix assignments, `env -i`/`-u`, `exec -c`, or the
  hook's own environment, which is not the agent shell's: only a literal
  `R_BATCH_OPTIONS=...` assignment on the BATCH command itself is read, any
  other mention leaves the run unresolved, and otherwise the variable is
  ignored. One rule now governs `$`/backtick words in every R form: a
  double-quoted one (`-f "$D/a.R"`) is one unknown word and reading goes on,
  while an unquoted one ends the readable argv, so a script after it is
  unresolved; a computed `-e` value is never recorded as source, and a `$`
  inside single quotes (`R -f 'cost$x.R'`) is literal. The R reader scans only its own simple command, so long scripts of
  `R -e` probes no longer rescan the whole command per match. Which common R
  commands count as analysis runs is unchanged; existing event logs and
  projects need no migration.

### Fixed

- **Inline R one-liners no longer depend on which startup flag was typed.**
  The post-action check exempted only Python `-c`, so `R -e` and
  `R --vanilla -e` opened a bookkeeping cycle, while `R -q -e` and
  `R --vanilla -q -e` looked exempt only because the R `-e` pattern borrowed
  Rscript's long-option-only grammar and could not parse `-q` at all, which
  also hid them from data lineage. The detector now parses R's own startup
  grammar (`-q`, `-s`, ignored short clusters such as `-qs`, separated values
  such as `--encoding ENC`, `--gui TYPE`, and `--max-ppsize N`, `--args`, `-d`),
  checked against R 4.6, and the
  post-action check exempts every inline form (`python -c`, `R -e`,
  `Rscript -e`) while lineage still records them, including `Rscript -e`,
  which was previously not detected at all. Script runs `R -f script.R`,
  `R --file=script.R`, and `R CMD BATCH script.R` (including
  `R --vanilla CMD BATCH`, `R CMD BATCH --args`, and `R CMD BATCH --`) are now
  detected and open the post-action cycle like `Rscript script.R`. R honors
  `--help`/`--version`/`--print-home`/`RHOME`/`CMD` and `-d`/`--debugger`
  anywhere before `--args`, so `R -e … --version`, `R -f script.R --help`, and
  `R -f script.R RHOME` no longer count as executions, and neither do
  `R CMD BATCH --print-home` or `Rscript --args -e …`; a forwarded
  `R CMD BATCH --args …` (including the quoted `"--args x=1"` idiom) still
  runs the script. When file options repeat, or BATCH forwards `--file=`,
  lineage records the script R actually reads. Lineage records every
  `-e` expression of a multi-expression R or Rscript one-liner, not just the
  first. A trailing shell comment containing a parenthesis or apostrophe no
  longer hides an R run, and neither does a redirection target the scan
  cannot read (`R -f script.R > run_$(date +%s).log`). A run of backslashes
  in a command no longer makes the shell-word regex backtrack exponentially
  and stall the hook. The
  planning guide now lists `R -e '...'` among its read-only probes. Existing
  projects need no migration.
- **The lineage hook scans each command in linear time.** The detector runs on
  every shell command the agent executes, and hooks.json sets no timeout, but
  several of its scans were quadratic in the command length. Every interpreter
  and runner pattern re-walked a run of quoted words from each start position
  (`R -f a.R --args` followed by 5,000 `"$x"` words took about 58 s), and
  every candidate match re-tokenized the whole command before it to prove it
  ran and find its working directory (800 `R -q -e` lines took several
  seconds; a 1,000-command `&&` chain took about 16 s). The patterns now skip
  start positions that provably cannot match, and the prefix proofs resume
  from cached checkpoints after each shell operator, so those inputs take well
  under a second. Two patterns also backtracked within a single match:
  `jupyter nbconvert` options of the `--output=x` form matched two option
  forms, doubling the work per option (16 options took about 31 s), and
  `R CMD BATCH` followed by escaped blanks (`a\ a\ ...`) took about 10 s at
  40,000 characters. Both are now linear. A `cd` or `env -C` target
  containing a NUL byte no longer crashes the hook. Which commands are
  detected, and with which scripts, sources, and working directories, is
  unchanged: a differential fuzz of 32,000 generated commands against the
  previous detector showed no differences. Existing projects need no
  migration.
- **Stop names a destroyed session-log header instead of hiding it in a
  sidecar file.** When an agent rewrote the hook-owned session log
  (`.living/log/<date>-<nnn>-<project>.md`) with a whole-file write, the YAML
  frontmatter Stop finalizes was lost and Stop blocked with "inspect the helper
  installation", leaving the real cause only in
  `.living/log/.finalize_session_log.err`. `finalize_session_log.py` now exits
  with status 3 and a one-line cause for a missing or malformed header, and the
  Stop block says which log lost its YAML frontmatter, why, and how to repair
  it: restore the header block (`session_id`, `project`, `branch`, `started`,
  `ended`, `duration_minutes`, `files_changed`) or append to the log instead of
  rewriting it. Retrying Stop after restoring the header finalizes normally and
  keeps the agent's entries. Other finalization failures keep their existing
  message. Stop does not rebuild a lost header itself: the original values
  (branch at start, session id) cannot all be recovered reliably, and a silent
  repair would also hide that earlier log entries were overwritten.
- **Session-log guidance says the log is append-only.** The post-action
  `SESSION LOG UPDATE` directive, the core skill's post-action protocol, and
  the `MYCELIUM.md` template now say "append to it; never rewrite it (Stop
  needs its header)", and the stale-log SessionStart notice asks for an
  appended summary rather than an edit. Existing projects pick up the directive
  and the Stop message from the plugin with no migration. An existing
  `MYCELIUM.md` keeps its current post-action wording, because re-running init
  refreshes only its managed Automated Enforcement section and session-summary
  line; new projects get the new line.

## [0.9.3] - 2026-11-07

### Added

- **A planning discussion before an analysis runs.** `analyze` now asks once,
  before the first run of a new analysis, whether the user wants a short
  planning discussion. It's at most 5 questions, one at a time, each with the
  evidence found and a recommended answer, and it ends in a plan the user
  confirms before anything runs. Yes is the default. A skip goes straight to the
  analysis with no more questions, though the agent still shows a short plan:
  choices the request already stated stay attributed to the user, and the
  rest become labelled defaults with the riskiest one flagged. Every choice in the plan
  names its source (`repo: <path>`, `default: <reason>`, or the user), and every
  fact carries a tag saying whether the user stated it, the agent read it in a
  named file, or the agent assumed it. Planning stays read-only. Its probes are
  limited to forms Mycelium's hooks treat as reads (`head`, `python3 -c`,
  `Rscript -e`, stdin heredocs), never a repository script or `R -e`, so a
  planning session never makes Stop demand bookkeeping; a test runs the
  documented probes through the real hooks to prove it. The analysis documentation template gains a `## Plan`
  section whose `**Planning**:` line records whether the discussion happened or
  was skipped, so follow-up runs of the same analysis are not asked again. Two
  coverage lists ship with it under `skills/analyze/references/`: the decisions
  a plan must settle before a run, and the planning mistakes a plan must guard
  against. Guards cite only checks mycelium ships (`data-contract-check` kinds,
  `scilintr` rules, `register_value` with `scitexlintr`), and each citation is
  marked partial and names the part it covers, since none of them sees what the
  analysis actually did. Everything else is a manual step or a
  `$mycelium:review` item. The data
  contract check now takes its values from the confirmed plan and runs whether
  or not the user planned. Adapted from the `grill` skill in
  [mycelium-extra](https://github.com/mdmanurung/mycelium-extra) by Mikhael
  Manurung (MIT, issue #91).

### Fixed

- **Concurrent session starts no longer share one session log on Ubuntu
  26.04.** Mycelium's SessionStart/Stop lifecycle locks relied on `mkdir`
  failing for every contender but one. On Ubuntu 26.04, `/usr/bin/mkdir` is
  uutils coreutils 0.10.0, which exits 0 without `-p` when it loses a
  creation race and the directory exists afterwards. Two root tasks starting
  together could then both hold the repository lock, allocate the same
  `.living/log/<date>-NNN-<project>.md`, and overwrite each other's log; two
  stale-lock reapers could both claim one lock. Lock acquisition and reap
  claims now create their directory through the `mkdir(2)` system call
  directly (`mycelium_mkdir_exclusive`), independent of which coreutils is
  installed. The on-disk lock layout is unchanged, so existing projects need
  no migration.

## [0.9.2] - 2026-10-17

### Added

- **A final prose pass for every report.** The `report-generator` pack adds
  Phase 6.5: after the Phase 4–6 reviewer patches and before the Phase 7 gate,
  a blind sub-agent reads the whole report against a new catalogue of
  mannered-prose and AI-writing tics (`references/prose-tics.md`: stock
  intensifiers, rhetorical reversals, dash rhythm and cadence triplets, grand
  flourishes, emphasis boosters, hedging stacks, throat-clearing and recap
  sentences, elegant variation, concept-as-subject nominalizations, and
  colon-headline sentences, each with before/after pairs) and returns
  replacement sentences, or `DELETE` for a sentence with no content. The pass
  edits wording only and adds nothing: numbers, value wrappers, references,
  caveats, and claim strength are unchanged, words that make a claim
  ("novel", "robust", "key") are left to the reviewers who can check them, and
  the orchestrator reverts any edit that changes a value wrapper, numeric
  token, or cross-reference before the gate runs. In the HTML format it runs
  again over the slide deck before the Phase 9d gate.

### Changed

- **The report skill builds exposition from examples to abstractions.** A new
  Phase 2 drafting rule in the `report-generator` pack: before an aggregate
  figure or statistic is first presented in the body, show a concrete record
  from the data, with its identifier, as a short worked-example table, and
  name it in the figure's caption, so a reader knows what kind of record each
  mark is. Abstractions build up from one example to a small labeled set, the
  full distribution, and then any model or fit; the abstract and conclusions
  are exempt. Each example is chosen by a stated, reproducible rule ("the
  median cell", "the top three by degree", or a seeded draw that names its
  population and sampler), registered as the manifest entry's
  `selection_rule`, and never hand-picked to flatter the result. The Phase 3
  worked-example gate checks the anchoring, the Phase 5 framing reviewer flags
  any aggregate figure whose marks have no prior example, and the Phase 6
  re-verify recomputes each `selection_rule` against the provenance file to
  confirm it picks the registered record.
- **The report skill draws competing hypotheses side by side.** The
  `report-generator` pack asks for a schematic when a section explains a
  complex concept, a multi-step analysis, or a choice between competing
  hypotheses. For a test that discriminates between explanations, one figure
  holds a panel per hypothesis, each with a sketch of the mechanism and the
  data pattern it predicts, so the reader can see which panel the result
  matches. The rule sits with the structured Results "Discrimination"
  paragraph and the narrative "under the alternative" sentence in the section
  guide, uses the HTML `data-sci-diagram` figure (or TikZ, or a schematic
  exported as PDF and registered, in TeX), and requires plain-word hypothesis
  labels and no unregistered numbers in diagram text. The Phase 5 framing
  reviewer, which now receives exported schematic images, flags a section that
  weighs competing hypotheses without a diagram or an explicit statement of
  what each predicts. The QC checklist's structured-Results line now lists the
  Discrimination header it had omitted.

The `report-generator` pack is now version 0.5.2. Refresh an installed pack
with `python skills/core/scripts/install_convention.py --name report-generator`.

## [0.9.1] - 2026-10-14

### Added

- **Decision supersession fields.** The decision template
  (`skills/core/templates/decision-log-entry.md`) adds `Status` (`active`,
  `provisional`, `held`, `shelved`, `rejected`), `Supersedes`, `Scope`,
  `Revisit when`, and `Resolved-by`. `Supersedes` cites earlier entries by date
  and exact heading title, never by a positional `D-N` ID, and older entries are
  never edited to mark them replaced. A new `decision-status` mode in core,
  with its rules in `skills/core/references/decision-status.md`, settles which
  of several entries on one choice binds a task. Explicit supersession wins,
  then a matching scope. Next, entries that agree bind together: a
  `rejected`, `shelved`, or `held` entry about a different option leaves the
  active choice binding. Anything else is contested and goes to the user, at
  most three questions per session. The newest entry never wins by recency
  alone. A confirmed answer is appended as a `Resolution:` entry. Core's
  post-action step, the post-action directive, and the `decisions.md` header
  written by `init` now point at the fields. Existing logs need no migration:
  an entry without `Status` reads as `unknown`. Adapted from
  [mycelium-extra](https://github.com/mdmanurung/mycelium-extra) by Mikhael
  Manurung (MIT, issue #91).

- **`recall_lessons.py --term`, and no silent cap.** `--term <text>`
  (repeatable) matches a case-insensitive literal in an entry's heading or
  body, so untagged entries can be found. `--max 0` returns every match. When
  the default cap of 20 cuts a result, a note on stderr says how many matches
  were shown. `--count-only` now reports the uncapped total; it used to count
  after the cap and so never reported more than 20. `--follow` also returns
  every later entry that cites a returned entry by heading title (as a
  `**Supersedes**:` line does), repeatedly. A successor that names only the
  new method still comes back with the old one.
  - The decision-status guide fetches a thread with `--max 0 --follow`, by tag
    and by `--term`.
  - It also runs a third lookup for relationship wording ("supersedes the
    entry above") that names no title.
  - Together these mean the resolution rules see the whole thread.

- **Locked decisions and dead ends in the session handoff.** The handoff
  template now ends "Key decisions made" with a `### Locked decisions`
  subsection (choices the next session must not reopen without new evidence
  or the user's agreement, cited by `.living/decisions.md` date and exact
  heading) and "Blockers & surprises" with a `### Dead ends — do not redo`
  subsection (approaches tried and abandoned, with the reason). The five
  required `##` headings are unchanged, so existing handoffs and projects keep
  working with no migration. Stop's completeness check no longer counts a
  subheading as section content: a section that holds only subheadings is
  treated as empty and gets the complete fallback. Adapted from the `handoff`
  skill in [mycelium-extra](https://github.com/mdmanurung/mycelium-extra) by
  Mikhael Manurung (MIT, issue #91).

## [0.9.0] - 2026-10-14

### Added

- **`harden` skill.** `/mycelium:harden` (`$mycelium:harden` on Codex) takes
  one learning that is still `ambient-awareness` but names a concrete
  `structural_mitigation_candidate`, writes that check as a test in the
  repository's own test setup, shows it failing when the problem is present
  (bad-data fixture for a data check, the unmitigated implementation for a
  code check) and passing on the current code, and after the user confirms
  marks the learning `structural` with a `Shipped:` note. It never edits
  analysis code. Core's post-action guidance no longer tells agents to mark a
  learning `structural` when the test is only a candidate. How to set
  `mitigation_type` is now stated once, as a rule in the learning template
  (structural if a shipped check enforces the learning, otherwise convention
  if a `.living/conventions.md` entry covers it, otherwise ambient-awareness),
  and core, the skill-generation guide, the post-action directive, and harden
  defer to it; every instruction that writes a learning or adds a convention
  (the post-action directive, core's post-action steps, the generated
  `MYCELIUM.md`, and the transfer skill) now applies it, so learnings logged
  or transferred through the normal path carry `mitigation_type` and
  `structural_mitigation_candidate` and can be hardened. A transferred
  learning's type comes from the target's own enforcement.
  `validate_structure.py` now warns about learnings without a valid
  `mitigation_type` (a warning, since older repositories predate the field),
  so an untyped entry is caught however it was written. Adapted from
  [mycelium-extra](https://github.com/mdmanurung/mycelium-extra) by Mikhael
  Manurung (MIT, issue #91).

- **Data contract check before an analysis runs.** `analyze` has a new
  preflight step. Before the first run, the agent writes down what the analysis
  assumes about its sample table in `analysis/<name>/data_contract.json`. The
  assumptions covered are required columns, cohort levels and row counts, one
  row per unit of replication, pairing across timepoints, and batch versus
  contrast nesting. `skills/core/scripts/data_contract_check.py` then checks
  them against the CSV, TSV, or `.h5ad` `obs` table. Each failure is reported
  with its expected value, observed value, and evidence, and a blocking failure
  stops the analysis until the user decides. The contract is never loosened to
  make it pass without the user's agreement. The checker is read-only and needs
  only the standard library (h5py is optional, for `.h5ad`). It runs as a
  managed utility, so it opens no post-action cycle. Guide:
  `skills/core/references/data-contract-check.md`. Adapted from
  [mycelium-extra](https://github.com/mdmanurung/mycelium-extra) by Mikhael
  Manurung (MIT, issue #91). The port also hardens the checker:
  - A malformed contract is a usage error rather than a traceback or a silent
    pass. Examples: `"units_may_span_groups": "false"` (which upstream treated
    as true), a bare string for `columns`, a fractional `min_rows`, and
    `levels` without a `column`.
  - Duplicate header names and rows wider than the header now block, where
    upstream silently read the wrong column or shifted values.
  - Unsupported file formats, and text that is not valid UTF-8, are a gap
    rather than being parsed leniently.
  - Lines that cannot be parsed (an unclosed quote swallowed every later
    row), IDs that differ only in surrounding whitespace, misspelled or
    repeated contract keys, and `N/A`/`#N/A` read as values are now caught.
  - Each fact is derived from the rows complete in exactly the columns it
    needs. A row missing one key no longer hides the group, unit, or level
    its other keys reveal; upstream let several such cases pass. Examples:
    a group with no identified unit, a unit seen at no timepoint, a
    timepoint or contrast level seen only on incomplete rows, and missing
    cohort values counted toward `min_rows`.
  - Contrast levels that split into groups sharing no batch now block, not
    only single isolated levels.

### Fixed

- **One registry row per session.** The post-action directive asked the agent
  to "update the current session row" in `LOG_REGISTRY.md` without naming
  the session ID; an agent that guessed one left a second row once Stop wrote
  the canonical row (seen in the 0.8.2 Codex lifecycle audit). The directive
  now names the exact Session ID and a ready-to-run upsert command, or tells
  the agent to leave the registry to Stop when no ID is known. Stop also folds
  any row that links this session's log under another ID into the canonical
  row, keeping its authored Summary, Key Outputs, and Tags
  (`upsert_registry_row.py --log-link`).
- **Findings topic metadata comes only from leading frontmatter.**
  `crystallize_findings.py` treated the first `---` line anywhere in a topic
  file as the start of frontmatter, so in a file without frontmatter a
  horizontal rule or a fenced `---` example let later `topic:`,
  `description:`, `status:`, or `last_updated:` lines overwrite the topic's
  INDEX.md metadata. Frontmatter now opens only on line 1 and only when a
  later `---` closes it, matching the knowledge-map entry parser.
- **No lost edit events under parallel subagents.** When many edit hooks for
  one session queued on its lock, a waiter could catch the lock in the gap
  between one owner leaving and the next arriving, read the missing timestamp
  as an ancient lock, and leave a reap claim in the new owner's lock. The new
  owner's release then failed and left an empty lock behind, and every hook
  still waiting gave up and silently dropped its file from the session's
  activity list. A missing timestamp no longer counts as age, and release now
  waits out a transient claim instead of leaving the lock behind.
- **Fenced example headings are no longer counted as entries.** An entry that
  documents the entry format inside a code fence (```` ```markdown ````
  followed by `### [2026-10-03] Title`) was counted as a real entry. That
  inflated `.living/INDEX.md` counts and the SessionStart `MYCELIUM SUMMARY`,
  shifted every later `L-`/`D-` ID, added fake records to `detect_recurrence`
  clusters, cut `recall_lessons` entry text off at the example, and split
  knowledge-map entries at it. Every entry parser now skips fenced lines
  through the shared CommonMark fence tracker (`markdown_fences.mark_fenced`),
  as `validate_structure` already did. Tags lines and `## F-` finding
  headings inside fences are ignored too. Existing projects need no
  migration; the next index refresh corrects the counts. An entry ID can
  shift down where a fenced example used to sit before it.
- **Findings crystallization ignores fenced example findings.** A topic file
  that showed the finding format in a code fence (`## F-999 Example` with
  `**Status:** robust`) produced a fake row in `FINDINGS_REGISTRY.md`, raised
  the topic's strongest status in the cross-project `INDEX.md`, and cut the
  real finding's section short at the example. `crystallize_findings.py` now
  reads finding headings, `**Claim:**`/`**Status:**`/`**Implications:**`/
  `**Tags:**` fields, Evidence Ledger rows, and Open Questions only outside
  fences. Fenced lines still count as part of the finding's body. A registry
  whose only rows came from fenced examples is rewritten with an empty table
  rather than left stale, and a fence that never closes is reported on stderr
  with its file and line, because every finding after it is skipped. The next
  crystallization run corrects existing indexes, and no migration is needed.
- **No phantom "KNOWLEDGE AUDIT DUE (497753h since last)".** SessionStart
  read every line of `~/.mycelium/knowledge/.last-audit`, so a stamp an agent
  wrote as two lines (timestamp, then `daily-audit`) failed validation, fell
  back to epoch 0, and requested a global audit in every session. The hook now
  reads only the first token of line 1. A stamp that is not an integer, or is
  more than five minutes in the future, makes the audit due with the reason
  stated (`timestamp unreadable` / `timestamp is in the future`) instead of a
  computed epoch-0 age; previously a future stamp suppressed audits
  indefinitely. The audit directive now gives a one-line `printf` command for
  rewriting the stamp, and names the knowledge directory the hook actually
  reads (honoring `MYCELIUM_KNOWLEDGE_DIR`) instead of `~/.mycelium/knowledge`.
  An unreadable stamp file is reported as due rather than aborting
  SessionStart. The knowledge-transfer `.last-run` check gets the same
  treatment and now parses its `...Z` stamp as UTC, where it was read as local
  time (a 26h-old run read as 18h on US Pacific time), and rejects impossible
  dates such as `2026-02-31` on macOS as it already did on Linux.
- **Python 3.10 works again.** `init_repo.py` failed at import, and the
  data-lineage Stop hook's status write raised `AttributeError`, because both
  used `datetime.UTC`, which exists only from Python 3.11. Both now use
  `datetime.timezone.utc`, matching the 3.10 floor in `CONTRIBUTING.md`, and
  a sweep test keeps shipped code off the 3.11-only alias.

## [0.8.2] - 2026-10-11

### Fixed

- **Pipeline runs now trigger the post-action protocol.** The execution
  detector recognised only Python, R, and Jupyter, so an analysis run through
  `bash run.sh`, `./run.sh`, `snakemake`, `sbatch`, or `nextflow run` opened no
  bookkeeping cycle and left no lineage. These runners are now detected with
  the same command-position and control-flow proofs as interpreters, and their
  entry point (shell script, Snakefile, job script, `main.nf`) is recorded as
  the lineage event's script, resolved by each runner's own rules
  (`snakemake --directory`, `sbatch --chdir` and `#SBATCH` headers); a run
  directory set by a Snakemake profile or a shell expansion is left
  unresolved rather than guessed. Dry runs and other
  non-executing modes, including value-selected ones such as `snakemake
  --executor dryrun` and `bash -o noexec`, are ignored. Thanks to Mikhael Manurung, whose
  [mycelium-extra](https://github.com/mdmanurung/mycelium-extra) documented
  the gap (issue #91).

## [0.8.1] - 2026-10-02

### Added

- **Linter version preflight.** `skills/core/scripts/check_linter_versions.py`
  reports the installed `scilintr` / `scitexlintr`, the latest release on
  PyPI, and whether an update is available, and enforces a minimum
  (`"scitexlintr>=0.2"`). It never installs or upgrades anything: the report
  and analyze skills now run it once per report or session, tell the user when a newer
  release exists, and upgrade only with the user's agreement, between reports
  rather than mid-report, because a newer linter can add rules and change
  what passes. An unreachable index (offline, HPC nodes) is reported as
  "latest unknown" and never fails the check. It checks the command the
  skills actually run: a package importable here but missing from `PATH`
  fails, a version is read from the command's own environment rather than
  the checking interpreter's, and a pre-release (`0.2.0rc1`) sorts below
  its final release. R projects check the CRAN `scilintr` with
  `packageVersion()` and an `old.packages()` lookup instead.
- **Reports record the linter version that certified them.** Phase 7 runs
  `check_linter_versions.py --record .manifest.json "scitexlintr>=0.2"`,
  which writes the installed version into the manifest's `linters` object.
  The compile log and QC checklist (both formats) now include it.
  Report-generator pack 0.5.1.

## [0.8.0] - 2026-10-01

### Added

- **HTML report + companion slides, a second output format for the report
  skill.** The planning brief gains an output-format question (LaTeX PDF by
  default, or HTML + slides). The HTML format produces one self-contained file
  holding the long-form report and a 10–20 slide deck derived from it: every
  slide title after the title slide is a single declarative sentence making one
  point; keyboard, click, and swipe navigation; fullscreen; a progress bar that
  jumps to any slide; `#slides/N` deep links; and Esc (or leaving fullscreen)
  returns to the report section the current slide summarizes. It runs the same
  phases and blind reviewers as the PDF format, the same scitexlintr drift gate
  (value spans, sha256-checked inline figures, fingerprinted interactive data),
  and a new Phase 9: a ghost deck of sentence titles, a blind storyline review
  of those titles alone, then the slides. Interactive time-series figures
  (scrubber, Play, readout, data table) are available for when time is the axis
  of the argument, drawn only from manifest-registered data. The
  `report-generator` pack is now version 0.5.0 and adds `html-conventions.md`,
  `assets/report-template.html`, and a complete synthetic worked example
  (`assets/html-example/`) that passes every gate.
- `skills/core/scripts/sync_html_report.py` inlines registered figures (SVG
  with namespaced ids; PNG/JPEG as data URIs; PDF via `pdftocairo`, rasterized
  when its SVG would exceed 2 MB) and interactive data (JSON, CSV, TSV) from the
  manifest, refusing any file whose sha256 disagrees with it and writing nothing
  on any failure.
- `skills/core/scripts/check_html_report.py` gates placeholders,
  self-containment, the shared runtime, and the slide rules (count, title slide,
  sentence-shaped titles, resolvable `data-source` and `data-fig-ref`, one
  figure per slide), warns on wordy slides, duplicate titles, and files over
  15 MB, and reports the main-text word count used for the shape budget.
- The CI Ubuntu job installs Playwright, Chromium, and poppler so the template's
  browser tests and the PDF-inlining tests run there; both skip where absent.
- The deck runtime: Back closes the deck (one history entry per
  presentation); Esc, F, and Enter behave correctly while a slider, button,
  or link has focus, and a touch drag on a slider never turns the slide;
  focus returns to the report section on close; interactive figures have a
  stop/reset lifecycle, so Play stops when the slide or deck closes and
  print shows each figure's default state; printing while presenting gives
  exactly one slide per page; the time series handles descending x,
  missing or non-numeric values, and a `y_min` above the data.
- The time series takes long-format data (`data-long="x,group,value"`) and
  a log y-axis (`data-y-scale="log"`); registered tables round to
  significant figures (`data-sig`), with scientific notation for very small
  or large values; worked-example tables render from the manifest's rows
  (`data-sci-worked`); wide-table captions stay in view.
- SVG id renaming has one contract (`test_svg_rename_contract.py`) that
  both implementations — sync's inlining and the runtime's slide copies —
  must meet: references resolve and `#hex` colors are never renamed.

### Changed

- The HTML format requires scitexlintr 0.2.0 or later (its HTML frontend).
  Existing projects are unaffected until they choose `format: html`; refresh the
  installed pack with
  `python skills/core/scripts/install_convention.py --name report-generator`
  to pick up 0.5.0.

### Fixed

- **The Stop hook parses on bash 4.2** (#86). A `case` inside a command
  substitution in `mycelium-stop-check.sh` used the bare-pattern form, which
  bash 4.2 — the system bash on RHEL/CentOS 7, still common on HPC login
  nodes — rejects as a syntax error. A Stop hook that fails to parse exits
  2, which blocks every stop, so the agent was sent back to work on every
  turn. The patterns now use the POSIX leading-parenthesis form, which every
  bash parses; behavior is unchanged.

## [0.7.2] - 2026-09-03

### Changed

- **The report skill enforces two standing prose rules: no mannered prose, and
  concrete subjects over ideas/concepts.** Mannered prose (stock intensifiers,
  rhetorical reversals, grand flourishes, elegant variation) is banned, and as a
  general — but not exact — rule sentences take a concrete subject (we, the
  cells, the model, the data) rather than a nominalized idea ("the observation
  that...", "this finding demonstrates..."). Both rules are stated at draft
  time (Phase 2 voice guidance, the section guide's General Writing Principles,
  and two new before/after pairs in its "Read it aloud" block) and re-checked
  blind by the Phase 5 framing-critique sub-agent. The core fallback
  `writing-conventions.md` Style Guide carries the same two rules for
  repositories without the report-generator pack.
- **The report skill detects a stale installed convention pack.** The
  `report-generator` pack carrying these rules is version 0.4.1, but plugin
  upgrades refresh only the bundled `network/` tree — never the copy a
  repository installed into `.living/conventions/` — so an existing repository
  would keep drafting under the old pack. The report skill's routing step now
  compares the installed pack's `CONVENTION_PACK.yaml` version against the
  bundled one and, when the bundled pack is newer, offers the refresh
  (`python skills/core/scripts/install_convention.py --name report-generator`,
  which replaces the installed copy in place). Existing repositories should
  run that refresh once after upgrading to pick up the new rules.

## [0.7.1] - 2026-08-28

### Fixed

- **INDEX.md topic keywords no longer delete bracketed text from titles.**
  `_extract_keywords` documents `[YYYY-MM-DD]` and `[domain-tag]` as *prefixes*,
  but matched them anywhere in a heading, so bracketed text belonging to the
  title was deleted: a real entry reading ``— `[2,2]` is structural`` reached the
  "Key topics" column as ``— `` is structural``. Both forms are now stripped only
  as leading prefixes, and a domain tag must be a single token, so a heading that
  opens with `[2,2]` keeps it. Entry titles themselves were never affected —
  `collect_entries` uses `split_entry_date_and_title` — so "Most recent" and
  `recall_lessons` output were always correct.

### Changed

- **The develop skill documents the release ordering and its traps.** A new
  "Release, in this order" step spells out merge → refresh-and-hash-verify the
  install → host audits → gate from a clean clone → tag, because each step is
  only meaningful after the previous one. Two regression patterns were added:
  the Claude plugin cache is keyed on the version string, so content changed
  under an unchanged version is served stale and `marketplace update` does not
  refresh it (pattern 1 and 34); and a pull request stacked on a branch that is
  about to merge blocks the base-branch deletion that would retarget it, so the
  child silently merges into an already-merged base (pattern 35).

## [0.7.0] - 2026-08-27

### Fixed

- **Knowledge entries written at `##` no longer vanish from `INDEX.md`
  silently.** Every parser in `generate_index.py` reads `learnings.md` and
  `decisions.md` entries off a literal `###` prefix, but three shipped
  guidance paths still dictated `##`, so conforming entries were indexed as
  "0 entries" with no error raised anywhere: the post-action hook's LEARNINGS
  directive (the primary capture path, firing after every analysis run), the
  `transfer` skill's auto-append template, and the five worked examples in
  `skill-generation-guide.md`. All now specify `###`, matching the entry
  templates and the parsers ([#76]).

- **Entry titles no longer lose dates that belong to the title.** An entry
  heading leads with its date, but `collect_entries` stripped *every* date in
  the heading, so `### [2026-04-02] Cohort 2026-01-01 to 2026-02-01 mislabeled`
  was indexed as `Cohort  to  mislabeled`. Those mangled titles went straight
  into `.living/INDEX.md` and `recall_lessons` output. Only the leading date is
  now treated as metadata, via a shared `split_entry_date_and_title` that
  `detect_recurrence.py` uses too so the two cannot drift. An entry with no
  leading date is reported as undated rather than borrowing a date from its own
  prose, which `recall_lessons --since` and "Most recent" would otherwise have
  trusted.
- **"Most recent" no longer starves the smaller knowledge log.** The same-date
  tie-break compared numeric ID suffixes across two independent per-file
  counters, so the larger file won every tie and the newest decision of the day
  could be pushed out of the list entirely by learnings written earlier that
  day. Ranking is now by position within an entry's own append-only file, so
  each file's newest entry outranks its own second-newest. This also drops the
  undocumented requirement that every entry ID end in an integer, which
  `detect_recurrence`'s `L-legacy-<line>` IDs did not satisfy.

### Added

- **`validate_structure.py` fails on mislevelled knowledge entries.** A new
  check reports dated headings in `.living/learnings.md` and
  `.living/decisions.md` that `generate_index.py` cannot parse, naming the
  file, the count, and the offending line numbers. Mixed-level files are
  reported too — the case where a nonzero entry count masks silently dropped
  entries. Indented headings are reported too: up to three leading spaces is
  still a valid ATX heading but the parsers match a column-1 prefix, so an
  indented entry — even at the canonical `###` level — was invisible to both the
  index and the old check. Only headings that *lead* with a date are treated as
  entries, as both shipped templates do, so a structural heading that merely
  mentions one
  (`## Archive (entries before 2025-01-01)`) is left alone; headings inside
  fenced code blocks are ignored per CommonMark 4.5 — marker length, character,
  info string, container prefix and blockquote depth all respected — so an entry
  documenting the entry format, even a four-backtick fence wrapping a
  triple-backtick block or one opened on a list marker's line, does not report
  itself. A fence left unclosed is reported explicitly, since everything
  after it went unchecked rather than clean, and the migration refuses such a
  log rather than repairing only the part it could see ([#76]).
- **Migration for repositories holding mislevelled entries.**
  `migrate_existing_repos.py` gained an idempotent `Entry heading levels`
  action that raises `##` entries to `###` in place and runs before the
  `INDEX.md` regen, so recovered entries land in the rebuilt index in the same
  pass. Detection is delegated to `validate_structure.mislevelled_entry_lines`,
  so the validator and the repair cannot disagree about what is broken; only
  the heading lines it names are rewritten, leaving bodies, fenced examples,
  and structural headings untouched; indentation on a repaired heading is
  normalized away so the result is actually readable. Recovering a hidden entry
  necessarily renumbers the positional IDs after it, so the migration reports the
  shift — saved `recall_lessons --id` references and index citations may need
  updating. A log that is not valid UTF-8 is refused by
  name rather than rewritten with replacement characters. Honors `--dry-run` and
  preserves file permissions ([#76]).
- **Drift protection between entry guidance and the parsers.**
  `test_entry_heading_consistency.py` round-trips both shipped templates
  through all three `generate_index.py` parsers and asserts the hook,
  transfer skill, and reference examples dictate the level the parsers
  actually read, so the two cannot diverge again unnoticed ([#76]).

### Changed

- **Mislevelled knowledge entries are an error, not a warning.**
  `validate_structure.py` now exits non-zero for a repository whose
  `.living/learnings.md` or `.living/decisions.md` entries are absent from
  `INDEX.md`, because agents are instructed to trust that index. Repositories
  that followed the shipped `###` templates are unaffected; any repository
  that accumulated `##` entries should run
  `migrate_existing_repos.py --repo <repo>`, which the error message names
  ([#76]).
- **One shared Markdown fence tracker.** `validate_structure.py` and
  `finalize_session_log.py` each carried their own CommonMark 4.5 fence logic
  and drifted apart, producing a run of defects: a four-backtick fence closed by
  its own inner three-backtick line, a fence opened on a list marker's line going
  unrecognized so its closer became a phantom opener, blockquoted fences that
  could never close, and tab offsets measured in characters rather than columns.
  Both now delegate to `markdown_fences.py`, which additionally handles
  container-prefixed openers (`- ```markdown`, `> ```', `1. ```'),
  blockquote-depth matching on closers, and column measurement with tabs
  expanded to four-column stops. For `validate_structure` this removes a class
  of false "entry" reports on documented examples; for `finalize_session_log` it
  can only protect more authored content from footer stripping, never less.

[#76]: https://github.com/arjunrajlaboratory/mycelium/issues/76

## [0.6.2] - 2026-08-08

### Fixed

- **Release gate no longer fails on generated caches.** The
  installed-artifact comparison exempts `.pytest_cache` directories (e.g.
  from a manual pytest run) and stray `.pyc` files on both the candidate and
  installed sides, matching the existing `__pycache__` exemption; release
  content differences still fail.
- **Lifecycle audits can no longer silently drop the nested-subagent probe.**
  The lifecycle-audit skill now ships a canonical child-task prompt
  (`references/child-task-prompt.md`) carrying every required probe with
  host-specific substitutions and full-stream capture guidance; the
  subagent-isolation row may be marked N/A only when the host exposes no
  native subagent mechanism.

## [0.6.1] - 2026-08-08

### Added

- **macOS CI coverage for lifecycle hooks.** The validation workflow now runs
  the platform-sensitive subset — the three lifecycle shell suites, the
  Python compatibility tests, and the fresh-init smoke — on `macos-latest`
  alongside the required Ubuntu job, with the platform toolchain reported in
  the job output and the CI baseline documented ([#66]).
- **Scripted cross-host release gate.** `tools/release_gate.py` validates a
  release candidate from one immutable clean tree: three-way version
  agreement with Codex cachebuster validation, a dated changelog section,
  the full fail-fast validation ladder with a fresh-init smoke,
  source-versus-installed artifact hashing, required-or-explicitly-waived
  host lifecycle audits, and a release-evidence summary naming the exact
  commit and intended tag. Documented in `docs/release-process.md` ([#67]).

### Fixed

- **Flagged `cd` forms no longer misdirect accessor trust.** `cd -L`,
  `cd -P` (with physical symlink resolution), `-e`, combined clusters, and
  `--` are modeled when inferring the working directory, and any unmodeled
  cwd-affecting builtin (`pushd`, `popd`, `source`, `.`, `eval`, `cd -@`)
  before a plugin-root accessor makes the trust decision fail closed to
  normal detection instead of silently dereferencing the outer repository's
  pointer ([#71]).

- **Stop retries can no longer publish self-contradicting session logs.** A
  retry that recomputes duration or changed files now rebuilds the
  human-readable `Session ended` footer and `Files Modified` list from the
  same canonical values written to the frontmatter and `LOG_REGISTRY.md`,
  and collapses duplicated legacy footers, so the three representations of a
  finalized session always agree ([#69]).
- **Bundled Mycelium helpers no longer self-trigger bookkeeping or pollute
  scientific lineage.** The managed-utility exclusion registry now covers
  every script shipped under `skills/core/scripts/` (including
  `recall_lessons.py`, `detect_recurrence.py`, `upsert_table_row.py`,
  `crystallize_findings.py`, `extract_data_lineage.py`, and the
  knowledge-map tools), is derived from the shipped tree so future helpers
  are excluded automatically, and matches the resolved absolute script path
  so source, installed, and relative invocations are all silent while
  same-named user scripts elsewhere remain eligible analysis. A registry
  match must also start at a path-component boundary and verify its candidate
  root as a real Mycelium plugin tree — the extractor's own install, a root
  carrying a Mycelium plugin manifest, or the documented
  `.mycelium/plugin-root` accessor — so a user project that merely mimics the
  `skills/core/scripts/` layout keeps full lineage and bookkeeping ([#69]).
- **Missing runtime telemetry is reported as unknown, not zero.** When a host
  supplies no per-action wall time (the current Codex Bash PostToolUse
  payload), the lineage manifest now reports `total_wall_seconds: null`
  together with new `timed_action_count`, `total_action_count`,
  `known_exit_count`, and `failed_action_count` coverage fields; unknown
  exit codes count as neither success nor failure ([#69]).

- **Managed-utility suppression and log finalization emulate exact
  interpreter semantics.** Review hardening on the issue-69 branch: the
  plugin-root accessor is honored only in double-quoted, word-anchored
  spellings whose pointer dereference (safe read, bash-exact expansion
  including NUL removal and CR preservation) resolves — via filesystem
  canonicalization — to a manifest-verified plugin root, with every
  divergent form staying in normal detection; and session-log footer
  rebuilding matches only the exact machine-emitted syntax outside
  CommonMark-tracked code fences, consuming no more lines than the
  generator recorded, so authored content survives Stop retries
  byte-identical ([#70]).

[#66]: https://github.com/arjunrajlaboratory/mycelium/issues/66
[#67]: https://github.com/arjunrajlaboratory/mycelium/issues/67
[#69]: https://github.com/arjunrajlaboratory/mycelium/issues/69
[#70]: https://github.com/arjunrajlaboratory/mycelium/pull/70
[#71]: https://github.com/arjunrajlaboratory/mycelium/issues/71

## [0.6.0] - 2026-08-02

### Added

- **Codex plugin support and shared Agent Skills.** The Claude-only `commands/` workflows now live in the cross-platform `skills/<name>/SKILL.md` format with Codex UI metadata and a `.codex-plugin/plugin.json` manifest. Project initialization creates canonical `MYCELIUM.md` guidance, thin `CLAUDE.md` and `AGENTS.md` adapters, provider-neutral `.mycelium/` state, and hook configurations for both hosts. Hooks emit each host's wire format, parse Codex `apply_patch` activity, retain Stop enforcement and data lineage, and no longer launch a provider-specific background CLI. New compatibility tests cover packaging, initialization, SessionStart, PostToolUse, apply-patch tracking, and Stop behavior.
- **Cross-host maintainer skills.** New shared `develop` and `lifecycle-audit` skills turn the recurring compatibility-review lessons into reusable workflows: branch-wide error-pattern sweeps, observed red/green TDD, whole-operation safety checks, exact installed-artifact verification, and black-box Claude Code/Codex lifecycle audits that never substitute manual hook calls for host dispatch.
- **Concurrent root lifecycle transactions.** Identified Claude Code and Codex
  tasks now keep independent state under `.mycelium/run/<host>/<session-id>/`,
  while identity-free and exactly owned pre-upgrade tasks remain compatible with
  the flat layout. Repository and per-session locks provide exact-once Start,
  PostToolUse, Stop, lineage, and handoff behavior without excluding a second
  live root task from lifecycle tracking.

### Fixed

- **Shared writer lost updates.** Log and Markdown-table upserts, knowledge
  index generation, findings crystallization, and destructive knowledge-map
  builds now hold stable POSIX locks for their complete read/derive/write
  transactions. Atomic replacements preserve existing permissions and reject
  linked managed paths; an accepted private handoff is published atomically to
  the shared resume pointer only while Stop holds the lifecycle lock. Directory
  lock recovery claims and revalidates the observed generation before deleting
  it, preventing a delayed stale-owner reaper from removing a replacement
  owner's newly acquired lock and silently dropping concurrent child events.
- **Path-safe task identity and handoff guidance.** Host session IDs are decoded
  as typed JSON strings and reject `.`/`..` path aliases before shared state is
  touched. SessionStart, PostToolUse guidance, Stop retries, the core skill, and
  newly generated project guidance now identify the exact private handoff path.
  Idempotent migration also refreshes the legacy shared-path session-summary
  rule in previously generated `MYCELIUM.md` files without replacing nearby
  project customizations. Stop now treats a five-section handoff as complete
  only when its headings are unique and ordered and every section body is
  nonblank after obsolete lifecycle prose is removed, replacing malformed,
  empty-section, or cleanup-emptied handoffs with the deterministic fallback
  before publication. The finalizer independently enforces that same normalized
  contract before writing either the private or shared handoff.

- **Current Claude Code hook context delivery.** SessionStart and PostToolUse
  responses now place `additionalContext` inside the event-specific
  `hookSpecificOutput` envelope required by current Claude Code, restoring
  model-visible summaries and post-action reminders while preserving Codex's
  structured context and Stop behavior.

- **Live-owner and lineage-recovery follow-up.** Host-identified late
  PostToolUse events can no longer recreate lifecycle state after their active
  transaction ends, while a concurrent root SessionStart preserves a live
  owner's transaction and only supersedes owners proven inactive by the normal
  liveness checks without deleting the retained owner's activity evidence.
  Repository-assisted lineage now follows unambiguous literals through proven
  I/O expressions, requires actual supported imports for reader aliases,
  rejects runtime filename concatenation, derives direction from the
  reader/writer call, skips discovery for already-resolved static I/O, and
  fails safely at a fixed scan bound instead of fabricating provenance or
  walking indefinitely.

- **Lifecycle smoke hardening.** Fresh root SessionStart events now supersede
  abandoned owners while preserving their logs and raw lineage, and all shared
  PostToolUse writers reject late events from superseded tasks. Mycelium
  control-plane utilities no longer reopen analysis work cycles. Stop preserves
  authored registry summaries/outputs/tags and publishes authoritative handoff
  acceptance without retaining stale pending-Stop lines. Abandoned-lineage
  recovery refuses non-regular runtime objects before any archive mutation.
  Lineage recovers uniquely named files from dynamic repository Path composition
  without duplicating direct paths or aliasing absolute external literals, decision
  templates use the indexed heading level, Jupyter parsing ignores unquoted
  shell comments, and scientific review reports gain root-cause deduplication,
  cross-input comparability checks, and deterministic finding-tally validation.

- **Review validation and orchestration hardening.** Review-report validation
  now ignores fenced Markdown examples, limits tally parsing to its section,
  validates zero-finding categories, and rejects unexpected categories.
  Six-perspective reviews respect host subagent capacity, run in waves, and
  retry or complete a checklist in-line after a thread-limit failure.

- **Codex cachebuster validation.** Cross-host manifest checks now compare the
  shared semantic base version while permitting the documented single
  `+codex.<token>` development suffix; divergent base versions and malformed
  cachebusters still fail validation.

- **Codex compatibility follow-up.** Explicit skill prompts now use the installed `mycelium:` namespace; generated project guidance resolves bundled resources through `.mycelium/plugin-root`; migrations preserve existing project-specific `CLAUDE.md` guidance for Codex; scaffolds create the documented todo registry and item template; and Codex hook configuration is always gitignored. Stop-time lineage consolidation is serialized inside the registered lifecycle hook; lineage-only sessions retain unique IDs; failed finalization remains unfinalized across resumed or compacted SessionStart events so the same transaction can retry; accepted log frontmatter plus its completion footer are now published atomically; and Stop preserves a fresh five-section agent handoff while generating a complete atomic fallback only when needed. Concurrent SessionStart and Stop transactions now share the lifecycle lock, SessionStart selects the next unused daily log number without overwriting gaps, and it publishes the two-line active marker atomically. Rich Codex `tool_response` forms are decoded recursively with structured exit status taking precedence over command-output prose, while the current native empty response preserves exit status and wall time as unknown instead of fabricating success; failed edits do not become activity. Bash lineage requires execution evidence, rejecting unsupported compound structures and non-command text matches while retaining commands reached through statically proven failed `||` alternatives. Shell-structure checks ignore quoted Python/R syntax, while PostToolUse tooling exclusions classify the executed program, module, or script instead of matching command-like substrings in arguments. Python, Rscript, and Jupyter lineage detection preserves concatenated quoted, bare, and backslash-escaped interpreter, flag, script, and inline-source words, including whitespace, escaped quotes, and quoted shell metacharacters; requires complete shell-word boundaries; rejects terminal help/version options before apparent payloads; recognizes nested `time`, `exec`, `nice`, and `timeout` execution wrappers; applies cwd-changing `env`, `conda run`, and `uv run` options; and conservatively rejects argv-rewriting `env --split-string` forms. Session change accounting handles reflog boundaries, unavailable reflogs, rewritten history, content-producing rebases, and temporary branches that return to the baseline HEAD. Codex shell hooks use the host's canonical `Bash` matcher, and their plugin adapter exits silently when Claude Code cross-discovers the same conventional `hooks/hooks.json` path, preventing duplicate native lifecycle dispatch. Globally dispatched hooks now validate `.living` and `.mycelium` containment and symlinks before any project write, and refresh the plugin-root pointer atomically. Initialization and migration reject symlinked managed guidance, hook configuration, todo, index, and runtime-state outputs before mutation; JSON-valid but structurally malformed Claude and Codex hook configurations are now rejected before the first managed write; legacy session, global knowledge, and provider MEMORY imports reject linked files and linked ancestors before reading or writing, with whole-operation preflight to avoid partial migrations. Text replacements are atomic and preserve existing permissions. Migration now repairs earlier `exec_command` registrations, standalone lineage Stop handlers, misplaced or stale Claude hooks, obsolete Codex hook guidance, and repo-local bundled-resource commands; dry-runs audit all six Claude registrations, and no-op migrations avoid rewriting unchanged Claude settings. Hook-approval guidance distinguishes the Codex CLI from the desktop app and points older CLIs to `codex update`.
- **Lifecycle ownership, locking, and notebook attribution.** Active sessions now publish a distinct host-session owner token and encode that ownership format in the atomic active marker, so a nested subagent Stop cannot consolidate, finalize, or delete its primary session's shared lifecycle state; malformed, multiline, or missing new-format identity fails closed, while timestamp comparison remains as an upgrade-compatible fallback for already-active legacy sessions. Recent lifecycle locks whose recorded owner process has terminated are reclaimed immediately, while ownerless locks retain protection for the publication race; if a live owner remains busy through the retry budget, Stop now blocks instead of silently bypassing lifecycle enforcement. SessionStart now resolves unborn Git branches without concatenating `rev-parse`'s partial `HEAD` output with a fallback and quotes the branch as a valid YAML scalar. Jupyter lineage parsing now consumes known separated option values such as `--to` and `--output`, preventing option values from hiding or impersonating the true notebook input, and rejects terminal configuration modes such as `--show-config` and `--generate-config` anywhere in the matched simple command, including across shell redirections without treating redirection targets as Jupyter argv.
- **Cross-platform hook timestamps.** Hook mtime checks now return numeric epoch values on both GNU/Linux and BSD/macOS, restoring debounce, session-resume, and `.living/` update detection on Linux.

### Changed

- **`report-generator` convention pack (0.2.0 → 0.3.0): worked-example provenance, audience tiers, narrative-vs-structured Results, and shape-budget check.** Surfaced from comparing the v0.2.0 baseline output against the legacy report on a real A191 analysis. Six follow-ups: (1) Phase 1 manifest gains a `worked_examples[]` section with row-level provenance so Phase 6 can catch confabulated worked-example values (the failure mode the v0.2.0 worked-example gate could not detect — presence was enforced, contents were not); (2) Phase 0 gains an audience-tier ladder (A lay / B adjacent-field default / C in-field PI), recorded in `manifest.policies.acronym_*` and `intuition_leadin_default_form`, which the Phase 4 plain-English lint reads to modulate strictness; (3) Phase 0 gains a Results-structure question (narrative default vs structured Q/F/I headers), recorded in `manifest.policies.results_structure`; (4) Phase 5 framing critique gains an explicit subsection-title-states-finding test (topic-only Results titles get flagged); (5) Phase 6 numerical re-verify gains a Provenance-section completeness check that lists analysis scripts and flags any missing from the report's Provenance; (6) Phase 7 records main-text page count and flags shape-budget overruns (overview > 6 pages; overview+supplement > 14 pages; comprehensive < 5 pages) in `.compile-log.md`. Manifest example extended with `policies`, `worked_examples`, and a failure-mode worked example for the supplement.

- **`report-generator` convention pack (0.1.0 → 0.2.0): phase-based agentic redesign.** The old 5-step procedural flow (gather context → copy template → fill sections → compile → verify) is replaced by a 9-phase flow that orchestrates the work and pushes most of the review burden onto three blind sub-agents. The user is in the loop only at Phase 0 (planning brief — headline question, baseline of comparison, primary metric, audience, standalone-vs-addendum, report shape) and optionally Phase 8 (headline preview). Internal phases: 0.5 memory consultation (reads `.living/` and emits a names+concepts cheatsheet); 0.75 section outline + main/supplement designation; 1 source-of-truth manifest (every number and coined term registered with provenance); 2 draft (sources values from the manifest, terms from the glossary); 3 worked-example gate (one healthy example per new aggregation analysis type in main text; failure-mode examples in supplement); 4–6 blind sub-agent reviewers for plain-English/glossary lint, framing critique, and numerical re-verify with provenance/style split (mirroring `mycelium:review`'s synthesis structure); 7 recompile with PDF sha + reviewer verdicts in `.compile-log.md`. Three template variants: `report-template-overview.tex`, `report-template-comprehensive.tex`, `report-template-overview-supplement.tex` (default). Sub-agent prompts live in `references/phase-prompts.md`; cross-cutting craft (acronym discipline, intuitive-before-technical, worked-examples, denominator discipline, overloaded-name guard) lives in `references/section-guide.md`; QC checklist restructured into provenance/style sections.

### Fixed

- **Migrator no longer creates duplicate hook entries** when the same script is already registered at a different path (e.g. marketplace install vs. dev-repo checkout). `install_claude_hooks` in `init_repo.py` now matches existing hooks by script *basename* (`mycelium-health.sh`, etc.), not full command path. A new pre-pass also consolidates pre-existing duplicates, preferring the marketplace path. The pre-pass also detects entries whose command path no longer exists on disk (stale install dirs) and replaces them with a fresh path — but only when a known-good replacement is available, so transient filesystem hiccups don't make a bad situation worse. Run the migrator on a previously-migrated repo to clean up. New `_consolidate_duplicate_hooks` helper + 10 unit tests.

### Added

- **`/mycelium:codex-review` skill** (#60): a pure-prose command for responding to Codex review comments on a PR. Instead of patching only the single line Codex flagged, it generalizes each comment into an underlying *error pattern* and audits the whole branch (a `git diff` against the PR's base ref plus a pattern search of the touched modules) for other instances of that same pattern, fixing them all in one pass so later Codex rounds don't surface the same mistake one instance at a time. Auto-detects scope (a specific comment if pointed to one, else all open Codex comments), verifies fixes against the project's tests, and drafts a reply summarizing both the targeted fix and the branch-wide audit. The `@codex review` re-trigger is appended only when prior Codex activity on the PR is detected (evidence of access); otherwise it asks. Posting is always draft → confirm → post. Covered by a content-contract test (`test_codex_review_command.py`).
- **Heuristic INDEX.md summary** (`generate_index.py --summary-heuristic`): Tag-aware clustering that produces a `<!-- BEGIN KNOWLEDGE SUMMARY -->` block in <1s without LLM calls. Three subsections — tag clusters (≥2 entries), 10 most-recent entries, and a tag → entry-ID inverted index. Closes the gap that left every existing `INDEX.md` sentinel-less and the SessionStart injection path silently dead.
- **`recall_lessons.py`** — query `.living/learnings.md` and `decisions.md` by tag, ID, or date. Cheap progressive-disclosure tool: fetches matching entries instead of pulling whole files into context. Supports ANY-match within `--tag` and `--id`, AND across filter types.
- **`migrate_existing_repos.py`** — idempotent backfill for repos started on earlier mycelium versions. Re-anchors CLAUDE.md on `.living/INDEX.md`, tops up missing hooks (especially read-tracker), regenerates the heuristic SUMMARY block, and appends the Global Knowledge Domains routing table to MEMORY.md. Supports `--repo`, `--scan`, `--dry-run`.
- **CLAUDE.md.template re-anchor**: New repos point at `.living/INDEX.md` as the *first* knowledge entry point and explicitly mention `recall_lessons.py` for targeted lookup. Old "read learnings.md / decisions.md directly" pattern is dropped.
- **MEMORY.md routing table append in `init_knowledge.py`**: SKILL.md previously claimed this happened, but the script had no MEMORY.md code. Now actually appends the table to `~/.claude/projects/*/memory/MEMORY.md` (idempotent — checks for `## Global Knowledge Domains` header). New `--memory-only` flag for the migrator.
- **`recall` and `migrate` modes documented in SKILL.md**, plus a "How to verify" section listing the seven commands an agent can run to confirm the system is wired correctly.

### Fixed

- **`mycelium-read-tracker.sh` is now installed by default** in `init_repo.py`'s 5-hook bundle. Previously the hook shipped but had to be installed manually per project — meaning `.living/` access metrics required ad-hoc setup. The bundle now is: SessionStart→health, PostToolUse(Bash)→post-action, PostToolUse(Edit\|Write)→activity-tracker, PostToolUse(Read)→read-tracker (new default), Stop→stop-check.
- **SessionStart hook calls `--summary-heuristic` by default**, with fallback to `--counts-only` if the local copy of `generate_index.py` predates the new flag. Previously the hook only called `--counts-only`, which never produces a SUMMARY block — leaving the injection path at line ~376 of `mycelium-health.sh` permanently dead for every project on the machine.

### Changed

- **SKILL.md honest about dormant modes**: `transfer` (requires meta-project layout), `contribute` (requires prior `crystallize`), and `file-issue` (manual workflow only) now carry "Dormant by design" callouts explaining what triggers them and what does not. Prevents agents from inferring they fire automatically.

### Wired (previously orphan templates)

- `algorithm-readme.md` and `analysis-readme.md` are now copied as `_README_TEMPLATE.md` into `algorithms/` and `analysis/` at init.
- `decision-log-entry.md` and `learning-entry.md` are now cited by name in the `.living/decisions.md` and `.living/learnings.md` stub content. The learnings stub also notes that `**Tags**:` annotations feed `--summary-heuristic`.
- `marimo-notebook-header.py` is now referenced in the CLAUDE.md.template Workflow section.

## [0.5.0] - 2026-04-11

### Added

- **Knowledge transfer lifecycle** (#23): Cross-project knowledge transfer as a native lifecycle phase. New `/mycelium:transfer` command cross-pollinates learnings across sibling projects in a meta-project, with auto-application and audit trail. Lifecycle is now: accumulate → crystallize → transfer → contribute.
- **Skill trigger description overhaul** (#25): Rewrote all 5 skill descriptions for semantic intent matching. Recall jumped from 0–20% to 80–100% across skills, with 90–100% specificity.
- **Knowledge promotion pipeline** (#24): Post-action hook and audit now promote transferable learnings from `.living/learnings.md` to global `~/.claude/knowledge/{domain}.md` files. Audit cadence moved from weekly to daily.

## [0.4.0] - 2026-04-04

### Added

- **Read-path telemetry** (#22): `mycelium-read-tracker.sh` hook logs every `.living/` file access for consumption measurement.
- **INDEX.md LLM summarization** (#22): `generate_index.py --summarize` generates knowledge cluster summaries; `--counts-only` mode for fast refresh at session start.
- **INDEX.md injection at SessionStart** (#22): Health hook injects knowledge summary clusters directly into agent context — no manual INDEX.md reading required.
- **LOG_REGISTRY semantic summaries** (#22): Stop hook instructs Claude to fill Summary and Key Outputs columns with meaningful content instead of filename stubs.
- **Universal conventions crystallization** (#22): Post-action protocol now includes a dedicated step to crystallize recurring learnings (3+) into `.living/conventions.md` with source citations.

### Fixed

- **Stop hook debounce** (#22): 5-minute debounce before blocking session end prevents premature blocks on quick sessions.

## [0.3.2] - 2026-03-28

### Fixed

- **Two-phase report write order** (#21): Reports now enforce data-driven sections first (Problem Statement, Methods, Results), then interpretive sections (Conclusions, Abstract, Next Steps) — prevents conclusions templated from hypotheses before results are read.
- **Stop hook verbosity** (#20): Replaced 30-line inline triage instructions with 1–2 line signal messages. Full protocol lives in the skill definition.

## [0.3.1] - 2026-03-24

### Added

- **Edit/Write activity tracker** (#18): `mycelium-activity-tracker.sh` hook tracks file modifications (not just Bash execution), closing a blind spot where Edit/Write-only sessions went unrecorded.
- **Auto session log finalization** (#18): Stop hook auto-finalizes session logs with computed duration, files changed, and registry row — no Claude compliance needed.
- **Blocking stop hook enforcement** (#18): Stop hook now uses `{"decision": "block"}` JSON instead of non-blocking warnings.

### Fixed

- **8 hook reliability gaps** (#19): Global session log pointer clobbering, unbounded activity file, over-broad `python -m` exclusion, fragile path derivation, session timestamp leak, stale sentinel persistence, dead reminder check.
- **Convention/findings enforcement** (#19): `conventions.md` added to mtime validation; prescriptive triage routing replaces weak "or" phrasing; findings directory enforcement added. Audit of 358-entry learnings.md revealed 19.6% scientific findings and 13.4% conventions misrouted to learnings.

## [0.3.0] - 2026-03-20

### Added

- **Scientific findings crystallization** (#16): Topic-organized findings in `.living/findings/{topic}.md` with evidence ledgers, status tracking (preliminary → supported → robust → contradicted), FINDINGS_REGISTRY, and cross-project indexing via `crystallize_findings.py`.
- **Incremental session logger** (#15): Hook-driven running log throughout each session, persisted in `.living/log/` with LOG_REGISTRY. SessionStart creates log files, PostToolUse injects append directives, Stop auto-cleans short sessions.
- **Cross-session continuity** (#14): Crystallization writes structured 5-section session summary to `.claude/last-session.md`; SessionStart hook loads it for both agent and user; Stop hook warns if not written.
- **Progressive disclosure knowledge system** (#13): Three-tier system with global `~/.claude/knowledge/` domain files, per-project INDEX.md summaries, and MEMORY.md routing tables. Weekly silent audit for staleness, dedup, and regeneration. `init_knowledge.py` and `generate_index.py` scripts.
- **PostToolUse hook for post-action enforcement** (#12): `mycelium-post-action.sh` detects code execution and injects mandatory post-action protocol directives. Debounced per work cycle. Stop hook rewritten to complement (fires only when post-action was ignored).
- **Spot-check and failure-mode-analysis conventions** (#11): Two new reference docs in robust-analysis pack for outlier investigation and algorithm failure characterization.
- **Agent-driven workflow templates** (#17): 5 new templates (`generated-convention.md`, `convention-pack.yaml`, `schema.yaml`, `provenance.md`, `summary_stats.md`). Crystallization guide enriched with worked example and explicit thresholds. Contribute mode rewritten as fully agent-driven. 4 non-functional stub scripts removed.

### Changed

- **Init auto-registers all hooks** (#12): `init_repo.py` registers SessionStart, PostToolUse, and Stop hooks in `.claude/settings.local.json` during initialization.

## [0.2.0] - 2026-03-07

### Changed

- **Architecture**: Separated skills (actions) from conventions (reference material)
  - Skills are Claude Code slash commands: `/mycelium:skill`, `/mycelium:analyze`, `/mycelium:report`, `/mycelium:ideas`
  - Convention packs are swappable markdown reference docs that skills route to
- **Directory structure**: `skill/` -> `skills/core/`, `network/skills/` -> `network/conventions/`
- **Convention packs**: `SKILL_PACK.yaml` -> `CONVENTION_PACK.yaml`
- **In repos**: `.living/skills/` -> `.living/conventions/`, `ACTIVE_SKILLS.yaml` -> `ACTIVE_CONVENTIONS.yaml`
- **Scripts**: `install_domain_skill.py` -> `install_convention.py`, `prepare_contribution.py` updated for conventions

### Added

- `/mycelium:analyze` — dedicated analysis skill that routes to installed analysis conventions
- `/mycelium:report` — dedicated report skill that routes to installed report conventions
- `/mycelium:ideas` — dedicated ideation skill that routes to installed idea conventions
- `marketplace.json` now registers all four skills

## [0.1.0] - 2024-01-01

### Added

- Core mycelium skill (`skill/SKILL.md`) with modes: init, ingest, analyze, report, install-skill, crystallize, contribute, file-issue
- Post-action hook protocol for living repository maintenance
- Reference documents: folder structure, environment setup, analysis conventions, statistical conventions, writing conventions, data ingestion conventions, marketplace guide, skill generation guide
- Templates: CLAUDE.md, analysis README, manifest entries, decision log, learning entry, LaTeX report, marimo notebook header, algorithm README
- Scripts (functional): init_repo, validate_structure, install_domain_skill
- Scripts (stubs, later removed): update_manifests, ingest_dataset, crystallize_learnings, prepare_contribution — these workflows are now handled agent-driven via mode definitions in core.md
- `validate_structure.py` — functional validation of mycelium repo structure
- Bioinformatics domain skill pack: RNA-seq and single-cell conventions, statistical methods, QC checklist, templates
- Image analysis domain skill pack: segmentation standards, preprocessing conventions, QC checklist, templates
- GitHub issue templates: convention gap, new domain request, skill improvement
- GitHub PR template with checklists for different contribution types
- CI workflow for validating skill packs and repo structure
