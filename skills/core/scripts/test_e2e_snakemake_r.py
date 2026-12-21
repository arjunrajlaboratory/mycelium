"""Deterministic full-stack R + Snakemake E2E integration tests across Claude and Codex.

Drives real Mycelium shell hooks (zero mocked hooks) against a disposable base-R +
2-rule Snakemake canary repository (``tools/snakemake_r_canary.py``), verifying:
- ``SessionStart`` verified ``.mycelium/helper.py`` seeding, ``recall_lessons``, and KNOWLEDGE MAP
- Real ``Rscript`` execution inside ``snakemake --cores 1`` + real ``record_access.R``
  OS-pipe ``register_value.py`` bridge + ``export_declared_steps --root . snakemake``
- Schema-valid ``.living/log/declared-steps/snakemake/*.json`` records matching real
  Snakemake 9 metadata (``workflow_file: null``)
- ``check_md_report --check-sources``, ``dataset_source_check --strict``, and
  ``claim_ledger`` (``sync-declared-deps``, ``run-checks``, ``verify --provenance-mode
  strict`` combining Snakemake declared steps with real ``io_observer`` output hashes,
  ``plan-review``, ``validate_review_report --seal-sidecar``,
  ``ingest-review --require-sidecar``, ``gate-crystallize C1``)
- Direct ``Rscript analysis/canary_r/scripts/03_postcheck.R`` static input/output
  lineage tracking and post-note work ordering before ``Stop`` (block -> verified helper
  retry -> accept)
- Strict flushed ``manifest_v2`` invariants (``Snakefile`` + ``03_postcheck.R`` actions,
  ``no-known-overlap`` observations, ``pre-run-proven`` script hashes, exact ``fit_summary.json`` /
  ``numbers.json`` / ``access.json`` / ``test.csv`` / ``postcheck.csv`` SHA-256s, 0 skips,
  0 lingering ``io/notes/`` or ``io/open/``, 0 inline ``note_hashes``, 5-heading handoff,
  finalized ``LOG_REGISTRY.md``)
- Post-flush strict ``claim_ledger verify`` passing, followed by unconfounded upstream
  ``qc_summary.json`` drift (``ambiguous_workflow_step_drifted``) and ``qc_clean.csv``
  tamper (``access_source_stale`` + ``ambiguous_workflow_step_drifted``).
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.platform

SCRIPTS_DIR = Path(__file__).resolve().parent
PLUGIN_ROOT = SCRIPTS_DIR.parent.parent.parent
TOOLS_DIR = PLUGIN_ROOT / "tools"

for _path in (SCRIPTS_DIR, TOOLS_DIR):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import mycelium_helper as mh  # noqa: E402
import review_report_meta as rrm  # noqa: E402
import session_trace_replay as trace_replay  # noqa: E402
import snakemake_r_canary  # noqa: E402
import test_e2e_full_lifecycle as e2e_base  # noqa: E402

_HAS_RSCRIPT = shutil.which("Rscript") is not None
_REQUIRE_R = os.environ.get("MYCELIUM_REQUIRE_R") == "1"

_R_HANDOFF_MARKER = (
    "Executed the two-rule R + Snakemake canary workflow, exported Snakemake declared steps, "
    "verified base-R OLS bindings via record_access.R, and cleared claim C1."
)
_R_REQUIRED_HANDOFF_HEADINGS = (
    "## What was worked on",
    "## Key decisions made",
    "## Blockers & surprises",
    "## Current state",
    "## Next steps",
)
_R_VALID_HANDOFF = (
    "## What was worked on\n"
    f"- {_R_HANDOFF_MARKER}\n\n"
    "## Key decisions made\n"
    "- Kept 40/20 base-R train/test split disjointness certified via record_access.R and strict provenance.\n\n"
    "## Blockers & surprises\n"
    "- None.\n\n"
    "## Current state\n"
    "- All Snakemake rules, Rscript outputs, declared steps, review sidecar, and claim checks are green.\n\n"
    "## Next steps\n"
    "- None.\n"
)


_EXPECTED_SNAKEMAKE_INPUTS = {
    "canary_r_qc": {
        "data/raw/synthetic_cohort_r.csv",
        "analysis/canary_r/scripts/01_qc.R",
        "analysis/canary_r/params.yaml",
    },
    "canary_r_fit": {
        "analysis/canary_r/outputs/qc_clean.csv",
        "analysis/canary_r/outputs/train.csv",
        "analysis/canary_r/outputs/test.csv",
        "analysis/canary_r/outputs/qc_summary.json",
        "analysis/canary_r/scripts/02_fit.R",
        "analysis/canary_r/params.yaml",
        "analysis/_lib/record_access.R",
        "analysis/_lib/register_value.py",
    },
}


def _assert_snakemake_declared_steps(repo: Path) -> None:
    decl_dir = repo / ".living" / "log" / "declared-steps" / "snakemake"
    decl_files = sorted(decl_dir.glob("*.json"))
    assert {p.stem for p in decl_files} == {"canary_r_qc", "canary_r_fit"}, decl_files
    expected_outputs = {
        "canary_r_qc": {
            "analysis/canary_r/outputs/qc_clean.csv",
            "analysis/canary_r/outputs/train.csv",
            "analysis/canary_r/outputs/test.csv",
            "analysis/canary_r/outputs/qc_summary.json",
        },
        "canary_r_fit": {
            "analysis/canary_r/outputs/fit_summary.json",
            "analysis/canary_r/outputs/numbers.json",
            "analysis/canary_r/outputs/access.json",
        },
    }
    for dp in decl_files:
        doc = json.loads(dp.read_text(encoding="utf-8"))
        e2e_base._validate_provenance_def("declared_steps", doc)
        assert doc["tool"] == "snakemake"
        assert len(doc["steps"]) == 1, doc
        st = doc["steps"][0]
        rname = st["step"]
        assert rname in expected_outputs, rname
        assert st["workflow_file"] is None, st
        assert {i["path"] for i in st["inputs"]} == _EXPECTED_SNAKEMAKE_INPUTS[rname], st["inputs"]
        assert {o["path"] for o in st["outputs"]} == expected_outputs[rname], st["outputs"]
        assert all(i["hash_status"] == "matches-run" for i in st["inputs"]), st["inputs"]


def _assert_all_bindings_verified(c1: dict[str, Any]) -> None:
    assert c1["contradictions"] == [], c1
    for bucket in ("value_bindings", "markdown_bindings", "access_bindings", "metadata_bindings"):
        assert c1[bucket], (bucket, c1)
        assert all(b.get("status") == "verified" for b in c1[bucket]), (bucket, c1[bucket])


def _fit_table_entry(doc: dict[str, Any]) -> dict[str, Any]:
    tables = doc["provenance"]["claims"]["C1"]["tables"]
    matches = [t for t in tables if t.get("table") == "analysis/canary_r/outputs/fit_summary.json"]
    assert len(matches) == 1, tables
    return matches[0]


def _assert_strict_verify_r_c1(stdout_json: str) -> None:
    doc = json.loads(stdout_json)
    assert doc["passed"] is True, doc
    c1 = doc["provenance"]["claims"]["C1"]
    assert c1["status"] == "verified", c1
    fit_entry = _fit_table_entry(doc)
    assert fit_entry["status"] == "verified", fit_entry
    assert fit_entry.get("code") == "observed_sole_script_verified", fit_entry
    assert fit_entry.get("script") == "Snakefile", fit_entry
    _assert_all_bindings_verified(c1)


def _obs_changes(obs: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        entry
        for bucket in ("created", "modified", "rewritten")
        for entry in ((obs.get("changes") or {}).get(bucket) or [])
        if isinstance(entry, dict)
    ]


@pytest.mark.skipif(not _HAS_RSCRIPT and not _REQUIRE_R, reason="R is not installed")
@pytest.mark.parametrize("host", ["claude", "codex"])
def test_full_stack_snakemake_r_e2e_claude_and_codex(tmp_path: Path, host: str) -> None:
    """Full-stack R + Snakemake + BioLean + io_observer + Stop E2E across Claude and Codex."""
    if not _HAS_RSCRIPT:
        pytest.fail("Rscript is required when MYCELIUM_REQUIRE_R=1")

    repo = snakemake_r_canary.create_snakemake_r_canary_repo(
        tmp_path / f"canary-r-{host}", plugin_root=PLUGIN_ROOT
    )
    shim_bin = tmp_path / f"shim-r-{host}"
    snakemake_r_canary.make_snakemake_shim(shim_bin)
    driver = e2e_base._HostEnvelopeDriver(host, repo, tmp_path, shim_bin)
    driver.env["MYCELIUM_PYTHON"] = sys.executable
    sid = f"e2e-r-{host}-primary"

    # 1. SessionStart
    start_out = driver.session_start(sid)
    start_ctx = start_out.get("hookSpecificOutput", {}).get("additionalContext", "")
    assert (repo / ".mycelium" / "helper.py").read_bytes() == mh.LAUNCHER_SHIM_BYTES
    assert "KNOWLEDGE MAP" in start_ctx
    assert "recall_lessons" in start_ctx, start_ctx

    # 2. Run Snakemake as an isolated single command (so io_observer attributes its output
    #    hashes with call_isolation=isolated for strict Snakemake provenance), then export declared steps.
    _smk_proc, smk_ctx, smk_call_id = driver.run_bash_call(sid, "snakemake --cores 1")
    assert "MYCELIUM POST-ACTION PROTOCOL:" in smk_ctx, smk_ctx
    driver.run_bash_call(sid, "python3 .mycelium/helper.py export_declared_steps --root . snakemake")
    _assert_snakemake_declared_steps(repo)

    # 3. Full BioLean checks via `.mycelium/helper.py`.
    md_proc, _, _ = driver.run_bash_call(
        sid,
        "python3 .mycelium/helper.py check_md_report analysis/canary_r/REPORT.md --check-sources --json",
    )
    md_json = json.loads(md_proc.stdout)
    assert md_json["summary"]["checked_spans"] == 6 and md_json["findings"] == [], md_json

    src_proc, _, _ = driver.run_bash_call(
        sid,
        "python3 .mycelium/helper.py dataset_source_check check --repo . --strict --json analysis/canary_r/REPORT.md",
    )
    src_json = json.loads(src_proc.stdout)
    assert src_json["passed"] is True, src_json
    assert src_json["source_files"] == ["data/metadata/synthetic_cohort_r/source.json"], src_json

    driver.run_bash_call(
        sid,
        "python3 .mycelium/helper.py claim_ledger sync-declared-deps --write && "
        f"python3 .mycelium/helper.py claim_ledger run-checks --python {shlex.quote(sys.executable)} --write",
    )
    # Mid-session (before Stop flushes the lineage manifest), Snakemake outputs are `at-export`
    # (Snakemake does not hash outputs), so strict mode properly flags `unattributed_bash_write`
    # for the unconsolidated session while advisory mode verifies all BioLean bindings with 0 contradictions.
    mid_strict, _, _ = driver.run_bash_call(
        sid,
        "python3 .mycelium/helper.py claim_ledger verify --provenance-mode strict --check-mode required --json",
        expect_exit=1,
    )
    mid_strict_doc = json.loads(mid_strict.stdout)
    assert mid_strict_doc["passed"] is False, mid_strict_doc
    mid_c1 = mid_strict_doc["provenance"]["claims"]["C1"]
    assert mid_c1["contradictions"] == [], mid_c1
    assert any(u.get("code") == "unattributed_bash_write" for u in mid_c1["unverified"]), mid_c1

    mid_adv, _, _ = driver.run_bash_call(
        sid,
        "python3 .mycelium/helper.py claim_ledger verify --provenance-mode advisory --check-mode required --json",
    )
    mid_adv_doc = json.loads(mid_adv.stdout)
    assert mid_adv_doc["passed"] is True, mid_adv_doc
    _assert_all_bindings_verified(mid_adv_doc["provenance"]["claims"]["C1"])

    # 4. Plan review and write sealed review + sidecar (clearance occurs after Stop flushes lineage).
    plan_proc, _, _ = driver.run_bash_call(
        sid,
        "python3 .mycelium/helper.py claim_ledger plan-review --analysis-dir analysis/canary_r --write --json",
    )
    snapshot = json.loads(plan_proc.stdout)["full_snapshot_hash"]
    rel_review = ".living/outputs/reviews/2026-12-20-canary-r-review.md"
    driver.edit_file_call(
        sid,
        rel_review,
        "# Review — canary_r — 2026-12-20\n\n"
        "**Scope**: full\n"
        f"**Claim ledger snapshot:** {snapshot}\n"
        "**Sub-agents run**: 7 specialists in 5 sub-agents\n\n"
        "## Findings\n\nNo findings.\n\n"
        "## Finding tally\n\n"
        "| Category | Major | Minor | Total |\n"
        "| --- | ---: | ---: | ---: |\n"
        "| Empirical claims & results | 0 | 0 | 0 |\n"
        "| Statistics & causal inference | 0 | 0 | 0 |\n"
        "| Data pipeline & leakage | 0 | 0 | 0 |\n"
        "| Bioinformatics | 0 | 0 | 0 |\n"
        "| LLM coding antipatterns | 0 | 0 | 0 |\n"
        "| Documentation & schema fidelity | 0 | 0 | 0 |\n"
        "| Code quality | 0 | 0 | 0 |\n"
        "| **Total** | **0** | **0** | **0** |\n",
    )
    sidecar_rel = rrm.sidecar_path_for(repo / rel_review).relative_to(repo).as_posix()
    driver.edit_file_call(
        sid,
        sidecar_rel,
        json.dumps(
            {
                "schema_version": rrm.SCHEMA_VERSION,
                "report_sha256": None,
                "snapshot": snapshot,
                "scope": {
                    "kind": "whole_analysis",
                    "analysis": "canary_r",
                    "focus_claims": [],
                    "cleared_claims": [],
                    "focus_paths": [],
                },
                "dispatch": {
                    "mode": "subagents",
                    "specialists_run": 7,
                    "subagents_used": 5,
                    "self_skipped": [],
                    "skipped_specialists": [],
                },
                "findings": [],
            },
            indent=2,
        )
        + "\n",
    )
    driver.run_bash_call(
        sid,
        f"python3 .mycelium/helper.py validate_review_report --seal-sidecar {shlex.quote(rel_review)}",
    )

    # 5. Seed active registry row, then exercise post-note Rscript work ordering before Stop.
    run_dir = repo / ".mycelium" / "run" / host / sid
    active_log_marker = run_dir / "active-session-log.tmp"
    active_log = Path(active_log_marker.read_text(encoding="utf-8").splitlines()[0].strip())
    m_sid = re.search(r"^session_id:\s*(\S+)", active_log.read_text(encoding="utf-8"), re.MULTILINE)
    assert m_sid, active_log.read_text(encoding="utf-8")
    session_log_id = m_sid.group(1)
    active_row = (
        f"| 2026-12-20 | {session_log_id} | canary_r |  |  |  | Completed R + Snakemake canary run. | "
        f"analysis/canary_r/outputs/fit_summary.json | active | canary,snakemake,r | [log]({active_log.name}) |"
    )
    driver.run_bash_call(
        sid,
        "python3 .mycelium/helper.py upsert_registry_row "
        f".living/log/LOG_REGISTRY.md {session_log_id} {shlex.quote(active_row)}",
    )

    decisions_text = (repo / ".living" / "decisions.md").read_text(encoding="utf-8")
    driver.edit_file_call(
        sid,
        ".living/decisions.md",
        decisions_text
        + "\n### [2026-12-20] Base-R held-out OLS specification\n"
        "- **Decision**: Fit `lm(value ~ arm + batch)` strictly on 20 held-out test cells.\n",
    )
    _, _, postcheck_call_id = driver.run_bash_call(
        sid, "Rscript --vanilla analysis/canary_r/scripts/03_postcheck.R"
    )

    # First Stop MUST BLOCK because 03_postcheck.R ran after `.living/decisions.md` was edited,
    # preserving active-session-log.tmp and active registry status while emitting the verified helper command.
    first_stop = driver.stop(sid)
    assert trace_replay._classify_stop_decision(first_stop) == "block", first_stop
    assert active_log_marker.is_file(), "Blocked Stop must preserve active-session-log.tmp"
    assert "| active |" in (repo / ".living" / "log" / "LOG_REGISTRY.md").read_text(encoding="utf-8")
    cmds = re.findall(r"`([^`]*)`", first_stop["reason"])
    assert len(cmds) == 1, first_stop["reason"]
    recorder_prefix = cmds[0].replace(" --help", "")
    assert ".mycelium/helper.py record_living_entry learning" in recorder_prefix, recorder_prefix

    # Compliant retry via verified `.mycelium/helper.py` + 5-section handoff -> second Stop ACCEPTS.
    driver.run_bash_call(
        sid,
        f"{recorder_prefix} "
        "--title 'Base-R postcheck confirmed positive effect' "
        "--category gotcha "
        "--rule 'Record a living note after any post-note Rscript check.' "
        "--applies-when 'Running Rscript sensitivity checks after earlier .living/ edits.' "
        "--not-applies-when 'Read-only inspections.' "
        "--what-happened '03_postcheck.R ran after .living/decisions.md was edited.' "
        "--why-it-matters 'Stop enforces note ordering across Rscript invocations.' "
        "--resolution 'Recorded learning via verified .mycelium/helper.py command.' "
        "--tag canary --tag r --tag snakemake "
        "--mitigation-type structural "
        "--candidate 'test_e2e_snakemake_r.py'",
    )
    (run_dir / "last-session.md").write_text(_R_VALID_HANDOFF, encoding="utf-8")

    second_stop = driver.stop(sid, retry=True)
    assert trace_replay._classify_stop_decision(second_stop) == "accept", second_stop

    # 6. Verify strict flushed manifest_v2, observation, postcheck.csv hash, handoff, and registry invariants.
    manifests = sorted((repo / ".living" / "log" / "data-lineage").glob("*.json"))
    assert len(manifests) == 1, manifests
    manifest = json.loads(manifests[0].read_text(encoding="utf-8"))
    e2e_base._validate_provenance_def("manifest_v2", manifest)
    assert manifest["session_id"] == session_log_id
    assert manifest["skipped"] == [], manifest["skipped"]
    assert manifest["summary"]["observations_missing"] == [], manifest["summary"]
    summary_dump = json.dumps(manifest["summary"])
    assert "<v>" not in summary_dump and "<redacted>" not in summary_dump, summary_dump

    actions = manifest["actions"]
    smk_actions = [a for a in actions if str(a.get("script") or "").endswith("Snakefile")]
    r_actions = [a for a in actions if str(a.get("script") or "").endswith("03_postcheck.R")]
    assert len(smk_actions) == 1, actions
    assert len(r_actions) == 1, actions
    assert len(actions) == 2, actions
    assert sorted(str(a.get("observation_id") or "") for a in actions) == sorted(
        [f"{host}:{smk_call_id}", f"{host}:{postcheck_call_id}"]
    )

    obs_by_key = {(o["host_session_id"], o["observation_id"]): o for o in manifest["observations"]}
    for act in actions:
        assert act["bash_exit"] == 0
        assert act["host"] == host and act["host_session_id"] == sid
        obs = obs_by_key[(sid, act["observation_id"])]
        assert obs["status"] == "no-known-overlap", obs
        assert act.get("observation_status") == obs["status"], (act, obs)
    assert smk_actions[0].get("script_sha256_origin") == "pre-run-proven", smk_actions[0]
    assert r_actions[0].get("script_sha256_origin") == "pre-run-proven", r_actions[0]
    assert r_actions[0].get("call_isolation") == "single-stage", r_actions[0]
    assert r_actions[0].get("script_sha256") == e2e_base._sha256_file(
        repo / "analysis" / "canary_r" / "scripts" / "03_postcheck.R"
    ), r_actions[0]

    # Confirm io_observer captured exact disk SHA-256 hashes for Snakemake outputs (fit_summary, numbers, access).
    smk_obs = obs_by_key[(sid, smk_actions[0]["observation_id"])]
    smk_obs_by_path = {
        c["path"]: (c.get("after") or {}).get("sha256")
        for c in _obs_changes(smk_obs)
        if isinstance(c.get("path"), str)
    }
    for rel_out in (
        "analysis/canary_r/outputs/fit_summary.json",
        "analysis/canary_r/outputs/numbers.json",
        "analysis/canary_r/outputs/access.json",
    ):
        assert smk_obs_by_path.get(rel_out) == e2e_base._sha256_file(repo / rel_out), (
            rel_out,
            smk_obs_by_path,
        )

    # Confirm 03_postcheck.R static R I/O lineage captured BOTH test.csv input AND postcheck.csv output SHA-256s.
    test_csv_sha = e2e_base._sha256_file(repo / "analysis" / "canary_r" / "outputs" / "test.csv")
    assert any(
        inp.get("rel_path") == "analysis/canary_r/outputs/test.csv"
        and inp.get("sha256") == test_csv_sha
        and inp.get("hash_origin") == "pre-run-proven"
        for inp in (r_actions[0].get("inputs") or [])
    ), (test_csv_sha, r_actions[0])

    postcheck_file = repo / "analysis" / "canary_r" / "outputs" / "postcheck.csv"
    expected_sha = e2e_base._sha256_file(postcheck_file)
    r_obs = obs_by_key[(sid, r_actions[0]["observation_id"])]
    obs_changes = _obs_changes(r_obs)
    assert any(
        o.get("rel_path") == "analysis/canary_r/outputs/postcheck.csv" and o.get("sha256") == expected_sha
        for o in (r_actions[0].get("outputs") or [])
    ) and any(
        c.get("path") == "analysis/canary_r/outputs/postcheck.csv"
        and isinstance(c.get("after"), dict)
        and c["after"].get("sha256") == expected_sha
        for c in obs_changes
    ), (expected_sha, r_actions[0], obs_changes)

    # Zero lingering io/notes or io/open, clean calls.ndjson, 5-heading handoff, finalized LOG_REGISTRY.md.
    for sub in ("notes", "open"):
        sub_dir = repo / ".mycelium" / "io" / sub
        if sub_dir.exists():
            assert [p for p in sub_dir.rglob("*") if p.is_symlink() or not p.is_dir()] == []
    journal_recs = [
        json.loads(line)
        for line in (repo / ".mycelium" / "io" / "calls.ndjson").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert journal_recs and all("note_hashes" not in r for r in journal_recs)
    handoff_text = (repo / ".mycelium" / "last-session.md").read_text(encoding="utf-8")
    assert _R_HANDOFF_MARKER in handoff_text
    for heading in _R_REQUIRED_HANDOFF_HEADINGS:
        assert heading in handoff_text, (heading, handoff_text)
    reg_text = (repo / ".living" / "log" / "LOG_REGISTRY.md").read_text(encoding="utf-8")
    assert reg_text.count("| complete |") == 1 and "| active |" not in reg_text
    assert f"| {session_log_id} |" in reg_text, reg_text

    # 7. Post-flush strict claim_ledger verify passes, review clears C1, and gate-crystallize passes!
    post_verify = subprocess.run(
        [
            sys.executable,
            str(repo / ".mycelium" / "helper.py"),
            "claim_ledger",
            "verify",
            "--provenance-mode",
            "strict",
            "--check-mode",
            "required",
            "--json",
        ],
        cwd=str(repo),
        env=driver.env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert post_verify.returncode == 0, post_verify.stdout + post_verify.stderr
    _assert_strict_verify_r_c1(post_verify.stdout)

    ingest_proc = subprocess.run(
        [
            sys.executable,
            str(repo / ".mycelium" / "helper.py"),
            "claim_ledger",
            "ingest-review",
            "--require-sidecar",
            "--full",
            "--snapshot",
            snapshot,
            "--clear",
            "C1",
            "--write",
            rel_review,
        ],
        cwd=str(repo),
        env=driver.env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert ingest_proc.returncode == 0, ingest_proc.stdout + ingest_proc.stderr

    gate_proc = subprocess.run(
        [
            sys.executable,
            str(repo / ".mycelium" / "helper.py"),
            "claim_ledger",
            "gate-crystallize",
            "C1",
            "--json",
        ],
        cwd=str(repo),
        env=driver.env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert gate_proc.returncode == 0, gate_proc.stdout + gate_proc.stderr
    gate_doc = json.loads(gate_proc.stdout)
    assert gate_doc["eligible"] is True, gate_doc
    assert gate_doc["allowed"][0]["effective_state"] == "standing", gate_doc

    # 8. Unconfounded Snakemake upstream drift check: tamper qc_summary.json (an input of canary_r_fit
    #    NOT referenced by access.json). Under real Snakemake 9 metadata (workflow_file: null) with an
    #    observed Snakefile manifest, strict verify MUST immediately downgrade fit_summary.json to
    #    `ambiguous_workflow_step_drifted` referencing qc_summary.json BOTH before and after re-exporting,
    #    with ZERO access_bindings contradictions!
    qc_summary = repo / "analysis" / "canary_r" / "outputs" / "qc_summary.json"
    orig_qc_stat = qc_summary.stat()
    orig_qc_summary = qc_summary.read_text(encoding="utf-8")
    qc_summary.write_text(orig_qc_summary + "\n", encoding="utf-8")

    for phase in ("pre-reexport", "post-reexport"):
        if phase == "post-reexport":
            subprocess.run(
                [
                    sys.executable,
                    str(repo / ".mycelium" / "helper.py"),
                    "export_declared_steps",
                    "--root",
                    ".",
                    "snakemake",
                ],
                cwd=str(repo),
                env=driver.env,
                check=True,
                capture_output=True,
                text=True,
            )
            fit_decl = json.loads(
                (repo / ".living" / "log" / "declared-steps" / "snakemake" / "canary_r_fit.json").read_text(
                    encoding="utf-8"
                )
            )
            qc_sum_in = next(
                i
                for i in fit_decl["steps"][0]["inputs"]
                if i["path"] == "analysis/canary_r/outputs/qc_summary.json"
            )
            assert qc_sum_in["hash_status"] == "changed-since-run", qc_sum_in

        drift_verify = subprocess.run(
            [
                sys.executable,
                str(repo / ".mycelium" / "helper.py"),
                "claim_ledger",
                "verify",
                "--provenance-mode",
                "strict",
                "--check-mode",
                "required",
                "--json",
            ],
            cwd=str(repo),
            env=driver.env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert drift_verify.returncode != 0, (phase, drift_verify.stdout + drift_verify.stderr)
        drift_doc = json.loads(drift_verify.stdout)
        assert drift_doc["passed"] is False, (phase, drift_doc)
        drift_c1 = drift_doc["provenance"]["claims"]["C1"]
        assert all(b.get("status") == "verified" for b in drift_c1["access_bindings"]), (
            phase,
            drift_c1["access_bindings"],
        )
        drift_fit = _fit_table_entry(drift_doc)
        assert drift_fit["status"] == "unverified", (phase, drift_fit)
        assert drift_fit["code"] == "ambiguous_workflow_step_drifted", (phase, drift_fit)
        assert "qc_summary.json" in str(drift_fit.get("message", "")), (phase, drift_fit)

    # 9. Restore qc_summary.json and tamper qc_clean.csv -> triggers BOTH access_source_stale
    #    contradictions on access.json AND ambiguous_workflow_step_drifted referencing qc_clean.csv.
    qc_summary.write_text(orig_qc_summary, encoding="utf-8")
    os.utime(qc_summary, ns=(orig_qc_stat.st_atime_ns, orig_qc_stat.st_mtime_ns))
    qc_csv = repo / "analysis" / "canary_r" / "outputs" / "qc_clean.csv"
    qc_csv.write_text(qc_csv.read_text(encoding="utf-8") + "# tampered\n", encoding="utf-8")
    subprocess.run(
        [sys.executable, str(repo / ".mycelium" / "helper.py"), "export_declared_steps", "--root", ".", "snakemake"],
        cwd=str(repo),
        env=driver.env,
        check=True,
        capture_output=True,
        text=True,
    )
    tampered_verify = subprocess.run(
        [
            sys.executable,
            str(repo / ".mycelium" / "helper.py"),
            "claim_ledger",
            "verify",
            "--provenance-mode",
            "strict",
            "--check-mode",
            "required",
            "--json",
        ],
        cwd=str(repo),
        env=driver.env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert tampered_verify.returncode != 0, tampered_verify.stdout + tampered_verify.stderr
    tampered_doc = json.loads(tampered_verify.stdout)
    assert tampered_doc["passed"] is False, tampered_doc
    tampered_c1 = tampered_doc["provenance"]["claims"]["C1"]
    assert any(
        b.get("status") == "contradiction"
        and any(
            iss.get("verdict") == "contradiction" and iss.get("code") == "access_source_stale"
            for iss in (b.get("issues") or [])
        )
        for b in tampered_c1["access_bindings"]
    ), tampered_c1["access_bindings"]
    tampered_fit = _fit_table_entry(tampered_doc)
    assert tampered_fit["status"] == "unverified" and tampered_fit["code"] == "ambiguous_workflow_step_drifted", (
        tampered_fit
    )
    assert "qc_clean.csv" in str(tampered_fit.get("message", "")), tampered_fit
