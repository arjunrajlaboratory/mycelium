# Claim Verification in Mycelium

Mycelium's claim-verification system is a **hybrid verification compiler for scientific reasoning** — a practical analogue of a build system, test harness, and audit ledger (closer to Bazel + CI + an auditable peer-review state machine than a formal theorem prover).

Instead of asking scientists to encode biological or empirical arguments in formal logic, Mycelium keeps claims in **plain scientific prose** and wraps them in three cooperating layers:

1. **A deterministic mechanical kernel** (`.living/claims.json` + workflow provenance + value/prose/citation/cohort verifiers + executable test receipts) that tracks hash drift automatically and enforces provenance and test-receipt gates when opted into (`no-contradictions`/`strict` provenance and `required` check receipts).
2. **An independent adversarial review oracle** (`/mycelium:review`) that uses specialist checklists and read-only raw-data recomputation to interrogate open-ended methodological and domain confounders.
3. **Explicit human governance** (`accept-assumption --by`, `--waive-hygiene-by`, and explicit per-claim `gate-crystallize` checks) so judgement calls are signed and surfaced rather than quietly hand-waved.

---

## Why a Hybrid System? The Three Zones of Scientific Warrant

In mathematical proof assistants like Lean, virtually all of mathematics compiles down to one tiny closed-world kernel (dependent type theory): once objects are defined, no hidden physical variables exist outside the axioms.

Empirical science is **open-world** and **defeasible**. Almost every serious error in a computational or experimental study comes not from an invalid syllogism, but from unmodeled physical or pipeline reality outside any fixed ontology — contamination in a control arm, mismatched preprocessing across comparisons, upstream metadata mislabeling, or subtle data leakage.

In practice, whether a dataset licenses a scientific claim spans **three zones**:

| Zone | Character | Examples | Handled by |
| --- | --- | --- | --- |
| **Zone 1 · Prescribed & computable** | Universal, unambiguous rules verifiable from bytes and execution records | Train/test disjointness; identical cohort alignment across arms; exact match between CSV/JSON outputs and prose numbers; unit-level test invariants; declared pipeline provenance | **Layer 1: Mechanical kernel** (hard fail-closed errors) |
| **Zone 2 · Prescribed in principle, open-ended in practice** | Ruling out alternative hypotheses and dataset-specific confounders | Shared microenvironment, ambient contamination, batch/cohort confounding, truncation artifacts, leakage in bespoke preprocessing, subtle estimand mismatches | **Layer 2: Adversarial review oracle** (independent cold-read sub-agents + raw-data recomputation) |
| **Zone 3 · Scientific judgement** | Weighing strength of evidence, claim scope, and tolerable caveats | Whether a surviving effect after controls warrants a broad mechanistic claim or a narrower conditional statement; whether an upstream limitation is acceptable | **Layer 3: Human sign-off & scope narrowing** (signed, digest-bound assumptions) |

Attempting to force Zones 2 and 3 into a rigid formal rulebook either produces false blocks (rejecting valid science that does not fit a fixed template) or checkbox theater (passing flawed work whose real confounder was never anticipated by the schema). Separating the three layers puts deterministic enforcement where machines are infallible, flexible interrogation where domain reasoning is needed, and explicit accountability where scientists must decide.

Crucially, there is a **one-way ratchet from Zone 2 down to Zone 1**: whenever an adversarial review uncovers a recurring failure mode, Mycelium records it in `.living/learnings.md`, and [`/mycelium:harden`](../skills/harden/SKILL.md) turns concrete mitigation candidates into project tests (`pytest`/R). Registering those tests under a claim's `depends_on.checks`, recording fresh receipts with `claim_ledger.py run-checks --write`, and setting `verification.check_receipts: "required"` turns them into mandatory snapshot-bound ledger obligations on every future review.

---

## Three-Layer Architecture

```mermaid
flowchart LR
    subgraph L1["Layer 1 · Deterministic Mechanical Kernel"]
        direction LR
        subgraph IN["Input Artifacts"]
            DATA["Data & Metadata<br/>Hashed assets · source.json<br/>metadata_overrides"]
            CODE["Code & Workflow<br/>Python / R · params.yaml<br/>DVC / Snakemake DAG"]
            PROSE["Analysis Reports<br/>NOTE.md · .tex · HTML<br/>val / spec / param / cite"]
        end

        subgraph VER["Mechanical Verifiers"]
            PROV["Provenance & Step DAG<br/>Declared runs · SHA-256<br/>Transitive staleness"]
            BIND["Value, Prose & Citations<br/>CSV/JSON locators · val/spec<br/>Offline accession & cite check"]
            COH["Cohort & Split Identity<br/>record_ids · record_disjoint<br/>same_set · same_order · counts"]
            CHK["Executable Invariants<br/>run-checks (pytest / R)<br/>0-mutation · positive pass (pytest/unittest)"]
        end

        LEDGER["Claim Ledger Kernel<br/>.living/claims.json (DAG)<br/>Content-hashed snapshots<br/>Auto-reopens hash/claim drift<br/>Opt-in strict / required gates"]
    end

    subgraph L2["Layer 2 · Adversarial Review Oracle"]
        ORACLE["7-Specialist /mycelium:review<br/>Cold-read sub-agents (default)<br/>Raw-data recomputation<br/>Sealed review.meta.json sidecar"]
    end

    subgraph L3["Layer 3 · Human Governance & Gate"]
        HUMAN["Human Sign-off<br/>accept-assumption --by<br/>--waive-hygiene-by<br/>Bound to wording & digest"]
        GATE["Crystallization Check<br/>gate-crystallize (per-claim)<br/>Checks requested claims;<br/>blocks open / drifted / blocked"]
        OUT["Eligible Output<br/>.living/findings/<br/>Audited Manuscript"]
    end

    DATA --> PROV
    DATA --> BIND
    CODE --> PROV
    CODE --> COH
    CODE --> CHK
    PROSE --> BIND

    PROV --> LEDGER
    BIND --> LEDGER
    COH --> LEDGER
    CHK --> LEDGER

    LEDGER -->|"plan-review --write<br/>(snapshot + overrides)"| ORACLE
    ORACLE -->|"ingest-review<br/>(.meta.json findings)"| LEDGER

    LEDGER <-->|"open caveats /<br/>signed waivers"| HUMAN
    LEDGER -->|"standing, contingent,<br/>or eligible conjecture"| GATE
    GATE --> OUT
```

### Layer 1: Deterministic Mechanical Kernel

- **Claim DAG & staleness (`claim_ledger.py`, `claim_model.py`, `claim_dag_eval.py`, `claim_prose_anchors.py`):** Content-hashes anchored prose sections, embedded tables, declared scripts, output tables, value manifests, executable check files, dataset metadata, and upstream claim states. Any byte-level change to those tracked inputs automatically flips affected claims back to `open` (`! hash_changed_since_review`) and propagates `! upstream_open` downstream.
- **Advisory defaults vs. opt-in enforcement:** Both `verification.provenance` and `verification.check_receipts` default to `advisory` so existing repositories can adopt the ledger incrementally without sudden breaks. Under `advisory`, provenance contradictions (such as a modified parameter file behind a `<!-- param: -->` span) and missing check receipts are reported as warnings rather than blocking clearance. Setting `verification.provenance` to `no-contradictions` (blocks active contradictions) or `strict` (also blocks `unverified` provenance) and `verification.check_receipts` to `required` (globally or per claim) enforces fail-closed blocking on clearance and `gate-crystallize`.
- **Declared-tool workflow provenance (`claim_provenance_verifier.py`, `claim_declared_dag.py`, `lineage_index.py`):** Matches claim tables against DVC or Snakemake declared-step runs exported to `.living/log/declared-steps/` at exact disk SHA-256, checking multi-hop transitive staleness, blast radius, hand-edits, and unregistered producers. Verification uses a two-tier precedence rule: **Tier-1** tool-verified outputs (DVC `matches-run` outputs with verified live MD5/SHA-256, intact `.dir` manifests, `matches-run` inputs, and lock-bound `params-match` parameters) verify authoritatively on their own — including same-session before `Stop` and across ambient hook overlaps — whereas **Tier-2** `at-export` outputs (such as Snakemake, which does not record output hashes) pair with an isolated single-stage observed write after `Stop` flushes the session manifest (with `Snakefile` listed in `depends_on.scripts` under Snakemake 9, whose `.snakemake/metadata/` omits the Snakefile path so `export_declared_steps.py` records `workflow_file: null`).
- **Verified helper dispatch & bounded hook underpinnings (`mycelium_helper.py`, `io_observer.py`, `shell_ast.py`):** `init_repo.py`, `migrate_existing_repos.py`, and `SessionStart` seed a repository launcher (`.mycelium/helper.py`) verified by exact SHA-256 and a literal helper allowlist so bundled CLI invocations avoid shell-preamble `script-unreadable` gaps by construction, while main-agent foreground Bash hooks store disposable reflection-hash snapshots in `.mycelium/io/notes/` (outside `calls.ndjson`) so PostToolUse can preserve `.living/` notes written inside non-overlapping work wrappers without weakening work-cycle enforcement.
- **Structured value, Markdown, and citation binding (`check_report_values.py`, `check_md_report.py`, `dataset_source_check.py`):**
  - Evaluates structured dict locators directly against `.csv`, `.tsv`, `.tab`, and `.json` files (catching missing, ambiguous, or mismatched cell values even when file hashes match).
  - Verifies inline Markdown `<!-- val: -->`, `<!-- spec: -->`, and `<!-- param: -->` spans against `outputs/numbers.json` and parameter files (complementing `scitexlintr` for LaTeX and HTML reports).
  - Validates `data/metadata/<dataset>/source.json` sidecars (`mycelium.dataset_source.v1`) with opt-in online ingest lookup (GEO SOFT, PubMed, Crossref) and 100% offline claim-scoped checking of `<!-- cite: -->` spans, accession-paired citations, and `data_assets`, while emitting active `metadata_overrides` in `plan-review` output so callers can hand them directly to reviewers.
- **Privacy-preserving cohort & split identity (`register_value.py`, `record_access.R`, `claim_access_binding.py`):** Computes NFC-normalized SHA-256 ID-set digests and in-process `overlap_count` (`record_ids`, `record_disjoint`) in Python and R without ever writing raw identifiers to disk. Claims declare opt-in `access_checks` (`same_set`, `same_order`, `count_equals_value`, `disjoint_certified`) verified under enforcing provenance modes.
- **Executable proof obligations (`claim_check_runner.py`):** Executes project-native `pytest`, `unittest`, plain Python, or R test suites without `shell=True`, verifies zero artifact mutation (`mutated_artifacts == []`), and binds pass receipts to the claim's exact `evidence_hash`. For `pytest` and `unittest`, the runner also enforces a positive-pass guard (`passed_count > 0`, rejecting 0-test or all-skipped suites, though partial skips alongside passing tests remain allowed); plain Python and `Rscript` runners verify `exit_code == 0` with `null` test counts.

### Layer 2: Independent Adversarial Review Oracle

[`/mycelium:review`](../skills/review/SKILL.md) dispatches seven specialist checklists (empirical claims & results, statistics & causal inference, data pipeline & leakage, bioinformatics, LLM coding antipatterns, documentation & schema fidelity, and code quality):

- **Cold-read independence (default when available):** Substantive scoped and full reviews default to independent sub-agents (`dispatched_subagents: true`), and `ingest-review --full` rejects voluntary inline self-reviews. Supported fallbacks remain explicitly tracked: when native sub-agents are unavailable on a host or a thread-limit retry fails, an explicitly declared inline fallback can still be ingested with `dispatched_subagents: false` (distinct from independent subagent credit), and targeted scoped re-reviews can explicitly request `--inline`.
- **Raw-data recomputation:** Reviewers check calculations directly against saved tables, inputs, and code instead of taking report prose at face value.
- **Boundary-aware scoping & snapshot persistence:** Running `plan-review --write` freezes a cryptographic `review_snapshot` (`plan-review` without `--write` is a dry run), recommends the scoped focus/cleared claim IDs, and returns active `dataset_metadata_overrides` separately so the caller can include them in the reviewer context pack alongside cleared upstream claims.
- **Sealed structured ingestion (`review_report_meta.py`, `claim_review_ingest.py`):** Reviews emit an exact-schema companion `<review>.meta.json` sidecar bound by SHA-256 to the readable Markdown report, preventing silent finding drops or stale-snapshot clearance.

### Layer 3: Human Governance & Crystallization Check

- **Signed scientific assumptions:** Caveats that cannot be eliminated mechanically or experimentally are recorded as named assumptions requiring explicit human sign-off (`accept-assumption --by "<Name>"`), bound to the exact assumption wording; editing the wording automatically voids the sign-off.
- **Epistemic blockers vs. hygiene TODOs:** Clearance is blocked by open `epistemic` findings and unmapped Major findings. Mechanical-category findings (`Documentation & schema fidelity`, `Code quality`) and Minor findings can route to non-blocking `hygiene_todos` without human sign-off, whereas Major findings in the five epistemic categories require either resolution or an explicit human waiver (`--waive-hygiene-by`) bound to `finding_hash`.
- **Explicit crystallization eligibility check (`gate-crystallize`):** `claim_ledger.py gate-crystallize <IDs>` is a per-claim eligibility check invoked by the crystallization workflow (it does not intercept arbitrary file writes to `.living/findings/`). It returns a pass/fail exit status for the requested claims — permitting `standing`, `contingent` (which must carry accepted caveats verbatim), and eligible `conjecture` claims (labeled exploratory), while rejecting `open`, `retracted`, drifted, or epistemically blocked claims (and enforcement-mode provenance or receipt failures).

---

## What a Claim Actually Is — and What Lives Inside the DAG

`.living/claims.json` does **not** duplicate the full text of a paper or translate prose into formal symbols. Each claim's `title` is a concise label; the **actual claim is plain scientific prose inside the report**, anchored by an invisible HTML comment (`<!-- claim:C1 -->`).

In practice, claims sit at the **Results-subsection / major-figure level** (typically ~3 claims per analysis, or 10–15 across a multi-study synthesis): coarse enough to keep overhead low, yet fine enough that modifying one dataset or helper script reopens only the affected subsections while leaving untouched branches cryptographically frozen.

### Anchored prose in a report (`NOTE.md`)

```markdown
<!-- claim:C1 -->
## What changes under the intervention?

Across <!-- val:n_eval -->4,096<!-- /val --> held-out evaluation units at
noise scale <!-- param:config.json:noise -->0.2<!-- /param -->, the treatment
contrast is <!-- val:primary_effect fmt=.4f -->0.1014<!-- /val --> using
<!-- spec:estimator -->paired split-unit evaluation<!-- /spec -->.
Empirical context follows <!-- cite:D01 -->Author et al. (2026), GSE000000<!-- /cite -->.
```

### Corresponding node in `.living/claims.json`

```json
{
  "id": "C1",
  "title": "Treatment improves primary outcome on held-out units",
  "declared_state": "asserted",
  "report": "analysis/study/NOTE.md",
  "section": "1",
  "depends_on": {
    "claims": [],
    "scripts": ["analysis/study/scripts/model.py", "analysis/study/dvc.yaml"],
    "tables": ["analysis/study/outputs/summary.csv"],
    "checks": ["analysis/study/scripts/test_invariants.py"],
    "value_files": ["analysis/study/outputs/numbers.json"],
    "data_assets": ["D01"]
  },
  "access_checks": [
    {
      "kind": "disjoint_certified",
      "left": "analysis/study/outputs/access.json#training",
      "right": "analysis/study/outputs/access.json#evaluation"
    },
    {
      "kind": "count_equals_value",
      "record": "analysis/study/outputs/access.json#evaluation",
      "value_key": "n_eval",
      "value_file": "analysis/study/outputs/numbers.json"
    }
  ],
  "cleared_hash": "sha256:8529982e...",
  "cleared_at": "2026-12-15T01:34:11Z",
  "cleared_by_review": ".living/outputs/reviews/2026-12-14-verification.md"
}
```

### Core sections in `.living/claims.json`

1. **`verification`** — Enforcement policy (`provenance`: `advisory` | `no-contradictions` | `strict`, `check_receipts`: `advisory` | `required`), defaulting to `advisory` and configurable globally or per claim.
2. **`data_assets`** — Named datasets with `ok`/`flagged` status, local paths, and optional `source_file` (`data/metadata/<dataset>/source.json`).
3. **`claims[]`** — Claim nodes linking anchored prose sections to `depends_on` (upstream claims, scripts, tables, value files, checks, data assets), opt-in `access_checks`, bound `findings[]`, human-signed `assumptions[]`, and clearance hashes.
4. **`check_receipts`** — Per-claim execution receipts (`mutated_artifacts: []`, `stdout_sha256`, and for `pytest`/`unittest`, `passed_count > 0`, `failed_count: 0`, `skipped_count`; `null` test counts for plain Python/`Rscript`) pinned to `evidence_hash == evidence_hash_after`.
5. **`review_snapshots`** — Frozen per-claim `evidence_hashes` and `non_prose_hashes` persisted by `plan-review --write` before review begins.
6. **`ingested_reviews`, `hygiene_todos`, & `unmapped_findings`** — Audit trail linking each review report's SHA-256 and `.meta.json` dispatch metadata to the snapshot it verified, plus non-blocking hygiene TODOs and unmapped findings that block clearance until bound.

### How staleness propagates across the DAG

```mermaid
flowchart LR
    C1["C1 · Baseline A<br/>(stays standing)"] --> C4["C4 · Extension A<br/>(stays standing)"]
    C2["C2 · Baseline B<br/>(! script edited -> open)"] --> C3["C3 · Primary Model<br/>(! upstream_open:C2)"]
    C3 --> C5["C5 · Cross-Dataset Synthesis<br/>(! upstream_open:C3)"]
    C4 --> C5
```

When a tracked script behind `C2` changes (or an open epistemic blocker or unmapped Major finding attaches to `C2`), `claim_ledger.py check` flips `C2` to `open` and automatically propagates `! upstream_open` into `C3` and `C5` while leaving `C1` and `C4` cryptographically `standing` — focusing re-execution and re-review strictly on the affected subgraph.

---

## Real-World Field Performance

Across **four active research repositories** spanning distinct domains — **bioinformatic analysis**, **theory development**, **multi-organ benchmark analysis**, and **genetics and proteomics analysis**, run across both Antigravity and Codex (December 2026 field snapshot) — the system has governed:

| Metric | Observed Across 4 Live Repositories |
| --- | ---: |
| Claim ledgers maintained | **61** |
| Claims cleared through verified snapshots | **195 / 195** |
| Snapshot-bound executable test receipts | **85** |
| Declared-step workflow exports (DVC) | **90** |
| Independent multi-specialist subagent reviews (`.meta.json`) | **71** |
| Distinct Major findings caught & resolved in ledgers | **43 / 43** *(277 distinct findings total)* |

### Representative catches in live work

Rather than acting as passive logging, the combined harness repeatedly caught substantive defects and blocked premature crystallization until remediated and re-verified on fresh snapshots:

- **Cross-claim methodological break caught via boundary context (bioinformatic analysis):** `plan-review` fed cleared upstream claims into a scoped downstream review, exposing asymmetric preprocessing across two comparative arms that had reversed a headline readout contrast.
- **Signal-suppressing feature truncation & biological confounders (bioinformatic analysis):** Independent specialist passes with raw-data recomputation caught feature-space truncation suppressing measured signal **1.9×–3.4×** relative to full-scale feature sets, ambient-contamination artifacts breaking negative controls, progenitor admixture driving most of a primary readout, and global pre-split preprocessing leakage — while `gate-crystallize` kept pre-remediation numbers out of `.living/findings/` until fixed and cleared.
- **Silent pipeline and leakage bugs under high-cadence iteration (benchmark & genetics/proteomics analyses):** Sustained multi-day runs (59 ledgers and 62 independent subagent reviews across two projects in six days) caught indirect class leakage during centering (altering 28 of 541 calls), a silent pandas `.empty` property bug returning booleans instead of summary fractions, an omitted adverse sensitivity result, and a downloader silently swallowing verification failures.
- **Full end-to-end strict stack + hybrid check catch (theory development):** Exercising all four mechanical binding layers together under `provenance: "strict"` and `check_receipts: "required"` — **9 `access_checks`** (`disjoint_certified`, `same_set`, `same_order` over 41 arms, `count_equals_value`), **51 Markdown `val/spec/cite` spans**, **130 registered values**, and **2 live GEO/PubMed/Crossref `source.json` sidecars** (with **3 documented `metadata_overrides`** surfaced in `plan-review`) — the independent review oracle caught that an initial `same_order` check certified a fixed ID list without binding row order to archived outcome arrays, holding affected claims open until all 70 per-arm owner and outcome digests were verified on readback with a permutation-rejection regression test.

### Honest boundaries & current frontier

- **Division of credit:** The independent adversarial review oracle discovered the deep domain confounders; the mechanical kernel proved its value as the enforcement, boundary-scoping, provenance, invalidation, and crystallization harness that made those flaws impossible to silently bypass, drift past, or publish prematurely.
- **Stack coverage:** Automated verification now covers both Python paired with an offline DVC shim (the deterministic full-stack E2E suite, sanitized session-trace replay, and seeded-trap canary/grader in `tools/canary_repo.py` / `tools/grade_canary.py` / `tools/session_trace_replay.py`) and base-R paired with an offline Snakemake 9 metadata shim (`tools/snakemake_r_canary.py` and `skills/core/scripts/test_e2e_snakemake_r.py`, executed with real `Rscript` in Ubuntu CI). Live multi-phase *field* mileage with real workflow executables is still concentrated on Python + DVC; expanding multi-session real-world field runs on R + Snakemake workflows and rolling strict cohort-identity and citation-grounding checks across additional repositories remain active priorities.

---

## Further Reference

- **Complete ledger specification & CLI reference:** [`skills/core/references/claim-ledger.md`](../skills/core/references/claim-ledger.md)
- **Declared workflow setup (DVC & Snakemake):** [`skills/core/references/workflow-guide.md`](../skills/core/references/workflow-guide.md)
- **Data lineage, observer journal, and provenance index:** [`skills/core/references/data-lineage.md`](../skills/core/references/data-lineage.md)
- **Empirical lineage audit & evidence-first roadmap:** [`docs/plans/evidence-first-audit-2026-12-19.md`](plans/evidence-first-audit-2026-12-19.md) and [`docs/plans/evidence-first-lineage.md`](plans/evidence-first-lineage.md)
- **Registered values, locators, and `access.json`:** [`skills/core/references/report-values-guide.md`](../skills/core/references/report-values-guide.md)
- **Independent multi-specialist review protocol:** [`skills/review/SKILL.md`](../skills/review/SKILL.md)
- **Promoting learnings into structural tests:** [`skills/harden/SKILL.md`](../skills/harden/SKILL.md)
