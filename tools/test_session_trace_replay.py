"""Fast unit, security, negative, and CLI tests for tools/session_trace_replay.py.

Note: The full curated multi-event trace corpus under
``skills/core/scripts/testdata/traces/`` is executed in parallel by
``skills/core/scripts/test_e2e_full_lifecycle.py`` (``pytest.mark.platform``,
xdist + 2-way macOS sharding) so sequential ``pytest -q tools`` stays fast.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import session_trace_replay as replay  # noqa: E402


TRACE_FILES = replay.discover_traces([replay.TRACES_DIR])


def test_curated_traces_exist_validate_and_are_anonymized() -> None:
    assert len(TRACE_FILES) >= 4, f"Expected >= 4 curated trace fixtures under {replay.TRACES_DIR}"
    forbidden_patterns = [
        (r"/Users/", "macOS user home path"),
        (r"/home/[A-Za-z0-9_.-]+", "Linux user home path"),
        (r"[A-Za-z]:\\\\", "Windows drive path"),
        (r"\bGSE(?!999\d+)\d{4,}\b", "non-synthetic GEO accession"),
        (r"[\w.+-]+@(?!example\.(?:org|invalid|com)\b)[\w-]+\.[\w.-]+", "non-example email"),
    ]
    for path in TRACE_FILES:
        raw = path.read_text(encoding="utf-8")
        for pat, desc in forbidden_patterns:
            assert not re.search(pat, raw), f"{path.name} leaked {desc}: matched {pat}"
        doc = json.loads(raw)
        replay.validate_trace(doc)


def test_replay_detects_violated_stop_and_codex_apply_patch_edit_work(tmp_path: Path) -> None:
    """Negative + P1-3 test: Codex apply_patch edit of a project code file earns edit-work
    credit in mycelium-activity-tracker.sh and blocks Stop when .living/ is untouched."""
    bad_doc = {
        "schema_version": replay.SCHEMA_VERSION,
        "name": "codex-apply-patch-edit-work",
        "host": "codex",
        "repo_files": {
            "analysis/demo/mod.py": "VALUE = 1\n",
        },
        "events": [
            {"type": "session_start", "session_id": "edit-work-1", "source": "startup"},
            {
                "type": "edit",
                "session_id": "edit-work-1",
                "path": "analysis/demo/mod.py",
                "content": "VALUE = 2\n",
            },
            {"type": "stop", "session_id": "edit-work-1", "retry": False},
        ],
        "expectations": {
            "stop_decisions": [{"session_id": "edit-work-1", "index": 0, "decision": "accept"}],
        },
    }
    res = replay.replay_trace_dict(bad_doc, work_dir=tmp_path / "edit-work")
    assert not res.passed
    assert any("expected 'accept', got 'block'" in f for f in res.failures), res.failures


def test_forbid_helper_skips_fails_and_positive_skip_only_manifest_passes(tmp_path: Path) -> None:
    """P1-1 + P2-5 test:
    1. A skipped `.mycelium/helper.py` command fails `forbid_helper_skips` even after
       `allowlist-v1` redacts `bash_cmd` to `<v>`.
    2. A legitimate skip-only manifest (1 skip, 0 actions, 0 joined observations) passes
       when `forbid_helper_skips` is not violated."""
    skip_only_doc = {
        "schema_version": replay.SCHEMA_VERSION,
        "name": "skip-only-positive",
        "host": "codex",
        "repo_files": {},
        "events": [
            {"type": "session_start", "session_id": "skiponly-1", "source": "startup"},
            {
                "type": "bash",
                "session_id": "skiponly-1",
                "command": "python3 \"$UNSET_USER_DIR/script.py\" || true",
                "expect_exit": 0,
            },
            {
                "type": "edit",
                "session_id": "skiponly-1",
                "path": ".living/learnings.md",
                "append": "\n### [2026-12-20] Skip-only probe\n- **Rule**: ok\n",
            },
            {"type": "write_handoff", "session_id": "skiponly-1"},
            {"type": "stop", "session_id": "skiponly-1", "retry": False},
        ],
        "expectations": {
            "expected_manifest_count": 1,
            "max_skips": 1,
            "required_skip_reasons": ["script-unreadable"],
            "required_skip_details": ["unresolved-variable"],
            "forbid_helper_skips": True,
            "require_zero_inline_note_hashes": True,
        },
    }
    pos = replay.replay_trace_dict(skip_only_doc, work_dir=tmp_path / "skip-only-ok")
    assert pos.passed, pos.failures

    helper_skip_doc = json.loads(json.dumps(skip_only_doc))
    helper_skip_doc["name"] = "helper-skip-negative"
    helper_skip_doc["events"][1]["command"] = "python3 \"$UNSET_HELPER_ROOT/.mycelium/helper.py\" || true"
    neg = replay.replay_trace_dict(helper_skip_doc, work_dir=tmp_path / "hskip")
    assert not neg.passed
    assert any("unexpected skips on .mycelium/helper.py" in f for f in neg.failures), neg.failures


def test_codex_yielded_without_completion_stays_open_at_stop(tmp_path: Path) -> None:
    """P2-7 negative control: a Codex yielded call whose rollout has NO item_completed
    must remain open across Stop (and therefore fail `require_io_open_empty`)."""
    doc = {
        "schema_version": replay.SCHEMA_VERSION,
        "name": "codex-uncompleted-yield",
        "host": "codex",
        "repo_files": {},
        "events": [
            {"type": "session_start", "session_id": "open-1", "source": "startup"},
            {
                "type": "bash",
                "session_id": "open-1",
                "command": "echo still-running-probe",
                "skip_post_tool_use": True,
                "codex_item_completed": False,
            },
            {"type": "stop", "session_id": "open-1", "retry": False},
        ],
        "expectations": {
            "stop_decisions": [{"session_id": "open-1", "index": 0, "decision": "accept"}],
            "require_io_open_empty": True,
        },
    }
    res = replay.replay_trace_dict(doc, work_dir=tmp_path / "open-yield")
    assert not res.passed
    assert any("lingering io/open/ markers" in f for f in res.failures), res.failures


def test_replay_git_isolation_and_occupied_symlink_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1-1 + P1-2 regression:
    - Inherited GIT_DIR/GIT_WORK_TREE/GIT_INDEX_FILE never touches a caller sentinel repo.
    - Existing work_dir/repo or symlinked destinations are refused before writing."""
    sentinel = tmp_path / "sentinel"
    sentinel.mkdir()
    clean_env = replay._isolated_base_env(tmp_path / "sentinel-home")
    subprocess.run(["git", "init", "-q", "-b", "main", str(sentinel)], env=clean_env, check=True)
    subprocess.run(["git", "-C", str(sentinel), "config", "user.email", "orig@example.invalid"], env=clean_env, check=True)
    subprocess.run(["git", "-C", str(sentinel), "config", "user.name", "Original"], env=clean_env, check=True)
    (sentinel / "file.txt").write_text("keep\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(sentinel), "add", "file.txt"], env=clean_env, check=True)
    subprocess.run(["git", "-C", str(sentinel), "commit", "-q", "-m", "init"], env=clean_env, check=True)
    head_before = subprocess.run(
        ["git", "-C", str(sentinel), "rev-parse", "HEAD"], env=clean_env, capture_output=True, text=True, check=True
    ).stdout.strip()

    monkeypatch.setenv("GIT_DIR", str(sentinel / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(sentinel))
    monkeypatch.setenv("GIT_INDEX_FILE", str(sentinel / ".git" / "index"))

    mini_doc = {
        "schema_version": replay.SCHEMA_VERSION,
        "name": "minimal",
        "host": "claude",
        "repo_files": {},
        "events": [
            {"type": "session_start", "session_id": "iso-1", "source": "startup"},
            {"type": "read", "session_id": "iso-1", "path": ".living/INDEX.md"},
            {"type": "stop", "session_id": "iso-1", "retry": False},
        ],
        "expectations": {
            "stop_decisions": [{"session_id": "iso-1", "index": 0, "decision": "accept"}],
        },
    }
    work = tmp_path / "iso-work"
    res = replay.replay_trace_dict(mini_doc, work_dir=work)
    assert res.passed, res.failures
    head_after = subprocess.run(
        ["git", "-C", str(sentinel), "rev-parse", "HEAD"], env=clean_env, capture_output=True, text=True, check=True
    ).stdout.strip()
    assert head_after == head_before

    # Reusing the same work_dir (occupied repo/) must be refused.
    with pytest.raises(ValueError, match="occupied or symlinked"):
        replay.replay_trace_dict(mini_doc, work_dir=work)

    # Symlinked work_dir or work_dir/repo must be refused.
    link_work = tmp_path / "link-work"
    link_work.symlink_to(tmp_path / "sentinel")
    with pytest.raises(ValueError, match="symlink"):
        replay.replay_trace_dict(mini_doc, work_dir=link_work)

    sym_repo_parent = tmp_path / "sym-repo-parent"
    sym_repo_parent.mkdir()
    (sym_repo_parent / "repo").symlink_to(sentinel)
    with pytest.raises(ValueError, match="occupied or symlinked"):
        replay.replay_trace_dict(mini_doc, work_dir=sym_repo_parent)


def test_replay_handles_relative_work_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """P1-5 test: passing a relative work_dir resolves paths cleanly before invoking hooks."""
    monkeypatch.chdir(tmp_path)
    doc = {
        "schema_version": replay.SCHEMA_VERSION,
        "name": "relative-work-dir",
        "host": "claude",
        "repo_files": {},
        "events": [
            {"type": "session_start", "session_id": "rel-1", "source": "startup"},
            {"type": "read", "session_id": "rel-1", "path": ".living/INDEX.md"},
            {"type": "stop", "session_id": "rel-1", "retry": False},
        ],
        "expectations": {
            "stop_decisions": [{"session_id": "rel-1", "index": 0, "decision": "accept"}],
            "require_io_notes_empty": True,
        },
    }
    res = replay.replay_trace_dict(doc, work_dir=Path("nested/rel-replay"))
    assert res.passed, res.failures


def test_evaluate_expectations_rejects_invalid_stop_decision_and_unavailable_obs(tmp_path: Path) -> None:
    """P2-4 + P2-9 unit test: non-Claude/Codex Stop decisions like `continue`, missing
    `skipped`, and unavailable action observations must all fail."""
    fake_repo = tmp_path / "fake-repo"
    dl = fake_repo / ".living" / "log" / "data-lineage"
    dl.mkdir(parents=True)
    bad_manifest = {
        "schema": "mycelium.data_lineage.manifest.v2",
        "session_id": "2026-12-20-001",
        "actions": [{"script": "run.py", "observation_id": "codex:c1"}],
        "observations": [{"observation_id": "codex:c1", "status": "unavailable", "reason": "no-pre-snapshot"}],
        "summary": {},
        # intentionally missing 'skipped'
    }
    (dl / "2026-12-20-001.json").write_text(json.dumps(bad_manifest), encoding="utf-8")
    driver = SimpleNamespace(
        declared_steps_reminders=0,
        post_action_protocols=0,
        stop_results={"s1": [{"decision": "continue"}]},
        had_observed_call=True,
        helper_observation_ids=set(),
        yielded_call_ids=[],
        session_log_ids={},
    )
    failures, _ = replay._evaluate_expectations(
        fake_repo,
        driver,  # type: ignore[arg-type]
        {
            "stop_decisions": [{"session_id": "s1", "index": 0, "decision": "accept"}],
            "expected_manifest_count": 1,
            "require_observations_non_unavailable": True,
        },
    )
    joined = "\n".join(failures)
    assert "invalid:'continue'" in joined, joined
    assert "missing explicit 'skipped' list" in joined, joined
    assert "unavailable observation" in joined, joined


@pytest.mark.parametrize(
    "mutator,match",
    [
        (lambda d: d.update({"schema_version": "wrong/0"}), "Unsupported schema_version"),
        (lambda d: d.update({"host": "unknown-host"}), "Unsupported host"),
        (lambda d: d.update({"expectation": {}}), "Unknown top-level key"),
        (lambda d: d.update({"expectations": {}}), "non-empty object"),
        (lambda d: d["repo_files"].update({"../escape.py": "x"}), "path traversal"),
        (lambda d: d["repo_files"].update({"/abs.py": "x"}), "safe relative path"),
        (lambda d: d["events"][0].update({"session_id": "../escape"}), "invalid session_id"),
        (lambda d: d["events"][0].update({"session_id": "/abs/sid"}), "invalid session_id"),
        (lambda d: d["events"].append({"type": "stop", "session_id": "s1", "retry": "false"}), "must be a boolean"),
        (lambda d: d["events"].append({"type": "edit", "session_id": "s1", "path": "a.py", "content": 123}), "must be a string"),
        (lambda d: d["events"].append({"type": "write_handoff", "session_id": "s1", "content": 123}), "must be a string"),
        (lambda d: d["expectations"].update({"bogus_key": True}), "Unknown expectation key"),
        (lambda d: d["expectations"].update({"stop_decisions": [{"session_id": "s1", "index": -1, "decision": "accept"}]}), "non-negative int"),
        (lambda d: d["expectations"].update({"stop_decisions": [{"session_id": "s1", "index": 0, "decision": "maybe"}]}), "accept.*block"),
        (lambda d: d["expectations"].update({"stop_decisions": [{"session_id": "s1", "index": 0, "decision": "block", "require_helper_comand": True}]}), "unknown key"),
        (lambda d: d["events"].append({"type": "bogus", "session_id": "s1"}), "unsupported"),
    ],
)
def test_validate_trace_rejects_malformed_specs(mutator, match: str) -> None:
    base = {
        "schema_version": replay.SCHEMA_VERSION,
        "name": "valid",
        "host": "codex",
        "repo_files": {},
        "events": [{"type": "session_start", "session_id": "s1"}],
        "expectations": {"require_io_notes_empty": True},
    }
    mutator(base)
    with pytest.raises(replay.TraceValidationError, match=match):
        replay.validate_trace(base)


def test_cli_json_output_on_single_trace(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    mini = tmp_path / "mini_trace.json"
    mini.write_text(
        json.dumps(
            {
                "schema_version": replay.SCHEMA_VERSION,
                "name": "mini-cli-trace",
                "host": "claude",
                "repo_files": {},
                "events": [
                    {"type": "session_start", "session_id": "cli-1", "source": "startup"},
                    {"type": "read", "session_id": "cli-1", "path": ".living/INDEX.md"},
                    {"type": "stop", "session_id": "cli-1", "retry": False},
                ],
                "expectations": {
                    "stop_decisions": [{"session_id": "cli-1", "index": 0, "decision": "accept"}],
                    "require_io_notes_empty": True,
                },
            }
        ),
        encoding="utf-8",
    )
    rc = replay.main(["--json", str(mini)])
    assert rc == 0
    captured = capsys.readouterr()
    rows = json.loads(captured.out)
    assert len(rows) == 1
    assert rows[0]["passed"] is True
    assert rows[0]["name"] == "mini-cli-trace"
