"""TDD tests for PR 3: canonical shared shell lexer/splitter module (`shell_ast.py`)
consolidating duplicated shell parsers from `io_observer.py`, `lineage_index.py`,
and `claim_provenance_verifier.py`, plus optional `shfmt -tojson` AST adapter
and differential parity tests against real `/bin/bash -n` and `/bin/zsh -n`.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.platform

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import claim_provenance_verifier as cpv  # noqa: E402
import lineage_index as li  # noqa: E402
import shell_ast as sa  # noqa: E402


# ---------------------------------------------------------------------------
# 1. Single canonical implementation (zero duplicated parsers across modules)
# ---------------------------------------------------------------------------


def test_consumers_delegate_to_canonical_shell_ast_functions() -> None:
    assert li._scan_shell_tokens is sa.scan_shell_tokens
    assert cpv._split_isolated_stages is sa.split_isolated_stages
    assert cpv._tokenize_simple_stage is sa.tokenize_simple_stage
    assert cpv._split_shell_stages_quote_aware is sa.split_shell_stages_quote_aware
    assert cpv._has_redaction_placeholder is sa.has_redaction_placeholder
    assert cpv._match_redact_placeholder is sa.match_redact_placeholder


# ---------------------------------------------------------------------------
# 2. Output redirection token classifier (`parse_output_redir_token`)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "tok,expected",
    [
        ("python3", ("none", None)),
        ("2>&1", ("dup", None)),
        ("1>&2", ("dup", None)),
        (">&1", ("dup", None)),
        (">&2", ("dup", None)),
        (">", ("op", None)),
        (">>", ("op", None)),
        ("2>", ("op", None)),
        ("2>>", ("op", None)),
        ("&>", ("op", None)),
        ("&>>", ("op", None)),
        (">/tmp/out.log", ("attached", "/tmp/out.log")),
        ("2>>/tmp/err.log", ("attached", "/tmp/err.log")),
        ("&>/tmp/all.log", ("attached", "/tmp/all.log")),
        ("&>>/tmp/all.log", ("attached", "/tmp/all.log")),
        # Malformed / unsafe redirect operators fail closed as "unknown".
        ("9>&", ("unknown", None)),
        (">&", ("unknown", None)),
        (">!", ("unknown", None)),
        ("&>!", ("unknown", None)),
        ("&>>!", ("unknown", None)),
        (">>&", ("unknown", None)),
        ("&>(sh)", ("unknown", None)),
        (">/dev/null>", ("unknown", None)),
    ],
)
def test_parse_output_redir_token_classification(tok: str, expected: tuple[str, str | None]) -> None:
    assert sa.parse_output_redir_token(tok) == expected


def test_redir_operand_is_plain_rejects_metacharacters() -> None:
    assert sa.redir_operand_is_plain("/tmp/out.log") is True
    assert sa.redir_operand_is_plain("/dev/null") is True
    assert sa.redir_operand_is_plain("") is False
    for bad in ("/dev/null>", "a&b", "a|b", "(sh)", "a<b"):
        assert sa.redir_operand_is_plain(bad) is False


# ---------------------------------------------------------------------------
# 3. Quote-aware stage splitting & simple-stage tokenization
# ---------------------------------------------------------------------------


def test_split_isolated_stages_accepts_clean_and_chains_and_rejects_hazards() -> None:
    assert sa.split_isolated_stages("cd analysis && python3 run.py --n 10") == [
        "cd analysis ",
        " python3 run.py --n 10",
    ]
    assert sa.split_isolated_stages("python3 'a && b.py' # trailing comment") == [
        "python3 'a && b.py' "
    ]
    # Redaction placeholders rejected unless explicitly allowed.
    assert sa.split_isolated_stages("<v>/python3 run.py", allow_placeholders=False) is None
    assert sa.split_isolated_stages("<v>/python3 run.py", allow_placeholders=True) == [
        "<v>/python3 run.py"
    ]
    # Compound / redirect / substitution / glob / multiline constructs fail closed.
    for bad in (
        "python3 run.py > out.txt",
        "python3 run.py | tee log",
        "python3 run.py ; echo done",
        "python3 run.py &",
        "python3 $(which run.py)",
        "python3 `echo run.py`",
        "python3 run.py\necho second",
        "python3 '*.py' && echo *",
        "python3 ~/run.py",
        "python3 'unterminated",
        "python3 \"unterminated",
        "python3 $'unterminated",
        "python3 run.py &&& echo x",
        "python3 run.py\x00",
    ):
        assert sa.split_isolated_stages(bad) is None, f"should reject: {bad!r}"


def test_tokenize_simple_stage_handles_quotes_escapes_and_placeholders() -> None:
    parsed = sa.tokenize_simple_stage(r"""python3 'a b' "c\"d" $'e\'f' g\ h""")
    assert parsed == (
        [
            ("python3", False),
            ("a b", True),
            ('c"d', True),
            ("e'f", True),
            ("g h", True),
        ],
        False,
    )
    # `<comment>` placeholder dropped when allow_placeholders=True.
    parsed_ph = sa.tokenize_simple_stage("<v>/python3 run.py <comment>", allow_placeholders=True)
    assert parsed_ph == ([("<v>/python3", True), ("run.py", False)], False)
    # Unterminated quote fails closed.
    assert sa.tokenize_simple_stage("python3 'oops") is None
    assert sa.tokenize_simple_stage('python3 "oops\\') is None


def test_split_shell_stages_quote_aware_preserves_quotes_comments_and_line_continuations() -> None:
    cmd = "echo 'a; b' && \\\n# comment; ignored | pipe\nsnakemake -s Snakefile; echo \"c|d\""
    assert sa.split_shell_stages_quote_aware(cmd) == [
        "echo 'a; b'",
        "snakemake -s Snakefile",
        'echo "c|d"',
    ]
    # Line continuation inside double quotes deleted per POSIX/Bash.
    assert sa.split_shell_stages_quote_aware('echo "foo\\\nbar" && true') == [
        'echo "foobar"',
        "true",
    ]


# ---------------------------------------------------------------------------
# 4. Canonical shell tokenizer (`scan_shell_tokens`)
# ---------------------------------------------------------------------------


def test_scan_shell_tokens_classifies_literals_ops_redirs_argv_and_opaque() -> None:
    toks = sa.scan_shell_tokens('dvc repro "$@" 2>&1 && python3 "$SCRIPT" *.csv')
    assert toks is not None
    assert toks == [
        ("dvc", "literal", "dvc"),
        ("repro", "literal", "repro"),
        ("$@", "argv_pass", '"$@"'),
        ("2>&", "redir", "2>&"),
        ("1", "literal", "1"),
        ("&&", "op", "&&"),
        ("python3", "literal", "python3"),
        ("$SCRIPT", "opaque", '"$SCRIPT"'),
        ("*.csv", "opaque", "*.csv"),
    ]
    # Fail closed on unterminated quotes, backticks, or deep $(...) nesting.
    assert sa.scan_shell_tokens("echo 'unterminated") is None
    assert sa.scan_shell_tokens("echo `date`") is None
    deep = "$(" * (sa.MAX_PAREN_DEPTH + 2) + "echo x" + ")" * (sa.MAX_PAREN_DEPTH + 2)
    assert sa.scan_shell_tokens(f"echo {deep}") is None


def test_shell_ast_scanners_are_linear_on_large_inputs() -> None:
    import gc

    def _measure(n: int) -> float:
        cmd = " && ".join(["python3 run.py --flag val"] * n)
        gc.collect()
        t0 = time.process_time()
        stages = sa.split_isolated_stages(cmd)
        toks = sa.scan_shell_tokens(cmd)
        qstages = sa.split_shell_stages_quote_aware(cmd)
        elapsed = time.process_time() - t0
        assert stages is not None and len(stages) == n
        assert toks is not None and len(toks) > n
        assert len(qstages) == n
        return elapsed

    # 8x size growth (500 -> 4000): linear scales ~8x vs quadratic ~64x.
    pairs = [(_measure(500), _measure(4000)) for _ in range(3)]
    t_small = min(s for s, _ in pairs)
    t_large = min(lg for _, lg in pairs)
    assert t_large < 60.0, (t_small, t_large)
    assert t_large < max(t_small * 20.0, 0.25), (
        f"non-linear shell scan: 500={t_small:.4f}s, 4000={t_large:.4f}s CPU"
    )


# ---------------------------------------------------------------------------
# 5. Optional `shfmt -tojson` AST adapter + differential parity with bash/zsh
# ---------------------------------------------------------------------------


def test_extract_shfmt_simple_commands_parses_realistic_ast_and_fails_closed_on_dynamic() -> None:
    # Realistic `shfmt -tojson` AST for: `cd analysis && python3 '' 'run step.py' "arg 1"`
    # Tests BOTH shfmt 3.13 (`Op: 11`) and shfmt 3.15 (`Op: "&&"`), plus omitted SglQuoted Value.
    for and_op in (11, "&&"):
        clean_ast = {
            "Type": "File",
            "Stmts": [
                {
                    "Cmd": {
                        "Type": "BinaryCmd",
                        "Op": and_op,
                        "X": {
                            "Cmd": {
                                "Type": "CallExpr",
                                "Args": [
                                    {"Parts": [{"Type": "Lit", "Value": "cd"}]},
                                    {"Parts": [{"Type": "Lit", "Value": "analysis"}]},
                                ],
                            }
                        },
                        "Y": {
                            "Cmd": {
                                "Type": "CallExpr",
                                "Args": [
                                    {"Parts": [{"Type": "Lit", "Value": "python3"}]},
                                    {"Parts": [{"Type": "SglQuoted"}]},  # empty '' omits Value
                                    {"Parts": [{"Type": "SglQuoted", "Value": "run step.py"}]},
                                    {"Parts": [{"Type": "DblQuoted", "Parts": [{"Type": "Lit", "Value": "arg 1"}]}]},
                                ],
                            }
                        },
                    }
                }
            ],
        }
        assert sa.extract_shfmt_simple_commands(clean_ast) == [
            ["cd", "analysis"],
            ["python3", "", "run step.py", "arg 1"],
        ]

    # Wrong BinaryCmd Op (e.g. 10 is NOT && in shfmt 3.13; || / | are not &&) fails closed.
    for bad_op in (10, 12, "||", "|"):
        bad_op_ast = {
            "Type": "File",
            "Stmts": [
                {
                    "Cmd": {
                        "Type": "BinaryCmd",
                        "Op": bad_op,
                        "X": {"Cmd": {"Type": "CallExpr", "Args": [{"Parts": [{"Type": "Lit", "Value": "a"}]}]}},
                        "Y": {"Cmd": {"Type": "CallExpr", "Args": [{"Parts": [{"Type": "Lit", "Value": "b"}]}]}},
                    }
                }
            ],
        }
        assert sa.extract_shfmt_simple_commands(bad_op_ast) is None

    # Dynamic ParamExp inside DblQuoted -> fails closed (returns None).
    dynamic_ast = {
        "Type": "File",
        "Stmts": [
            {
                "Cmd": {
                    "Type": "CallExpr",
                    "Args": [
                        {"Parts": [{"Type": "Lit", "Value": "python3"}]},
                        {"Parts": [{"Type": "DblQuoted", "Parts": [{"Type": "ParamExp", "Param": {"Value": "SCRIPT"}}]}]},
                    ],
                }
            }
        ],
    }
    assert sa.extract_shfmt_simple_commands(dynamic_ast) is None

    # Unquoted globs / tilde / brace expansion / backslash escapes / CR in Lit -> fail closed.
    for dyn_lit in ("*.csv", "~", "{a,b}", r"a\ b", "a\rb", "file[0].csv"):
        dyn_lit_ast = {
            "Type": "File",
            "Stmts": [
                {
                    "Cmd": {
                        "Type": "CallExpr",
                        "Args": [
                            {"Parts": [{"Type": "Lit", "Value": "echo"}]},
                            {"Parts": [{"Type": "Lit", "Value": dyn_lit}]},
                        ],
                    }
                }
            ],
        }
        assert sa.extract_shfmt_simple_commands(dyn_lit_ast) is None, dyn_lit

    # Locale-translated `$"msg"` (`DblQuoted.Dollar: True`) and escaped `\"` inside DblQuoted fail closed.
    for bad_dbl in (
        {"Type": "DblQuoted", "Dollar": True, "Parts": [{"Type": "Lit", "Value": "msg"}]},
        {"Type": "DblQuoted", "Parts": [{"Type": "Lit", "Value": r"a\"b"}]},
    ):
        ast_dbl = {
            "Type": "File",
            "Stmts": [{"Cmd": {"Type": "CallExpr", "Args": [{"Parts": [bad_dbl]}]}}],
        }
        assert sa.extract_shfmt_simple_commands(ast_dbl) is None

    # Coprocess and malformed flag types (Background: 1, Negated: "true", Redirs: {}) fail closed.
    for bad_stmt_fields in (
        {"Coprocess": True},
        {"Background": 1},
        {"Negated": "true"},
        {"Redirs": {}},
        {"Redirs": [{"Op": 54}]},
    ):
        stmt = {
            **bad_stmt_fields,
            "Cmd": {"Type": "CallExpr", "Args": [{"Parts": [{"Type": "Lit", "Value": "echo"}]}]},
        }
        assert sa.extract_shfmt_simple_commands({"Type": "File", "Stmts": [stmt]}) is None, bad_stmt_fields

    # Wide CallExpr exceeding MAX_SHFMT_AST_NODES across Args/Parts fails closed!
    wide_args = [{"Parts": [{"Type": "Lit", "Value": "a"}]} for _ in range(sa.MAX_SHFMT_AST_NODES // 2 + 10)]
    wide_ast = {"Type": "File", "Stmts": [{"Cmd": {"Type": "CallExpr", "Args": wide_args}}]}
    assert sa.extract_shfmt_simple_commands(wide_ast) is None

    # Deeply nested BinaryCmd beyond bound fails closed without RecursionError.
    nested: dict = {
        "Cmd": {"Type": "CallExpr", "Args": [{"Parts": [{"Type": "Lit", "Value": "true"}]}]}
    }
    for _ in range(1500):
        nested = {"Cmd": {"Type": "BinaryCmd", "Op": "&&", "X": nested, "Y": {"Cmd": {"Type": "CallExpr", "Args": [{"Parts": [{"Type": "Lit", "Value": "true"}]}]}}}}
    assert sa.extract_shfmt_simple_commands({"Type": "File", "Stmts": [nested]}) is None


def test_parse_with_shfmt_fails_closed_when_absent_or_invalid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Absent binary returns False / None.
    monkeypatch.setattr(shutil, "which", lambda name: None)
    assert sa.shfmt_available() is False
    assert sa.parse_with_shfmt("python3 run.py") is None

    # 2. Invalid inputs (NUL, oversized, invalid Unicode surrogate, bad dialect) MUST
    #    be rejected BEFORE spawning a subprocess, even when shfmt IS discoverable!
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/local/bin/shfmt")

    def fail_if_spawned(*args, **kwargs):
        raise AssertionError("subprocess must not be invoked for invalid input")

    monkeypatch.setattr(subprocess, "Popen", fail_if_spawned)
    monkeypatch.setattr(subprocess, "run", fail_if_spawned)
    assert sa.parse_with_shfmt("echo a\x00b") is None
    assert sa.parse_with_shfmt("echo a\rb") is None
    assert sa.parse_with_shfmt("echo run.py\r\n") is None
    assert sa.parse_with_shfmt("a" * (300 * 1024)) is None
    assert sa.parse_with_shfmt("echo \udcff") is None
    assert sa.parse_with_shfmt("echo hi", dialect="fish") is None


def test_extract_shfmt_rejects_explicit_null_flags_and_unhashable_or_float_op() -> None:
    """Explicit JSON `null` on boolean/list AST fields, unhashable `Op` (`[]`/`{}`),
    and float `Op` (`11.0`) must all fail closed without raising `TypeError`."""
    call = {
        "Type": "CallExpr",
        "Args": [{"Parts": [{"Type": "Lit", "Value": "echo"}]}],
    }
    for flag in ("Background", "Negated", "Coprocess", "Redirs"):
        doc = {"Type": "File", "Stmts": [{flag: None, "Cmd": call}]}
        assert sa.extract_shfmt_simple_commands(doc) is None, flag
    doc_assigns = {"Type": "File", "Stmts": [{"Cmd": {**call, "Assigns": None}}]}
    assert sa.extract_shfmt_simple_commands(doc_assigns) is None
    for bad_op in ([], {}, 11.0, True):
        doc_op = {
            "Type": "File",
            "Stmts": [{
                "Cmd": {
                    "Type": "BinaryCmd",
                    "Op": bad_op,
                    "X": {"Cmd": call},
                    "Y": {"Cmd": call},
                }
            }],
        }
        assert sa.extract_shfmt_simple_commands(doc_op) is None, bad_op


def test_parse_with_shfmt_streams_and_aborts_on_oversized_output(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Valid JSON output exceeding MAX_SHFMT_OUTPUT_BYTES is aborted incrementally
    (killing the child before it finishes streaming) without buffering the full stream."""
    marker = tmp_path / "finished.flag"
    # Fake shfmt script that streams valid JSON (~12.8 MiB, far past
    # MAX_SHFMT_OUTPUT_BYTES + OS pipe buffer) in chunks; if it isn't killed
    # early, it writes `marker`.
    fake = tmp_path / "shfmt"
    fake.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "from pathlib import Path\n"
        "out = sys.stdout.buffer\n"
        "out.write(b'{\"Type\":\"File\",\"Stmts\":[')\n"
        "chunk = b' ' * 65536\n"
        "for _ in range(200):\n"
        "    out.write(chunk)\n"
        "    out.flush()\n"
        "out.write(b']}')\n"
        "out.flush()\n"
        f"Path({str(marker)!r}).write_text('done')\n",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    monkeypatch.setattr(shutil, "which", lambda name: str(fake))
    assert sa.parse_with_shfmt("echo hi", timeout=2.0) is None
    assert not marker.exists(), "child was not killed before finishing oversized stream"


def test_differential_parity_with_real_bash_and_zsh_syntax_check() -> None:
    """Every command accepted by `split_isolated_stages` must parse cleanly under
    real `/bin/bash -n` and `/bin/zsh -n` (and `shfmt -tojson` when installed),
    and malformed quoting rejected by bash/zsh must be rejected by `shell_ast`."""
    valid_cmds = [
        "python3 scripts/run.py --seed 42",
        "cd analysis && python3 'step 1.py' \"arg two\"",
        r"Rscript scripts/fit.R --label a\ b # trailing comment",
        "dvc repro dvc.yaml && python3 scripts/check.py",
    ]
    invalid_cmds = [
        "python3 'unterminated",
        'python3 "unterminated',
        "python3 run.py &&& echo oops",
    ]
    shells = [s for s in ("/bin/bash", "/bin/zsh") if Path(s).is_file()]
    assert shells, "expected /bin/bash or /bin/zsh on POSIX"
    for cmd in valid_cmds:
        stages = sa.split_isolated_stages(cmd)
        assert stages is not None, cmd
        for sh in shells:
            res = subprocess.run([sh, "-n", "-c", cmd], capture_output=True, text=True, timeout=5)
            assert res.returncode == 0, (sh, cmd, res.stderr)
        if sa.shfmt_available():
            ast_doc = sa.parse_with_shfmt(cmd)
            assert ast_doc is not None
            extracted = sa.extract_shfmt_simple_commands(ast_doc)
            if "\\" in cmd:
                assert extracted is None
            else:
                assert extracted is not None
                expected_args = [
                    [tok for tok, _ in sa.tokenize_simple_stage(st)[0]]
                    for st in stages
                ]
                assert extracted == expected_args
    for cmd in invalid_cmds:
        assert sa.split_isolated_stages(cmd) is None, cmd
        for sh in shells:
            res = subprocess.run([sh, "-n", "-c", cmd], capture_output=True, text=True, timeout=5)
            assert res.returncode != 0, (sh, cmd)
