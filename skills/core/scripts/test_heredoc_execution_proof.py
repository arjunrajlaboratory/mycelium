"""Regression tests for execution-proof handling of shell heredocs (`<<` / `<<-`).

Covers:
- Real-world Codex patterns: editing files or running inline Python/R heredocs
  and invoking an analysis script (`$D/run.sh`, `python3 scripts/run.py`,
  `dvc repro`, `snakemake`, `R -q -f first.R <<'EOF'`) in the same shell call.
- Balanced/unbalanced quotes, apostrophes, fake `cd sub`, fake `python fake.py`,
  and keyword-named delimiters (`if`, `cd`) inside heredoc bodies.
- Risk Family A & B fail-closed boundaries: CRLF, unterminated heredocs,
  space-indented `<<-` terminators, nested heredocs (`$(...)`, `(...)`),
  unquoted heredocs with shell expansion (`$(`, `${`, `$[`, backticks, trailing
  backslash), `source`/`.` feeding a heredoc into the current shell, binary
  operators before a heredoc body (`&&`/`||`/`|` at EOL), here-strings (`<<<`),
  compound shell structures (`if`/`for`), `true <<'EOF' && ...` on nonzero exit,
  `cd sub<<'EOF' || ...` on zero exit, and leading `<<'EOF' cd sub`.
- `script_sha256_origin` (`hook-post` when rewritten by the heredoc vs
  `pre-run-proven` when untouched).
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import extract_data_lineage_event as ev  # noqa: E402
import io_observer  # noqa: E402

EXTRACTOR = HERE / "extract_data_lineage_event.py"

RUN_SH_BODY = (
    "#!/usr/bin/env bash\n"
    "set -euo pipefail\n"
    'echo "running"\n'
)
DVC_YAML_BODY = (
    "stages:\n"
    "  prepare:\n"
    "    cmd: python3 prepare.py\n"
    "    deps:\n"
    "      - ../../data/in.csv\n"
    "    outs:\n"
    "      - outputs/clean.csv\n"
)


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    for rel in (
        "analysis/tradeoff-tests/outputs",
        "analysis/early-response/outputs",
        "scripts",
        "sub",
        "data",
        ".mycelium",
        ".living/log/data-lineage",
    ):
        (root / rel).mkdir(parents=True, exist_ok=True)
    (root / "analysis/tradeoff-tests/run.sh").write_text(RUN_SH_BODY, encoding="utf-8")
    (root / "analysis/early-response/dvc.yaml").write_text(DVC_YAML_BODY, encoding="utf-8")
    (root / "scripts/run.py").write_text(
        "import pandas as pd\npd.read_csv('data/in.csv')\n", encoding="utf-8"
    )
    (root / "a.py").write_text(
        "import pandas as pd\npd.read_csv('data/in.csv')\n", encoding="utf-8"
    )
    (root / "b.py").write_text("print('b')\n", encoding="utf-8")
    (root / "fake.py").write_text("print('fake')\n", encoding="utf-8")
    (root / "real.py").write_text("print('real')\n", encoding="utf-8")
    (root / "sub/a.py").write_text("print('sub a')\n", encoding="utf-8")
    (root / "first.R").write_text("x <- read.csv('data/in.csv')\n", encoding="utf-8")
    (root / "Snakefile").write_text("rule all:\n    input: []\n", encoding="utf-8")
    (root / "data/in.csv").write_text("a,b\n1,2\n", encoding="utf-8")
    (root / ".mycelium/plugin-root").write_text(f"{HERE.parents[2]}\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    return root


def _run_extractor(
    repo: Path,
    command: str,
    *extra: str,
    bash_exit: int = 0,
    cwd: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            str(EXTRACTOR),
            "--cwd",
            str(cwd or repo),
            "--ts",
            "2026-12-13T18:00:00Z",
            "--bash-cmd",
            command,
            "--bash-exit",
            str(bash_exit),
            "--repo-root",
            str(repo),
            *extra,
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )


def _extract_events(
    repo: Path,
    command: str,
    *extra: str,
    bash_exit: int = 0,
    cwd: Path | None = None,
) -> list[dict]:
    res = _run_extractor(repo, command, *extra, bash_exit=bash_exit, cwd=cwd)
    assert res.returncode == 0, res.stderr
    return [json.loads(line) for line in res.stdout.splitlines() if line.strip()]


def _proven_scripts(command: str, cwd: Path, bash_exit: int | None = 0) -> list[tuple]:
    return ev._detect_scripts_with_cwd(
        command,
        cwd,
        bash_exit=bash_exit,
        require_execution_evidence=True,
    )


# ---------- positive cases: real heredoc + analysis patterns ----------


def test_heredoc_with_apostrophe_then_var_run_sh_is_proven_executed(repo: Path) -> None:
    cmd = (
        "D=analysis/tradeoff-tests\n"
        "python3 - <<'PY'\n"
        "# don't break quoting\n"
        'print("hi")\n'
        "PY\n"
        '"$D/run.sh" --single-item --force'
    )
    events = _extract_events(repo, cmd)
    assert len(events) == 1
    event = events[0]
    assert "kind" not in event
    assert event["script"] == str(repo / "analysis/tradeoff-tests/run.sh")
    assert event["step"]["argv"] == [
        "analysis/tradeoff-tests/run.sh",
        "--single-item",
        "--force",
    ]
    assert not event["step"].get("partial")


def test_heredoc_with_unbalanced_single_and_double_quotes_preserves_env_and_argv(
    repo: Path,
) -> None:
    cmd = (
        "cat > notes.md <<'EOF'\n"
        "it's a note with an unbalanced ' apostrophe\n"
        'and an unbalanced " quote and * glob and ~ tilde\n'
        "EOF\n"
        "FOO=1 python3 scripts/run.py --seed 42"
    )
    events = _extract_events(repo, cmd)
    assert len(events) == 1
    event = events[0]
    assert "kind" not in event
    assert event["script"] == str(repo / "scripts/run.py")
    assert event["step"]["argv"] == ["python3", "scripts/run.py", "--seed", "42"]
    assert event["step"].get("env") == {"FOO": "1"}
    assert not event["step"].get("partial")


def test_heredoc_then_dvc_repro_with_var_expansion_is_proven_executed(repo: Path) -> None:
    cmd = (
        "D=analysis/early-response\n"
        "cat > notes.md <<'EOF'\n"
        "it's fine\n"
        "cd sub\n"
        "EOF\n"
        'dvc repro "$D/dvc.yaml"'
    )
    events = _extract_events(repo, cmd)
    assert len(events) == 1
    event = events[0]
    assert "kind" not in event
    assert event["script"] == str(repo / "analysis/early-response/dvc.yaml")


def test_heredoc_then_snakemake_is_proven_executed(repo: Path) -> None:
    cmd = (
        "cat > notes.md <<'EOF'\n"
        "it's ready\n"
        "EOF\n"
        "snakemake -c1"
    )
    events = _extract_events(repo, cmd)
    assert len(events) == 1
    assert "kind" not in events[0]
    assert Path(events[0]["script"]).samefile(repo / "Snakefile")


@pytest.mark.parametrize(
    "cmd",
    [
        "R -q -f first.R <<'EOF'\nyes\nEOF",
        "R --vanilla --file=first.R <<-EOF\n\tyes\n\tEOF",
    ],
)
def test_r_script_with_direct_heredoc_is_proven_executed(repo: Path, cmd: str) -> None:
    events = _extract_events(repo, cmd)
    assert len(events) == 1
    assert "kind" not in events[0]
    assert events[0]["script"] == str(repo / "first.R")


def test_heredoc_body_cd_does_not_corrupt_cwd(repo: Path) -> None:
    cmd = (
        "cat <<'EOF'\n"
        "cd sub\n"
        "EOF\n"
        "python3 a.py"
    )
    detections = _proven_scripts(cmd, repo)
    assert len(detections) == 1
    assert detections[0][0] == repo / "a.py"
    assert detections[0][2] == repo


def test_heredoc_body_script_is_ignored_while_following_script_is_proven(
    repo: Path,
) -> None:
    cmd = (
        "cat > notes.md <<'EOF'\n"
        "python3 fake.py\n"
        "EOF\n"
        "python3 real.py"
    )
    detections = _proven_scripts(cmd, repo)
    assert len(detections) == 1
    assert detections[0][0] == repo / "real.py"


@pytest.mark.parametrize("delimiter", ["if", "cd", "done", "esac"])
def test_heredoc_terminator_named_like_shell_keyword_or_cd_is_blanked(
    repo: Path, delimiter: str
) -> None:
    cmd = f"cat > notes.md <<'{delimiter}'\nhello\n{delimiter}\npython3 a.py"
    detections = _proven_scripts(cmd, repo)
    assert len(detections) == 1
    assert detections[0][0] == repo / "a.py"


def test_multi_statement_opener_line_and_multiple_heredocs_are_proven(repo: Path) -> None:
    cmd1 = (
        "P=$(cat .mycelium/plugin-root); python3 - <<'PY'\n"
        "x = 1\n"
        "PY\n"
        "python3 scripts/run.py"
    )
    assert [d[0] for d in _proven_scripts(cmd1, repo)] == [repo / "scripts/run.py"]

    cmd2 = (
        "cat <<'A' <<'B'\n"
        "body A with 'quote\n"
        "A\n"
        'body B with "quote\n'
        "B\n"
        "python3 scripts/run.py"
    )
    assert [d[0] for d in _proven_scripts(cmd2, repo)] == [repo / "scripts/run.py"]


def test_heredoc_on_and_chain_depends_on_exit_status(repo: Path) -> None:
    cmd = "cat <<'EOF' && python3 a.py\nhi\nEOF"
    assert [d[0] for d in _proven_scripts(cmd, repo, bash_exit=0)] == [repo / "a.py"]
    assert _proven_scripts(cmd, repo, bash_exit=1) == []
    assert _proven_scripts(cmd, repo, bash_exit=None) == []


def test_heredoc_on_and_chain_followed_by_later_list_is_not_proven(repo: Path) -> None:
    cmd = "cat <<'EOF' && python3 a.py\nhi\nEOF\necho done"
    assert _proven_scripts(cmd, repo, bash_exit=0) == []


def test_quoted_heredoc_with_expansion_syntax_and_unquoted_plain_var_are_proven(
    repo: Path,
) -> None:
    quoted_cmd = (
        "cat <<'EOF'\n"
        "$(python3 b.py)\n"
        "${X:=bad}\n"
        "`python3 b.py`\n"
        "line \\\n"
        "EOF\n"
        "python3 a.py"
    )
    assert [d[0] for d in _proven_scripts(quoted_cmd, repo)] == [repo / "a.py"]

    unquoted_plain_cmd = (
        "cat <<EOF\n"
        "DIR=$D\n"
        "EOF\n"
        "python3 a.py"
    )
    assert [d[0] for d in _proven_scripts(unquoted_plain_cmd, repo)] == [repo / "a.py"]


def test_source_in_earlier_list_item_before_heredoc_is_allowed(repo: Path) -> None:
    cmd = (
        "source venv/bin/activate && cat > a.txt <<'EOF'\n"
        "hi\n"
        "EOF\n"
        "python3 a.py"
    )
    assert [d[0] for d in _proven_scripts(cmd, repo)] == [repo / "a.py"]


def test_managed_helper_after_apostrophe_heredoc_stays_ignored(repo: Path) -> None:
    cmd = (
        "cat > notes.md <<'EOF'\n"
        "it's ok\n"
        "EOF\n"
        "P=$(cat .mycelium/plugin-root)\n"
        'S="$P/skills/core/scripts"\n'
        'python3 "$S/validate_structure.py" .'
    )
    assert _proven_scripts(cmd, repo) == []


# ---------- negative / fail-closed cases ----------


@pytest.mark.parametrize(
    ("cmd", "bash_exit"),
    [
        # Script ONLY inside heredoc body
        ("cat <<'EOF'\npython3 a.py\nEOF", 0),
        # Unterminated heredoc
        ("cat <<'EOF'\nhello\npython3 a.py", 0),
        # Space-indented terminator on <<- (bash strips only tabs)
        ("cat <<-'EOF'\n    hello\n    EOF\npython3 a.py", 0),
        # CRLF line endings
        ("cat <<'EOF'\r\nhello\r\nEOF\r\npython3 a.py", 0),
        ("cat <<'EOF'\nhello\nEOF\r\npython3 a.py", 0),
        # Unquoted heredoc with side-effecting expansions or line continuation
        ("cat <<EOF\n$(python3 b.py)\nEOF\npython3 a.py", 0),
        ("cat <<EOF\n$((x=1))\nEOF\npython3 a.py", 0),
        ("cat <<EOF\n${X:=bad}\nEOF\npython3 a.py", 0),
        ("cat <<EOF\n$[x=1]\nEOF\npython3 a.py", 0),
        ("cat <<EOF\n`python3 b.py`\nEOF\npython3 a.py", 0),
        ("cat <<EOF\nline \\\nEOF\npython3 a.py", 0),
        # Nested heredoc (non-empty body.context)
        ('git commit -m "$(cat <<\'EOF\'\nmsg\nEOF\n)" && python3 a.py', 0),
        ("(cat <<'EOF'\nhi\nEOF\n); python3 a.py", 0),
        # source / . feeding heredoc into current shell
        ("source /dev/stdin <<'EOF'\ncd sub\nEOF\npython3 a.py", 0),
        (". /dev/stdin <<'EOF'\ncd sub\nEOF\npython3 a.py", 0),
        ("'source' /dev/stdin <<'EOF'\ncd sub\nEOF\npython3 a.py", 0),
        ("builtin source /dev/stdin <<'EOF'\ncd sub\nEOF\npython3 a.py", 0),
        ("cat <<'EOF' | source /dev/stdin\ncd sub\nEOF\npython3 a.py", 0),
        # Binary operator at end of opener line continuing across heredoc body
        ("cat <<'EOF' &&\nhi\nEOF\npython3 a.py", 1),
        ("cat <<'EOF' ||\nhi\nEOF\npython3 a.py", 0),
        ("cat <<'EOF' |\nhi\nEOF\npython3 a.py", 0),
        # true/cd with heredoc redirection must not be statically proved
        ("true <<'EOF' && python3 a.py\nhi\nEOF", 1),
        ("cd sub<<'EOF' || python3 a.py\nhi\nEOF", 0),
        # Here-string remains rejected
        ("cat <<< 'hi'; python3 a.py", 0),
        # Compound structure alongside heredoc remains rejected
        ("if true; then\ncat <<'EOF'\nhi\nEOF\npython3 a.py\nfi", 0),
    ],
)
def test_ambiguous_or_unsupported_heredoc_fails_closed(
    repo: Path, cmd: str, bash_exit: int
) -> None:
    assert _proven_scripts(cmd, repo, bash_exit=bash_exit) == []


def test_leading_heredoc_before_cd_marks_cwd_unknown(repo: Path) -> None:
    cmd = "<<'EOF' cd sub; python3 a.py\nhi\nEOF"
    detections = _proven_scripts(cmd, repo, bash_exit=0)
    assert len(detections) == 1
    script, _inline, io_cwd = detections[0]
    assert isinstance(script, ev.UnresolvedScript)
    assert script.cwd_unknown is True
    assert io_cwd is None


def test_heredoc_only_python_still_emits_data_command(repo: Path) -> None:
    cmd = "python3 - <<'PY'\nimport pandas as pd\nprint(1)\nPY"
    events = _extract_events(repo, cmd)
    assert len(events) == 1
    event = events[0]
    assert event["kind"] == "data_command"
    assert "analysis-unproven" in event["signals"]
    assert "python3 - <<heredoc" in event["analysis_candidates"]


# ---------- script_sha256_origin with io_observer ----------


def _observe_call(
    repo: Path, session: str, call_id: str, cmd: str, out_rel: str, out_body: str
) -> str:
    state_dir = repo / ".mycelium"
    assert (
        io_observer.main(
            [
                "pre",
                "--state-dir",
                str(state_dir),
                "--host",
                "codex",
                "--session",
                session,
                "--call-id",
                call_id,
                "--tool",
                "Bash",
                "--repo-root",
                str(repo),
                "--snapshot",
            ]
        )
        == 0
    )
    snap_path = io_observer.snapshot_path(state_dir, "codex", session, call_id)
    loaded = io_observer.read_snapshot(snap_path)
    assert loaded is not None
    snap, meta = loaded
    meta["taken_ns"] = int(meta.get("taken_ns") or 0) + 5_000_000_000
    io_observer.write_snapshot(snap_path, snap, meta, io_root=state_dir / "io")
    (repo / out_rel).write_text(out_body, encoding="utf-8")
    post_res = subprocess.run(
        [
            sys.executable,
            str(HERE / "io_observer.py"),
            "post",
            "--state-dir",
            str(state_dir),
            "--host",
            "codex",
            "--session",
            session,
            "--call-id",
            call_id,
            "--tool",
            "Bash",
            "--repo-root",
            str(repo),
            "--outcome",
            "success",
            "--bash-exit",
            "0",
            "--bash-cmd",
            cmd,
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return post_res.stdout.strip()


def test_match_is_proven_executed_rejects_offsets_inside_heredoc_body_and_terminator(
    repo: Path,
) -> None:
    cmd = "cat <<'R'\npython3 a.py\nR\npython3 real.py"
    body_offset = cmd.index("python3 a.py")
    term_offset = cmd.index("\nR\n") + 1
    real_offset = cmd.index("python3 real.py")
    assert ev._match_is_proven_executed(cmd, body_offset, 0, repo) is False
    assert ev._match_is_proven_executed(cmd, term_offset, 0, repo) is False
    assert ev._match_is_proven_executed(cmd, real_offset, 0, repo) is True


def test_set_euo_pipefail_before_heredoc_then_script_is_proven(repo: Path) -> None:
    cmd = (
        "set -euo pipefail\n"
        "cat > notes.md <<'EOF'\n"
        "it's ok\n"
        "EOF\n"
        "python3 a.py"
    )
    assert [d[0] for d in _proven_scripts(cmd, repo)] == [repo / "a.py"]


def test_script_sha256_origin_hook_post_when_heredoc_rewrites_script(repo: Path) -> None:
    cmd = (
        "cat > scripts/run.py <<'PY'\n"
        "import pandas as pd\n"
        "# updated\n"
        "pd.read_csv('data/in.csv')\n"
        "PY\n"
        "python3 scripts/run.py"
    )
    obs_json = _observe_call(
        repo,
        "sess-1",
        "call-rewrite",
        cmd,
        "scripts/run.py",
        "import pandas as pd\n# updated\npd.read_csv('data/in.csv')\n",
    )
    events = _extract_events(repo, cmd, "--observation-json", obs_json)
    assert len(events) == 1
    assert "kind" not in events[0]
    assert events[0]["script"] == str(repo / "scripts/run.py")
    assert events[0]["script_sha256_origin"] == "hook-post"


def test_script_sha256_origin_pre_run_proven_when_heredoc_edits_other_file(
    repo: Path,
) -> None:
    cmd = (
        "D=analysis/tradeoff-tests\n"
        "python3 - <<'PY'\n"
        "from pathlib import Path\n"
        'Path("other.py").write_text("# don\'t break\\nx = 1\\n")\n'
        "PY\n"
        '"$D/run.sh" --single-item --force'
    )
    obs_json = _observe_call(
        repo,
        "sess-1",
        "call-other",
        cmd,
        "other.py",
        "# don't break\nx = 1\n",
    )
    events = _extract_events(repo, cmd, "--observation-json", obs_json)
    assert len(events) == 1
    assert "kind" not in events[0]
    assert events[0]["script"] == str(repo / "analysis/tradeoff-tests/run.sh")
    assert events[0]["script_sha256_origin"] == "pre-run-proven"
