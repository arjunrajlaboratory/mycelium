#!/usr/bin/env python3
"""Tests for Pillar B: Diff-scoped auto-scilintr (auto_lint.py & host wiring)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

pytestmark = pytest.mark.platform

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import antigravity_hooks as ag  # noqa: E402
import auto_lint as al  # noqa: E402

HOOK_PATH = _SCRIPT_DIR.parent / "hooks" / "mycelium-auto-lint.sh"
PLUGIN_ROOT = _SCRIPT_DIR.parents[2]
CODEX_DISPATCH = PLUGIN_ROOT / "hooks" / "mycelium-codex-dispatch.sh"


def _init_repo(
    tmp_path: Path, *, commit: bool = True, enable_linters: bool = True
) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.name", "Test"], check=True
    )
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email", "test@example.invalid"],
        check=True,
    )
    living = repo / ".living"
    living.mkdir()
    (living / "learnings.md").write_text("# Learnings\n", encoding="utf-8")
    if enable_linters:
        (living / "linters.json").write_text(
            json.dumps({"linters": {"scilintr": True, "scilintr-r": True}}, indent=2)
            + "\n",
            encoding="utf-8",
        )
    (repo / ".gitignore").write_text(".mycelium/\n", encoding="utf-8")
    if commit:
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
        subprocess.run(
            ["git", "-C", str(repo), "commit", "-qm", "init"], check=True
        )
    return repo


def _run_hook_script(
    repo: Path,
    payload: dict,
    *,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [str(HOOK_PATH)],
        cwd=repo,
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        env=env,
        check=False,
    )


def _read_events(repo: Path, session_id: str) -> list[dict]:
    p = repo / ".mycelium" / "sessions" / session_id / "auto-lint-events.jsonl"
    if not p.exists():
        return []
    return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]


@pytest.mark.skipif(shutil.which("scilintr") is None, reason="scilintr CLI not installed")
def test_untracked_python_script_catches_all_four_scientific_rules(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    analysis = repo / "analysis"
    analysis.mkdir()
    script = analysis / "run_model.py"
    script.write_text(
        "import pandas as pd\n"
        "try:\n"
        "    x = 1\n"
        "except Exception:\n"
        "    raise\n"
        "df = pd.merge(a, b)\n"
        "km = KMeans(n_clusters=3)\n"
        "y = obs.iloc[:, 0]\n",
        encoding="utf-8",
    )

    proc = _run_hook_script(
        repo,
        {
            "hook_event_name": "PostToolUse",
            "session_id": "sess-untracked",
            "cwd": str(repo),
            "tool_name": "Write",
            "tool_input": {"file_path": str(script)},
            "tool_response": {"success": True},
        },
    )
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert out["hookSpecificOutput"]["hookEventName"] == "PostToolUse"
    ctx = out["hookSpecificOutput"]["additionalContext"]
    assert "MYCELIUM AUTO-LINT (scilintr — analysis/run_model.py):" in ctx
    for rule in (
        "broad-exception",
        "unchecked-merge",
        "unseeded-stochastic",
        "positional-metadata-access",
    ):
        assert f"[{rule}]" in ctx


@pytest.mark.skipif(shutil.which("scilintr") is None, reason="scilintr CLI not installed")
def test_untracked_python_caps_at_top_five_findings(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    script = repo / "many_faults.py"
    lines = ["import pandas as pd"]
    for i in range(7):
        lines.append(f"df{i} = pd.merge(a{i}, b{i})")
    script.write_text("\n".join(lines) + "\n", encoding="utf-8")

    proc = _run_hook_script(
        repo,
        {
            "hook_event_name": "PostToolUse",
            "session_id": "sess-cap5",
            "cwd": str(repo),
            "tool_name": "Write",
            "tool_input": {"file_path": str(script)},
        },
    )
    assert proc.returncode == 0, proc.stderr
    ctx = json.loads(proc.stdout)["hookSpecificOutput"]["additionalContext"]
    assert ctx.count("[unchecked-merge]") == 5
    assert "(+ 2 more)" in ctx


@pytest.mark.skipif(shutil.which("scilintr") is None, reason="scilintr CLI not installed")
def test_diff_scoping_ignores_unrelated_clean_edit_and_flags_touched_hunk(
    tmp_path: Path,
) -> None:
    repo = _init_repo(tmp_path)
    script = repo / "pipeline.py"
    base_lines = [f"# line {i}" for i in range(1, 45)]
    # Pre-existing faults at lines 25 and 40 committed to HEAD
    base_lines[24] = "df = pd.merge(a, b)"  # line 25
    base_lines[39] = "y = obs.iloc[:, 0]"  # line 40
    script.write_text("\n".join(base_lines) + "\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "pipeline.py"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-qm", "add baseline"], check=True
    )

    # 1. No diff relative to HEAD -> 0 bytes
    proc_clean_head = _run_hook_script(
        repo,
        {
            "hook_event_name": "PostToolUse",
            "session_id": "sess-diff",
            "cwd": str(repo),
            "tool_name": "Edit",
            "tool_input": {"file_path": str(script)},
        },
    )
    assert proc_clean_head.returncode == 0
    assert proc_clean_head.stdout == ""

    # 2. Edit line 3 (clean comment) only -> 0 bytes despite pre-existing faults at L25, L40
    edited = list(base_lines)
    edited[2] = "print('step 1')"  # line 3
    script.write_text("\n".join(edited) + "\n", encoding="utf-8")
    proc_clean_hunk = _run_hook_script(
        repo,
        {
            "hook_event_name": "PostToolUse",
            "session_id": "sess-diff",
            "cwd": str(repo),
            "tool_name": "Edit",
            "tool_input": {"file_path": str(script)},
        },
    )
    assert proc_clean_hunk.returncode == 0
    assert proc_clean_hunk.stdout == ""

    # 3. Edit line 25 -> fires ONLY L25 [unchecked-merge], NOT L40 [positional-metadata-access]
    edited[24] = "df = pd.merge(a, c)"  # line 25 modified
    script.write_text("\n".join(edited) + "\n", encoding="utf-8")
    proc_touched = _run_hook_script(
        repo,
        {
            "hook_event_name": "PostToolUse",
            "session_id": "sess-diff",
            "cwd": str(repo),
            "tool_name": "Edit",
            "tool_input": {"file_path": str(script)},
        },
    )
    assert proc_touched.returncode == 0
    ctx = json.loads(proc_touched.stdout)["hookSpecificOutput"]["additionalContext"]
    assert "L25 [unchecked-merge]" in ctx
    assert "positional-metadata-access" not in ctx

    # 4. Edit an unrelated line 10 while L25 is unchanged -> deduplicated (no spam)
    edited[9] = "print('unrelated')"  # line 10
    script.write_text("\n".join(edited) + "\n", encoding="utf-8")
    proc_dedupe = _run_hook_script(
        repo,
        {
            "hook_event_name": "PostToolUse",
            "session_id": "sess-diff",
            "cwd": str(repo),
            "tool_name": "Edit",
            "tool_input": {"file_path": str(script)},
        },
    )
    assert proc_dedupe.returncode == 0
    assert proc_dedupe.stdout == ""

    # 5. Re-edit line 25 itself (e.g. changing args without fixing) -> re-emits cleanly
    edited[24] = "df = pd.merge(a, d)"  # line_hash changes
    script.write_text("\n".join(edited) + "\n", encoding="utf-8")
    proc_reedit = _run_hook_script(
        repo,
        {
            "hook_event_name": "PostToolUse",
            "session_id": "sess-diff",
            "cwd": str(repo),
            "tool_name": "Edit",
            "tool_input": {"file_path": str(script)},
        },
    )
    assert proc_reedit.returncode == 0
    ctx_re = json.loads(proc_reedit.stdout)["hookSpecificOutput"]["additionalContext"]
    assert "L25 [unchecked-merge]" in ctx_re


@pytest.mark.skipif(shutil.which("scilintr") is None, reason="scilintr CLI not installed")
def test_resolution_tracking_logs_fixed_and_waived_events(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    script = repo / "resolve_me.py"
    script.write_text(
        "import pandas as pd\n"
        "df = pd.merge(a, b)\n"
        "x1 = 1\n"
        "x2 = 2\n"
        "x3 = 3\n"
        "x4 = 4\n"
        "x5 = 5\n"
        "km = KMeans(n_clusters=3)\n",
        encoding="utf-8",
    )
    sid = "sess-resolve"
    payload = {
        "hook_event_name": "PostToolUse",
        "session_id": sid,
        "cwd": str(repo),
        "tool_name": "Write",
        "tool_input": {"file_path": str(script)},
    }
    p1 = _run_hook_script(repo, payload)
    assert p1.returncode == 0
    ctx1 = json.loads(p1.stdout)["hookSpecificOutput"]["additionalContext"]
    assert "[unchecked-merge]" in ctx1
    assert "[unseeded-stochastic]" in ctx1

    # Fix unchecked-merge, waive unseeded-stochastic
    script.write_text(
        "import pandas as pd\n"
        "df = pd.merge(a, b, validate='one_to_one')\n"
        "x1 = 1\n"
        "x2 = 2\n"
        "x3 = 3\n"
        "x4 = 4\n"
        "x5 = 5\n"
        "# ANALYSIS_OK[random-seed-only]: sensitivity sweep uses fixed benchmark grid; checked in test\n"
        "km = KMeans(n_clusters=3)\n",
        encoding="utf-8",
    )
    p2 = _run_hook_script(repo, payload)
    assert p2.returncode == 0
    assert p2.stdout == ""

    events = _read_events(repo, sid)
    ev_types = [(e["event"], e.get("rule")) for e in events]
    assert ("flagged", None) in ev_types
    assert ("resolved_fixed", "unchecked-merge") in ev_types
    assert ("resolved_waived", "unseeded-stochastic") in ev_types


def test_pure_bash_skip_never_spawns_python_on_excluded_or_non_code_paths(
    tmp_path: Path,
) -> None:
    repo = _init_repo(tmp_path)
    bin_dir = tmp_path / "shim-bin"
    bin_dir.mkdir()
    log = tmp_path / "python.log"
    shim = bin_dir / "python3"
    shim.write_text(f"#!/bin/sh\necho launched >> '{log}'\nexit 1\n", encoding="utf-8")
    shim.chmod(0o755)
    env = {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}

    for rel in (
        "README.md",
        ".living/learnings.md",
        "tests/test_foo.py",
        "skills/foo.py",
        "conftest.py",
        "analysis/helper_test.py",
        "analysis/test_step.R",
        "data/table.pyc",
    ):
        proc = _run_hook_script(
            repo,
            {
                "hook_event_name": "PostToolUse",
                "cwd": str(repo),
                "tool_name": "Edit",
                "tool_input": {"file_path": str(repo / rel)},
            },
            extra_env=env,
        )
        assert proc.returncode == 0
        assert proc.stdout == ""

    # Kill switch also exits before python
    proc_off = _run_hook_script(
        repo,
        {
            "hook_event_name": "PostToolUse",
            "cwd": str(repo),
            "tool_name": "Edit",
            "tool_input": {"file_path": str(repo / "analysis.py")},
        },
        extra_env={**env, "MYCELIUM_AUTO_LINT": "0"},
    )
    assert proc_off.returncode == 0
    assert proc_off.stdout == ""
    assert not log.exists()


@pytest.mark.skipif(shutil.which("scilintr") is None, reason="scilintr CLI not installed")
def test_linters_json_opt_out_and_opt_in_and_kill_switch(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path, enable_linters=False)
    script = repo / "analysis.py"
    script.write_text("df = pd.merge(a, b)\n", encoding="utf-8")
    payload = {
        "hook_event_name": "PostToolUse",
        "session_id": "sess-policy",
        "cwd": str(repo),
        "tool_name": "Write",
        "tool_input": {"file_path": str(script)},
    }

    # Undecided (absent .living/linters.json) stays off until repo opts in
    res_undecided = al.run_auto_lint({**payload, "session_id": "sess-undecided"})
    assert res_undecided["hook_output"] is None

    # Explicit opt-out in .living/linters.json
    (repo / ".living" / "linters.json").write_text(
        json.dumps({"linters": {"scilintr": False, "scilintr-r": True}}),
        encoding="utf-8",
    )
    res_off = al.run_auto_lint(payload)
    assert res_off["hook_output"] is None

    # Invalid JSON fails safe/off (disabled)
    (repo / ".living" / "linters.json").write_text("{broken", encoding="utf-8")
    res_bad_json = al.run_auto_lint({**payload, "session_id": "sess-bad-json"})
    assert res_bad_json["hook_output"] is None

    # Explicit opt-in enables auto-lint
    (repo / ".living" / "linters.json").write_text(
        json.dumps({"linters": {"scilintr": True}}),
        encoding="utf-8",
    )
    res_on = al.run_auto_lint(payload)
    assert res_on["hook_output"] is not None

    # Global kill-switch overrides repo opt-in
    proc_kill = _run_hook_script(
        repo,
        {**payload, "session_id": "sess-kill"},
        extra_env={"MYCELIUM_AUTO_LINT": "0"},
    )
    assert proc_kill.returncode == 0
    assert proc_kill.stdout == ""

    # Missing scilintr binary fails open silently
    proc_missing = _run_hook_script(
        repo,
        {**payload, "session_id": "sess-missing-bin"},
        extra_env={"MYCELIUM_SCILINTR_BIN": "nonexistent_scilintr_binary_xyz"},
    )
    assert proc_missing.returncode == 0
    assert proc_missing.stdout == ""


@pytest.mark.skipif(shutil.which("scilintr") is None, reason="scilintr CLI not installed")
def test_codex_apply_patch_and_multiedit_and_failed_tool_response(
    tmp_path: Path,
) -> None:
    repo = _init_repo(tmp_path)
    (repo / "src").mkdir()
    target = repo / "src" / "model.py"
    target.write_text("df = pd.merge(a, b)\n", encoding="utf-8")

    patch = """*** Begin Patch
*** Add File: src/model.py
+df = pd.merge(a, b)
*** End Patch"""

    # Failed apply_patch must be ignored
    failed = subprocess.run(
        [str(CODEX_DISPATCH), "mycelium-auto-lint.sh"],
        cwd=repo,
        input=json.dumps(
            {
                "hook_event_name": "PostToolUse",
                "session_id": "codex-fail",
                "cwd": str(repo),
                "tool_name": "apply_patch",
                "tool_input": {"command": patch},
                "tool_response": {"exit_code": 1, "output": "patch failed"},
            }
        ),
        text=True,
        capture_output=True,
        env={**os.environ, "PLUGIN_ROOT": str(PLUGIN_ROOT)},
        check=False,
    )
    assert failed.returncode == 0
    assert failed.stdout == ""

    # Successful apply_patch through codex dispatcher
    ok = subprocess.run(
        [str(CODEX_DISPATCH), "mycelium-auto-lint.sh"],
        cwd=repo,
        input=json.dumps(
            {
                "hook_event_name": "PostToolUse",
                "session_id": "codex-ok",
                "cwd": str(repo),
                "tool_name": "apply_patch",
                "tool_input": {"command": patch},
                "tool_response": {"exit_code": 0},
            }
        ),
        text=True,
        capture_output=True,
        env={**os.environ, "PLUGIN_ROOT": str(PLUGIN_ROOT)},
        check=False,
    )
    assert ok.returncode == 0, ok.stderr
    ctx = json.loads(ok.stdout)["hookSpecificOutput"]["additionalContext"]
    assert "src/model.py" in ctx
    assert "[unchecked-merge]" in ctx

    # Claude MultiEdit
    other = repo / "src" / "other.py"
    other.write_text("y = obs.iloc[:, 0]\n", encoding="utf-8")
    multi_res = al.run_auto_lint(
        {
            "hook_event_name": "PostToolUse",
            "session_id": "claude-multi",
            "cwd": str(repo),
            "tool_name": "MultiEdit",
            "tool_input": {
                "edits": [{"file_path": str(other), "old_string": "a", "new_string": "b"}]
            },
            "tool_response": {"success": True},
        }
    )
    assert multi_res["hook_output"] is not None
    assert "positional-metadata-access" in multi_res["hook_output"]["hookSpecificOutput"]["additionalContext"]


def test_symlink_safety_refuses_symlinked_target_and_living(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    outside = tmp_path / "outside.py"
    outside.write_text("df = pd.merge(a, b)\n", encoding="utf-8")
    link = repo / "linked.py"
    link.symlink_to(outside)

    res = al.run_auto_lint(
        {
            "hook_event_name": "PostToolUse",
            "session_id": "sess-sym",
            "cwd": str(repo),
            "tool_name": "Write",
            "tool_input": {"file_path": str(link)},
        }
    )
    assert res["hook_output"] is None


def test_r_script_linting_with_rscript_shim_and_opt_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path)
    r_file = repo / "analysis.R"
    r_file.write_text("x <- read.csv('a.csv')\n", encoding="utf-8")

    fake_r = tmp_path / "Rscript"
    fake_r.write_text(
        "#!/bin/sh\n"
        'target=""\n'
        'for a in "$@"; do target="$a"; done\n'
        'printf "%s:1:1: [R001] sample R finding\\n" "$target"\n'
        "exit 1\n",
        encoding="utf-8",
    )
    fake_r.chmod(0o755)
    monkeypatch.setenv("MYCELIUM_RSCRIPT_BIN", str(fake_r))

    res = al.run_auto_lint(
        {
            "hook_event_name": "PostToolUse",
            "session_id": "sess-r",
            "cwd": str(repo),
            "tool_name": "Write",
            "tool_input": {"file_path": str(r_file)},
        }
    )
    assert res["hook_output"] is not None
    assert "[R001]: sample R finding" in res["hook_output"]["hookSpecificOutput"]["additionalContext"]

    # Opt-out via scilintr-r: false
    (repo / ".living" / "linters.json").write_text(
        json.dumps({"linters": {"scilintr-r": False}}), encoding="utf-8"
    )
    res_off = al.run_auto_lint(
        {
            "hook_event_name": "PostToolUse",
            "session_id": "sess-r2",
            "cwd": str(repo),
            "tool_name": "Write",
            "tool_input": {"file_path": str(r_file)},
        }
    )
    assert res_off["hook_output"] is None


@pytest.mark.skipif(shutil.which("scilintr") is None, reason="scilintr CLI not installed")
def test_antigravity_ide_and_app_edit_surface_auto_lint_without_blocking_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path, commit=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("MYCELIUM_ACTIVE_RECALL", "0")

    def fake_run_hook(name, data, root, plugin_root, **kwargs):
        if name == "mycelium-auto-lint.sh":
            res = al.run_auto_lint(data)
            return res.get("hook_output") or {}
        if name == "mycelium-stop-check.sh":
            return {"decision": "approve"}
        return {}

    monkeypatch.setattr(ag, "run_hook", fake_run_hook)

    # 1. IDE edit path
    cid = str(uuid.uuid4())
    brain = tmp_path / "home/.gemini/antigravity-ide/brain" / cid
    transcript = brain / ".system_generated/logs/transcript_full.jsonl"
    transcript.parent.mkdir(parents=True)
    target = repo / "ide_analysis.py"
    target.write_text("df = pd.merge(a, b)\n", encoding="utf-8")
    records = [
        {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE"},
        {"step_index": 3, "source": "MODEL", "type": "CODE_ACTION", "status": "DONE"},
    ]
    transcript.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    base = {
        "conversationId": cid,
        "workspacePaths": [str(repo)],
        "artifactDirectoryPath": str(brain),
        "transcriptPath": str(transcript),
        "initialNumSteps": 1,
        "invocationNum": 0,
    }
    ag.dispatch("PreInvocation", base)
    ag.dispatch(
        "PostToolUse",
        dict(
            base,
            stepIdx=3,
            error="",
            toolCall={"name": "write_to_file", "args": {"TargetFile": str(target)}},
        ),
    )

    pre_next = ag.dispatch("PreInvocation", dict(base, initialNumSteps=4))
    msg = pre_next["injectSteps"][0]["ephemeralMessage"]
    assert "MYCELIUM AUTO-LINT (scilintr — ide_analysis.py):" in msg
    assert "[unchecked-merge]" in msg

    # Stop MUST NOT block on auto-lint advisory
    stop_res = ag.dispatch(
        "Stop",
        dict(base, fullyIdle=True, terminationReason="NO_TOOL_CALL", error=""),
    )
    assert stop_res.get("decision") != "block"

    # 2. App edit path (credit_app_edit)
    from test_antigravity_app import CID as APP_CID  # noqa: E402
    from test_antigravity_app_native import Store, edit_args, edit_payload  # noqa: E402

    brain_app = tmp_path / "home/.gemini/antigravity/brain" / APP_CID
    t_app = brain_app / ".system_generated/logs/transcript_full.jsonl"
    t_app.parent.mkdir(parents=True)
    t_app.write_text(
        json.dumps({"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE"}) + "\n",
        encoding="utf-8",
    )
    app_target = repo / "app_analysis.py"
    app_target.write_text("y = obs.iloc[:, 0]\n", encoding="utf-8")
    app_base = {
        "conversationId": APP_CID,
        "workspacePaths": [str(repo)],
        "artifactDirectoryPath": str(brain_app),
        "transcriptPath": str(t_app),
        "initialNumSteps": 1,
        "invocationNum": 0,
    }
    ag.dispatch("PreInvocation", app_base, host=ag.APP_HOST)
    db = Store(tmp_path / "home")
    try:
        db.put(7, edit_payload(str(app_target), step=7, args=edit_args(str(app_target))))
        ag.dispatch(
            "PostToolUse",
            dict(
                app_base,
                stepIdx=7,
                error="",
                toolCall={"name": "write_file", "args": edit_args(str(app_target))},
            ),
            host=ag.APP_HOST,
        )
    finally:
        db.close()
    app_pre_next = ag.dispatch("PreInvocation", dict(app_base, initialNumSteps=8), host=ag.APP_HOST)
    app_msg = app_pre_next["injectSteps"][0]["ephemeralMessage"]
    assert "MYCELIUM AUTO-LINT (scilintr — app_analysis.py):" in app_msg
    assert "[positional-metadata-access]" in app_msg
    app_stop = ag.dispatch(
        "Stop",
        dict(app_base, fullyIdle=True, terminationReason="NO_TOOL_CALL", error=""),
        host=ag.APP_HOST,
    )
    assert app_stop.get("decision") != "block"


@pytest.mark.skipif(shutil.which("scilintr") is None, reason="scilintr CLI not installed")
def test_antigravity_app_pending_post_tool_use_lints_on_next_pre_invocation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When PostToolUse sees a RUNNING step (Pending), next PreInvocation must lint and clear cleanly."""
    from test_antigravity_app import CID as APP_CID  # noqa: E402
    from test_antigravity_app_native import Store, edit_args, edit_payload  # noqa: E402

    repo = _init_repo(tmp_path, commit=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("MYCELIUM_ACTIVE_RECALL", "0")

    def fake_run_hook(name, data, root, plugin_root, **kwargs):
        if name == "mycelium-auto-lint.sh":
            res = al.run_auto_lint(data)
            return res.get("hook_output") or {}
        if name == "mycelium-stop-check.sh":
            return {"decision": "approve"}
        return {}

    monkeypatch.setattr(ag, "run_hook", fake_run_hook)

    brain_app = tmp_path / "home/.gemini/antigravity/brain" / APP_CID
    t_app = brain_app / ".system_generated/logs/transcript_full.jsonl"
    t_app.parent.mkdir(parents=True)
    t_app.write_text(
        json.dumps({"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE"}) + "\n",
        encoding="utf-8",
    )
    target = repo / "analysis.py"
    target.write_text("df = pd.merge(a, b)\n", encoding="utf-8")
    app_base = {
        "conversationId": APP_CID,
        "workspacePaths": [str(repo)],
        "artifactDirectoryPath": str(brain_app),
        "transcriptPath": str(t_app),
        "initialNumSteps": 1,
        "invocationNum": 0,
    }
    ag.dispatch("PreInvocation", app_base, host=ag.APP_HOST)

    # Simulate PostToolUse arriving while step 5 is still RUNNING (status=2 = STATUS_RUNNING)
    db = Store(tmp_path / "home")
    try:
        db.put(5, edit_payload(str(target), step=5, status=2, args=edit_args(str(target))))
        ag.dispatch(
            "PostToolUse",
            dict(
                app_base,
                stepIdx=5,
                error="",
                toolCall={"name": "write_file", "args": edit_args(str(target))},
            ),
            host=ag.APP_HOST,
        )
        # Step completes to DONE (status=3 = STATUS_DONE) before the next PreInvocation
        db.put(5, edit_payload(str(target), step=5, status=3, args=edit_args(str(target))))
        pre2 = ag.dispatch("PreInvocation", dict(app_base, initialNumSteps=6), host=ag.APP_HOST)
        msg2 = pre2["injectSteps"][0]["ephemeralMessage"]
        assert "MYCELIUM AUTO-LINT (scilintr — analysis.py):" in msg2
        assert "[unchecked-merge]" in msg2

        # Follow-up clean edit clears MYCELIUM AUTO-LINT from turn["context"]
        target.write_text("df = pd.merge(a, b, validate='one_to_one')\n", encoding="utf-8")
        db.put(7, edit_payload(str(target), step=7, status=3, args=edit_args(str(target))))
        pre3 = ag.dispatch("PreInvocation", dict(app_base, initialNumSteps=8), host=ag.APP_HOST)
        msg3 = pre3["injectSteps"][0]["ephemeralMessage"]
        assert "MYCELIUM AUTO-LINT (scilintr — analysis.py):" not in msg3
    finally:
        db.close()

    stop_res = ag.dispatch(
        "Stop",
        dict(app_base, fullyIdle=True, terminationReason="NO_TOOL_CALL", error=""),
        host=ag.APP_HOST,
    )
    assert stop_res.get("decision") != "block"


@pytest.mark.skipif(shutil.which("scilintr") is None, reason="scilintr CLI not installed")
def test_bash_fast_path_allows_repos_nested_under_excluded_ancestor_names(
    tmp_path: Path,
) -> None:
    """Repos nested inside ancestor folders named docs/ or tests/ must still be linted."""
    nested_root = tmp_path / "docs" / "tests" / "repo"
    nested_root.parent.mkdir(parents=True)
    repo = _init_repo(nested_root.parent)
    analysis_dir = repo / "analysis"
    analysis_dir.mkdir()
    script = analysis_dir / "model.py"
    script.write_text("import pandas as pd\ndf = pd.merge(a, b)\n", encoding="utf-8")

    proc = _run_hook_script(
        repo,
        {
            "hook_event_name": "PostToolUse",
            "session_id": "sess-ancestor-docs",
            "cwd": str(repo),
            "tool_name": "Write",
            "tool_input": {"file_path": str(script)},
        },
    )
    assert proc.returncode == 0, proc.stderr
    ctx = json.loads(proc.stdout)["hookSpecificOutput"]["additionalContext"]
    assert "MYCELIUM AUTO-LINT (scilintr — analysis/model.py):" in ctx
    assert "[unchecked-merge]" in ctx

    # Also test cwd pointing to a subdirectory (not repo root)
    proc_sub = _run_hook_script(
        analysis_dir,
        {
            "hook_event_name": "PostToolUse",
            "session_id": "sess-ancestor-subdir",
            "cwd": str(analysis_dir),
            "tool_name": "Edit",
            "tool_input": {"file_path": str(script)},
        },
    )
    assert proc_sub.returncode == 0, proc_sub.stderr
    ctx_sub = json.loads(proc_sub.stdout)["hookSpecificOutput"]["additionalContext"]
    assert "[unchecked-merge]" in ctx_sub

    # Repo-relative tests/ folder must still be excluded cleanly
    tests_dir = repo / "tests"
    tests_dir.mkdir()
    test_file = tests_dir / "helper.py"
    test_file.write_text("import pandas as pd\ndf = pd.merge(a, b)\n", encoding="utf-8")
    proc_excluded = _run_hook_script(
        repo,
        {
            "hook_event_name": "PostToolUse",
            "session_id": "sess-rel-tests",
            "cwd": str(repo),
            "tool_name": "Write",
            "tool_input": {"file_path": str(test_file)},
        },
    )
    assert proc_excluded.returncode == 0
    assert proc_excluded.stdout == ""


def test_r_scilintr_exit_2_and_non01_stdout_fail_open_without_false_clean_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Missing R package (status=2) or non-0/1 crashes with stdout must return None."""
    assert "quit(status = 2)" in al._R_SCILINTR_EXPR

    repo = _init_repo(tmp_path)
    script = repo / "analysis.R"
    script.write_text("x <- read.csv('in.csv')\n", encoding="utf-8")

    # Seed pre-existing active finding in session state
    state_dir = repo / ".mycelium" / "sessions" / "sess-r-crash"
    state_dir.mkdir(parents=True)
    state_path = state_dir / "auto-lint-state.json"
    state_path.write_text(
        json.dumps(
            {
                "files": {
                    "analysis.R": {
                        "active_findings": [
                            {"line": 1, "rule": "unchecked-io", "msg": "old", "line_hash": "abc"}
                        ],
                        "emitted_keys": [["unchecked-io", 1, "abc"]],
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    fake_r = tmp_path / "fake_rscript.sh"
    fake_r.write_text(
        "#!/bin/sh\necho 'Loading required package: scilintr'\nexit 2\n",
        encoding="utf-8",
    )
    fake_r.chmod(0o755)
    monkeypatch.setenv("MYCELIUM_RSCRIPT_BIN", str(fake_r))

    assert al._run_scilintr([str(fake_r), "-e", al._R_SCILINTR_EXPR], script, ["x <- read.csv('in.csv')"]) is None

    res = al.run_auto_lint(
        {
            "cwd": str(repo),
            "session_id": "sess-r-crash",
            "hook_event_name": "PostToolUse",
            "tool_name": "Write",
            "tool_input": {"file_path": str(script)},
        }
    )
    # Not measured: no output, the earlier finding stays active, and the gap is
    # recorded as `lint_unmeasured` rather than silently skipped.
    assert res["status"] == "unmeasured"
    assert res["hook_output"] is None
    rows = [
        json.loads(line)
        for line in (state_dir / "auto-lint-events.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert [(r["event"], r["reason"], r["pending"]) for r in rows] == [
        ("lint_unmeasured", "linter_error", 1)
    ]
    assert json.loads(state_path.read_text(encoding="utf-8"))["files"]["analysis.R"][
        "active_findings"
    ][0]["rule"] == "unchecked-io"


def test_write_oserror_fallback_does_not_duplicate_output_or_events(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Disk write failure after state processing must not emit duplicate blocks or events."""
    repo = _init_repo(tmp_path)
    script = repo / "model.py"
    script.write_text("import pandas as pd\ndf = pd.merge(a, b)\n", encoding="utf-8")

    fake_scilintr = tmp_path / "fake_scilintr.sh"
    fake_scilintr.write_text(
        f"#!/bin/sh\necho '{script}:2:6: [unchecked-merge] pd.merge missing validate'\nexit 1\n",
        encoding="utf-8",
    )
    fake_scilintr.chmod(0o755)
    monkeypatch.setenv("MYCELIUM_SCILINTR_BIN", str(fake_scilintr))

    def fail_write(*args, **kwargs):
        raise OSError("simulated disk full")

    monkeypatch.setattr(al, "atomic_write_text", fail_write)

    res = al.run_auto_lint(
        {
            "cwd": str(repo),
            "session_id": "sess-write-err",
            "hook_event_name": "PostToolUse",
            "tool_name": "Write",
            "tool_input": {"file_path": str(script)},
        }
    )
    assert res["status"] == "flagged"
    assert res["flagged_count"] == 1
    assert len(res["events"]) == 1
    ctx = res["hook_output"]["hookSpecificOutput"]["additionalContext"]
    assert ctx.count("[unchecked-merge]") == 1


def test_sanitize_session_id_rejects_dot_and_dotdot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert al._sanitize_session_id(".") == ""
    assert al._sanitize_session_id("..") == ""

    repo = _init_repo(tmp_path)
    script = repo / "dot_sid.py"
    script.write_text("import pandas as pd\ndf = pd.merge(a, b)\n", encoding="utf-8")
    fake_scilintr = tmp_path / "fake_scilintr_dot.sh"
    fake_scilintr.write_text(
        f"#!/bin/sh\necho '{script}:2:6: [unchecked-merge] pd.merge missing validate'\nexit 1\n",
        encoding="utf-8",
    )
    fake_scilintr.chmod(0o755)
    monkeypatch.setenv("MYCELIUM_SCILINTR_BIN", str(fake_scilintr))

    res = al.run_auto_lint(
        {
            "cwd": str(repo),
            "session_id": ".",
            "hook_event_name": "PostToolUse",
            "tool_name": "Write",
            "tool_input": {"file_path": str(script)},
        }
    )
    assert res["status"] == "flagged"
    assert not (repo / ".mycelium" / "sessions" / "auto-lint-state.json").exists()
    assert (repo / ".mycelium" / "auto-lint-state.json").is_file()
