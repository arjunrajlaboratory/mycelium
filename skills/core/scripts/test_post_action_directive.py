"""What the post-action hook tells the agent, and what it records itself.

The directive used to inject a ten-step "MANDATORY ... Do Tier 1 NOW"
procedure after the first analysis run of each work cycle, and a "SESSION LOG
UPDATE" request after every analysis command. It now gives the facts the
agent cannot get elsewhere (where each kind of entry goes, the writer, the
registry command, the handoff headings, the session start) and one completion
criterion, and leaves the timing to the agent. The hook appends each run's
time, command and exit status to the session log itself; the agent adds only
a one-line note of what the runs showed.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.platform

HERE = Path(__file__).resolve().parent
HOOKS_DIR = HERE.parent / "hooks"
SKILL = HERE.parent / "SKILL.md"
PROTOCOL = "MYCELIUM POST-ACTION PROTOCOL"
HOSTS = ["claude", "codex", "antigravity-cli"]
ENTRY_RE = re.compile(r"^### \d\d:\d\d — ran `(?P<cmd>[^`\n]*)`$", re.M)


def _sid(host: str, name: str) -> str:
    if host.startswith("antigravity"):
        return "baf6d6f0-a6dc-4e26-adbc-3af2db710eb5-turn-0"
    return name


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    living = repo / ".living"
    living.mkdir()
    for name in ("learnings.md", "decisions.md", "conventions.md"):
        (living / name).write_text(f"# {name.split('.')[0].title()}\n")
    (living / "workflow.json").write_text('{"workflow": {"tool": "none"}}\n')
    qc = repo / "analysis" / "qc"
    qc.mkdir(parents=True)
    (qc / "mito_qc.py").write_text("print('mito ok')\n")
    git = ["git", "-C", str(repo), "-c", "user.email=t@e.invalid", "-c", "user.name=t"]
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "baseline"], check=True)
    return repo.resolve()


def _hook(host: str, name: str, repo: Path, payload: dict) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.startswith("MYCELIUM_")}
    env["MYCELIUM_HOOK_HOST"] = host
    env["MYCELIUM_KNOWLEDGE_DIR"] = str(repo.parent / "knowledge")
    res = subprocess.run([str(HOOKS_DIR / name)], cwd=repo,
                         input=json.dumps({"cwd": str(repo), **payload}),
                         text=True, capture_output=True, env=env, check=False, timeout=120)
    assert res.returncode == 0, res.stderr
    return res


def _start(host: str, repo: Path, sid: str) -> Path:
    _hook(host, "mycelium-health.sh", repo,
          {"source": "startup", "session_id": sid, "hook_event_name": "SessionStart"})
    runs = list((repo / ".mycelium" / "run").glob(f"*/{sid}"))
    assert len(runs) == 1, runs
    return runs[0]


def _edit(host: str, repo: Path, sid: str, text: str) -> None:
    script = repo / "analysis" / "qc" / "mito_qc.py"
    script.write_text(text)
    _hook(host, "mycelium-activity-tracker.sh", repo,
          {"session_id": sid, "hook_event_name": "PostToolUse", "tool_name": "Edit",
           "tool_input": {"file_path": str(script)}, "tool_response": {"success": True}})


def _run(host: str, repo: Path, sid: str, step: int, command: str | None = None) -> str:
    """An analysis command the host ran; returns its post-action context ("" if none)."""
    command = command or f"{shlex.quote(sys.executable)} analysis/qc/mito_qc.py"
    ran = subprocess.run(command, shell=True, cwd=repo, capture_output=True, text=True)
    assert ran.returncode == 0, ran.stderr
    out = _hook(host, "mycelium-post-action.sh", repo,
                {"session_id": sid, "hook_event_name": "PostToolUse", "tool_name": "Bash",
                 "tool_use_id": f"call-{step}", "tool_input": {"command": command},
                 "tool_response": {"exit_code": 0, "stdout": ran.stdout}}).stdout
    if not out.strip():
        return ""
    return _context(json.loads(out))


def _context(emitted: dict) -> str:
    if "hookSpecificOutput" in emitted:
        return emitted["hookSpecificOutput"].get("additionalContext", "")
    return emitted.get("additionalContext") or emitted.get("systemMessage") or json.dumps(emitted)


def _log_path(run: Path) -> Path:
    return Path((run / "active-session-log.tmp").read_text().splitlines()[0])


def _first_directive(host: str, tmp_path: Path) -> tuple[str, Path, Path]:
    repo = _repo(tmp_path)
    sid = _sid(host, "directive")
    run = _start(host, repo, sid)
    _edit(host, repo, sid, "print('mito ok v2')\n")
    context = _run(host, repo, sid, 1)
    assert PROTOCOL in context, context
    return context, repo, run


@pytest.mark.parametrize("host", HOSTS)
def test_directive_has_no_boosters_or_fixed_step_order(tmp_path, host):
    context, _, _ = _first_directive(host, tmp_path)
    for phrase in ("MANDATORY", "IMPORTANT", "before continuing", "TIER 1", "TIER 2",
                   "Tier 1", "Do Tier"):
        assert phrase not in context, phrase
    assert not re.search(r"\bNOW\b", context)
    # No numbered procedure: the old one ran 4, 5, 6, then 1, 2, 3, 7-10.
    assert not re.search(r"(?m)^\d+\. [A-Z ]+:", context)


@pytest.mark.parametrize("host", HOSTS)
def test_directive_states_one_completion_criterion_with_its_reason(tmp_path, host):
    context, _, _ = _first_directive(host, tmp_path)
    assert "Before this turn ends" in context
    # Why: the next session starts from these files, and Stop checks them.
    assert "next session starts from" in context
    assert "Stop checks" in context
    # Timing is the agent's.
    assert "up to you" in context


@pytest.mark.parametrize("host", HOSTS)
def test_directive_keeps_the_facts_the_agent_cannot_get_elsewhere(tmp_path, host):
    context, repo, run = _first_directive(host, tmp_path)
    # The routing rule and where each kind of entry goes.
    assert ".living/learnings.md" in context
    assert ".living/findings/" in context and "FINDINGS_REGISTRY.md" in context
    assert ".living/decisions.md" in context and "Supersedes" in context
    assert "ANALYSIS_MANIFEST.md" in context
    assert "todo/" in context
    # The checked writer and the exact-title rule, with its reason.
    assert "record_living_entry.py" in context and " global " in context
    assert "verbatim" in context and "grep" in context
    # The handoff path and headings.
    assert str(run / "last-session.md") in context
    for heading in ("## What was worked on", "## Key decisions made", "## Blockers & surprises",
                    "## Current state", "## Next steps"):
        assert heading in context
    # The subagent rule and the single full description.
    assert "If you are a subagent" in context
    assert "learnings and decisions only" in context
    assert "Post-Action Hook Protocol" in context


@pytest.mark.parametrize("host", HOSTS)
def test_git_log_hint_carries_the_real_session_start(tmp_path, host):
    context, _, run = _first_directive(host, tmp_path)
    start = (run / "session-start-ts.tmp").read_text().split()[0]
    assert start.isdigit()
    assert f"git log --since=@{start}" in context
    assert "<session-start>" not in context


def test_skill_section_is_the_single_full_description():
    skill = SKILL.read_text(encoding="utf-8")
    section = skill[skill.index("## Post-Action Hook Protocol"):skill.index("### Automated Enforcement")]
    # The items the two copies used to disagree on are all in the skill.
    for item in ("validate_structure.py", "todo/", ".living/findings/", "FINDINGS_REGISTRY.md",
                 "LOG_REGISTRY", "record_living_entry.py"):
        assert item in section, item
    # Stated as a completion criterion, without boosters or the placeholder.
    assert "Before the turn ends" in section
    assert "<session-start" not in section
    assert "Execute after ANY" not in section
    assert "--since=@" in section


@pytest.mark.parametrize("host", ["claude", "codex"])
def test_hook_appends_each_run_to_the_session_log(tmp_path, host):
    repo = _repo(tmp_path)
    sid = _sid(host, "log-lines")
    run = _start(host, repo, sid)
    log = _log_path(run)
    _edit(host, repo, sid, "print('mito ok v2')\n")
    first = _run(host, repo, sid, 1)
    second = _run(host, repo, sid, 2)

    text = log.read_text()
    entries = ENTRY_RE.findall(text)
    assert len(entries) == 2, text
    assert all(cmd.endswith("analysis/qc/mito_qc.py") for cmd in entries), entries
    assert text.count("\n- Exit: 0\n") == 2, text
    # The YAML header Stop finalizes is untouched.
    assert text.startswith("---\nsession_id: ")

    # The agent is asked for a one-line note once per cycle, not per command.
    for context in (first, second):
        assert "SESSION LOG UPDATE" not in context
    assert str(log) in first and "one-line" in first
    assert str(log) not in second


@pytest.mark.parametrize("host", ["claude", "codex"])
def test_logged_command_is_redacted_and_one_line(tmp_path, host):
    repo = _repo(tmp_path)
    sid = _sid(host, "redacted")
    run = _start(host, repo, sid)
    py = shlex.quote(sys.executable)
    _run(host, repo, sid, 1,
         f"HF_TOKEN=s3cretvalue {py} analysis/qc/mito_qc.py --label private-cohort-x\n echo done")
    text = _log_path(run).read_text()
    assert "s3cretvalue" not in text
    assert "private-cohort-x" not in text
    (entry,) = ENTRY_RE.findall(text)
    assert "analysis/qc/mito_qc.py" in entry
    assert "\n" not in entry


@pytest.mark.parametrize("host", ["claude", "codex"])
def test_hook_written_log_lines_do_not_satisfy_stop(tmp_path, host):
    repo = _repo(tmp_path)
    sid = _sid(host, "log-not-living")
    run = _start(host, repo, sid)
    _edit(host, repo, sid, "print('mito ok v2')\n")
    _run(host, repo, sid, 1)
    assert ENTRY_RE.search(_log_path(run).read_text())
    res = _hook(host, "mycelium-stop-check.sh", repo,
                {"session_id": sid, "hook_event_name": "Stop", "stop_hook_active": False})
    assert json.loads(res.stdout).get("decision") == "block"


def test_logged_command_is_capped_and_never_breaks_its_heading():
    sys.path.insert(0, str(HERE))
    import extract_data_lineage_event as ev

    script = Path("analysis/qc/mito_qc.py")
    long_cmd = "python3 analysis/qc/mito_qc.py " + " ".join(["--n 5"] * 60) + " `whoami`"
    line = ev.session_log_command(long_cmd, [(script, None, None)],
                                  [{"script_word": "analysis/qc/mito_qc.py"}])
    assert len(line) <= ev.SESSION_LOG_COMMAND_CHARS
    assert line.endswith("…") and "`" not in line and "\n" not in line
    assert line.startswith("python3 analysis/qc/mito_qc.py")
