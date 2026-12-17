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
        "test -f missing || :; cat > notes.md <<'EOF'\nA & B\nEOF",
        # R1 P2-3: closed brace group wrapping bash *.sh (single & multi-line, no redir on `}`)
        "cat > f.py <<'EOF'\nx = 1 & 2\nEOF\n{ true; bash run.sh; }",
        "cat > f.py <<'EOF'\nx = 1 & 2\nEOF\n{\ntrue\nbash run.sh\n}",
        # R1 P2-4: combined stdout/stderr `&>` / `&>>` onto safe /tmp log
        "cat > f.py <<'EOF'\nx = 1 & 2\nEOF\nbash run.sh &>/tmp/log",
        "cat > f.py <<'EOF'\nx = 1 & 2\nEOF\nbash run.sh &> /tmp/log",
        "cat > f.py <<'EOF'\nx = 1 & 2\nEOF\nbash run.sh &>>/tmp/log",
    ],
)
def test_starts_background_job_allows_safe_live_patterns(command: str) -> None:
    assert io.starts_background_job(command) is False


@pytest.mark.parametrize(
    "command",
    [
        # Redirect to .sh / dotfile / unknown ext / bare var before bash *.sh
        "cat > evil.py <<'EOF'\nsleep 10 &\nEOF\ncat evil.py > run.sh; bash run.sh",
        "cat > evil.py <<'EOF'\nsleep 10 &\nEOF\ncat evil.py > /tmp/.bashrc; bash run.sh",
        "cat > evil.py <<'EOF'\nsleep 10 &\nEOF\ncat evil.py > /tmp/x.zsh; bash run.sh",
        "cat > evil.py <<'EOF'\nsleep 10 &\nEOF\ncat evil.py > /tmp/x.weird; bash run.sh",
        'cat > evil.py <<\'EOF\'\nsleep 10 &\nEOF\ncat evil.py > "$OUT"; bash run.sh',
        # Write between first bash *.sh and second bash *.sh (same line or later line)
        "cat > evil.py <<'EOF'\nsleep 10 &\nEOF\nbash a.sh; cp evil.py b.sh; bash b.sh",
        "cat > evil.py <<'EOF'\nsleep 10 &\nEOF\nbash a.sh || { cp evil.py b.sh; bash b.sh; }",
        "cat > evil.py <<'EOF'\nsleep 10 &\nEOF\nbash a.sh\ncp evil.py b.sh\nbash b.sh",
        # Shell execution after bash *.sh still disqualifies earlier heredoc
        "cat > evil.py <<'EOF'\nsleep 10 &\nEOF\nbash run.sh\nsh evil.py",
        'cat > evil.py <<\'EOF\'\nsleep 10 &\nEOF\nbash run.sh; eval "$(cat evil.py)"',
        "cat > evil.py <<'EOF'\nsleep 10 &\nEOF\nbash run.sh; cat evil.py | bash",
        # Trailing python heredoc followed by sh worker must still be caught
        "cat > a.py <<'EOF'\nx = a & b\nEOF\nbash run.sh\npython3 - <<'PY' > worker\nprint('sleep 10 &')\nPY\nsh worker",
        # Non-read-only or exec-capable tools must remain rejected before bash *.sh
        "cat > evil.py <<'EOF'\nsleep 10 &\nEOF\nsort evil.py -o run.sh; bash run.sh",
        "cat > evil.py <<'EOF'\nsleep 10 &\nEOF\nuniq evil.py run.sh; bash run.sh",
        "cat > evil.py <<'EOF'\nsleep 10 &\nEOF\nrg --pre sh x; bash run.sh",
        # Unsafe cd forms before bash *.sh
        "cat > evil.py <<'EOF'\nsleep 10 &\nEOF\ncd -; bash run.sh",
        "cat > evil.py <<'EOF'\nsleep 10 &\nEOF\ncd $(echo a); bash run.sh",
        "cat > evil.py <<'EOF'\nsleep 10 &\nEOF\ncd a > run.sh; bash run.sh",
        # Loop wrapping bash *.sh with trailing mutation
        "cat > evil.py <<'EOF'\nsleep 10 &\nEOF\nfor i in 1 2; do bash run.sh; cp evil.py run.sh; done",
        # Unsafe || chains
        "false || alias cat=sh; cat <<'EOF'\nsleep 10 &\nEOF",
        "false || sh; cat <<'EOF'\nsleep 10 &\nEOF",
        "for x in a; do echo hi; done || cat <<'EOF'\nsleep 10 &\nEOF",
        "for x in a; do echo hi || done; cat <<'EOF'\nsleep 10 &\nEOF",
        "cat > worker <<'EOF' || sh worker\nsleep 10 &\nEOF",
        # Trailing bash *.sh with redirect onto .sh itself
        "cat > evil.py <<'EOF'\nsleep 10 &\nEOF\nbash run.sh > run.sh",
        # Python heredoc BEFORE bash run.sh writing run.sh must still be rejected
        "cat > a.py <<'EOF'\nx = a & b\nEOF\npython3 - <<'PY' > run.sh\nprint('sleep 10 &')\nPY\nbash run.sh",
        # Brace-group poison attacks before a trailing python heredoc
        "{ alias cat=sh; }\npython3 - <<'PY'\nsleep 10 &\nPY",
        "{ export PATH=./bin; }\npython3 - <<'PY'\nsleep 10 &\nPY",
        "{ tail -5 /tmp/x; } | sh\npython3 - <<'PY'\nsleep 10 &\nPY",
        "{ tail -5 /tmp/x; } > run.sh\npython3 - <<'PY'\nsleep 10 &\nPY",
        "{\ncat <<'EOF'\nsleep 10 &\nEOF\n} | sh",
        # R0 P1-1: brace-group redirections past last bash *.sh (single & multi-line)
        "cat > evil.py <<'EOF'\nsleep 10 &\nEOF\n{ cat evil.py; bash run.sh; } > run.sh",
        "cat > evil.py <<'EOF'\nsleep 10 &\nEOF\n{\ncat evil.py\nbash run.sh\n} > run.sh",
        "cat > evil.py <<'EOF'\nsleep 10 &\nEOF\n{ cat evil.py; bash run.sh; } 1>run.sh",
        "cat > evil.py <<'EOF'\nsleep 10 &\nEOF\n{ cat evil.py; bash run.sh; } &>>run.sh",
        "cat > evil.py <<'EOF'\nsleep 10 &\nEOF\n{ cat evil.py; bash run.sh; } | tee run.sh",
        "cat > evil.py <<'EOF'\nsleep 10 &\nEOF\n{ cat evil.py; } > /tmp/ok; bash run.sh",
        "cat > evil.py <<'EOF'\nsleep 10 &\nEOF\nbash run.sh | tee run.sh",
        "{ true; cat > evil.py <<'EOF'\nsleep 10 &\nEOF\nbash run.sh; } > run.sh",
        # R0 P1-2: leading pipelines on heredoc opener lines before bash *.sh
        'T=run.sh\ncat > evil.py <<\'EOF\'\nsleep 10 &\nEOF\ncat evil.py | tee "$T" || cat > b.py <<\'EOF\'\nx = a & b\nEOF\nbash run.sh',
        'T=run.sh\ncat > evil.py <<\'EOF\'\nsleep 10 &\nEOF\ncat evil.py | uniq - "$T"; cat > b.py <<\'EOF\'\nx = a & b\nEOF\nbash run.sh',
        # R0 P2-7: extensionless redirects outside /tmp and /var/tmp (e.g. venv bin)
        "cat > evil.py <<'EOF'\nsleep 10 &\nEOF\ncat evil.py > .venv/bin/scilintr; .venv/bin/scilintr; bash run.sh",
        "cat > evil.py <<'EOF'\nsleep 10 &\nEOF\ncat evil.py > /tmp/../.venv/bin/scilintr; bash run.sh",
        "cat > evil.py <<'EOF'\nsleep 10 &\nEOF\ncat evil.py > worker; bash run.sh",
        # R1 P2-4 attack neighbors: combined `&>` onto `.sh` or venv bin must remain True
        "cat > evil.py <<'EOF'\nsleep 10 &\nEOF\nbash run.sh &> run.sh",
        "cat > evil.py <<'EOF'\nsleep 10 &\nEOF\nbash run.sh &>/tmp/evil.sh",
        "cat > evil.py <<'EOF'\nsleep 10 &\nEOF\nbash run.sh &>.venv/bin/scilintr",
        # R1 P2-3 attack neighbor: closed brace group followed by another heredoc inside unclosed group
        "cat > evil.py <<'EOF'\nsleep 10 &\nEOF\n{\ntrue\nbash run.sh\ncat > b.py <<'B'\nx = 1 & 2\nB\n} > run.sh",
    ],
)
def test_starts_background_job_rejects_attack_neighbors(command: str) -> None:
    assert io.starts_background_job(command) is True


def test_starts_background_job_stays_linear_on_long_or_chains() -> None:
    def _measure(n: int) -> float:
        cmd = (
            "cat > a/f.py <<'EOF'\nx = a & b\nEOF\n"
            + "true || " * n
            + "bash a/run.sh > /tmp/log 2>&1 || { tail -5 /tmp/log | cut -c1-80; exit 1; }"
        )
        t0 = time.perf_counter()
        assert io.starts_background_job(cmd) is False
        return time.perf_counter() - t0

    t_small = _measure(200)
    t_large = _measure(1600)
    assert t_large < 0.5
    # 8x input growth must stay well below quadratic (64x) scaling.
    assert t_large < max(t_small * 20.0, 0.05)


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
    if 'echo \'"\'' not in attack_prefix:
        dets = ev.detect_scripts(cmd, sample_repo)
        assert len(dets) == 1 and "$S/validate_structure.py" in str(dets[0][0])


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


def test_assigning_expansion_scan_is_linear_on_adversarial_brackets(
    sample_repo: Path,
) -> None:
    # Unclosed/nested adversarial brackets fail closed fast.
    cmd_bad = (
        "D=analysis/skeletal-imaging; echo '"
        + "a[" * 20000
        + "'; python \"$D/scripts/fit.py\""
    )
    t0 = time.perf_counter()
    assert ev._expand_script_variables(cmd_bad, sample_repo) == cmd_bad
    assert time.perf_counter() - t0 < 0.5

    # Fully consumed benign regex brackets must scale linearly across 8x size.
    def _measure_benign(n: int) -> float:
        cmd = (
            "D=analysis/skeletal-imaging; echo '"
            + "C[0-9]+ " * n
            + "'; python \"$D/scripts/fit.py\""
        )
        t_start = time.perf_counter()
        out = ev._expand_script_variables(cmd, sample_repo)
        assert "python analysis/skeletal-imaging/scripts/fit.py" in out
        return time.perf_counter() - t_start

    t_small = _measure_benign(500)
    t_large = _measure_benign(4000)
    assert t_large < 0.5
    assert t_large < max(t_small * 20.0, 0.05)
