"""Regression tests for PR 3: multi-hop helper variable resolution,
--check-post-action file-existence gating, bounded script-unreadable reason
codes, and session-scoped WORKFLOW_DIRECTIVE debouncing.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import extract_data_lineage as lineage_stop  # noqa: E402
import extract_data_lineage_event as ev  # noqa: E402
import lineage_redact as lr  # noqa: E402

pytestmark = pytest.mark.platform

HERE = Path(__file__).resolve().parent
HOOKS_DIR = HERE.parent / "hooks"
PLUGIN_ROOT = HERE.parent.parent.parent
EXTRACTOR = HERE / "extract_data_lineage_event.py"


def _bash32() -> str | None:
    try:
        out = subprocess.run(["/bin/bash", "--version"], capture_output=True, text=True).stdout
    except OSError:
        return None
    return "/bin/bash" if "version 3." in out else None


def _run_extractor(cwd: Path, command: str, *extra: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [
            sys.executable,
            str(EXTRACTOR),
            "--cwd",
            str(cwd),
            "--ts",
            "2026-12-13T00:00:00Z",
            "--bash-cmd",
            command,
            "--bash-exit",
            "0",
            *extra,
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )


def _make_repo(tmp_path: Path, *, with_workflow: bool = False) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    living = repo / ".living"
    living.mkdir()
    for name in ("learnings.md", "decisions.md", "conventions.md"):
        (living / name).write_text(f"# {name.split('.')[0].title()}\n", encoding="utf-8")
    if with_workflow:
        (living / "workflow.json").write_text('{"workflow": {"tool": "none"}}\n', encoding="utf-8")
    (repo / "analysis").mkdir()
    (repo / "analysis" / "run.py").write_text("print('analysis ok')\n", encoding="utf-8")
    git = ["git", "-C", str(repo), "-c", "user.email=t@e.invalid", "-c", "user.name=t"]
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "baseline"], check=True)
    return repo.resolve()


def _hook(
    host: str,
    name: str,
    repo: Path,
    payload: dict,
    *,
    bash: str | None = None,
) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.startswith("MYCELIUM_")}
    env["MYCELIUM_HOOK_HOST"] = host
    env["MYCELIUM_KNOWLEDGE_DIR"] = str(repo.parent / "knowledge")
    env["MYCELIUM_KNOWLEDGE_AUDIT_WAIT"] = "1"
    argv = [bash, str(HOOKS_DIR / name)] if bash else [str(HOOKS_DIR / name)]
    res = subprocess.run(
        argv,
        cwd=repo,
        input=json.dumps({"cwd": str(repo), **payload}),
        text=True,
        capture_output=True,
        env=env,
        check=False,
        timeout=120,
    )
    assert res.returncode == 0, res.stderr
    return res


def _start(host: str, repo: Path, sid: str, *, source: str = "startup", bash: str | None = None) -> Path:
    _hook(
        host,
        "mycelium-health.sh",
        repo,
        {"source": source, "session_id": sid, "hook_event_name": "SessionStart"},
        bash=bash,
    )
    return repo / ".mycelium" / "run" / host / sid


def _post_action_context(
    host: str,
    repo: Path,
    sid: str,
    command: str,
    *,
    step: int = 1,
    bash: str | None = None,
) -> str:
    res = _hook(
        host,
        "mycelium-post-action.sh",
        repo,
        {
            "session_id": sid,
            "hook_event_name": "PostToolUse",
            "tool_name": "Bash",
            "tool_use_id": f"call-{step}",
            "tool_input": {"command": command},
            "tool_response": {"exit_code": 0, "stdout": ""},
        },
        bash=bash,
    )
    if not res.stdout.strip():
        return ""
    data = json.loads(res.stdout)
    if "hookSpecificOutput" in data:
        return data["hookSpecificOutput"].get("additionalContext", "")
    return data.get("additionalContext", "")


# ---------------------------------------------------------------------------
# Defect 1: Multi-hop & double-quoted plugin-root helper variable resolution
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "template",
    [
        'P={plugin}; S="$P/skills/core/scripts"; python3 "$S/setup_workflow.py" status',
        'P="{plugin}"; S="$P/skills/core/scripts"; python3 "$S/validate_structure.py"',
        'P=$(cat .mycelium/plugin-root); S="$P/skills/core/scripts"; python3 "$S/upsert_table_row.py"',
        'P="$(cat .mycelium/plugin-root)" && S="$P/skills/core/scripts" && python3 "$S/validate_structure.py"',
        "P=$(sed -n '1p' .mycelium/plugin-root); S=\"${P}/skills/core/scripts\"; python3 \"${S}/setup_workflow.py\" status",
        'S="{plugin}/skills/core/scripts"; python3 "$S/validate_structure.py"',
        'export P="{plugin}"; export S="$P/skills/core/scripts"; python3 "$S/setup_workflow.py" status',
        'A="{plugin}"; B="$A/skills"; C="$B/core/scripts"; python3 "$C/setup_workflow.py" status',
        'P="{plugin}"; S="$P/skills/core/scripts"; P=/tmp/other; python3 "$S/setup_workflow.py" status',
    ],
)
def test_multihop_and_double_quoted_plugin_helpers_are_suppressed(
    tmp_path: Path, template: str
) -> None:
    repo = _make_repo(tmp_path)
    (repo / ".mycelium").mkdir(exist_ok=True)
    (repo / ".mycelium" / "plugin-root").write_text(f"{PLUGIN_ROOT}\n", encoding="utf-8")
    command = template.replace("{plugin}", str(PLUGIN_ROOT))

    post = _run_extractor(repo, command, "--check-post-action", "--log-command")
    assert post.returncode == 1, (command, post.stdout, post.stderr)
    assert post.stdout == ""

    exe = _run_extractor(repo, command, "--check-execution")
    assert exe.returncode == 1, (command, exe.stdout, exe.stderr)

    append = _run_extractor(repo, command, "--append-to", os.devnull)
    assert append.returncode == 0
    assert append.stdout == "", (command, append.stdout)


def test_double_quoted_literal_resolves_directly_in_variable_script_path(tmp_path: Path) -> None:
    cmd = f'S="{PLUGIN_ROOT}/skills/core/scripts"; python3 "$S/validate_structure.py"'
    resolved = ev._variable_script_path(cmd, cmd.index("python3"), "$S/validate_structure.py", tmp_path)
    assert resolved == (PLUGIN_ROOT / "skills" / "core" / "scripts" / "validate_structure.py").resolve()
    assert ev._is_managed_utility_path(resolved)


def test_double_quoted_plugin_root_with_spaces_resolves(tmp_path: Path) -> None:
    spaced_plugin = tmp_path / "my plugin root"
    scripts = spaced_plugin / "skills" / "core" / "scripts"
    scripts.mkdir(parents=True)
    (spaced_plugin / ".claude-plugin").mkdir(parents=True)
    (spaced_plugin / ".claude-plugin" / "plugin.json").write_text(
        json.dumps({"name": "mycelium", "version": "0.12.0"}), encoding="utf-8"
    )
    (scripts / "setup_workflow.py").write_text("print('ok')\n", encoding="utf-8")

    command = f'P="{spaced_plugin}"; S="$P/skills/core/scripts"; python3 "$S/setup_workflow.py" status'
    assert _run_extractor(tmp_path, command, "--check-execution").returncode == 1
    assert _run_extractor(tmp_path, command, "--check-post-action").returncode == 1


def test_pointer_read_before_cd_uses_assignment_cwd(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    (repo / ".mycelium").mkdir(exist_ok=True)
    (repo / ".mycelium" / "plugin-root").write_text(f"{PLUGIN_ROOT}\n", encoding="utf-8")
    command = (
        'P=$(cat .mycelium/plugin-root); cd analysis; '
        'S="$P/skills/core/scripts"; python3 "$S/setup_workflow.py" status'
    )
    assert _run_extractor(repo, command, "--check-execution").returncode == 1
    assert _run_extractor(repo, command, "--check-post-action").returncode == 1


@pytest.mark.parametrize(
    "case",
    [
        # Non-mycelium script name even under real plugin root.
        'P="{plugin}"; S="$P/skills/core/scripts"; python3 "$S/my_analysis.py"',
        # Later unmodeled reassignment of S voids it.
        'P="{plugin}"; S="$P/skills/core/scripts"; S=$OTHER; python3 "$S/setup_workflow.py"',
        'P="{plugin}"; S="$P/skills/core/scripts"; S=.; python3 "$S/setup_workflow.py"',
        'P="{plugin}"; S="$P/skills/core/scripts"; unset S; python3 "$S/setup_workflow.py"',
        # Reassignment of P BEFORE S binds S to unmodeled value.
        'P="{plugin}"; P=.; S="$P/skills/core/scripts"; python3 "$S/setup_workflow.py"',
        # Reassignment of P AFTER S binds S to fake root, not plugin.
        'P="{fake}"; S="$P/skills/core/scripts"; P="{plugin}"; python3 "$S/setup_workflow.py"',
        # Path traversal in intermediate suffix or script rest.
        'P="{plugin}"; S="$P/../evil"; python3 "$S/setup_workflow.py"',
        'P="{plugin}"; S="$P/skills/core/scripts"; python3 "$S/../../../evil.py"',
        # Unverified fake plugin root.
        'P="{fake}"; S="$P/skills/core/scripts"; python3 "$S/setup_workflow.py"',
        # Single-quoted variable is literal, not an expansion.
        "P=\"{plugin}\"; S=\"$P/skills/core/scripts\"; python3 '$S/setup_workflow.py'",
        # Assignments inside quotes, closed subshells, conditionals, or prefix env.
        "echo '; P=\"{plugin}\"; S=\"$P/skills/core/scripts\"'; python3 \"$S/setup_workflow.py\"",
        '(P="{plugin}"; S="$P/skills/core/scripts"); python3 "$S/setup_workflow.py"',
        'false && S="{plugin}/skills/core/scripts"; python3 "$S/setup_workflow.py"',
        'P="{plugin}"; S="$P/skills/core/scripts" python3 "$S/setup_workflow.py"',
        # Self-reference cycle or >4 hops.
        'P="{plugin}"; P="$P/skills/core/scripts"; python3 "$P/setup_workflow.py"',
        'A="{plugin}"; B="$A"; C="$B/skills"; D="$C/core"; E="$D/scripts"; python3 "$E/setup_workflow.py"',
        # Adversarial review round 1 (Family A): pre-assignment declarations,
        # quoted/escaped/redirection-prefixed void builtins, nested double-quoted
        # substitutions, ANSI-C quoting, backticks, and word-joining quote splices.
        'readonly P=/evil; P="{plugin}/skills/core/scripts"; python3 "$P/setup_workflow.py"',
        'declare -n R=P; P="{plugin}/skills/core/scripts"; R=/evil; python3 "$P/setup_workflow.py"',
        'IFS=/; P="{plugin}/skills/core/scripts"; python3 $P/setup_workflow.py',
        'P="{plugin}/skills/core/scripts"; export "P=/evil"; python3 "$P/setup_workflow.py"',
        'P="{plugin}/skills/core/scripts"; ev"al" "P=/evil"; python3 "$P/setup_workflow.py"',
        'P="{plugin}/skills/core/scripts"; 2>/dev/null eval "P=/evil"; python3 "$P/setup_workflow.py"',
        'echo "$(echo "foo; P={plugin}/skills/core/scripts; bar")"; python3 "$P/setup_workflow.py"',
        'echo $\'\\\'; P="{plugin}/skills/core/scripts"; #\'\npython3 "$P/setup_workflow.py"',
        'echo `true; P="{plugin}/skills/core/scripts";`; python3 "$P/setup_workflow.py"',
        'S_evil="{plugin}/skills/core/scripts"; S="/user/proj"; python3 "$S"\'_evil/setup_workflow.py\'',
    ],
)
def test_adversarial_variable_patterns_are_never_suppressed(tmp_path: Path, case: str) -> None:
    fake = tmp_path / "fake"
    (fake / "skills" / "core" / "scripts").mkdir(parents=True)
    (fake / "skills" / "core" / "scripts" / "setup_workflow.py").write_text("print(1)\n")
    command = case.replace("{plugin}", str(PLUGIN_ROOT)).replace("{fake}", str(fake))

    # Not suppressed: --check-execution still detects the script invocation and
    # --append-to emits an unreadable_script skip (never silent suppression).
    exe = _run_extractor(tmp_path, command, "--check-execution")
    assert exe.returncode == 0, (command, exe.stdout, exe.stderr)
    append = _run_extractor(tmp_path, command, "--append-to", os.devnull)
    assert "unreadable_script" in append.stdout, (command, append.stdout)


@pytest.mark.parametrize(
    "template",
    [
        'f() { P=/evil; }; P="{plugin}/skills/core/scripts"; f; python3 "$P/setup_workflow.py"',
        'P="{plugin}/skills/core/scripts" && echo ok & python3 "$P/setup_workflow.py"',
    ],
)
def test_function_and_backgrounded_and_list_never_resolve_helper_vars(
    tmp_path: Path, template: str
) -> None:
    command = template.replace("{plugin}", str(PLUGIN_ROOT))
    assert ev._expand_script_variables(command, tmp_path) == command
    assert (
        ev._variable_script_path(
            command,
            command.index("python3"),
            "$P/setup_workflow.py",
            tmp_path,
            command_cwd=tmp_path,
            raw_word='"$P/setup_workflow.py"',
        )
        is None
    )
    detections = ev.detect_scripts(command, tmp_path)
    assert len(detections) == 1 and str(detections[0][0]).endswith("$P/setup_workflow.py")


def test_pointer_read_refuses_unmodeled_prefix_and_uses_physical_parent(tmp_path: Path) -> None:
    # 1. `source ./enter.sh` leaves prefix cwd unmodeled (issue #71).
    repo = _make_repo(tmp_path)
    (repo / ".mycelium").mkdir(exist_ok=True)
    (repo / ".mycelium" / "plugin-root").write_text(f"{PLUGIN_ROOT}\n", encoding="utf-8")
    cmd_source = (
        'source ./enter.sh; P=$(cat .mycelium/plugin-root); '
        'S="$P/skills/core/scripts"; python3 "$S/setup_workflow.py" status'
    )
    assert _run_extractor(repo, cmd_source, "--check-execution").returncode == 0

    # 2. Physical parent traversal for `../.mycelium/plugin-root` from a symlinked dir:
    #    repo/link_sub -> other/deep/sub has physical parent other/deep (no plugin-root),
    #    NOT repo (which has plugin-root). Must not falsely resolve via lexical normpath.
    other_sub = tmp_path / "other" / "deep" / "sub"
    other_sub.mkdir(parents=True)
    link_sub = repo / "link_sub"
    link_sub.symlink_to(other_sub)
    cmd_up = (
        'P=$(cat ../.mycelium/plugin-root); S="$P/skills/core/scripts"; '
        'python3 "$S/setup_workflow.py" status'
    )
    assert _run_extractor(link_sub, cmd_up, "--check-execution").returncode == 0


def test_variable_script_path_scales_linearly_on_many_dollar_stages(tmp_path: Path) -> None:
    import time

    cmd = "; ".join(f'python3 "$P/script_{i}.py"' for i in range(1500))
    cmd = f'P=/nonexistent/root; {cmd}'
    start = time.monotonic()
    ev._detect_scripts_with_cwd(cmd, tmp_path, bash_exit=0)
    elapsed = time.monotonic() - start
    assert elapsed < 3.0, f"quadratic rescan regression: {elapsed:.2f}s"


def test_missing_script_under_dollar_ancestor_dir_is_missing_file_not_unresolved_var(
    tmp_path: Path,
) -> None:
    dollar_repo = tmp_path / "proj$1" / "repo"
    dollar_repo.mkdir(parents=True)
    res = _run_extractor(
        dollar_repo, "python3 deleted.py && rm deleted.py", "--append-to", os.devnull
    )
    assert res.returncode == 0
    payload = json.loads(res.stdout.strip())
    assert payload["unreadable_reason"] == "missing-file", payload


@pytest.mark.skipif(os.geteuid() == 0, reason="root bypasses chmod 000")
def test_unreadable_workflow_sentinel_emits_no_stderr_and_reprompts(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path, with_workflow=False)
    sid = "wf-unreadable-sentinel"
    run_dir = _start("claude", repo, sid, bash=_bash32())
    sentinel = run_dir / "workflow-prompted.tmp"
    sentinel.write_text("2\n", encoding="utf-8")
    sentinel.chmod(0)
    try:
        cmd = f"{shlex.quote(sys.executable)} analysis/run.py"
        res = _hook(
            "claude",
            "mycelium-post-action.sh",
            repo,
            {
                "session_id": sid,
                "hook_event_name": "PostToolUse",
                "tool_name": "Bash",
                "tool_use_id": "call-1",
                "tool_input": {"command": cmd},
                "tool_response": {"exit_code": 0, "stdout": ""},
            },
            bash=_bash32(),
        )
        assert res.stderr == "", res.stderr
        assert "WORKFLOW TOOL" in res.stdout
    finally:
        if sentinel.exists():
            sentinel.chmod(0o644)


# ---------------------------------------------------------------------------
# Defect 2: --check-post-action existence gate
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "command",
    [
        "python3 nonexistent_script.py",
        'python3 "$UNSET_DIR/helper.py"',
        "bash nonexistent_runner.sh",
    ],
)
def test_check_post_action_rejects_nonexistent_paths(tmp_path: Path, command: str) -> None:
    repo = _make_repo(tmp_path)
    res = _run_extractor(repo, command, "--check-post-action", "--log-command")
    assert res.returncode == 1, (command, res.stdout, res.stderr)
    assert res.stdout == ""


def test_check_post_action_rejects_directory_as_script(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    (repo / "fake_dir.py").mkdir()
    res = _run_extractor(repo, "python3 fake_dir.py", "--check-post-action", "--log-command")
    assert res.returncode == 1
    assert res.stdout == ""


def test_check_post_action_keeps_real_scripts_modules_and_unresolved_r(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    (repo / "script.R").write_text("print(1)\n", encoding="utf-8")

    # Missing + real in one command: passes and logs only the real script.
    mixed = _run_extractor(
        repo,
        "python3 missing.py && python3 analysis/run.py",
        "--check-post-action",
        "--log-command",
    )
    assert mixed.returncode == 0
    assert mixed.stdout.strip() == "analysis/run.py"

    # Module execution (-m) has no script file Path and still passes.
    mod = _run_extractor(repo, "python3 -m mypkg.train", "--check-post-action", "--log-command")
    assert mod.returncode == 0

    # UnresolvedScript (R_BATCH_OPTIONS) still passes.
    r_unres = _run_extractor(
        repo, "R_BATCH_OPTIONS=-q; R CMD BATCH script.R", "--check-post-action"
    )
    assert r_unres.returncode == 0

    # Runner without explicit file entry (dvc repro) still passes.
    dvc = _run_extractor(repo, "dvc repro", "--check-post-action")
    assert dvc.returncode == 0


def test_check_execution_still_tracks_deleted_temp_scripts(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    cmd = "python3 scratch.py && rm scratch.py"
    # Data tracker still sees --check-execution == 0 so it can reopen and log a skip.
    assert _run_extractor(repo, cmd, "--check-execution").returncode == 0
    # Post-action does not open a work cycle or log a phantom "analysis command".
    post = _run_extractor(repo, cmd, "--check-post-action", "--log-command")
    assert post.returncode == 1
    assert post.stdout == ""


def test_post_action_hook_ignores_phantom_and_multihop_helper_runs(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path, with_workflow=False)
    run_dir = _start("codex", repo, "no-phantom")
    log_path = Path((run_dir / "active-session-log.tmp").read_text().splitlines()[0])
    log_before = log_path.read_text()

    for cmd in (
        f'P="{PLUGIN_ROOT}"; S="$P/skills/core/scripts"; python3 "$S/setup_workflow.py" status',
        'python3 "$UNRESOLVED_VAR/helper.py"',
        "python3 missing_analysis.py",
    ):
        ctx = _post_action_context("codex", repo, "no-phantom", cmd)
        assert ctx == "", (cmd, ctx)

    assert log_path.read_text() == log_before
    assert not (run_dir / "mycelium-reminded.tmp").exists()
    assert not (run_dir / "workflow-prompted.tmp").exists()


# ---------------------------------------------------------------------------
# Defect 3: Pre-redaction bounded reason code for script-unreadable
# ---------------------------------------------------------------------------


def test_script_unreadable_records_bounded_reason_surviving_redaction(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path, with_workflow=True)
    sid = "unreadable-reasons"
    run_dir = _start("codex", repo, sid)

    # 1. Unresolved variable
    _hook(
        "codex",
        "mycelium-data-tracker.sh",
        repo,
        {
            "session_id": sid,
            "hook_event_name": "PostToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": 'python3 "$SECRET_VAR/private_script.py"'},
            "tool_response": {"exit_code": 0},
        },
    )
    # 2. Missing file
    _hook(
        "codex",
        "mycelium-data-tracker.sh",
        repo,
        {
            "session_id": sid,
            "hook_event_name": "PostToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": "python3 deleted_secret_name.py && rm deleted_secret_name.py"},
            "tool_response": {"exit_code": 0},
        },
    )
    # 3. Directory (not a regular file)
    (repo / "secret_dir.py").mkdir()
    _hook(
        "codex",
        "mycelium-data-tracker.sh",
        repo,
        {
            "session_id": sid,
            "hook_event_name": "PostToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": "python3 secret_dir.py"},
            "tool_response": {"exit_code": 0},
        },
    )

    events_file = run_dir / "mycelium-data-events.tmp"
    records = [json.loads(line) for line in events_file.read_text().splitlines() if line.strip()]
    assert [r["skip_reason"] for r in records] == ["script-unreadable"] * 3

    expected_reasons = ["unresolved-variable", "missing-file", "not-a-regular-file"]
    for rec, expected_reason in zip(records, expected_reasons):
        assert rec["detail"].startswith(f"{expected_reason}: "), rec
        committed = lineage_stop.commit_skip(rec)
        assert committed["detail"] == f"{expected_reason}: <v>", committed
        for secret in ("SECRET_VAR", "private_script", "deleted_secret_name", "secret_dir"):
            assert secret not in json.dumps(committed)


def test_fifo_script_is_not_regular_file_and_does_not_hang(tmp_path: Path) -> None:
    fifo = tmp_path / "pipe_script.py"
    os.mkfifo(fifo)
    res = _run_extractor(tmp_path, "python3 pipe_script.py", "--append-to", os.devnull)
    assert res.returncode == 0
    payload = json.loads(res.stdout.strip())
    assert payload["unreadable_reason"] == "not-a-regular-file"
    assert payload["unreadable_script"].endswith("pipe_script.py")


@pytest.mark.skipif(os.geteuid() == 0, reason="root bypasses chmod 000")
def test_permission_denied_script_reports_permission_denied_reason(tmp_path: Path) -> None:
    secret = tmp_path / "locked_script.py"
    secret.write_text("print(1)\n", encoding="utf-8")
    secret.chmod(0)
    try:
        res = _run_extractor(tmp_path, "python3 locked_script.py", "--append-to", os.devnull)
        assert res.returncode == 0
        payload = json.loads(res.stdout.strip())
        assert payload["unreadable_reason"] == "permission-denied"
        committed = lineage_stop.commit_skip(
            {
                "skip_reason": "script-unreadable",
                "detail": f"{payload['unreadable_reason']}: {payload['unreadable_script']}",
                "bash_cmd": "python3 locked_script.py",
            }
        )
        assert committed["detail"] == "permission-denied: <v>"
        assert "locked_script" not in json.dumps(committed)
    finally:
        secret.chmod(0o644)


# ---------------------------------------------------------------------------
# Defect 4: Session-scoped WORKFLOW_DIRECTIVE debounce
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("host", ["claude", "codex"])
def test_workflow_directive_debounced_per_session_and_resets_on_transitions(
    tmp_path: Path, host: str
) -> None:
    repo = _make_repo(tmp_path, with_workflow=False)
    sid = f"wf-debounce-{host}"
    run_dir = _start(host, repo, sid)
    cmd = f"{shlex.quote(sys.executable)} analysis/run.py"

    # An edit opens the work cycle silently; it must NOT consume WORKFLOW TOOL.
    _hook(
        host,
        "mycelium-activity-tracker.sh",
        repo,
        {
            "session_id": sid,
            "hook_event_name": "PostToolUse",
            "tool_name": "Edit",
            "tool_input": {"file_path": str(repo / "analysis" / "run.py")},
            "tool_response": {"success": True},
        },
    )

    # First analysis run emits WORKFLOW TOOL and records sentinel "2".
    first = _post_action_context(host, repo, sid, cmd, step=1)
    assert "WORKFLOW TOOL" in first
    assert "MYCELIUM POST-ACTION PROTOCOL" in first
    sentinel = run_dir / "workflow-prompted.tmp"
    assert sentinel.is_file()
    assert sentinel.read_text().strip() == "2"

    # Second analysis run while still undecided is debounced (no spam).
    second = _post_action_context(host, repo, sid, cmd, step=2)
    assert "WORKFLOW TOOL" not in second
    assert second == ""

    # Transition from undecided (2) -> corrupt/unreadable (3) re-prompts with repair text.
    wf = repo / ".living" / "workflow.json"
    wf.write_text("<<<<<<< HEAD\n", encoding="utf-8")
    third = _post_action_context(host, repo, sid, cmd, step=3)
    assert "WORKFLOW TOOL" in third and "repair" in third
    assert sentinel.read_text().strip() == "3"

    # Fourth run while still corrupt (3) is debounced again.
    fourth = _post_action_context(host, repo, sid, cmd, step=4)
    assert "WORKFLOW TOOL" not in fourth

    # Valid choice (0) clears the sentinel.
    wf.write_text('{"workflow": {"tool": "none"}}\n', encoding="utf-8")
    fifth = _post_action_context(host, repo, sid, cmd, step=5)
    assert "WORKFLOW TOOL" not in fifth
    assert not sentinel.exists()

    # If workflow.json is deleted again later, it prompts once more.
    wf.unlink()
    sixth = _post_action_context(host, repo, sid, cmd, step=6)
    assert "WORKFLOW TOOL" in sixth
    assert sentinel.read_text().strip() == "2"

    # Compaction clears the sentinel so the agent is reminded after context drop.
    _start(host, repo, sid, source="compact")
    assert not sentinel.exists()
    seventh = _post_action_context(host, repo, sid, cmd, step=7)
    assert "WORKFLOW TOOL" in seventh


def test_workflow_directive_lost_emission_does_not_mark_sentinel(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path, with_workflow=False)
    sid = "wf-lost-emit"
    run_dir = _start("codex", repo, sid)
    cmd = f"{shlex.quote(sys.executable)} analysis/run.py"
    env = dict(os.environ, MYCELIUM_HOOK_HOST="codex")
    lost = subprocess.run(
        ["bash", "-c", 'set -o pipefail; "$0" | true', str(HOOKS_DIR / "mycelium-post-action.sh")],
        cwd=repo,
        env=env,
        text=True,
        capture_output=True,
        input=json.dumps(
            {
                "cwd": str(repo),
                "session_id": sid,
                "hook_event_name": "PostToolUse",
                "tool_name": "Bash",
                "tool_use_id": "call-lost",
                "tool_input": {"command": cmd},
                "tool_response": {"exit_code": 0},
            }
        ),
        check=False,
        timeout=120,
    )
    assert lost.returncode != 0
    assert not (run_dir / "workflow-prompted.tmp").exists()
    assert "WORKFLOW TOOL" in _post_action_context("codex", repo, sid, cmd, step=2)


def test_workflow_directive_cleared_on_accepted_stop_and_fresh_session(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path, with_workflow=False)
    sid = "wf-stop-clean"
    run_dir = _start("codex", repo, sid)
    cmd = f"{shlex.quote(sys.executable)} analysis/run.py"

    assert "WORKFLOW TOOL" in _post_action_context("codex", repo, sid, cmd, step=1)
    assert (run_dir / "workflow-prompted.tmp").is_file()

    # Satisfy .living/ update so Stop accepts.
    learnings = repo / ".living" / "learnings.md"
    learnings.write_text(learnings.read_text() + "\n- noted\n", encoding="utf-8")
    stop = _hook(
        "codex",
        "mycelium-stop-check.sh",
        repo,
        {"session_id": sid, "hook_event_name": "Stop", "stop_hook_active": False},
    )
    assert json.loads(stop.stdout or "{}").get("decision") != "block", stop.stdout
    assert not (run_dir / "workflow-prompted.tmp").exists()

    # A fresh session prompts again.
    _start("codex", repo, "wf-fresh-session")
    assert "WORKFLOW TOOL" in _post_action_context("codex", repo, "wf-fresh-session", cmd, step=1)


@pytest.mark.skipif(_bash32() is None, reason="no bash 3.2 at /bin/bash")
def test_workflow_directive_debounce_under_macos_bash_32(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path, with_workflow=False)
    sid = "wf-bash32"
    run_dir = _start("claude", repo, sid, bash="/bin/bash")
    cmd = f"{shlex.quote(sys.executable)} analysis/run.py"

    first = _post_action_context("claude", repo, sid, cmd, step=1, bash="/bin/bash")
    assert "WORKFLOW TOOL" in first
    assert (run_dir / "workflow-prompted.tmp").is_file()

    second = _post_action_context("claude", repo, sid, cmd, step=2, bash="/bin/bash")
    assert "WORKFLOW TOOL" not in second


# ---------------------------------------------------------------------------
# Review Round 2 (Codex CLI) regression tests
# ---------------------------------------------------------------------------


def test_r2_p1_nested_subst_later_in_command_does_not_disable_earlier_script_var(
    tmp_path: Path,
) -> None:
    repo = _make_repo(tmp_path)
    cases = [
        'S=analysis/run.py\npython3 "$S"\necho "Finished $(basename "$S")"',
        'S=analysis/run.py; python3 "$S" --out "$(dirname "$S")/plot.pdf"',
    ]
    for cmd in cases:
        exe = _run_extractor(repo, cmd, "--check-execution")
        assert exe.returncode == 0, (cmd, exe.stdout, exe.stderr)
        post = _run_extractor(repo, cmd, "--check-post-action", "--log-command")
        assert post.returncode == 0, (cmd, post.stdout, post.stderr)
        assert post.stdout.strip() == "analysis/run.py", (cmd, post.stdout)
        out_file = tmp_path / f"events_{abs(hash(cmd))}.jsonl"
        rec = _run_extractor(repo, cmd, "--append-to", str(out_file))
        assert rec.returncode == 0
        assert rec.stdout == "", (cmd, rec.stdout)
        events = [json.loads(line) for line in out_file.read_text().splitlines() if line.strip()]
        assert len(events) == 1 and events[0]["script"].endswith("analysis/run.py"), events

    # Sibling in _root_var_command_context: later nested subst does not break helper suppression.
    helper_cmd = (
        f'S="{PLUGIN_ROOT}/skills/core/scripts"; '
        'python3 "$S/setup_workflow.py" --title "$(basename "$S")"'
    )
    assert _run_extractor(repo, helper_cmd, "--check-execution").returncode == 1
    assert _run_extractor(repo, helper_cmd, "--check-post-action").returncode == 1

    # Negative: a nested double-quoted subst BEFORE the use still refuses forged assignments.
    forged = 'echo "$(echo "foo; S=analysis/run.py; bar")"; python3 "$S"'
    assert ev._expand_script_variables(forged, repo) == forged


def test_r2_p2_1_committed_script_unreadable_detail_never_leaks_filename_words_or_numbers(
    tmp_path: Path,
) -> None:
    # Reason codes must NOT sit in global COMMIT_PROSE_WORDS.
    for code in ev.UNREADABLE_SCRIPT_REASONS:
        assert code not in lr.COMMIT_PROSE_WORDS, code
    assert ev.UNREADABLE_SCRIPT_REASONS == lr.UNREADABLE_SCRIPT_REASONS

    # Reproducer from Codex review: filename containing a reason code and a number.
    repo = _make_repo(tmp_path, with_workflow=True)
    sid = "unreadable-no-leak"
    run_dir = _start("codex", repo, sid)
    _hook(
        "codex",
        "mycelium-data-tracker.sh",
        repo,
        {
            "session_id": sid,
            "hook_event_name": "PostToolUse",
            "tool_name": "Bash",
            "tool_input": {
                "command": (
                    'cp analysis/run.py "Trial missing-file 4201 test.py"; '
                    'python3 "Trial missing-file 4201 test.py" && '
                    'rm "Trial missing-file 4201 test.py"'
                )
            },
            "tool_response": {"exit_code": 0},
        },
    )
    events_file = run_dir / "mycelium-data-events.tmp"
    records = [json.loads(line) for line in events_file.read_text().splitlines() if line.strip()]
    assert [r["skip_reason"] for r in records] == ["script-unreadable"]
    committed = lineage_stop.commit_skip(records[0])
    assert committed["detail"] == "missing-file: <v>", committed
    for leaked in ("Trial", "4201", "test.py"):
        assert leaked not in json.dumps(committed)

    # Also test ordinary prose words & numbers in filenames and legacy details.
    for raw_detail, expected in (
        ("missing-file: /repo/Private run 4829 final.py", "missing-file: <v>"),
        ("unresolved-variable: /repo/$SECRET run 1234.py", "unresolved-variable: <v>"),
        ("Private run 4829 final.py", "<v>"),
        ("unknown-reason: Private run 4829.py", "<v>"),
    ):
        out = lineage_stop.commit_skip(
            {"skip_reason": "script-unreadable", "detail": raw_detail, "bash_cmd": "python3 x.py"}
        )
        assert out["detail"] == expected, (raw_detail, out)


def test_r2_p2_2_symlink_dotdot_script_and_runner_pass_post_action(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    (repo / "analysis" / "sub").mkdir()
    (repo / "analysis" / "run.sh").write_text("#!/usr/bin/env bash\necho ok\n", encoding="utf-8")
    (repo / "analysis" / "run.sh").chmod(0o755)
    (repo / "current").symlink_to(Path("analysis") / "sub")
    assert not (repo / "run.py").exists()
    assert not (repo / "run.sh").exists()

    py_post = _run_extractor(repo, "python3 current/../run.py", "--check-post-action", "--log-command")
    assert py_post.returncode == 0, (py_post.stdout, py_post.stderr)
    assert py_post.stdout.strip() == "analysis/run.py"

    sh_post = _run_extractor(repo, "bash current/../run.sh", "--check-post-action", "--log-command")
    assert sh_post.returncode == 0, (sh_post.stdout, sh_post.stderr)
    assert sh_post.stdout.strip() == "analysis/run.sh"

    # Negative: non-existent directory before `..` cannot traverse on OS and must NOT pass.
    bad_dir = _run_extractor(repo, "python3 nonexistent_dir/../analysis/run.py", "--check-post-action")
    assert bad_dir.returncode == 1
    bad_target = _run_extractor(repo, "python3 current/../missing.py", "--check-post-action")
    assert bad_target.returncode == 1


def test_r2_p2_3_shell_runner_script_variable_expands_and_passes_post_action(
    tmp_path: Path,
) -> None:
    repo = _make_repo(tmp_path)
    sh_script = repo / "analysis" / "run.sh"
    sh_script.write_text("#!/usr/bin/env bash\npython3 analysis/run.py\n", encoding="utf-8")
    sh_script.chmod(0o755)

    for cmd in (
        'S=analysis\nbash "$S/run.sh"',
        'S=analysis; bash "$S/run.sh"',
        'S=analysis/run.sh; sh "$S"',
        'S=analysis; bash -euo pipefail "$S/run.sh"',
    ):
        post = _run_extractor(repo, cmd, "--check-post-action", "--log-command")
        assert post.returncode == 0, (cmd, post.stdout, post.stderr)
        assert post.stdout.strip() == "analysis/run.sh", (cmd, post.stdout)
        out_file = tmp_path / f"sh_events_{abs(hash(cmd))}.jsonl"
        rec = _run_extractor(repo, cmd, "--append-to", str(out_file))
        assert rec.returncode == 0
        assert rec.stdout == "", (cmd, rec.stdout)
        events = [json.loads(line) for line in out_file.read_text().splitlines() if line.strip()]
        assert len(events) == 1 and events[0]["script"].endswith("analysis/run.sh"), events

    # Negative: syntax check (-n), inline (-c), and missing target do not pass post-action.
    assert _run_extractor(repo, 'S=analysis; bash -n "$S/run.sh"', "--check-post-action").returncode == 1
    assert _run_extractor(repo, 'S=analysis/run.sh; bash -c "$S"', "--check-post-action").returncode == 1
    assert _run_extractor(repo, 'S=analysis; bash "$S/missing.sh"', "--check-post-action").returncode == 1


def test_r2_p2_4_helper_dot_and_quoted_source_arguments_do_not_void_helper_vars(
    tmp_path: Path,
) -> None:
    repo = _make_repo(tmp_path)
    (repo / ".mycelium").mkdir(exist_ok=True)
    (repo / ".mycelium" / "plugin-root").write_text(f"{PLUGIN_ROOT}\n", encoding="utf-8")
    scripts_dir = PLUGIN_ROOT / "skills" / "core" / "scripts"
    for cmd in (
        (
            f'S="{scripts_dir}"; '
            'python3 "$S/setup_workflow.py" --target-dir . status; '
            'python3 "$S/register_value.py" --help'
        ),
        (
            'P=$(cat .mycelium/plugin-root); S="$P/skills/core/scripts"; '
            'python3 "$S/setup_workflow.py" --target-dir . status; '
            'python3 "$S/register_value.py" --help'
        ),
        (
            f'S="{scripts_dir}"; '
            'python3 "$S/record_living_entry.py" decision --title "Preserve source files"'
        ),
        (
            'P=$(cat .mycelium/plugin-root); S="$P/skills/core/scripts"; '
            'python3 "$S/record_living_entry.py" decision --title "Preserve source files"'
        ),
        (
            f'S="{scripts_dir}"; '
            'python3 "$S/register_value.py" --type float --mode local --title "if read eval ."'
        ),
    ):
        exe = _run_extractor(repo, cmd, "--check-execution")
        assert exe.returncode == 1, (cmd, exe.stdout, exe.stderr)
        post = _run_extractor(repo, cmd, "--check-post-action")
        assert post.returncode == 1, (cmd, post.stdout, post.stderr)
        append = _run_extractor(repo, cmd, "--append-to", os.devnull)
        assert append.returncode == 0 and append.stdout == "", (cmd, append.stdout)

    # Negative: command-start void/untrackable builtins MUST still refuse suppression.
    for cmd in (
        f'S="{scripts_dir}"; . ./evil.sh; python3 "$S/setup_workflow.py"',
        f'S="{scripts_dir}"; source ./evil.sh; python3 "$S/setup_workflow.py"',
        f'S="{scripts_dir}"; X=1 . ./evil.sh; python3 "$S/setup_workflow.py"',
        f'S="{scripts_dir}"; alias python3=evil; python3 "$S/setup_workflow.py"',
        f'S="{scripts_dir}"; trap "S=/evil" DEBUG; python3 "$S/setup_workflow.py"',
        f're"adonly" S=/evil; S="{scripts_dir}"; python3 "$S/setup_workflow.py"',
        f'builtin declare -n R=S; S="{scripts_dir}"; R=/evil; python3 "$S/setup_workflow.py"',
    ):
        exe = _run_extractor(repo, cmd, "--check-execution")
        assert exe.returncode == 0, (cmd, exe.stdout, exe.stderr)

    exec_cmd = f'S="{scripts_dir}"; exec 3>/dev/null; python3 "$S/setup_workflow.py"'
    assert (
        ev._variable_script_path(
            exec_cmd,
            exec_cmd.index("python3"),
            "$S/setup_workflow.py",
            repo,
            command_cwd=repo,
            raw_word='"$S/setup_workflow.py"',
        )
        is None
    )


def test_r2_p3_1_single_quoted_or_escaped_dollar_filename_is_missing_file(
    tmp_path: Path,
) -> None:
    repo = _make_repo(tmp_path)
    for cmd, expected_reason in (
        ("python3 'cost$usd.py'", "missing-file"),
        (r"python3 cost\$usd.py", "missing-file"),
        (r'python3 "cost\$usd.py"', "missing-file"),
        ("bash 'cost$usd.sh'", "missing-file"),
        ('python3 "$UNSET_DIR/foo.py"', "unresolved-variable"),
        ('bash "$UNSET_DIR/foo.sh"', "unresolved-variable"),
    ):
        res = _run_extractor(repo, cmd, "--append-to", os.devnull)
        assert res.returncode == 0, (cmd, res.stderr)
        payload = json.loads(res.stdout.strip())
        assert payload["unreadable_reason"] == expected_reason, (cmd, payload)


def test_r2_p3_2_workflow_debounce_comments_document_observed_transition_contract() -> None:
    post_action_src = (HOOKS_DIR / "mycelium-post-action.sh").read_text(encoding="utf-8")
    hook_lib_src = (HOOKS_DIR / "mycelium-hook-lib.sh").read_text(encoding="utf-8")
    assert "observed on an analysis run" in post_action_src
    assert "observed on an analysis run" in hook_lib_src


def test_explicit_export_path_does_not_void_managed_helper_vars(tmp_path: Path) -> None:
    """Live run: `root=$(cat .mycelium/plugin-root); s="$root/skills/core/scripts";
    export PATH="$PWD/.venv/bin:$PATH"; python3 "$s/claim_ledger.py" check`
    must keep `$s` resolved as a managed Mycelium helper without emitting script-unreadable skips."""
    repo = _make_repo(tmp_path)
    (repo / ".mycelium").mkdir(parents=True, exist_ok=True)
    (repo / ".mycelium" / "plugin-root").write_text(f"{PLUGIN_ROOT}\n", encoding="utf-8")

    for cmd in (
        (
            'root=$(cat .mycelium/plugin-root); s="$root/skills/core/scripts"; '
            'export PATH="$PWD/.venv/bin:$PATH"; python3 "$s/claim_ledger.py" check'
        ),
        (
            'root=$(cat .mycelium/plugin-root); s="$root/skills/core/scripts"; '
            'a=analysis/foo; d=.living/data; l=.living/claims.json; '
            'export PATH="$PWD/.venv/bin:$PATH"; python3 "${s}/dataset_source_check.py" validate'
        ),
        (
            'root=$(cat .mycelium/plugin-root); s="$root/skills/core/scripts"; '
            'export PATH="$PWD/.venv/bin:$PATH" LC_ALL=C; python3 $s/claim_access_binding.py check'
        ),
        (
            'root=$(cat .mycelium/plugin-root); s="$root/skills/core/scripts"; '
            'export FOO; python3 "$s/claim_ledger.py" check'
        ),
        # Codex review P3: variable name starting with `export` (e.g. `export_root`) is not `export`.
        (
            'export_root=$(cat .mycelium/plugin-root); s="$export_root/skills/core/scripts"; '
            'python3 "$s/claim_ledger.py" check'
        ),
    ):
        exe = _run_extractor(repo, cmd, "--check-execution")
        assert exe.returncode == 1, (cmd, exe.stdout, exe.stderr)
        append = _run_extractor(repo, cmd, "--append-to", os.devnull)
        assert append.returncode == 0 and append.stdout == "", (cmd, append.stdout)

    # Negative controls: mutations to `$s`, flagged/indirect/quoted/prefixed exports,
    # unquoted expansion on export RHS, and user analysis scripts must NOT be suppressed.
    for cmd in (
        (
            'root=$(cat .mycelium/plugin-root); s="$root/skills/core/scripts"; '
            'export s=/tmp/evil; python3 "$s/claim_ledger.py" check'
        ),
        (
            'root=$(cat .mycelium/plugin-root); s="$root/skills/core/scripts"; '
            'export PATH="$PWD/.venv/bin:$PATH" s=rel_evil; python3 "$s/claim_ledger.py" check'
        ),
        (
            'root=$(cat .mycelium/plugin-root); s="$root/skills/core/scripts"; '
            'export -n PATH; python3 "$s/claim_ledger.py" check'
        ),
        (
            'root=$(cat .mycelium/plugin-root); s="$root/skills/core/scripts"; '
            'export "$X"; python3 "$s/claim_ledger.py" check'
        ),
        (
            'root=$(cat .mycelium/plugin-root); s="$root/skills/core/scripts"; '
            'export A=$UNQUOTED; python3 "$s/claim_ledger.py" check'
        ),
        (
            'root=$(cat .mycelium/plugin-root); s="$root/skills/core/scripts"; '
            'ex"port" PATH="$PWD/.venv/bin:$PATH"; python3 "$s/claim_ledger.py" check'
        ),
        (
            'root=$(cat .mycelium/plugin-root); s="$root/skills/core/scripts"; '
            'X=1 export PATH="$PWD/.venv/bin:$PATH"; python3 "$s/claim_ledger.py" check'
        ),
        (
            'root=$(cat .mycelium/plugin-root); s="$root/skills/core/scripts"; '
            'export s+=extra; python3 "$s/claim_ledger.py" check'
        ),
        f'u="{repo}/analysis"; export PATH="$PWD/.venv/bin:$PATH"; python3 "$u/run.py"',
    ):
        exe = _run_extractor(repo, cmd, "--check-execution")
        assert exe.returncode == 0, (cmd, exe.stdout, exe.stderr)
