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
