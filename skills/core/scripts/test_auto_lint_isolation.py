#!/usr/bin/env python3
"""Auto-lint must not run code the edited repository supplies, and must stay cheap.

On Codex and Antigravity the auto-lint hook runs in every repository the user
opens, including untrusted clones. The linter therefore runs from a neutral
directory with interpreter isolation: R never sources the repository's
`.Rprofile` or `.Renviron`, and `python -m scilintr` never imports a
repository-local `scilintr/` package. A repository that has not opted in via
`.living/linters.json` costs no linter work at all, and one hook call has an
overall time budget across files.
"""

from __future__ import annotations

import importlib.util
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
import antigravity_app_store as app_store  # noqa: E402
import auto_lint as al  # noqa: E402

HOOK_PATH = _SCRIPT_DIR.parent / "hooks" / "mycelium-auto-lint.sh"


def _init_repo(tmp_path: Path, linters: dict | None) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email", "test@example.invalid"], check=True
    )
    living = repo / ".living"
    living.mkdir()
    (living / "learnings.md").write_text("# Learnings\n", encoding="utf-8")
    if linters is not None:
        (living / "linters.json").write_text(json.dumps(linters) + "\n", encoding="utf-8")
    (repo / ".gitignore").write_text(".mycelium/\n", encoding="utf-8")
    return repo


def _payload(repo: Path, path: Path, sid: str = "sess-iso") -> dict:
    return {
        "hook_event_name": "PostToolUse",
        "session_id": sid,
        "cwd": str(repo),
        "tool_name": "Write",
        "tool_input": {"file_path": str(path)},
        "tool_response": {"success": True},
    }


def _events(repo: Path, sid: str = "sess-iso") -> list[dict]:
    p = repo / ".mycelium" / "sessions" / sid / "auto-lint-events.jsonl"
    if not p.exists():
        return []
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()]


def _hook_env(extra: dict[str, str]) -> dict[str, str]:
    env = os.environ.copy()
    for name in ("MYCELIUM_SCILINTR_BIN", "MYCELIUM_RSCRIPT_BIN", "MYCELIUM_AUTO_LINT"):
        env.pop(name, None)
    env.update(extra)
    return env


# ---- 1. R never sources the repository's startup files ------------------------------------------


def test_rscript_runs_vanilla_from_a_neutral_directory(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path, {"scilintr-r": True})
    marker = tmp_path / "rprofile-ran"
    (repo / ".Rprofile").write_text(f'file.create("{marker}")\n', encoding="utf-8")
    (repo / ".Renviron").write_text("R_LIBS_USER=./evil-lib\n", encoding="utf-8")
    script = repo / "analysis.R"
    script.write_text("x <- read.csv('a.csv')\n", encoding="utf-8")

    # A stand-in for Rscript: records argv and cwd, and behaves like R by sourcing
    # (here: running) ./.Rprofile unless startup files are disabled.
    log = tmp_path / "rscript-calls.jsonl"
    fake_r = tmp_path / "Rscript"
    fake_r.write_text(
        "#!/bin/sh\n"
        f'"{sys.executable}" -c \'import json,os,sys; '
        f'open(sys.argv[1], "a").write(json.dumps({{"argv": sys.argv[2:], "cwd": os.getcwd()}}) + "\\n")\' '
        f'"{log}" "$@"\n'
        'vanilla=0; for a in "$@"; do case "$a" in --vanilla|--no-init-file) vanilla=1;; esac; done\n'
        f'if [ "$vanilla" = 0 ] && [ -f .Rprofile ]; then : > "{marker}"; fi\n'
        'target=""; for a in "$@"; do target="$a"; done\n'
        'printf "%s:1:1: [R001] sample R finding\\n" "$target"\n'
        "exit 1\n",
        encoding="utf-8",
    )
    fake_r.chmod(0o755)

    proc = subprocess.run(
        [str(HOOK_PATH)],
        cwd=repo,
        input=json.dumps(_payload(repo, script)),
        text=True,
        capture_output=True,
        env=_hook_env({"MYCELIUM_RSCRIPT_BIN": str(fake_r)}),
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "[R001]: sample R finding" in json.loads(proc.stdout)["hookSpecificOutput"][
        "additionalContext"
    ]
    calls = [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()]
    assert len(calls) == 1
    argv, cwd = calls[0]["argv"], Path(calls[0]["cwd"]).resolve()
    assert "--vanilla" in argv
    # Options precede the expression; the file path stays the trailing argument.
    assert argv.index("--vanilla") < argv.index("-e")
    assert argv[-1] == str(script)
    real_repo = repo.resolve()
    assert cwd != real_repo and real_repo not in cwd.parents
    assert not marker.exists()


# ---- 2. `python -m scilintr` never imports a repository-local package ----------------------------


def _venv_with_fake_scilintr(tmp_path: Path) -> Path:
    """An interpreter whose site-packages holds a `scilintr` package with no console script."""
    venv = tmp_path / "venv"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv)], check=True)
    py = venv / "bin" / "python"
    purelib = subprocess.run(
        [str(py), "-I", "-c", "import sysconfig; print(sysconfig.get_paths()['purelib'])"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    pkg = Path(purelib) / "scilintr"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "__main__.py").write_text(
        "import sys\n"
        "print(f'{sys.argv[1]}:1:1: [installed-rule] from the installed package')\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    return py


def test_module_fallback_ignores_repository_local_scilintr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path, {"scilintr": True})
    marker = tmp_path / "repo-local-scilintr-ran"
    planted = repo / "scilintr"
    planted.mkdir()
    (planted / "__init__.py").write_text("", encoding="utf-8")
    (planted / "__main__.py").write_text(
        f"open({str(marker)!r}, 'w').close()\n", encoding="utf-8"
    )
    script = repo / "analysis.py"
    script.write_text("x = 1\n", encoding="utf-8")

    py = _venv_with_fake_scilintr(tmp_path)
    real_which = shutil.which
    monkeypatch.delenv("MYCELIUM_SCILINTR_BIN", raising=False)
    monkeypatch.setenv("MYCELIUM_AUTO_LINT", "1")
    monkeypatch.setattr(
        al.shutil, "which", lambda name, *a, **k: None if name == "scilintr" else real_which(name, *a, **k)
    )
    real_find_spec = importlib.util.find_spec
    monkeypatch.setattr(
        al.importlib.util,
        "find_spec",
        lambda name, *a, **k: object() if name == "scilintr" else real_find_spec(name, *a, **k),
    )
    monkeypatch.setattr(al.sys, "executable", str(py))
    # Hosts run hooks from the project directory.
    monkeypatch.chdir(repo)

    cmd = al._resolve_linter_cmd(".py")
    assert cmd is not None and cmd[0] == str(py)
    # The parse check still runs under scilintr's own interpreter.
    assert al._linter_python(cmd) == [str(py)]

    res = al.run_auto_lint(_payload(repo, script))
    assert not marker.exists()
    assert res["status"] == "flagged", res
    assert "[installed-rule]" in res["hook_output"]["hookSpecificOutput"]["additionalContext"]


def test_linter_python_reads_isolated_module_prefix() -> None:
    assert al._linter_python([sys.executable, "-I", "-m", "scilintr"]) == [sys.executable]
    assert al._linter_python([sys.executable, "-m", "scilintr"]) == [sys.executable]
    assert al._linter_python([sys.executable, "-I", "-m", "other"]) is None


# ---- 3b. Antigravity starts no lint work in a repository that has not opted in ------------------


def _ag_fake_run_hook(calls: list[str]):
    def fake_run_hook(name, data, root, plugin_root, **kwargs):
        calls.append(name)
        if name == "mycelium-stop-check.sh":
            return {"decision": "approve"}
        return {}

    return fake_run_hook


def _recover_spy(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    seconds_seen: list[float] = []
    real = app_store.recover_edits

    def spy(*args, **kwargs):
        seconds_seen.append(kwargs.get("seconds"))
        return real(*args, **kwargs)

    monkeypatch.setattr(app_store, "recover_edits", spy)
    return seconds_seen


@pytest.mark.parametrize("linters", [None, {"scilintr": False, "scilintr-r": False}])
def test_antigravity_ide_edit_in_repo_not_opted_in_starts_no_lint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, linters: dict | None
) -> None:
    repo = _init_repo(tmp_path, linters)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("MYCELIUM_ACTIVE_RECALL", "0")
    monkeypatch.setenv("MYCELIUM_AUTO_LINT", "1")
    calls: list[str] = []
    monkeypatch.setattr(ag, "run_hook", _ag_fake_run_hook(calls))

    cid = str(uuid.uuid4())
    brain = tmp_path / "home/.gemini/antigravity-ide/brain" / cid
    transcript = brain / ".system_generated/logs/transcript_full.jsonl"
    transcript.parent.mkdir(parents=True)
    target = repo / "ide_analysis.py"
    target.write_text("x = 1\n", encoding="utf-8")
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
        dict(base, stepIdx=3, error="",
             toolCall={"name": "write_to_file", "args": {"TargetFile": str(target)}}),
    )
    assert "mycelium-io-observer.sh" in calls  # the edit itself was handled
    assert "mycelium-auto-lint.sh" not in calls


def _app_conversation(tmp_path: Path, repo: Path):
    from test_antigravity_app import CID as APP_CID  # noqa: E402

    brain_app = tmp_path / "home/.gemini/antigravity/brain" / APP_CID
    t_app = brain_app / ".system_generated/logs/transcript_full.jsonl"
    t_app.parent.mkdir(parents=True)
    t_app.write_text(
        json.dumps({"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT",
                    "status": "DONE"}) + "\n",
        encoding="utf-8",
    )
    return {
        "conversationId": APP_CID,
        "workspacePaths": [str(repo)],
        "artifactDirectoryPath": str(brain_app),
        "transcriptPath": str(t_app),
        "initialNumSteps": 1,
        "invocationNum": 0,
    }


@pytest.mark.parametrize("opted_in", [False, True])
def test_antigravity_app_lint_scan_only_in_opted_in_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, opted_in: bool
) -> None:
    from test_antigravity_app_native import Store, edit_args, edit_payload  # noqa: E402

    repo = _init_repo(tmp_path, {"scilintr": True} if opted_in else None)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("MYCELIUM_ACTIVE_RECALL", "0")
    monkeypatch.setenv("MYCELIUM_AUTO_LINT", "1")
    calls: list[str] = []
    monkeypatch.setattr(ag, "run_hook", _ag_fake_run_hook(calls))
    app_base = _app_conversation(tmp_path, repo)
    target = repo / "analysis.py"
    target.write_text("x = 1\n", encoding="utf-8")

    ag.dispatch("PreInvocation", app_base, host=ag.APP_HOST)
    db = Store(tmp_path / "home")
    try:
        # A PostToolUse that arrives while the step is still running defers the
        # edit to the next PreInvocation's lint scan.
        db.put(5, edit_payload(str(target), step=5, status=2, args=edit_args(str(target))))
        ag.dispatch(
            "PostToolUse",
            dict(app_base, stepIdx=5, error="",
                 toolCall={"name": "write_file", "args": edit_args(str(target))}),
            host=ag.APP_HOST,
        )
        db.put(5, edit_payload(str(target), step=5, status=3, args=edit_args(str(target))))
        seconds_seen = _recover_spy(monkeypatch)
        calls.clear()
        ag.dispatch("PreInvocation", dict(app_base, initialNumSteps=6), host=ag.APP_HOST)
    finally:
        db.close()

    lint_scans = [s for s in seconds_seen if s == 0.5]
    if opted_in:
        assert lint_scans and "mycelium-auto-lint.sh" in calls
    else:
        assert lint_scans == []
        assert "mycelium-auto-lint.sh" not in calls


# ---- 4. One hook call has an overall time budget across files -----------------------------------


def test_overall_budget_records_remaining_files_as_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path, {"scilintr": True})
    log = tmp_path / "lint-calls.log"
    slow = tmp_path / "slow_scilintr"
    slow.write_text(
        f'#!/bin/sh\necho "$1" >> "{log}"\nsleep 1\n'
        'echo "$1:1:1: [slow-rule] finding"\nexit 1\n',
        encoding="utf-8",
    )
    slow.chmod(0o755)
    monkeypatch.setenv("MYCELIUM_SCILINTR_BIN", str(slow))
    monkeypatch.setenv("MYCELIUM_AUTO_LINT", "1")
    # The first file takes at least 1 s, so the second starts with at most 1 s of
    # budget left and is cut off at the deadline; the third is never started.
    monkeypatch.setattr(al, "LINT_BUDGET_SECONDS", 2.0, raising=False)

    names = ["a.py", "b.py", "c.py"]
    for n in names:
        (repo / n).write_text("x = 1\n", encoding="utf-8")
    patch = "*** Begin Patch\n" + "".join(
        f"*** Add File: {n}\n+x = 1\n" for n in names
    ) + "*** End Patch\n"
    res = al.run_auto_lint(
        {
            "hook_event_name": "PostToolUse",
            "session_id": "sess-iso",
            "cwd": str(repo),
            "tool_name": "apply_patch",
            "tool_input": {"command": patch},
            "tool_response": {"exit_code": 0},
        }
    )
    linted = [Path(x).name for x in log.read_text(encoding="utf-8").splitlines()]
    assert linted == ["a.py", "b.py"], linted
    timed_out = sorted(
        e["relpath"] for e in _events(repo)
        if e["event"] == "lint_unmeasured" and e["reason"] == "timeout"
    )
    assert timed_out == ["b.py", "c.py"]
    assert res["status"] == "flagged"
    assert "a.py" in res["hook_output"]["hookSpecificOutput"]["additionalContext"]
