"""Tests for skills/core/scripts/check_md_report.py."""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import stat
import sys
import time
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import check_md_report as cmr  # noqa: E402


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _mk_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / ".living").mkdir(parents=True)
    return repo


def _write(repo: Path, rel: str, text: str) -> Path:
    p = repo / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


# ---------------------------------------------------------------------------
# 1. Scanner & CommonMark edge cases
# ---------------------------------------------------------------------------


def test_scan_basic_val_spec_param_spans_and_markdown_contexts() -> None:
    md = (
        "# Heading with <!-- val:n_cells -->1,248<!-- /val --> cells\n\n"
        "We saw **<!-- val:pass_rate unit=percent precision=1 -->91.3%<!-- /val -->** passing.\n\n"
        "| Metric | Value |\n"
        "| --- | --- |\n"
        "| Covariates | <!-- spec:primary_covariates -->sample_id + log(UMI) + log(n_genes)<!-- /spec --> |\n"
        "| Clone key | <!-- spec:clone_key wrap=code -->`{arm}_rep{rep}:{raw_id}`<!-- /spec --> |\n"
        "| Min genes | <!-- param:qc.min_genes sep=, -->1,000<!-- /param --> |\n"
    )
    spans, findings = cmr.scan_markdown_spans(md)
    assert findings == []
    assert [(s.kind, s.target, s.snapshot, s.line) for s in spans] == [
        ("val", "n_cells", "1,248", 1),
        ("val", "pass_rate", "91.3%", 3),
        ("spec", "primary_covariates", "sample_id + log(UMI) + log(n_genes)", 7),
        ("spec", "clone_key", "`{arm}_rep{rep}:{raw_id}`", 8),
        ("param", "qc.min_genes", "1,000", 9),
    ]
    assert spans[1].attrs == {"unit": "percent", "precision": "1"}
    assert spans[3].attrs == {"wrap": "code"}
    assert spans[4].attrs == {"sep": ","}


def test_scan_skips_fences_inline_code_and_ordinary_html_comments() -> None:
    md = (
        "Doc example in inline code: `<!-- val:fake -->0<!-- /val -->` and "
        "double ticks `` `<!-- spec:fake2 -->x<!-- /spec -->` ``.\n\n"
        "Escaped backtick \\` followed by live <!-- val:real -->42<!-- /val -->.\n\n"
        "Unmatched ` backtick in this paragraph does NOT swallow next paragraph.\n\n"
        "Live after unmatched backtick: <!-- val:after_unmatched -->7<!-- /val -->.\n\n"
        "```markdown\n"
        "<!-- val:in_backtick_fence -->999<!-- /val -->\n"
        "```\n\n"
        "~~~markdown\n"
        "<!-- param:in_tilde_fence -->888<!-- /param -->\n"
        "~~~\n\n"
        "<!-- ordinary single-line comment -->\n"
        "<!-- ordinary multi-line comment\n\n"
        "   notes mentioning val:inside_ordinary_comment (no nested delimiter)\n"
        "-->\n\n"
        "<!--> <!--->\n\n"
        "Final live: <!-- param:qc.alpha -->0.05<!-- /param -->.\n"
    )
    spans, findings = cmr.scan_markdown_spans(md)
    assert findings == [], findings
    assert [(s.kind, s.target, s.snapshot) for s in spans] == [
        ("val", "real", "42"),
        ("val", "after_unmatched", "7"),
        ("param", "qc.alpha", "0.05"),
    ]


def test_scan_rejects_unclosed_fence_and_fence_crossing_markers() -> None:
    # Unclosed fence fails closed.
    spans, findings = cmr.scan_markdown_spans(
        "Intro\n```python\nx = 1\n<!-- val:hidden -->2<!-- /val -->\n"
    )
    assert spans == []
    assert [f["code"] for f in findings] == ["md-unclosed-fence"]
    assert findings[0]["line"] == 2

    # Marker crossing a fenced code block (even with a plain text block after the fence).
    md_cross = (
        "<!-- val:x -->\n"
        "```python\n"
        "print('code')\n"
        "```\n\n"
        "plain intervening paragraph\n\n"
        "<!-- /val -->\n"
    )
    spans2, findings2 = cmr.scan_markdown_spans(md_cross)
    assert spans2 == []
    codes2 = [f["code"] for f in findings2]
    assert "md-unclosed-tag" in codes2
    assert "md-malformed-tag" in codes2


@pytest.mark.parametrize(
    ("md", "expected_code"),
    [
        ("<!-- val:a -->10<!-- val:b -->20<!-- /val --><!-- /val -->", "md-nested-tag"),
        ("<!-- val:a -->10", "md-unclosed-tag"),
        ("10<!-- /val -->", "md-malformed-tag"),
        ("<!-- val:a -->10<!-- /spec -->", "md-malformed-tag"),
        ("<!-- VAL:a -->10<!-- /val -->", "md-malformed-tag"),
        ("<!-- val:a -->10<!-- /VAL -->", "md-malformed-tag"),
        ("<!-- val:a -- bad -->10<!-- /val -->", "md-malformed-tag"),
        ("<!-- val: -->10<!-- /val -->", "md-malformed-tag"),
        ("<!-- val:a fmt=.2f unit=percent -->10<!-- /val -->", "md-malformed-tag"),
        ("<!-- val:a precision=2 -->10<!-- /val -->", "md-malformed-tag"),
        ("<!-- spec:s fmt=.2f -->abc<!-- /spec -->", "md-malformed-tag"),
        ("<!-- val:a fmt=.2g -->10<!-- /val -->", "md-malformed-tag"),
        ("<!-- val:a sig=0 -->10<!-- /val -->", "md-malformed-tag"),
        ("<!-- val:a sep=_ -->10<!-- /val -->", "md-malformed-tag"),
        ("<!-- val:a wrap=bold -->10<!-- /val -->", "md-malformed-tag"),
        ("<!-- val:a fmt=.2f fmt=.3f -->10<!-- /val -->", "md-malformed-tag"),
        ("<!-- param:a join=\"unterminated -->10<!-- /param -->", "md-malformed-tag"),
        ("<!-- val:a\n\nstill open -->10<!-- /val -->", "md-malformed-tag"),
        ("<!-- val:unterminated_comment", "md-malformed-tag"),
    ],
)
def test_scan_malformed_markers_fail_closed(md: str, expected_code: str) -> None:
    _spans, findings = cmr.scan_markdown_spans(md)
    assert any(f["code"] == expected_code for f in findings), (md, findings)


def test_scan_linear_time_under_adversarial_backticks_and_comments() -> None:
    import gc

    def _measure(n: int) -> tuple[float, list[cmr.MdSpan], list[dict[str, object]]]:
        adversarial = ("` " * n) + ("\n\nx " + "<!-- " * (n // 2)) + "\n\n<!-- val:ok -->1<!-- /val -->\n"
        gc.collect()
        t0 = time.process_time()
        spans, findings = cmr.scan_markdown_spans(adversarial)
        return time.process_time() - t0, spans, findings

    # 8x size growth (1,250 -> 10,000 backticks + n/2 comments): linear ~8x vs quadratic ~64x.
    pairs = [(_measure(1_250), _measure(10_000)) for _ in range(3)]
    t_small = min(s[0] for s, _ in pairs)
    t_large = min(lg[0] for _, lg in pairs)
    _, spans, findings = pairs[-1][1]
    assert t_large < 60.0, (t_small, t_large)
    assert t_large < max(t_small * 20.0, 0.25), (
        f"adversarial backtick/comment scan scaled superlinearly: small={t_small:.4f}s, large={t_large:.4f}s CPU"
    )
    assert findings == []
    assert len(spans) == 1
    assert spans[0].target == "ok"


# ---------------------------------------------------------------------------
# 2. Value formatting, spec matching, manifest inheritance, and key resolution
# ---------------------------------------------------------------------------


def test_val_formatting_modes_and_spec_verbatim(tmp_path: Path) -> None:
    repo = _mk_repo(tmp_path)
    doc = {
        "namespace": "qc",
        "values": [
            {"key": "n_cells", "value": 1248},
            {"key": "pass_rate", "value": 0.9134},
            {"key": "median_ic50", "value": 3.245},
            {"key": "big_num", "value": 12345.678},
            {"key": "p_value", "value": 0.00042},
            {"key": "flag", "value": True},
            {"key": "primary_covariates", "value": "sample_id + log(UMI) + log(n_genes)"},
            {"key": "clone_key", "value": "{arm}_rep{rep}:{raw_id}"},
            {"key": "backtick_expr", "value": "use `foo` here"},
        ],
    }
    manifest_doc = {
        "numbers": [
            {"id": "manifest_pct", "value": 0.9655, "unit": "percent", "precision": 1},
            {"id": "manifest_dec", "value": 0.1236, "unit": "decimal", "precision": 3},
        ]
    }
    index, errs = cmr.build_value_index([("outputs/numbers.json", doc), ("reports/.manifest.json", manifest_doc)])
    assert errs == []

    md = (
        "Raw int: <!-- val:n_cells -->1248<!-- /val --> and comma int: <!-- val:n_cells -->1,248<!-- /val -->\n"
        "Explicit sep: <!-- val:n_cells sep=, -->1,248<!-- /val -->\n"
        "Qualified key: <!-- val:qc.n_cells -->1248<!-- /val -->\n"
        "Percent: <!-- val:pass_rate unit=percent precision=1 -->91.3%<!-- /val -->\n"
        "Half-up fmt: <!-- val:median_ic50 fmt=.2f -->3.25<!-- /val -->\n"
        "Comma fmt: <!-- val:big_num fmt=,.2f -->12,345.68<!-- /val -->\n"
        "Sig figs: <!-- val:p_value sig=3 -->4.20e-4<!-- /val -->\n"
        "Bool: <!-- val:flag -->true<!-- /val -->\n"
        "Spec: <!-- spec:primary_covariates -->sample_id + log(UMI) + log(n_genes)<!-- /spec -->\n"
        "Spec wrap=code: <!-- spec:clone_key wrap=code -->`{arm}_rep{rep}:{raw_id}`<!-- /spec -->\n"
        "Backtick wrap=code: <!-- spec:backtick_expr wrap=code -->``use `foo` here``<!-- /spec -->\n"
        "Manifest inherited percent: <!-- val:manifest_pct -->96.6%<!-- /val -->\n"
        "Manifest inherited decimal: <!-- val:manifest_dec -->0.124<!-- /val -->\n"
    )
    findings, edits, summary = cmr.check_markdown_text(md, value_index=index, repo_root=repo)
    assert findings == [], findings
    assert edits == []
    assert summary["checked_spans"] == 14


def test_val_key_ambiguity_vs_agreement_and_comment_delimiter_rejection(tmp_path: Path) -> None:
    repo = _mk_repo(tmp_path)
    doc_a = {"namespace": "a", "values": [{"key": "n", "value": 10}, {"key": "same", "value": 5}]}
    doc_b = {
        "namespace": "b",
        "values": [
            {"key": "n", "value": 20},
            {"key": "same", "value": 5},
            {"key": "bad_comment", "value": "oops --> broken"},
        ],
    }
    index, errs = cmr.build_value_index([("a.json", doc_a), ("b.json", doc_b)])
    assert errs == []

    md = (
        "Ambiguous: <!-- val:n -->10<!-- /val -->\n"
        "Qualified: <!-- val:a.n -->10<!-- /val --> and <!-- val:b.n -->20<!-- /val -->\n"
        "Agreeing across files: <!-- val:same -->5<!-- /val -->\n"
        "Comment delimiter: <!-- spec:bad_comment -->oops<!-- /spec -->\n"
        "Missing: <!-- val:nope -->1<!-- /val -->\n"
    )
    findings, _edits, _summary = cmr.check_markdown_text(md, value_index=index, repo_root=repo)
    by_target = {f.get("target"): f["code"] for f in findings}
    assert by_target == {
        "n": "md-ambiguous-key",
        "bad_comment": "md-invalid-value",
        "nope": "md-unknown-key",
    }


# ---------------------------------------------------------------------------
# 3. YAML / JSON params binding (strict duplicate keys, lists, dates, missing YAML)
# ---------------------------------------------------------------------------


def test_param_yaml_and_json_lookup_lists_dates_and_strict_duplicates(tmp_path: Path) -> None:
    repo = _mk_repo(tmp_path)
    _write(
        repo,
        "params.yaml",
        (
            "primary:\n"
            "  covariates:\n"
            "    - sample_id\n"
            "    - log_umi\n"
            "    - log_n_genes\n"
            "  min_genes: 1000\n"
            "  alpha: 0.05\n"
            "  run_date: 2026-12-12\n"
            "literal.dotted.key: exact_hit\n"
        ),
    )
    _write(
        repo,
        "config/extra.json",
        json.dumps({"qc": {"thresholds": [100, 200, 500], "enabled": True}}),
    )
    _write(
        repo,
        "config/dup.yaml",
        "qc:\n  min_genes: 200\n  min_genes: 500\n",
    )
    _write(
        repo,
        "config/nonfinite.yaml",
        "bad_num: .nan\n",
    )

    md = (
        "Default join: <!-- param:primary.covariates -->sample_id, log_umi, log_n_genes<!-- /param -->\n"
        'Custom join: <!-- param:primary.covariates join=" + " -->sample_id + log_umi + log_n_genes<!-- /param -->\n'
        "List index: <!-- param:primary.covariates.1 wrap=code -->`log_umi`<!-- /param -->\n"
        "Comma int: <!-- param:primary.min_genes sep=, -->1,000<!-- /param -->\n"
        "Float fmt: <!-- param:primary.alpha fmt=.3f -->0.050<!-- /param -->\n"
        "Date ISO: <!-- param:primary.run_date -->2026-12-12<!-- /param -->\n"
        "Literal dotted: <!-- param:literal.dotted.key -->exact_hit<!-- /param -->\n"
        "JSON explicit: <!-- param:config/extra.json:qc.thresholds.2 -->500<!-- /param -->\n"
        "JSON bool: <!-- param:config/extra.json:qc.enabled -->true<!-- /param -->\n"
    )
    findings, edits, summary = cmr.check_markdown_text(
        md, value_index={}, repo_root=repo, default_params_paths=["params.yaml"]
    )
    assert findings == [], findings
    assert edits == []
    assert summary["checked_spans"] == 9
    assert "params.yaml" in summary["referenced_param_files"]
    assert "config/extra.json" in summary["referenced_param_files"]

    # Duplicate YAML keys fail closed with md-params-invalid.
    f_dup, _, _ = cmr.check_markdown_text(
        "<!-- param:config/dup.yaml:qc.min_genes -->500<!-- /param -->",
        value_index={},
        repo_root=repo,
    )
    assert len(f_dup) == 1
    assert f_dup[0]["code"] == "md-params-invalid"
    assert "duplicate" in f_dup[0]["message"].lower()

    # Non-finite YAML float fails closed with md-invalid-value.
    f_nan, _, _ = cmr.check_markdown_text(
        "<!-- param:config/nonfinite.yaml:bad_num -->nan<!-- /param -->",
        value_index={},
        repo_root=repo,
    )
    assert len(f_nan) == 1
    assert f_nan[0]["code"] == "md-invalid-value"


def test_param_yaml_unavailable_warning_and_corrupt_sibling_params_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _mk_repo(tmp_path)
    _write(repo, "params.yaml", "qc:\n  min_genes: 200\n")
    _write(repo, "analysis/qc/params.json", json.dumps({"qc": {"min_genes": 200}}))
    _write(repo, "bad.yaml", "qc: [unclosed\n")

    # Simulate no PyYAML / ruamel.yaml installed -> warning `md-yaml-unavailable` on .yaml,
    # while .json still works cleanly via stdlib.
    monkeypatch.setattr(cmr, "_strict_yaml_loader", lambda: None)
    f_warn, _, _ = cmr.check_markdown_text(
        "<!-- param:params.yaml:qc.min_genes -->200<!-- /param -->\n"
        "<!-- param:analysis/qc/params.json:qc.min_genes -->200<!-- /param -->\n",
        value_index={},
        repo_root=repo,
    )
    assert len(f_warn) == 1
    assert f_warn[0]["code"] == "md-yaml-unavailable"
    assert f_warn[0]["severity"] == "warning"

    monkeypatch.undo()
    # Corrupt sibling params file must NOT be silently ignored even if an earlier candidate matched!
    f_corrupt, _, _ = cmr.check_markdown_text(
        "<!-- param:qc.min_genes -->200<!-- /param -->",
        value_index={},
        repo_root=repo,
        default_params_paths=["analysis/qc/params.json", "bad.yaml"],
    )
    assert len(f_corrupt) == 1
    assert f_corrupt[0]["code"] == "md-params-invalid"


def test_param_strict_list_conflict_distinguishes_bool_from_int(tmp_path: Path) -> None:
    repo = _mk_repo(tmp_path)
    _write(repo, "a.json", json.dumps({"flags": [1]}))
    _write(repo, "b.json", json.dumps({"flags": [True]}))
    findings, _, _ = cmr.check_markdown_text(
        "<!-- param:flags -->1<!-- /param -->",
        value_index={},
        repo_root=repo,
        default_params_paths=["a.json", "b.json"],
    )
    assert len(findings) == 1
    assert findings[0]["code"] == "md-ambiguous-key"


# ---------------------------------------------------------------------------
# 4. CLI, --write atomic sync, --check-sources, symlinks & permissions
# ---------------------------------------------------------------------------


def test_cli_write_syncs_atomically_preserves_commas_and_is_idempotent(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _mk_repo(tmp_path)
    csv_text = "arm,n_cells,pass_rate\nprimary,1248,0.9134\n"
    _write(repo, "analysis/qc/outputs/summary.csv", csv_text)
    csv_sha = _sha256(csv_text)
    _write(
        repo,
        "analysis/qc/outputs/numbers.json",
        json.dumps(
            {
                "namespace": "qc",
                "values": [
                    {
                        "key": "n_cells",
                        "value": 1248,
                        "source": {
                            "path": "analysis/qc/outputs/summary.csv",
                            "sha256": csv_sha,
                            "locator": {"row": "primary", "column": "n_cells"},
                        },
                    },
                    {
                        "key": "pass_rate",
                        "value": 0.9134,
                        "source": {
                            "path": "analysis/qc/outputs/summary.csv",
                            "sha256": csv_sha,
                            "locator": {"row": "primary", "column": "pass_rate"},
                        },
                    },
                    {
                        "key": "primary_covariates",
                        "value": "sample_id + log(UMI) + log(n_genes)",
                    },
                ],
            }
        ),
    )
    _write(repo, "analysis/qc/params.yaml", "qc:\n  min_genes: 1000\n")
    report = _write(
        repo,
        "analysis/qc/REPORT.md",
        (
            "Retained <!-- val:n_cells -->1,000<!-- /val --> cells "
            "(<!-- val:pass_rate unit=percent precision=1 -->88.0%<!-- /val -->).\n"
            "Model: <!-- spec:primary_covariates -->sample_id + log(UMI) + %MT<!-- /spec -->.\n"
            "Threshold: <!-- param:qc.min_genes sep=, -->500<!-- /param -->.\n"
        ),
    )
    report.chmod(0o640)

    # First check fails with 4 snapshot mismatches.
    rc = cmr.main([str(report), "--json"])
    assert rc == 1
    out = json.loads(capsys.readouterr().out)
    assert out["wrote"] is False
    assert [f["code"] for f in out["findings"]] == ["md-snapshot-mismatch"] * 4

    # --write syncs all 4 atomically, preserving comma grouping on n_cells and file mode.
    rc_w = cmr.main([str(report), "--write", "--json"])
    assert rc_w == 0
    out_w = json.loads(capsys.readouterr().out)
    assert out_w["wrote"] is True
    assert out_w["findings"] == []

    synced = report.read_text(encoding="utf-8")
    assert "<!-- val:n_cells -->1,248<!-- /val -->" in synced
    assert "<!-- val:pass_rate unit=percent precision=1 -->91.3%<!-- /val -->" in synced
    assert "<!-- spec:primary_covariates -->sample_id + log(UMI) + log(n_genes)<!-- /spec -->" in synced
    assert "<!-- param:qc.min_genes sep=, -->1,000<!-- /param -->" in synced
    assert stat.S_IMODE(report.stat().st_mode) == 0o640

    # Re-running check and --write is a clean idempotent no-op.
    rc_2 = cmr.main([str(report), "--write", "--json"])
    assert rc_2 == 0
    out_2 = json.loads(capsys.readouterr().out)
    assert out_2["wrote"] is False
    assert out_2["findings"] == []


def test_cli_write_refuses_on_non_mismatch_errors_and_check_sources_catches_stale_csv(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _mk_repo(tmp_path)
    csv_text = "arm,n_cells\nprimary,1248\n"
    csv_path = _write(repo, "analysis/qc/outputs/summary.csv", csv_text)
    csv_sha = _sha256(csv_text)
    _write(
        repo,
        "analysis/qc/outputs/numbers.json",
        json.dumps(
            {
                "namespace": "qc",
                "values": [
                    {
                        "key": "n_cells",
                        "value": 1248,
                        "source": {
                            "path": "analysis/qc/outputs/summary.csv",
                            "sha256": csv_sha,
                            "locator": {"row": "primary", "column": "n_cells"},
                        },
                    }
                ],
            }
        ),
    )

    # Report has both a mismatch AND an unknown key -> --write must NOT modify the file!
    orig = "<!-- val:n_cells -->999<!-- /val --> and <!-- val:missing_key -->1<!-- /val -->\n"
    report = _write(repo, "analysis/qc/REPORT.md", orig)
    rc = cmr.main([str(report), "--write", "--json"])
    assert rc == 1
    out = json.loads(capsys.readouterr().out)
    assert out["wrote"] is False
    assert report.read_text(encoding="utf-8") == orig

    # Fix report to valid single span, then mutate backing CSV -> --check-sources catches it
    # AND refuses --write!
    report.write_text("<!-- val:n_cells -->999<!-- /val -->\n", encoding="utf-8")
    csv_path.write_text("arm,n_cells\nprimary,9999\n", encoding="utf-8")
    rc_src = cmr.main([str(report), "--check-sources", "--write", "--json"])
    assert rc_src == 1
    out_src = json.loads(capsys.readouterr().out)
    assert out_src["wrote"] is False
    assert any(f["code"] == "source-stale-value" for f in out_src["findings"])
    assert report.read_text(encoding="utf-8") == "<!-- val:n_cells -->999<!-- /val -->\n"


def test_cli_symlink_refusal_and_symlinked_repo_root_write(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    real_repo = tmp_path / "real_repo"
    (real_repo / ".living").mkdir(parents=True)
    _write(
        real_repo,
        "analysis/qc/outputs/numbers.json",
        json.dumps({"values": [{"key": "n_cells", "value": 500}]}),
    )
    _write(real_repo, "analysis/qc/REPORT.md", "Count: <!-- val:n_cells -->400<!-- /val -->\n")

    # Symlinked repo root checkout works cleanly for both check and --write.
    link_repo = tmp_path / "current_repo"
    link_repo.symlink_to(real_repo, target_is_directory=True)
    rc = cmr.main([str(link_repo / "analysis/qc/REPORT.md"), "--repo-root", str(link_repo), "--write"])
    assert rc == 0
    assert "<!-- val:n_cells -->500<!-- /val -->" in (real_repo / "analysis/qc/REPORT.md").read_text(encoding="utf-8")

    # Symlinked report file inside repo is refused (exit 2).
    outside = tmp_path / "outside.md"
    outside.write_text("<!-- val:n_cells -->500<!-- /val -->\n", encoding="utf-8")
    sym_report = real_repo / "analysis/qc/SYM_REPORT.md"
    sym_report.symlink_to(outside)
    rc_sym = cmr.main([str(sym_report), "--repo-root", str(real_repo)])
    assert rc_sym == 2
    assert "symlink" in capsys.readouterr().err.lower()

    # [P1-8] Symlinked report referenced via `outputs/../SYM_REPORT.md` MUST NOT resolve early!
    rc_dotdot = cmr.main(
        [str(real_repo / "analysis/qc/outputs/../SYM_REPORT.md"), "--repo-root", str(real_repo), "--write"]
    )
    assert rc_dotdot == 2
    assert outside.read_text(encoding="utf-8") == "<!-- val:n_cells -->500<!-- /val -->\n"

    # [P1-8] Symlinked analysis-local params.yaml MUST NOT be silently shadowed by repo-root params.yaml!
    _write(real_repo, "params.yaml", "alpha: 0.99\n")
    ext_params = tmp_path / "ext_params.yaml"
    ext_params.write_text("alpha: 0.05\n", encoding="utf-8")
    (real_repo / "analysis/qc/params.yaml").symlink_to(ext_params)
    p_rep = _write(real_repo, "analysis/qc/PARAMS_REP.md", "Alpha: <!-- param:alpha -->0.05<!-- /param -->\n")
    rc_psym = cmr.main([str(p_rep), "--repo-root", str(real_repo), "--write", "--json"])
    assert rc_psym == 1
    out_psym = json.loads(capsys.readouterr().out)
    assert out_psym["wrote"] is False
    assert any(f["code"] == "md-params-invalid" for f in out_psym["findings"])
    assert p_rep.read_text(encoding="utf-8") == "Alpha: <!-- param:alpha -->0.05<!-- /param -->\n"


# ---------------------------------------------------------------------------
# 5. Codex review regression tests (P1-2, P1-4, P1-5, P1-7, P2-9..P2-13)
# ---------------------------------------------------------------------------


def test_p1_2_and_p1_4_stale_manifest_conflict_and_duplicate_ids_rejected(tmp_path: Path) -> None:
    repo = _mk_repo(tmp_path)
    # P1-2: Stale bare-id manifest MUST NOT silently override fresh namespaced numbers.json!
    numbers_doc = {"namespace": "qc", "values": [{"key": "n", "value": 6}]}
    stale_manifest = {"numbers": [{"id": "n", "value": 5}]}
    index, errs = cmr.build_value_index([("outputs/numbers.json", numbers_doc), ("reports/.manifest.json", stale_manifest)])
    assert errs == []
    f_unqual, _, _ = cmr.check_markdown_text("<!-- val:n -->5<!-- /val -->", value_index=index, repo_root=repo)
    assert [f["code"] for f in f_unqual] == ["md-ambiguous-key"]
    f_qual, _, _ = cmr.check_markdown_text("<!-- val:qc.n -->6<!-- /val -->", value_index=index, repo_root=repo)
    assert f_qual == []

    # P1-4: Conflicting duplicate identifiers within one document fail with md-values-invalid!
    dup_doc = {"values": [{"key": "n", "value": 5}, {"key": "n", "value": 6}]}
    _, dup_errs = cmr.build_value_index([("outputs/numbers.json", dup_doc)])
    assert len(dup_errs) == 1
    assert dup_errs[0]["code"] == "md-values-invalid"
    assert "duplicate" in dup_errs[0]["message"].lower()


def test_p1_5_commonmark_block_boundaries_list_blockquote_and_multiline_pipe_code() -> None:
    md = (
        "- Literal `\n"
        "- Count <!-- val:n -->999<!-- /val --> in `qc`.\n\n"
        "> Quoted unmatched `\n"
        "Outside quote <!-- val:q -->42<!-- /val --> and `end`.\n\n"
        "Unmatched `\n"
        "<!-- val:after_html_block_interrupt -->7<!-- /val -->\n\n"
        "Multiline code span with pipe: `a |\n"
        "value <!-- val:hidden_in_multiline_code -->0<!-- /val -->` end.\n"
    )
    spans, findings = cmr.scan_markdown_spans(md)
    assert findings == [], findings
    assert [(s.kind, s.target, s.snapshot) for s in spans] == [
        ("val", "n", "999"),
        ("val", "q", "42"),
        ("val", "after_html_block_interrupt", "7"),
    ]


def test_p1_7_write_refuses_corrupting_backtick_replacement_and_nul(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _mk_repo(tmp_path)
    _write(
        repo,
        "analysis/qc/outputs/numbers.json",
        json.dumps(
            {
                "values": [
                    {"key": "formula", "value": "a ` b"},
                    {"key": "nul_str", "value": "bad\x00value"},
                ]
            }
        ),
    )
    orig = "Model <!-- spec:formula -->old<!-- /spec --> and `N`.\n"
    rep = _write(repo, "analysis/qc/REPORT.md", orig)
    rc = cmr.main([str(rep), "--write", "--json"])
    assert rc == 1
    out = json.loads(capsys.readouterr().out)
    assert out["wrote"] is False
    assert any(f["code"] == "md-unsafe-write" for f in out["findings"])
    assert rep.read_text(encoding="utf-8") == orig

    # NUL byte rejected directly as md-invalid-value.
    rep_nul = _write(repo, "analysis/qc/NUL.md", "<!-- spec:nul_str -->old<!-- /spec -->\n")
    rc_nul = cmr.main([str(rep_nul), "--write", "--json"])
    assert rc_nul == 1
    out_nul = json.loads(capsys.readouterr().out)
    assert out_nul["wrote"] is False
    assert any(f["code"] == "md-invalid-value" for f in out_nul["findings"])


def test_p2_9_unterminated_block_comments_scale_linearly() -> None:
    import gc

    def _measure(n: int) -> float:
        md = ("<!-- open\n\n" * n) + "<!-- val:ok -->1<!-- /val -->\n"
        gc.collect()
        t0 = time.process_time()
        _spans, _findings = cmr.scan_markdown_spans(md)
        return time.process_time() - t0

    # 8x size growth (1,000 -> 8,000 blocks): linear ~8x vs quadratic ~64x.
    pairs = [(_measure(1_000), _measure(8_000)) for _ in range(3)]
    t_small = min(s for s, _ in pairs)
    t_large = min(lg for _, lg in pairs)
    assert t_large < 60.0, (t_small, t_large)
    assert t_large < max(t_small * 20.0, 0.25), (
        f"unterminated block comments scaled superlinearly: 1k={t_small:.4f}s, 8k={t_large:.4f}s CPU"
    )


def test_p2_10_to_p2_13_metadata_validation_explicit_params_sources_warnings_and_spec_str(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _mk_repo(tmp_path)

    # P2-10: Invalid manifest metadata (bool/negative/str/huge precision or invalid unit) rejected.
    bad_docs = [
        {"numbers": [{"id": "a", "value": 0.5, "unit": "percent", "precision": True}]},
        {"numbers": [{"id": "b", "value": 0.5, "unit": "percent", "precision": -1}]},
        {"numbers": [{"id": "c", "value": 0.5, "unit": "percent", "precision": "2"}]},
        {"numbers": [{"id": "d", "value": 0.5, "unit": "percent", "precision": 1000000}]},
        {"numbers": [{"id": "e", "value": 0.5, "unit": "bogus", "precision": 1}]},
    ]
    for i, doc in enumerate(bad_docs):
        _idx, errs = cmr.build_value_index([(f"m{i}.json", doc)])
        assert len(errs) == 1 and errs[0]["code"] == "md-values-invalid", (i, errs)

    # P2-13: spec: rejects numeric and boolean values!
    num_idx, num_errs = cmr.build_value_index(
        [("n.json", {"values": [{"key": "num", "value": 5}, {"key": "flag", "value": True}]})]
    )
    assert num_errs == []
    f_spec, _, _ = cmr.check_markdown_text(
        "<!-- spec:num -->5<!-- /spec --> <!-- spec:flag -->true<!-- /spec -->",
        value_index=num_idx,
        repo_root=repo,
    )
    assert [f["code"] for f in f_spec] == ["md-invalid-value", "md-invalid-value"]

    # P2-11: Missing explicitly passed --params file fails with exit 2 (never ignored).
    _write(repo, "valid.json", json.dumps({"alpha": 0.05}))
    rep_p = _write(repo, "analysis/qc/P.md", "<!-- param:alpha -->0.10<!-- /param -->\n")
    rc_mp = cmr.main(
        [str(rep_p), "--params", str(repo / "missing.json"), "--params", str(repo / "valid.json"), "--write"]
    )
    assert rc_mp == 2
    assert "missing.json" in capsys.readouterr().err
    assert rep_p.read_text(encoding="utf-8") == "<!-- param:alpha -->0.10<!-- /param -->\n"

    # P2-12: --check-sources preserves unchecked-value warnings and refuses --write.
    _write(repo, "analysis/qc/outputs/numbers.json", json.dumps({"values": [{"key": "n", "value": 10}]}))
    rep_u = _write(repo, "analysis/qc/U.md", "<!-- val:n -->9<!-- /val -->\n")
    rc_u = cmr.main([str(rep_u), "--check-sources", "--write", "--json"])
    assert rc_u == 1
    out_u = json.loads(capsys.readouterr().out)
    assert out_u["wrote"] is False
    assert any(f["code"] == "source-unchecked-value" and f["severity"] == "warning" for f in out_u["findings"])
    assert rep_u.read_text(encoding="utf-8") == "<!-- val:n -->9<!-- /val -->\n"


# ---------------------------------------------------------------------------
# 6. Codex Round-2 regression tests (R2-1, R2-2, R2-5, R2-6, R2-7, R2-9)
# ---------------------------------------------------------------------------


def test_r2_1_marker_cannot_cross_heading_claim_or_table_cell_and_write_never_deletes_section(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _mk_repo(tmp_path)
    _write(repo, "analysis/qc/outputs/numbers.json", json.dumps({"values": [{"key": "n", "value": 5}]}))
    orig = (
        "## First <!-- claim:C1 -->\n"
        "Count <!-- val:n -->4 people.\n\n"
        "## Second <!-- claim:C2 -->\n"
        "Outcomes: 8<!-- /val --> cases.\n"
    )
    rep = _write(repo, "analysis/qc/REPORT.md", orig)
    rc = cmr.main([str(rep), "--write", "--json"])
    assert rc == 1
    out = json.loads(capsys.readouterr().out)
    assert out["wrote"] is False
    codes = {f["code"] for f in out["findings"]}
    assert "md-unclosed-tag" in codes
    assert "md-malformed-tag" in codes
    assert rep.read_text(encoding="utf-8") == orig

    # Same-line claim comment inside an open marker span is also rejected.
    spans_same, findings_same = cmr.scan_markdown_spans(
        "Count <!-- val:n -->4 <!-- claim:C2 --> 8<!-- /val -->.\n"
    )
    assert spans_same == []
    assert any(f["code"] == "md-malformed-tag" for f in findings_same)

    # Setext heading underline (`=======`) also breaks blocks so markers cannot cross it.
    spans_setext, findings_setext = cmr.scan_markdown_spans(
        "Count <!-- val:n -->4\n=======\nNext 8<!-- /val -->.\n"
    )
    assert spans_setext == []
    assert any(f["code"] == "md-unclosed-tag" for f in findings_setext)


def test_r2_2_backticks_in_html_comment_and_gfm_table_cells_do_not_hide_live_markers() -> None:
    md_comment_bt = (
        "<!-- delimiter: ` -->\n"
        "Count <!-- val:n -->999<!-- /val --> in `qc`.\n"
    )
    spans1, f1 = cmr.scan_markdown_spans(md_comment_bt)
    assert f1 == [], f1
    assert [(s.kind, s.target, s.snapshot) for s in spans1] == [("val", "n", "999")]

    md_table_bt = (
        "| Label | Count | Code |\n"
        "| --- | --- | --- |\n"
        "single-cell row without pipes\n"
        "| x` | <!-- val:n -->999<!-- /val --> | `qc` |\n"
    )
    spans2, f2 = cmr.scan_markdown_spans(md_table_bt)
    assert f2 == [], f2
    assert [(s.kind, s.target, s.snapshot) for s in spans2] == [("val", "n", "999")]


def test_r2_5_r2_6_r2_7_missing_value_duplicate_manifest_enrichment_and_null_precision(
    tmp_path: Path,
) -> None:
    repo = _mk_repo(tmp_path)

    # R2-5: Duplicate entry missing `"value"` is NOT silently skipped!
    _, dup_errs = cmr.build_value_index(
        [("numbers.json", {"values": [{"key": "n", "value": 5}, {"key": "n"}]})]
    )
    assert len(dup_errs) == 1
    assert dup_errs[0]["code"] == "md-values-invalid"

    # R2-6: Normal Phase-1 manifest enrichment (numbers.json bare value + .manifest.json unit/precision)
    # inherits cleanly without false `md-ambiguous-key`!
    frag = {"namespace": "qc", "values": [{"key": "n", "value": 5}]}
    manifest = {"numbers": [{"id": "n", "value": 5, "unit": "decimal", "precision": 2}]}
    idx, errs = cmr.build_value_index([("outputs/numbers.json", frag), ("reports/.manifest.json", manifest)])
    assert errs == []
    f_ok, _, _ = cmr.check_markdown_text("<!-- val:n -->5.00<!-- /val -->", value_index=idx, repo_root=repo)
    assert f_ok == [], f_ok

    # Conflicting non-null precision across two files STILL fails as md-ambiguous-key!
    manifest2 = {"numbers": [{"id": "n", "value": 5, "unit": "decimal", "precision": 3}]}
    idx_c, errs_c = cmr.build_value_index([("m1.json", manifest), ("m2.json", manifest2)])
    assert errs_c == []
    f_conf, _, _ = cmr.check_markdown_text("<!-- val:n -->5.00<!-- /val -->", value_index=idx_c, repo_root=repo)
    assert [f["code"] for f in f_conf] == ["md-ambiguous-key"]

    # R2-7: Explicit `precision: null` or `unit: null` fails validation (`md-values-invalid`).
    _, null_prec_errs = cmr.build_value_index(
        [("m.json", {"numbers": [{"id": "p", "value": 0.9567, "unit": "percent", "precision": None}]})]
    )
    assert len(null_prec_errs) == 1 and null_prec_errs[0]["code"] == "md-values-invalid"
    _, null_unit_errs = cmr.build_value_index(
        [("m.json", {"numbers": [{"id": "p", "value": 0.9567, "unit": None}]})]
    )
    assert len(null_unit_errs) == 1 and null_unit_errs[0]["code"] == "md-values-invalid"


def test_r2_9_unterminated_inline_comments_on_single_line_scale_linearly() -> None:
    import gc

    def _measure(n: int) -> tuple[float, list[cmr.MdSpan], list[dict[str, object]]]:
        md = "x " + ("<!-- " * n) + "\n\n<!-- val:ok -->1<!-- /val -->\n"
        gc.collect()
        t0 = time.process_time()
        spans, findings = cmr.scan_markdown_spans(md)
        return time.process_time() - t0, spans, findings

    # 8x size growth: linear scales ~8x while quadratic text.find("-->", i + 4) scales ~64x.
    pairs = [(_measure(5_000), _measure(40_000)) for _ in range(3)]
    t_small = min(s[0] for s, _ in pairs)
    t_large = min(lg[0] for _, lg in pairs)
    _, spans, findings = pairs[-1][1]
    assert t_large < 60.0, (t_small, t_large)
    assert t_large < max(t_small * 20.0, 0.25), (
        f"unterminated inline comments scaled superlinearly: 5k={t_small:.4f}s, 40k={t_large:.4f}s CPU"
    )
    assert findings == []
    assert len(spans) == 1 and spans[0].target == "ok"
