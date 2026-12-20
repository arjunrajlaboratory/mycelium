"""Tests for setup_claude_science: the per-repository Claude Science choice.

The `claude` CLI is a stand-in written into a temporary folder. It keeps the
plugin's state in a file and logs every call, so the tests can assert what
the script asked the host and from which directory.
"""

from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import setup_claude_science as cs  # noqa: E402

# The session-start tests run a hook script.
pytestmark = pytest.mark.platform

REPO_ROOT = Path(__file__).resolve().parents[3]

FAKE_CLAUDE = """#!{python}
import json, os, sys
home = os.path.dirname(os.path.abspath(__file__))
state_path = os.path.join(home, "state.json")
state = json.load(open(state_path))
with open(os.path.join(home, "calls.ndjson"), "a") as log:
    log.write(json.dumps({{"argv": sys.argv[1:], "cwd": os.getcwd()}}) + "\\n")
args = sys.argv[1:]
if args == ["plugin", "list", "--json"]:
    if "raw_list" in state:
        sys.stdout.write(state["raw_list"])
        sys.exit(state.get("list_exit", 0))
    sys.stdout.write(json.dumps(state["plugins"]))
    sys.exit(state.get("list_exit", 0))
if args[:2] == ["plugin", "disable"]:
    if state.get("disable_exit", 0) != 0:
        sys.stderr.write("disable refused\\n")
        sys.exit(state["disable_exit"])
    if not state.get("disable_is_a_no_op"):
        for plugin in state["plugins"]:
            if plugin["id"] == args[2]:
                plugin["enabled"] = False
        json.dump(state, open(state_path, "w"))
    sys.exit(0)
sys.exit(64)
"""


def entry(enabled, plugin_id=cs.PLUGIN_ID, scope="user"):
    return {"id": plugin_id, "enabled": enabled, "scope": scope, "version": "1"}


class Host:
    """A stand-in `claude` on PATH, with its plugin state and call log."""

    def __init__(self, folder: Path):
        self.folder = folder
        folder.mkdir()
        cli = folder / "claude"
        cli.write_text(FAKE_CLAUDE.format(python=sys.executable))
        cli.chmod(0o755)
        self.set(plugins=[])

    def set(self, **state):
        (self.folder / "state.json").write_text(json.dumps(state))

    def calls(self):
        log = self.folder / "calls.ndjson"
        if not log.exists():
            return []
        return [json.loads(line) for line in log.read_text().splitlines()]

    def argvs(self):
        return [call["argv"] for call in self.calls()]


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "project"
    (root / ".living").mkdir(parents=True)
    return root


@pytest.fixture
def host(tmp_path, monkeypatch):
    """Claude Code with a `claude` CLI; the core plugin is not installed."""
    fake = Host(tmp_path / "bin")
    monkeypatch.setenv("PATH", f"{fake.folder}{os.pathsep}/usr/bin{os.pathsep}/bin")
    monkeypatch.setenv("CLAUDECODE", "1")
    return fake


def run(repo, *argv):
    return cs.main(["--target-dir", str(repo), *argv])


def record(repo):
    return json.loads((repo / ".living" / "claude-science.json").read_text())


def recorded(repo):
    return (repo / ".living" / "claude-science.json").exists()


# --- status: when there is nothing to ask -----------------------------------


def test_exit_codes_are_the_documented_ones():
    # Skill text tells agents "exit 2 means ask"; errors must differ.
    assert (cs.EXIT_ASK, cs.EXIT_ERROR) == (2, 3)


def test_other_hosts_are_never_asked_and_the_cli_is_not_run(repo, host, monkeypatch, capsys):
    # The plugin only loads in Claude Code, so Codex and Antigravity sessions
    # have nothing to decide even when the user's Claude setup has it enabled.
    host.set(plugins=[entry(True)])
    monkeypatch.delenv("CLAUDECODE")
    assert run(repo, "status") == 0
    assert "not running under Claude Code" in capsys.readouterr().out
    assert host.calls() == []
    assert not recorded(repo)


def test_missing_cli_is_nothing_to_ask(repo, monkeypatch, capsys):
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("PATH", "/nonexistent-dir")
    assert run(repo, "status") == 0
    assert "could not check" in capsys.readouterr().out
    assert not recorded(repo)


@pytest.mark.parametrize("plugins", [
    [],
    [entry(True, plugin_id="sci-bio-single-cell@claudeai-claude-science")],
    [entry(False)],
    [entry(False, scope="user"), entry(False, scope="local")],
])
def test_plugin_absent_or_off_is_nothing_to_ask(repo, host, capsys, plugins):
    host.set(plugins=plugins)
    assert run(repo, "status") == 0
    out = capsys.readouterr().out
    assert "Ask the user" not in out
    assert not recorded(repo)


# --- status: the question ----------------------------------------------------


def test_enabled_and_undecided_asks_once_recommending_off(repo, host, capsys):
    host.set(plugins=[entry(True)])
    assert run(repo, "status") == cs.EXIT_ASK
    out = capsys.readouterr().out
    assert "Ask the user" in out
    assert cs.PLUGIN_ID in out
    assert "choose off" in out and "choose keep" in out
    assert "this repository" in out  # scoped to the project, not the account
    assert not recorded(repo)


def test_state_is_read_from_the_repository_folder(repo, host, tmp_path, monkeypatch):
    # `claude plugin list` reports the state that applies to its working
    # directory, so the script must run it in the target, not where it was
    # started from.
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    host.set(plugins=[entry(True)])
    run(repo, "status")
    assert [Path(call["cwd"]).resolve() for call in host.calls()] == [repo.resolve()]
    assert host.argvs() == [["plugin", "list", "--json"]]


def test_enabled_in_any_scope_counts_as_enabled(repo, host):
    host.set(plugins=[entry(False, scope="user"), entry(True, scope="project")])
    assert run(repo, "status") == cs.EXIT_ASK


# --- status: what cannot be read is unknown, never "enabled" or "off" --------


@pytest.mark.parametrize("state", [
    {"raw_list": "not json"},
    {"raw_list": json.dumps({"plugins": []})},
    {"raw_list": json.dumps(["claude-science"])},
    {"raw_list": json.dumps([{"id": cs.PLUGIN_ID}])},
    {"raw_list": json.dumps([{"id": cs.PLUGIN_ID, "enabled": "yes"}])},
    {"raw_list": json.dumps([{"id": cs.PLUGIN_ID, "enabled": 1}])},
    {"plugins": [entry(True)], "list_exit": 1},
    {"raw_list": ""},
])
def test_unreadable_host_state_is_reported_as_unknown(repo, host, capsys, state):
    host.set(**state)
    assert run(repo, "status") == 0
    out = capsys.readouterr().out
    assert "could not check" in out
    assert "Ask the user" not in out
    assert not recorded(repo)


def test_a_slow_cli_is_unknown_not_a_hang(repo, host, monkeypatch, capsys):
    def slow(*args, **kwargs):
        raise cs.subprocess.TimeoutExpired(cmd="claude", timeout=1)

    monkeypatch.setattr(cs.subprocess, "run", slow)
    assert run(repo, "status") == 0
    assert "could not check" in capsys.readouterr().out


def test_a_cli_reached_through_a_relative_path_entry_is_not_run(repo, monkeypatch, capsys):
    # PATH entries like "." would let the repository supply the program.
    planted = repo / "claude"
    planted.write_text(f"#!{sys.executable}\nopen('ran', 'w').write('x')\n")
    planted.chmod(0o755)
    monkeypatch.chdir(repo)
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("PATH", ".")
    assert run(repo, "status") == 0
    assert "could not check" in capsys.readouterr().out
    assert not (repo / "ran").exists()


# --- choose off ---------------------------------------------------------------


def test_choose_off_turns_the_plugin_off_for_this_project_only(repo, host, capsys):
    host.set(plugins=[entry(True)])
    assert run(repo, "choose", "off") == 0
    assert ["plugin", "disable", cs.PLUGIN_ID, "--scope", "local"] in host.argvs()
    disable = [c for c in host.calls() if c["argv"][:2] == ["plugin", "disable"]]
    assert [Path(c["cwd"]).resolve() for c in disable] == [repo.resolve()]
    assert record(repo) == {"claude_science": {"core_plugin": "off"}}
    capsys.readouterr()
    assert run(repo, "status") == 0
    assert "off" in capsys.readouterr().out


def test_choose_off_records_nothing_when_the_host_refuses(repo, host, capsys):
    host.set(plugins=[entry(True)], disable_exit=1)
    with pytest.raises(SystemExit) as exc:
        run(repo, "choose", "off")
    assert exc.value.code == cs.EXIT_ERROR
    err = capsys.readouterr().err
    assert f"claude plugin disable {cs.PLUGIN_ID} --scope local" in err
    assert not recorded(repo)


def test_choose_off_records_nothing_when_the_plugin_stays_enabled(repo, host, capsys):
    # A setting with higher precedence can keep it on; the record must not
    # claim an "off" the session will not see.
    host.set(plugins=[entry(True)], disable_is_a_no_op=True)
    with pytest.raises(SystemExit) as exc:
        run(repo, "choose", "off")
    assert exc.value.code == cs.EXIT_ERROR
    assert "still enabled" in capsys.readouterr().err
    assert not recorded(repo)


def test_choose_off_records_nothing_when_the_state_cannot_be_read(repo, host, capsys):
    host.set(raw_list="not json")
    with pytest.raises(SystemExit) as exc:
        run(repo, "choose", "off")
    assert exc.value.code == cs.EXIT_ERROR
    assert not recorded(repo)
    assert all(argv[:2] != ["plugin", "disable"] for argv in host.argvs())


@pytest.mark.parametrize("plugins", [[], [entry(False)]])
def test_choose_off_with_nothing_to_turn_off_only_records(repo, host, plugins):
    host.set(plugins=plugins)
    assert run(repo, "choose", "off") == 0
    assert all(argv[:2] != ["plugin", "disable"] for argv in host.argvs())
    assert record(repo) == {"claude_science": {"core_plugin": "off"}}


def test_recorded_off_but_enabled_on_this_machine_asks_again(repo, host, capsys):
    # The record is committed; a collaborator's machine may still have the
    # plugin on. Their consent is needed before their setup changes.
    host.set(plugins=[entry(False)])
    assert run(repo, "choose", "off") == 0
    host.set(plugins=[entry(True)])
    capsys.readouterr()
    assert run(repo, "status") == cs.EXIT_ASK
    out = capsys.readouterr().out
    assert "on this machine" in out
    assert "choose off" in out


# --- choose keep --------------------------------------------------------------


def test_choose_keep_records_and_changes_nothing_on_the_host(repo, host, capsys):
    host.set(plugins=[entry(True)])
    assert run(repo, "choose", "keep") == 0
    assert record(repo) == {"claude_science": {"core_plugin": "keep"}}
    assert host.calls() == []
    capsys.readouterr()
    assert run(repo, "status") == 0
    out = capsys.readouterr().out
    assert "keep" in out
    assert "not in Mycelium's record" in out
    assert host.calls() == []  # a decided "keep" needs no host call


def test_choosing_again_replaces_the_choice(repo, host):
    host.set(plugins=[entry(True)])
    assert run(repo, "choose", "keep") == 0
    assert run(repo, "choose", "off") == 0
    assert record(repo) == {"claude_science": {"core_plugin": "off"}}


# --- the record file ----------------------------------------------------------


def test_not_a_mycelium_repository_is_an_error(tmp_path, host):
    for argv in (("status",), ("choose", "keep")):
        with pytest.raises(SystemExit) as exc:
            run(tmp_path, *argv)
        assert exc.value.code == cs.EXIT_ERROR


def test_usage_errors_do_not_look_like_a_question(repo, host):
    for argv in ((), ("choose",), ("choose", "maybe"), ("bogus",)):
        with pytest.raises(SystemExit) as exc:
            run(repo, *argv)
        assert exc.value.code == cs.EXIT_ERROR


@pytest.mark.parametrize("content", [
    "not json",
    "[]",
    json.dumps({"claude_science": {"core_plugin": "sometimes"}}),
    json.dumps({"claude_science": "off"}),
    json.dumps({"other": {}}),
])
def test_malformed_record_is_an_error_not_a_choice(repo, host, content):
    (repo / ".living" / "claude-science.json").write_text(content)
    host.set(plugins=[entry(True)])
    for argv in (("status",), ("choose", "keep")):
        with pytest.raises(SystemExit) as exc:
            run(repo, *argv)
        assert exc.value.code == cs.EXIT_ERROR
    assert (repo / ".living" / "claude-science.json").read_text() == content
    assert all(argv[:2] != ["plugin", "disable"] for argv in host.argvs())


def test_a_record_that_is_not_a_regular_file_is_refused_without_reading_it(repo, host):
    # Reading a FIFO would block until something writes to it.
    os.mkfifo(repo / ".living" / "claude-science.json")
    host.set(plugins=[entry(True)])
    for argv in (("status",), ("choose", "off")):
        with pytest.raises(SystemExit) as exc:
            run(repo, *argv)
        assert exc.value.code == cs.EXIT_ERROR
    assert host.calls() == []


def test_an_oversized_record_is_an_error(repo, host):
    path = repo / ".living" / "claude-science.json"
    path.write_text(json.dumps({"claude_science": {"core_plugin": "keep"}, "pad": "x" * 70000}))
    with pytest.raises(SystemExit) as exc:
        run(repo, "status")
    assert exc.value.code == cs.EXIT_ERROR


def test_linked_living_folder_or_record_is_refused(repo, host, tmp_path_factory):
    # A link could send the write into another project.
    other = tmp_path_factory.mktemp("other")
    (other / ".living").mkdir()
    target = other / ".living" / "claude-science.json"
    (repo / ".living" / "claude-science.json").symlink_to(target)
    for argv in (("status",), ("choose", "keep")):
        with pytest.raises(SystemExit) as exc:
            run(repo, *argv)
        assert exc.value.code == cs.EXIT_ERROR
    assert not target.exists()

    linked = tmp_path_factory.mktemp("linked")
    (linked / ".living").symlink_to(other / ".living")
    with pytest.raises(SystemExit) as exc:
        run(linked, "choose", "keep")
    assert exc.value.code == cs.EXIT_ERROR
    assert not target.exists()


def test_the_record_is_refused_before_the_host_is_changed(repo, host):
    # Preflight: a record that cannot be written must not leave the plugin
    # turned off with nothing saying why.
    (repo / ".living" / "claude-science.json").mkdir()
    host.set(plugins=[entry(True)])
    with pytest.raises(SystemExit) as exc:
        run(repo, "choose", "off")
    assert exc.value.code == cs.EXIT_ERROR
    assert all(argv[:2] != ["plugin", "disable"] for argv in host.argvs())


def test_rewrite_keeps_permissions_and_leaves_no_temporary_file(repo, host):
    assert run(repo, "choose", "keep") == 0
    path = repo / ".living" / "claude-science.json"
    path.chmod(0o600)
    assert run(repo, "choose", "off") == 0
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert sorted(p.name for p in (repo / ".living").iterdir()) == ["claude-science.json"]


def test_a_failed_write_leaves_the_previous_choice(repo, host, monkeypatch):
    assert run(repo, "choose", "keep") == 0

    def refuse(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(cs.os, "replace", refuse)
    with pytest.raises(SystemExit) as exc:
        run(repo, "choose", "off")
    assert exc.value.code == cs.EXIT_ERROR
    assert record(repo) == {"claude_science": {"core_plugin": "keep"}}
    assert sorted(p.name for p in (repo / ".living").iterdir()) == ["claude-science.json"]


# --- the documents that tell agents and users about it -------------------------


def _text(relpath):
    return (REPO_ROOT / relpath).read_text(encoding="utf-8")


@pytest.mark.parametrize("relpath", [
    "skills/core/references/modes-setup.md",
    "skills/analyze/SKILL.md",
    "skills/core/references/claude-science.md",
])
def test_agent_instructions_name_the_command_and_its_exit_status(relpath):
    text = _text(relpath)
    assert "setup_claude_science.py" in text
    assert "status" in text
    assert "xit 2" in text  # "Exit 2" / "exit 2"
    for choice in cs.CHOICES:
        assert f"choose {choice}" in text


def test_the_guide_and_readme_name_the_plugin_and_scope_the_advice():
    guide = _text("skills/core/references/claude-science.md")
    readme = _text("README.md")
    for text in (guide, readme):
        assert cs.PLUGIN_ID in text
    # The manual command in the guide is the one the script runs.
    assert " ".join(["claude", *cs.DISABLE_ARGS]) in guide
    # The advice is about Mycelium projects, never "do not install".
    for text in (guide, readme):
        lowered = text.lower()
        assert "do not install" not in lowered and "don't install" not in lowered


def test_the_question_is_for_claude_code_only():
    # The core skill body only points at the setup step, which holds the detail.
    for relpath in (
        "skills/core/SKILL.md",
        "skills/core/references/modes-setup.md",
        "skills/analyze/SKILL.md",
    ):
        line = next(l for l in _text(relpath).splitlines() if "setup_claude_science.py" in l)
        assert "Claude Code" in line


def test_project_guidance_carries_the_check_for_sessions_that_load_no_skill():
    # A session can load no skill and still open MYCELIUM.md. The command
    # there must invoke the verified repository launcher, as its other rules do.
    template = _text("skills/core/templates/MYCELIUM.md.template")
    lines = [l for l in template.splitlines() if "setup_claude_science" in l]
    assert len(lines) == 1
    line = lines[0]
    assert "Claude Code" in line
    assert "python3 .mycelium/helper.py setup_claude_science status" in line
    assert "xit 2" in line
    assert "without their yes" in line
    assert "claude-science.md" in line
    lowered = line.lower()
    assert "do not install" not in lowered and "don't install" not in lowered


# --- the session-start line -----------------------------------------------------
#
# A live Claude Code run with the core plugin enabled loaded no Mycelium skill
# and never opened MYCELIUM.md (CLAUDE.md only points to it), so neither place
# reached the agent. It did follow the session-start hook's directives. That
# hook is therefore the one place every Claude Code session is told.

HEALTH_HOOK = REPO_ROOT / "skills/core/hooks/mycelium-health.sh"
LINE_START = "CLAUDE SCIENCE:"


def _plugin_setting(value, compact=False):
    text = json.dumps({"enabledPlugins": {cs.PLUGIN_ID: value}}, indent=None if compact else 2)
    return text.replace(": ", ":") if compact else text + "\n"


def _session_start(
    tmp_path,
    host_name,
    source="startup",
    living=True,
    folder="my project",
    local=True,
    shared=None,
    user=None,
    record=None,
    config_dir=False,
    compact=False,
):
    """Run the SessionStart hook in a scratch project.

    ``local``, ``shared`` and ``user`` set the plugin's switch in the
    project's local settings, its shared settings and the user's settings
    (None leaves the file out). By default the project's local file switches
    the plugin on, as ``claude plugin enable --scope local`` writes it.
    """
    import subprocess

    project = tmp_path / folder  # a space: the printed command must survive it
    project.mkdir()
    subprocess.run(["git", "init", "-q", str(project)], check=True)
    if living:
        (project / ".living").mkdir()
        for name in ("learnings.md", "decisions.md", "conventions.md"):
            (project / ".living" / name).write_text(f"# {name}\n")
        if record is not None:
            (project / ".living" / "claude-science.json").write_text(
                json.dumps({"claude_science": {"core_plugin": record}}, indent=2) + "\n"
            )
    home = tmp_path / "home"
    user_dir = tmp_path / "claude-config" if config_dir else home / ".claude"
    user_dir.mkdir(parents=True)
    (project / ".claude").mkdir()
    for path, value in (
        (project / ".claude" / "settings.local.json", local),
        (project / ".claude" / "settings.json", shared),
        (user_dir / "settings.json", user),
    ):
        if value is not None:
            path.write_text(_plugin_setting(value, compact))
    knowledge = tmp_path / "knowledge"
    knowledge.mkdir(exist_ok=True)
    env = dict(
        os.environ,
        HOME=str(home),
        MYCELIUM_HOOK_HOST=host_name,
        MYCELIUM_KNOWLEDGE_DIR=str(knowledge),
    )
    env.pop("CLAUDE_CONFIG_DIR", None)
    if config_dir:
        env["CLAUDE_CONFIG_DIR"] = str(user_dir)
    result = subprocess.run(
        [str(HEALTH_HOOK)],
        cwd=project,
        input=json.dumps({"cwd": str(project), "source": source, "session_id": "session-1"}),
        text=True,
        capture_output=True,
        env=env,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return project, result.stdout


def _science_lines(stdout):
    context = json.loads(stdout)["hookSpecificOutput"]["additionalContext"]
    return [line for line in context.splitlines() if line.startswith(LINE_START)]


def _printed_command(line):
    commands = [part for part in line.split("`") if part.startswith("python3 ")]
    assert len(commands) == 1
    return commands[0]


def test_claude_session_start_tells_the_agent_when_to_run_the_check(tmp_path):
    project, stdout = _session_start(tmp_path, "claude")
    lines = _science_lines(stdout)
    assert len(lines) == 1
    line = lines[0]
    # The agent decides from what its own session lists, so a session without
    # the plugin spends no command; when it cannot tell, the script decides.
    assert "named `claude-science`" in line
    assert "cannot tell" in line
    assert "before any analysis" in line
    assert "xit 2" in line
    assert "without their yes" in line
    assert "not in that plugin's cells" in line
    lowered = line.lower()
    assert "do not install" not in lowered and "don't install" not in lowered


@pytest.mark.parametrize("folder", ["my project", "v1. final", "it's here"])
def test_the_session_start_command_runs_as_printed(tmp_path, folder):
    import shlex
    import subprocess

    project, stdout = _session_start(tmp_path, "claude", folder=folder)
    command = _printed_command(_science_lines(stdout)[0])
    words = shlex.split(command)
    assert words[0] == "python3"
    assert Path(words[1]).name == "helper.py" and Path(words[1]).parent.name == ".mycelium"
    assert words[2] == "setup_claude_science" and words[-1] == "status"
    env = dict(os.environ)
    env.pop("CLAUDECODE", None)  # so the stand-in host is not needed
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    result = subprocess.run(
        command, shell=True, cwd=elsewhere, env=env, text=True, capture_output=True, check=False
    )
    assert result.returncode == 0, result.stderr
    assert "not running under Claude Code" in result.stdout


@pytest.mark.parametrize("folder", ["my project", "v1. final"])
def test_over_budget_the_line_is_cut_to_a_short_sentence_that_still_says_what_to_do(
    tmp_path, folder
):
    # In a large project the session-start context is over its cap, and fixed
    # lines are cut to their first sentence. A large project with long paths
    # has little room left (test_session_start_cap), so that sentence must be
    # short, hold no path, and still name the check.
    import hook_budget

    project, stdout = _session_start(tmp_path, "claude", folder=folder)
    line = _science_lines(stdout)[0]
    short = hook_budget.shorten_advisory(line)
    assert len(short) <= 230
    assert "named `claude-science`" in short
    assert "`setup_claude_science.py status`" in short
    assert "before any analysis." in short
    assert str(project) not in short


@pytest.mark.parametrize(
    "settings",
    [
        {"local": True},
        {"local": None, "shared": True},
        {"local": None, "user": True},
        {"local": None, "user": True, "config_dir": True},
        {"local": True, "shared": False, "user": False},  # the local file decides
        {"local": None, "shared": True, "user": False},
        {"local": True, "compact": True},  # "id":true, with no space
        {"local": True, "record": "off"},  # recorded off, switched on again
    ],
)
def test_the_line_is_given_when_a_settings_file_switches_the_plugin_on(tmp_path, settings):
    _, stdout = _session_start(tmp_path, "claude", **settings)
    assert len(_science_lines(stdout)) == 1


@pytest.mark.parametrize(
    "settings",
    [
        {"local": None},  # no settings file names the plugin
        {"local": False},
        {"local": False, "shared": True, "user": True},  # the local file decides
        {"local": None, "shared": False, "user": True},
        {"local": None, "user": False},
        {"local": True, "record": "keep"},  # the user already said keep
    ],
)
def test_no_line_when_the_plugin_is_not_switched_on_or_keep_is_recorded(tmp_path, settings):
    # The line costs room that a large project does not have
    # (test_session_start_cap), so a session that cannot need it gets none.
    _, stdout = _session_start(tmp_path, "claude", **settings)
    assert LINE_START not in stdout


def test_the_hook_reads_the_plugin_switch_the_cli_writes(tmp_path):
    # `claude plugin enable <id> --scope local` writes this entry; the hook's
    # pattern and the helper's plugin id must stay the same string.
    hook = HEALTH_HOOK.read_text(encoding="utf-8")
    assert f'"{cs.PLUGIN_ID}"' in hook


@pytest.mark.parametrize(
    "host_name", ["codex", "antigravity-ide", "antigravity-app", "antigravity-cli"]
)
def test_other_hosts_get_no_session_start_line(tmp_path, host_name):
    _, stdout = _session_start(tmp_path, host_name)
    assert LINE_START not in stdout


@pytest.mark.parametrize("source", ["compact", "resume", "clear"])
def test_the_line_is_given_once_at_the_start_of_a_session(tmp_path, source):
    _, stdout = _session_start(tmp_path, "claude", source=source)
    assert LINE_START not in stdout


def test_a_folder_that_is_not_a_mycelium_project_gets_no_line(tmp_path):
    _, stdout = _session_start(tmp_path, "claude", living=False)
    assert LINE_START not in stdout

