"""Tests for claim_declared_dag.py and its integration with claim_ledger.py & claim_provenance_verifier.py.

Covers all four declared-step DAG features:
  1. Backward walk of `.living/log/declared-steps/` (auto-audit & `sync-declared-deps`).
  2. Multi-hop transitive staleness across chained DVC / Snakemake steps.
  3. Forward walk of `.living/log/declared-steps/` (`blast-radius`, `params.yaml` key
     filtering, and automatic `flag-asset` propagation).
  4. Reading `.living/workflow.json` to flag claim tables not produced by any declared step.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import urllib.parse
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.platform

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import claim_declared_dag as cdd  # noqa: E402
import claim_ledger as cl  # noqa: E402
import claim_provenance_verifier as cpv  # noqa: E402
import export_declared_steps as eds  # noqa: E402


# ---------------------------------------------------------------------------
# Test fixtures & helpers
# ---------------------------------------------------------------------------


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _md5(text: str) -> str:
    return hashlib.md5(text.encode("utf-8")).hexdigest()


def _write(repo: Path, rel: str, content: str) -> tuple[Path, str, str]:
    p = repo / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    return p, _sha256(content), _md5(content)


def _write_workflow_json(repo: Path, tool: str) -> Path:
    p = repo / ".living" / "workflow.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"workflow": {"tool": tool}}, indent=2) + "\n", encoding="utf-8")
    return p


def _declared_file(
    rel: str,
    content: str | None,
    hash_status: str = "matches-run",
    *,
    tool_hash: dict[str, str] | None = None,
    params_sha256: str | None = None,
    expected_mtime: float | None = None,
    not_after_mtime: float | None = None,
    recorded: dict[str, Any] | None = None,
) -> dict[str, Any]:
    rec: dict[str, Any] = {
        "path": rel,
        "sha256": _sha256(content) if content is not None else None,
        "size_bytes": len(content.encode("utf-8")) if content is not None else None,
        "hash_status": hash_status,
    }
    if tool_hash is not None:
        rec["tool_hash"] = dict(tool_hash)
    elif content is not None and hash_status == "matches-run":
        rec["tool_hash"] = {"md5": _md5(content)}
    if params_sha256 is not None:
        rec["params_sha256"] = params_sha256
    if expected_mtime is not None:
        rec["expected_mtime"] = expected_mtime
    if not_after_mtime is not None:
        rec["not_after_mtime"] = not_after_mtime
    if recorded is not None:
        rec["recorded"] = dict(recorded)
    return rec


def _declared_step(
    *,
    step_id: str,
    tool: str = "dvc",
    step: str = "stage",
    workflow_file: str | None = "dvc.yaml",
    inputs: list[dict[str, Any]] | None = None,
    outputs: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "step_id": step_id,
        "tool": tool,
        "step": step,
        "workflow_file": workflow_file,
        "inputs": list(inputs or ()),
        "outputs": list(outputs or ()),
    }


def _write_declared_record(
    repo: Path,
    steps: list[dict[str, Any]],
    *,
    tool: str = "dvc",
    source: str = "dvc.yaml",
) -> Path:
    encoded = urllib.parse.quote(source, safe="")
    path = repo / ".living" / "log" / "declared-steps" / tool / f"{encoded}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = {
        "schema": cdd.DECLARED_SCHEMA,
        "tool": tool,
        "source": source,
        "steps": steps,
    }
    path.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    return path


def _make_dvc_lock_stage(
    *,
    deps: list[tuple[str, str]] | None = None,
    outs: list[tuple[str, str]] | None = None,
    params: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    stage: dict[str, Any] = {"cmd": "python run.py"}
    if deps:
        stage["deps"] = [
            {
                "path": p,
                "hash": "md5",
                "md5": _md5(txt),
                "size": len(txt.encode("utf-8")),
            }
            for p, txt in deps
        ]
    if params:
        stage["params"] = params
    if outs:
        stage["outs"] = [
            {
                "path": p,
                "hash": "md5",
                "md5": _md5(txt),
                "size": len(txt.encode("utf-8")),
            }
            for p, txt in outs
        ]
    return stage


def _write_json_yaml(repo: Path, rel: str, obj: Any) -> tuple[Path, str, str]:
    """Write JSON-formatted YAML (valid YAML 1.2 AND parseable by json.loads if PyYAML absent)."""
    return _write(repo, rel, json.dumps(obj, indent=2) + "\n")


def _build_three_stage_dvc_repo(repo: Path) -> dict[str, str]:
    """Build a realistic 3-stage DVC chain: prep (S0) -> model (S1) -> summarize (S2).

    data/raw/counts.csv + scripts/01_prep.py + params.yaml  -->  data/clean.csv     (S0)
    data/clean.csv      + scripts/02_model.py               -->  outputs/model.csv  (S1)
    outputs/model.csv   + scripts/03_summarize.py           -->  outputs/summary.csv (S2)
    """
    raw_txt = "gene,count\nA,10\nB,20\n"
    s1_txt = "# prep\nprint('prep')\n"
    s2_txt = "# model\nprint('model')\n"
    s3_txt = "# summarize\nprint('summarize')\n"
    clean_txt = "gene,norm\nA,0.33\nB,0.67\n"
    model_txt = "term,beta\nA,1.5\n"
    summary_txt = "metric,value\nbeta,1.5\n"
    params_obj = {"prep": {"min_count": 5}, "other": {"flag": True}}

    _write(repo, "data/raw/counts.csv", raw_txt)
    _write(repo, "scripts/01_prep.py", s1_txt)
    _write(repo, "scripts/02_model.py", s2_txt)
    _write(repo, "scripts/03_summarize.py", s3_txt)
    _write(repo, "data/clean.csv", clean_txt)
    _write(repo, "outputs/model.csv", model_txt)
    _write(repo, "outputs/summary.csv", summary_txt)
    _write_json_yaml(repo, "params.yaml", params_obj)

    dvc_yaml = {
        "stages": {
            "prep": {"cmd": "python scripts/01_prep.py"},
            "model": {"cmd": "python scripts/02_model.py"},
            "summarize": {"cmd": "python scripts/03_summarize.py"},
        }
    }
    _write_json_yaml(repo, "dvc.yaml", dvc_yaml)

    dvc_lock = {
        "schema": "2.0",
        "stages": {
            "prep": _make_dvc_lock_stage(
                deps=[("data/raw/counts.csv", raw_txt), ("scripts/01_prep.py", s1_txt)],
                params={"params.yaml": {"prep.min_count": 5}},
                outs=[("data/clean.csv", clean_txt)],
            ),
            "model": _make_dvc_lock_stage(
                deps=[("data/clean.csv", clean_txt), ("scripts/02_model.py", s2_txt)],
                outs=[("outputs/model.csv", model_txt)],
            ),
            "summarize": _make_dvc_lock_stage(
                deps=[("outputs/model.csv", model_txt), ("scripts/03_summarize.py", s3_txt)],
                outs=[("outputs/summary.csv", summary_txt)],
            ),
        },
    }
    _write_json_yaml(repo, "dvc.lock", dvc_lock)

    prep_fp = eds.params_fingerprint({"prep.min_count": 5})
    _write_declared_record(
        repo,
        [
            _declared_step(
                step_id="dvc:dvc.yaml:prep",
                tool="dvc",
                step="prep",
                workflow_file="dvc.yaml",
                inputs=[
                    _declared_file("data/raw/counts.csv", raw_txt, "matches-run"),
                    _declared_file("scripts/01_prep.py", s1_txt, "matches-run"),
                    _declared_file("params.yaml", None, "params-match", params_sha256=prep_fp),
                ],
                outputs=[_declared_file("data/clean.csv", clean_txt, "matches-run")],
            ),
            _declared_step(
                step_id="dvc:dvc.yaml:model",
                tool="dvc",
                step="model",
                workflow_file="dvc.yaml",
                inputs=[
                    _declared_file("data/clean.csv", clean_txt, "matches-run"),
                    _declared_file("scripts/02_model.py", s2_txt, "matches-run"),
                ],
                outputs=[_declared_file("outputs/model.csv", model_txt, "matches-run")],
            ),
            _declared_step(
                step_id="dvc:dvc.yaml:summarize",
                tool="dvc",
                step="summarize",
                workflow_file="dvc.yaml",
                inputs=[
                    _declared_file("outputs/model.csv", model_txt, "matches-run"),
                    _declared_file("scripts/03_summarize.py", s3_txt, "matches-run"),
                ],
                outputs=[_declared_file("outputs/summary.csv", summary_txt, "matches-run")],
            ),
        ],
        tool="dvc",
        source="dvc.yaml",
    )
    return {
        "raw_txt": raw_txt,
        "s1_txt": s1_txt,
        "s2_txt": s2_txt,
        "s3_txt": s3_txt,
        "clean_txt": clean_txt,
        "model_txt": model_txt,
        "summary_txt": summary_txt,
    }


_TEST_JID = "j-declared-dag-test"


def _make_obs(
    repo: Path,
    call: str,
    *,
    created: list[tuple[str, str]] | None = None,
    pre: int = 1,
    post: int = 2,
    host_session: str = "hs1",
) -> dict[str, Any]:
    created_recs = []
    for rel, sha in created or []:
        st = (repo / rel).stat()
        created_recs.append({
            "path": rel,
            "before": None,
            "after": {
                "sha256": sha,
                "hash_status": "hashed",
                "size": st.st_size,
                "identity": {
                    "size": st.st_size,
                    "mtime_ns": st.st_mtime_ns,
                    "ctime_ns": st.st_ctime_ns,
                    "ino": st.st_ino,
                    "dev": st.st_dev,
                },
            },
        })
    return {
        "kind": "observation",
        "version": 2,
        "observation_id": f"claude:{call}",
        "host": "claude",
        "host_session_id": host_session,
        "tool": "Bash",
        "status": "no-known-overlap",
        "observed_at": f"2026-12-09T12:00:{pre:02d}Z",
        "repo_root": os.path.realpath(repo),
        "journal": {"id": _TEST_JID, "pre_seq": pre, "post_seq": post, "expired": False},
        "scope": {"unwatched": []},
        "changes": {
            "created": created_recs,
            "modified": [],
            "deleted": [],
            "metadata_only": [],
            "rename_candidates": [],
            "counts": {},
            "capped": False,
        },
    }


def _write_obs_store(repo: Path, records: list[dict[str, Any]], host: str = "claude") -> None:
    obs_dir = repo / ".mycelium" / "io" / "obs" / host
    obs_dir.mkdir(parents=True, exist_ok=True)
    lines = "\n".join(json.dumps(r) for r in records) + "\n"
    (obs_dir / "hs1.ndjson").write_text(lines, encoding="utf-8")
    journal = repo / ".mycelium" / "io" / "calls.ndjson"
    jlines = []
    for rec in records:
        bound = rec.get("journal") or {}
        call = str(rec.get("observation_id") or "").partition(":")[2]
        base = {
            "call": call,
            "host": host,
            "session": rec.get("host_session_id") or "hs1",
            "tool": rec.get("tool") or "Bash",
            "jid": _TEST_JID,
            "background": False,
            "wall_ns": 0,
        }
        jlines.append(json.dumps({**base, "seq": bound["pre_seq"], "ev": "pre"}))
        jlines.append(json.dumps({**base, "seq": bound["post_seq"], "ev": "post", "observe": True}))
    journal.parent.mkdir(parents=True, exist_ok=True)
    journal.write_text("\n".join(jlines) + "\n", encoding="utf-8")


def _write_manifest(
    repo: Path,
    session_id: str,
    actions: list[dict[str, Any]],
) -> None:
    m_dir = repo / ".living" / "log" / "data-lineage"
    m_dir.mkdir(parents=True, exist_ok=True)
    doc = {
        "schema_version": 2,
        "session_id": session_id,
        "host": "claude",
        "host_session_id": "hs1",
        "repo_root": os.path.realpath(repo),
        "actions": actions,
    }
    (m_dir / f"{session_id}.json").write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")


def _make_action(
    repo: Path,
    event_id: str,
    call: str,
    *,
    script: str,
    script_sha256: str,
    bash_cmd: str,
) -> dict[str, Any]:
    return {
        "ts": "2026-12-09T12:00:00Z",
        "event_id": event_id,
        "host": "claude",
        "host_session_id": "hs1",
        "observation_id": f"claude:{call}",
        "observation_status": "no-known-overlap",
        "script": str(Path(os.path.realpath(repo)) / script),
        "rel_script": script,
        "script_sha256": script_sha256,
        "script_sha256_origin": "pre-run-proven",
        "bash_exit": 0,
        "tool_outcome": "success",
        "bash_cmd": bash_cmd,
        "call_isolation": "single-stage",
        "step": {"argv": bash_cmd.split(), "stage": "first-run-stage"},
        "inputs": [],
        "outputs": [],
    }


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "repo"
    (root / ".living").mkdir(parents=True)
    if eds._yaml_loader() is None:
        monkeypatch.setattr(eds, "_yaml_loader", lambda: json.loads)
    return root


# ---------------------------------------------------------------------------
# Feature #1: Backward walk — auto-audit and `sync-declared-deps`
# ---------------------------------------------------------------------------


def test_backward_audit_detects_missing_scripts_assets_upstream_claims_and_params(repo: Path) -> None:
    _build_three_stage_dvc_repo(repo)
    ledger = cl.ClaimLedger(
        analysis="demo",
        data_assets={"raw_counts": cl.DataAsset(id="raw_counts", path="data/raw/counts.csv")},
        claims=[
            cl.Claim(id="C1", title="Model estimate", tables=["outputs/model.csv"]),
            cl.Claim(id="C2", title="Final summary", tables=["outputs/summary.csv"]),
        ],
    )
    ev = cl.evaluate_ledger(ledger, repo)
    c2_warns = [w for w in ev.dependency_warnings if w["claim_id"] == "C2"]
    by_kind: dict[str, set[str]] = {}
    for w in c2_warns:
        by_kind.setdefault(w["kind"], set()).add(w["target"])

    assert by_kind["declared_undeclared_script"] == {
        "dvc.yaml",
        "scripts/01_prep.py",
        "scripts/02_model.py",
        "scripts/03_summarize.py",
    }
    assert by_kind["declared_undeclared_upstream_claim"] == {"C1"}
    assert by_kind["declared_undeclared_data_asset"] == {"raw_counts"}
    assert by_kind["declared_undeclared_param"] == {"params.yaml"}


def test_sync_declared_deps_dry_run_write_dedupes_upstream_and_is_idempotent(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _build_three_stage_dvc_repo(repo)
    ledger = cl.ClaimLedger(
        analysis="demo",
        data_assets={"raw_counts": cl.DataAsset(id="raw_counts", path="data/raw/counts.csv")},
        claims=[
            cl.Claim(
                id="C1",
                title="Model estimate",
                scripts=["scripts/manual_helper.py"],
                tables=["outputs/model.csv"],
            ),
            cl.Claim(id="C2", title="Final summary", tables=["outputs/summary.csv"]),
        ],
    )
    _write(repo, "scripts/manual_helper.py", "# manual\n")
    ledger_path = repo / ".living" / "claims.json"
    cl.save_ledger(ledger, ledger_path, repo)
    before_bytes = ledger_path.read_bytes()

    # Dry run leaves file byte-identical.
    rc_dry = cl.main(["sync-declared-deps", "--repo", str(repo), "--json"])
    assert rc_dry == 0
    assert ledger_path.read_bytes() == before_bytes
    dry_out = json.loads(capsys.readouterr().out)
    assert dry_out["updated_claims"] == ["C1", "C2"]
    assert dry_out["total_edges_added"] > 0

    # `--write` populates C1 first, then C2 inherits C1's scripts/assets instead of duplicating them!
    rc_write = cl.main(["sync-declared-deps", "--repo", str(repo), "--write", "--json"])
    assert rc_write == 0
    capsys.readouterr()

    reloaded = cl.load_ledger(ledger_path, repo)
    c1 = reloaded.get_claim("C1")
    c2 = reloaded.get_claim("C2")
    assert c1.scripts[0] == "scripts/manual_helper.py"  # manual edge preserved in order
    assert set(c1.scripts) == {
        "scripts/manual_helper.py",
        "dvc.yaml",
        "scripts/01_prep.py",
        "scripts/02_model.py",
    }
    assert c1.data_assets == ["raw_counts"]
    assert c2.depends_on_claims == ["C1"]
    assert c2.scripts == ["scripts/03_summarize.py"]  # C1 already covers 01, 02, dvc.yaml!
    assert c2.data_assets == []  # C1 already covers raw_counts!

    # Second run is a byte-identical no-op!
    after_first = ledger_path.read_bytes()
    rc_second = cl.main(["sync-declared-deps", "--repo", str(repo), "--write", "--json"])
    assert rc_second == 0
    second_out = json.loads(capsys.readouterr().out)
    assert second_out["total_edges_added"] == 0
    assert second_out["updated_claims"] == []
    assert ledger_path.read_bytes() == after_first

    # Audit now reports zero missing scripts, assets, or upstream claims!
    ev = cl.evaluate_ledger(reloaded, repo)
    remaining_kinds = {w["kind"] for w in ev.dependency_warnings}
    assert "declared_undeclared_script" not in remaining_kinds
    assert "declared_undeclared_data_asset" not in remaining_kinds
    assert "declared_undeclared_upstream_claim" not in remaining_kinds


def test_sync_declared_deps_prevents_claim_cycles_and_skips_symlink_scripts(repo: Path) -> None:
    outside = repo.parent / "evil_script.py"
    outside.write_text("print('outside')\n", encoding="utf-8")
    (repo / "scripts").mkdir(parents=True, exist_ok=True)
    os.symlink(outside, repo / "scripts" / "sym.py")
    _write(repo, "outputs/mid.csv", "a\n1\n")
    _write(repo, "outputs/final.csv", "b\n2\n")
    _write_json_yaml(repo, "dvc.yaml", {"stages": {"s1": {"cmd": "x"}, "s2": {"cmd": "y"}}})

    _write_declared_record(
        repo,
        [
            _declared_step(
                step_id="dvc:dvc.yaml:s1",
                step="s1",
                inputs=[_declared_file("scripts/sym.py", "print('outside')\n", "matches-run")],
                outputs=[_declared_file("outputs/mid.csv", "a\n1\n", "matches-run")],
            ),
            _declared_step(
                step_id="dvc:dvc.yaml:s2",
                step="s2",
                inputs=[_declared_file("outputs/mid.csv", "a\n1\n", "matches-run")],
                outputs=[_declared_file("outputs/final.csv", "b\n2\n", "matches-run")],
            ),
        ],
    )
    # C1 already depends on C2 in the ledger -> declared steps suggesting C2 -> C1 would cycle!
    ledger = cl.ClaimLedger(
        claims=[
            cl.Claim(id="C1", title="C1", depends_on_claims=["C2"], tables=["outputs/mid.csv"]),
            cl.Claim(id="C2", title="C2", tables=["outputs/final.csv"]),
        ]
    )
    res = cl.sync_declared_deps(ledger, repo)
    assert "C1" not in ledger.get_claim("C2").depends_on_claims
    assert "scripts/sym.py" not in ledger.get_claim("C1").scripts
    assert "scripts/sym.py" not in ledger.get_claim("C2").scripts
    skip_kinds = {s["kind"] for s in res["skipped"]}
    assert "claim_cycle" in skip_kinds
    assert "missing_or_unsafe_script" in skip_kinds


def test_sync_declared_deps_cli_filters_claims_and_edge_types(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _build_three_stage_dvc_repo(repo)
    ledger = cl.ClaimLedger(
        data_assets={"raw_counts": cl.DataAsset(id="raw_counts", path="data/raw/counts.csv")},
        claims=[
            cl.Claim(id="C1", title="Model", tables=["outputs/model.csv"]),
            cl.Claim(id="C2", title="Summary", tables=["outputs/summary.csv"]),
        ],
    )
    ledger_path = repo / ".living" / "claims.json"
    cl.save_ledger(ledger, ledger_path, repo)

    rc = cl.main([
        "sync-declared-deps",
        "--repo",
        str(repo),
        "--claim",
        "C2",
        "--no-assets",
        "--no-claims",
        "--write",
    ])
    assert rc == 0
    capsys.readouterr()
    reloaded = cl.load_ledger(ledger_path, repo)
    assert reloaded.get_claim("C1").scripts == []  # untouched
    assert reloaded.get_claim("C2").depends_on_claims == []  # --no-claims respected
    assert reloaded.get_claim("C2").data_assets == []  # --no-assets respected
    assert "scripts/03_summarize.py" in reloaded.get_claim("C2").scripts


# ---------------------------------------------------------------------------
# Feature #2: Multi-hop transitive staleness across chained DVC / Snakemake steps
# ---------------------------------------------------------------------------


def test_multihop_dvc_chain_clean_verifies_in_strict_mode(repo: Path) -> None:
    _build_three_stage_dvc_repo(repo)
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C2", title="Summary", tables=["outputs/summary.csv"])]
    )
    for mode in ("advisory", "no-contradictions", "strict"):
        res = cpv.verify_ledger_provenance(ledger, repo, default_mode=mode)
        assert res["claims"]["C2"]["status"] == "verified"
        assert res["claims"]["C2"]["blocking_reasons"] == []
        assert res["claims"]["C2"]["contradictions"] == []
        assert res["claims"]["C2"]["unverified"] == []


def test_multihop_dvc_raw_input_drift_at_hop3_is_contradiction(repo: Path) -> None:
    _build_three_stage_dvc_repo(repo)
    # Mutate hop-3 raw input WITHOUT re-running any stage (so direct hop-1 input
    # `outputs/model.csv` STILL matches disk!).
    _write(repo, "data/raw/counts.csv", "gene,count\nA,999\nB,20\n")

    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C2", title="Summary", tables=["outputs/summary.csv"])]
    )
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    c2 = res["claims"]["C2"]
    assert c2["status"] == "contradiction"
    assert len(c2["blocking_reasons"]) == 1
    contra = c2["contradictions"][0]
    assert contra["code"] == "declared_upstream_input_drifted"
    drifted = contra["drifted_inputs"]
    assert any(
        d["path"] == "data/raw/counts.csv"
        and d["hop"] == 3
        and d["upstream_step"] == "declared:dvc:dvc.yaml:prep"
        and d["via"] == ["outputs/model.csv", "data/clean.csv"]
        for d in drifted
    )


def test_multihop_dvc_param_drift_at_hop3_is_contradiction(repo: Path) -> None:
    _build_three_stage_dvc_repo(repo)
    # Mutate tracked DVC parameter key at hop 3 without re-running!
    _write_json_yaml(repo, "params.yaml", {"prep": {"min_count": 99}, "other": {"flag": True}})

    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C2", title="Summary", tables=["outputs/summary.csv"])]
    )
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    c2 = res["claims"]["C2"]
    assert c2["status"] == "contradiction"
    assert c2["contradictions"][0]["code"] == "declared_upstream_param_drifted"
    assert c2["contradictions"][0]["drifted_inputs"][0]["hop"] == 3

    # Editing an UNTRACKED key in params.yaml does NOT trigger false drift!
    _write_json_yaml(repo, "params.yaml", {"prep": {"min_count": 5}, "other": {"flag": False}})
    res_clean = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res_clean["claims"]["C2"]["status"] == "verified"


def test_multihop_dvc_unexported_clean_rerun_is_unverified_not_contradiction(repo: Path) -> None:
    texts = _build_three_stage_dvc_repo(repo)
    # User edits `scripts/01_prep.py` (e.g. a comment) AND runs `dvc repro`, which updates
    # `dvc.lock` to the new script md5 while producing identical `data/clean.csv` bytes,
    # BEFORE running `export_declared_steps.py`.
    new_s1_txt = "# prep updated comment\nprint('prep')\n"
    _write(repo, "scripts/01_prep.py", new_s1_txt)
    updated_lock = {
        "schema": "2.0",
        "stages": {
            "prep": _make_dvc_lock_stage(
                deps=[("data/raw/counts.csv", texts["raw_txt"]), ("scripts/01_prep.py", new_s1_txt)],
                params={"params.yaml": {"prep.min_count": 5}},
                outs=[("data/clean.csv", texts["clean_txt"])],
            ),
            "model": _make_dvc_lock_stage(
                deps=[("data/clean.csv", texts["clean_txt"]), ("scripts/02_model.py", texts["s2_txt"])],
                outs=[("outputs/model.csv", texts["model_txt"])],
            ),
            "summarize": _make_dvc_lock_stage(
                deps=[("outputs/model.csv", texts["model_txt"]), ("scripts/03_summarize.py", texts["s3_txt"])],
                outs=[("outputs/summary.csv", texts["summary_txt"])],
            ),
        },
    }
    _write_json_yaml(repo, "dvc.lock", updated_lock)

    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C2", title="Summary", tables=["outputs/summary.csv"])]
    )
    res_nc = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    assert res_nc["claims"]["C2"]["status"] == "unverified"
    assert res_nc["claims"]["C2"]["blocking_reasons"] == []
    assert res_nc["claims"]["C2"]["unverified"][0]["code"] == "declared_upstream_export_stale"

    res_strict = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert len(res_strict["claims"]["C2"]["blocking_reasons"]) == 1


def test_multihop_snakemake_at_export_chain_catches_upstream_input_drift(repo: Path) -> None:
    raw_txt = "x\n1\n"
    mid_txt = "y\n2\n"
    fin_txt = "z\n3\n"
    _write(repo, "Snakefile", "rule all:\n    input: 'outputs/final.csv'\n")
    _write(repo, "data/raw.csv", raw_txt)
    mid_p, _, _ = _write(repo, "data/clean.csv", mid_txt)
    fin_p, _, _ = _write(repo, "outputs/final.csv", fin_txt)
    mid_mtime = mid_p.stat().st_mtime
    fin_mtime = fin_p.stat().st_mtime

    _write_declared_record(
        repo,
        [
            _declared_step(
                step_id="snakemake:prep:data/clean.csv",
                tool="snakemake",
                step="prep",
                workflow_file="Snakefile",
                inputs=[_declared_file("data/raw.csv", raw_txt, "at-export")],
                outputs=[
                    _declared_file(
                        "data/clean.csv", mid_txt, "at-export", expected_mtime=mid_mtime
                    )
                ],
            ),
            _declared_step(
                step_id="snakemake:summarize:outputs/final.csv",
                tool="snakemake",
                step="summarize",
                workflow_file="Snakefile",
                inputs=[_declared_file("data/clean.csv", mid_txt, "at-export")],
                outputs=[
                    _declared_file(
                        "outputs/final.csv", fin_txt, "at-export", expected_mtime=fin_mtime
                    )
                ],
            ),
        ],
        tool="snakemake",
        source="Snakefile",
    )
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Snakemake final", tables=["outputs/final.csv"])]
    )

    # Baseline clean Snakemake `at-export` is unverified (not contradiction).
    res_ok = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    assert res_ok["claims"]["C1"]["status"] == "unverified"
    assert res_ok["claims"]["C1"]["blocking_reasons"] == []

    # Mutate hop-2 raw input -> catches `declared_upstream_input_drifted` contradiction!
    _write(repo, "data/raw.csv", "x\n999\n")
    res_drift = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    assert res_drift["claims"]["C1"]["status"] == "contradiction"
    assert res_drift["claims"]["C1"]["contradictions"][0]["code"] == "declared_upstream_input_drifted"
    assert len(res_drift["claims"]["C1"]["blocking_reasons"]) == 1


def test_multihop_handoff_digest_and_mtime_mismatch(repo: Path) -> None:
    mid_v1 = "mid,1\n"
    mid_v2 = "mid,2\n"
    fin_txt = "fin,2\n"
    _write(repo, "data/mid.csv", mid_v2)
    _write(repo, "outputs/final.csv", fin_txt)
    _write_json_yaml(repo, "dvc.yaml", {"stages": {"s0": {"cmd": "a"}, "s1": {"cmd": "b"}}})

    # S0 recorded producing `mid_v1` (`matches-run`), while S1 recorded consuming `mid_v2` (`matches-run`).
    _write_declared_record(
        repo,
        [
            _declared_step(
                step_id="dvc:dvc.yaml:s0",
                step="s0",
                inputs=[],
                outputs=[_declared_file("data/mid.csv", mid_v1, "matches-run")],
            ),
            _declared_step(
                step_id="dvc:dvc.yaml:s1",
                step="s1",
                inputs=[_declared_file("data/mid.csv", mid_v2, "matches-run")],
                outputs=[_declared_file("outputs/final.csv", fin_txt, "matches-run")],
            ),
        ],
    )
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Handoff mismatch", tables=["outputs/final.csv"])]
    )
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    assert res["claims"]["C1"]["status"] == "contradiction"
    assert res["claims"]["C1"]["contradictions"][0]["code"] == "declared_chain_handoff_mismatch"

    # Snakemake timing inversion: S0 `expected_mtime` > S1 `not_after_mtime`!
    mid_p, _, _ = _write(repo, "data/mid2.csv", mid_v2)
    fin2_p, _, _ = _write(repo, "outputs/final2.csv", fin_txt)
    os.utime(mid_p, (2000.0, 2000.0))
    os.utime(fin2_p, (2001.0, 2001.0))
    _write_declared_record(
        repo,
        [
            _declared_step(
                step_id="snakemake:s0:data/mid2.csv",
                tool="snakemake",
                step="s0",
                workflow_file="Snakefile",
                inputs=[],
                outputs=[_declared_file("data/mid2.csv", mid_v2, "at-export", expected_mtime=2000.0)],
            ),
            _declared_step(
                step_id="snakemake:s1:outputs/final2.csv",
                tool="snakemake",
                step="s1",
                workflow_file="Snakefile",
                inputs=[_declared_file("data/mid2.csv", mid_v2, "at-export", not_after_mtime=1990.0)],
                outputs=[_declared_file("outputs/final2.csv", fin_txt, "at-export", expected_mtime=2001.0)],
            ),
        ],
        tool="snakemake",
        source="Snakefile",
    )
    ledger2 = cl.ClaimLedger(
        claims=[cl.Claim(id="C2", title="Timing inversion", tables=["outputs/final2.csv"])]
    )
    res2 = cpv.verify_ledger_provenance(ledger2, repo, default_mode="no-contradictions")
    assert res2["claims"]["C2"]["status"] == "contradiction"
    codes2 = {d["code"] for c in res2["claims"]["C2"]["contradictions"] for d in (c.get("drifted_inputs") or [c])}
    assert "declared_chain_handoff_mismatch" in codes2 or "declared_input_drifted" in codes2


def test_multihop_diamond_dag_verifies_and_cycle_fails_closed_safely(repo: Path) -> None:
    raw_txt = "r\n1\n"
    left_txt = "l\n2\n"
    right_txt = "g\n3\n"
    join_txt = "j\n4\n"
    _write(repo, "data/raw.csv", raw_txt)
    _write(repo, "data/left.csv", left_txt)
    _write(repo, "data/right.csv", right_txt)
    _write(repo, "outputs/join.csv", join_txt)
    _write_json_yaml(
        repo,
        "dvc.yaml",
        {"stages": {"s0": {"cmd": "0"}, "s1": {"cmd": "1"}, "s2": {"cmd": "2"}, "s3": {"cmd": "3"}}},
    )
    _write_declared_record(
        repo,
        [
            _declared_step(
                step_id="dvc:dvc.yaml:s0",
                step="s0",
                inputs=[_declared_file("data/raw.csv", raw_txt, "matches-run")],
                outputs=[
                    _declared_file("data/left.csv", left_txt, "matches-run"),
                    _declared_file("data/right.csv", right_txt, "matches-run"),
                ],
            ),
            _declared_step(
                step_id="dvc:dvc.yaml:s1",
                step="s1",
                inputs=[_declared_file("data/left.csv", left_txt, "matches-run")],
                outputs=[_declared_file("outputs/left_done.csv", left_txt, "matches-run")],
            ),
            _declared_step(
                step_id="dvc:dvc.yaml:s2",
                step="s2",
                inputs=[_declared_file("data/right.csv", right_txt, "matches-run")],
                outputs=[_declared_file("outputs/right_done.csv", right_txt, "matches-run")],
            ),
            _declared_step(
                step_id="dvc:dvc.yaml:s3",
                step="s3",
                inputs=[
                    _declared_file("outputs/left_done.csv", left_txt, "matches-run"),
                    _declared_file("outputs/right_done.csv", right_txt, "matches-run"),
                ],
                outputs=[_declared_file("outputs/join.csv", join_txt, "matches-run")],
            ),
        ],
    )
    _write(repo, "outputs/left_done.csv", left_txt)
    _write(repo, "outputs/right_done.csv", right_txt)

    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C_DIA", title="Diamond", tables=["outputs/join.csv"])]
    )
    res_dia = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res_dia["claims"]["C_DIA"]["status"] == "verified"

    # Mutating shared diamond root `data/raw.csv` reports ONE deduplicated upstream drift!
    _write(repo, "data/raw.csv", "r\n999\n")
    res_dia_drift = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    assert res_dia_drift["claims"]["C_DIA"]["status"] == "contradiction"
    drifted_raw = [
        d
        for d in res_dia_drift["claims"]["C_DIA"]["contradictions"][0]["drifted_inputs"]
        if d["path"] == "data/raw.csv"
    ]
    assert len(drifted_raw) == 1
    assert "hop 3 via declared:dvc:dvc.yaml:s0" in res_dia_drift["claims"]["C_DIA"]["contradictions"][0]["message"]

    # Now test a true cycle: A <-> B -> terminates cleanly with `declared_chain_cycle` (`unverified`).
    a_txt = "a\n1\n"
    b_txt = "b\n2\n"
    _write(repo, "outputs/a.csv", a_txt)
    _write(repo, "outputs/b.csv", b_txt)
    _write_declared_record(
        repo,
        [
            _declared_step(
                step_id="dvc:cycle.yaml:sa",
                step="sa",
                workflow_file="cycle.yaml",
                inputs=[_declared_file("outputs/b.csv", b_txt, "matches-run")],
                outputs=[_declared_file("outputs/a.csv", a_txt, "matches-run")],
            ),
            _declared_step(
                step_id="dvc:cycle.yaml:sb",
                step="sb",
                workflow_file="cycle.yaml",
                inputs=[_declared_file("outputs/a.csv", a_txt, "matches-run")],
                outputs=[_declared_file("outputs/b.csv", b_txt, "matches-run")],
            ),
        ],
        source="cycle.yaml",
    )
    ledger_cyc = cl.ClaimLedger(
        claims=[cl.Claim(id="C_CYC", title="Cycle", tables=["outputs/a.csv"])]
    )
    res_cyc = cpv.verify_ledger_provenance(ledger_cyc, repo, default_mode="strict")
    assert res_cyc["claims"]["C_CYC"]["status"] == "unverified"
    assert res_cyc["claims"]["C_CYC"]["unverified"][0]["code"] == "declared_chain_cycle"


def test_multihop_ambiguous_upstream_producers_degrades_to_unverified(repo: Path) -> None:
    mid_txt = "m\n1\n"
    fin_txt = "f\n2\n"
    _write(repo, "data/mid.csv", mid_txt)
    _write(repo, "outputs/fin.csv", fin_txt)
    _write_declared_record(
        repo,
        [
            _declared_step(
                step_id="dvc:dvc.yaml:p1",
                step="p1",
                inputs=[],
                outputs=[_declared_file("data/mid.csv", mid_txt, "matches-run")],
            ),
            _declared_step(
                step_id="dvc:dvc.yaml:p2",
                step="p2",
                inputs=[],
                outputs=[_declared_file("data/mid.csv", mid_txt, "matches-run")],
            ),
            _declared_step(
                step_id="dvc:dvc.yaml:consumer",
                step="consumer",
                inputs=[_declared_file("data/mid.csv", mid_txt, "matches-run")],
                outputs=[_declared_file("outputs/fin.csv", fin_txt, "matches-run")],
            ),
        ],
    )
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Ambiguous upstream", tables=["outputs/fin.csv"])]
    )
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    assert res["claims"]["C1"]["status"] == "unverified"
    assert res["claims"]["C1"]["blocking_reasons"] == []
    assert res["claims"]["C1"]["unverified"][0]["code"] == "declared_upstream_ambiguous"


def test_multihop_joined_observed_and_declared_step_catches_upstream_drift(repo: Path) -> None:
    texts = _build_three_stage_dvc_repo(repo)
    dvc_sha = _sha256((repo / "dvc.yaml").read_text(encoding="utf-8"))
    sum_sha = _sha256(texts["summary_txt"])
    _write_obs_store(
        repo,
        [_make_obs(repo, "obs_dvc", created=[("outputs/summary.csv", sum_sha)], pre=1, post=2)],
    )
    _write_manifest(
        repo,
        "sess_dvc",
        [
            _make_action(
                repo,
                "ev_dvc",
                "obs_dvc",
                script="dvc.yaml",
                script_sha256=dvc_sha,
                bash_cmd="dvc repro",
            )
        ],
    )
    # Mutate hop-3 input while observed write to outputs/summary.csv is still current!
    _write(repo, "data/raw/counts.csv", "gene,count\nA,4242\n")
    ledger = cl.ClaimLedger(
        claims=[
            cl.Claim(
                id="C2",
                title="Joined multi-hop",
                scripts=["dvc.yaml"],
                tables=["outputs/summary.csv"],
            )
        ]
    )
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    assert res["claims"]["C2"]["status"] == "contradiction"
    assert res["claims"]["C2"]["contradictions"][0]["code"] == "declared_upstream_input_drifted"


# ---------------------------------------------------------------------------
# Feature #3: Forward walk — blast radius & automatic `flag-asset` propagation
# ---------------------------------------------------------------------------


def test_blast_radius_forward_walk_raw_asset_and_transitive_claims(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _build_three_stage_dvc_repo(repo)
    _write(repo, "outputs/unrelated.csv", "u\n0\n")
    ledger = cl.ClaimLedger(
        analysis="demo",
        data_assets={"raw_counts": cl.DataAsset(id="raw_counts", path="data/raw/counts.csv")},
        claims=[
            cl.Claim(id="C1", title="Model", tables=["outputs/model.csv"]),
            cl.Claim(id="C2", title="Summary", tables=["outputs/summary.csv"]),
            cl.Claim(id="C3", title="Synthesis", depends_on_claims=["C2"]),
            cl.Claim(id="C_OTHER", title="Unrelated", tables=["outputs/unrelated.csv"]),
        ],
    )
    ledger_path = repo / ".living" / "claims.json"
    cl.save_ledger(ledger, ledger_path, repo)

    rc = cl.main(["blast-radius", "raw_counts", "--repo", str(repo), "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert [s["step"] for s in out["affected_steps"]] == ["prep", "model", "summarize"]
    assert [o["path"] for o in out["affected_outputs"]] == [
        "data/clean.csv",
        "outputs/model.csv",
        "outputs/summary.csv",
    ]
    assert out["declared_dag_claims"] == ["C1", "C2"]
    assert out["transitive_claims"] == ["C3"]
    assert out["affected_claims"] == ["C1", "C2", "C3"]
    assert "C_OTHER" not in out["affected_claims"]

    # Text output also renders cleanly.
    rc_txt = cl.main(["blast-radius", "data/raw/counts.csv", "--repo", str(repo)])
    assert rc_txt == 0
    txt = capsys.readouterr().out
    assert "Blast radius" in txt
    assert "C1" in txt and "C2" in txt and "C3" in txt


def test_blast_radius_params_yaml_file_vs_key_filtering(repo: Path) -> None:
    alpha_txt = "a\n1\n"
    beta_txt = "b\n2\n"
    _write(repo, "outputs/alpha.csv", alpha_txt)
    _write(repo, "outputs/beta.csv", beta_txt)
    _write_json_yaml(repo, "params.yaml", {"model": {"alpha": 0.1, "beta": 0.2}})
    _write_json_yaml(
        repo,
        "dvc.yaml",
        {"stages": {"run_alpha": {"cmd": "a"}, "run_beta": {"cmd": "b"}}},
    )
    _write_json_yaml(
        repo,
        "dvc.lock",
        {
            "schema": "2.0",
            "stages": {
                "run_alpha": _make_dvc_lock_stage(
                    params={"params.yaml": {"model.alpha": 0.1}},
                    outs=[("outputs/alpha.csv", alpha_txt)],
                ),
                "run_beta": _make_dvc_lock_stage(
                    params={"params.yaml": {"model.beta": 0.2}},
                    outs=[("outputs/beta.csv", beta_txt)],
                ),
            },
        },
    )
    _write_declared_record(
        repo,
        [
            _declared_step(
                step_id="dvc:dvc.yaml:run_alpha",
                step="run_alpha",
                inputs=[
                    _declared_file(
                        "params.yaml",
                        None,
                        "params-match",
                        params_sha256=eds.params_fingerprint({"model.alpha": 0.1}),
                    )
                ],
                outputs=[_declared_file("outputs/alpha.csv", alpha_txt, "matches-run")],
            ),
            _declared_step(
                step_id="dvc:dvc.yaml:run_beta",
                step="run_beta",
                inputs=[
                    _declared_file(
                        "params.yaml",
                        None,
                        "params-match",
                        params_sha256=eds.params_fingerprint({"model.beta": 0.2}),
                    )
                ],
                outputs=[_declared_file("outputs/beta.csv", beta_txt, "matches-run")],
            ),
        ],
    )
    ledger = cl.ClaimLedger(
        claims=[
            cl.Claim(id="C_A", title="Alpha", tables=["outputs/alpha.csv"]),
            cl.Claim(id="C_B", title="Beta", tables=["outputs/beta.csv"]),
        ]
    )

    # Whole params.yaml hits both claims.
    br_all = cl.blast_radius(ledger, repo, ["params.yaml"])
    assert br_all["affected_claims"] == ["C_A", "C_B"]

    # Inline selector `params.yaml:model.alpha` narrows to C_A only!
    br_alpha = cl.blast_radius(ledger, repo, ["params.yaml:model.alpha"])
    assert br_alpha["affected_claims"] == ["C_A"]
    assert [s["step"] for s in br_alpha["affected_steps"]] == ["run_alpha"]

    # Parent key `--param model` matches both `model.alpha` and `model.beta`!
    br_parent = cl.blast_radius(ledger, repo, ["params.yaml"], param_keys=["model"])
    assert br_parent["affected_claims"] == ["C_A", "C_B"]

    # If dvc.lock is missing, falls back conservatively to file-level inclusion + note!
    (repo / "dvc.lock").unlink()
    br_fallback = cl.blast_radius(ledger, repo, ["params.yaml:model.alpha"])
    assert br_fallback["affected_claims"] == ["C_A", "C_B"]
    assert len(br_fallback["param_filter_notes"]) >= 1


def test_flag_asset_propagates_automatically_through_declared_steps(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _build_three_stage_dvc_repo(repo)
    ledger = cl.ClaimLedger(
        analysis="demo",
        data_assets={"raw_counts": cl.DataAsset(id="raw_counts", path="data/raw/counts.csv")},
        claims=[
            # Intentionally does NOT manually declare `data_assets: ["raw_counts"]`!
            cl.Claim(id="C2", title="Summary", tables=["outputs/summary.csv"]),
            cl.Claim(id="C3", title="Downstream", depends_on_claims=["C2"]),
        ],
    )
    # Mark both claims standing (cleared).
    ev0 = cl.evaluate_ledger(ledger, repo)
    ledger.get_claim("C2").cleared_hash = ev0.claims["C2"].current_hash
    ev1 = cl.evaluate_ledger(ledger, repo)
    ledger.get_claim("C3").cleared_hash = ev1.claims["C3"].current_hash
    ev_clean = cl.evaluate_ledger(ledger, repo)
    assert ev_clean.claims["C2"].effective_state == "standing"
    assert ev_clean.claims["C3"].effective_state == "standing"

    ledger_path = repo / ".living" / "claims.json"
    cl.save_ledger(ledger, ledger_path, repo)

    # Flag `raw_counts` via CLI -> prints blast radius AND invalidates C2 + C3 automatically!
    rc = cl.main([
        "flag-asset",
        "raw_counts",
        "--caveat",
        "ambient RNA contamination",
        "--by",
        "Dr. Jane Doe",
        "--repo",
        str(repo),
        "--write",
    ])
    assert rc == 0
    out = capsys.readouterr().out
    assert "flagged data_asset raw_counts: ambient RNA contamination" in out
    assert "blast radius:" in out
    assert "C2" in out and "C3" in out

    reloaded = cl.load_ledger(ledger_path, repo)
    ev_flagged = cl.evaluate_ledger(reloaded, repo)
    assert ev_flagged.claims["C2"].effective_state == "open"
    assert "raw_counts" in ev_flagged.claims["C2"].flagged_assets
    assert any(
        "flagged_data_asset:raw_counts" in r and "via declared workflow -> outputs/summary.csv" in r
        for r in ev_flagged.claims["C2"].reasons
    )
    assert ev_flagged.claims["C3"].effective_state == "open"
    assert any("upstream_compromised:C2" in r for r in ev_flagged.claims["C3"].reasons)

    # gate-crystallize blocks both C2 and C3!
    gate = cl.gate_crystallize(reloaded, repo, ["C2", "C3"])
    assert not gate["eligible"]
    assert {b["claim_id"] for b in gate["blocked"]} == {"C2", "C3"}

    # Unflagging cleanly restores both C2 and C3 to standing!
    reloaded.unflag_data_asset("raw_counts", unflagged_by="Dr. Jane Doe", note="re-filtered")
    ev_restored = cl.evaluate_ledger(reloaded, repo)
    assert ev_restored.claims["C2"].effective_state == "standing"
    assert ev_restored.claims["C3"].effective_state == "standing"


def test_blast_radius_directory_inputs_outputs_and_cycles(repo: Path) -> None:
    _write(repo, "data/raw/sample1.csv", "x\n1\n")
    _write(repo, "outputs/bundle/summary.csv", "y\n2\n")
    _write_declared_record(
        repo,
        [
            _declared_step(
                step_id="dvc:dvc.yaml:bundle",
                step="bundle",
                inputs=[
                    _declared_file(
                        "data/raw", None, "directory", tool_hash={"md5": "0" * 32 + ".dir"}
                    )
                ],
                outputs=[
                    _declared_file(
                        "outputs/bundle", None, "directory", tool_hash={"md5": "1" * 32 + ".dir"}
                    )
                ],
            ),
            # Cyclic steps alongside to prove termination.
            _declared_step(
                step_id="dvc:dvc.yaml:cyc1",
                step="cyc1",
                inputs=[_declared_file("outputs/cyc_b.csv", "b\n", "matches-run")],
                outputs=[_declared_file("outputs/cyc_a.csv", "a\n", "matches-run")],
            ),
            _declared_step(
                step_id="dvc:dvc.yaml:cyc2",
                step="cyc2",
                inputs=[_declared_file("outputs/cyc_a.csv", "a\n", "matches-run")],
                outputs=[_declared_file("outputs/cyc_b.csv", "b\n", "matches-run")],
            ),
        ],
    )
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Bundle table", tables=["outputs/bundle/summary.csv"])]
    )
    br = cl.blast_radius(ledger, repo, ["data/raw/sample1.csv"])
    assert br["affected_claims"] == ["C1"]
    assert br["declared_dag_claims"] == ["C1"]

    br_cyc = cl.blast_radius(ledger, repo, ["outputs/cyc_a.csv"])
    assert len(br_cyc["affected_steps"]) == 2


def test_blast_radius_rejects_escaping_paths(repo: Path) -> None:
    ledger = cl.ClaimLedger(claims=[])
    with pytest.raises(cl.ClaimLedgerError):
        cl.blast_radius(ledger, repo, ["../outside.csv"])
    with pytest.raises(cl.ClaimLedgerError):
        cl.blast_radius(ledger, repo, ["/etc/passwd"])


# ---------------------------------------------------------------------------
# Feature #4: `.living/workflow.json` undeclared claim table detection
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("wf_tool", ["snakemake", "dvc"])
def test_workflow_json_flags_undeclared_claim_table_even_when_observed(
    repo: Path, wf_tool: str
) -> None:
    _write_workflow_json(repo, wf_tool)
    _, script_sha, _ = _write(repo, "scripts/ad_hoc.py", "print('ad hoc')\n")
    _, adhoc_sha, _ = _write(repo, "outputs/ad_hoc.csv", "a\n1\n")
    decl_txt = "b\n2\n"
    _write(repo, "outputs/declared.csv", decl_txt)
    _write(repo, "outputs/dir_out/part.csv", "c\n3\n")

    # Isolated observed write for `outputs/ad_hoc.csv` (would normally verify as observed_sole_script_verified!).
    _write_obs_store(
        repo,
        [_make_obs(repo, "obs1", created=[("outputs/ad_hoc.csv", adhoc_sha)], pre=1, post=2)],
    )
    _write_manifest(
        repo,
        "sess1",
        [
            _make_action(
                repo,
                "ev1",
                "obs1",
                script="scripts/ad_hoc.py",
                script_sha256=script_sha,
                bash_cmd="python3 scripts/ad_hoc.py",
            )
        ],
    )

    # Declared step produces `outputs/declared.csv` and directory `outputs/dir_out`, NOT `outputs/ad_hoc.csv`!
    _write_declared_record(
        repo,
        [
            _declared_step(
                step_id=f"{wf_tool}:wf:make_declared",
                tool=wf_tool,
                step="make_declared",
                workflow_file="Snakefile" if wf_tool == "snakemake" else "dvc.yaml",
                inputs=[],
                outputs=[
                    _declared_file("outputs/declared.csv", decl_txt, "matches-run"),
                    _declared_file("outputs/dir_out", None, "directory"),
                ],
            )
        ],
        tool=wf_tool,
        source="Snakefile" if wf_tool == "snakemake" else "dvc.yaml",
    )

    ledger = cl.ClaimLedger(
        claims=[
            cl.Claim(
                id="C_ADHOC",
                title="Ad hoc table",
                scripts=["scripts/ad_hoc.py"],
                tables=["outputs/ad_hoc.csv"],
            ),
            cl.Claim(id="C_DECL", title="Declared table", tables=["outputs/declared.csv"]),
            cl.Claim(id="C_DIR", title="Dir-covered table", tables=["outputs/dir_out/part.csv"]),
        ]
    )

    # `verify` demotes C_ADHOC to `unverified` (`table_not_in_declared_workflow`) and blocks `strict`!
    res_strict = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res_strict["workflow"]["tool"] == wf_tool
    assert res_strict["workflow"]["expects_declared_steps"] is True
    assert res_strict["claims"]["C_ADHOC"]["status"] == "unverified"
    assert res_strict["claims"]["C_ADHOC"]["unverified"][0]["code"] == "table_not_in_declared_workflow"
    assert len(res_strict["claims"]["C_ADHOC"]["blocking_reasons"]) == 1
    assert res_strict["claims"]["C_DECL"]["status"] == "verified"

    # `no-contradictions` surfaces it as an advisory warning (not a false contradiction).
    res_nc = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    assert res_nc["claims"]["C_ADHOC"]["status"] == "unverified"
    assert res_nc["claims"]["C_ADHOC"]["blocking_reasons"] == []
    assert any("table_not_in_declared_workflow" in w for w in res_nc["claims"]["C_ADHOC"]["advisory_warnings"])

    # `evaluate_ledger` (`check`) emits `table_not_in_declared_workflow` for C_ADHOC ONLY,
    # NOT for C_DECL or directory-covered C_DIR!
    ev = cl.evaluate_ledger(ledger, repo)
    wf_warns = [w for w in ev.dependency_warnings if w["kind"] == "table_not_in_declared_workflow"]
    assert len(wf_warns) == 1
    assert wf_warns[0]["claim_id"] == "C_ADHOC"
    assert wf_warns[0]["target"] == "outputs/ad_hoc.csv"
    assert wf_warns[0]["workflow_tool"] == wf_tool

    # Report formatter mentions configured workflow.
    report_txt = cpv.format_provenance_report(res_strict)
    assert f"Workflow: {wf_tool}" in report_txt


@pytest.mark.parametrize("tool_opt", [None, "none"])
def test_workflow_json_none_or_absent_preserves_observed_strict_verification(
    repo: Path, tool_opt: str | None
) -> None:
    if tool_opt is not None:
        _write_workflow_json(repo, tool_opt)
    _, script_sha, _ = _write(repo, "scripts/run.py", "print('ok')\n")
    _, out_sha, _ = _write(repo, "outputs/table.csv", "a\n1\n")
    _write_obs_store(
        repo,
        [_make_obs(repo, "obs1", created=[("outputs/table.csv", out_sha)], pre=1, post=2)],
    )
    _write_manifest(
        repo,
        "sess1",
        [
            _make_action(
                repo,
                "ev1",
                "obs1",
                script="scripts/run.py",
                script_sha256=script_sha,
                bash_cmd="python3 scripts/run.py",
            )
        ],
    )
    ledger = cl.ClaimLedger(
        claims=[
            cl.Claim(
                id="C1",
                title="Plain observed",
                scripts=["scripts/run.py"],
                tables=["outputs/table.csv"],
            )
        ]
    )
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res["claims"]["C1"]["status"] == "verified"
    assert res["workflow"]["expects_declared_steps"] is False

    ev = cl.evaluate_ledger(ledger, repo)
    assert not any(w["kind"] == "table_not_in_declared_workflow" for w in ev.dependency_warnings)


def test_workflow_json_symlink_malformed_and_declared_record_gaps_fail_safely(repo: Path) -> None:
    _write(repo, "outputs/t.csv", "x\n1\n")
    ledger = cl.ClaimLedger(claims=[cl.Claim(id="C1", title="T", tables=["outputs/t.csv"])])

    # 1. Symlinked .living/workflow.json -> `workflow_config_invalid` (never followed, never crashes!).
    outside = repo.parent / "wf_outside.json"
    outside.write_text(json.dumps({"workflow": {"tool": "dvc"}}), encoding="utf-8")
    os.symlink(outside, repo / ".living" / "workflow.json")

    res_sym = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res_sym["workflow"]["error"] == "linked"
    assert res_sym["claims"]["C1"]["status"] == "unverified"
    assert res_sym["claims"]["C1"]["unverified"][0]["code"] == "workflow_config_invalid"
    ev_sym = cl.evaluate_ledger(ledger, repo)
    assert any(w["kind"] == "workflow_config_invalid" for w in ev_sym.lineage_warnings)

    # 2. Malformed JSON in .living/workflow.json -> `workflow_config_invalid`.
    (repo / ".living" / "workflow.json").unlink()
    (repo / ".living" / "workflow.json").write_text("{not-json", encoding="utf-8")
    res_bad = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res_bad["workflow"]["error"] == "invalid_json"
    assert res_bad["claims"]["C1"]["unverified"][0]["code"] == "workflow_config_invalid"

    # 3. Valid workflow.json = "dvc", but corrupt declared-steps record ->
    #    reports `declared_workflow_records_incomplete` instead of falsely blaming table!
    _write_workflow_json(repo, "dvc")
    bad_rec = repo / ".living" / "log" / "declared-steps" / "dvc" / "broken.json"
    bad_rec.parent.mkdir(parents=True, exist_ok=True)
    bad_rec.write_text("{corrupt", encoding="utf-8")

    res_gap = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res_gap["claims"]["C1"]["status"] == "unverified"
    assert res_gap["claims"]["C1"]["unverified"][0]["code"] == "declared_workflow_records_incomplete"
    ev_gap = cl.evaluate_ledger(ledger, repo)
    assert any(w["kind"] == "invalid_declared_record" for w in ev_gap.lineage_warnings)
    assert not any(w["kind"] == "table_not_in_declared_workflow" for w in ev_gap.dependency_warnings)


# ---------------------------------------------------------------------------
# Codex review regression tests (P1-1..3, P2-1..8, P3-1..2)
# ---------------------------------------------------------------------------


def test_p1_1_multihop_traverses_producer_of_generated_dvc_params_yaml(repo: Path) -> None:
    """[P1-1] Upstream DVC stage generates `params.yaml`; editing producer's raw input triggers drift."""
    raw_txt = "k,v\nalpha,0.5\n"
    params_txt = json.dumps({"model": {"alpha": 0.5}}) + "\n"
    out_txt = "score\n0.5\n"
    _write(repo, "data/raw_hyper.csv", raw_txt)
    _write(repo, "params.yaml", params_txt)
    _write(repo, "outputs/model.csv", out_txt)
    _write_json_yaml(
        repo,
        "dvc.yaml",
        {"stages": {"gen_params": {"cmd": "gen"}, "fit": {"cmd": "fit"}}},
    )
    _write_json_yaml(
        repo,
        "dvc.lock",
        {
            "schema": "2.0",
            "stages": {
                "gen_params": _make_dvc_lock_stage(
                    deps=[("data/raw_hyper.csv", raw_txt)],
                    outs=[("params.yaml", params_txt)],
                ),
                "fit": _make_dvc_lock_stage(
                    params={"params.yaml": {"model.alpha": 0.5}},
                    outs=[("outputs/model.csv", out_txt)],
                ),
            },
        },
    )
    _write_declared_record(
        repo,
        [
            _declared_step(
                step_id="dvc:dvc.yaml:gen_params",
                step="gen_params",
                inputs=[_declared_file("data/raw_hyper.csv", raw_txt, "matches-run")],
                outputs=[_declared_file("params.yaml", params_txt, "matches-run")],
            ),
            _declared_step(
                step_id="dvc:dvc.yaml:fit",
                step="fit",
                inputs=[
                    _declared_file(
                        "params.yaml",
                        None,
                        "params-match",
                        params_sha256=eds.params_fingerprint({"model.alpha": 0.5}),
                    )
                ],
                outputs=[_declared_file("outputs/model.csv", out_txt, "matches-run")],
            ),
        ],
    )
    ledger = cl.ClaimLedger(claims=[cl.Claim(id="C1", title="Param producer", tables=["outputs/model.csv"])])

    # Clean state verifies in strict mode.
    res_clean = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res_clean["claims"]["C1"]["status"] == "verified"

    # Mutate `data/raw_hyper.csv` (upstream of generated `params.yaml`) while `params.yaml` stays unchanged!
    _write(repo, "data/raw_hyper.csv", "k,v\nalpha,9.9\n")
    res_drift = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res_drift["claims"]["C1"]["status"] == "contradiction"
    assert res_drift["claims"]["C1"]["contradictions"][0]["code"] == "declared_upstream_input_drifted"


def test_p1_2_chained_diamonds_deduplicate_findings_without_exponential_blowup(repo: Path) -> None:
    """[P1-2] A 55-step chain of 18 diamonds stays linear and deduplicated (never 2^18 copies)."""
    raw_txt = "seed\n1\n"
    _write(repo, "data/seed.csv", raw_txt)
    steps: list[dict[str, object]] = []
    # Root step J0: data/seed.csv -> data/j0.csv
    j0_txt = "j0\n1\n"
    _write(repo, "data/j0.csv", j0_txt)
    steps.append(
        _declared_step(
            step_id="dvc:dvc.yaml:j0",
            step="j0",
            inputs=[_declared_file("data/seed.csv", raw_txt, "matches-run")],
            outputs=[_declared_file("data/j0.csv", j0_txt, "matches-run")],
        )
    )
    prev_path = "data/j0.csv"
    prev_txt = j0_txt
    # 18 chained diamonds: 1 + 18*3 = 55 steps total (hop depth = 37 <= 64).
    for k in range(1, 19):
        a_path, b_path, j_path = f"data/a{k}.csv", f"data/b{k}.csv", f"data/j{k}.csv"
        a_txt, b_txt, j_txt = f"a{k}\n1\n", f"b{k}\n1\n", f"j{k}\n1\n"
        _write(repo, a_path, a_txt)
        _write(repo, b_path, b_txt)
        _write(repo, j_path, j_txt)
        steps.append(
            _declared_step(
                step_id=f"dvc:dvc.yaml:a{k}",
                step=f"a{k}",
                inputs=[_declared_file(prev_path, prev_txt, "matches-run")],
                outputs=[_declared_file(a_path, a_txt, "matches-run")],
            )
        )
        steps.append(
            _declared_step(
                step_id=f"dvc:dvc.yaml:b{k}",
                step=f"b{k}",
                inputs=[_declared_file(prev_path, prev_txt, "matches-run")],
                outputs=[_declared_file(b_path, b_txt, "matches-run")],
            )
        )
        steps.append(
            _declared_step(
                step_id=f"dvc:dvc.yaml:j{k}",
                step=f"j{k}",
                inputs=[
                    _declared_file(a_path, a_txt, "matches-run"),
                    _declared_file(b_path, b_txt, "matches-run"),
                ],
                outputs=[_declared_file(j_path, j_txt, "matches-run")],
            )
        )
        prev_path, prev_txt = j_path, j_txt

    _write_declared_record(repo, steps)
    # Drift the single root input!
    _write(repo, "data/seed.csv", "seed\n999\n")

    ledger = cl.ClaimLedger(claims=[cl.Claim(id="C_END", title="Diamond chain", tables=[prev_path])])
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    assert res["claims"]["C_END"]["status"] == "contradiction"
    drifted_inputs = res["claims"]["C_END"]["contradictions"][0]["drifted_inputs"]
    assert len(drifted_inputs) == 1
    assert drifted_inputs[0]["path"] == "data/seed.csv"


def test_p1_3_corrupt_upstream_declared_record_blocks_strict_verification(repo: Path) -> None:
    """[P1-3] Corrupting a separate upstream declared JSON file must NOT turn contradiction into verified."""
    raw_txt = "x\n1\n"
    mid_txt = "m\n1\n"
    fin_txt = "f\n1\n"
    _write(repo, "data/raw.csv", raw_txt)
    _write(repo, "data/mid.csv", mid_txt)
    _write(repo, "outputs/final.csv", fin_txt)
    _write_declared_record(
        repo,
        [
            _declared_step(
                step_id="dvc:s1.yaml:s1",
                step="s1",
                workflow_file="s1.yaml",
                inputs=[_declared_file("data/raw.csv", raw_txt, "matches-run")],
                outputs=[_declared_file("data/mid.csv", mid_txt, "matches-run")],
            )
        ],
        source="s1.yaml",
    )
    _write_declared_record(
        repo,
        [
            _declared_step(
                step_id="dvc:s2.yaml:s2",
                step="s2",
                workflow_file="s2.yaml",
                inputs=[_declared_file("data/mid.csv", mid_txt, "matches-run")],
                outputs=[_declared_file("outputs/final.csv", fin_txt, "matches-run")],
            )
        ],
        source="s2.yaml",
    )
    ledger = cl.ClaimLedger(claims=[cl.Claim(id="C1", title="Two-file chain", tables=["outputs/final.csv"])])

    # Mutate upstream input -> contradiction before corruption.
    _write(repo, "data/raw.csv", "x\n999\n")
    res_before = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res_before["claims"]["C1"]["status"] == "contradiction"

    # Now corrupt the separate upstream JSON record -> MUST degrade to `unverified` (blocks strict!),
    # never falsely flip to `verified`!
    s1_file = repo / ".living" / "log" / "declared-steps" / "dvc" / "s1.yaml.json"
    s1_file.write_text("{corrupt-json", encoding="utf-8")
    res_strict = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res_strict["claims"]["C1"]["status"] == "unverified"
    assert res_strict["claims"]["C1"]["blocking_reasons"]
    assert any(
        u["code"] == "declared_workflow_records_incomplete"
        for u in res_strict["claims"]["C1"]["unverified"]
    )
    # In `no-contradictions` mode, incomplete records remain unverified (advisory, not false contradiction).
    res_nc = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    assert res_nc["claims"]["C1"]["status"] == "unverified"
    assert res_nc["claims"]["C1"]["blocking_reasons"] == []


def test_p2_1_unexported_dvc_rerun_with_subsequent_input_edit_is_contradiction(repo: Path) -> None:
    """[P2-1] Unexported DVC rerun followed by another input edit (or revert) must emit contradiction."""
    texts = _build_three_stage_dvc_repo(repo)
    raw_v2 = "gene,count\nA,200\n"
    clean_v2 = "gene,norm\nA,20.0\n"
    model_v2 = "gene,score\nA,2.0\n"
    sum_v2 = "metric,value\nmean,2.0\n"
    _write(repo, "data/raw/counts.csv", raw_v2)
    _write(repo, "data/clean.csv", clean_v2)
    _write(repo, "outputs/model.csv", model_v2)
    _write(repo, "outputs/summary.csv", sum_v2)
    _write_json_yaml(
        repo,
        "dvc.lock",
        {
            "schema": "2.0",
            "stages": {
                "prep": _make_dvc_lock_stage(
                    deps=[("data/raw/counts.csv", raw_v2), ("scripts/01_prep.py", texts["s1_txt"])],
                    params={"params.yaml": {"prep.min_count": 5}},
                    outs=[("data/clean.csv", clean_v2)],
                ),
                "model": _make_dvc_lock_stage(
                    deps=[("data/clean.csv", clean_v2), ("scripts/02_model.py", texts["s2_txt"])],
                    outs=[("outputs/model.csv", model_v2)],
                ),
                "summarize": _make_dvc_lock_stage(
                    deps=[("outputs/model.csv", model_v2), ("scripts/03_summarize.py", texts["s3_txt"])],
                    outs=[("outputs/summary.csv", sum_v2)],
                ),
            },
        },
    )
    # Re-export ONLY downstream `summarize` so upstream `prep` + `model` exports are stale vs live dvc.lock.
    _write_declared_record(
        repo,
        [
            _declared_step(
                step_id="dvc:dvc.yaml:prep",
                step="prep",
                inputs=[
                    _declared_file("data/raw/counts.csv", texts["raw_txt"], "matches-run"),
                    _declared_file("scripts/01_prep.py", texts["s1_txt"], "matches-run"),
                    _declared_file(
                        "params.yaml",
                        None,
                        "params-match",
                        params_sha256=eds.params_fingerprint({"prep.min_count": 5}),
                    ),
                ],
                outputs=[_declared_file("data/clean.csv", texts["clean_txt"], "matches-run")],
            ),
            _declared_step(
                step_id="dvc:dvc.yaml:model",
                step="model",
                inputs=[
                    _declared_file("data/clean.csv", texts["clean_txt"], "matches-run"),
                    _declared_file("scripts/02_model.py", texts["s2_txt"], "matches-run"),
                ],
                outputs=[_declared_file("outputs/model.csv", texts["model_txt"], "matches-run")],
            ),
            _declared_step(
                step_id="dvc:dvc.yaml:summarize",
                step="summarize",
                inputs=[
                    _declared_file("outputs/model.csv", model_v2, "matches-run"),
                    _declared_file("scripts/03_summarize.py", texts["s3_txt"], "matches-run"),
                ],
                outputs=[_declared_file("outputs/summary.csv", sum_v2, "matches-run")],
            ),
        ],
    )
    ledger = cl.ClaimLedger(claims=[cl.Claim(id="C2", title="Rerun test", tables=["outputs/summary.csv"])])

    # 1. Clean unexported rerun (all live outs/deps/params match dvc.lock) -> unverified, NOT contradiction.
    res_clean_rerun = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    assert res_clean_rerun["claims"]["C2"]["status"] == "unverified"
    assert res_clean_rerun["claims"]["C2"]["blocking_reasons"] == []
    assert res_clean_rerun["claims"]["C2"]["unverified"][0]["code"] == "declared_upstream_export_stale"

    # 2. Now mutate `data/raw/counts.csv` AGAIN to v3 without rerunning DVC -> MUST be contradiction!
    _write(repo, "data/raw/counts.csv", "gene,count\nA,300\n")
    res_drifted_v3 = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    assert res_drifted_v3["claims"]["C2"]["status"] == "contradiction"
    assert res_drifted_v3["claims"]["C2"]["blocking_reasons"]
    assert res_drifted_v3["claims"]["C2"]["contradictions"][0]["code"] == "declared_upstream_input_drifted"

    # 3. Even reverting `data/raw/counts.csv` back to v1 (matching stale export, disagreeing with live lock)
    #    MUST STILL be contradiction!
    _write(repo, "data/raw/counts.csv", texts["raw_txt"])
    res_reverted_v1 = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    assert res_reverted_v1["claims"]["C2"]["status"] == "contradiction"
    assert res_reverted_v1["claims"]["C2"]["contradictions"][0]["code"] == "declared_upstream_input_drifted"

    # 4. Restore `raw_v2` and mutate `params.yaml` (`prep.min_count: 5 -> 99`) -> param contradiction!
    _write(repo, "data/raw/counts.csv", raw_v2)
    _write_json_yaml(repo, "params.yaml", {"prep": {"min_count": 99}, "other": {"flag": True}})
    res_param = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    assert res_param["claims"]["C2"]["status"] == "contradiction"
    assert res_param["claims"]["C2"]["contradictions"][0]["code"] == "declared_upstream_param_drifted"


def test_p2_2_cross_tool_competing_producers_disambiguated_by_digest_evidence(repo: Path) -> None:
    """[P2-2] Older DVC export vs matching Snakemake export resolves by digest, not tool name alone."""
    raw_txt = "r\n1\n"
    mid_v1 = "m\nold\n"
    mid_v2 = "m\nnew\n"
    fin_txt = "f\n2\n"
    _write(repo, "data/raw.csv", raw_txt)
    _write(repo, "data/mid.csv", mid_v2)
    _write(repo, "outputs/fin.csv", fin_txt)

    # Older DVC step recorded mid_v1; Snakemake step recorded mid_v2 (matching DVC consumer's input!).
    _write_declared_record(
        repo,
        [
            _declared_step(
                step_id="dvc:dvc.yaml:old_prep",
                tool="dvc",
                step="old_prep",
                inputs=[_declared_file("data/raw.csv", raw_txt, "matches-run")],
                outputs=[_declared_file("data/mid.csv", mid_v1, "matches-run")],
            ),
            _declared_step(
                step_id="dvc:dvc.yaml:consume",
                tool="dvc",
                step="consume",
                inputs=[_declared_file("data/mid.csv", mid_v2, "matches-run")],
                outputs=[_declared_file("outputs/fin.csv", fin_txt, "matches-run")],
            ),
        ],
        tool="dvc",
        source="dvc.yaml",
    )
    _write_declared_record(
        repo,
        [
            _declared_step(
                step_id="snakemake:Snakefile:smk_prep",
                tool="snakemake",
                step="smk_prep",
                workflow_file="Snakefile",
                inputs=[_declared_file("data/raw.csv", raw_txt, "at-export")],
                outputs=[_declared_file("data/mid.csv", mid_v2, "at-export")],
            )
        ],
        tool="snakemake",
        source="Snakefile",
    )
    ledger = cl.ClaimLedger(claims=[cl.Claim(id="C1", title="Hybrid", tables=["outputs/fin.csv"])])
    # Must select Snakemake (digest matches mid_v2) -> unverified (`at-export`), NOT false handoff contradiction!
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    assert res["claims"]["C1"]["status"] == "unverified"
    assert res["claims"]["C1"]["blocking_reasons"] == []
    assert not any(
        c["code"] == "declared_chain_handoff_mismatch"
        for c in res["claims"]["C1"]["contradictions"]
    )


def test_p2_3_exact_path_directory_producer_links_sync_and_upstream_drift(repo: Path) -> None:
    """[P2-3] Stage 1 outputs directory `data/clean` and Stage 2 depends on `data/clean` directly."""
    raw_txt = "x\n1\n"
    fin_txt = "y\n2\n"
    _write(repo, "data/raw.csv", raw_txt)
    _write(repo, "data/clean/part1.csv", "p\n1\n")
    _write(repo, "outputs/final.csv", fin_txt)
    _write(repo, "scripts/prep_dir.py", "print('prep')\n")
    _write_json_yaml(repo, "dvc.yaml", {"stages": {"prep": {"cmd": "x"}, "agg": {"cmd": "y"}}})
    _write_declared_record(
        repo,
        [
            _declared_step(
                step_id="dvc:dvc.yaml:prep",
                step="prep",
                inputs=[
                    _declared_file("data/raw.csv", raw_txt, "matches-run"),
                    _declared_file("scripts/prep_dir.py", "print('prep')\n", "matches-run"),
                ],
                outputs=[{"path": "data/clean", "hash_status": "directory", "sha256": None}],
            ),
            _declared_step(
                step_id="dvc:dvc.yaml:agg",
                step="agg",
                inputs=[{"path": "data/clean", "hash_status": "directory", "sha256": None}],
                outputs=[_declared_file("outputs/final.csv", fin_txt, "matches-run")],
            ),
        ],
    )
    graph = cdd.load_declared_step_graph(repo)
    assert graph.producers_for_output("data/clean") == ["declared:dvc:dvc.yaml:prep"]

    # Sync discovers scripts/prep_dir.py across the exact directory edge!
    ledger = cl.ClaimLedger(claims=[cl.Claim(id="C1", title="Dir chain", tables=["outputs/final.csv"])])
    sync_res = cl.sync_declared_deps(ledger, repo)
    assert "scripts/prep_dir.py" in sync_res["changes"]["C1"]["scripts"]

    # Mutating Stage 1's raw input propagates as `declared_upstream_input_drifted`!
    _write(repo, "data/raw.csv", "x\n999\n")
    prov = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    assert prov["claims"]["C1"]["status"] == "contradiction"
    assert prov["claims"]["C1"]["contradictions"][0]["code"] == "declared_upstream_input_drifted"


def test_p2_4_blast_radius_and_flag_asset_cover_derived_data_assets(repo: Path) -> None:
    """[P2-4] Claim referencing derived `clean.csv` via `depends_on.data_assets` is in blast radius."""
    _build_three_stage_dvc_repo(repo)
    ledger = cl.ClaimLedger(
        analysis="demo",
        data_assets={
            "raw_counts": cl.DataAsset(id="raw_counts", path="data/raw/counts.csv"),
            "clean_counts": cl.DataAsset(id="clean_counts", path="data/clean.csv"),
        },
        claims=[
            # References `clean_counts` only via `data_assets` (no workflow table listed!).
            cl.Claim(id="C_DERIVED", title="Derived asset claim", data_assets=["clean_counts"]),
            cl.Claim(id="C_CHILD", title="Child of derived", depends_on_claims=["C_DERIVED"]),
        ],
    )
    br = cl.blast_radius(ledger, repo, ["data/raw/counts.csv"])
    assert "C_DERIVED" in br["declared_dag_claims"]
    assert "C_CHILD" in br["transitive_claims"]
    assert br["affected_claims"] == ["C_DERIVED", "C_CHILD"]

    # Flagging `raw_counts` automatically invalidates C_DERIVED and C_CHILD in evaluate_ledger!
    ev0 = cl.evaluate_ledger(ledger, repo)
    ledger.get_claim("C_DERIVED").cleared_hash = ev0.claims["C_DERIVED"].current_hash
    ev1 = cl.evaluate_ledger(ledger, repo)
    ledger.get_claim("C_CHILD").cleared_hash = ev1.claims["C_CHILD"].current_hash
    assert cl.evaluate_ledger(ledger, repo).claims["C_DERIVED"].effective_state == "standing"

    ledger.flag_data_asset("raw_counts", caveat="corrupted raw", flagged_by="Dr. Jane Doe")
    ev_flag = cl.evaluate_ledger(ledger, repo)
    assert ev_flag.claims["C_DERIVED"].effective_state == "open"
    assert "raw_counts" in ev_flag.claims["C_DERIVED"].flagged_assets
    assert ev_flag.claims["C_CHILD"].effective_state == "open"


def test_p2_5_truncated_walk_surfaces_gap_and_fails_closed_for_flagged_assets(repo: Path) -> None:
    """[P2-5] Chains exceeding MAX_WALK_DEPTH (>64) surface truncation and never leave deep claims standing."""
    n_steps = cdd.MAX_WALK_DEPTH + 3
    _write(repo, "data/s0.csv", "0\n")
    steps: list[dict[str, object]] = []
    for idx in range(1, n_steps + 1):
        in_p = f"data/s{idx - 1}.csv"
        out_p = f"data/s{idx}.csv"
        _write(repo, out_p, f"{idx}\n")
        steps.append(
            _declared_step(
                step_id=f"dvc:dvc.yaml:step_{idx}",
                step=f"step_{idx}",
                inputs=[_declared_file(in_p, f"{idx - 1}\n", "matches-run")],
                outputs=[_declared_file(out_p, f"{idx}\n", "matches-run")],
            )
        )
    _write(repo, "outputs/unrelated.csv", "u\n")
    _write_declared_record(repo, steps)

    final_table = f"data/s{n_steps}.csv"
    ledger = cl.ClaimLedger(
        analysis="deep",
        data_assets={"seed": cl.DataAsset(id="seed", path="data/s0.csv")},
        claims=[
            cl.Claim(id="C_DEEP", title="Beyond depth cutoff", tables=[final_table]),
            cl.Claim(id="C_UNREL", title="Manual table outside workflow", tables=["outputs/unrelated.csv"]),
        ],
    )
    # 1. blast-radius reports `truncated: True` and `blast_radius_truncated` gap!
    br = cl.blast_radius(ledger, repo, ["seed"])
    assert br["truncated"] is True
    assert any(g["kind"] == "blast_radius_truncated" for g in br["gaps"])

    # 2. Backward audit & sync also report truncation warnings/gaps!
    ev_clean = cl.evaluate_ledger(ledger, repo)
    assert any(w["kind"] == "declared_walk_truncated" for w in ev_clean.lineage_warnings)
    sync_res = cl.sync_declared_deps(ledger, repo)
    assert sync_res["truncated"] is True
    assert any(g["kind"] == "declared_walk_truncated" for g in sync_res["gaps"])

    # 3. Flagging `seed` fails closed on C_DEEP (covered by declared workflow beyond cutoff)
    #    while leaving C_UNREL (not in declared workflow) unaffected!
    ledger.get_claim("C_DEEP").cleared_hash = ev_clean.claims["C_DEEP"].current_hash
    ledger.get_claim("C_UNREL").cleared_hash = ev_clean.claims["C_UNREL"].current_hash
    assert cl.evaluate_ledger(ledger, repo).claims["C_DEEP"].effective_state == "standing"

    ledger.flag_data_asset("seed", caveat="bad seed", flagged_by="Dr. Jane Doe")
    ev_flag = cl.evaluate_ledger(ledger, repo)
    assert ev_flag.claims["C_DEEP"].effective_state == "open"
    assert "seed" in ev_flag.claims["C_DEEP"].flagged_assets
    assert any("truncated" in r for r in ev_flag.claims["C_DEEP"].reasons)
    assert any(w["kind"] == "flagged_asset_walk_truncated" for w in ev_flag.lineage_warnings)
    assert ev_flag.claims["C_UNREL"].effective_state == "standing"


def test_p2_6_unhashable_tool_field_in_declared_record_does_not_crash(repo: Path) -> None:
    """[P2-6] JSON list/dict in `tool` or `schema` must record a gap instead of raising TypeError."""
    _write(repo, "outputs/t.csv", "x\n1\n")
    bad_file = repo / ".living" / "log" / "declared-steps" / "dvc" / "bad_tool.json"
    bad_file.parent.mkdir(parents=True, exist_ok=True)
    bad_file.write_text(
        json.dumps({"schema": cdd.DECLARED_SCHEMA, "tool": ["dvc"], "steps": []}),
        encoding="utf-8",
    )
    graph = cdd.load_declared_step_graph(repo)
    assert any(g["kind"] == "invalid_declared_record" for g in graph.gaps)

    ledger = cl.ClaimLedger(claims=[cl.Claim(id="C1", title="T", tables=["outputs/t.csv"])])
    ev = cl.evaluate_ledger(ledger, repo)
    assert any(w["kind"] == "invalid_declared_record" for w in ev.lineage_warnings)
    sync_res = cl.sync_declared_deps(ledger, repo)
    assert any(g["kind"] == "invalid_declared_record" for g in sync_res["gaps"])
    br = cl.blast_radius(ledger, repo, ["outputs/t.csv"])
    assert any(g["kind"] == "invalid_declared_record" for g in br["gaps"])
    prov = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert prov["claims"]["C1"]["status"] == "unverified"


def test_p2_7_flag_asset_write_does_not_fail_when_asset_path_is_non_relative(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """[P2-7] `flag-asset --write` succeeds (exit 0) even if a legacy asset path fails blast-radius."""
    ledger_path = repo / ".living" / "claims.json"
    raw_ledger = {
        "schema_version": cl.SCHEMA_VERSION,
        "analysis": "legacy",
        "data_assets": {
            "external_ds": {
                "id": "external_ds",
                "path": "/abs/external/dataset.h5ad",
                "status": "ok",
            }
        },
        "claims": [],
    }
    ledger_path.write_text(json.dumps(raw_ledger, indent=2), encoding="utf-8")

    rc = cl.main([
        "flag-asset",
        "external_ds",
        "--caveat",
        "batch effect",
        "--by",
        "Dr. Jane Doe",
        "--repo",
        str(repo),
        "--write",
        "--json",
    ])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["asset"]["status"] == "flagged"
    assert out["blast_radius"] is None
    assert "blast_radius_error" in out
    reloaded = cl.load_ledger(ledger_path, repo)
    assert reloaded.data_assets["external_ds"].status == "flagged"


def test_p2_8_linked_directories_never_listed_outside_repo_and_never_cover_outputs(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[P2-8] Symlinked directory paths are rejected before canonical_spelling & excluded from coverage."""
    outside = repo.parent / "outside_dir"
    outside.mkdir()
    (outside / "sample.csv").write_text("x\n1\n", encoding="utf-8")
    os.symlink(outside, repo / "alias", target_is_directory=True)

    listed_outside: list[str] = []
    real_listdir = os.listdir

    def _spy_listdir(path: object = ".") -> list[str]:
        if isinstance(path, (str, os.PathLike)):
            try:
                if Path(path).resolve() == outside.resolve():
                    listed_outside.append(str(path))
            except OSError:
                pass
        return real_listdir(path)

    monkeypatch.setattr(os, "listdir", _spy_listdir)

    graph = cdd.build_declared_step_graph(
        {
            "declared:A": {
                "outputs": [
                    {"path": "alias/sample.csv", "hash_status": "linked"},
                    {"path": "alias/sample.csv", "hash_status": "matches-run"},
                ]
            }
        },
        repo,
    )
    assert graph.covers_output("alias/sample.csv") is False
    assert graph.producers_for_output("alias/sample.csv") == []
    assert cpv._canonical_repo_rel("alias/sample.csv", os.path.realpath(repo)) == "alias/sample.csv"
    assert listed_outside == []


def test_p3_1_sync_linear_three_claims_adds_only_minimal_non_redundant_edges(repo: Path) -> None:
    """[P3-1] Syncing linear workflow C1 -> C2 -> C3 links C2->C1 and C3->C2 only (not redundant C3->C1)."""
    _write(repo, "data/raw.csv", "r\n1\n")
    _write(repo, "outputs/t1.csv", "a\n1\n")
    _write(repo, "outputs/t2.csv", "b\n2\n")
    _write(repo, "outputs/t3.csv", "c\n3\n")
    _write_json_yaml(repo, "dvc.yaml", {"stages": {"s1": {"cmd": "1"}, "s2": {"cmd": "2"}, "s3": {"cmd": "3"}}})
    _write_declared_record(
        repo,
        [
            _declared_step(
                step_id="dvc:dvc.yaml:s1",
                step="s1",
                inputs=[_declared_file("data/raw.csv", "r\n1\n", "matches-run")],
                outputs=[_declared_file("outputs/t1.csv", "a\n1\n", "matches-run")],
            ),
            _declared_step(
                step_id="dvc:dvc.yaml:s2",
                step="s2",
                inputs=[_declared_file("outputs/t1.csv", "a\n1\n", "matches-run")],
                outputs=[_declared_file("outputs/t2.csv", "b\n2\n", "matches-run")],
            ),
            _declared_step(
                step_id="dvc:dvc.yaml:s3",
                step="s3",
                inputs=[_declared_file("outputs/t2.csv", "b\n2\n", "matches-run")],
                outputs=[_declared_file("outputs/t3.csv", "c\n3\n", "matches-run")],
            ),
        ],
    )
    ledger = cl.ClaimLedger(
        claims=[
            cl.Claim(id="C1", title="Stage 1", tables=["outputs/t1.csv"]),
            cl.Claim(id="C2", title="Stage 2", tables=["outputs/t2.csv"]),
            cl.Claim(id="C3", title="Stage 3", tables=["outputs/t3.csv"]),
        ]
    )
    res = cl.sync_declared_deps(ledger, repo)
    assert ledger.get_claim("C1").depends_on_claims == []
    assert ledger.get_claim("C2").depends_on_claims == ["C1"]
    assert ledger.get_claim("C3").depends_on_claims == ["C2"]
    assert res["changes"]["C3"]["claims"] == ["C2"]


def test_p3_2_blast_radius_whole_file_target_overrides_same_file_key_selector(repo: Path) -> None:
    """[P3-2] Passing both `params.yaml` and `params.yaml:model.alpha` preserves whole-file impact."""
    alpha_txt = "a\n1\n"
    beta_txt = "b\n2\n"
    _write(repo, "outputs/alpha.csv", alpha_txt)
    _write(repo, "outputs/beta.csv", beta_txt)
    _write_json_yaml(repo, "params.yaml", {"model": {"alpha": 0.1, "beta": 0.2}})
    _write_json_yaml(repo, "dvc.yaml", {"stages": {"run_alpha": {"cmd": "a"}, "run_beta": {"cmd": "b"}}})
    _write_json_yaml(
        repo,
        "dvc.lock",
        {
            "schema": "2.0",
            "stages": {
                "run_alpha": _make_dvc_lock_stage(
                    params={"params.yaml": {"model.alpha": 0.1}},
                    outs=[("outputs/alpha.csv", alpha_txt)],
                ),
                "run_beta": _make_dvc_lock_stage(
                    params={"params.yaml": {"model.beta": 0.2}},
                    outs=[("outputs/beta.csv", beta_txt)],
                ),
            },
        },
    )
    _write_declared_record(
        repo,
        [
            _declared_step(
                step_id="dvc:dvc.yaml:run_alpha",
                step="run_alpha",
                inputs=[
                    _declared_file(
                        "params.yaml",
                        None,
                        "params-match",
                        params_sha256=eds.params_fingerprint({"model.alpha": 0.1}),
                    )
                ],
                outputs=[_declared_file("outputs/alpha.csv", alpha_txt, "matches-run")],
            ),
            _declared_step(
                step_id="dvc:dvc.yaml:run_beta",
                step="run_beta",
                inputs=[
                    _declared_file(
                        "params.yaml",
                        None,
                        "params-match",
                        params_sha256=eds.params_fingerprint({"model.beta": 0.2}),
                    )
                ],
                outputs=[_declared_file("outputs/beta.csv", beta_txt, "matches-run")],
            ),
        ],
    )
    ledger = cl.ClaimLedger(
        claims=[
            cl.Claim(id="C_A", title="Alpha", tables=["outputs/alpha.csv"]),
            cl.Claim(id="C_B", title="Beta", tables=["outputs/beta.csv"]),
        ]
    )
    # Whole-file + key selector in either order must hit BOTH C_A and C_B!
    br_fwd = cl.blast_radius(ledger, repo, ["params.yaml", "params.yaml:model.alpha"])
    assert br_fwd["affected_claims"] == ["C_A", "C_B"]
    br_rev = cl.blast_radius(ledger, repo, ["params.yaml:model.alpha", "params.yaml"])
    assert br_rev["affected_claims"] == ["C_A", "C_B"]


# ---------------------------------------------------------------------------
# Codex round-2 regression tests (R2-P1-1, R2-P1-2, R2-P2-1, R2-P2-2)
# ---------------------------------------------------------------------------


def test_r2_p1_1_dvc_rerun_switching_inputs_follows_live_deps_not_dropped_export(repo: Path) -> None:
    """[R2-P1-1] Clean unexported DVC rerun switching from `old.csv` to `new.csv` follows live deps only."""
    raw_old = "r\nold\n"
    old_mid = "m\nold\n"
    raw_new = "r\nnew\n"
    new_mid = "m\nnew\n"
    clean_v1 = "c\n1\n"
    clean_v2 = "c\n2\n"
    fin_v2 = "f\n2\n"
    _write(repo, "data/raw_old.csv", raw_old)
    _write(repo, "data/old_mid.csv", old_mid)
    _write(repo, "data/raw_new.csv", raw_new)
    _write(repo, "data/new_mid.csv", new_mid)
    _write(repo, "data/clean.csv", clean_v2)
    _write(repo, "outputs/final.csv", fin_v2)

    _write_json_yaml(
        repo,
        "dvc.yaml",
        {
            "stages": {
                "prep_old": {"cmd": "1"},
                "prep_new": {"cmd": "2"},
                "model": {"cmd": "3"},
                "final": {"cmd": "4"},
            }
        },
    )
    # Live dvc.lock: `model` switched from `old_mid.csv` to `new_mid.csv` and reran cleanly to `clean_v2`.
    _write_json_yaml(
        repo,
        "dvc.lock",
        {
            "schema": "2.0",
            "stages": {
                "prep_old": _make_dvc_lock_stage(
                    deps=[("data/raw_old.csv", raw_old)], outs=[("data/old_mid.csv", old_mid)]
                ),
                "prep_new": _make_dvc_lock_stage(
                    deps=[("data/raw_new.csv", raw_new)], outs=[("data/new_mid.csv", new_mid)]
                ),
                "model": _make_dvc_lock_stage(
                    deps=[("data/new_mid.csv", new_mid)], outs=[("data/clean.csv", clean_v2)]
                ),
                "final": _make_dvc_lock_stage(
                    deps=[("data/clean.csv", clean_v2)], outs=[("outputs/final.csv", fin_v2)]
                ),
            },
        },
    )
    # Stale export of `model` still lists `old_mid.csv` -> `clean_v1`; `final` is freshly exported.
    _write_declared_record(
        repo,
        [
            _declared_step(
                step_id="dvc:dvc.yaml:prep_old",
                step="prep_old",
                inputs=[_declared_file("data/raw_old.csv", raw_old, "matches-run")],
                outputs=[_declared_file("data/old_mid.csv", old_mid, "matches-run")],
            ),
            _declared_step(
                step_id="dvc:dvc.yaml:prep_new",
                step="prep_new",
                inputs=[_declared_file("data/raw_new.csv", raw_new, "matches-run")],
                outputs=[_declared_file("data/new_mid.csv", new_mid, "matches-run")],
            ),
            _declared_step(
                step_id="dvc:dvc.yaml:model",
                step="model",
                inputs=[_declared_file("data/old_mid.csv", old_mid, "matches-run")],
                outputs=[_declared_file("data/clean.csv", clean_v1, "matches-run")],
            ),
            _declared_step(
                step_id="dvc:dvc.yaml:final",
                step="final",
                inputs=[_declared_file("data/clean.csv", clean_v2, "matches-run")],
                outputs=[_declared_file("outputs/final.csv", fin_v2, "matches-run")],
            ),
        ],
    )
    ledger = cl.ClaimLedger(claims=[cl.Claim(id="C1", title="Switched input", tables=["outputs/final.csv"])])

    # Mutate dropped `data/raw_old.csv` -> MUST NOT cause a false contradiction on `C1`!
    _write(repo, "data/raw_old.csv", "r\nDRIFTED_OLD\n")
    res_old = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    assert res_old["claims"]["C1"]["status"] == "unverified"
    assert res_old["claims"]["C1"]["blocking_reasons"] == []
    assert res_old["claims"]["C1"]["unverified"][0]["code"] == "declared_upstream_export_stale"

    # Mutate active live upstream `data/raw_new.csv` -> MUST catch contradiction!
    _write(repo, "data/raw_new.csv", "r\nDRIFTED_NEW\n")
    res_new = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    assert res_new["claims"]["C1"]["status"] == "contradiction"
    assert res_new["claims"]["C1"]["contradictions"][0]["code"] == "declared_upstream_input_drifted"


def test_r2_p1_2_superseded_dvc_rerun_diamonds_are_memoized_bounded(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[R2-P1-2] A 29-stage chain of 9 superseded DVC rerun diamonds stays O(V) (never 2^9 inspections)."""
    seed_v1, seed_v2 = "s\n1\n", "s\n2\n"
    _write(repo, "data/seed.csv", seed_v2)
    j0_v1, j0_v2 = "j0\n1\n", "j0\n2\n"
    _write(repo, "data/j0.csv", j0_v2)

    yaml_stages: dict[str, object] = {"j0": {"cmd": "j0"}}
    lock_stages: dict[str, object] = {
        "j0": _make_dvc_lock_stage(
            deps=[("data/seed.csv", seed_v2)], outs=[("data/j0.csv", j0_v2)]
        )
    }
    steps: list[dict[str, object]] = [
        _declared_step(
            step_id="dvc:dvc.yaml:j0",
            step="j0",
            inputs=[_declared_file("data/seed.csv", seed_v1, "matches-run")],
            outputs=[_declared_file("data/j0.csv", j0_v1, "matches-run")],
        )
    ]
    prev_p, prev_v1, prev_v2 = "data/j0.csv", j0_v1, j0_v2
    for k in range(1, 10):  # 9 diamonds -> 1 + 9*3 + 1 final = 29 stages
        ap, bp, jp = f"data/a{k}.csv", f"data/b{k}.csv", f"data/j{k}.csv"
        av1, av2 = f"a{k}\n1\n", f"a{k}\n2\n"
        bv1, bv2 = f"b{k}\n1\n", f"b{k}\n2\n"
        jv1, jv2 = f"j{k}\n1\n", f"j{k}\n2\n"
        _write(repo, ap, av2)
        _write(repo, bp, bv2)
        _write(repo, jp, jv2)
        for nm in (f"a{k}", f"b{k}", f"j{k}"):
            yaml_stages[nm] = {"cmd": nm}
        lock_stages[f"a{k}"] = _make_dvc_lock_stage(deps=[(prev_p, prev_v2)], outs=[(ap, av2)])
        lock_stages[f"b{k}"] = _make_dvc_lock_stage(deps=[(prev_p, prev_v2)], outs=[(bp, bv2)])
        lock_stages[f"j{k}"] = _make_dvc_lock_stage(
            deps=[(ap, av2), (bp, bv2)], outs=[(jp, jv2)]
        )
        steps.extend([
            _declared_step(
                step_id=f"dvc:dvc.yaml:a{k}",
                step=f"a{k}",
                inputs=[_declared_file(prev_p, prev_v1, "matches-run")],
                outputs=[_declared_file(ap, av1, "matches-run")],
            ),
            _declared_step(
                step_id=f"dvc:dvc.yaml:b{k}",
                step=f"b{k}",
                inputs=[_declared_file(prev_p, prev_v1, "matches-run")],
                outputs=[_declared_file(bp, bv1, "matches-run")],
            ),
            _declared_step(
                step_id=f"dvc:dvc.yaml:j{k}",
                step=f"j{k}",
                inputs=[
                    _declared_file(ap, av1, "matches-run"),
                    _declared_file(bp, bv1, "matches-run"),
                ],
                outputs=[_declared_file(jp, jv1, "matches-run")],
            ),
        ])
        prev_p, prev_v1, prev_v2 = jp, jv1, jv2

    fin_v2 = "fin\n2\n"
    _write(repo, "outputs/fin.csv", fin_v2)
    yaml_stages["fin"] = {"cmd": "fin"}
    lock_stages["fin"] = _make_dvc_lock_stage(
        deps=[(prev_p, prev_v2)], outs=[("outputs/fin.csv", fin_v2)]
    )
    steps.append(
        _declared_step(
            step_id="dvc:dvc.yaml:fin",
            step="fin",
            inputs=[_declared_file(prev_p, prev_v2, "matches-run")],
            outputs=[_declared_file("outputs/fin.csv", fin_v2, "matches-run")],
        )
    )
    _write_json_yaml(repo, "dvc.yaml", {"stages": yaml_stages})
    _write_json_yaml(repo, "dvc.lock", {"schema": "2.0", "stages": lock_stages})
    _write_declared_record(repo, steps)

    call_count = 0
    orig_inspect = cpv._inspect_live_dvc_lock_stage

    def _counting_inspect(*args: object, **kwargs: object) -> object:
        nonlocal call_count
        call_count += 1
        return orig_inspect(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(cpv, "_inspect_live_dvc_lock_stage", _counting_inspect)

    ledger = cl.ClaimLedger(claims=[cl.Claim(id="C_D", title="Rerun diamonds", tables=["outputs/fin.csv"])])
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    assert res["claims"]["C_D"]["status"] == "unverified"
    assert res["claims"]["C_D"]["blocking_reasons"] == []
    assert call_count <= 30, f"expected bounded O(V) inspections, got {call_count}"


def test_r2_p2_1_renamed_live_dvc_stage_output_does_not_attribute_live_drift_to_old_file(
    repo: Path,
) -> None:
    """[R2-P2-1] If a DVC stage renames its output in live lock, drift on the replacement stage
    must NOT falsely contradict a downstream claim still bound to the retained old file."""
    in_old = "x\n1\n"
    out_old = "o\n1\n"
    in_new = "y\n1\n"
    out_new = "n\n1\n"
    fin_txt = "f\n1\n"
    _write(repo, "data/in_old.csv", in_old)
    _write(repo, "data/out_old.csv", out_old)
    _write(repo, "data/in_new.csv", "y\nDRIFTED_NEW\n")
    _write(repo, "data/out_new.csv", out_new)
    _write(repo, "outputs/final.csv", fin_txt)

    _write_json_yaml(repo, "dvc.yaml", {"stages": {"prep": {"cmd": "1"}, "consume": {"cmd": "2"}}})
    # Live dvc.lock renamed `prep`'s output from `data/out_old.csv` to `data/out_new.csv`
    # and switched its dep to `data/in_new.csv` (which is now drifted on disk!).
    _write_json_yaml(
        repo,
        "dvc.lock",
        {
            "schema": "2.0",
            "stages": {
                "prep": _make_dvc_lock_stage(
                    deps=[("data/in_new.csv", in_new)],
                    outs=[("data/out_new.csv", out_new)],
                ),
                "consume": _make_dvc_lock_stage(
                    deps=[("data/out_old.csv", out_old)],
                    outs=[("outputs/final.csv", fin_txt)],
                ),
            },
        },
    )
    # Exported `prep` still matches intact `data/in_old.csv` -> `data/out_old.csv` on disk!
    _write_declared_record(
        repo,
        [
            _declared_step(
                step_id="dvc:dvc.yaml:prep",
                step="prep",
                inputs=[_declared_file("data/in_old.csv", in_old, "matches-run")],
                outputs=[_declared_file("data/out_old.csv", out_old, "matches-run")],
            ),
            _declared_step(
                step_id="dvc:dvc.yaml:consume",
                step="consume",
                inputs=[_declared_file("data/out_old.csv", out_old, "matches-run")],
                outputs=[_declared_file("outputs/final.csv", fin_txt, "matches-run")],
            ),
        ],
    )
    ledger = cl.ClaimLedger(claims=[cl.Claim(id="C1", title="Renamed stage", tables=["outputs/final.csv"])])
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    assert res["claims"]["C1"]["contradictions"] == []
    assert res["claims"]["C1"]["blocking_reasons"] == []


def test_r2_p2_2_flagged_asset_becoming_symlink_preserves_downstream_propagation(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[R2-P2-2] Replacing a recorded workflow input with a symlink must NOT silence flag propagation
    to a cleared downstream claim, while still never calling os.listdir outside the repo."""
    _build_three_stage_dvc_repo(repo)
    ledger = cl.ClaimLedger(
        analysis="demo",
        data_assets={"raw_counts": cl.DataAsset(id="raw_counts", path="data/raw/counts.csv")},
        claims=[cl.Claim(id="C2", title="Summary", tables=["outputs/summary.csv"])],
    )
    ev0 = cl.evaluate_ledger(ledger, repo)
    ledger.get_claim("C2").cleared_hash = ev0.claims["C2"].current_hash
    assert cl.evaluate_ledger(ledger, repo).claims["C2"].effective_state == "standing"

    # Replace `data/raw` with a symlink to an external directory AND flag `raw_counts`!
    outside = repo.parent / "outside_raw"
    outside.mkdir()
    (outside / "counts.csv").write_text("gene,count\nA,1\n", encoding="utf-8")
    (repo / "data" / "raw" / "counts.csv").unlink()
    (repo / "data" / "raw").rmdir()
    os.symlink(outside, repo / "data" / "raw", target_is_directory=True)
    ledger.flag_data_asset("raw_counts", caveat="replaced with symlink", flagged_by="Dr. Jane Doe")

    listed_outside: list[str] = []
    real_listdir = os.listdir

    def _spy_listdir(path: object = ".") -> list[str]:
        if isinstance(path, (str, os.PathLike)):
            try:
                if Path(path).resolve() == outside.resolve():
                    listed_outside.append(str(path))
            except OSError:
                pass
        return real_listdir(path)

    monkeypatch.setattr(os, "listdir", _spy_listdir)

    ev_flag = cl.evaluate_ledger(ledger, repo)
    assert ev_flag.claims["C2"].effective_state == "open"
    assert "raw_counts" in ev_flag.claims["C2"].flagged_assets
    assert any(w["kind"] == "flagged_asset_linked_path" for w in ev_flag.lineage_warnings)

    br = cl.blast_radius(ledger, repo, ["raw_counts"])
    assert "C2" in br["affected_claims"]
    assert any(g["kind"] == "linked_target_path" for g in br["gaps"])
    assert listed_outside == []


# ---------------------------------------------------------------------------
# Codex round-3 regression tests (R3-P1-1, R3-P1-2, R3-P2-1, R3-P2-2, R3-P2-3)
# ---------------------------------------------------------------------------


def test_r3_p1_1_partly_unverifiable_dvc_rerun_with_dir_dep_still_catches_upstream_drift(
    repo: Path,
) -> None:
    """[R3-P1-1] An unrelated `.dir` dep on a rerun stage makes it `unverifiable`, yet verified
    file deps MUST still be traversed so upstream raw input drift triggers contradiction."""
    raw_v1 = "r\n1\n"
    clean_v1 = "c\n1\n"
    model_v1 = "m\n1\n"
    model_v2 = "m\n2\n"
    fin_v2 = "f\n2\n"
    _write(repo, "data/raw.csv", raw_v1)
    _write(repo, "data/clean.csv", clean_v1)
    _write(repo, "data/aux_dir/item.txt", "aux\n")
    _write(repo, "outputs/model.csv", model_v2)
    _write(repo, "outputs/fin.csv", fin_v2)
    _write_json_yaml(
        repo,
        "dvc.yaml",
        {"stages": {"prep": {"cmd": "1"}, "model": {"cmd": "2"}, "fin": {"cmd": "3"}}},
    )
    # `model` reran cleanly to `model_v2` and also has a `.dir` dependency (`data/aux_dir`).
    model_lock = _make_dvc_lock_stage(
        deps=[("data/clean.csv", clean_v1)],
        outs=[("outputs/model.csv", model_v2)],
    )
    model_lock["deps"].append({"path": "data/aux_dir", "md5": "deadbeef.dir"})
    _write_json_yaml(
        repo,
        "dvc.lock",
        {
            "schema": "2.0",
            "stages": {
                "prep": _make_dvc_lock_stage(
                    deps=[("data/raw.csv", raw_v1)], outs=[("data/clean.csv", clean_v1)]
                ),
                "model": model_lock,
                "fin": _make_dvc_lock_stage(
                    deps=[("outputs/model.csv", model_v2)], outs=[("outputs/fin.csv", fin_v2)]
                ),
            },
        },
    )
    _write_declared_record(
        repo,
        [
            _declared_step(
                step_id="dvc:dvc.yaml:prep",
                step="prep",
                inputs=[_declared_file("data/raw.csv", raw_v1, "matches-run")],
                outputs=[_declared_file("data/clean.csv", clean_v1, "matches-run")],
            ),
            _declared_step(
                step_id="dvc:dvc.yaml:model",
                step="model",
                inputs=[
                    _declared_file("data/clean.csv", clean_v1, "matches-run"),
                    {"path": "data/aux_dir", "hash_status": "directory", "sha256": None},
                ],
                outputs=[_declared_file("outputs/model.csv", model_v1, "matches-run")],
            ),
            _declared_step(
                step_id="dvc:dvc.yaml:fin",
                step="fin",
                inputs=[_declared_file("outputs/model.csv", model_v2, "matches-run")],
                outputs=[_declared_file("outputs/fin.csv", fin_v2, "matches-run")],
            ),
        ],
    )
    # Drift Stage 1's raw input!
    _write(repo, "data/raw.csv", "r\nDRIFTED\n")
    ledger = cl.ClaimLedger(claims=[cl.Claim(id="C1", title="Dir dep rerun", tables=["outputs/fin.csv"])])
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    assert res["claims"]["C1"]["status"] == "contradiction"
    assert res["claims"]["C1"]["contradictions"][0]["code"] == "declared_upstream_input_drifted"


def test_r3_p1_2_diamonds_feeding_depth_truncated_chain_stay_memoized_bounded(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[R3-P1-2] Six diamonds feeding a shared chain exceeding MAX_WALK_DEPTH stays O(V) via rem_depth memo."""
    # Build a shared 60-step linear tail s0 -> s1 -> ... -> s60, then 6 diamonds on top (total depth > 64).
    steps: list[dict[str, object]] = []
    _write(repo, "data/t0.csv", "0\n")
    prev_p, prev_t = "data/t0.csv", "0\n"
    for i in range(1, 61):
        out_p, out_t = f"data/t{i}.csv", f"{i}\n"
        _write(repo, out_p, out_t)
        steps.append(
            _declared_step(
                step_id=f"dvc:dvc.yaml:t{i}",
                step=f"t{i}",
                inputs=[_declared_file(prev_p, prev_t, "matches-run")],
                outputs=[_declared_file(out_p, out_t, "matches-run")],
            )
        )
        prev_p, prev_t = out_p, out_t

    for k in range(1, 7):  # 6 diamonds -> 64 paths if unmemoized!
        ap, bp, jp = f"data/da{k}.csv", f"data/db{k}.csv", f"data/dj{k}.csv"
        at, bt, jt = f"da{k}\n", f"db{k}\n", f"dj{k}\n"
        _write(repo, ap, at)
        _write(repo, bp, bt)
        _write(repo, jp, jt)
        steps.extend([
            _declared_step(
                step_id=f"dvc:dvc.yaml:da{k}",
                step=f"da{k}",
                inputs=[_declared_file(prev_p, prev_t, "matches-run")],
                outputs=[_declared_file(ap, at, "matches-run")],
            ),
            _declared_step(
                step_id=f"dvc:dvc.yaml:db{k}",
                step=f"db{k}",
                inputs=[_declared_file(prev_p, prev_t, "matches-run")],
                outputs=[_declared_file(bp, bt, "matches-run")],
            ),
            _declared_step(
                step_id=f"dvc:dvc.yaml:dj{k}",
                step=f"dj{k}",
                inputs=[
                    _declared_file(ap, at, "matches-run"),
                    _declared_file(bp, bt, "matches-run"),
                ],
                outputs=[_declared_file(jp, jt, "matches-run")],
            ),
        ])
        prev_p, prev_t = jp, jt

    _write_declared_record(repo, steps)
    calls = 0
    orig_check_inputs = cpv._check_declared_step_inputs

    def _count_inputs(*args: object, **kwargs: object) -> object:
        nonlocal calls
        calls += 1
        return orig_check_inputs(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(cpv, "_check_declared_step_inputs", _count_inputs)

    ledger = cl.ClaimLedger(claims=[cl.Claim(id="C_TRUNC", title="Deep diamonds", tables=[prev_p])])
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    assert res["claims"]["C_TRUNC"]["status"] == "unverified"
    assert any(u["code"] == "declared_chain_depth_exceeded" for u in res["claims"]["C_TRUNC"]["unverified"])
    assert calls <= 120, f"expected bounded O(V) calls, got {calls}"


def test_r3_p2_1_concurrent_replacement_between_md5_and_sha256_does_not_forge_handoff_contradiction(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[R3-P2-1] If a dep's file identity changes between MD5 lock check and SHA-256 read,
    the verifier must NOT treat the replacement's SHA-256 as `matches-run` proof."""
    raw_v1 = "r\n1\n"
    mid_v1 = "m\n1\n"
    mid_v2 = "m\n2\n"
    fin_v2 = "f\n2\n"
    _write(repo, "data/raw.csv", raw_v1)
    _write(repo, "data/mid.csv", mid_v1)
    _write(repo, "outputs/model.csv", "mod\n2\n")
    _write(repo, "outputs/fin.csv", fin_v2)

    _write_json_yaml(
        repo,
        "dvc.yaml",
        {"stages": {"prep": {"cmd": "1"}, "model": {"cmd": "2"}, "fin": {"cmd": "3"}}},
    )
    _write_json_yaml(
        repo,
        "dvc.lock",
        {
            "schema": "2.0",
            "stages": {
                "prep": _make_dvc_lock_stage(
                    deps=[("data/raw.csv", raw_v1)], outs=[("data/mid.csv", mid_v1)]
                ),
                "model": _make_dvc_lock_stage(
                    deps=[("data/mid.csv", mid_v1)], outs=[("outputs/model.csv", "mod\n2\n")]
                ),
                "fin": _make_dvc_lock_stage(
                    deps=[("outputs/model.csv", "mod\n2\n")], outs=[("outputs/fin.csv", fin_v2)]
                ),
            },
        },
    )
    _write_declared_record(
        repo,
        [
            _declared_step(
                step_id="dvc:dvc.yaml:prep",
                step="prep",
                inputs=[_declared_file("data/raw.csv", raw_v1, "matches-run")],
                outputs=[_declared_file("data/mid.csv", mid_v1, "matches-run")],
            ),
            _declared_step(
                step_id="dvc:dvc.yaml:model",
                step="model",
                inputs=[_declared_file("data/mid.csv", mid_v1, "matches-run")],
                outputs=[_declared_file("outputs/model.csv", "mod\n1\n", "matches-run")],
            ),
            _declared_step(
                step_id="dvc:dvc.yaml:fin",
                step="fin",
                inputs=[_declared_file("outputs/model.csv", "mod\n2\n", "matches-run")],
                outputs=[_declared_file("outputs/fin.csv", fin_v2, "matches-run")],
            ),
        ],
    )
    # Simulate a concurrent replacement of `data/mid.csv` right after MD5 matches lock!
    orig_sha = cpv._FileHashCache.sha256_with_identity_contained

    def _raced_sha(
        self: cpv._FileHashCache, rel_path: str, root_path: Path
    ) -> tuple[str | None, dict[str, int] | None, str | None, str | None]:
        if rel_path == "data/mid.csv":
            return _sha256(mid_v2), {"dev": 1, "ino": 999999, "size": len(mid_v2), "mtime_ns": 9, "ctime_ns": 9}, None, None
        return orig_sha(self, rel_path, root_path)

    monkeypatch.setattr(cpv._FileHashCache, "sha256_with_identity_contained", _raced_sha)

    ledger = cl.ClaimLedger(claims=[cl.Claim(id="C1", title="Race test", tables=["outputs/fin.csv"])])
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    assert not any(
        c["code"] == "declared_chain_handoff_mismatch"
        for c in res["claims"]["C1"]["contradictions"]
    )
    assert res["claims"]["C1"]["status"] == "unverified"


def test_r3_p2_2_and_p2_3_linked_case_alias_and_linked_claim_artifacts_in_blast_radius(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[R3-P2-2, R3-P2-3]
    1. Case-alias paths (e.g. `DATA/RAW/counts.csv` vs `data/raw/counts.csv`) still match when
       `data/raw` becomes a symlink (canonicalizing up to the symlink entry without listing target).
    2. Claims whose own tables are symlinks still appear in direct and declared-DAG blast-radius."""
    _build_three_stage_dvc_repo(repo)
    outside_raw = repo.parent / "outside_r3_raw"
    outside_raw.mkdir()
    (outside_raw / "counts.csv").write_text("gene,count\nA,1\n", encoding="utf-8")
    (repo / "data" / "raw" / "counts.csv").unlink()
    (repo / "data" / "raw").rmdir()
    os.symlink(outside_raw, repo / "data" / "raw", target_is_directory=True)

    # Also turn `outputs/summary.csv` into a symlink!
    outside_out = repo.parent / "outside_r3_out.csv"
    outside_out.write_text("metric,value\nbeta,1.5\n", encoding="utf-8")
    (repo / "outputs" / "summary.csv").unlink()
    os.symlink(outside_out, repo / "outputs" / "summary.csv")

    listed_outside: list[str] = []
    real_listdir = os.listdir

    def _spy_listdir(path: object = ".") -> list[str]:
        if isinstance(path, (str, os.PathLike)):
            try:
                if Path(path).resolve() == outside_raw.resolve():
                    listed_outside.append(str(path))
            except OSError:
                pass
        return real_listdir(path)

    monkeypatch.setattr(os, "listdir", _spy_listdir)

    # Check if filesystem is case-insensitive (`DATA/RAW` lexists alongside `data/raw`):
    case_insensitive = os.path.lexists(str(repo / "DATA" / "RAW"))
    asset_path = "DATA/RAW/counts.csv" if case_insensitive else "data/raw/counts.csv"

    ledger = cl.ClaimLedger(
        analysis="r3",
        data_assets={"raw_counts": cl.DataAsset(id="raw_counts", path=asset_path)},
        claims=[
            cl.Claim(id="C2", title="Linked table", tables=["outputs/summary.csv"]),
            cl.Claim(id="C3", title="Child of linked", depends_on_claims=["C2"]),
        ],
    )
    # 1. Direct blast-radius query on linked table `outputs/summary.csv` includes C2 and C3!
    br_direct = cl.blast_radius(ledger, repo, ["outputs/summary.csv"])
    assert "C2" in br_direct["direct_claims"]
    assert br_direct["affected_claims"] == ["C2", "C3"]

    # 2. Upstream blast-radius from `raw_counts` (with case alias on case-insensitive FS) reaches C2 & C3!
    br_up = cl.blast_radius(ledger, repo, ["raw_counts"])
    assert "C2" in br_up["declared_dag_claims"]
    assert br_up["affected_claims"] == ["C2", "C3"]

    # 3. Flagging `raw_counts` propagates to C2 even with case alias + symlinked `data/raw`!
    ledger.flag_data_asset("raw_counts", caveat="case-alias symlink", flagged_by="Dr. Jane Doe")
    ev = cl.evaluate_ledger(ledger, repo)
    assert "raw_counts" in ev.claims["C2"].flagged_assets
    assert ev.claims["C2"].effective_state == "open"
    assert listed_outside == []


def test_r4_p1_1_retired_producer_during_dvc_rerun_does_not_emit_false_contradiction(
    repo: Path,
) -> None:
    """[R4-P1-1] If an upstream DVC producer is retired from `dvc.lock` and its former output
    is now supplied externally for a rerun downstream stage, the retired export must NOT emit
    a blocking `declared_chain_handoff_mismatch` or retired-input contradiction."""
    raw_old = "r\n1\n"
    mid_v1 = "m\n1\n"
    mid_ext = "m\nexternal_v2\n"
    model_v1 = "mod\n1\n"
    model_v2 = "mod\n2\n"
    fin_v2 = "f\n2\n"
    _write(repo, "data/raw_old.csv", "r\nDRIFTED_OLD\n")
    _write(repo, "data/mid.csv", mid_ext)
    _write(repo, "data/aux_dir/x.txt", "aux\n")
    _write(repo, "outputs/model.csv", model_v2)
    _write(repo, "outputs/fin.csv", fin_v2)

    _write_json_yaml(repo, "dvc.yaml", {"stages": {"model": {"cmd": "2"}, "fin": {"cmd": "3"}}})
    # `prep` was RETIRED (no longer in `dvc.lock`); `model` reran cleanly reading external `data/mid.csv`
    # plus a `.dir` dep (making `model` `unverifiable`), while old `prep` export still lingers.
    model_lock = _make_dvc_lock_stage(
        deps=[("data/mid.csv", mid_ext)],
        outs=[("outputs/model.csv", model_v2)],
    )
    model_lock["deps"].append({"path": "data/aux_dir", "md5": "deadbeef.dir"})
    _write_json_yaml(
        repo,
        "dvc.lock",
        {
            "schema": "2.0",
            "stages": {
                "model": model_lock,
                "fin": _make_dvc_lock_stage(
                    deps=[("outputs/model.csv", model_v2)],
                    outs=[("outputs/fin.csv", fin_v2)],
                ),
            },
        },
    )
    _write_declared_record(
        repo,
        [
            _declared_step(
                step_id="dvc:dvc.yaml:prep",
                step="prep",
                inputs=[_declared_file("data/raw_old.csv", raw_old, "matches-run")],
                outputs=[_declared_file("data/mid.csv", mid_v1, "matches-run")],
            ),
            _declared_step(
                step_id="dvc:dvc.yaml:model",
                step="model",
                inputs=[
                    _declared_file("data/mid.csv", mid_v1, "matches-run"),
                    {"path": "data/aux_dir", "hash_status": "directory", "sha256": None},
                ],
                outputs=[_declared_file("outputs/model.csv", model_v1, "matches-run")],
            ),
            _declared_step(
                step_id="dvc:dvc.yaml:fin",
                step="fin",
                inputs=[_declared_file("outputs/model.csv", model_v2, "matches-run")],
                outputs=[_declared_file("outputs/fin.csv", fin_v2, "matches-run")],
            ),
        ],
    )
    ledger = cl.ClaimLedger(claims=[cl.Claim(id="C1", title="Retired producer", tables=["outputs/fin.csv"])])
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    assert res["claims"]["C1"]["status"] == "unverified"
    assert res["claims"]["C1"]["contradictions"] == []
    assert res["claims"]["C1"]["blocking_reasons"] == []


def test_audit_groups_multi_file_undeclared_inputs_per_directory(tmp_path: Path):
    """Multi-file raw dataset directories (>=3 files) collapse to one bounded warning per step/dir."""
    repo = tmp_path / "repo_group"
    (repo / ".living").mkdir(parents=True)
    _write_workflow_json(repo, "dvc")

    # 5 undeclared raw cohort files + 1 registered asset inside data/raw/bcg/
    bcg_inputs = []
    for i in range(1, 6):
        rel = f"data/raw/bcg/sample_{i}.gz"
        _, _, _ = _write(repo, rel, f"raw-{i}\n")
        bcg_inputs.append(_declared_file(rel, f"raw-{i}\n", "matches-run"))
    _write(repo, "data/raw/bcg/samples.tsv", "id\n1\n")
    bcg_inputs.append(_declared_file("data/raw/bcg/samples.tsv", "id\n1\n", "matches-run"))

    # 2 files in data/meta/ (< threshold -> remain individual)
    meta_inputs = []
    for name in ("a.tsv", "b.tsv"):
        rel = f"data/meta/{name}"
        _write(repo, rel, "meta\n")
        meta_inputs.append(_declared_file(rel, "meta\n", "matches-run"))

    # 3 files at repo root (parent_dir == "" -> never grouped)
    root_inputs = []
    for i in range(1, 4):
        rel = f"root_{i}.csv"
        _write(repo, rel, "r\n")
        root_inputs.append(_declared_file(rel, "r\n", "matches-run"))

    # 3 parameter files under conf/ (is_param=True -> never grouped)
    param_inputs = []
    for i in range(1, 4):
        rel = f"conf/p{i}.yaml"
        _write(repo, rel, f"k: {i}\n")
        param_inputs.append({
            "path": rel,
            "sha256": None,
            "size_bytes": None,
            "hash_status": "params-match",
        })

    # Second step reading 3 different files from the same data/raw/shared/ folder as step A
    shared_a = []
    shared_b = []
    for i in range(1, 4):
        ra = f"data/raw/shared/a_{i}.gz"
        rb = f"data/raw/shared/b_{i}.gz"
        _write(repo, ra, "a\n")
        _write(repo, rb, "b\n")
        shared_a.append(_declared_file(ra, "a\n", "matches-run"))
        shared_b.append(_declared_file(rb, "b\n", "matches-run"))

    _write(repo, "scripts/run_a.py", "print('a')\n")
    _write(repo, "scripts/run_b.py", "print('b')\n")
    _write(repo, "dvc.yaml", "stages: {}\n")
    _write(repo, "outputs/out_a.csv", "v\n1\n")
    _write(repo, "outputs/out_b.csv", "v\n2\n")

    _write_declared_record(
        repo,
        [
            _declared_step(
                step_id="dvc:dvc.yaml:step_a",
                step="step_a",
                inputs=[
                    _declared_file("scripts/run_a.py", "print('a')\n", "matches-run"),
                    *bcg_inputs,
                    *meta_inputs,
                    *root_inputs,
                    *param_inputs,
                    *shared_a,
                ],
                outputs=[_declared_file("outputs/out_a.csv", "v\n1\n", "matches-run")],
            ),
            _declared_step(
                step_id="dvc:dvc.yaml:step_b",
                step="step_b",
                inputs=[
                    _declared_file("scripts/run_b.py", "print('b')\n", "matches-run"),
                    *shared_b,
                ],
                outputs=[_declared_file("outputs/out_b.csv", "v\n2\n", "matches-run")],
            ),
        ],
    )

    ledger = cl.ClaimLedger(
        data_assets={"bcg_samples": cl.DataAsset(id="bcg_samples", path="data/raw/bcg/samples.tsv")},
        claims=[
            cl.Claim(
                id="C1",
                title="Cohort claim",
                scripts=["scripts/run_a.py", "scripts/run_b.py", "dvc.yaml"],
                tables=["outputs/out_a.csv", "outputs/out_b.csv"],
            )
        ],
    )
    ev = cl.evaluate_ledger(ledger, repo)
    warns = [w for w in ev.dependency_warnings if w["claim_id"] == "C1"]

    # Registered asset inside data/raw/bcg/ stays its own asset warning.
    asset_warns = [w for w in warns if w["kind"] == "declared_undeclared_data_asset"]
    assert [w["target"] for w in asset_warns] == ["bcg_samples"]

    # Parameter files stay individually reported.
    param_warns = [w for w in warns if w["kind"] == "declared_undeclared_param"]
    assert {w["target"] for w in param_warns} == {"conf/p1.yaml", "conf/p2.yaml", "conf/p3.yaml"}

    # Check declared_undeclared_input grouping vs individual entries.
    in_warns = [w for w in warns if w["kind"] == "declared_undeclared_input"]
    grouped = [w for w in in_warns if w.get("grouped")]
    individual = [w for w in in_warns if not w.get("grouped")]

    # Individual: 2 in data/meta/ + 3 at repo root = 5
    assert {w["target"] for w in individual} == {
        "data/meta/a.tsv",
        "data/meta/b.tsv",
        "root_1.csv",
        "root_2.csv",
        "root_3.csv",
    }

    # Grouped: 1 for data/raw/bcg/ (count=5), plus 2 separate ones for step_a and step_b on data/raw/shared/
    assert len(grouped) == 3
    bcg_g = next(w for w in grouped if w["directory"] == "data/raw/bcg")
    assert bcg_g["target"] == "data/raw/bcg/"
    assert bcg_g["count"] == 5
    assert bcg_g["sample_paths"] == [
        "data/raw/bcg/sample_1.gz",
        "data/raw/bcg/sample_2.gz",
        "data/raw/bcg/sample_3.gz",
    ]
    assert "5 input files under data/raw/bcg/" in bcg_g["message"]
    assert "..." in bcg_g["message"]

    shared_groups = [w for w in grouped if w["directory"] == "data/raw/shared"]
    assert {w["source"] for w in shared_groups} == {"declared:dvc:dvc.yaml:step_a", "declared:dvc:dvc.yaml:step_b"}
    assert all(w["count"] == 3 and "..." not in w["message"] for w in shared_groups)


def test_audit_shared_overlapping_inputs_count_for_every_consuming_step(tmp_path: Path):
    """When step A reads {a,b,c} and step B reads {b,c,d} in one dir, BOTH get a 3-file summary."""
    repo = tmp_path / "repo_overlap"
    (repo / ".living").mkdir(parents=True)
    _write_workflow_json(repo, "dvc")

    recs = {}
    for name in ("a.gz", "b.gz", "c.gz", "d.gz"):
        rel = f"data/raw/overlap/{name}"
        _write(repo, rel, name + "\n")
        recs[name] = _declared_file(rel, name + "\n", "matches-run")

    _write(repo, "scripts/a.py", "print('a')\n")
    _write(repo, "scripts/b.py", "print('b')\n")
    _write(repo, "dvc.yaml", "stages: {}\n")
    _write(repo, "outputs/a.csv", "1\n")
    _write(repo, "outputs/b.csv", "2\n")

    _write_declared_record(
        repo,
        [
            _declared_step(
                step_id="dvc:dvc.yaml:step_a",
                step="step_a",
                inputs=[
                    _declared_file("scripts/a.py", "print('a')\n", "matches-run"),
                    recs["a.gz"],
                    recs["b.gz"],
                    recs["c.gz"],
                ],
                outputs=[_declared_file("outputs/a.csv", "1\n", "matches-run")],
            ),
            _declared_step(
                step_id="dvc:dvc.yaml:step_b",
                step="step_b",
                inputs=[
                    _declared_file("scripts/b.py", "print('b')\n", "matches-run"),
                    recs["b.gz"],
                    recs["c.gz"],
                    recs["d.gz"],
                ],
                outputs=[_declared_file("outputs/b.csv", "2\n", "matches-run")],
            ),
        ],
    )

    ledger = cl.ClaimLedger(
        claims=[
            cl.Claim(
                id="C1",
                title="Overlapping cohort consumers",
                scripts=["scripts/a.py", "scripts/b.py", "dvc.yaml"],
                tables=["outputs/a.csv", "outputs/b.csv"],
            )
        ]
    )
    ev = cl.evaluate_ledger(ledger, repo)
    in_warns = [w for w in ev.dependency_warnings if w["kind"] == "declared_undeclared_input"]
    assert len(in_warns) == 2
    by_src = {w["source"]: w for w in in_warns}
    assert set(by_src) == {"declared:dvc:dvc.yaml:step_a", "declared:dvc:dvc.yaml:step_b"}
    assert by_src["declared:dvc:dvc.yaml:step_a"]["count"] == 3
    assert by_src["declared:dvc:dvc.yaml:step_b"]["count"] == 3
    assert by_src["declared:dvc:dvc.yaml:step_b"]["sample_paths"] == [
        "data/raw/overlap/b.gz",
        "data/raw/overlap/c.gz",
        "data/raw/overlap/d.gz",
    ]
