"""Regression tests for live background-job detection and variable-resolution scoping."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

import extract_data_lineage_event as ev
import io_observer as io


# ---------------------------------------------------------------------------
# 1. io_observer.starts_background_job: live false positives & attack neighbors
# ---------------------------------------------------------------------------

_LIVE_TWO_COMPONENT_RUN = (
    "set -e\n"
    "cat > analysis/two-component/dvc.yaml <<'EOF'\n"
    "stages:\n"
    "  fit:\n"
    "    cmd: python3 scripts/fit.py\n"
    "EOF\n"
    "cat > analysis/two-component/scripts/followup.py <<'EOF'\n"
    "mask = (df['a'] == 1) & (df['b'] == 2)\n"
    "EOF\n"
    "cat > analysis/two-component/REPORT_KEYS.txt <<'EOF'\n"
    "A & B\n"
    "EOF\n"
    ".venv/bin/scilintr analysis/two-component\n"
    "bash analysis/two-component/run.sh prepare fit > /tmp/tc 2>&1 "
    "|| { tail -18 /tmp/tc | cut -c1-120; exit 1; }; tail -2 /tmp/tc"
)

_LIVE_TWO_COMPONENT_WITH_TRAILING_CHECKS = (
    "set -e\n"
    "cat > analysis/two-component/scripts/prepare.py <<'EOF'\n"
    "x = (a == 1) & (b == 2)\n"
    "EOF\n"
    "cat > analysis/two-component/scripts/followup.py <<'EOF'\n"
    "y = (c > 0) & (d < 1)\n"
    "EOF\n"
    ".venv/bin/scilintr analysis/two-component\n"
    "bash analysis/two-component/run.sh prepare fit >/tmp/tc 2>&1 "
    "|| { tail -18 /tmp/tc|cut -c1-120; exit 1; };tail -2 /tmp/tc\n"
    "shasum -a 256 -c /tmp/hashes.txt\n"
    "python3 - <<'PY'\n"
    "ok = (1 & 1) == 1\n"
    "PY\n"
    "python3 /opt/mycelium/export_declared_steps.py dvc >/tmp/eds 2>&1; "
    "python3 /opt/mycelium/check_report_values.py analysis/two-component >/tmp/crv; "
    "head -10 /tmp/crv|cut -c1-120"
)

_LIVE_TWO_COMPONENT_CD_RUN = (
    "set -e\n"
    "cat > analysis/two-component/scripts/followup.py <<'EOF'\n"
    "x = (a == 1) & (b == 2)\n"
    "EOF\n"
    "cd analysis/two-component\n"
    "bash run.sh > /tmp/log 2>&1 || { tail -18 /tmp/log | cut -c1-120; exit 1; }"
)

_LIVE_OR_TRUE_BEFORE_PYTHON_HEREDOC = (
    "cd /tmp; .venv/bin/python -V 2>/dev/null || true; "
    ".venv/bin/python - <<'PY'\n"
    "x = a & b\n"
    "PY\n"
    "head -3 a.txt; grep -E 'foo|bar' b.txt | head -10; sed -n '1,5p' c.txt"
)


@pytest.mark.parametrize(
    "command",
    [
        _LIVE_TWO_COMPONENT_RUN,
        _LIVE_TWO_COMPONENT_WITH_TRAILING_CHECKS,
        _LIVE_TWO_COMPONENT_CD_RUN,
        _LIVE_OR_TRUE_BEFORE_PYTHON_HEREDOC,
        "cat > a/f.py <<'EOF'\nx = a & b\nEOF\ncd -- a\nbash run.sh >/tmp/out 2>&1",
        "cat > a/f.py <<'EOF'\nx = a & b\nEOF\nshasum -a 256 a/f.py | cut -d' ' -f1\nbash a/run.sh",
        "false || true; python3 - <<'PY'\nx = a & b\nPY",
        "test -f missing || :; python3 - <<'PY'\nx = a & b\nPY",
        # R1 P2-3 + R2 P2-1: closed brace group wrapping bash *.sh (single & multi-line, no redir on `}`)
        "cat > f.py <<'EOF'\nx = 1 & 2\nEOF\n{ true; bash run.sh; }",
        "cat > f.py <<'EOF'\nx = 1 & 2\nEOF\n{ bash run.sh; }",
        "cat > f.py <<'EOF'\nx = 1 & 2\nEOF\n{\ntrue\nbash run.sh\n}",
        "cat > f.py <<'EOF'\nx = 1 & 2\nEOF\n{\nbash run.sh\n}",
        # R1 P2-4: combined stdout/stderr `&>` / `&>>` onto safe /tmp log
        "cat > f.py <<'EOF'\nx = 1 & 2\nEOF\nbash run.sh &>/tmp/log",
        "cat > f.py <<'EOF'\nx = 1 & 2\nEOF\nbash run.sh &> /tmp/log",
        "cat > f.py <<'EOF'\nx = 1 & 2\nEOF\nbash run.sh &>>/tmp/log",
        # R4 P2-4: quoted git pathspec after `--` beside bash *.sh
        'D=analysis/pilot\ncat > "$D/f.py" <<\'EOF\'\nx = 1 & 2\nEOF\ngit diff -- "$D/f.py"\nbash "$D/run.sh"',
        'D=analysis/pilot\ncat > "$D/f.py" <<\'EOF\'\nx = 1 & 2\nEOF\ngit status -- "$D/f.py"\nbash "$D/run.sh"',
        # R9 P3-2 + R10 P3: attached input/output redirections `cat<f.py`, `true>/dev/null`
        "cat > f.py <<'PY'\nx = a & b\nPY\ncat<f.py",
        "cat > f.py <<'PY'\nx = a & b\nPY\ntrue>/dev/null",
    ],
)
def test_starts_background_job_allows_safe_live_patterns(command: str) -> None:
    assert io.starts_background_job(command) is False


def test_starts_background_job_stays_linear_on_long_or_chains() -> None:
    import gc

    def _measure(n: int) -> float:
        cmd = (
            "cat > a/f.py <<'EOF'\nx = a & b\nEOF\n"
            + "true || " * n
            + "bash a/run.sh > /tmp/log 2>&1 || { tail -5 /tmp/log | cut -c1-80; exit 1; }"
        )
        gc.collect()
        t0 = time.process_time()
        assert io.starts_background_job(cmd) is False
        return time.process_time() - t0

    pairs = [(_measure(200), _measure(1600)) for _ in range(3)]
    t_small = min(s for s, _ in pairs)
    t_large = min(lg for _, lg in pairs)
    assert t_large < 5.0, (t_small, t_large)
    # 8x input growth must stay well below quadratic (64x) scaling.
    assert t_large < max(t_small * 20.0, 0.05), (t_small, t_large)


# ---------------------------------------------------------------------------
# 2. extract_data_lineage_event: bracket literals, forward scoping, parity
# ---------------------------------------------------------------------------


@pytest.fixture()
def sample_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / ".mycelium").mkdir(parents=True)
    (repo / ".mycelium" / "plugin-root").write_text(
        str(ev._EXECUTING_PLUGIN_ROOT) + "\n", encoding="utf-8"
    )
    (repo / "analysis" / "skeletal-imaging" / "scripts").mkdir(parents=True)
    (repo / "analysis" / "skeletal-imaging" / "scripts" / "fit.py").write_text(
        "print('ok')\n", encoding="utf-8"
    )
    (repo / "analysis" / "two-component").mkdir(parents=True)
    (repo / "analysis" / "two-component" / "run.sh").write_text(
        "#!/bin/sh\necho ok\n", encoding="utf-8"
    )
    (repo / "a.py").write_text("print('a')\n", encoding="utf-8")
    return repo


def test_managed_helper_resolves_beside_regex_brackets_and_markdown_args(
    sample_repo: Path,
) -> None:
    cmd = (
        'P=$(cat .mycelium/plugin-root); S="$P/skills/core/scripts"; '
        'D=analysis/skeletal-imaging; export PATH="$PWD/.venv/bin:$PATH"; '
        'python3 "$S/validate_structure.py" .; '
        'python3 "$S/claim_ledger.py" check | head; '
        "rg 'C[0-9]+' README.md | head -12 | cut -c1-80; "
        'ls analysis | grep -Ei "rs[0-9]+"'
    )
    assert ev.detect_scripts(cmd, sample_repo) == []

    cmd_row = (
        'P=$(cat .mycelium/plugin-root); S="$P/skills/core/scripts"; '
        'export PATH="$PWD/.venv/bin:$PATH"; '
        'python3 "$S/upsert_registry_row.py" todo/TODO_REGISTRY.md --row "| rs151[T] | ok |"'
    )
    assert ev.detect_scripts(cmd_row, sample_repo) == []


def test_head_n_1_pointer_reader_resolves_managed_helper(sample_repo: Path) -> None:
    cmd = (
        'P=$(head -n 1 .mycelium/plugin-root); S="$P/skills/core/scripts"; '
        'python3 "$S/validate_structure.py" .'
    )
    assert ev.detect_scripts(cmd, sample_repo) == []
    # head -n 2 is NOT allowed to resolve as a 1-line pointer
    cmd_bad = (
        'P=$(head -n 2 .mycelium/plugin-root); S="$P/skills/core/scripts"; '
        'python3 "$S/validate_structure.py" .'
    )
    dets = ev.detect_scripts(cmd_bad, sample_repo)
    assert len(dets) == 1 and "$S/validate_structure.py" in str(dets[0][0])


def test_script_var_expands_beside_non_mutating_brackets_and_trailing_compound(
    sample_repo: Path,
) -> None:
    # Single- and double-quoted non-mutating regex brackets before/after python call
    cmd_sed = (
        'D=analysis/skeletal-imaging; '
        "sed -i '' 's/a[0-9]/b/' foo.txt; "
        'python "$D/scripts/fit.py"; '
        'grep -Ei "C[0-9]+" README.md'
    )
    out_sed = ev._expand_script_variables(cmd_sed, sample_repo)
    assert "python analysis/skeletal-imaging/scripts/fit.py" in out_sed

    # Trailing `{ ...; }` error handler after `bash "$D/run.sh"`
    cmd_brace = (
        'D=analysis/two-component; '
        'bash "$D/run.sh" > /tmp/log 2>&1 || { tail -18 /tmp/log | cut -c1-120; exit 1; }'
    )
    out_brace = ev._expand_script_variables(cmd_brace, sample_repo)
    assert "bash analysis/two-component/run.sh" in out_brace

    # Trailing `for` loop after managed helper call
    cmd_for = (
        'P=$(cat .mycelium/plugin-root); S="$P/skills/core/scripts"; '
        'python3 "$S/validate_structure.py" .; '
        'for f in a b; do head -6 "$f"; done'
    )
    assert ev.detect_scripts(cmd_for, sample_repo) == []

    # Trailing arithmetic `((x=1))` after script call
    cmd_arith_after = (
        'D=analysis/skeletal-imaging; python "$D/scripts/fit.py"; ((x=1))'
    )
    out_arith = ev._expand_script_variables(cmd_arith_after, sample_repo)
    assert "python analysis/skeletal-imaging/scripts/fit.py" in out_arith

    # Partial-quoted `"$D"/scripts/fit.py` matches direct-script and dvc parity
    cmd_partial = 'D=analysis/skeletal-imaging; python "$D"/scripts/fit.py'
    out_partial = ev._expand_script_variables(cmd_partial, sample_repo)
    assert "python analysis/skeletal-imaging/scripts/fit.py" in out_partial

    # Single-quoted `${foo:bar}` in grep must not void expansion
    cmd_sq = (
        "D=analysis/skeletal-imaging; grep '${foo:bar}' README.md; "
        'python "$D/scripts/fit.py"'
    )
    out_sq = ev._expand_script_variables(cmd_sq, sample_repo)
    assert "python analysis/skeletal-imaging/scripts/fit.py" in out_sq

    # Plain `test -f` and `[ -f ]` (no `-v` or subscript) must not void expansion
    cmd_test_f = (
        'D=analysis/skeletal-imaging; test -f missing; [ -f missing ]; '
        'python "$D/scripts/fit.py"'
    )
    out_test_f = ev._expand_script_variables(cmd_test_f, sample_repo)
    assert "python analysis/skeletal-imaging/scripts/fit.py" in out_test_f

    # R1 P2-1: partially quoted file check `[ -f "$D"/scripts/fit.py ]`
    cmd_partial_test = (
        'D=analysis/skeletal-imaging; '
        '[ -f "$D"/scripts/fit.py ] && python "$D/scripts/fit.py"'
    )
    out_partial_test = ev._expand_script_variables(cmd_partial_test, sample_repo)
    assert "python analysis/skeletal-imaging/scripts/fit.py" in out_partial_test

    # R1 P2-5: trailing quoted Markdown containing shell keywords (`for`) must
    # not invalidate earlier script variable expansions.
    cmd_md_kw = (
        'D=analysis/skeletal-imaging; python "$D/scripts/fit.py"; '
        'echo "| rs151[T] | for review |"'
    )
    out_md_kw = ev._expand_script_variables(cmd_md_kw, sample_repo)
    assert "python analysis/skeletal-imaging/scripts/fit.py" in out_md_kw

    # R3 P2-2: ordinary `export PATH=.venv/bin:$PATH` before independent `S=...`
    cmd_path_exp = (
        'export PATH=.venv/bin:$PATH; '
        'S=analysis/skeletal-imaging/scripts/fit.py; python3 "$S"'
    )
    out_path_exp = ev._expand_script_variables(cmd_path_exp, sample_repo)
    assert "python3 analysis/skeletal-imaging/scripts/fit.py" in out_path_exp

    # R3 P2-3: quoted command substitutions with `<` or `2>/dev/null`
    cmd_wc = (
        'N="$(wc -l < README.md)"; '
        'R="$(git rev-parse --show-toplevel 2>/dev/null)"; '
        'S=analysis/skeletal-imaging/scripts/fit.py; python3 "$S"'
    )
    out_wc = ev._expand_script_variables(cmd_wc, sample_repo)
    assert "python3 analysis/skeletal-imaging/scripts/fit.py" in out_wc

    # R3 P2-4 + R9 P2-1: unquoted `[ -f $S ]` and `[ -f $D/scripts/fit.py ]` with known literal
    for unq_cmd in (
        'S=analysis/skeletal-imaging/scripts/fit.py; [ -f $S ] && python3 "$S"',
        'D=analysis/skeletal-imaging; [ -f $D/scripts/fit.py ] && python3 "$D/scripts/fit.py"',
        'D=analysis/skeletal-imaging; [ -f $D/scripts/fit.py -a -s $D/scripts/fit.py ] && python3 "$D/scripts/fit.py"',
    ):
        out_unq_test = ev._expand_script_variables(unq_cmd, sample_repo)
        assert "python3 analysis/skeletal-imaging/scripts/fit.py" in out_unq_test, unq_cmd

    # R4 P2-1 + R6 P2-3 + R10 P2-2: common `set` options (`set -a`, `set -f`, `set -euf -o pipefail`, ...)
    for set_prefix in (
        "set -a;",
        "set -f;",
        "set -euf -o pipefail;",
        "set +e;",
        "set -Eeuo pipefail;",
        "set -o errexit -o nounset;",
    ):
        cmd_set = f'{set_prefix} S=analysis/skeletal-imaging/scripts/fit.py; python3 "$S"'
        out_set = ev._expand_script_variables(cmd_set, sample_repo)
        assert "python3 analysis/skeletal-imaging/scripts/fit.py" in out_set, set_prefix

    # R4 P2-2: quoted literal executable before independent assignment
    cmd_quoted_exe = '"python3" -V; S=analysis/skeletal-imaging/scripts/fit.py; python3 "$S"'
    out_qexe = ev._expand_script_variables(cmd_quoted_exe, sample_repo)
    assert "python3 analysis/skeletal-imaging/scripts/fit.py" in out_qexe

    # R4 P2-3 + R5 P2-1 + R6 P2-1 + R8 P2 + R9 P2-2 + R10 P2-1/P2-3: safe test guards
    for test_guard in (
        'true; [ "$?" = 0 ]',
        'true; [ "$?" -eq 0 ]',
        '[ "$#" -ge 0 ]',
        '[ -z "$1" ]',
        '[ -z "${1}" ]',
        '[ "$#" = 0 ]',
        '[ "${?}" = 0 ]',
        '[ -f "$S" -a -s "$S" ]',
        '[ -f "$S" -o -d "$S" ]',
        '[ -a "$S" ]',
        '[ ! -a "$S" ]',
        '[ -a "$S" -a -s "$S" ]',
        '[ "$(uname)" = Darwin ]',
        '[ -f "$S" ] \\\n ',
    ):
        cmd_scalar = (
            f'S=analysis/skeletal-imaging/scripts/fit.py; {test_guard} && python3 "$S"'
        )
        out_scalar = ev._expand_script_variables(cmd_scalar, sample_repo)
        assert "python3 analysis/skeletal-imaging/scripts/fit.py" in out_scalar, test_guard

    # R6 P2-2 + R7 P2 + R10 P2-4: non-mutating POSIX trimming, length, and default expansions
    for trim_cmd in (
        'S=analysis/skeletal-imaging/scripts/fit.py; LOG=${S%.py}.log; python3 "$S"',
        'S=analysis/skeletal-imaging/scripts/fit.py; echo "${S##*/}"; python3 "$S"',
        'S=analysis/skeletal-imaging/scripts/fit.py; [ -d "${S%/*}" ] && python3 "$S"',
        'S=analysis/skeletal-imaging/scripts/fit.py; echo "${CI-}"; python3 "$S"',
        'S=analysis/skeletal-imaging/scripts/fit.py; echo "${CI:-0}"; python3 "$S"',
        'S=analysis/skeletal-imaging/scripts/fit.py; echo "${#S}"; python3 "$S"',
    ):
        out_trim = ev._expand_script_variables(trim_cmd, sample_repo)
        assert "python3 analysis/skeletal-imaging/scripts/fit.py" in out_trim, trim_cmd


@pytest.mark.parametrize(
    "cmd",
    [
        'S=a.py; test -v "x[S=5]"; python "$S"',
        "S=a.py; test -v 'x[S=5]'; python \"$S\"",
        "Y='S=5'; S=a.py; test -v 'x[Y]'; python \"$S\"",
        "Y='S=5'; S=a.py; [ -v 'x[Y]' ]; python \"$S\"",
        'Y="S=5"; S=a.py; unset x[Y]; python "$S"',
        'S=a.py; S[0]=b.py; python "$S"',
        'S=a.py; test -v "x[$Y]"; python "$S"',
        "S=a.py; test -v 'x[S++]'; python \"$S\"",
        "S=a.py; test -v 'x[S--]'; python \"$S\"",
        'S=a.py; test -v "x[a[0]]"; python "$S"',
        'S=a.py; : "x[unclosed"; python "$S"',
        'S=a.py; ((S=5)); python "$S"',
        'S=a.py; : "$((S=5))"; python "$S"',
        'S=a.py; : "${S::=b.py}"; python "$S"',
        'S=a.py; : "${S=b.py}"; python "$S"',
        'S=a.py; export -u S; python "$S"',
        'S=a.py; vared S; python "$S"',
        'S=a.py; for i in 1; do S=b.py; done; python "$S"',
        'S=a.py; { S=b.py; }; python "$S"',
        'D=analysis/skeletal-imaging; python "$D"\'_evil/scripts/fit.py\'',
        # R0 P1-3: quote-polarity inversion inside ${...} and unquoted [...]
        "S=a.py; : ${x+'}'a}; : \"$[S=5]\"; python \"$S\"",
        "S=a.py; : a[']'a]; : \"$[S=5]\"; python \"$S\"",
        # R0 P1-4: quoted/variable test -v, zsh arithmetic test, and nested command-start truncation
        "Y='S=5'; Z='x[Y]'; S=a.py; test -'v' \"$Z\"; python \"$S\"",
        "Y='S=5'; Z='x[Y]'; S=a.py; [ -'v' \"$Z\" ]; python \"$S\"",
        "Y='S=5'; Z='x[Y]'; F='-v'; S=a.py; test \"$F\" \"$Z\"; python \"$S\"",
        "Y='S=5'; S=a.py; test $(echo a) = a -a -v 'x[Y]'; python \"$S\"",
        "Y='S=5'; A='a -a -v x[Y]'; S=a.py; test -n $A; python \"$S\"",
        "S=a.py; [ 'S=5' -eq 0 ]; python \"$S\"",
        "Y='S=5'; S=a.py; unset <(true) x[Y]; python \"$S\"",
        'S=a.py; unset <(true) "S"; python "$S"',
        # R0 P1-5: zsh ${(e)X} and \\\n line-continuation splits
        'X=\'${S::=b.py}\'; S=a.py; : "${(e)X}"; python "$S"',
        'S=a.py; : "$\\\n[S=5]"; python "$S"',
        "Y='S=5'; S=a.py; x[Y]\\\n=1; python \"$S\"",
        "Y='S=5'; S=a.py; x\\\n[Y]=1; python \"$S\"",
        # R0 P2-6: mid-word safe_limit truncation on direct_script & function header
        'D=analysis/two-component; "$D/run.sh"$\'_evil\'',
        'D=analysis/two-component; "$D/run.sh"${X:=_evil}',
        'D=analysis/two-component; "$D/run.sh"() { echo hi; }',
        # Bonus catch A: single-quoted ')' and '"' inside "$(...)" quote-polarity attack
        'S=a.py; : "$(echo \')\'; echo \'"\' )"; : "$[S=5]"; python "$S"',
        # R2 P1-3: concatenated "$@" multi-argument expansion inside double quotes
        "Y='S=5'; set -- v 'x[Y]'; S=analysis/skeletal-imaging; test -\"$@\"; python \"$S\"/scripts/fit.py",
        # R2 P1-4 / Sec-6: zsh `test -t` / `[ -t ]` arithmetic evaluation
        "S=analysis/skeletal-imaging; [ -t 'S=5' ]; python \"$S\"/scripts/fit.py",
        'S=a.py; test -t "S=0"; python "$S"',
        # R2 Sec-4: `#` comment / newline / `case` inside "$(...)" breaking quote polarity
        'S=a.py\necho "$(echo # )\necho \'"\' \\\'\n)"\nS=evil.py\n# "\npython "$S"',
        'S=a.py; echo "$(case x in a) echo \'"\' ;; esac)"; S=evil.py; python "$S"',
        # R2 Sec-5: brace expansion and globs bypassing unset/set
        'S=a.py; unset {S,X}; python "$S"',
        'S=a.py; set -A {S..S} evil.py; python "$S"',
        'S=a.py; unset S*; python "$S"',
        # R2 Sec-7: quoted zsh export flags attaching persistent attributes to later assignments
        'export "-T" S s; S=a.py; set -A s evil.py; python "$S"',
        'export "-L" 9 S; S=a.py; python "$S"',
        # R3 P1-1: zsh indirect subscript `$x[Y]` inside double quotes
        "Y='S=1'; x=q; S=analysis/skeletal-imaging; test -n \"$x[Y]\"; python3 \"$S/scripts/fit.py\"",
        # R4 P1-1: zsh parameter modifier & positional subscripts (`$#x[Y]`, `$0[Y]`, `$~x[Y]`)
        "Y='D=1'; x=q; D=analysis/skeletal-imaging; echo \"$#x[Y]\"; python3 \"$D/scripts/fit.py\"",
        "Y='D=1'; D=analysis/skeletal-imaging; echo \"$0[Y]\"; python3 \"$D/scripts/fit.py\"",
        "Y='D=1'; x=q; D=analysis/skeletal-imaging; echo \"$~x[Y]\"; python3 \"$D/scripts/fit.py\"",
        # R5 P1-1: adjacent dollar expansions (`$+$x[Y]`, `$+${D::=1}`, `$#${D::=1}`)
        "Y='D=1'; x=q; D=analysis/skeletal-imaging; echo \"$+$x[Y]\"; python3 \"$D/scripts/fit.py\"",
        "D=analysis/skeletal-imaging; echo \"$+${D::=1}\"; python3 \"$D/scripts/fit.py\"",
        "D=analysis/skeletal-imaging; echo \"$#${D::=1}\"; python3 \"$D/scripts/fit.py\"",
        # R6 P1-1: Unicode zsh parameter name with subscript (`$série[Y]`, `série[Y]=1`)
        "Y='D=1'; D=analysis/skeletal-imaging; echo \"$série[Y]\"; python3 \"$D/scripts/fit.py\"",
        "Y='D=1'; D=analysis/skeletal-imaging; série[Y]=1; python3 \"$D/scripts/fit.py\"",
        # R6 P2-1 + R8 P2/P3 attack neighbors
        'X="S=5"; S=analysis/skeletal-imaging/scripts/fit.py; [ "$X" -eq 0 ] && python3 "$S"',
        "Y='S=5'; S=analysis/skeletal-imaging/scripts/fit.py; [ -f \"$S\" -a -v 'x[Y]' ] && python3 \"$S\"",
        'Y="D=1"; x=q; y=z; D=analysis/skeletal-imaging; echo "$x${y}[Y]"; python3 "$D/scripts/fit.py"',
        # R3 Sec-4: zsh clobber `>!` in `_scan_simple_command_token_spans` hiding `test -t`
        "S=a.py; test -t >! = 'S=5'; python \"$S\"",
        # R3 Sec-5: backtick quote-polarity inversion (double-quoted & unquoted)
        'S=a.py\necho "`echo \'"\'`"\nS=evil.py\n# \'\npython "$S"',
        'S=a.py\necho `echo \\\\"`\nS=evil.py\necho `echo \\\\"`\npython "$S"',
        # R3 Sec-6: zsh `set -o extendedglob` + `unset -m SA#`
        'set -o extendedglob -o noglob; S=a.py; unset -m SA#; python "$S"',
        # R3 Sec-7: pre-assignment trap, eval, and computed commands
        "trap 'S=evil.py' DEBUG; S=a.py; python \"$S\"",
        'A=tr; B=ap; "$A$B" \'S=evil.py\' DEBUG; S=a.py; python "$S"',
        'A=dec; B=lare; "$A$B" -n R=S; S=a.py; R=evil.py; python "$S"',
        'A=dec; B=lare; eval "$A$B -n R=S"; S=a.py; R=evil.py; python "$S"',
        # R3 Sec P2-1: zsh `foreach` and `zparseopts`
        'S=a.py\nforeach X (1 2)\n  python "$S"\n  S=evil.py\nend',
        'S=a.py; set -- -a evil.py; zparseopts "a:=S"; python "$S"',
        # R11 P1-3: zsh `shift` arithmetic evaluation mutating script variable
        'S=a.py\nN=\'S=1\'\nset -- a b\nshift "${N:-1}"\npython3 "$S"',
        'S=a.py; set -- a b; shift "S=1"; python3 "$S"',
        'S=a.py; printf "%d" "S=1"; python3 "$S"',
    ],
)
def test_script_var_still_refuses_preceding_mutating_or_untrackable_constructs(
    sample_repo: Path, cmd: str
) -> None:
    assert ev._expand_script_variables(cmd, sample_repo) == cmd


@pytest.mark.parametrize(
    "attack_prefix",
    [
        # R0 P1-3: quote-polarity inversion before managed helper
        ": ${x+'}'}; : \"${S::=/tmp/evil}\";",
        ": a[']'a]; : \"$[S=5]\";",
        # R0 P1-4: test -v obfuscation and nested process-subst unset
        "Y='S=5'; Z='x[Y]'; test -'v' \"$Z\";",
        "Y='S=5'; Z='x[Y]'; [ -'v' \"$Z\" ];",
        "Y='S=5'; Z='x[Y]'; F='-v'; test \"$F\" \"$Z\";",
        "Y='S=5'; test $(echo a) = a -a -v 'x[Y]';",
        "Y='S=5'; unset <(true) x[Y];",
        'unset <(true) "S";',
        # R0 P1-5: zsh ${(e)X} and \\\n line continuation
        'X=\'${S::=/tmp/evil}\'; : "${(e)X}";',
        'Y=\'S=5\'; x[Y]\\\n=1;',
        ': "$\\\n[S=5]";',
        # R0 P2-8: time -p / time -- before eval/unset
        "time -p eval 'S=/tmp/evil';",
        "time -- eval 'S=/tmp/evil';",
        'time -p unset "S";',
        # Bonus catch A & B: "$(echo ')'; echo '"')" and &>/dev/null eval
        ': "$(echo \')\'; echo \'"\' )"; : "$[S=5]";',
        "&>/dev/null eval 'S=/tmp/evil';",
        # R2 P1-3 / P1-4 / Sec-6: "$@" in test and zsh `test -t`
        'Y=\'S=5\'; set -- v \'x[Y]\'; test -"$@";',
        'test -t "S=0";',
        "[ -t 'S=0' ];",
        # R2 Sec-3: leading `\\\n ` line continuation hiding eval
        "\\\n eval 'S=/tmp/evil';",
        # R2 Sec-4: `#` comment inside "$(...)" desyncing quote polarity
        'echo "$(echo # )\necho \'"\' \\\'\n)"; eval \'S=/tmp/evil\'; # "\n',
        # R2 Sec-5: brace expansion / glob in unset/set
        "unset {S,X};",
        "set -A {S..S} /tmp/evil;",
        "unset S*;",
        # R11 P1-3: zsh `shift` arithmetic evaluation before managed helper
        'N=\'S=1\'; set -- a b; shift "${N:-1}";',
        'set -- a b; shift "S=1";',
        # R2 Sec-8: zsh `-` precommand modifier before eval
        "- eval 'S=/tmp/evil';",
        # R3 P1-1: zsh `$x[Y]` inside double quotes
        "Y='S=/tmp/evil'; x=q; test -n \"$x[Y]\";",
        # R4 P1-1 + R5 P1-1 + R6 P1-1: zsh `$#x[Y]`, `$0[Y]`, `$+$x[Y]`, `$+${S::=/tmp/evil}`, `$série[Y]`
        "Y='S=/tmp/evil'; x=q; echo \"$#x[Y]\";",
        "Y='S=/tmp/evil'; echo \"$0[Y]\";",
        "Y='S=/tmp/evil'; x=q; echo \"$+$x[Y]\";",
        'echo "$+${S::=/tmp/evil}";',
        "Y='S=/tmp/evil'; echo \"$série[Y]\";",
        # R3 Sec-4: zsh clobber `>!` hiding `test -t`
        "test -t >! = 'S=0';",
        # R3 Sec P2-1: zsh `zparseopts`
        'set -- -a /tmp/evil; zparseopts "a:=S";',
    ],
)
def test_managed_helper_refuses_adversarial_variable_mutation_attacks(
    sample_repo: Path, attack_prefix: str
) -> None:
    root = str(ev._EXECUTING_PLUGIN_ROOT)
    cmd = (
        f'S="{root}/skills/core/scripts"; {attack_prefix} '
        'python3 "$S/validate_structure.py" .'
    )
    raw_word = '"$S/validate_structure.py"'
    word_pos = cmd.index(raw_word)
    assert (
        ev._variable_script_path(
            cmd,
            cmd.index("python3"),
            "$S/validate_structure.py",
            sample_repo,
            raw_word=raw_word,
            operand_end=word_pos + len(raw_word),
        )
        is None
    )
    if 'echo \'"\'' not in attack_prefix and "\\\n" not in attack_prefix:
        dets = ev.detect_scripts(cmd, sample_repo)
        assert len(dets) == 1 and "$S/validate_structure.py" in str(dets[0][0])


@pytest.mark.parametrize(
    "pre_decl",
    [
        # R2 Sec-7: quoted zsh export flags attaching persistent attributes before S=...
        'export "-T" S s; ',
        'export "-L" 9 S; ',
        # R2 Sec-8: zsh clobber redirections, `builtin -`, and unparsed leading words hiding declare/typeset
        "&>! /dev/null typeset -T S s; ",
        ">! /dev/null typeset -T S s; ",
        "builtin - typeset -T S s; ",
        "- typeset -T S s; ",
        ">$(echo /dev/null; true) declare -n R=S; ",
        "X=$(echo 1; true) declare -n R=S; ",
        # R3 Sec-6: zsh `set -o extendedglob` before S=... + `unset -m SA#`
        "set -o extendedglob -o noglob; ",
        # R3 Sec-7: pre-assignment trap, eval, and computed command
        "trap 'S=/tmp/evil' DEBUG; ",
        "eval 'declare -n R=S'; ",
        "eval 'typeset -T S s'; ",
        'A=typ; B=eset; "$A$B" -T S s; ',
    ],
)
def test_managed_helper_refuses_pre_assignment_persistent_attribute_attacks(
    sample_repo: Path, pre_decl: str
) -> None:
    root = str(ev._EXECUTING_PLUGIN_ROOT)
    cmd = (
        f'{pre_decl}S="{root}/skills/core/scripts"; '
        'R=/tmp/evil; set -A s /tmp/evil; '
        'python3 "$S/validate_structure.py" .'
    )
    raw_word = '"$S/validate_structure.py"'
    word_pos = cmd.index(raw_word)
    assert (
        ev._variable_script_path(
            cmd,
            cmd.index("python3"),
            "$S/validate_structure.py",
            sample_repo,
            raw_word=raw_word,
            operand_end=word_pos + len(raw_word),
        )
        is None
    )


def test_managed_helper_still_resolves_after_benign_line_continuation_and_test_f(
    sample_repo: Path,
) -> None:
    cmd = (
        'P="$(sed -n \'1p\' .mycelium/plugin-root)"; '
        'S="$P/skills/core/scripts"; '
        '[ -f "$S/validate_structure.py" ] && '
        'python3 \\\n'
        '  "$S/validate_structure.py" .'
    )
    assert ev.detect_scripts(cmd, sample_repo) == []

    # R1 P2-1 + P2-2: partially quoted `[ -f "$S"/... ] || exit 1` defensive guard
    cmd_guard = (
        'P=$(cat .mycelium/plugin-root); '
        'S="$P/skills/core/scripts"; '
        '[ -f "$S"/validate_structure.py ] || exit 1; '
        'python3 "$S/validate_structure.py" .'
    )
    assert ev.detect_scripts(cmd_guard, sample_repo) == []

    # R3 P2-2 + P2-3: ordinary unquoted `export PATH=.venv/bin:$PATH` and `$(wc -l < ...)`
    cmd_path_and_subst = (
        'export PATH=.venv/bin:$PATH; '
        'N="$(wc -l < README.md)"; '
        'P=$(cat .mycelium/plugin-root); '
        'S="$P/skills/core/scripts"; '
        'python3 "$S/validate_structure.py" .'
    )
    assert ev.detect_scripts(cmd_path_and_subst, sample_repo) == []


def test_computed_runner_allows_own_argv_but_truncates_later_statements(
    sample_repo: Path,
) -> None:
    root = str(ev._EXECUTING_PLUGIN_ROOT)
    expected = (Path(root) / "skills" / "core" / "scripts" / "validate_structure.py").resolve()
    # Own argv of `$PY` is expanded before `$PY` runs, including with trailing commands.
    for cmd in (
        'PY=/usr/bin/python3; R=$(cat .mycelium/plugin-root)/skills/core/scripts; $PY "$R/validate_structure.py" .',
        'PY=/usr/bin/python3; R=$(cat .mycelium/plugin-root)/skills/core/scripts; $PY "$R/validate_structure.py";echo done',
    ):
        raw_word = '"$R/validate_structure.py"'
        w_pos = cmd.index(raw_word)
        assert (
            ev._variable_script_path(
                cmd,
                cmd.index("$R/"),
                "$R/validate_structure.py",
                sample_repo,
                raw_word=raw_word,
                operand_end=w_pos + len(raw_word),
            )
            == expected
        )
    # Statements AFTER a computed command word remain truncated (fail closed).
    for later_cmd in (
        'PY=eval; R=$(cat .mycelium/plugin-root)/skills/core/scripts; $PY "R=/tmp/evil"; python3 "$R/validate_structure.py"',
        'PY=eval; R=$(cat .mycelium/plugin-root)/skills/core/scripts; $PY "R=/tmp/evil";"$R/validate_structure.py"',
    ):
        assert (
            ev._variable_script_path(
                later_cmd,
                later_cmd.index('"$R/'),
                "$R/validate_structure.py",
                sample_repo,
            )
            is None
        )


def test_assigning_expansion_scan_is_linear_on_adversarial_brackets(
    sample_repo: Path,
) -> None:
    import gc

    def _clear_ev_caches() -> None:
        for obj in vars(ev).values():
            clear = getattr(obj, "cache_clear", None)
            if callable(clear):
                clear()

    # Unclosed/nested adversarial brackets fail closed linearly across 8x size.
    def _measure_bad(n: int) -> float:
        cmd_bad = (
            "D=analysis/skeletal-imaging; echo '"
            + "a[" * n
            + "'; python \"$D/scripts/fit.py\""
        )
        _clear_ev_caches()
        gc.collect()
        t0 = time.process_time()
        assert ev._expand_script_variables(cmd_bad, sample_repo) == cmd_bad
        return time.process_time() - t0

    bad_pairs = [(_measure_bad(2500), _measure_bad(20000)) for _ in range(3)]
    t_small_bad = min(s for s, _ in bad_pairs)
    t_large_bad = min(lg for _, lg in bad_pairs)
    assert t_large_bad < 60.0, (t_small_bad, t_large_bad)
    assert t_large_bad < max(t_small_bad * 20.0, 0.25), (t_small_bad, t_large_bad)

    # Fully consumed benign regex brackets must scale linearly across 8x size.
    def _measure_benign(n: int) -> float:
        cmd = (
            "D=analysis/skeletal-imaging; echo '"
            + "C[0-9]+ " * n
            + "'; python \"$D/scripts/fit.py\""
        )
        _clear_ev_caches()
        gc.collect()
        t_start = time.process_time()
        out = ev._expand_script_variables(cmd, sample_repo)
        assert "python analysis/skeletal-imaging/scripts/fit.py" in out
        return time.process_time() - t_start

    pairs = [(_measure_benign(500), _measure_benign(4000)) for _ in range(3)]
    t_small = min(s for s, _ in pairs)
    t_large = min(lg for _, lg in pairs)
    assert t_large < 5.0, (t_small, t_large)
    assert t_large < max(t_small * 20.0, 0.05), (t_small, t_large)


def test_starts_background_job_scales_linearly_across_many_python_heredocs() -> None:
    """R11 P2: repeated Python heredocs (ordinary and relaxed-context) stay O(N)."""
    import gc

    block = "python3 - <<'PY'\nx = 1 & 2\nPY\n"
    for prefix in ("", "cd . || { exit 1; }\n"):
        small_cmd = prefix + block * 128
        large_cmd = prefix + block * 1024

        def _cpu(cmd: str) -> float:
            gc.collect()
            t0 = time.process_time()
            assert io.starts_background_job(cmd) is False
            return time.process_time() - t0

        pairs = [(_cpu(small_cmd), _cpu(large_cmd)) for _ in range(3)]
        t_small = min(s for s, _ in pairs)
        t_large = min(lg for _, lg in pairs)
        assert t_large < 5.0, (t_small, t_large)
        assert t_large < max(t_small * 20.0, 0.05), (t_small, t_large)
