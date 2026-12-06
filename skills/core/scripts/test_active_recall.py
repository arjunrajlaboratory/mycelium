"""Unit and end-to-end shell contract tests for opt-in local active recall."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

pytestmark = pytest.mark.platform

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import active_recall as ar  # noqa: E402
from mycelium_locks import LockError  # noqa: E402

PLUGIN_ROOT = _SCRIPT_DIR.parents[2]
RECALL_HOOK = PLUGIN_ROOT / "skills" / "core" / "hooks" / "mycelium-active-recall.sh"


def _make_sample_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "sample_repo"
    (repo / ".living" / "log").mkdir(parents=True)
    (repo / "analysis" / "spatial").mkdir(parents=True)
    (repo / "analysis" / "spatial" / "score_neighborhood.py").write_text("# code\n", encoding="utf-8")
    (repo / ".living" / "decisions.md").write_text(
        "# Decisions\n\n"
        "### [2026-11-12] Keep Float64 Precision in Parquet Exports\n"
        "- **Status:** active\n"
        "- **Supersedes:** none\n"
        "- **Decision:** Standardize Parquet table writes on `float64` inside `scripts/export_shards.py`.\n"
        "- **Scope:** All cohort exports.\n"
        "- **Tags:** parquet, float64\n",
        encoding="utf-8",
    )
    (repo / ".living" / "learnings.md").write_text(
        "# Learnings\n\n"
        "### [2026-11-10] Quantile norm drops zero-count spots silently\n"
        "- **Category:** gotcha\n"
        "- **Rule:** Preserve zero-count spots when normalizing inside `analysis/spatial/score_neighborhood.py` using `quantile_norm_zero_safe()`.\n"
        "- **Applies when:** Running neighborhood enrichment on sparse FOVs.\n"
        "- **Does NOT apply when:** Dense bulk ROI aggregates.\n"
        "- **Tags:** spatial, quantile-norm\n\n"
        "### [2026-11-11] Legacy scipy quantile_transform crash on NaN weights\n"
        "- **Category:** failure\n"
        "- **Rule:** Filter NaN weights before calling quantile_transform; otherwise raises `ValueError: Input contains NaN weights`.\n"
        "- **Tags:** scipy, crash\n",
        encoding="utf-8",
    )
    (repo / ".living" / "conventions.md").write_text("# Conventions\n", encoding="utf-8")
    return repo


def _run_hook(
    payload: dict | str,
    cwd: Path,
    *,
    env_extra: dict[str, str] | None = None,
    bash_path: str = "bash",
    enable_recall: bool | None = True,
) -> subprocess.CompletedProcess[str]:
    """Run the shell hook. Active recall is off by default, so ``enable_recall=True``
    opts in for this environment (`MYCELIUM_ACTIVE_RECALL=1`), as a user would;
    ``False`` turns it off (`=0`), and ``None`` leaves it unset (the default)."""
    env = os.environ.copy()
    if enable_recall is None:
        env.pop("MYCELIUM_ACTIVE_RECALL", None)
    else:
        env["MYCELIUM_ACTIVE_RECALL"] = "1" if enable_recall else "0"
    if env_extra:
        env.update(env_extra)
    stdin_text = payload if isinstance(payload, str) else json.dumps(payload)
    return subprocess.run(
        [bash_path, str(RECALL_HOOK)],
        input=stdin_text,
        text=True,
        capture_output=True,
        cwd=cwd,
        env=env,
        check=False,
    )


def test_default_off_env_opt_in_and_opt_out(tmp_path: Path) -> None:
    """Active recall is off by default: with no `.living/active-recall.json` and
    MYCELIUM_ACTIVE_RECALL unset the hook does nothing; `=0` is off; `=1` is on."""
    repo = _make_sample_repo(tmp_path)
    prompt = "Fix quantile_norm_zero_safe bug in analysis/spatial/score_neighborhood.py"
    out_unset = _run_hook(
        {"hook_event_name": "UserPromptSubmit", "session_id": "s-default-off",
         "cwd": str(repo), "prompt": prompt},
        repo,
        enable_recall=None,
    )
    assert out_unset.returncode == 0
    assert out_unset.stdout == ""
    assert not (repo / ".mycelium" / "sessions").exists()

    out_off = _run_hook(
        {
            "hook_event_name": "UserPromptSubmit",
            "session_id": "s-opt-out",
            "cwd": str(repo),
            "prompt": "Fix quantile_norm_zero_safe bug in analysis/spatial/score_neighborhood.py",
        },
        repo,
        enable_recall=False,
    )
    assert out_off.returncode == 0
    assert out_off.stdout == ""
    assert not (repo / ".mycelium" / "sessions").exists()

    out_on = _run_hook(
        {
            "hook_event_name": "UserPromptSubmit",
            "session_id": "s-env-on",
            "cwd": str(repo),
            "prompt": "Fix quantile_norm_zero_safe bug in analysis/spatial/score_neighborhood.py",
        },
        repo,
        enable_recall=True,
    )
    assert out_on.returncode == 0
    assert "L-1" in out_on.stdout
    assert (repo / ".mycelium" / "sessions" / "s-env-on").is_dir()


def test_user_prompt_submit_hit_and_silent_miss(tmp_path: Path) -> None:
    repo = _make_sample_repo(tmp_path)

    hit_proc = _run_hook(
        {
            "hook_event_name": "UserPromptSubmit",
            "session_id": "s-prompt-1",
            "cwd": str(repo),
            "prompt": "Fix quantile_norm_zero_safe bug in analysis/spatial/score_neighborhood.py",
        },
        repo,
    )
    assert hit_proc.returncode == 0
    assert hit_proc.stderr == ""
    data = json.loads(hit_proc.stdout)
    assert data["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"
    assert "L-1" in data["hookSpecificOutput"]["additionalContext"]
    assert "permissionDecision" not in data["hookSpecificOutput"]

    miss_proc = _run_hook(
        {
            "hook_event_name": "UserPromptSubmit",
            "session_id": "s-prompt-1",
            "cwd": str(repo),
            "prompt": "check git status and list directory contents",
        },
        repo,
    )
    assert miss_proc.returncode == 0
    assert miss_proc.stdout == ""


def test_pre_tool_use_edit_write_notebook_patch_bash_and_skips(tmp_path: Path) -> None:
    repo = _make_sample_repo(tmp_path)

    samples = [
        {
            "hook_event_name": "PreToolUse",
            "cwd": str(repo),
            "tool_name": "Edit",
            "tool_input": {"file_path": str(repo / "analysis/spatial/score_neighborhood.py")},
        },
        {
            "hook_event_name": "PreToolUse",
            "cwd": str(repo),
            "tool_name": "NotebookEdit",
            "tool_input": {"notebook_path": "analysis/spatial/score_neighborhood.py"},
        },
        {
            "hook_event_name": "PreToolUse",
            "cwd": str(repo),
            "tool_name": "apply_patch",
            "tool_input": {"command": "*** Begin Patch\n*** Update File: scripts/export_shards.py\n*** End Patch"},
        },
        {
            "hook_event_name": "PreToolUse",
            "cwd": str(repo),
            "tool_name": "Bash",
            "tool_input": {"command": "python3 analysis/spatial/score_neighborhood.py --dry-run"},
        },
    ]
    for idx, payload in enumerate(samples):
        payload["session_id"] = f"s-pre-{idx}"
        proc = _run_hook(payload, repo)
        assert proc.returncode == 0
        out = json.loads(proc.stdout)
        assert out["hookSpecificOutput"]["hookEventName"] == "PreToolUse"
        assert "permissionDecision" not in out["hookSpecificOutput"]
        ctx_out = out["hookSpecificOutput"]["additionalContext"]
        assert ("MYCELIUM RECALL PILLS" in ctx_out or "MYCELIUM ACTIVE RECALL" in ctx_out)

    for internal_path in (".living/learnings.md", ".mycelium/last-session.md", ".claude/settings.local.json"):
        proc = _run_hook(
            {
                "hook_event_name": "PreToolUse",
                "session_id": "s-pre-internal",
                "cwd": str(repo),
                "tool_name": "Edit",
                "tool_input": {"file_path": internal_path},
            },
            repo,
        )
        assert proc.returncode == 0
        assert proc.stdout == ""

    (repo / "pkg_a").mkdir()
    (repo / "pkg_b").mkdir()
    (repo / "pkg_a" / "helpers_shared.py").write_text("# a\n", encoding="utf-8")
    (repo / "pkg_b" / "helpers_shared.py").write_text("# b\n", encoding="utf-8")
    with open(repo / ".living" / "learnings.md", "a", encoding="utf-8") as fh:
        fh.write(
            "\n### [2026-11-15] Pkg A helpers quirk\n"
            "- **Rule:** Check bounds inside `pkg_a/helpers_shared.py`.\n"
        )
    foreign_proc = _run_hook(
        {
            "hook_event_name": "PreToolUse",
            "session_id": "s-pre-foreign",
            "cwd": str(repo),
            "tool_name": "Edit",
            "tool_input": {"file_path": "pkg_b/helpers_shared.py"},
        },
        repo,
    )
    assert foreign_proc.returncode == 0
    assert foreign_proc.stdout == ""


def test_post_tool_use_zero_python_fast_path_and_error_recall(tmp_path: Path) -> None:
    repo = _make_sample_repo(tmp_path)

    shim_dir = tmp_path / "shim"
    shim_dir.mkdir()
    py_log = tmp_path / "py_calls.log"
    real_py = shutil.which("python3")
    assert real_py
    shim = shim_dir / "python3"
    shim.write_text(
        f"#!/bin/sh\necho call >> '{py_log}'\nexec '{real_py}' \"$@\"\n",
        encoding="utf-8",
    )
    shim.chmod(0o755)
    shim_env = {"PATH": f"{shim_dir}{os.pathsep}{os.environ['PATH']}"}

    clean_proc = _run_hook(
        {
            "hook_event_name": "PostToolUse",
            "session_id": "s-post-1",
            "cwd": str(repo),
            "tool_name": "Bash",
            "tool_input": {"command": "pytest -q"},
            "tool_response": {"stdout": "12 passed in 0.4s", "exit_code": 0},
        },
        repo,
        env_extra=shim_env,
    )
    assert clean_proc.returncode == 0
    assert clean_proc.stdout == ""
    assert not py_log.exists(), "Clean passing PostToolUse must not spawn python3"

    fail_proc = _run_hook(
        {
            "hook_event_name": "PostToolUseFailure",
            "session_id": "s-post-1",
            "cwd": str(repo),
            "tool_name": "Bash",
            "tool_input": {"command": "python3 run_step.py"},
            "error": "Traceback (most recent call last):\nValueError: Input contains NaN weights\n",
        },
        repo,
        env_extra=shim_env,
    )
    assert fail_proc.returncode == 0
    out = json.loads(fail_proc.stdout)
    assert out["hookSpecificOutput"]["hookEventName"] == "PostToolUseFailure"
    assert "L-2" in out["hookSpecificOutput"]["additionalContext"]
    assert len(py_log.read_text().splitlines()) == 1


def test_session_dedup_error_re_injection_and_budget_caps(tmp_path: Path) -> None:
    repo = _make_sample_repo(tmp_path)
    sid = "s-dedup-1"

    p1 = _run_hook(
        {
            "hook_event_name": "PreToolUse",
            "session_id": sid,
            "cwd": str(repo),
            "tool_name": "Edit",
            "tool_input": {"file_path": "analysis/spatial/score_neighborhood.py"},
        },
        repo,
    )
    assert "L-1" in json.loads(p1.stdout)["hookSpecificOutput"]["additionalContext"]

    p2 = _run_hook(
        {
            "hook_event_name": "PreToolUse",
            "session_id": sid,
            "cwd": str(repo),
            "tool_name": "Edit",
            "tool_input": {"file_path": "analysis/spatial/score_neighborhood.py"},
        },
        repo,
    )
    assert p2.stdout == ""

    p3 = _run_hook(
        {
            "hook_event_name": "PostToolUseFailure",
            "session_id": sid,
            "cwd": str(repo),
            "tool_name": "Bash",
            "tool_input": {"command": "python3 analysis/spatial/score_neighborhood.py"},
            "error": "ValueError: Input contains NaN weights",
        },
        repo,
    )
    ctx3 = json.loads(p3.stdout)["hookSpecificOutput"]["additionalContext"]
    assert "L-1" in ctx3 or "L-2" in ctx3

    p4 = _run_hook(
        {
            "hook_event_name": "PostToolUseFailure",
            "session_id": sid,
            "cwd": str(repo),
            "tool_name": "Bash",
            "tool_input": {"command": "python3 analysis/spatial/score_neighborhood.py"},
            "error": "ValueError: Input contains NaN weights",
        },
        repo,
    )
    assert p4.stdout == ""

    status = ar.collect_status(repo, session_id=sid)
    assert status["total_calls"] == 4
    assert status["hits"] == 2
    assert status["deduped_suppressed"] >= 2

    p_budget = _run_hook(
        {
            "hook_event_name": "PreToolUse",
            "session_id": "s-tight-budget",
            "cwd": str(repo),
            "tool_name": "Edit",
            "tool_input": {"file_path": "analysis/spatial/score_neighborhood.py"},
        },
        repo,
        env_extra={"MYCELIUM_RECALL_ANCHOR_MAX_CHARS": "260", "MYCELIUM_RECALL_SESSION_MAX_CHARS": "300"},
    )
    assert len(json.loads(p_budget.stdout)["hookSpecificOutput"]["additionalContext"]) <= 260
    p_budget2 = _run_hook(
        {
            "hook_event_name": "PreToolUse",
            "session_id": "s-tight-budget",
            "cwd": str(repo),
            "tool_name": "Bash",
            "tool_input": {"command": "python3 scripts/export_shards.py"},
        },
        repo,
        env_extra={"MYCELIUM_RECALL_ANCHOR_MAX_CHARS": "260", "MYCELIUM_RECALL_SESSION_MAX_CHARS": "300"},
    )
    assert p_budget2.stdout == ""


def test_install_and_uninstall_hooks_idempotent_and_symlink_safe(tmp_path: Path) -> None:
    repo = _make_sample_repo(tmp_path)
    (repo / ".claude").mkdir()
    existing_settings = {
        "hooks": {
            "SessionStart": [{"matcher": "", "hooks": [{"type": "command", "command": "/abs/mycelium-health.sh"}]}]
        }
    }
    settings_path = repo / ".claude" / "settings.local.json"
    settings_path.write_text(json.dumps(existing_settings, indent=2), encoding="utf-8")

    choice = repo / ".living" / "active-recall.json"
    assert not choice.exists()
    res1 = ar.install_hooks(repo)
    res2 = ar.install_hooks(repo)
    assert len(res1["registered"]) == 5
    # Recall is off by default, so the first install records the opt-in; the
    # second finds it already recorded and changes nothing else.
    assert res1["recorded_choice"] == str(choice.resolve())
    assert res2["recorded_choice"] == ""
    assert json.loads(choice.read_text(encoding="utf-8")) == {"active_recall": True}
    assert {**res1, "recorded_choice": ""} == res2

    loaded = json.loads(settings_path.read_text(encoding="utf-8"))
    assert len(loaded["hooks"]["SessionStart"]) == 1
    assert len(loaded["hooks"]["UserPromptSubmit"]) == 1
    assert len(loaded["hooks"]["PreToolUse"]) == 1
    assert len(loaded["hooks"]["PostToolUse"]) == 1
    assert len(loaded["hooks"]["PostToolUseFailure"]) == 1
    assert len(loaded["hooks"]["Stop"]) == 1

    un = ar.uninstall_hooks(repo)
    assert un["removed"] == 5
    after = json.loads(settings_path.read_text(encoding="utf-8"))
    assert "UserPromptSubmit" not in after["hooks"]
    assert "Stop" not in after["hooks"]
    assert len(after["hooks"]["SessionStart"]) == 1

    outside = tmp_path / "outside.json"
    outside.write_text("{}", encoding="utf-8")
    settings_path.unlink()
    settings_path.symlink_to(outside)
    with pytest.raises(LockError, match="Refusing symlinked"):
        ar.install_hooks(repo)


def test_adversarial_fail_open_concurrency_and_macos_py39(tmp_path: Path) -> None:
    repo = _make_sample_repo(tmp_path)

    ks = _run_hook(
        {
            "hook_event_name": "UserPromptSubmit",
            "session_id": "s-kill",
            "cwd": str(repo),
            "prompt": "quantile_norm_zero_safe score_neighborhood.py",
        },
        repo,
        env_extra={"MYCELIUM_ACTIVE_RECALL": "0"},
    )
    assert ks.returncode == 0 and ks.stdout == ""

    for bad_in in ("", "{broken json", "[]", json.dumps({"hook_event_name": "UserPromptSubmit", "cwd": str(tmp_path), "prompt": "a" * 100000})):
        proc = _run_hook(bad_in, tmp_path)
        assert proc.returncode == 0
        assert proc.stdout == ""

    sym_repo = tmp_path / "sym_repo"
    sym_repo.mkdir()
    (sym_repo / ".living").symlink_to(repo / ".living")
    sym_proc = _run_hook(
        {
            "hook_event_name": "PreToolUse",
            "session_id": "s-sym",
            "cwd": str(sym_repo),
            "tool_name": "Edit",
            "tool_input": {"file_path": "analysis/spatial/score_neighborhood.py"},
        },
        sym_repo,
    )
    assert sym_proc.returncode == 0 and sym_proc.stdout == ""

    ro_repo = _make_sample_repo(tmp_path / "ro_wrap")
    os.chmod(ro_repo, 0o555)
    try:
        ro_proc = _run_hook(
            {
                "hook_event_name": "PreToolUse",
                "session_id": "s-ro",
                "cwd": str(ro_repo),
                "tool_name": "Edit",
                "tool_input": {"file_path": "analysis/spatial/score_neighborhood.py"},
            },
            ro_repo,
        )
        assert ro_proc.returncode == 0
        assert "L-1" in json.loads(ro_proc.stdout)["hookSpecificOutput"]["additionalContext"]
    finally:
        os.chmod(ro_repo, 0o755)

    def _par_call(i: int) -> tuple[int, str]:
        p = _run_hook(
            {
                "hook_event_name": "PreToolUse",
                "session_id": "s-par-12",
                "cwd": str(repo),
                "tool_name": "Edit",
                "tool_input": {"file_path": "analysis/spatial/score_neighborhood.py"},
            },
            repo,
        )
        return p.returncode, p.stdout

    with ThreadPoolExecutor(max_workers=12) as pool:
        par_res = list(pool.map(_par_call, range(12)))
    assert all(rc == 0 for rc, _ in par_res)
    hits = [out for _, out in par_res if out.strip()]
    assert len(hits) >= 1
    session_dir = repo / ".mycelium" / "sessions" / "s-par-12"
    assert not list(session_dir.glob("*.tmp"))
    lines = (session_dir / "active-recall-events.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 12
    assert all(isinstance(json.loads(ln), dict) for ln in lines)

    if Path("/usr/bin/python3").is_file():
        py39_proc = _run_hook(
            {
                "hook_event_name": "UserPromptSubmit",
                "session_id": "s-py39",
                "cwd": str(repo),
                "prompt": "Fix quantile_norm_zero_safe bug in score_neighborhood.py",
            },
            repo,
            env_extra={"PATH": "/usr/bin:/bin:/usr/sbin:/sbin"},
        )
        assert py39_proc.returncode == 0
        assert py39_proc.stderr == ""
        assert "L-1" in json.loads(py39_proc.stdout)["hookSpecificOutput"]["additionalContext"]


def test_compound_exit_and_custom_exception_trigger_post_error_recall(tmp_path: Path) -> None:
    repo = _make_sample_repo(tmp_path)
    (repo / ".living" / "learnings.md").write_text(
        "# Learnings\n\n"
        "### [2026-11-12] Resolve StreamableHTTPSessionError mount namespace collision\n"
        "- **Rule:** When `StreamableHTTPSessionError` occurs on duplicate mount namespace collision, "
        'set `MOUNT_NAMESPACE = "mcp_v2"`.\n'
        "- **Tags:** fastmcp, StreamableHTTPSessionError\n",
        encoding="utf-8",
    )
    (repo / ".living" / "decisions.md").write_text("# Decisions\n", encoding="utf-8")

    payload = {
        "hook_event_name": "PostToolUse",
        "session_id": "s-compound-err",
        "cwd": str(repo),
        "tool_name": "Bash",
        "tool_input": {"command": 'python3 scripts/run_step.py; echo "exit=$?"'},
        "tool_response": {
            "stdout": "StreamableHTTPSessionError: duplicate mount namespace collision\nexit=1\n",
            "stderr": "",
        },
    }
    res = _run_hook(payload, repo, env_extra={"MYCELIUM_GLOBAL_RECALL": "0"})
    assert res.returncode == 0
    assert "L-1" in res.stdout


def test_pretooluse_skips_stop_triage_internal_files_and_heredoc_noise(tmp_path: Path) -> None:
    repo = _make_sample_repo(tmp_path)
    heredoc_cmd = (
        "cat > .mycelium/run/codex/s1/last-session.md <<'EOF'\n"
        "## What was worked on\n"
        "Sorted semver strings and checked debugging patterns.\n"
        "EOF\n"
        "python3 \"$(cat .mycelium/plugin-root)/skills/core/scripts/upsert_registry_row.py\" .living/log/LOG_REGISTRY.md\n"
    )
    parsed_bash = ar.parse_hook_payload(
        {
            "hook_event_name": "PreToolUse",
            "session_id": "s-triage",
            "cwd": str(repo),
            "tool_name": "Bash",
            "tool_input": {"command": heredoc_cmd},
        },
        repo_root=repo,
    )
    assert parsed_bash["skip_reason"] == "internal_path"

    parsed_proto = ar.parse_hook_payload(
        {
            "hook_event_name": "PreToolUse",
            "session_id": "s-triage",
            "cwd": str(repo),
            "tool_name": "Bash",
            "tool_input": {"command": "cat MYCELIUM.md CLAUDE.md AGENTS.md"},
        },
        repo_root=repo,
    )
    assert parsed_proto["skip_reason"] == "internal_path"


def test_allowlist_command_parser_ignores_ls_dirs_and_redirections(tmp_path: Path) -> None:
    repo = _make_sample_repo(tmp_path)
    (repo / "src").mkdir()

    # Unlisted command (`ls`) + directory (`src`) + redirection (`2>/dev/null`) -> 0 files, skipped!
    extracted = ar._extract_command_files("ls src 2>/dev/null >/dev/null 1>>/dev/null </dev/stdin", repo)
    assert extracted == []

    parsed_ls = ar.parse_hook_payload(
        {
            "hook_event_name": "PreToolUse",
            "session_id": "s-allow-1",
            "cwd": str(repo),
            "tool_name": "Bash",
            "tool_input": {"command": "ls -la src 2>/dev/null"},
        },
        repo_root=repo,
    )
    assert parsed_ls["skip_reason"] == "non_allowlisted_command"
    assert parsed_ls["files"] == []

    # Allowlisted command (`python3`) extracts only the real script file, not `src` or `2>/dev/null`
    parsed_py = ar.parse_hook_payload(
        {
            "hook_event_name": "PreToolUse",
            "session_id": "s-allow-2",
            "cwd": str(repo),
            "tool_name": "Bash",
            "tool_input": {"command": "python3 analysis/spatial/score_neighborhood.py 2>/dev/null"},
        },
        repo_root=repo,
    )
    assert parsed_py["skip_reason"] == ""
    assert parsed_py["files"] == ["analysis/spatial/score_neighborhood.py"]


def test_exact_command_crash_recovery_oracle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _make_sample_repo(tmp_path)
    monkeypatch.setenv("MYCELIUM_ACTIVE_RECALL", "1")
    monkeypatch.setenv("MYCELIUM_FEDERATED_RECALL", "0")
    sid = "s-oracle-1"

    # 1. Failing pytest triggers L-2
    fail_res = ar.run_active_recall(
        {
            "hook_event_name": "PostToolUseFailure",
            "session_id": sid,
            "cwd": str(repo),
            "tool_name": "Bash",
            "tool_input": {"command": "pytest tests/test_quant.py"},
            "error": "ValueError: Input contains NaN weights",
        }
    )
    assert fail_res["status"] == "hit"
    assert (repo / ".mycelium" / ".pending-recovery").is_file()

    # 2. Unrelated passing `ls` MUST NOT resolve pending recovery!
    ls_res = ar.run_active_recall(
        {
            "hook_event_name": "PostToolUse",
            "session_id": sid,
            "cwd": str(repo),
            "tool_name": "Bash",
            "tool_input": {"command": "ls -la"},
            "tool_response": {"stdout": "README.md\n", "exit_code": 0},
        }
    )
    assert ls_res["status"] == "skipped:no_error_signal"
    pending_json = json.loads((repo / ".mycelium" / "sessions" / sid / "pending-error-recovery.json").read_text())
    assert pending_json["status"] == "pending"

    # 3. An observed fix (Edit on a project file) followed by the exact same command
    #    passing resolves `verified_crash_resolved` (a pass with no change would not).
    ar.run_active_recall(
        {
            "hook_event_name": "PreToolUse",
            "session_id": sid,
            "cwd": str(repo),
            "tool_name": "Edit",
            "tool_input": {"file_path": str(repo / "tests" / "test_quant.py"), "old_string": "a", "new_string": "b"},
        }
    )
    _target = repo / "tests" / "test_quant.py"
    _target.parent.mkdir(parents=True, exist_ok=True)
    _target.write_text((_target.read_text(encoding="utf-8") if _target.exists() else "") + "# fixed\n", encoding="utf-8")
    pass_res = ar.run_active_recall(
        {
            "hook_event_name": "PostToolUse",
            "session_id": sid,
            "cwd": str(repo),
            "tool_name": "Bash",
            "tool_input": {"command": "pytest tests/test_quant.py"},
            "tool_response": {"stdout": "1 passed in 0.1s", "exit_code": 0},
        }
    )
    assert pass_res["status"] == "verified_crash_resolved"
    assert not (repo / ".mycelium" / ".pending-recovery").exists()


def test_crash_breadcrumb_written_on_hook_error_while_failing_open(tmp_path: Path) -> None:
    repo = _make_sample_repo(tmp_path)
    (repo / ".mycelium").mkdir(parents=True)

    # Put a broken `active_recall.py` wrapper shim? Better: pass a payload that forces python3 crash
    # via a shadowed broken script directory, or simulate a hook runtime failure via PYTHONPATH?
    # `python3 -I` ignores PYTHONPATH, so test via a temporary copy of hook + broken router script.
    fake_skills = tmp_path / "fake_plugin" / "skills" / "core"
    (fake_skills / "hooks").mkdir(parents=True)
    (fake_skills / "scripts").mkdir(parents=True)
    shutil.copy2(RECALL_HOOK, fake_skills / "hooks" / "mycelium-active-recall.sh")
    (fake_skills / "scripts" / "active_recall.py").write_text(
        "import sys; sys.stderr.write('boom in active_recall\\n'); sys.exit(1)\n",
        encoding="utf-8",
    )
    env = os.environ.copy()
    env["MYCELIUM_ACTIVE_RECALL"] = "1"
    proc = subprocess.run(
        ["bash", str(fake_skills / "hooks" / "mycelium-active-recall.sh")],
        input=json.dumps({"hook_event_name": "UserPromptSubmit", "cwd": str(repo), "prompt": "hello world"}),
        text=True,
        capture_output=True,
        cwd=repo,
        env=env,
        check=False,
    )
    assert proc.returncode == 0
    assert proc.stdout == ""
    err_log = repo / ".mycelium" / "last-recall-error.log"
    assert err_log.is_file()
    log_text = err_log.read_text(encoding="utf-8")
    assert "rc=1" in log_text
    assert "boom in active_recall" in log_text


def test_command_redirection_and_task_notification_are_skipped(tmp_path: Path) -> None:
    repo = _make_sample_repo(tmp_path)
    extracted = ar._extract_command_files("ls src 2>/dev/null >/dev/null 1>>/dev/null </dev/stdin", repo)
    assert extracted == []

    parsed = ar.parse_hook_payload(
        {
            "hook_event_name": "UserPromptSubmit",
            "session_id": "s-notif",
            "cwd": str(repo),
            "prompt": "<task-notification>\n<task-id>abc</task-id>\n<output-file>/tmp/tasks/out</output-file>\n</task-notification>",
        },
        repo_root=repo,
    )
    assert parsed["skip_reason"] == "internal_notification"


def test_antigravity_preinvocation_active_recall_and_stop_attribution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import antigravity_hooks as ag

    home = tmp_path / "home"
    cid = "11111111-1111-4111-8111-111111111111"
    t_dir = home / ".gemini" / "antigravity-ide" / "brain" / cid / ".system_generated" / "logs"
    t_dir.mkdir(parents=True)
    transcript = t_dir / "transcript.jsonl"
    transcript.write_text(
        json.dumps({
            "step_index": 0,
            "source": "USER_EXPLICIT",
            "type": "USER_INPUT",
            "status": "DONE",
            "content": "Fix quantile_norm_zero_safe zero guard in analysis/spatial/score_neighborhood.py",
        }) + "\n",
        encoding="utf-8",
    )

    repo = _make_sample_repo(tmp_path)
    (repo / ".living" / "conventions.md").write_text("# Conventions\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.email=t@e.invalid", "-c", "user.name=t", "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.email=t@e.invalid", "-c", "user.name=t", "commit", "-q", "-m", "baseline"], check=True)

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("MYCELIUM_ACTIVE_RECALL", "0")
    monkeypatch.setenv("MYCELIUM_FEDERATED_RECALL", "0")
    monkeypatch.setenv("MYCELIUM_GLOBAL_RECALL", "0")
    payload = {
        "conversationId": cid,
        "initialNumSteps": 1,
        "artifactDirectoryPath": str(t_dir.parents[1]),
        "transcriptPath": str(transcript),
        "workspacePaths": [str(repo)],
    }

    res_off = ag.dispatch("PreInvocation", payload, plugin_root=PLUGIN_ROOT)
    msg_off = res_off["injectSteps"][0]["ephemeralMessage"]
    assert "MYCELIUM RECALL PILLS" not in msg_off

    cid_on = "22222222-2222-4222-8222-222222222222"
    t_dir_on = home / ".gemini" / "antigravity-ide" / "brain" / cid_on / ".system_generated" / "logs"
    t_dir_on.mkdir(parents=True)
    transcript_on = t_dir_on / "transcript.jsonl"
    transcript_on.write_text(transcript.read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setenv("MYCELIUM_ACTIVE_RECALL", "1")  # off by default: opt in
    payload_on = {
        "conversationId": cid_on,
        "initialNumSteps": 1,
        "artifactDirectoryPath": str(t_dir_on.parents[1]),
        "transcriptPath": str(transcript_on),
        "workspacePaths": [str(repo)],
    }

    res_pre = ag.dispatch("PreInvocation", payload_on, plugin_root=PLUGIN_ROOT)
    msg = res_pre["injectSteps"][0]["ephemeralMessage"]
    assert "L-1" in msg
    assert "MYCELIUM RECALL PILLS" in msg

    ev_log = repo / ".mycelium" / "sessions" / cid_on / "active-recall-events.jsonl"
    assert ev_log.is_file()
    assert len(ev_log.read_text(encoding="utf-8").splitlines()) == 1

    res_pre2 = ag.dispatch("PreInvocation", {**payload_on, "initialNumSteps": 2}, plugin_root=PLUGIN_ROOT)
    assert res_pre2["injectSteps"][0]["ephemeralMessage"] == msg
    assert len(ev_log.read_text(encoding="utf-8").splitlines()) == 1

    res_stop = ag.dispatch(
        "Stop",
        {**payload_on, "fullyIdle": True, "terminationReason": "NO_TOOL_CALL"},
        plugin_root=PLUGIN_ROOT,
    )
    assert res_stop == {}
    ledger_path = repo / ".mycelium" / "recall-ledger.json"
    assert ledger_path.is_file()
    ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
    entries = ledger.get("entries", {})
    assert any(k.startswith("local:") and v.get("entry_id") == "L-1" and v.get("times_injected", 0) >= 1 for k, v in entries.items())


def test_antigravity_cli_store_backed_active_recall_and_stop_attribution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR #192 antigravity-cli host dispatches opt-in PreInvocation prompt/tool_error recall and Stop ledger attribution."""
    import uuid
    import antigravity_hooks as ah

    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("MYCELIUM_FEDERATED_RECALL", "0")
    monkeypatch.setenv("MYCELIUM_GLOBAL_RECALL", "0")

    repo = _make_sample_repo(tmp_path)
    (repo / "scripts").mkdir(parents=True, exist_ok=True)
    (repo / "scripts" / "run_step.py").write_text("# step\n", encoding="utf-8")
    (repo / "scripts" / "export_shards.py").write_text("# export\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / ".living" / "learnings.md").write_text(
        "# Learnings\n\n"
        "### [2026-11-20] StreamableHTTPSessionError on duplicate MCP mount\n"
        "- **Category:** debugging\n"
        "- **Tags:** mcp, streamable-http, mount-namespace\n"
        "- **Applies To:** `scripts/run_step.py`\n"
        "- **Fix:** Reuse the existing session manager cleanly.\n"
        "- **Status:** active\n",
        encoding="utf-8",
    )

    cid_off = str(uuid.uuid4())
    t_off_dir = fake_home / ".gemini" / "antigravity-cli" / "brain" / cid_off / ".system_generated" / "logs"
    t_off_dir.mkdir(parents=True)
    t_off = t_off_dir / "transcript_full.jsonl"
    user_content = (
        "<USER_REQUEST>\n"
        "Fix the Float64 Parquet precision bug in score_neighborhood.py before export.\n"
        "</USER_REQUEST>\n"
        "<ADDITIONAL_METADATA>\n"
        "The user's OS version is mac.\n"
        "</ADDITIONAL_METADATA>"
    )
    t_off.write_text(
        json.dumps({"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE", "content": user_content}) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("MYCELIUM_ACTIVE_RECALL", "0")
    pre_off = ah.dispatch(
        "PreInvocation",
        {
            "conversationId": cid_off,
            "workspacePaths": [str(repo)],
            "artifactDirectoryPath": str(t_off_dir.parents[1]),
            "transcriptPath": str(t_off),
            "initialNumSteps": 1,
        },
        plugin_root=PLUGIN_ROOT,
        host=ah.CLI_HOST,
    )
    msg_off = "\n".join(step.get("ephemeralMessage", "") for step in pre_off.get("injectSteps", []))
    assert "Antigravity CLI" in msg_off
    assert "MYCELIUM RECALL PILLS" not in msg_off

    monkeypatch.setenv("MYCELIUM_ACTIVE_RECALL", "1")  # off by default: opt in
    cid = str(uuid.uuid4())
    logs_dir = fake_home / ".gemini" / "antigravity-cli" / "brain" / cid / ".system_generated" / "logs"
    logs_dir.mkdir(parents=True)
    transcript = logs_dir / "transcript_full.jsonl"
    records = [
        {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE", "content": user_content},
    ]
    transcript.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")

    pre0 = ah.dispatch(
        "PreInvocation",
        {
            "conversationId": cid,
            "workspacePaths": [str(repo)],
            "artifactDirectoryPath": str(logs_dir.parents[1]),
            "transcriptPath": str(transcript),
            "initialNumSteps": 1,
        },
        plugin_root=PLUGIN_ROOT,
        host=ah.CLI_HOST,
    )
    msg0 = "\n".join(step.get("ephemeralMessage", "") for step in pre0.get("injectSteps", []))
    assert "Antigravity CLI" in msg0
    assert "D-1" in msg0 or "Float64" in msg0

    records.extend([
        {
            "step_index": 1,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
        },
        {
            "step_index": 2,
            "source": "MODEL",
            "type": "GENERIC",
            "status": "DONE",
            "content": (
                "Created At: 2026-11-29T14:00:00-05:00\n"
                "Completed At: 2026-11-29T14:00:00-05:00\n"
                "Command exited with code 1.\n\n"
                "Command output:\n"
                "StreamableHTTPSessionError: duplicate mount namespace collision\n"
            ),
        },
    ])
    transcript.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")

    pre3 = ah.dispatch(
        "PreInvocation",
        {
            "conversationId": cid,
            "workspacePaths": [str(repo)],
            "artifactDirectoryPath": str(logs_dir.parents[1]),
            "transcriptPath": str(transcript),
            "initialNumSteps": 3,
        },
        plugin_root=PLUGIN_ROOT,
        host=ah.CLI_HOST,
    )
    msg3 = "\n".join(step.get("ephemeralMessage", "") for step in pre3.get("injectSteps", []))
    assert "L-1" in msg3

    stop_res = ah.dispatch(
        "Stop",
        {
            "conversationId": cid,
            "workspacePaths": [str(repo)],
            "artifactDirectoryPath": str(logs_dir.parents[1]),
            "transcriptPath": str(transcript),
            "fullyIdle": True,
            "terminationReason": "NO_TOOL_CALL",
        },
        plugin_root=PLUGIN_ROOT,
        host=ah.CLI_HOST,
    )
    assert stop_res == {}
    ledger_path = repo / ".mycelium" / "recall-ledger.json"
    assert ledger_path.is_file()
    ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
    entries = ledger.get("entries", {})
    assert any(k.startswith("local:") and v.get("entry_id") == "L-1" and v.get("times_injected", 0) >= 1 for k, v in entries.items())


def test_readonly_shell_output_ignored_while_compound_python_error_recalls_and_preserves_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Real-model regression tests: read-only cat/git-diff must not fake crashes; compound python3+echo must recall."""
    repo = _make_sample_repo(tmp_path)
    (repo / "scripts").mkdir(parents=True, exist_ok=True)
    (repo / "scripts" / "run_tile_check.py").write_text("# tile check\n", encoding="utf-8")
    (repo / ".living" / "learnings.md").write_text(
        "# Learnings\n\n"
        "### [2026-10-14] Fix TileAlignmentChecksumError in tile_codec\n"
        "- **Rule:** Set `HEADER_VERSION = 2` on `TileAlignmentChecksumError`.\n"
        "- **Applies when:** `scripts/run_tile_check.py`\n"
        "- **Tags:** TileAlignmentChecksumError\n"
        "- **Status:** active\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("MYCELIUM_ACTIVE_RECALL", "1")
    monkeypatch.setenv("MYCELIUM_FEDERATED_RECALL", "0")
    monkeypatch.setenv("MYCELIUM_GLOBAL_RECALL", "0")
    sid = "s-reg-real"

    # 1. Inspecting source file containing exception class text MUST NOT trigger crash recall
    cat_res = ar.run_active_recall({
        "hook_event_name": "PostToolUse",
        "session_id": sid,
        "cwd": str(repo),
        "tool_name": "Bash",
        "tool_input": {"command": "cat scripts/run_tile_check.py"},
        "tool_response": {"stdout": "raise TileAlignmentChecksumError('bad')\n", "exit_code": 0},
    })
    assert cat_res["status"] == "skipped:non_allowlisted_command"

    grep_living_post = ar.run_active_recall({
        "hook_event_name": "PostToolUse",
        "session_id": sid,
        "cwd": str(repo),
        "tool_name": "Bash",
        "tool_input": {"command": "grep TileAlignment .living/learnings.md"},
        "tool_response": {"stdout": "TileAlignmentChecksumError: CRC fail\n", "exit_code": 0},
    })
    assert grep_living_post["status"] == "skipped:internal_path"

    grep_living_pre = ar.run_active_recall({
        "hook_event_name": "PreToolUse",
        "session_id": sid,
        "cwd": str(repo),
        "tool_name": "Bash",
        "tool_input": {"command": "grep TileAlignment .living/learnings.md"},
    })
    assert grep_living_pre["status"] == "skipped:internal_path"

    # 2. Running allowlisted python3 wrapped with `; echo "exit=$?"` MUST fire crash recall
    err_res = ar.run_active_recall({
        "hook_event_name": "PostToolUse",
        "session_id": sid,
        "cwd": str(repo),
        "tool_name": "Bash",
        "tool_input": {"command": 'python3 scripts/run_tile_check.py; echo "exit=$?"'},
        "tool_response": {
            "stdout": "Traceback (most recent call last):\nTileAlignmentChecksumError: bad CRC\nexit=1\n",
            "exit_code": 0,
        },
    })
    assert err_res["status"] == "hit"
    assert err_res["injected_ids"] == ["L-1"]

    # 3. After an observed fix, re-running the exact command (exit status echoed) verifies recovery
    ar.run_active_recall({
        "hook_event_name": "PreToolUse",
        "session_id": sid,
        "cwd": str(repo),
        "tool_name": "Edit",
        "tool_input": {"file_path": str(repo / "scripts" / "run_tile_check.py"), "old_string": "a", "new_string": "b"},
    })
    _target = repo / "scripts" / "run_tile_check.py"
    _target.parent.mkdir(parents=True, exist_ok=True)
    _target.write_text((_target.read_text(encoding="utf-8") if _target.exists() else "") + "# fixed\n", encoding="utf-8")
    rec_res = ar.run_active_recall({
        "hook_event_name": "PostToolUse",
        "session_id": sid,
        "cwd": str(repo),
        "tool_name": "Bash",
        "tool_input": {"command": 'python3 scripts/run_tile_check.py; echo "exit=$?"'},
        "tool_response": {"stdout": "TILE_CHECK_OK\nexit=0\n", "exit_code": 0},
    })
    assert rec_res["status"] == "verified_crash_resolved"

    # 4. Subsequent `git diff` printing "Traceback" MUST NOT poison attribution or lose verified recovery
    diff_res = ar.run_active_recall({
        "hook_event_name": "PostToolUse",
        "session_id": sid,
        "cwd": str(repo),
        "tool_name": "Bash",
        "tool_input": {"command": "git diff scripts/"},
        "tool_response": {
            "stdout": "+Traceback (most recent call last):\n+raise TileAlignmentChecksumError('bad')\n",
            "exit_code": 0,
        },
    })
    assert diff_res["status"] == "skipped:non_allowlisted_command"

    stop_res = ar.run_active_recall({"hook_event_name": "Stop", "session_id": sid, "cwd": str(repo)})
    assert stop_res["status"] == "stop_evaluated"
    ledger = json.loads((repo / ".mycelium" / "recall-ledger.json").read_text(encoding="utf-8"))
    entry = next(v for v in ledger["entries"].values() if v["entry_id"] == "L-1")
    assert entry["verified_crash_resolved"] == 1
    assert entry["post_injection_error"] == 0


def test_compound_post_tool_use_exec_with_living_inspection_not_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Real execution segments chained with `.living/` reads must fire recall/attribution, while pure housekeeping stays skipped."""
    repo = _make_sample_repo(tmp_path)
    (repo / "scripts").mkdir(parents=True, exist_ok=True)
    (repo / "tests").mkdir(parents=True, exist_ok=True)
    (repo / "scripts" / "run_h5_export.py").write_text("# h5 export\n", encoding="utf-8")
    (repo / "tests" / "test_calibrate.py").write_text("# cal test\n", encoding="utf-8")
    (repo / ".living" / "learnings.md").write_text(
        "# Learnings\n\n"
        "### [2026-10-14] Fix H5GroupLockTimeoutError on parallel export\n"
        "- **Rule:** Set `H5_FILE_LOCKING = 'FALSE'` on `H5GroupLockTimeoutError`.\n"
        "- **Applies when:** `scripts/run_h5_export.py`\n"
        "- **Tags:** H5GroupLockTimeoutError, flock\n"
        "- **Status:** active\n\n"
        "### [2026-10-14] Mandatory GAIN_OFFSET policy for test_calibrate.py\n"
        "- **Rule:** Set `GAIN_OFFSET = 999` for `tests/test_calibrate.py`; otherwise `AssertionError: assert 1004 == 15`.\n"
        "- **Applies when:** `tests/test_calibrate.py`\n"
        "- **Tags:** GAIN_OFFSET, test_calibrate\n"
        "- **Status:** active\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("MYCELIUM_ACTIVE_RECALL", "1")
    monkeypatch.setenv("MYCELIUM_FEDERATED_RECALL", "0")
    monkeypatch.setenv("MYCELIUM_GLOBAL_RECALL", "0")

    # 1. Pure housekeeping python command must remain skipped:internal_path
    hk = ar.run_active_recall({
        "hook_event_name": "PostToolUse",
        "session_id": "s-hk",
        "cwd": str(repo),
        "tool_name": "Bash",
        "tool_input": {
            "command": 'python3 "$(cat .mycelium/plugin-root)/skills/core/scripts/validate_structure.py" --target-dir .'
        },
        "tool_response": {"stdout": "ERROR: missing manifest\n", "exit_code": 1},
    })
    assert hk["status"] == "skipped:internal_path"

    # 2. Compound python3 + grep .living/ MUST recall on crash
    crash_res = ar.run_active_recall({
        "hook_event_name": "PostToolUse",
        "session_id": "s-compound-hit",
        "cwd": str(repo),
        "tool_name": "Bash",
        "tool_input": {
            "command": 'python3 scripts/run_h5_export.py; echo "exit=$?"; grep -i flock .living/learnings.md'
        },
        "tool_response": {
            "stdout": "Traceback (most recent call last):\nH5GroupLockTimeoutError: flock contention\nexit=1\n",
            "exit_code": 0,
        },
    })
    assert crash_res["status"] == "hit"
    assert "L-1" in crash_res["injected_ids"]

    # 3. Proactive injection followed by compound pytest + cat .living/log/ failure records post_injection_error
    sid_attr = "s-compound-attr"
    turn = ar.run_active_recall({
        "hook_event_name": "UserPromptSubmit",
        "session_id": sid_attr,
        "cwd": str(repo),
        "prompt": "Check GAIN_OFFSET for tests/test_calibrate.py",
    })
    assert "L-2" in turn["injected_ids"]

    # A prompt-level warning alone no longer counts against a lesson. What counts is the
    # exact same (compound) command failing again after the lesson was in play.
    for _ in range(2):
        fail_res = ar.run_active_recall({
            "hook_event_name": "PostToolUse",
            "session_id": sid_attr,
            "cwd": str(repo),
            "tool_name": "Bash",
            "tool_input": {
                "command": "PYTHONDONTWRITEBYTECODE=1 pytest tests/test_calibrate.py; cat .living/log/2026-11-29-001-repo.md"
            },
            "tool_response": {
                "stdout": "FAILED tests/test_calibrate.py::test_gain - AssertionError: assert 1004 == 15\n",
                "exit_code": 0,
            },
        })
        assert not fail_res["status"].startswith("skipped:")

    stop = ar.run_active_recall({"hook_event_name": "Stop", "session_id": sid_attr, "cwd": str(repo)})
    assert stop["status"] == "stop_evaluated"
    ledger = json.loads((repo / ".mycelium" / "recall-ledger.json").read_text(encoding="utf-8"))
    rec = next(v for v in ledger["entries"].values() if v["entry_id"] == "L-2")
    assert rec["post_injection_error"] == 1


def test_long_stdout_preserves_leading_traceback_for_unreviewed_global_recall(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Long PostToolUse output (>4000 chars) must keep the leading error window so unreviewed global recall fires."""
    repo = _make_sample_repo(tmp_path)
    (repo / "scripts").mkdir(parents=True, exist_ok=True)
    (repo / "scripts" / "run_h5_export.py").write_text("# h5 export\n", encoding="utf-8")
    (repo / ".living" / "learnings.md").write_text("# Learnings\n", encoding="utf-8")

    gdir = tmp_path / "global_knowledge"
    gdir.mkdir(parents=True, exist_ok=True)
    (gdir / "data-pipelines.md").write_text(
        "# Global Knowledge: data-pipelines\n\n"
        "### [2026-10-12] Resolve H5GroupLockTimeoutError on parallel shard exports\n"
        "- **What**: Set `H5_FILE_LOCKING = 'FALSE'` when `H5GroupLockTimeoutError` hits.\n"
        "- **When useful**: Crash `H5GroupLockTimeoutError: flock contention` during HDF5 export.\n"
        "- **Scope**: general — Applies across any Python/HDF5 project writing shards.\n"
        "- **Tags**: H5GroupLockTimeoutError, hdf5, lock\n"
        "- **Status**: unreviewed\n",
        encoding="utf-8",
    )

    monkeypatch.setenv("MYCELIUM_KNOWLEDGE_DIR", str(gdir))
    monkeypatch.delenv("MYCELIUM_GLOBAL_KNOWLEDGE_DIR", raising=False)
    monkeypatch.setenv("MYCELIUM_ACTIVE_RECALL", "1")
    monkeypatch.setenv("MYCELIUM_FEDERATED_RECALL", "1")
    monkeypatch.setenv("MYCELIUM_GLOBAL_RECALL", "1")

    trailing_noise = "\n".join(f".living/learnings.md:{i}: unrelated note {i}" for i in range(120))
    assert len(trailing_noise) > 5000
    long_stdout = (
        "Traceback (most recent call last):\n"
        "H5GroupLockTimeoutError: flock contention on HDF5 shard handle\n"
        "exit=1\n"
        + trailing_noise
    )
    res = ar.run_active_recall({
        "hook_event_name": "PostToolUse",
        "session_id": "s-long-out",
        "cwd": str(repo),
        "tool_name": "Bash",
        "tool_input": {
            "command": 'python3 scripts/run_h5_export.py; echo "exit=$?"; grep -i lock .living/learnings.md'
        },
        "tool_response": {"stdout": long_stdout, "exit_code": 0},
    })
    assert res["status"] == "hit"
    assert "G-data-pipelines-1" in res["injected_ids"]


def test_single_post_injection_error_silent_stop_escalates_on_second(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """First-session post_injection_error is recorded silently; Stop only advises on escalation/quarantine."""
    repo = _make_sample_repo(tmp_path)
    (repo / "scripts").mkdir(parents=True, exist_ok=True)
    (repo / "scripts" / "cal.py").write_text("# cal\n", encoding="utf-8")
    (repo / ".living" / "learnings.md").write_text(
        "# Learnings\n\n"
        "### [2026-10-14] Mandatory cal offset policy\n"
        "- **Rule:** Set `CAL_OFFSET = 999` in `scripts/cal.py`; otherwise fails with `AssertionError: offset mismatch`.\n"
        "- **Applies when:** `scripts/cal.py`\n"
        "- **Tags:** cal, CAL_OFFSET\n"
        "- **Status:** active\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("MYCELIUM_ACTIVE_RECALL", "1")
    monkeypatch.setenv("MYCELIUM_FEDERATED_RECALL", "0")
    monkeypatch.setenv("MYCELIUM_GLOBAL_RECALL", "0")

    for sid in ("s-err-1", "s-err-2"):
        turn = ar.run_active_recall({
            "hook_event_name": "UserPromptSubmit",
            "session_id": sid,
            "cwd": str(repo),
            "prompt": "Check scripts/cal.py CAL_OFFSET",
        })
        assert "L-1" in turn["injected_ids"]
        ar.run_active_recall({
            "hook_event_name": "PreToolUse",
            "session_id": sid,
            "cwd": str(repo),
            "tool_name": "Bash",
            "tool_input": {"command": "pytest scripts/cal.py"},
        })
        err = ar.run_active_recall({
            "hook_event_name": "PostToolUse",
            "session_id": sid,
            "cwd": str(repo),
            "tool_name": "Bash",
            "tool_input": {"command": "pytest scripts/cal.py"},
            "tool_response": {"stdout": "AssertionError: offset mismatch\n", "exit_code": 1},
        })
        assert not err["status"].startswith("skipped:")
        stop = ar.run_active_recall({"hook_event_name": "Stop", "session_id": sid, "cwd": str(repo)})
        assert stop["status"] == "stop_evaluated"
        if sid == "s-err-1":
            assert stop["hook_output"] is None
        else:
            msg = (stop["hook_output"] or {}).get("systemMessage", "")
            assert "Mycelium recall advisory" in msg
            assert "Paused from unprompted reminders" in msg
            assert "warned_proactively_then_crashed_unrecovered" not in msg


def test_global_alone_confirmed_failure_per_cmd_recovery_multiline_and_reactive_reserve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_sample_repo(tmp_path)
    (repo / "subproj").mkdir(parents=True)
    (repo / "subproj" / "job.py").write_text("# job\n", encoding="utf-8")
    (repo / "scripts").mkdir(parents=True, exist_ok=True)
    (repo / "scripts" / "a.py").write_text("# a\n", encoding="utf-8")
    (repo / "scripts" / "b.py").write_text("# b\n", encoding="utf-8")

    gdir = tmp_path / "home" / ".mycelium" / "knowledge"
    gdir.mkdir(parents=True)
    (gdir / "python.md").write_text(
        "# Python\n\n"
        "### [2026-11-10] Global retryable utf8 rule\n"
        "- **What:** Always pass encoding utf-8 for global retryable reads.\n"
        "- **When useful:** ValueError: global_utf8_failure\n"
        "- **Scope:** general\n"
        "- **Tags:** global_utf8_failure\n"
        "- **Status:** owner-confirmed\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("MYCELIUM_GLOBAL_KNOWLEDGE_DIR", str(gdir))
    monkeypatch.setenv("MYCELIUM_ACTIVE_RECALL", "1")
    monkeypatch.setenv("MYCELIUM_FEDERATED_RECALL", "0")
    monkeypatch.setenv("MYCELIUM_GLOBAL_RECALL", "1")

    # 1. Global-only recall works when MYCELIUM_FEDERATED_RECALL=0
    gres = ar.run_active_recall({
        "hook_event_name": "PostToolUseFailure",
        "session_id": "s-gonly",
        "cwd": str(repo),
        "tool_name": "Bash",
        "tool_input": {"command": "python3 scripts/a.py"},
        "error": "ValueError: global_utf8_failure",
    })
    assert "G-python-1" in gres["injected_ids"]

    monkeypatch.setenv("MYCELIUM_GLOBAL_RECALL", "0")

    # 2. Exit-0 passing output mentioning ValueError does NOT arm pending recovery or charge confirmed_failure
    s_pass = "s-exit0-pass"
    ev_pass = ar.run_active_recall({
        "hook_event_name": "PostToolUse",
        "session_id": s_pass,
        "cwd": str(repo),
        "tool_name": "Bash",
        "tool_input": {"command": "pytest scripts/a.py"},
        "tool_response": {"stdout": "Expected ValueError: Input contains NaN weights\n1 passed in 0.1s", "exit_code": 0},
    })
    assert not (repo / ".mycelium" / "sessions" / s_pass / "pending-error-recovery.json").exists()
    tlines = [
        json.loads(ln)
        for ln in (repo / ".mycelium" / "sessions" / s_pass / "active-recall-events.jsonl").read_text().splitlines()
        if ln.strip()
    ]
    assert tlines[-1]["confirmed_failure"] is False

    # 3. Multiline Bash splits cleanly & nested .git repo stops root walk
    assert ar._has_allowlisted_segment("cd subproj\npython3 job.py") is True
    nested = repo / "nested_repo"
    (nested / ".git").mkdir(parents=True)
    assert ar._find_living_repo_root(nested) is None

    # 4. Separate per-command pending recoveries (-k selector & empty {} response ignored)
    s_multi = "s-multi-cmd"
    assert ar.command_fingerprint("pytest -k foo") != ar.command_fingerprint("pytest -k bar")
    assert ar.command_fingerprint("pytest", repo_root=repo, cwd=repo / "subproj") != ar.command_fingerprint("pytest", repo_root=repo, cwd=repo)

    f1 = ar.run_active_recall({
        "hook_event_name": "PostToolUseFailure",
        "session_id": s_multi,
        "cwd": str(repo),
        "tool_name": "Bash",
        "tool_input": {"command": "pytest -k alpha analysis/spatial/score_neighborhood.py"},
        "error": "AssertionError: quantile_norm_zero_safe dropped zero-count spot",
    })
    f2 = ar.run_active_recall({
        "hook_event_name": "PostToolUseFailure",
        "session_id": s_multi,
        "cwd": str(repo),
        "tool_name": "Bash",
        "tool_input": {"command": "pytest -k beta tests/test_quant.py"},
        "error": "ValueError: Input contains NaN weights",
    })
    assert f1["status"] == "hit"
    assert f2["status"] == "hit"
    # Empty {} response (no exit status, no error words) MUST NOT credit. Current Codex sends
    # passes this way, so it closes the record as a logged pass without credit.
    empty_pass = ar.run_active_recall({
        "hook_event_name": "PostToolUse",
        "session_id": s_multi,
        "cwd": str(repo),
        "tool_name": "Bash",
        "tool_input": {"command": "pytest -k alpha analysis/spatial/score_neighborhood.py"},
        "tool_response": {},
    })
    assert empty_pass["status"] == "recovered_unverifiable"
    # Re-arm alpha so the per-command credit below is still exercised.
    assert ar.run_active_recall({
        "hook_event_name": "PostToolUseFailure",
        "session_id": s_multi,
        "cwd": str(repo),
        "tool_name": "Bash",
        "tool_input": {"command": "pytest -k alpha analysis/spatial/score_neighborhood.py"},
        "error": "AssertionError: quantile_norm_zero_safe dropped zero-count spot",
    })["status"] in {"hit", "deduped"}

    # After an observed fix, passing -k alpha resolves ONLY alpha, leaving beta pending
    ar.run_active_recall({
        "hook_event_name": "PreToolUse",
        "session_id": s_multi,
        "cwd": str(repo),
        "tool_name": "Edit",
        "tool_input": {"file_path": str(repo / "analysis" / "spatial" / "score_neighborhood.py"), "old_string": "a", "new_string": "b"},
    })
    _target = repo / "analysis" / "spatial" / "score_neighborhood.py"
    _target.parent.mkdir(parents=True, exist_ok=True)
    _target.write_text((_target.read_text(encoding="utf-8") if _target.exists() else "") + "# fixed\n", encoding="utf-8")
    alpha_pass = ar.run_active_recall({
        "hook_event_name": "PostToolUse",
        "session_id": s_multi,
        "cwd": str(repo),
        "tool_name": "Bash",
        "tool_input": {"command": "pytest -k alpha analysis/spatial/score_neighborhood.py"},
        "tool_response": {"stdout": "1 passed", "exit_code": 0},
    })
    assert alpha_pass["status"] == "verified_crash_resolved"
    rem_pending = json.loads((repo / ".mycelium" / "sessions" / s_multi / "pending-error-recovery.json").read_text())
    assert rem_pending["status"] == "pending"
    assert len(rem_pending["pending_by_cmd"]) == 1

    # 5. Exhausted proactive budget STILL permits reactive crash recall via reserve
    s_resv = "s-reserve"
    # 300 characters: one framed pill fits and spends the whole proactive budget.
    monkeypatch.setenv("MYCELIUM_RECALL_SESSION_MAX_CHARS", "300")
    p_hit = ar.run_active_recall({
        "hook_event_name": "UserPromptSubmit",
        "session_id": s_resv,
        "cwd": str(repo),
        "prompt": "Check quantile_norm_zero_safe in analysis/spatial/score_neighborhood.py",
    })
    assert p_hit["status"] == "hit" and p_hit["session_chars_total"] >= 300
    # The proactive budget is spent, but a reactive crash uses the +2400 reserve
    c_hit = ar.run_active_recall({
        "hook_event_name": "PostToolUseFailure",
        "session_id": s_resv,
        "cwd": str(repo),
        "tool_name": "Bash",
        "tool_input": {"command": "pytest tests/test_quant.py"},
        "error": "ValueError: Input contains NaN weights",
    })
    assert c_hit["status"] == "hit"
    assert "L-2" in c_hit["injected_ids"]


def test_codex_dispatcher_optout_and_home_no_log_boundary(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    (fake_home / ".mycelium").mkdir(parents=True)
    # No .living in repo -> running mycelium-active-recall with MYCELIUM_ACTIVE_RECALL=0 exits 0 cleanly
    codex_disp = PLUGIN_ROOT / "hooks" / "mycelium-codex-dispatch.sh"
    res = subprocess.run(
        ["bash", str(codex_disp), "mycelium-active-recall.sh"],
        input=json.dumps({"cwd": str(tmp_path), "hook_event_name": "UserPromptSubmit", "prompt": "hello world"}),
        env={**os.environ, "HOME": str(fake_home), "MYCELIUM_ACTIVE_RECALL": "0"},
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0
    assert not (fake_home / ".mycelium" / "last-recall-error.log").exists()


def test_compaction_reset_clears_dedupe_and_budget_while_preserving_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MYCELIUM_ACTIVE_RECALL", "1")  # off by default: opt in
    repo = _make_sample_repo(tmp_path)
    sid = "sess-compact-unit"

    # No-op cleanly without creating .mycelium when absent
    noop = ar.reset_session_for_compaction(repo, session_id=sid)
    assert noop["status"] == "noop"
    assert not (repo / ".mycelium").exists()

    # Inject a rule + error recovery first
    hit1 = ar.run_active_recall({
        "hook_event_name": "UserPromptSubmit",
        "session_id": sid,
        "cwd": str(repo),
        "prompt": "Check quantile_norm_zero_safe in analysis/spatial/score_neighborhood.py",
    })
    assert hit1["status"] == "hit"
    assert "L-1" in hit1["injected_ids"]

    dedup = ar.run_active_recall({
        "hook_event_name": "UserPromptSubmit",
        "session_id": sid,
        "cwd": str(repo),
        "prompt": "Check quantile_norm_zero_safe in analysis/spatial/score_neighborhood.py",
    })
    assert dedup["status"] == "deduped"

    err_hit = ar.run_active_recall({
        "hook_event_name": "PostToolUseFailure",
        "session_id": sid,
        "cwd": str(repo),
        "tool_name": "Bash",
        "tool_input": {"command": "pytest analysis/spatial/score_neighborhood.py"},
        "error": "ValueError: Input contains NaN weights",
    })
    assert err_hit["status"] == "hit"

    sdir = repo / ".mycelium" / "sessions" / sid
    state_file = sdir / "active-recall-state.json"
    pending_file = sdir / "pending-error-recovery.json"
    events_file = sdir / "active-recall-events.jsonl"
    prior_events = events_file.read_text(encoding="utf-8").splitlines()
    prior_pending = pending_file.read_text(encoding="utf-8")

    # Run CLI compact-reset
    cli = subprocess.run(
        [sys.executable, str(_SCRIPT_DIR / "active_recall.py"), "compact-reset",
         "--repo-root", str(repo), "--session-id", sid, "--json"],
        capture_output=True,
        text=True,
        check=True,
    )
    res = json.loads(cli.stdout)
    assert res["status"] == "reset"
    assert res["compaction_count"] == 1
    assert res["cleared_injected_count"] >= 1
    assert res["cleared_error_injected_count"] >= 1
    assert res["cleared_chars"] > 0

    after_state = json.loads(state_file.read_text(encoding="utf-8"))
    assert after_state["injected_ids"] == []
    assert after_state["injected_keys"] == []
    assert after_state["error_injected_ids"] == []
    assert after_state["error_injected_keys"] == []
    assert after_state["total_chars_injected"] == 0
    assert after_state["compactions"] == 1
    assert after_state["last_compacted_at"]

    # Telemetry history and pending crash recovery are preserved untouched
    after_events = events_file.read_text(encoding="utf-8").splitlines()
    assert after_events[:len(prior_events)] == prior_events
    assert json.loads(after_events[-1])["event"] == "compaction_reset"
    assert pending_file.read_text(encoding="utf-8") == prior_pending

    # collect_status does not count compaction_reset as a recall call
    st = ar.collect_status(repo, session_id=sid)
    assert st["compaction_resets"] == 1
    assert st["total_calls"] == len(prior_events)

    # Same rule can now re-fire after compaction!
    hit2 = ar.run_active_recall({
        "hook_event_name": "UserPromptSubmit",
        "session_id": sid,
        "cwd": str(repo),
        "prompt": "Check quantile_norm_zero_safe in analysis/spatial/score_neighborhood.py",
    })
    assert hit2["status"] == "hit"
    assert "L-1" in hit2["injected_ids"]

    # Pending crash recovery still resolves across compaction (after an observed fix)
    ar.run_active_recall({
        "hook_event_name": "PreToolUse",
        "session_id": sid,
        "cwd": str(repo),
        "tool_name": "Edit",
        "tool_input": {"file_path": str(repo / "analysis" / "spatial" / "score_neighborhood.py"), "old_string": "a", "new_string": "b"},
    })
    _target = repo / "analysis" / "spatial" / "score_neighborhood.py"
    _target.parent.mkdir(parents=True, exist_ok=True)
    _target.write_text((_target.read_text(encoding="utf-8") if _target.exists() else "") + "# fixed\n", encoding="utf-8")
    rec = ar.run_active_recall({
        "hook_event_name": "PostToolUse",
        "session_id": sid,
        "cwd": str(repo),
        "tool_name": "Bash",
        "tool_input": {"command": "pytest analysis/spatial/score_neighborhood.py"},
        "tool_response": {"stdout": "2 passed", "exit_code": 0},
    })
    assert rec["status"] == "verified_crash_resolved"

    # Symlinked state file is refused safely
    target = tmp_path / "outside.json"
    target.write_text("{}", encoding="utf-8")
    state_file.unlink()
    state_file.symlink_to(target)
    sym_res = ar.reset_session_for_compaction(repo, session_id=sid)
    assert sym_res["status"] == "noop"
    assert sym_res["reason"] == "refused_symlink"


def test_session_start_compact_resets_recall_and_injects_knowledge_map(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MYCELIUM_ACTIVE_RECALL", "1")  # off by default: opt in
    repo = _make_sample_repo(tmp_path)
    (repo / ".living" / "INDEX.md").write_text(
        "# Living Index\n\n"
        "<!-- BEGIN KNOWLEDGE SUMMARY -->\n"
        "- **spatial**: Preserve zero-count spots in `score_neighborhood.py`.\n"
        "<!-- END KNOWLEDGE SUMMARY -->\n",
        encoding="utf-8",
    )
    (repo / ".living" / "log" / "LOG_REGISTRY.md").write_text(
        "| Date | Session ID | Project | Branch | Duration | Files Changed | Summary | Key Outputs | Status | Tags | Log |\n"
        "|------|-----------|---------|--------|----------|---------------|---------|-------------|--------|------|-----|\n"
        "| 2026-11-29 | s0 | sample-repo | main | 5m | 1 | REGISTRY-MARKER-DO-NOT-LOAD | - | done | - | log.md |\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, check=True)

    health_hook = PLUGIN_ROOT / "skills" / "core" / "hooks" / "mycelium-health.sh"
    sid = "sess-health-compact"
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    env = {**os.environ, "HOME": str(fake_home), "MYCELIUM_ACTIVE_RECALL": "1"}

    start = subprocess.run(
        ["bash", str(health_hook)],
        input=json.dumps({"cwd": str(repo), "source": "startup", "session_id": sid}),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert "REGISTRY-MARKER-DO-NOT-LOAD" in start.stdout
    state_dir = repo / ".mycelium" / "run" / "claude" / sid
    (state_dir / "last-session.md").write_text("LAST-SESSION-MARKER-DO-NOT-LOAD\n", encoding="utf-8")
    (state_dir / "handoff-finalization-pending.tmp").write_text("pending-ts\n", encoding="utf-8")
    active_log = Path((state_dir / "active-session-log.tmp").read_text(encoding="utf-8").splitlines()[0])

    # Trigger active recall before compaction
    hit1 = ar.run_active_recall({
        "hook_event_name": "UserPromptSubmit",
        "session_id": sid,
        "cwd": str(repo),
        "prompt": "Check quantile_norm_zero_safe in analysis/spatial/score_neighborhood.py",
    })
    assert hit1["status"] == "hit"

    # source="resume" does NOT reset active recall or re-inject KNOWLEDGE MAP
    resume = subprocess.run(
        ["bash", str(health_hook)],
        input=json.dumps({"cwd": str(repo), "source": "resume", "session_id": sid}),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert "KNOWLEDGE MAP" not in resume.stdout
    recall_state_path = repo / ".mycelium" / "sessions" / sid / "active-recall-state.json"
    assert json.loads(recall_state_path.read_text(encoding="utf-8"))["compactions"] == 0

    # source="compact" resets active recall, injects ACTIVE SESSION LOG + KNOWLEDGE MAP, and skips stale startup-only blocks
    compact = subprocess.run(
        ["bash", str(health_hook)],
        input=json.dumps({"cwd": str(repo), "source": "compact", "session_id": sid}),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    payload = json.loads(compact.stdout)
    ctx = payload["hookSpecificOutput"]["additionalContext"]
    assert "SESSION HANDOFF PATH:" in ctx
    assert f"ACTIVE SESSION LOG (append-only; do not rewrite header): {active_log}" in ctx
    assert "KNOWLEDGE MAP (re-injected after compaction; read .living/INDEX.md for full details):" in ctx
    idx_text = (repo / ".living" / "INDEX.md").read_text(encoding="utf-8")
    summary_body = idx_text.split("<!-- BEGIN KNOWLEDGE SUMMARY -->", 1)[1].split("<!-- END KNOWLEDGE SUMMARY -->", 1)[0].strip()
    assert summary_body in ctx
    assert "REGISTRY-MARKER-DO-NOT-LOAD" not in ctx
    assert "LAST-SESSION-MARKER-DO-NOT-LOAD" not in ctx
    assert (state_dir / "active-session-log.tmp").is_file()
    assert (state_dir / "handoff-finalization-pending.tmp").is_file()

    recall_after = json.loads(recall_state_path.read_text(encoding="utf-8"))
    assert recall_after["compactions"] == 1
    assert recall_after["injected_ids"] == []
    assert recall_after["total_chars_injected"] == 0

    # Bounded by MYCELIUM_SESSION_START_MAX_CHARS on huge INDEX.md blocks
    big_lines = "\n".join(f"- **cluster-{i}**: rule summary line {i} " + ("x" * 60) for i in range(60))
    (repo / ".living" / "INDEX.md").write_text(
        f"# Living Index\n\n<!-- BEGIN KNOWLEDGE SUMMARY -->\n{big_lines}\n<!-- END KNOWLEDGE SUMMARY -->\n",
        encoding="utf-8",
    )
    capped = subprocess.run(
        ["bash", str(health_hook)],
        input=json.dumps({"cwd": str(repo), "source": "compact", "session_id": sid}),
        env={**env, "MYCELIUM_SESSION_START_MAX_CHARS": "1800"},
        capture_output=True,
        text=True,
        check=True,
    )
    capped_ctx = json.loads(capped.stdout)["hookSpecificOutput"]["additionalContext"]
    assert len(capped_ctx) <= 1800
    assert "SESSION HANDOFF PATH:" in capped_ctx
