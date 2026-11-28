"""An analysis script named through a same-command literal variable.

Agents shorten long script paths with a shell variable:

    cd /repo; S=analysis/scripts/16_build.py; .venv/bin/python "$S"
    DIR=analysis/scripts; .venv/bin/python "$DIR/16_build.py"

Such a run is the same analysis run as `python analysis/scripts/16_build.py`
and must leave the same `action` record (script path, `script_sha256`). The
expansion is strictly literal: it applies only when the last assignment to
the name before the interpreter is a plain literal statement and the result
is an existing script file. Every positive case here is paired with a
neighbour that must stay unexpanded.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import extract_data_lineage_event as ev  # noqa: E402

pytestmark = pytest.mark.platform

EXTRACTOR = Path(__file__).parent / "extract_data_lineage_event.py"

PY_BODY = 'import pandas as pd\ndf = pd.read_csv("data/in.csv")\ndf.to_csv("out.csv")\n'
R_BODY = 'x <- read.csv("data/in.csv")\nwrite.csv(x, "out_r.csv")\n'


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / "scripts").mkdir(parents=True)
    (root / "data").mkdir()
    (root / "sub dir").mkdir()
    (root / "scripts" / "run.py").write_text(PY_BODY, encoding="utf-8")
    (root / "scripts" / "other.py").write_text("print('other')\n", encoding="utf-8")
    (root / "scripts" / "fit.R").write_text(R_BODY, encoding="utf-8")
    (root / "sub dir" / "my run.py").write_text(PY_BODY, encoding="utf-8")
    (root / "a.py").write_text("print('a')\n", encoding="utf-8")
    (root / "b.py").write_text("print('b')\n", encoding="utf-8")
    (root / "data" / "in.csv").write_text("a,b\n1,2\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    return root


def _run(repo: Path, command: str, cwd: Path | None = None) -> list[dict]:
    result = subprocess.run(
        [sys.executable, str(EXTRACTOR), "--cwd", str(cwd or repo),
         "--ts", "2026-11-22T10:00:00Z", "--bash-cmd", command, "--bash-exit", "0",
         "--repo-root", str(repo)],
        capture_output=True, text=True, check=True)
    return [json.loads(line) for line in result.stdout.splitlines() if line.strip()]


def _scripts(records: list[dict]) -> list[str]:
    return [Path(r["script"]).name for r in records if r.get("script")]


def _assert_same_action(repo: Path, command: str, literal: str, script: Path) -> None:
    """The variable form records what the literal form records."""
    expected = _run(repo, literal)
    assert len(expected) == 1, "the literal form is the baseline"
    records = _run(repo, command)
    assert len(records) == 1, f"no action for: {command}"
    record, baseline = records[0], expected[0]
    assert record.get("kind") == baseline.get("kind")
    assert Path(record["script"]).resolve() == script.resolve()
    assert record["script_sha256"] == hashlib.sha256(script.read_bytes()).hexdigest()
    assert record["script_sha256"] == baseline["script_sha256"]
    assert record["script_source"] == baseline["script_source"]
    assert [i["rel_path"] for i in record["inputs"]] == [
        i["rel_path"] for i in baseline["inputs"]]
    assert [o["rel_path"] for o in record["outputs"]] == [
        o["rel_path"] for o in baseline["outputs"]]
    # The record keeps the command as the agent wrote it.
    assert record["bash_cmd"] == command


# ---------- positive: the literal run is recorded ----------


@pytest.mark.parametrize("command", [
    'S=scripts/run.py; python "$S"',
    'S=scripts/run.py; python $S',
    'S=scripts/run.py; python "${S}"',
    'S=scripts/run.py; python ${S}',
    "S='scripts/run.py'; python \"$S\"",
    'S="scripts/run.py"; python "$S"',
    'S=scripts/run.py\npython "$S"',
    'S=scripts/run.py && python "$S"',
    'export S=scripts/run.py; python "$S"',
    'D=scripts; python "$D/run.py"',
    'D=scripts; python $D/run.py',
    'D=scripts; python "${D}/run.py"',
    'D=scripts; python ${D}/run.py',
    'D="scripts"; python -u "$D/run.py"',
    'S=scripts/run.py; python3 -u "$S" --seed 3',
    'S=scripts/run.py; .venv/bin/python "$S"',
    'S=scripts/run.py; uv run python "$S"',
    'S=scripts/run.py; env OMP_NUM_THREADS=1 python "$S"',
    # Another variable's dynamic value does not void this one.
    'N=$(nproc); S=scripts/run.py; python "$S"',
    # The last literal assignment wins.
    'S=a.py; S=scripts/run.py; python "$S"',
])
def test_python_script_through_a_literal_variable_is_an_action(
        repo: Path, command: str) -> None:
    _assert_same_action(repo, command, "python scripts/run.py", repo / "scripts" / "run.py")


@pytest.mark.parametrize("command", [
    'S=scripts/fit.R; Rscript "$S"',
    'S=scripts/fit.R; Rscript --vanilla "$S"',
    'D=scripts; Rscript "$D/fit.R"',
    'S=scripts/fit.R; Rscript ${S}',
    'S=scripts/fit.R; R -f "$S"',
    'S=scripts/fit.R; R --no-save --file="$S"',
])
def test_r_script_through_a_literal_variable_is_an_action(repo: Path, command: str) -> None:
    _assert_same_action(repo, command, "Rscript scripts/fit.R", repo / "scripts" / "fit.R")


def test_leading_cd_sets_the_directory_the_value_resolves_in(repo: Path, tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    for command in (
        f'cd {repo}; S=scripts/run.py; .venv/bin/python "$S"',
        f'cd {repo} && D=scripts && python "$D/run.py"',
    ):
        records = _run(repo, command, cwd=elsewhere)
        assert _scripts(records) == ["run.py"], command
        assert records[0]["script_sha256"] == hashlib.sha256(PY_BODY.encode()).hexdigest()


def test_cd_into_the_script_directory(repo: Path) -> None:
    records = _run(repo, 'cd scripts; S=other.py; python "$S"')
    assert _scripts(records) == ["other.py"]


def test_absolute_value(repo: Path) -> None:
    script = repo / "scripts" / "run.py"
    records = _run(repo, f'S={script}; python "$S"')
    assert [Path(r["script"]).resolve() for r in records] == [script.resolve()]


def test_quoted_value_with_a_space(repo: Path) -> None:
    script = repo / "sub dir" / "my run.py"
    for command in (
        "S='sub dir/my run.py'; python \"$S\"",
        'D="sub dir"; python "$D/my run.py"',
    ):
        records = _run(repo, command)
        assert [Path(r["script"]).resolve() for r in records] == [script.resolve()], command


def test_interpreter_and_script_both_in_variables(repo: Path) -> None:
    command = 'PY=/usr/bin/python3; S=scripts/run.py; $PY "$S"'
    assert _scripts(_run(repo, command)) == ["run.py"]


def test_two_runs_each_resolve_their_own_value(repo: Path) -> None:
    records = _run(repo, 'S=a.py; python "$S"; S=b.py; python "$S"')
    assert _scripts(records) == ["a.py", "b.py"]


# ---------- negative: nothing is attributed by guessing ----------


NOT_EXPANDED = [
    # The last assignment before the run is not a literal.
    'S=a.py; S=$DYNAMIC; python "$S"',
    'S=a.py; S=$(ls *.py); python "$S"',
    'S=$(ls *.py); python "$S"',
    'S=a.py; S=`ls b.py`; python "$S"',
    'S=a.py; S=$OTHER; python "$S"',
    'S=a.py; S="$HOME/b.py"; python "$S"',
    'S=a.py; S=*.py; python "$S"',
    'S=a.py; S=~/b.py; python "$S"',
    'S=a.py; S=b.py"x"; python "$S"',
    'S=a.py; S+=x; python "$S"',
    # Other ways the name can change.
    'S=a.py; for S in a.py b.py; do python "$S"; done',
    'S=a.py; for S in b.py; do :; done; python "$S"',
    'S=a.py; read -r S < name.txt; python "$S"',
    'S=a.py; unset S; python "$S"',
    'S=a.py; declare S=b.py; python "$S"',
    'S=a.py; local S=b.py; python "$S"',
    'S=a.py; typeset S=b.py; python "$S"',
    'S=a.py; readonly S=b.py; python "$S"',
    'S=a.py; printf -v S %s b.py; python "$S"',
    'S=a.py; eval "S=b.py"; python "$S"',
    'S=a.py; source ./env.sh; python "$S"',
    'S=a.py; . ./env.sh; python "$S"',
    'S=a.py; X=1 . ./env.sh; python "$S"',
    'f() { S=b.py; }; S=a.py; f; python "$S"',
    'function f { S=b.py; }; S=a.py; f; python "$S"',
    # Assignments whose effect on the run cannot be ordered.
    'S=a.py; true && S=b.py; python "$S"',
    'S=a.py; false || S=b.py; python "$S"',
    'S=a.py; (S=b.py); python "$S"',
    'S=a.py; if true; then S=b.py; fi; python "$S"',
    'S=a.py; echo x | S=b.py; python "$S"',
    'S=a.py & python "$S"',
    'S=a.py | python "$S"',
    'S=a.py || python "$S"',
    'true && S=a.py; python "$S"',
    'true && S=a.py && true; python "$S"',
    'true && S=a.py && true || python "$S"',
    # A prefix assignment does not set the name for the same line's expansion.
    'S=a.py python "$S"',
    'S=b.py; S=a.py python "$S"',
    # Single quotes are literal text.
    "S=a.py; python '$S'",
    "S=a.py; python '$S/x.py'",
    # The assignment comes after the run.
    'python "$S"; S=a.py',
    'python "$S" && S=a.py',
    # The value does not resolve to an existing script file.
    'S=missing.py; python "$S"',
    'D=nowhere; python "$D/run.py"',
    'S=scripts; python "$S"',
    'S=data/in.csv; python "$S"',
    # The use is somewhere a later iteration or branch could see another value.
    'S=a.py; for i in 1 2; do python "$S"; S=b.py; done',
    'S=a.py; while true; do python "$S"; done',
    # Not shell text.
    "S=a.py; echo 'python \"$S\"'",
    'S=a.py; : # python "$S"',
    'S=a.py\ncat > n.txt <<EOF\npython "$S"\nEOF',
    "echo 'S=a.py;'; python \"$S\"",
    'cat > n.txt <<EOF\nS=a.py\nEOF\npython "$S"',
    # Unquoted expansion that the shell would split or glob.
    "S='a.py b.py'; python $S",
    "IFS=/; S=scripts/run.py; python $S",
    # A value the interpreter would read as an option.
    'S=-c; python "$S" a.py',
    # Other shapes of expansion are not modelled.
    'S=a; python "$S.py"',
    'S=a.py; python "$S$T"',
    'S=a.py; python "${S:-b.py}"',
    'S=a.py; python "${S%.py}.py"',
    'D=.; python "$D/../a.py/$X"',
    # Review round 1. An operator at a line end still governs the next
    # line: the assignment is conditional, or runs in a pipeline's subshell.
    'S=a.py\ntest -f override.py &&\n  S=b.py\npython "$S"',
    'S=a.py; false &&\n\nS=b.py\npython "$S"',
    'S=a.py\ntrue ||\nS=b.py\npython "$S"',
    'S=a.py\ntrue |\nS=b.py\npython "$S"',
    'S=a.py\ntrue || # c\nS=b.py\npython "$S"',
    'S=a.py\nfalse && \\\n  S=b.py\npython "$S"',
    # A backgrounded or piped `&&` list runs in a subshell.
    'S=a.py\nS=b.py && sleep 1 &\npython "$S"',
    'S=a.py\nS=b.py && cat | cat\npython "$S"',
    # A builtin that sets a name it does not spell.
    'REPLY=a.py; read -r < name.txt; python "$REPLY"',
    'S=a.py; read -r < name.txt; python "$S"',
    'MAPFILE=a.py; mapfile < name.txt; python "$MAPFILE"',
    'OLDPWD=a.py; python "$OLDPWD"',
    '_=a.py; python "$_"',
    'S=a.py; : $[S=5]; python "$S"',
    # A quoted or escaped spelling of a word that can set any name.
    'S=a.py; \\source ./env.sh; python "$S"',
    'S=a.py; \\. ./env.sh; python "$S"',
    "S=a.py; 'source' ./env.sh; python \"$S\"",
    'S=a.py; "eval" "S=b.py"; python "$S"',
    # A compound command anywhere: its nesting is not followed.
    'S=a.py; while false; do for i in 1; do :; done; S=b.py; done; python "$S"',
    # Review round 2. `|&` at a line end is an open pipe too.
    'S=a.py; true |&\nS=b.py\npython "$S"',
    # A command word the text does not spell.
    'S=a.py; LOAD=source; "$LOAD" ./env.sh; python "$S"',
    'S=a.py; E=eval; $E "S=b.py"; python "$S"',
    'S=a.py; X=1 $E "S=b.py"; python "$S"',
    "S=a.py; $'eval' \"S=b.py\"; python \"$S\"",
    'S=a.py; {eval,} "S=b.py"; python "$S"',
    "S=a.py; echo $'\\'' ; S=b.py; echo \\' ; python \"$S\"",
    # A newline ends the interpreter's command: `"$S"` is the next one.
    'S=a.py\npython3 -u\n"$S"; true',
    # Arithmetic contexts assign too.
    'S=a.py; : ${x[S=7]}; python "$S"',
    'S=a.py; x[S=7]=1; python "$S"',
    'S=a.py; [[ 0 -eq "S=7" ]]; python "$S"',
    # zsh forms and names.
    'S=a.py; : ${S::=b.py}; python "$S"',
    'S=a.py; print -v "S" b.py; python "$S"',
    'USERNAME=a.py; python "$USERNAME"',
    'pipestatus=a.py; true; python "$pipestatus"',
    # Review round 3. A word that may expand to nothing shifts the operand.
    'S=a.py; unset W; python3 -W $W "$S"',
    # Assigning expansions inside double quotes.
    'S=a.py; : "$((S=5))"; python "$S"',
    'S=a.py; echo "n=$((S=5))"; python "$S"',
    'S=a.py; : "$[S=5]"; python "$S"',
    'S=a.py; : "${x[S=5]}"; python "$S"',
    'S=a.py; : "${S::=b.py}"; python "$S"',
    'S=a.py; x=abc; : ${x:S=1}; python "$S"',
    'S=a.py; test -v "x[S=5]"; python "$S"',
    # zsh.
    'S=a.py; repeat "S=1" :; python "$S"',
    'export -u S; S=a.py; python "$S"',
    'histchars=a.py; python $histchars',
    'HISTSIZE=a.py; python "$HISTSIZE"',
    # A heredoc delimiter the reader cannot read exactly.
    'S=a.py\ncat <<EO\\\nF\nEO\ncat <<\'X\'\nEOF\nS=b.py\nX\npython "$S"',
    # Guards pinned by review: word splitting, and an option-like value.
    "S='sub dir/my run.py'; python $S",
    'S=-x.py; python "$S"',
    # Review round 4. `printf -v` with the name attached.
    'S=a.py; printf -vS %s b.py; python "$S"',
    'S=a.py; printf -v S %s b.py; python "$S"',
    # Review round 5. zsh's `set -A` with a computed name.
    'S=a.py; name=S; set -A "$name" b.py; python "$S"',
    # Review round 6. A redirection before a computed command word.
    'S=a.py; E=eval; >/dev/null "$E" "S=b.py"; python "$S"',
    'S=a.py; E=eval; 2>/dev/null $E "S=b.py"; python "$S"',
    # A continued heredoc opener: the next line is shell text, not body.
    'S=a.py\ncat > notes.txt <<EOF && \\\nS=b.py\nnote\nEOF\npython "$S"',
]


@pytest.mark.parametrize("command", NOT_EXPANDED)
def test_unmodelled_forms_are_left_as_written(repo: Path, command: str) -> None:
    assert ev._expand_script_variables(command, repo) == command


@pytest.mark.parametrize("command", NOT_EXPANDED)
def test_unmodelled_forms_never_attribute_a_script(repo: Path, command: str) -> None:
    (repo / "name.txt").write_text("b.py\n", encoding="utf-8")
    (repo / "env.sh").write_text("S=b.py\n", encoding="utf-8")
    records = _run(repo, command)
    # `python '$S'`-style words may still be recorded under their own
    # (unreadable) spelling, as before; no real script is attributed.
    for record in records:
        assert Path(record.get("script") or "x").name not in {"a.py", "b.py", "run.py"}, command
        assert record.get("script_sha256") is None or record.get("script") is None, command


def test_dynamic_reassignment_does_not_attribute_the_earlier_literal(repo: Path) -> None:
    assert _run(repo, 'S=a.py; S=$DYNAMIC; python "$S"') == []


def test_loop_variable_does_not_attribute_the_earlier_literal(repo: Path) -> None:
    records = _run(repo, 'S=a.py; for S in a.py b.py; do python "$S"; done')
    assert _scripts(records) == []


@pytest.mark.parametrize("command, expected", [
    ('S=scripts/run.py; python "$S"', "S=scripts/run.py; python scripts/run.py"),
    ('D=scripts; python "$D/run.py" --n 2', "D=scripts; python scripts/run.py --n 2"),
    ("S='sub dir/my run.py'; python \"$S\"",
     "S='sub dir/my run.py'; python 'sub dir/my run.py'"),
    ('S=scripts/fit.R; R --file="$S"', "S=scripts/fit.R; R --file=scripts/fit.R"),
    # A later statement that only looks like an assignment in quoted text,
    # a comment or a heredoc body does not void the value.
    ("S=a.py; echo '; S=$X'; python \"$S\"", "S=a.py; echo '; S=$X'; python a.py"),
    ('S=a.py\n# S=$X\npython "$S"', "S=a.py\n# S=$X\npython a.py"),
    ('S=a.py\ncat > n.txt <<EOF\nS=$X\nEOF\npython "$S"',
     "S=a.py\ncat > n.txt <<EOF\nS=$X\nEOF\npython a.py"),
    # `x \` + `EOF` does not end an unquoted heredoc: `S=b.py` is body text.
    ('S=a.py\ncat <<EOF\nx \\\nEOF\nS=b.py\nEOF\npython "$S"',
     'S=a.py\ncat <<EOF\nx \\\nEOF\nS=b.py\nEOF\npython a.py'),
    # An unbroken `&&` list from the assignment to the run.
    ('true && S=a.py && python "$S"', "true && S=a.py && python a.py"),
])
def test_expansion_text(repo: Path, command: str, expected: str) -> None:
    assert ev._expand_script_variables(command, repo) == expected


def test_no_cwd_change_is_guessed(repo: Path) -> None:
    # `cd $WHERE` is not modelled: a relative value proves nothing.
    command = 'S=a.py; cd $WHERE; python "$S"'
    assert ev._expand_script_variables(command, repo) == command


# ---------- the managed-helper reading is unchanged ----------


def test_managed_helper_through_a_variable_is_still_not_an_analysis(repo: Path) -> None:
    plugin_root = Path(__file__).resolve().parents[3]
    helper = "skills/core/scripts/recall_lessons.py"
    assert (plugin_root / helper).is_file()
    state = repo / ".mycelium"
    state.mkdir()
    (state / "plugin-root").write_text(f"{plugin_root}\n", encoding="utf-8")
    for command in (
        f'P=$(cat .mycelium/plugin-root); python3 "$P/{helper}" --help',
        f'P={plugin_root}; python3 "$P/{helper}" --help',
        f'P={plugin_root}; python3 $P/{helper} --help',
    ):
        assert _run(repo, command) == [], command


# ---------- cost ----------


def test_long_commands_stay_fast(repo: Path) -> None:
    import time
    command = "S=a.py; " + "X=1; echo \"$X\" 'q'; " * 4000 + 'python "$S"'
    start = time.process_time()
    assert ev._expand_script_variables(command, repo).endswith("python a.py")
    assert time.process_time() - start < 5.0
