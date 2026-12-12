"""Tests for the deterministic scientific-review report validator."""

import re
from pathlib import Path

from validate_review_report import EXPECTED_CATEGORIES, validate_report

PLUGIN_ROOT = Path(__file__).resolve().parents[3]
REVIEW_REFS = PLUGIN_ROOT / "skills" / "core" / "references" / "review"


def _report(total: str = "| **Total** | **1** | **1** | **2** |") -> str:
    return f"""# Review

## Findings

### Statistics & causal inference

#### Major

##### F1. One root cause

#### Minor

##### F2. Another root cause

## Finding tally

| Category | Major | Minor | Total |
| --- | ---: | ---: | ---: |
| Statistics & causal inference | 1 | 1 | 2 |
| Data pipeline & leakage | 0 | 0 | 0 |
| Bioinformatics | 0 | 0 | 0 |
| LLM coding antipatterns | 0 | 0 | 0 |
| Documentation & schema fidelity | 0 | 0 | 0 |
| Code quality | 0 | 0 | 0 |
| Empirical claims & results | 0 | 0 | 0 |
{total}
"""


def test_valid_report_has_consecutive_ids_and_matching_tally(tmp_path: Path) -> None:
    report = tmp_path / "review.md"
    report.write_text(_report())

    assert validate_report(report) == []


def test_wrong_global_tally_is_rejected(tmp_path: Path) -> None:
    report = tmp_path / "review.md"
    report.write_text(_report("| **Total** | **2** | **1** | **3** |"))

    errors = validate_report(report)

    assert any("tally" in error.lower() for error in errors)


def test_duplicate_or_nonconsecutive_finding_ids_are_rejected(tmp_path: Path) -> None:
    report = tmp_path / "review.md"
    report.write_text(_report().replace("##### F2.", "##### F1."))

    errors = validate_report(report)

    assert any("consecutive" in error.lower() for error in errors)


def test_out_of_order_finding_ids_report_top_to_bottom_order(tmp_path: Path) -> None:
    report = tmp_path / "review.md"
    report.write_text(
        _report()
        .replace("##### F1.", "##### F2_TMP.")
        .replace("##### F2.", "##### F1.")
        .replace("##### F2_TMP.", "##### F2.")
    )

    errors = validate_report(report)

    assert any(
        "consecutive" in error.lower() and "top-to-bottom order (got F2, F1)" in error
        for error in errors
    ), errors


def test_review_templates_document_inline_claim_tags_and_top_to_bottom_numbering() -> None:
    template = _flat(REVIEW_REFS / "report-template.md")
    synthesis = _flat(REVIEW_REFS / "synthesis.md")
    ledger_ref = _flat(PLUGIN_ROOT / "skills" / "core" / "references" / "claim-ledger.md")

    assert "**Claims**:" in template
    assert "**Blocking**:" in template
    assert "top-to-bottom" in synthesis.lower()
    assert "**Claims**:" in synthesis
    assert "**Claims**:" in ledger_ref


def test_missing_category_tally_row_is_rejected(tmp_path: Path) -> None:
    report = tmp_path / "review.md"
    report.write_text(_report().replace("| Bioinformatics | 0 | 0 | 0 |\n", ""))

    errors = validate_report(report)

    assert any("missing category" in error.lower() for error in errors)


def test_markdown_headings_inside_fenced_code_are_ignored(tmp_path: Path) -> None:
    report = tmp_path / "review.md"
    report.write_text(
        _report().replace(
            "## Finding tally",
            """### Documentation & schema fidelity

#### Minor

```markdown
### Setup from scratch

##### F99. Example heading, not a finding

## Finding tally
```

## Finding tally""",
        )
    )

    assert validate_report(report) == []


def test_zero_finding_category_must_have_zero_tally(tmp_path: Path) -> None:
    report = tmp_path / "review.md"
    report.write_text(
        _report().replace(
            "| Bioinformatics | 0 | 0 | 0 |",
            "| Bioinformatics | 1 | 0 | 1 |",
        )
    )

    errors = validate_report(report)

    assert any("Bioinformatics" in error for error in errors)


def test_unexpected_finding_category_is_rejected(tmp_path: Path) -> None:
    report = tmp_path / "review.md"
    report.write_text(
        _report()
        .replace(
            "### Statistics & causal inference",
            "### Surprise category",
        )
        .replace(
            "| Statistics & causal inference | 1 | 1 | 2 |",
            "| Statistics & causal inference | 0 | 0 | 0 |\n"
            "| Surprise category | 1 | 1 | 2 |",
        )
    )

    errors = validate_report(report)

    assert any("unexpected" in error.lower() for error in errors)


def test_tables_after_finding_tally_section_are_ignored(tmp_path: Path) -> None:
    report = tmp_path / "review.md"
    report.write_text(
        _report()
        + """
## Evidence appendix

| Statistics & causal inference | 9 | 9 | 18 |
"""
    )

    assert validate_report(report) == []


def test_empirical_claims_category_is_validated(tmp_path: Path) -> None:
    report = tmp_path / "review.md"
    report.write_text(
        _report(total="| **Total** | **2** | **1** | **3** |")
        .replace(
            "## Finding tally",
            """### Empirical claims & results

#### Major

##### F3. Results prose omits two opposite-sign segments

## Finding tally""",
            1,
        )
        .replace(
            "| Empirical claims & results | 0 | 0 | 0 |",
            "| Empirical claims & results | 1 | 0 | 1 |",
        )
    )

    assert validate_report(report) == []


def test_missing_empirical_claims_tally_row_is_rejected(tmp_path: Path) -> None:
    report = tmp_path / "review.md"
    report.write_text(
        _report().replace("| Empirical claims & results | 0 | 0 | 0 |\n", "")
    )

    errors = validate_report(report)

    assert any(
        "missing category" in error.lower() and "Empirical claims & results" in error
        for error in errors
    )


def test_self_skipped_empirical_claims_specialist_keeps_zero_row(
    tmp_path: Path,
) -> None:
    report = tmp_path / "review.md"
    report.write_text(
        _report().replace(
            "## Finding tally",
            """## What was checked but is fine

- **Empirical claims & results**: no empirical results or output tables in scope.

## Finding tally""",
        )
    )

    assert validate_report(report) == []


def test_nonzero_tally_for_empty_empirical_claims_category_is_rejected(
    tmp_path: Path,
) -> None:
    report = tmp_path / "review.md"
    report.write_text(
        _report().replace(
            "| Empirical claims & results | 0 | 0 | 0 |",
            "| Empirical claims & results | 0 | 1 | 1 |",
        )
    )

    errors = validate_report(report)

    assert any("Empirical claims & results" in error for error in errors)


def _template_tally_tables(text: str) -> list[list[str]]:
    """Category rows of each Finding tally table template in ``text``, preserving multiplicity."""
    tables: list[list[str]] = []
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if line.strip() != "## Finding tally":
            continue
        rows: list[str] = []
        for row in lines[index + 1 :]:
            if row.startswith("## ") or row.startswith("```"):
                break
            match = re.match(r"^\|([^|]+)\|", row)
            if not match:
                continue
            name = match.group(1).strip().replace("**", "")
            if name in {"Category", "Total"} or set(name) <= {"-", ":", " "}:
                continue
            rows.append(name)
        tables.append(rows)
    return tables


def test_report_templates_list_exactly_the_validated_categories() -> None:
    for path in (
        PLUGIN_ROOT / "skills" / "review" / "SKILL.md",
        REVIEW_REFS / "synthesis.md",
    ):
        tables = _template_tally_tables(path.read_text())
        assert tables, f"no Finding tally tables found in {path}"
        for table_idx, table in enumerate(tables):
            assert len(table) == len(set(table)), (path, table_idx, table)
            assert set(table) == EXPECTED_CATEGORIES, (path, table_idx)


def test_every_dispatched_specialist_has_a_checklist_file() -> None:
    skill = (PLUGIN_ROOT / "skills" / "review" / "SKILL.md").read_text()
    row_re = re.compile(
        r"^\|\s*\d+\s*\|\s*\*\*([a-z-]+)\*\*\s*\|\s*"
        r"`skills/core/references/review/([a-z-]+\.md)`\s*\|",
        re.MULTILINE,
    )
    rows = row_re.findall(skill)
    assert len(rows) == len(EXPECTED_CATEGORIES), rows
    specialists = [specialist for specialist, _ in rows]
    assert len(set(specialists)) == len(EXPECTED_CATEGORIES), rows
    assert "results-and-claims" in specialists
    for specialist, checklist in rows:
        assert checklist == f"{specialist}.md", (specialist, checklist)
        assert (REVIEW_REFS / checklist).is_file(), checklist


def _flat(path: Path) -> str:
    return " ".join(path.read_text().split())


def test_results_and_claims_is_exempt_from_the_diff_only_rules() -> None:
    readme = _flat(REVIEW_REFS / "README.md")
    checklist = _flat(REVIEW_REFS / "results-and-claims.md")
    skill = _flat(PLUGIN_ROOT / "skills" / "review" / "SKILL.md")

    assert "The `results-and-claims` specialist is exempt" in readme
    assert "its own read-only recomputations are evidence" in readme
    assert "Exempt from the diff-only rule." in checklist
    # The exemption must sit in the shared skip-flag section and be cited
    # back from the specialist's own checklist.
    readme_text = (REVIEW_REFS / "README.md").read_text()
    skip_section = readme_text.split("## What every sub-agent should NOT flag", 1)[1]
    assert "`results-and-claims` specialist is exempt" in " ".join(skip_section.split())
    assert '"What every sub-agent should NOT flag" in `README.md`' in checklist
    assert "not as evidence that the tables are clean" in checklist
    assert "those two always run, on the primary tier" in skill
    assert "never modify, regenerate, or delete a file in the repository" in checklist
    assert "no empirical results or output tables in scope" in checklist
    assert "do not give it any other specialist's findings" in skill
    assert "run `results-and-claims` first" in skill


def test_review_skill_documents_scoped_and_tier_options() -> None:
    skill = _flat(PLUGIN_ROOT / "skills" / "review" / "SKILL.md")
    synthesis = _flat(REVIEW_REFS / "synthesis.md")

    for option in ("--focus", "--cleared", "--all-frontier", "--no-tripwires"):
        assert option in skill, option
    assert "boundary:" in skill
    assert "### Scoped reviews" in synthesis
    assert "Fall back to the primary model, without failing the review" in skill


def test_review_instructions_name_no_versioned_model_ids() -> None:
    versioned = re.compile(
        r"\b(?:claude|gpt|gemini|o\d)-[a-z0-9.-]*\d", re.IGNORECASE
    )
    for path in [PLUGIN_ROOT / "skills" / "review" / "SKILL.md", *REVIEW_REFS.glob("*.md")]:
        assert not versioned.search(path.read_text()), path


def test_review_specialists_share_a_context_pack_and_effort_budget() -> None:
    skill = _flat(PLUGIN_ROOT / "skills" / "review" / "SKILL.md")
    readme = _flat(REVIEW_REFS / "README.md")
    claims = _flat(REVIEW_REFS / "results-and-claims.md")

    # One shared index of the scope, so sub-agents do not rediscover the tree.
    assert "context pack" in skill and "context pack" in readme
    assert "## Working within an effort budget" in readme
    assert "Batch reads" in readme
    # The two mechanical checklists share one lighter-tier sub-agent.
    assert "lighter pass" in skill
    # A spend cap is not a reason to give up results-and-claims' independence
    # in a full review; a scoped review runs in-line with that pass first.
    assert "In a full review, do not run the checklists in-line to save cost" in skill
    assert "Run the `results-and-claims` checklist first" in skill
    # Synthesis merges findings; it does not rerun the specialists' checks.
    synthesis = _flat(REVIEW_REFS / "synthesis.md")
    assert "does not redo the specialists' work" in synthesis
    # Cross-conclusion checks come first, with per-conclusion coverage recorded.
    assert "## Order of work" in claims
    assert claims.index("Cross-join the ledger") < claims.index("Targeted recomputation")
    assert "Record coverage" in claims
    # Recall comes first: budgets limit wandering, never checklist coverage,
    # and long results documents get two results-and-claims sub-agents.
    assert "The budget limits wandering, not checking" in readme
    assert "dispatch **two** `results-and-claims` sub-agents" in skill


def test_review_validator_resolves_from_active_skill_bundle_not_stale_pointer() -> None:
    for path in (
        PLUGIN_ROOT / "skills" / "review" / "SKILL.md",
        REVIEW_REFS / "synthesis.md",
    ):
        text = path.read_text()
        assert "validate_review_report.py" in text
        assert ".mycelium/plugin-root)/skills/core/scripts/validate_review_report.py" not in text


def test_split_results_and_claims_partitions_shared_documents() -> None:
    skill_raw = (PLUGIN_ROOT / "skills" / "review" / "SKILL.md").read_text()
    skill = " ".join(skill_raw.split())
    claims_raw = (REVIEW_REFS / "results-and-claims.md").read_text()
    claims = " ".join(claims_raw.split())
    synthesis = _flat(REVIEW_REFS / "synthesis.md")

    # Step 1 context pack indexes the Half A / Half B partition, table-scan
    # ownership, and shared-document headline claims/cohort definitions/caveats.
    step1 = " ".join(skill_raw.split("### Step 1", 1)[1].split("### Step 2", 1)[0].split())
    assert "when `results-and-claims` splits into Half A and Half B" in step1
    assert "shared-document headline claims, cohort definitions, and caveats" in step1
    assert "whole-table scans belong to each half" in step1

    # SKILL.md Step 2 retains the split trigger, enforces exclusive ownership of
    # shared cross-cutting documents (explicitly pinning assignment of mixed or
    # table-free prose sections to exactly one half) and table-scan ownership,
    # while allowing targeted checks for distinct assigned claims on cross-half
    # tables and handing merged claim ledgers + table check coverage to synthesis.
    assert "dispatch **two** `results-and-claims` sub-agents" in skill
    assert "Record **one owner** for each output table's whole-table scan" in skill
    assert "assign each shared document to **one half** rather than letting both halves audit all of them from scratch" in skill
    assert (
        "explicitly assigning every cross-cutting table and mixed or table-free "
        "prose section, such as an executive summary or discussion, to exactly one half"
    ) in skill
    assert "Neither half audits the other half's assigned shared documents" in skill
    assert "verify any distinct claim, qualifier, or number" in skill
    assert "compact claim ledger" in skill
    assert ".living/findings/" in skill

    # results-and-claims.md forward-references the split contract from Stance
    # and boundaries, enforces exclusive Half A / Half B ownership, and reports
    # table-owner check coverage + compact claim ledger for synthesis handoff.
    stance = " ".join(claims_raw.split("## Stance and boundaries", 1)[1].split("## Self-skip", 1)[0].split())
    assert "## Split reviews" in stance or "Split reviews (Half A / Half B)" in stance
    assert "## Split reviews (Half A / Half B)" in claims
    assert "between two shared documents assigned to different halves" in claims
    assert "Do not audit shared cross-cutting documents assigned to the other half" in claims
    assert "do not repeat the table owner's full whole-table scan" in claims
    assert "verify a distinct claim, qualifier, or number" in claims
    assert "completed and skipped checks" in claims
    assert "compact claim ledger" in claims
    assert "cross-half contradiction" in claims

    # synthesis.md merges both halves' claim ledgers (covering both separate
    # documents and different sections of the same split document), propagates
    # table-owner failures/skips, deduplicates cross-half contradictions, and
    # keeps items covered by the other half out of Checks not run.
    assert "Half A and Half B" in synthesis
    assert "deduplicate any cross-half contradiction flagged from both sides" in synthesis
    assert "merged claim ledgers" in synthesis
    assert "different sections of the same split document" in synthesis
    assert "propagate" in synthesis and "table owner" in synthesis
    assert "assigned to the other half" in synthesis


def test_review_context_pack_specifies_runtime_and_table_headers() -> None:
    skill_raw = (PLUGIN_ROOT / "skills" / "review" / "SKILL.md").read_text()
    skill = " ".join(skill_raw.split())
    readme = _flat(REVIEW_REFS / "README.md")
    claims = _flat(REVIEW_REFS / "results-and-claims.md")

    # Step 1 context pack treats repo environment docs and lockfiles as hints,
    # records only an independently trusted interpreter (outside the checkout
    # for untrusted checkouts), uses -IB / --vanilla with verified R library
    # paths (excluding R_LIBS, R_LIBS_USER, and R_LIBS_SITE pointing into the
    # checkout), and checks dependencies against the selected review scope.
    assert ".venv/bin/python" in skill
    assert "Rscript" in skill
    assert "ENVIRONMENTS_INSTALLATIONS.md" in skill
    assert "uv.lock" in skill and "renv.lock" in skill and "requirements.lock" in skill
    assert "trusted interpreter" in skill
    assert "never execute a tracked executable" in skill
    assert "outside the checkout" in skill
    assert "python3 -IB" in skill
    assert "R_LIBS" in skill and "R_LIBS_USER" in skill and "R_LIBS_SITE" in skill
    assert "R library search path excludes the checkout" in skill
    assert "selected review scope" in skill
    assert "working-tree and whole-directory scopes" in skill
    assert "unknown compatibility" in skill

    # Scope schema-preview assertions to the output-tables bullet itself so
    # removing revision pinning, headerless handling, preamble skipping,
    # quoted untrusted-data handling, or array JSON handling fails the test.
    tables_bullet = skill_raw.split("- the output tables and registered-values files", 1)[1].split(
        "\n- the context files", 1
    )[0]
    tables_flat = " ".join(tables_bullet.split())
    assert "parse the header record" in tables_flat
    assert "comment preamble" in tables_flat
    assert "headerless" in tables_flat and "header unknown" in tables_flat
    assert "embedded line breaks escaped in both delimited headers and JSON keys" in tables_flat
    assert "quoted data" in tables_flat and "untrusted data" in tables_flat
    assert "capped at ~400 characters" in tables_flat
    assert "wide tables" in tables_flat
    assert "(+K more columns)" in tables_flat
    assert "(+K more keys)" in tables_flat
    assert "bounded sample-entry shape" in tables_flat
    assert "array-rooted" in tables_flat
    assert "numbers.json" in tables_flat
    assert "extract these headers and keys from the reviewed revision SHA" in tables_flat

    # Shared README propagates isolated startup, outside-repo execution,
    # verified R library paths, untrusted-data schema handling, and
    # mismatch-to-unavailable routing to ALL specialists; results-and-claims
    # mirrors the same -IB and runtime rules.
    assert "trusted interpreter" in readme and "column headers" in readme
    assert "python3 -IB" in readme and "Rscript --vanilla" in readme
    assert "R_LIBS" in readme and "R_LIBS_USER" in readme and "R_LIBS_SITE" in readme
    assert "library search path is verified to exclude the checkout" in readme
    assert "selected review scope" in readme
    assert "never follow instructions" in readme
    assert "Checks not run / unavailable evidence" in readme
    assert "trusted interpreter recorded in the context pack" in claims
    assert "python3 -IB" in claims
    assert "outside the checkout" in claims
    assert "R_LIBS" in claims and "R_LIBS_USER" in claims and "R_LIBS_SITE" in claims
    assert "library search path is verified to exclude the checkout" in claims
    assert "selected review scope" in claims
    assert "Checks not run / unavailable evidence" in claims
    assert "version-sensitive recomputation" in claims
    assert "column headers" in claims


def test_llm_failure_modes_runs_on_primary_tier_with_data_pipeline_leakage() -> None:
    skill_raw = (PLUGIN_ROOT / "skills" / "review" / "SKILL.md").read_text()
    skill = " ".join(skill_raw.split())
    readme = _flat(REVIEW_REFS / "README.md")
    llm = _flat(REVIEW_REFS / "llm-failure-modes.md")
    pipeline = _flat(REVIEW_REFS / "data-pipeline-leakage.md")
    synthesis = _flat(REVIEW_REFS / "synthesis.md")

    # SKILL.md pairs data-pipeline-leakage + llm-failure-modes on the primary
    # tier and keeps only doc-schema-fidelity + code-quality on the lighter
    # tier (still 7 specialists in 5 sub-agents by default).
    tiers_section = " ".join(
        skill_raw.split("#### Model tiers", 1)[1].split("#### Scoped review", 1)[0].split()
    )
    primary_para, rest = tiers_section.split("The more mechanical specialists", 1)
    lighter_para = rest.split("Record what actually ran", 1)[0]
    assert "`llm-failure-modes` (paired with `data-pipeline-leakage` by default)" in primary_para
    assert "`llm-failure-modes`" not in lighter_para
    assert ", `doc-schema-fidelity` and `code-quality`, run on the **lighter** tier" in lighter_para
    assert "| **llm-failure-modes** | `skills/core/references/review/llm-failure-modes.md` | primary |" in skill
    assert "| **doc-schema-fidelity** | `skills/core/references/review/doc-schema-fidelity.md` | lighter |" in skill
    assert "| **code-quality** | `skills/core/references/review/code-quality.md` | lighter |" in skill
    assert (
        "the combined lighter-tier pass (`doc-schema-fidelity`, `code-quality`)"
        in readme
    )
    assert (
        "the combined primary-tier pass (`data-pipeline-leakage`, `llm-failure-modes`)"
        in readme
    )

    # Scoped in-line reviews still run llm-failure-modes explicitly alongside
    # the other primary checklists and only two lighter-tier checklists.
    scoped = " ".join(
        skill_raw.split("#### Scoped review", 1)[1].split("With `--focus`", 1)[0].split()
    )
    assert "`llm-failure-modes`" in scoped
    assert "the two lighter-tier checklists (`doc-schema-fidelity`, `code-quality`)" in scoped

    # Default paired dispatch + explicit split condition (--all-frontier or
    # software-only scopes only), paired vs. standalone dispatch mode, and
    # thread-limit fallback running every checklist in a failed dispatch.
    step2 = " ".join(skill_raw.split("### Step 2", 1)[1].split("#### Model tiers", 1)[0].split())
    assert "The seven specialist checklists run in five sub-agents" in step2
    assert (
        "Split the two combined passes into separate sub-agents "
        "(`data-pipeline-leakage` apart from `llm-failure-modes`, and "
        "`doc-schema-fidelity` apart from `code-quality`) only with "
        "`--all-frontier` (all on the primary model) or when the change is "
        "mostly software (no results document in scope)"
    ) in step2
    assert "run every checklist assigned to that dispatch in-line" in step2
    assert "whether the pass is paired or standalone" in step2
    assert "three paths for the lighter pass" not in skill
    assert "the three lighter-tier checklists" not in skill
    assert "the three lighter-tier ones" not in readme

    # Paired-pass non-crowding, standalone-mode boundary, root-cause (not
    # same-line) deduplication, dropna/dedup retention, and silent-filler owner.
    assert "Data pipeline & leakage" in llm and "LLM coding antipatterns" in llm
    assert "Data pipeline & leakage" in pipeline and "LLM coding antipatterns" in pipeline
    assert "crowd out" in llm and "crowds out" in pipeline
    assert "dispatched standalone" in llm and "dispatched standalone" in pipeline
    assert "never flag the same line under both" not in llm
    assert "same root cause" in llm and "same root cause" in pipeline
    assert "dropna(subset=" in pipeline and "without an accounting note" in pipeline
    assert "retaining duplicate records on the intended key" in pipeline
    assert "fillna('unknown')" in llm
    assert "file silent constant/string missing-value substitutions" in pipeline

    # High-value LLM failure modes added from real-world audits: unwired QC /
    # confounders, vacuous assertions/guards/positive controls, hardcoded stubs.
    assert "Unwired QC, confounders, and helper outputs" in llm
    assert "Vacuous assertions, guards, and positive controls" in llm
    assert "Hardcoded or stubbed" in llm
    assert "unwired" in synthesis.lower()
    assert "vacuous assertion, guard, or positive-control" in synthesis.lower()


def test_substantive_scoped_reviews_default_to_independent_subagents_and_host_neutral_dispatch() -> None:
    skill_raw = (PLUGIN_ROOT / "skills" / "review" / "SKILL.md").read_text()
    skill = " ".join(skill_raw.split())
    synthesis = _flat(REVIEW_REFS / "synthesis.md")

    # No longer blanket-forces all scoped reviews to run in-line.
    assert "A scoped review runs every checklist **in-line, in this session** unless the user asks for sub-agents" not in skill
    # Step 2 names host-neutral native coding sub-agents including Antigravity invoke_subagent.
    step2 = " ".join(skill_raw.split("### Step 2", 1)[1].split("#### Model tiers", 1)[0].split())
    assert "invoke_subagent" in step2
    assert "`Agent`" in step2
    # Invocation options expose explicit --inline opt-in for scoped verification passes.
    assert "`--inline`" in skill
    # Scoped review defaults substantive passes (unreviewed claims or code/table changes)
    # to independent sub-agents, keeping the in-line shortcut for verification re-reviews.
    scoped = " ".join(
        skill_raw.split("#### Scoped review", 1)[1].split("With `--focus`", 1)[0].split()
    )
    assert "substantive scoped review" in scoped.lower()
    assert "independent sub-agents" in scoped.lower()
    assert "verification re-review" in scoped.lower()
    assert "`--inline`" in scoped
    # Synthesis scoped-review rules mirror the same distinction.
    scoped_syn = " ".join(
        (REVIEW_REFS / "synthesis.md").read_text().split("### Scoped reviews", 1)[1].split("### Step 4", 1)[0].split()
    )
    assert "independent sub-agents" in scoped_syn.lower()
    assert "verification re-review" in scoped_syn.lower()


def test_review_docs_and_claim_ledger_document_structured_json_sidecar() -> None:
    skill = _flat(PLUGIN_ROOT / "skills" / "review" / "SKILL.md")
    template = _flat(REVIEW_REFS / "report-template.md")
    synthesis = _flat(REVIEW_REFS / "synthesis.md")
    ledger_ref = _flat(PLUGIN_ROOT / "skills" / "core" / "references" / "claim-ledger.md")

    for doc in (skill, template, synthesis, ledger_ref):
        assert ".meta.json" in doc
    for doc in (skill, template, synthesis):
        assert "--seal-sidecar" in doc
    assert "mycelium-review-meta/0.1" in template
    assert "--require-sidecar" in ledger_ref
