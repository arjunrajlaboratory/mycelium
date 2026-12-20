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
from datetime import datetime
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


def _hook(host: str, name: str, repo: Path, payload: dict, bash: str | None = None,
          **env_extra: str) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.startswith("MYCELIUM_")}
    env["MYCELIUM_HOOK_HOST"] = host
    env["MYCELIUM_KNOWLEDGE_DIR"] = str(repo.parent / "knowledge")
    # SessionStart launches the store checks detached; wait, so their notice
    # never lands in the middle of a test's state snapshot.
    env["MYCELIUM_KNOWLEDGE_AUDIT_WAIT"] = "1"
    env.update(env_extra)
    argv = [bash, str(HOOKS_DIR / name)] if bash else [str(HOOKS_DIR / name)]
    res = subprocess.run(argv, cwd=repo,
                         input=json.dumps({"cwd": str(repo), **payload}),
                         text=True, capture_output=True, env=env, check=False, timeout=120)
    assert res.returncode == 0, res.stderr
    return res


def _start(host: str, repo: Path, sid: str, bash: str | None = None) -> Path:
    _hook(host, "mycelium-health.sh", repo,
          {"source": "startup", "session_id": sid, "hook_event_name": "SessionStart"}, bash)
    runs = list((repo / ".mycelium" / "run").glob(f"*/{sid}"))
    assert len(runs) == 1, runs
    return runs[0]


def _edit(host: str, repo: Path, sid: str, text: str, bash: str | None = None) -> None:
    script = repo / "analysis" / "qc" / "mito_qc.py"
    script.write_text(text)
    _hook(host, "mycelium-activity-tracker.sh", repo,
          {"session_id": sid, "hook_event_name": "PostToolUse", "tool_name": "Edit",
           "tool_input": {"file_path": str(script)}, "tool_response": {"success": True}}, bash)


def _run(host: str, repo: Path, sid: str, step: int, command: str | None = None,
         bash: str | None = None, **env_extra: str) -> str:
    """An analysis command the host ran; returns its post-action context ("" if none)."""
    command = command or f"{shlex.quote(sys.executable)} analysis/qc/mito_qc.py"
    ran = subprocess.run(command, shell=True, cwd=repo, capture_output=True, text=True)
    assert ran.returncode == 0, ran.stderr
    out = _hook(host, "mycelium-post-action.sh", repo,
                {"session_id": sid, "hook_event_name": "PostToolUse", "tool_name": "Bash",
                 "tool_use_id": f"call-{step}", "tool_input": {"command": command},
                 "tool_response": {"exit_code": 0, "stdout": ran.stdout}},
                bash, **env_extra).stdout
    if not out.strip():
        return ""
    return _context(json.loads(out))


def _context(emitted: dict) -> str:
    if "hookSpecificOutput" in emitted:
        return emitted["hookSpecificOutput"].get("additionalContext", "")
    return emitted.get("additionalContext") or emitted.get("systemMessage") or json.dumps(emitted)


def _log_path(run: Path) -> Path:
    return Path((run / "active-session-log.tmp").read_text().splitlines()[0])


def _first_directive(host: str, tmp_path: Path, bash: str | None = None) -> tuple[str, Path, Path]:
    repo = _repo(tmp_path)
    sid = _sid(host, "directive")
    run = _start(host, repo, sid, bash)
    _edit(host, repo, sid, "print('mito ok v2')\n", bash)
    context = _run(host, repo, sid, 1, bash=bash)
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
    import re
    import shlex

    m_writer = re.search(r"Writer:\s*(python3 [^\n]+?) learning,", context)
    assert m_writer, context
    writer_argv = shlex.split(m_writer.group(1))
    assert writer_argv[0] == "python3"
    assert Path(writer_argv[1]).resolve() == (repo / ".mycelium" / "helper.py").resolve()
    assert writer_argv[2] == "record_living_entry"
    assert " global " in context
    # The audit matches titles the way the writer de-duplicates them, not by grep.
    assert "verbatim" in context and "case and punctuation" in context
    assert "grep" not in context
    # The handoff path and headings.
    assert str(run / "last-session.md") in context
    for heading in ("## What was worked on", "## Key decisions made", "## Blockers & surprises",
                    "## Current state", "## Next steps"):
        assert heading in context
    # The subagent rule and the single full description.
    assert "If you are a subagent" in context
    assert "learnings, decisions and findings only" in context
    assert "Post-Action Hook Protocol" in context


def _log_started_epoch(log: Path) -> int:
    started = next(line.split(":", 1)[1].strip() for line in log.read_text().splitlines()
                   if line.startswith("started:"))
    return int(datetime.strptime(started, "%Y-%m-%dT%H:%M:%S%z").timestamp())


@pytest.mark.parametrize("host", HOSTS)
def test_git_log_hint_carries_the_real_session_start(tmp_path, host):
    context, _, run = _first_directive(host, tmp_path)
    start = _log_started_epoch(_log_path(run))
    assert f"git log --since=@{start}" in context
    assert "<session-start>" not in context


def test_git_log_hint_trusts_the_logs_start_not_the_start_file(tmp_path):
    # session-start-ts.tmp can be stale or garbled; the owned log's validated
    # started: field is what Stop trusts too.
    repo = _repo(tmp_path)
    run = _start("claude", repo, "since-junk")
    (run / "session-start-ts.tmp").write_text("9999999999 junk\n")
    _edit("claude", repo, "since-junk", "print('mito ok v2')\n")
    context = _run("claude", repo, "since-junk", 1)
    assert "9999999999" not in context
    assert f"--since=@{_log_started_epoch(_log_path(run))}" in context


def test_git_log_hint_is_omitted_without_a_trustworthy_start(tmp_path):
    repo = _repo(tmp_path)
    run = _start("claude", repo, "since-none")
    log = _log_path(run)
    log.write_text(re.sub(r"(?m)^started: .*$", "started: not-a-time", log.read_text()))
    _edit("claude", repo, "since-none", "print('mito ok v2')\n")
    context = _run("claude", repo, "since-none", 1)
    assert PROTOCOL in context
    assert "--since" not in context


def _bash32() -> str | None:
    try:
        out = subprocess.run(["/bin/bash", "--version"], capture_output=True, text=True).stdout
    except OSError:
        return None
    return "/bin/bash" if "version 3." in out else None


@pytest.mark.skipif(_bash32() is None, reason="no bash 3.2 at /bin/bash")
def test_directive_names_the_private_handoff_under_bash_32(tmp_path):
    # Bash 3.2 keeps the backslash of an escaped slash in a replacement, so
    # the handoff path came out as .mycelium\/run/...; a variable is portable.
    context, _, run = _first_directive("claude", tmp_path, bash="/bin/bash")
    assert str(run / "last-session.md") in context
    assert "\\/" not in context


def test_skill_section_is_the_single_full_description():
    skill = SKILL.read_text(encoding="utf-8")
    section = skill[skill.index("## Post-Action Hook Protocol"):skill.index("## Automated Enforcement")]
    # The items the two copies used to disagree on are all in the skill.
    for item in (".mycelium/helper.py validate_structure", "todo/", ".living/findings/", "FINDINGS_REGISTRY.md",
                 "LOG_REGISTRY", ".mycelium/helper.py record_living_entry"):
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


def test_logged_label_is_capped_ascii_and_never_breaks_its_heading(tmp_path):
    sys.path.insert(0, str(HERE))
    import extract_data_lineage_event as ev

    repo = _repo(tmp_path)
    scripts = []
    for i in range(30):
        path = repo / "analysis" / f"step_{i:02d}_with_a_long_name" / "caf\u00e9_run.py"
        path.parent.mkdir(parents=True)
        path.write_text("print(1)\n")
        scripts.append((path, None, repo))
    line = ev.session_log_label(scripts, repo)
    assert len(line) <= ev.SESSION_LOG_COMMAND_CHARS
    assert line.isascii() and line.endswith("...")
    assert "`" not in line and "\n" not in line
    assert line.startswith("analysis/step_00_with_a_long_name/caf")


def _post(host: str, repo: Path, sid: str, payload: dict, **env_extra: str) -> str:
    out = _hook(host, "mycelium-post-action.sh", repo,
                {"session_id": sid, "tool_name": "Bash", "tool_use_id": "call-x", **payload},
                **env_extra).stdout
    return _context(json.loads(out)) if out.strip() else ""


def _entries(run: Path) -> list[tuple[str, str]]:
    text = _log_path(run).read_text()
    return re.findall(r"^### \d\d:\d\d \u2014 ran `([^`\n]*)`\n- Exit: (.*)$", text, re.M)


@pytest.mark.parametrize("encoding", ["ascii", "latin-1", "cp1252"])
def test_log_line_never_depends_on_the_output_encoding(tmp_path, encoding):
    # A non-UTF-8 stdout made the truncation mark raise (the detector exited
    # 70 and the hook did nothing) or wrote a stray byte into the log.
    repo = _repo(tmp_path)
    run = _start("claude", repo, "enc")
    _edit("claude", repo, "enc", "print('mito ok v2')\n")
    py = shlex.quote(sys.executable)
    # An ascii stdout cannot carry a non-ASCII command through the payload
    # decoder at all (every hook drops it; a separate, older issue).
    word = "cafe" if encoding == "ascii" else "caf\u00e9"
    command = f"{py} analysis/qc/mito_qc.py " + " ".join([f"--label {word}"] * 40)
    context = _run("claude", repo, "enc", 1, command,
                   PYTHONIOENCODING=encoding, LC_ALL="C", LANG="C")
    assert PROTOCOL in context
    ((label, status),) = _entries(run)
    assert label.isascii() and label == "analysis/qc/mito_qc.py", label
    assert status == "0"
    _log_path(run).read_bytes().decode("utf-8")


def test_long_label_is_truncated_in_ascii_under_an_ascii_stdout(tmp_path):
    repo = _repo(tmp_path)
    deep = repo / "analysis" / ("a_very_long_directory_name_" * 6) / "qc"
    deep.mkdir(parents=True)
    (deep / "mito_qc.py").write_text("print('ok')\n")
    run = _start("claude", repo, "enc-long")
    rel = deep.relative_to(repo) / "mito_qc.py"
    context = _run("claude", repo, "enc-long", 1, f"{shlex.quote(sys.executable)} {rel}",
                   PYTHONIOENCODING="ascii", LC_ALL="C", LANG="C")
    assert PROTOCOL in context
    ((label, _status),) = _entries(run)
    assert label.endswith("...") and label.isascii() and len(label) <= 120, label


def test_background_launch_is_logged_as_pending(tmp_path):
    repo = _repo(tmp_path)
    run = _start("claude", repo, "bg")
    _post("claude", repo, "bg", {
        "hook_event_name": "PostToolUse",
        "tool_input": {"command": "python3 analysis/qc/mito_qc.py", "run_in_background": True},
        "tool_response": {"backgroundTaskId": "bash_1"}})
    assert _entries(run) == [("analysis/qc/mito_qc.py", "pending (background job)")]


def test_claude_exit_status_is_never_read_from_the_commands_output(tmp_path):
    repo = _repo(tmp_path)
    run = _start("claude", repo, "stdout-exit")
    _post("claude", repo, "stdout-exit", {
        "hook_event_name": "PostToolUse",
        "tool_input": {"command": "python3 analysis/qc/mito_qc.py"},
        "tool_response": {"stdout": '{"exit_code": 7}', "stderr": ""}})
    assert _entries(run) == [("analysis/qc/mito_qc.py", "0")]


def test_codex_without_a_reported_status_logs_unknown(tmp_path):
    # Codex's Bash PostToolUse carries an empty tool_response.
    repo = _repo(tmp_path)
    run = _start("codex", repo, "codex-empty")
    _post("codex", repo, "codex-empty", {
        "hook_event_name": "PostToolUse",
        "tool_input": {"command": "python3 analysis/qc/mito_qc.py"}, "tool_response": ""})
    assert _entries(run) == [("analysis/qc/mito_qc.py", "unknown")]


def _state_snapshot(repo: Path) -> dict[str, bytes]:
    out = {}
    for root in (repo / ".mycelium", repo / ".living"):
        for path in sorted(root.rglob("*")):
            if path.is_file() and not path.name.endswith(".lock"):
                out[str(path.relative_to(repo))] = path.read_bytes()
    return out


@pytest.mark.parametrize("accepted_first", [False, True])
def test_claude_failure_event_never_touches_session_state(tmp_path, accepted_first):
    # Post-action is not registered for Claude's PostToolUseFailure (as on
    # main): the data tracker owns failed runs. Should a stale or hand-made
    # registration deliver one anyway, it must create no work, reopen no
    # transaction and log nothing, so a failed run never leads Stop to ask
    # for another .living/ update that main would not ask for.
    repo = _repo(tmp_path)
    run = _start("claude", repo, "failed")
    stop = {"session_id": "failed", "hook_event_name": "Stop", "stop_hook_active": False}
    if accepted_first:
        _edit("claude", repo, "failed", "print('mito ok v2')\n")
        with (repo / ".living" / "learnings.md").open("a") as handle:
            handle.write("\n### [2026-12-09] A lesson\n\n**Category**: gotcha\n")
        res = _hook("claude", "mycelium-stop-check.sh", repo, stop)
        assert json.loads(res.stdout or "{}").get("decision") != "block", res.stdout
    before = _state_snapshot(repo)
    context = _post("claude", repo, "failed", {
        "hook_event_name": "PostToolUseFailure",
        "tool_input": {"command": "python3 analysis/qc/mito_qc.py"},
        "error": "Exit code 3\nTraceback (most recent call last): ..."})
    assert context == ""
    assert _state_snapshot(repo) == before
    if not accepted_first:
        assert _entries(run) == []
    else:
        res = _hook("claude", "mycelium-stop-check.sh", repo, stop)
        assert json.loads(res.stdout or "{}").get("decision") != "block", res.stdout


@pytest.mark.parametrize("error", [
    "Permission to use Bash with command python3 analysis/qc/mito_qc.py has been denied.",
    "The user doesn't want to proceed with this tool use. The tool use was rejected.",
    "Command timed out",
    "",
])
def test_claude_failure_without_an_exit_code_is_not_logged(tmp_path, error):
    # A denied call never ran; an interruption has no status to report.
    repo = _repo(tmp_path)
    run = _start("claude", repo, "no-code")
    _post("claude", repo, "no-code", {
        "hook_event_name": "PostToolUseFailure",
        "tool_input": {"command": "python3 analysis/qc/mito_qc.py"}, "error": error})
    assert _entries(run) == []


def test_init_repo_keeps_post_action_off_the_failure_event(tmp_path):
    # Registrations stay as on main: existing repositories never rewrite
    # settings.local.json on a plugin update, and the data tracker already
    # owns PostToolUseFailure (and the reopen it may need).
    target = tmp_path / "proj"
    target.mkdir()
    subprocess.run(["git", "init", "-q", str(target)], check=True)
    subprocess.run([sys.executable, str(HERE / "init_repo.py"), "--target-dir", str(target)],
                   check=True, capture_output=True)
    hooks = json.loads((target / ".claude" / "settings.local.json").read_text())["hooks"]
    commands = [h["command"] for entry in hooks.get("PostToolUseFailure", [])
                if entry.get("matcher") == "Bash" for h in entry["hooks"]]
    assert any(c.endswith("mycelium-data-tracker.sh") for c in commands), commands
    assert not any(c.endswith("mycelium-post-action.sh") for c in commands), commands


def test_log_keeps_only_a_verified_repo_relative_script_label(tmp_path):
    repo = _repo(tmp_path)
    (repo / "analysis" / "qc" / "fit.py").write_text("print('fit')\n")
    run = _start("claude", repo, "privacy")
    missing = tmp_path / "private-cohort-x" / "analysis" / "fit_model.py"
    for command in (f"python3 analysis/qc/fit.py --subject 123456 --site 99173",
                    f"python3 {missing} --subject 7"):
        _post("claude", repo, "privacy", {
            "hook_event_name": "PostToolUse", "tool_input": {"command": command},
            "tool_response": {"stdout": ""}})
    text = _log_path(run).read_text()
    for secret in ("123456", "99173", "private-cohort-x", str(tmp_path), "--subject"):
        assert secret not in text.split("## Session Log", 1)[-1], secret
    labels = [label for label, _ in _entries(run)]
    assert labels[0] == "analysis/qc/fit.py"
    assert all(label in ("analysis/qc/fit.py", "analysis command") for label in labels), labels
