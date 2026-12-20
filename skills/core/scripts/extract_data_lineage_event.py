#!/usr/bin/env python3
"""extract_data_lineage_event — produce NDJSON event(s) from a Bash command.

Invoked by mycelium-data-tracker.sh after each Bash tool call. Detects
analysis invocations (python/R/Rscript/jupyter/uv-run/poetry-run/conda-run,
including inline -c and -e) and pipeline runners (`bash`/`sh` scripts,
`./run.sh`, snakemake, sbatch, `nextflow run`, `dvc repro`), extracts script source, regex-scans for data
I/O and seeds, SHAs the script and the touched files AT EXECUTION TIME.

If the command isn't an analysis or its script is unreadable, exits 0 silently.
Otherwise emits one NDJSON line per detected script (so `python a.py && python
b.py` produces up to two events). Executions whose file paths are dynamic or
hidden behind imports are retained with `io_detection: "unresolved"` and an
explicit warning rather than being silently discarded.

With --append-to, lines are appended to the file under fcntl.flock(LOCK_EX)
to make parallel-tool appends safe (shell `>>` is only atomic up to PIPE_BUF;
embedded script source can exceed that). Without --append-to, lines go to
stdout (legacy mode, used by tests).

Usage (from the tracker hook):
    extract_data_lineage_event.py --cwd <session_cwd> --ts <iso8601> \\
        --bash-cmd <full bash command> \\
        [--bash-exit <status>] \\
        [--agent-id <id>] [--agent-type <type>] \\
        [--append-to <events.tmp path>]
"""

from __future__ import annotations

import argparse
import ast
import bisect
import contextlib
import fcntl
import functools
import hashlib
import json
import os
import re
import shlex
import stat
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Generator, Iterator, NamedTuple

SIZE_LIMIT_BYTES = 100 * 1024 * 1024
EMBED_LIMIT_BYTES = 100 * 1024

# --- Script-path / inline-source extraction ---
_SHELL_DOUBLE_QUOTED_COMPONENT = r'"(?:\\.|[^"\\])*"'
_SHELL_SINGLE_QUOTED_COMPONENT = r"'[^']*'"
# An escape pairs a backslash with whitespace, shell punctuation, or another
# backslash; before any other character, a newline, or the end, the
# backslash may stand alone. `(?=.)` keeps `\` + newline an escape only in
# DOTALL patterns, as `\\.` was. Unlike the old `\\.|[^...]`, an escaped
# backslash (`\\`) can no longer also escape the next character (`\\ a.py`
# as one word), which the shell never does; only `\` + newline (DOTALL) has
# two parses, the second of which ends the word. Letting both alternatives
# match every `\x` made runs
# of backslashes backtrack exponentially (`R ` + 40 backslashes hung the
# hook), while consuming `\.` as one atom would hide the dot in `a\.py` from
# the extension match.
_SHELL_BARE_COMPONENT = (
    r"(?:\\(?=.)[\s|&;()<>\"'\\]"
    r"|\\(?=[^\s|&;()<>\"'\\]|\n|$)|[^\s|&;()<>\"'\\])"
)
_SHELL_WORD_COMPONENT = (
    rf"(?:{_SHELL_DOUBLE_QUOTED_COMPONENT}|{_SHELL_SINGLE_QUOTED_COMPONENT}"
    rf"|{_SHELL_BARE_COMPONENT})"
)
# A POSIX shell word may concatenate adjacent quoted and unquoted components:
# ``"analysis script".py`` and ``'analysis'\ script.py`` are each one argv
# value. Model the whole word, not just one of its lexical components.
_SHELL_WORD = rf"(?:{_SHELL_WORD_COMPONENT})+"


def _shell_word_ending_pattern(ending: str) -> str:
    """Return a shell-word regex whose final component ends in ``ending``."""
    double_quoted = rf'"(?:\\.|[^"\\])*{ending}"'
    single_quoted = rf"'[^']*{ending}'"
    # Bare atoms are already represented by the prefix repetition. Keeping
    # another variable-length bare repetition here creates catastrophic
    # backtracking for ordinary escaped paths.
    bare = ending
    candidate = (
        rf"(?:{_SHELL_WORD_COMPONENT})*"
        rf"(?:{double_quoted}|{single_quoted}|{bare})"
    )
    # A suffix inside a quoted component is not necessarily the end of argv:
    # ``"analysis.py".bak`` is one shell word. Require a control/whitespace
    # boundary so the regex cannot hash or scan an argv fragment.
    return rf"{candidate}(?=$|[\s|&;()<>])"


def _shell_executable_pattern(name: str) -> str:
    """Return a shell-word candidate ending in an executable basename."""
    return _shell_word_ending_pattern(name)


def _shell_path_pattern(extension: str) -> str:
    """Return a regex fragment for one shell word ending in ``extension``."""
    return _shell_word_ending_pattern(extension)


_PYTHON_EXE_NAME = r"python(?:\d+(?:\.\d+)*(?:[td]{1,2})?)?"
_PYTHON_EXE = _shell_executable_pattern(_PYTHON_EXE_NAME)
_PYTHON_COMMAND = rf"(?<![A-Za-z0-9_.-])(?P<python_exe>{_PYTHON_EXE})"
_PYTHON_FLAG = (
    # -h/-V and --help/--version terminate startup without executing a later
    # payload. Excluding them also rejects short-option clusters containing a
    # terminal option (for example -uV and -Vu).
    r"(?:-[bBdEiIOPqRsStuUvx]+"
    rf"|-W\s+{_SHELL_WORD}"
    rf"|-W{_SHELL_WORD}"
    rf"|-X\s+{_SHELL_WORD}"
    rf"|-X{_SHELL_WORD}"
    r"|--"
    rf"|--check-hash-based-pycs(?:=|\s+){_SHELL_WORD}"
    r"|--(?:debug|inspect|interactive|isolated|optimize|dont-write-bytecode"
    r"|no-user-site|no-site|unbuffered|verbose))"
)
_PYTHON_FLAGS = rf"(?:{_PYTHON_FLAG}\s+)*"
_PYTHON_SCRIPT_PATH = _shell_path_pattern(r"\.py")
_R_EXE = _shell_executable_pattern("R")
_R_SCRIPT_EXE = _shell_executable_pattern("Rscript")
_R_SCRIPT_PATH = _shell_path_pattern(r"\.(?:R|r)")
_JUPYTER_EXE = _shell_executable_pattern("jupyter")
_JUPYTER_SCRIPT_PATH = _shell_path_pattern(r"\.ipynb")
# These interpreters accept many long startup options, but help/version forms
# stop before any later source path or expression. Keep the generic option
# support while excluding terminal forms and their value/help-all variants.
# `--args` ends Rscript's own options, so a later `-e`/file is an argument;
# `--print-home` makes Rscript print R_HOME and exit.
_NONTERMINAL_LONG_OPTION = (
    r"--(?!(?:args|help(?:-all)?|print-home|version)(?:=|\s|$))\S+"
)
_NONTERMINAL_LONG_OPTIONS = rf"(?:{_NONTERMINAL_LONG_OPTION}\s+)*"
_JUPYTER_VALUE_LONG_OPTION_NAMES = (
    r"(?:config|format|log-level|nbformat|output|output-dir|post|"
    r"reveal-prefix|template|template-file|theme|to|writer)"
)
_JUPYTER_VALUE_OPTION_NAME = rf"(?:-o|--{_JUPYTER_VALUE_LONG_OPTION_NAMES})"
_JUPYTER_VALUE_OPTION = (
    rf"{_JUPYTER_VALUE_OPTION_NAME}(?:={_SHELL_WORD}|\s+{_SHELL_WORD})"
)
_JUPYTER_FLAG_OPTION = (
    r"(?:-y|--(?:allow-chromium-download|allow-errors|clear-output|"
    r"coalesce-streams|debug|disable-chromium-sandbox|embed-images|execute|"
    r"inplace|no-input|no-prompt|sanitize-html|show-input|stdin|stdout|yes))"
)
# Traitlets accepts arbitrary configurable options in --Class.name=value form.
# Unknown separated-value options are rejected conservatively because their
# arity is unknowable here and an .ipynb-looking value is not the input file.
# The known value options are excluded here because `_JUPYTER_VALUE_OPTION`
# already consumes `--output=x` identically: two alternatives for one word
# made each option double the backtracking (14 options took seconds).
_JUPYTER_ASSIGNED_OPTION = (
    rf"--(?!(?:help(?:-all)?|version|{_JUPYTER_VALUE_LONG_OPTION_NAMES})=)"
    rf"[^=\s]+={_SHELL_WORD}"
)
_JUPYTER_OPTIONS = (
    rf"(?:(?:{_JUPYTER_VALUE_OPTION}|{_JUPYTER_FLAG_OPTION}|"
    rf"{_JUPYTER_ASSIGNED_OPTION})\s+)*"
)
# R's own startup grammar differs from Rscript's. The `R` front-end script
# takes separated values for -g/--gui and --arch (and -e/-f/-d), and the R
# binary for --encoding and the memory/connection limits; both accept either
# `--opt=VALUE` or `--opt VALUE`. R warns about and ignores any other unknown
# option, short clusters such as `-qs` included, and still runs. Options that
# may never precede a payload: `--args` ends option parsing (a later -e/-f is
# an argument, not code), `-d`/`--debugger` hands the run to a debugger,
# `--print-home` only prints R_HOME, and `-h`/`--help`/`--version` exit.
_R_VALUE_LONG_OPTION_NAME = (
    r"--(?:arch|encoding|gui|max-connections|max-nsize|max-ppsize|max-vsize|"
    r"min-nsize|min-vsize)"
)
_R_OPTION = (
    r"(?:-(?![defgh](?:\s|$))[A-Za-z][A-Za-z0-9]*(?=\s|$)"
    r"|--(?!(?:args|arch|debugger|encoding|file|gui|help|max-connections|"
    r"max-nsize|max-ppsize|max-vsize|min-nsize|min-vsize|print-home|version)"
    r"(?:=|\s|$))\S+"
    rf"|{_R_VALUE_LONG_OPTION_NAME}(?:=|\s+){_SHELL_WORD}"
    rf"|-g\s+{_SHELL_WORD})"
)
_R_OPTIONS = rf"(?:{_R_OPTION}\s+)*"
_INLINE_SOURCE_WORD = rf"(?P<source_word>{_SHELL_WORD})(?=$|[\s|&;()<>])"

RX_PYTHON_C = re.compile(
    rf"{_PYTHON_COMMAND}\s+{_PYTHON_FLAGS}-c\s+{_INLINE_SOURCE_WORD}",
    re.DOTALL,
)
RX_PYTHON_M = re.compile(
    rf"{_PYTHON_COMMAND}\s+{_PYTHON_FLAGS}-m\s+(?P<module>[A-Za-z_][A-Za-z0-9_.]*)"
)
RX_PYTHON_SCRIPT_PATH = re.compile(
    rf"{_PYTHON_COMMAND}\s+{_PYTHON_FLAGS}(?P<path>{_PYTHON_SCRIPT_PATH})"
)
RX_R_E = re.compile(
    rf"(?<![A-Za-z0-9_.-])(?P<r_exe>{_R_EXE})\s+"
    rf"{_R_OPTIONS}-e\s+{_INLINE_SOURCE_WORD}",
    re.DOTALL,
)
RX_RSCRIPT_E = re.compile(
    rf"(?<![A-Za-z0-9_.-])(?P<rscript_exe>{_R_SCRIPT_EXE})\s+"
    rf"{_NONTERMINAL_LONG_OPTIONS}-e\s+{_INLINE_SOURCE_WORD}",
    re.DOTALL,
)
RX_R_SCRIPT_PATH = re.compile(
    rf"(?<![A-Za-z0-9_.-])(?P<rscript_exe>{_R_SCRIPT_EXE})\s+"
    rf"{_NONTERMINAL_LONG_OPTIONS}(?P<path>{_R_SCRIPT_PATH})"
)
# `R -f FILE` / `R --file=FILE`; R rejects the separated `--file FILE` form.
RX_R_FILE_PATH = re.compile(
    rf"(?<![A-Za-z0-9_.-])(?P<r_exe>{_R_EXE})\s+"
    rf"{_R_OPTIONS}(?:-f\s+|--file=)(?P<path>{_R_SCRIPT_PATH})"
)
# `R [options] CMD BATCH [options] [--] infile [outfile]`: the R front end
# hands everything after CMD to Rcmd, so R options may precede CMD. This
# pattern only locates a BATCH call with an R-script-shaped word after it;
# `_r_batch_script` then reads the argv the way R's BATCH script does to
# decide whether it runs and which file R actually reads.
# One whitespace-split step (`[^\s;&|]+[ \t]+`) that shell lexing reads as
# whole word components ending in an escaped blank, as in `a\ `: the word
# after it continues the same shell word. A path attempt there would rescan
# the rest of that word, which the attempt one step earlier already failed
# on, so `R CMD BATCH a\ a\ ...` went quadratic. The attempt is skipped
# rather than the step, which keeps every match identical.
_BATCH_CONTINUED_STEP = (
    r"""(?:[^\s|&;()<>"'\\]|\\[()<>"'\\]|\\(?=[^\s|&;()<>"'\\])"""
    r"""|"(?:\\[^\s;&|]|[^"\\\s;&|])*"|'[^'\s;&|]*')*"""
    r"\\[ \t](?![ \t])"
)
RX_R_CMD_BATCH_PATH = re.compile(
    rf"(?<![A-Za-z0-9_.-])(?P<r_exe>{_R_EXE})\s+{_R_OPTIONS}CMD\s+BATCH\s+"
    # Never cross a command boundary (`;`, `&&`, `|`, newline) to find a path.
    rf"(?:(?:{_BATCH_CONTINUED_STEP})*(?!{_BATCH_CONTINUED_STEP})[^\s;&|]+[ \t]+)*?"
    rf"(?P<path>{_R_SCRIPT_PATH})"
)
RX_JUPYTER_SCRIPT_PATH = re.compile(
    rf"(?<![A-Za-z0-9_.-])(?P<jupyter_exe>{_JUPYTER_EXE})\s+"
    rf"(?:nbconvert|execute)\s+{_JUPYTER_OPTIONS}"
    rf"(?P<path>{_JUPYTER_SCRIPT_PATH})"
)
# Workflow engines and shell wrappers run analysis the interpreter patterns
# never see: `bash run.sh`, `./run.sh`, `snakemake`, `sbatch`, `nextflow run`,
# `dvc repro`.
# These regexes only locate candidate command words; each candidate must pass
# the shared command-position and control-flow proofs, and its parsed argv
# must not select a non-executing mode (dry run, syntax check, help, lint).
_SHELL_RUNNER_NAMES = frozenset({"bash", "sh", "zsh", "dash", "ksh"})
_PIPELINE_RUNNER_NAMES = frozenset({"snakemake", "sbatch", "nextflow", "dvc"})
RX_RUNNER_COMMAND = re.compile(
    rf"(?<![A-Za-z0-9_.-])(?P<runner_exe>"
    rf"{_shell_executable_pattern(r'(?:bash|sh|zsh|dash|ksh|snakemake|sbatch|nextflow|dvc)')})"
)
_SHELL_SCRIPT_PATH = _shell_path_pattern(r"\.(?:sh|bash)")
RX_SHELL_SCRIPT_COMMAND = re.compile(
    rf"(?<![A-Za-z0-9_.-])(?P<runner_exe>{_SHELL_SCRIPT_PATH})"
)
RUNNER_PATTERNS = (RX_RUNNER_COMMAND, RX_SHELL_SCRIPT_COMMAND)

IGNORED_PYTHON_MODULES = {
    "black",
    "compileall",
    "cProfile",
    "doctest",
    "ensurepip",
    "flake8",
    "http.server",
    "isort",
    "json.tool",
    "mypy",
    "pdb",
    "pip",
    "pydoc",
    "pyright",
    "pytest",
    "ruff",
    "site",
    "tarfile",
    "timeit",
    "unittest",
    "venv",
    "zipfile",
}
# Mycelium control-plane helpers must never be classified as analysis: they
# would contaminate scientific lineage and re-open the post-action cycle that
# the lifecycle itself asked the agent to complete (issue #69). The registry
# is the union of a static inventory (kept complete by a regression test that
# walks the shipped tree) and an import-time scan of this module's own
# directory, so a future helper is excluded even if the inventory lags.
_MANAGED_SCRIPTS_DIR_SUFFIX = "skills/core/scripts/"
_STATIC_MANAGED_SCRIPT_RELPATHS = frozenset(
    {
        "crystallize_findings.py",
        "data_contract_check.py",
        "detect_recurrence.py",
        "export_declared_steps.py",
        "extract_data_lineage.py",
        "extract_data_lineage_event.py",
        "finalize_handoff.py",
        "finalize_session_log.py",
        "generate_index.py",
        "init_knowledge.py",
        "init_repo.py",
        "install_convention.py",
        "migrate_existing_repos.py",
        "mycelium_helper.py",
        "mycelium_locks.py",
        "recall_lessons.py",
        "register_value.py",
        "render_report_values_tex.py",
        "session_file_changes.py",
        "upsert_registry_row.py",
        "upsert_table_row.py",
        "validate_review_report.py",
        "validate_structure.py",
        "knowledge_map/__main__.py",
        "knowledge_map/build_graph.py",
        "knowledge_map/build_vault.py",
        "knowledge_map/cli.py",
        "knowledge_map/concept_labeler.py",
        "knowledge_map/concept_registry.py",
        "knowledge_map/extract_entries.py",
        "knowledge_map/extract_logs.py",
        "knowledge_map/graph_model.py",
        "knowledge_map/link_entries.py",
        "knowledge_map/link_logs.py",
        "knowledge_map/propose_concepts.py",
        "knowledge_map/propose_model.py",
        "knowledge_map/render_views.py",
    }
)


def _shipped_managed_script_relpaths() -> frozenset[str]:
    """Every .py file shipped beside this module, as scripts-dir relpaths."""
    scripts_dir = Path(__file__).resolve().parent
    found: set[str] = set()
    try:
        for path in scripts_dir.rglob("*.py"):
            if "__pycache__" in path.parts:
                continue
            found.add(path.relative_to(scripts_dir).as_posix())
    except OSError:
        pass
    return frozenset(found)


IGNORED_SCRIPT_SUFFIXES = frozenset(
    _MANAGED_SCRIPTS_DIR_SUFFIX + relpath
    for relpath in _STATIC_MANAGED_SCRIPT_RELPATHS | _shipped_managed_script_relpaths()
)


# Path shape alone is not trusted identity: a user project may legitimately
# contain `skills/core/scripts/<colliding-name>.py`. A registry suffix match
# only suppresses bookkeeping when the derived candidate root proves it is a
# real Mycelium plugin tree — the root this extractor itself ships in, or a
# root carrying a Mycelium plugin manifest (versioned installs and source
# checkouts both ship these manifests).
_EXECUTING_PLUGIN_ROOT = Path(__file__).resolve().parent.parent.parent.parent
_PLUGIN_MANIFEST_RELPATHS = (
    ".claude-plugin/plugin.json",
    ".codex-plugin/plugin.json",
)
_PLUGIN_MANIFEST_SIZE_LIMIT_BYTES = 64 * 1024
# Project guidance instructs agents to reach bundled helpers through the
# Mycelium-written pointer file, e.g. "$(sed -n '1p' .mycelium/plugin-root)" or
# "$(cat .mycelium/plugin-root)". The substitution cannot be resolved
# statically, but a command that actually READS this project's pointer is by
# construction invoking the managed install. Only the documented reader forms
# with the exact pointer argument are trusted: a substitution that merely
# mentions the pointer path ("$(basename .mycelium/plugin-root)" expands to
# the plain directory name "plugin-root") proves nothing. The accessor must
# also anchor the ENTIRE shell word: with any preceding component
# ("foo/$(cat .mycelium/plugin-root)/…") the expansion resolves under the
# cwd as a user-controlled relative path, not under the managed install.
# Finally, the pointer itself is repository-controlled state, so the accessor
# is trusted only after dereferencing `<effective cwd>/.mycelium/plugin-root`
# and verifying that its target is a real Mycelium plugin root.
_PLUGIN_ROOT_ACCESSOR_WORD_RE = re.compile(
    r"^(?P<accessor>\$\((?P<reader>cat|sed[ \t]+-n[ \t]+['\"]?1p['\"]?|head[ \t]+-n[ \t]*1)"
    r"[ \t]+\.mycelium/plugin-root\))/(?P<rel>.+)$"
)
_PLUGIN_ROOT_POINTER_SIZE_LIMIT_BYTES = 4096


def _pointer_expansion_value(effective_cwd: Path, reader: str) -> str | None:
    """Return the exact value a pointer-read substitution would produce.

    The pointer must be a non-symlink regular file inside a non-symlink
    `.mycelium` directory. Expansion is emulated exactly — no normalization,
    because the shell performs none: `cat` yields the whole content minus
    trailing newlines (embedded newlines mean the executed word is not a
    plain root, so fail closed), while `sed -n '1p'` yields exactly the
    first line, trailing spaces included. Only a nonblank absolute-path
    value is returned; anything else yields None.
    """
    state_dir = effective_cwd / ".mycelium"
    pointer = state_dir / "plugin-root"
    try:
        if state_dir.is_symlink() or not state_dir.is_dir():
            return None
        if pointer.is_symlink() or not pointer.is_file():
            return None
        if pointer.lstat().st_size > _PLUGIN_ROOT_POINTER_SIZE_LIMIT_BYTES:
            return None
        # read_bytes, not read_text: universal-newline decoding would hide a
        # CR that the shell preserves in the expanded value.
        content = pointer.read_bytes().decode("utf-8")
    except (OSError, ValueError):
        return None
    # Bash removes NUL bytes from command-substitution output (with a
    # warning), so the executed value never contains them; keeping one here
    # would instead crash path resolution and silently kill the hook.
    content = content.replace("\x00", "")
    if reader == "cat":
        value = content
        while value.endswith("\n"):
            value = value[:-1]
        if "\n" in value:
            return None
    else:
        value = content.split("\n", 1)[0]
    if not value or not value.startswith("/"):
        return None
    return value


def _accessor_expanded_script_path(
    raw_text: str, decoded_word: str, effective_cwd: Path
) -> Path | None:
    """Resolve a word-initial plugin-root accessor to its executed path.

    Returns the absolute path the shell would actually execute, or None when
    the word is not a well-formed, expansion-enabled accessor invocation.
    Only double-quoted spellings resolve: fully quoted, or quoted around the
    accessor component. Double quotes make the substitution expand without
    field splitting or pathname expansion, so the joined path below is
    byte-identical to the argv word bash builds. A bare (unquoted) accessor
    would field-split on IFS and glob — its executed argv is statically
    unknowable, so it is rejected here and, because the unquoted spaces also
    break the single-word shape upstream, never attributed at all. Single
    quotes and escapes make `$(` a literal path and likewise fall back to
    normal detection. Wrong-quoting fallbacks at worst cost a redundant
    bookkeeping reminder, never a suppression. This function only RESOLVES
    the path — whether the result is a managed utility is decided by the
    same `_is_managed_utility_path` gate as every directly written path, so
    there is exactly one trust decision.
    """
    match = _PLUGIN_ROOT_ACCESSOR_WORD_RE.match(decoded_word)
    if not match:
        return None
    accessor = match.group("accessor")
    expansion_enabled_spellings = (
        f'"{decoded_word}"',
        f'"{accessor}"{decoded_word[len(accessor):]}',
    )
    if raw_text not in expansion_enabled_spellings:
        return None
    reader = "cat" if match.group("reader") == "cat" else "sed"
    value = _pointer_expansion_value(effective_cwd, reader)
    if value is None:
        return None
    # Returned unnormalized: the caller derives both the recorded lexical
    # identity and the canonical (symlink-resolved) path judged by the gate.
    return Path(value) / match.group("rel")
_verified_plugin_roots: dict[str, bool] = {}


def _is_mycelium_plugin_root(root: Path) -> bool:
    key = root.as_posix()
    cached = _verified_plugin_roots.get(key)
    if cached is not None:
        return cached
    verdict = False
    try:
        if root.resolve() == _EXECUTING_PLUGIN_ROOT:
            verdict = True
    except OSError:
        pass
    if not verdict:
        for relpath in _PLUGIN_MANIFEST_RELPATHS:
            manifest = root / relpath
            try:
                if not manifest.is_file():
                    continue
                if manifest.stat().st_size > _PLUGIN_MANIFEST_SIZE_LIMIT_BYTES:
                    continue
                data = json.loads(manifest.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(data, dict) and data.get("name") == "mycelium":
                verdict = True
                break
    _verified_plugin_roots[key] = verdict
    return verdict


def _is_managed_utility_path(resolved: Path) -> bool:
    """True when an absolute script path is a verified bundled Mycelium helper.

    The `skills/core/scripts/<relpath>` suffix must start at a path-component
    boundary of the normalized absolute path, and the remaining prefix must be
    a verified Mycelium plugin root. Source checkouts, versioned plugin-cache
    installs, and relative invocations all verify; a same-named user script in
    a conventionally shaped project directory remains eligible analysis.
    """
    posix = resolved.as_posix()
    for suffix in IGNORED_SCRIPT_SUFFIXES:
        if not posix.endswith(suffix):
            continue
        prefix = posix[: -len(suffix)]
        if prefix and not prefix.endswith("/"):
            continue
        root = Path(prefix.rstrip("/") or "/")
        if _is_mycelium_plugin_root(root):
            return True
    return False


_HELPER_LAUNCHER_FIRST_ARG_RX = re.compile(
    r"""[ \t]+(?:(?P<bare>[A-Za-z0-9_.-]+)|"(?P<dq>[A-Za-z0-9_.-]+)"|'(?P<sq>[A-Za-z0-9_.-]+)')(?=$|[ \t;&|()\n]|<(?!\()|>(?!\())"""
)


def _is_verified_helper_launcher_call(
    unresolved: Path,
    bash_cmd: str,
    arg_start: int,
    *,
    cwd_modeled: bool,
) -> bool:
    """True when a Python invocation calls a SHA-256-verified `.mycelium/helper.py`
    launcher with a literal allowlisted Mycelium helper name (or `--list`/`--help`).

    Fails closed on unknown cwd, symlinks, any byte mismatch in `.mycelium/helper.py`,
    invalid `.mycelium/plugin-root`, redirections before the first operand, dynamic
    arguments, or unlisted helper names.
    """
    if not cwd_modeled or unresolved.name != "helper.py" or unresolved.parent.name != ".mycelium":
        return False
    arg_match = _HELPER_LAUNCHER_FIRST_ARG_RX.match(bash_cmd, arg_start)
    if not arg_match:
        return False
    token = arg_match.group("bare") or arg_match.group("dq") or arg_match.group("sq") or ""
    if not token:
        return False
    scripts_dir = str(Path(__file__).resolve().parent)
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import mycelium_helper as _mh

    if token not in _mh.LAUNCHER_META_FLAGS and _mh.normalize_helper_name(token) is None:
        return False
    ok, plugin_root = _mh.verify_helper_launcher(unresolved, helper_token=token)
    if not ok or plugin_root is None:
        return False
    return _mh.is_mycelium_plugin_root(plugin_root)


# Same-command variable assignments used to resolve Mycelium's own helpers
# (`P=$(cat .mycelium/plugin-root); S="$P/skills/core/scripts"; python3 "$S/..."`,
# double-quoted literals, or bounded multi-hop chains up to `_MAX_ROOT_VAR_HOPS`).
_MAX_ROOT_VAR_HOPS = 4
_ROOT_ASSIGNMENT_AT_RX = re.compile(
    r"""(?:export[ \t]+)?(?P<name>[A-Za-z_][A-Za-z0-9_]*)="""
    # The pointer may be read from a parent of the working directory
    # (`$(cat ../../.mycelium/plugin-root)` from inside an analysis folder).
    r"""(?:"""
    r""""\$\((?P<reader_q>cat|sed[ \t]+-n[ \t]+[']?1p[']?|head[ \t]+-n[ \t]*1)[ \t]+(?P<up_q>(?:\.\./)*)\.mycelium/plugin-root\)(?P<suffix_q>/[A-Za-z0-9_./-]*)?"(?P<suffix_after>/[A-Za-z0-9_./-]*)?"""
    r"""|\$\((?P<reader>cat|sed[ \t]+-n[ \t]+['"]?1p['"]?|head[ \t]+-n[ \t]*1)[ \t]+(?P<up>(?:\.\./)*)\.mycelium/plugin-root\)(?P<suffix>/[A-Za-z0-9_./-]*)?"""
    r"""|"\$(?:\{(?P<ref_qb>[A-Za-z_][A-Za-z0-9_]*)\}|(?P<ref_qn>[A-Za-z_][A-Za-z0-9_]*))(?P<ref_suffix_q>/[A-Za-z0-9_./-]*)?"(?P<ref_suffix_after>/[A-Za-z0-9_./-]*)?"""
    r"""|\$(?:\{(?P<ref_b>[A-Za-z_][A-Za-z0-9_]*)\}|(?P<ref_n>[A-Za-z_][A-Za-z0-9_]*))(?P<ref_suffix>/[A-Za-z0-9_./-]*)?"""
    r"""|'(?P<literal_sq>/[^\n'\x00]+)'"""
    r"""|"(?P<literal_dq>/[^\n"$`\\\x00]+)" """.rstrip() +
    r"""|(?P<literal>/[^\s;&|$'"`\\<>()\x00]+)"""
    r""")"""
)


# An interpreter held in a variable: `PY=/x/venv/bin/python; $PY run.py`.
_INTERPRETER_BASENAME_RX = re.compile(r"python(?:\d+(?:\.\d+)*(?:[td]{1,2})?)?|Rscript|R")
_LITERAL_VALUE_RX = re.compile(r"'([^']*)'|\"([^\"$`\\]*)\"|([^\s;&|<>()'\"$`\\*?\[\]{}~]+)")


_VAR_ASSIGNMENT_AT_RX = re.compile(r"(?:export[ \t]+)?([A-Za-z_][A-Za-z0-9_]*)=")
_VAR_USE_AT_RX = re.compile(
    r"(?:\"\$(?:\{(?P<qb>[A-Za-z_][A-Za-z0-9_]*)\}|(?P<qn>[A-Za-z_][A-Za-z0-9_]*))\""
    r"|\$(?:\{(?P<b>[A-Za-z_][A-Za-z0-9_]*)\}|(?P<n>[A-Za-z_][A-Za-z0-9_]*)))(?=[ \t])")
# A bare mention of a name in unquoted shell text: `unset PY`, `read PY`,
# `declare PY=x`, `PY+=x`, `for PY in`, `cond && PY=x`. `$PY`/`${PY}` are
# uses, not mentions (the `$` or `{` before the name excludes them).
_VAR_MENTION_RX = re.compile(
    r"(?<![^\s;&|()`])([A-Za-z_][A-Za-z0-9_]*)(?=[\s;&|()=+\[<>]|$)")
_COMMAND_WORD_AT_RX = re.compile(r"[^\s;&|()<>`]+")
_CONTROL_OPEN_WORDS = frozenset(
    {"if", "while", "until", "for", "foreach", "case", "select", "{", "function", "coproc"})
_CONTROL_CLOSE_WORDS = frozenset({"fi", "done", "esac", "}"})


def _shell_command_starts(command: str, masked: str,
                          visible: str) -> list[tuple[int, str, int, int]]:
    """(offset, boundary, nesting depth, control depth) for each simple
    command start in ``command``, found on ``masked`` (quotes, comments and
    heredoc bodies blanked, offsets kept) so quoted text never starts one.
    ``visible`` blanks only comments and heredoc bodies: a start whose raw
    character is blanked there is data, not shell. Nesting depth counts
    open parentheses (subshells, `$(`) and backticks; control depth counts
    open `if`/`while`/`for`/`case`/`{` bodies. One linear pass."""
    starts: list[tuple[int, str, int, int]] = []
    length = len(command)
    depth = 0
    in_backtick = False
    control = 0
    boundary = "^"
    at_start = True
    operator_open = False  # `&&`, `||` or `|` with no command after it yet
    index = 0
    while index < length:
        char = masked[index]
        if at_start:
            raw = command[index]
            if raw in " \t":
                index += 1
                continue
            is_amp_redir = raw == "&" and command[index + 1 : index + 2] == ">"
            if (raw not in ";&|()`\n" or is_amp_redir) and visible[index] != " ":
                starts.append((index, boundary, depth + in_backtick, control))
                operator_open = False
                word = _COMMAND_WORD_AT_RX.match(masked, index)
                if word is not None:
                    if word.group() in _CONTROL_OPEN_WORDS:
                        control += 1
                    elif word.group() in _CONTROL_CLOSE_WORDS:
                        control = max(0, control - 1)
            at_start = False
        if char == "(":
            depth += 1
            boundary, at_start = "(", True
        elif char == ")":
            depth = max(0, depth - 1)
        elif char == "`":
            in_backtick = not in_backtick
            boundary, at_start = "`", True
        elif char == "\n":
            # `cond &&` at a line end still governs the next line's command
            # (blank and comment lines between them included).
            if not operator_open:
                boundary = "\n"
            at_start = True
        elif char == ";":
            operator_open = False
            boundary, at_start = (";;" if masked[index + 1: index + 2] == ";" else ";"), True
            if boundary == ";;":
                index += 1
        elif char in "&|":
            previous = masked[index - 1] if index else ""
            following = masked[index + 1] if index + 1 < length else ""
            if char == "&" and (previous in "<>" or following == ">"):
                pass  # a redirection (`2>&1`, `&>`), not a control operator
            elif char == "|" and previous == ">":
                pass  # `>|`
            elif following == char:
                boundary, at_start = char * 2, True
                operator_open = True
                index += 1
            elif char == "|" and following == "&":
                boundary, at_start = "|", True  # `|&`: a pipe of both streams
                operator_open = True
                index += 1
            else:
                boundary, at_start = char, True
                operator_open = char == "|"
        index += 1
    return starts


def _expand_interpreter_variables(command: str) -> str:
    """The command with each `$VAR` used as an interpreter replaced by the
    literal it was assigned earlier in the same command, so `PY=/x/python;
    $PY run.py` is detected as the analysis run it is. Only a plain,
    unconditional assignment statement counts: `NAME=literal` (optionally
    `export`ed) at the top level, ended by `;` or a newline, the last one to
    that name before the use, with no expansion in its value, and a value
    whose basename is python, Rscript, or R. Anything else is left as
    written (and stays undetected, as before).

    Assignments and uses are only seen at command starts in shell text: not
    in quotes, comments, heredoc bodies, or (for uses) substitutions and
    subshells. Any other unquoted mention of the name (`unset`, `read`,
    `declare`, `local`, `readonly`, `typeset`, `+=`, a conditional, piped
    or nested assignment, a loop variable) voids it until the next plain
    assignment. One forward pass over the command."""
    if "$" not in command or "=" not in command:
        return command
    without_heredocs = _blank_heredoc_bodies(command)
    masked = _unquoted_shell_text(without_heredocs)
    visible = _strip_unquoted_shell_comments(without_heredocs)
    if masked is None or visible is None:
        return command
    starts = _shell_command_starts(command, masked, visible)
    mentions = [(m.start(1), m.group(1)) for m in _VAR_MENTION_RX.finditer(masked)]
    values: dict[str, str | None] = {}
    out: list[str] = []
    last = 0
    consumed = -1  # the offset of the name a modeled assignment just set
    mention_index = 0
    for offset, boundary, depth, control in starts:
        # Mentions before this command start apply first, in order.
        while mention_index < len(mentions) and mentions[mention_index][0] < offset:
            position, name = mentions[mention_index]
            mention_index += 1
            if position != consumed:
                values[name] = None
        assignment = _VAR_ASSIGNMENT_AT_RX.match(command, offset)
        if assignment is not None:
            name = assignment.group(1)
            value = None
            if boundary in ("^", ";", "\n") and depth == 0 and control == 0:
                value = _plain_interpreter_literal(command, assignment.end())
            values[name] = value
            consumed = assignment.start(1)
            continue
        if depth:
            continue
        use = _VAR_USE_AT_RX.match(command, offset)
        if use is None:
            continue
        name = use.group("qb") or use.group("qn") or use.group("b") or use.group("n")
        value = values.get(name)
        if value is None:
            continue
        out.append(command[last:use.start()])
        out.append(shlex.quote(value))
        last = use.end()
    if not out:
        return command
    out.append(command[last:])
    return "".join(out)


def _plain_interpreter_literal(command: str, start: int) -> str | None:
    """The literal value at ``start`` (just after `NAME=`) when it is the
    whole statement, ended by `;` or a newline, and names an interpreter."""
    literal = _LITERAL_VALUE_RX.match(command, start)
    if literal is None:
        return None
    if not re.compile(r"[ \t]*(?:;|\n)").match(command, literal.end()):
        return None  # a prefix assignment (`PY=x cmd`) or more words follow
    value = next(g for g in literal.groups() if g is not None)
    if not value or _INTERPRETER_BASENAME_RX.fullmatch(os.path.basename(value)) is None:
        return None
    return value


# --- An analysis script named through a literal variable ---
# `S=scripts/run.py; python "$S"` and `D=scripts; python "$D/run.py"`: the
# operand shapes modelled are `$S`, `${S}`, `$S/rest`, `${S}/rest` and their
# double-quoted forms, as the script operand of python, Rscript, `R -f` and
# `R --file=`. A single-quoted `'$S'` is literal text and matches nothing.
_SHELL_NAME = r"[A-Za-z_][A-Za-z0-9_]*"
_SCRIPT_VARIABLE_WORD = (
    rf'(?P<var_word>"\$(?:\{{(?P<qb>{_SHELL_NAME})\}}|(?P<qn>{_SHELL_NAME}))'
    r'(?P<qrest>/[^"$`\\\n]*)?"'
    rf'|"\$(?:\{{(?P<qpb>{_SHELL_NAME})\}}|(?P<qpn>{_SHELL_NAME}))"'
    r'(?P<qprest>/[A-Za-z0-9_./+@%,:=-]*)'
    rf"|\$(?:\{{(?P<b>{_SHELL_NAME})\}}|(?P<n>{_SHELL_NAME}))"
    r"(?P<rest>/[A-Za-z0-9_./+@%,:=-]*)?)"
    r"(?=$|[\s;&|)<>])"
)
_SHELL_RUNNER_VAR_EXE = _shell_executable_pattern(r"(?:bash|sh|zsh|dash|ksh)")
_SHELL_RUNNER_VAR_FLAGS = (
    r"(?:(?:"
    r"-(?![A-Za-z]*[cnsDoO])[A-Za-z]+"
    r"|\+(?![A-Za-z]*[oO])[A-Za-z]+"
    r"|--(?:debugger|login|noediting|noprofile|norc|posix|restricted|verbose)"
    rf"|--(?:rcfile|init-file)\s+{_SHELL_WORD}"
    rf"|[-+][A-Za-z]*[oO]\s+{_SHELL_WORD}"
    r")\s+)*(?:(?:--|-)\s+)?"
)
# (pattern, executable group, executable basename, script suffixes)
_SCRIPT_VARIABLE_PATTERNS = (
    (re.compile(rf"{_PYTHON_COMMAND}\s+{_PYTHON_FLAGS}{_SCRIPT_VARIABLE_WORD}"),
     "python_exe", re.compile(_PYTHON_EXE_NAME), (".py",)),
    (re.compile(rf"(?<![A-Za-z0-9_.-])(?P<rscript_exe>{_R_SCRIPT_EXE})\s+"
                rf"{_NONTERMINAL_LONG_OPTIONS}{_SCRIPT_VARIABLE_WORD}"),
     "rscript_exe", re.compile(r"Rscript"), (".R", ".r")),
    (re.compile(rf"(?<![A-Za-z0-9_.-])(?P<r_exe>{_R_EXE})\s+"
                rf"{_R_OPTIONS}(?:-f\s+|--file=){_SCRIPT_VARIABLE_WORD}"),
     "r_exe", re.compile(r"R"), (".R", ".r")),
    (re.compile(rf"(?<![A-Za-z0-9_.-])(?P<shell_exe>{_SHELL_RUNNER_VAR_EXE})\s+"
                rf"{_SHELL_RUNNER_VAR_FLAGS}{_SCRIPT_VARIABLE_WORD}"),
     "shell_exe", re.compile(r"bash|sh|zsh|dash|ksh"), (".sh", ".bash")),
)
_BARE_WORD_BEFORE = r"(?<![^\s;&|()`])"
_BARE_WORD_AFTER = r"(?=[\s;&|()<>]|$)"
# Shell text in which no variable's value is followed at all: a function
# (its body runs wherever it is called), a declaration builtin (namerefs,
# readonly), arithmetic (`((S++))`), a changed IFS, `{S}>file`.
# Shell text in which no variable's value is followed at all: a function
# (its body runs wherever it is called), a declaration builtin (namerefs,
# readonly), arithmetic (`((S++))`, `$[S=5]`), a changed IFS, `{S}>file`,
# and any compound command (its nesting is not followed, so an assignment
# inside one could be taken for a top-level one).
_VARIABLE_UNTRACKABLE_WORDS = (
    r"function|declare|typeset|local|readonly|integer|float|setopt|emulate|vared"
    r"|trap|alias|eval|foreach"
    r"|if|then|elif|else|fi|for|while|until|do|done|case|esac|select|repeat|coproc|\{|\}"
)
# Unquoted `export -<flag>` (e.g. zsh `export -u S`).
_EXPORT_FLAG_RX = re.compile(rf"{_BARE_WORD_BEFORE}export[ \t]+-")
_VARIABLE_UNTRACKABLE_WORDS_SET = frozenset({
    "function", "declare", "typeset", "local", "readonly", "integer", "float",
    "setopt", "emulate", "vared", "trap", "alias", "eval", "foreach",
    "if", "then", "elif", "else", "fi", "for", "while", "until", "do", "done",
    "case", "esac", "select", "repeat", "coproc", "{", "}",
})
_VARIABLE_UNTRACKABLE_STRUCT_RX = re.compile(
    rf"(?<![A-Za-z0-9_])IFS(?![A-Za-z0-9_])"
    rf"|\([ \t]*\)|\(\(|\$\[|\{{{_SHELL_NAME}\}}[<>]"
    rf"|\[\[|::="
)
_ROOT_VOID_ALL_WORDS_SET = frozenset({
    "source", "exec", "builtin", "command", "let", ".", "shift",
    "read", "mapfile", "readarray", "getopts", "wait", "printf", "print",
    "zparseopts",
})
_VARIABLE_SETTER_WORDS_SET = frozenset({"export", "unset", "set"})
_SHELL_PREFIX_WORDS_SET = frozenset({
    "time", "!", "noglob", "nocorrect", "builtin", "command", "-",
})
_PREFIX_ASSIGNMENT_RX = re.compile(rf"{_SHELL_NAME}=")
_PREFIX_ASSIGNMENT_OR_APPEND_RX = re.compile(rf"{_SHELL_NAME}\+?=")
_VARIABLE_UNTRACKABLE_RX = re.compile(
    rf"{_BARE_WORD_BEFORE}(?:{_VARIABLE_UNTRACKABLE_WORDS}){_BARE_WORD_AFTER}"
    rf"|(?<![A-Za-z0-9_])IFS(?![A-Za-z0-9_])"
    rf"|\([ \t]*\)|\(\(|\$\[|\{{{_SHELL_NAME}\}}[<>]"
    # Other arithmetic contexts (`[[ 0 -eq "S=7" ]]`) and zsh's `::=`.
    # Array-subscript assignment hazards (`x[S=7]=1`, `S[0]=b.py`,
    # `test -v "x[S=5]"`, `${x[S=5]}`) are detected in linear time by
    # `_first_assigning_expansion_offset` and `test`/`[` command inspection.
    rf"|\[\[|::="
)
# Words that can set a name without spelling it in shell text (`read` sets
# REPLY, `mapfile` MAPFILE, `printf -vS` S, `source` anything): every value
# assigned before one is forgotten. `.` as an ordinary argument (`ls .`)
# forgets too, which only costs a detection.
_VARIABLE_VOID_ALL_WORDS = (
    r"source|builtin|command|let|\.|shift"
    r"|read|mapfile|readarray|getopts|wait|printf|print|exit|return|zparseopts"
)
_VARIABLE_VOID_ALL_RX = re.compile(
    rf"{_BARE_WORD_BEFORE}(?:{_VARIABLE_VOID_ALL_WORDS}){_BARE_WORD_AFTER}"
)
# Builtins that set a name given as an argument. A bare name is a mention
# (`unset S`); a quoted or expanded argument could hide one (`unset "S"`).
_VARIABLE_SETTER_WORDS = r"export|unset|set"
_VARIABLE_SETTER_RX = re.compile(
    rf"{_BARE_WORD_BEFORE}(?:{_VARIABLE_SETTER_WORDS}){_BARE_WORD_AFTER}"
)
# Any of those words, to count them with and without quoting: `\source`,
# `'eval'` and `ev"al"` run the same builtin, and none shows in masked text.
_VARIABLE_ANY_WORD_RX = re.compile(
    rf"{_BARE_WORD_BEFORE}(?:{_VARIABLE_UNTRACKABLE_WORDS}|{_VARIABLE_VOID_ALL_WORDS}"
    rf"|{_VARIABLE_SETTER_WORDS}){_BARE_WORD_AFTER}"
)
_SHELL_QUOTING_RX = re.compile(r"""['"\\]""")
# Names the shell sets on its own (`read` with no name, each `cd`, each
# command): an assignment in the text is not their last one.
_SHELL_SET_NAMES = frozenset({
    "_", "REPLY", "MAPFILE", "COPROC", "PWD", "OLDPWD", "CDPATH", "OPTARG", "OPTIND",
    "OPTERR", "RANDOM", "SRANDOM", "LINENO", "SECONDS", "EPOCHSECONDS", "EPOCHREALTIME",
    "PIPESTATUS", "FUNCNAME", "IFS", "PATH", "HOME", "ENV", "COLUMNS", "LINES", "HOSTNAME",
    "UID", "EUID", "PPID", "SHLVL", "SHELLOPTS", "DIRSTACK", "GROUPS", "HISTCMD",
    # zsh's (the Bash tool runs the user's shell).
    "USERNAME", "HISTCHARS", "LOGNAME", "pipestatus", "status", "argv", "path", "cdpath",
    "fpath", "manpath", "signals", "options", "reply", "match", "mbegin", "mend",
    "histchars", "ERRNO", "FUNCNEST", "HISTSIZE", "SAVEHIST", "KEYTIMEOUT", "LISTMAX",
    "MAILCHECK", "TRY_BLOCK_ERROR", "TRY_BLOCK_INTERRUPT", "ZLE_RPROMPT_INDENT",
    "KEYBOARD_HACK", "TMOUT", "HISTFILESIZE",
})
# A command word the text does not spell (`$E args`, `"$LOAD" f`, `{eval,}
# x`): it may be `eval` or `source`.
_COMPUTED_WORD_START = frozenset("\"'$\\{`<>")
_SHELL_NAME_FULL_RX = re.compile(rf"^(?:{_SHELL_NAME})$")
_DIRECT_SCRIPT_VAR_WORD_RX = re.compile(
    rf'^(?:"\$(?:\{{(?P<qb>{_SHELL_NAME})\}}|(?P<qn>{_SHELL_NAME}))'
    r'(?P<qrest>/[^"$`\\\n]*)?"'
    rf'|"\$(?:\{{(?P<qpb>{_SHELL_NAME})\}}|(?P<qpn>{_SHELL_NAME}))"'
    r'(?P<qprest>/[A-Za-z0-9_./+@%,:=-]*)'
    rf"|\$(?:\{{(?P<b>{_SHELL_NAME})\}}|(?P<n>{_SHELL_NAME}))"
    r"(?P<rest>/[A-Za-z0-9_./+@%,:=-]*)?)$"
)
_DVC_VAR_WORD_RX = re.compile(
    rf'^(?:"\$(?:\{{(?P<qb>{_SHELL_NAME})\}}|(?P<qn>{_SHELL_NAME}))'
    r'(?P<qrest>[/:][^"$`\\\n]*)?"'
    rf'|"\$(?:\{{(?P<qpb>{_SHELL_NAME})\}}|(?P<qpn>{_SHELL_NAME}))"'
    r'(?P<qprest>[/:][A-Za-z0-9_./+@%,:=-]*)'
    rf"|\$(?:\{{(?P<b>{_SHELL_NAME})\}}|(?P<n>{_SHELL_NAME}))"
    r"(?P<rest>[/:][A-Za-z0-9_./+@%,:=-]*)?)$"
)
_DIRECT_OR_DVC_VAR_PRECHECK_RX = re.compile(
    r'(?:^|[\s;&|=])"?\$(?:\{[A-Za-z_]|[A-Za-z_])'
)
# RHS of an `export NAME=<rhs>` assignment that cannot word-split or glob into
# a second `export` argument even under bash 3.2 / POSIX sh / dash (quoted
# expansions cannot split; assigning expansions like `$((...))` and `${x:...}`
# are already rejected up front by `_first_assigning_expansion_offset`).
_SAFE_EXPORT_RHS_RX = re.compile(
    r"""^(?:'[^']*'|"(?:\\.|[^"\\`])*"|[^\s;&|<>()'"$`\\*?\[\]{}~])*$"""
)
_LITERAL_STATEMENT_END_RX = re.compile(r"[ \t]*(?:;(?!;)|\n|&&)")
_UNQUOTED_EXPANSION_UNSAFE_RX = re.compile(r"[\s*?\[]")


def _parse_var_word(
    raw_word: str, *, allow_colon: bool = False
) -> tuple[str, str, bool] | None:
    """Parse ``(var_name, rest, is_quoted)`` from a single raw shell word."""
    rx = _DVC_VAR_WORD_RX if allow_colon else _DIRECT_SCRIPT_VAR_WORD_RX
    m = rx.match(raw_word)
    if m is None:
        return None
    if m.group("qb") or m.group("qn"):
        return (m.group("qb") or m.group("qn"), m.group("qrest") or "", True)
    if m.group("qpb") or m.group("qpn"):
        return (m.group("qpb") or m.group("qpn"), m.group("qprest") or "", True)
    return (m.group("b") or m.group("n"), m.group("rest") or "", False)


def _scan_simple_command_token_spans(
    safe_raw: str,
    start: int,
    limit: int,
    *,
    allow_line_continuation: bool = False,
) -> tuple[list[tuple[int, int]] | None, int]:
    """Return ``([(start, end), ...], end_pos)`` for every non-redirection word
    of one simple command starting at ``start`` (bounded by ``limit``), or
    ``(None, furthest_pos)`` when the syntax cannot be tokenized without
    line-continuation drift (standalone whitespace-separated ``\\`` + newline
    is skipped only when ``allow_line_continuation`` is True)."""
    spans: list[tuple[int, int]] = []
    pos = start
    try:
        while pos < limit:
            while pos < limit:
                if safe_raw[pos] in " \t":
                    pos += 1
                elif allow_line_continuation and safe_raw[pos : pos + 2] == "\\\n":
                    pos += 2
                else:
                    break
            if (
                pos >= limit
                or safe_raw[pos] in ";\n|)#"
                or (safe_raw[pos] == "&" and not safe_raw.startswith("&>", pos))
            ):
                break
            op = None
            if not safe_raw.startswith(("<(", ">("), pos):
                op = _REDIRECTION_OPERATOR_RX.match(safe_raw, pos)
            if op is not None:
                if safe_raw[op.end() : op.end() + 1] == "!":
                    return None, pos
                pos = op.end()
                while pos < limit and safe_raw[pos] in " \t":
                    pos += 1
                if (
                    op.group("op") in {"<<", "<<-"}
                    and safe_raw[pos : pos + 1] in {"'", '"'}
                ):
                    end = _quoted_delimiter_end(safe_raw, pos)
                else:
                    end = _shell_word_end(safe_raw, pos)
                if end is None or end > limit or "\\\n" in safe_raw[pos:end]:
                    return None, pos
                pos = end
                continue
            end = _shell_word_end(safe_raw, pos)
            if end is None or end > limit or "\\\n" in safe_raw[pos:end]:
                return None, pos
            spans.append((pos, end))
            pos = end
    except RecursionError:
        return None, pos
    return spans, pos


def _export_targets_explicit_names(
    safe_raw: str, masked: str, start: int, limit: int
) -> tuple[str, int]:
    """Classify an ``export`` statement as ``("ok" | "void" | "untrackable", end_pos)``:

    - ``"ok"``: every argument is a bare unquoted ``IDENT`` or ``IDENT=<safe_rhs>``
      (every named LHS is already visible to ``mentions``).
    - ``"void"``: every argument is a bare unquoted ``IDENT`` or starts with
      unquoted ``IDENT=`` (so zsh ``export`` cannot parse option flags like
      ``-T``/``-L``/``-r``), while at least one RHS has unquoted expansions
      (such as ``export PATH=.venv/bin:$PATH``) that only void prior vars.
    - ``"untrackable"``: tokenization fails, ``export`` has no args, or any
      argument is a flag/quoted/expanded non-assignment token (such as
      ``export "-T" S s`` or ``export "-L" 9 S``) that can attach persistent
      variable attributes affecting later assignments."""
    spans, end_pos = _scan_simple_command_token_spans(safe_raw, start, limit)
    if spans is None or not spans:
        return "untrackable", max(start, end_pos)
    saw_dynamic_rhs = False
    for tok_start, tok_end in spans:
        tok_raw = safe_raw[tok_start:tok_end]
        tok_masked = masked[tok_start:tok_end]
        if not tok_raw or tok_raw.startswith("-"):
            return "untrackable", end_pos
        if _SHELL_NAME_FULL_RX.fullmatch(tok_masked) and tok_raw == tok_masked:
            continue
        assign = _PREFIX_ASSIGNMENT_RX.match(tok_masked)
        if assign is None:
            return "untrackable", end_pos
        eq_end = assign.end()
        if tok_raw[:eq_end] != tok_masked[:eq_end]:
            return "untrackable", end_pos
        if _SAFE_EXPORT_RHS_RX.fullmatch(tok_raw[eq_end:]) is None:
            saw_dynamic_rhs = True
    return ("void" if saw_dynamic_rhs else "ok"), end_pos


def _simple_command_head(
    safe_raw: str, masked: str, offset: int, limit: int
) -> tuple[str, Any]:
    """Classify the head of the simple command starting at ``offset``.

    Returns ``("assignments_only", None)`` for pure assignment statements
    (such as ``P=$(cat .mycelium/plugin-root)`` or ``S="$P/..."``),
    ``("export", None)`` for an ``export`` statement (separately audited by
    ``_export_targets_explicit_names``), ``("command", (pos, end, tok_raw,
    tok_masked, saw_redir, saw_prefix))`` for the first command word after
    optional shell prefix keywords (``!``, ``time``, ``noglob``, ``nocorrect``),
    redirections, and leading ``NAME=val`` assignments, or ``("unsafe", None)``
    when tokenization fails conservatively.
    """
    pos = offset
    saw_redir = False
    saw_assign = False
    saw_prefix = False
    try:
        while pos < limit:
            while pos < limit and safe_raw[pos] in " \t":
                pos += 1
            if (
                pos >= limit
                or safe_raw[pos] in ";\n|)#"
                or (safe_raw[pos] == "&" and not safe_raw.startswith("&>", pos))
            ):
                break
            op = None
            if not safe_raw.startswith(("<(", ">("), pos):
                op = _REDIRECTION_OPERATOR_RX.match(safe_raw, pos)
            if op is not None:
                if safe_raw[op.end() : op.end() + 1] == "!":
                    return ("unsafe", None)
                saw_redir = True
                pos = op.end()
                while pos < limit and safe_raw[pos] in " \t":
                    pos += 1
                if (
                    op.group("op") in {"<<", "<<-"}
                    and safe_raw[pos : pos + 1] in {"'", '"'}
                ):
                    end = _quoted_delimiter_end(safe_raw, pos)
                else:
                    end = _shell_word_end(safe_raw, pos)
                if end is None or end > limit or "\\\n" in safe_raw[pos:end]:
                    return ("unsafe", None)
                pos = end
                continue
            end = _shell_word_end(safe_raw, pos)
            if end is None or end > limit or "\\\n" in safe_raw[pos:end]:
                return ("unsafe", None)
            tok_raw = safe_raw[pos:end]
            tok_masked = masked[pos:end]
            if (
                not saw_assign
                and not saw_redir
                and tok_raw in {"!", "time", "noglob", "nocorrect", "-"}
            ):
                saw_prefix = True
                pos = end
                if tok_raw == "time":
                    while pos < limit:
                        while pos < limit and safe_raw[pos] in " \t":
                            pos += 1
                        if (
                            pos >= limit
                            or safe_raw[pos] in ";\n|)#"
                            or (safe_raw[pos] == "&" and not safe_raw.startswith("&>", pos))
                        ):
                            break
                        f_end = _shell_word_end(safe_raw, pos)
                        if f_end is None or f_end > limit or "\\\n" in safe_raw[pos:f_end]:
                            return ("unsafe", None)
                        f_tok = safe_raw[pos:f_end]
                        if f_tok == "--":
                            pos = f_end
                            break
                        if f_tok == "-p":
                            pos = f_end
                            continue
                        break
                continue
            if tok_raw == "export" and not saw_assign and not saw_redir:
                return ("export", None)
            assign = _PREFIX_ASSIGNMENT_OR_APPEND_RX.match(tok_masked)
            if assign is not None and tok_raw[: assign.end()] == tok_masked[: assign.end()]:
                saw_assign = True
                pos = end
                continue
            return ("command", (pos, end, tok_raw, tok_masked, saw_redir, saw_prefix))
    except RecursionError:
        return ("unsafe", None)
    return ("assignments_only", None)


def _resolve_dvc_var_replacements(
    dvc_pos: int,
    command: str,
    safe_raw: str,
    masked: str,
    safe_limit: int,
    truncated_at_safe_limit: bool,
    cwd: Path,
    values: dict[str, str | None],
) -> list[tuple[int, int, str]]:
    """Expand a ``dvc repro`` / ``dvc exp run`` / ``dvc experiments run``
    target or ``--cd`` directory variable using the shared ``_dvc_parse``
    grammar, returning ``[(start, end, replacement), ...]`` only when the
    resolved target names an existing ``dvc.yaml``."""
    effective_cwd = _command_effective_cwd(safe_raw, dvc_pos, cwd)
    if effective_cwd is None:
        return []
    spans, end_pos = _scan_simple_command_token_spans(safe_raw, dvc_pos, safe_limit)
    if spans is None or len(spans) < 2:
        return []
    # If `safe_limit` truncated the command before a shell terminator, trailing
    # options such as `--dry` / `--queue` / `--name=$FLAGS` may be hidden past
    # `safe_limit`, so refuse expansion conservatively.
    if truncated_at_safe_limit and end_pos >= safe_limit:
        return []
    arg_spans = spans[1:]
    raw_args = [safe_raw[s:e] for s, e in arg_spans]
    decoded_args: list[str] = []
    for raw_tok in raw_args:
        dec = _decode_shell_word(raw_tok)
        if dec is None:
            return []
        decoded_args.append(dec)

    cd_indices: list[tuple[int, str | None]] = []
    top = _dvc_parse(
        decoded_args,
        _DVC_GLOBAL_LONG,
        _DVC_GLOBAL_SHORT,
        stop_at_positional=True,
        cd_indices=cd_indices,
    )
    if top is None:
        return []
    rest = decoded_args[top.index :]
    cmd_word = rest[:1]
    pos_indices: list[int] = []
    if cmd_word == ["repro"]:
        sub_offset = top.index + 1
        level = _dvc_parse(
            rest[1:],
            _DVC_REPRO_LONG,
            _DVC_REPRO_SHORT,
            stop_at_positional=False,
            positional_indices=pos_indices,
        )
    elif cmd_word in (["exp"], ["experiments"]):
        group = _dvc_parse(
            rest[1:],
            _DVC_GROUP_LONG,
            _DVC_GROUP_SHORT,
            stop_at_positional=True,
        )
        if group is None:
            return []
        sub = rest[1 + group.index :]
        if sub[:1] != ["run"]:
            return []
        sub_offset = top.index + 1 + group.index + 1
        level = _dvc_parse(
            sub[1:],
            _DVC_EXP_RUN_LONG,
            _DVC_EXP_RUN_SHORT,
            stop_at_positional=False,
            positional_indices=pos_indices,
        )
    else:
        return []
    if level is None:
        return []
    options = set(level.options)
    if "--dry" in options or ("--queue" in options and "--run-all" not in options):
        return []
    if options & {"--glob", "--all-pipelines", "-P", "--recursive", "-R", "--run-all"}:
        return []
    if len(pos_indices) > 1:
        return []

    # Identify candidate variable indices: last `--cd` and single target.
    cd_var: tuple[int, str | None, str, str, bool] | None = None
    literal_run_dir: str | None = None
    if cd_indices:
        cd_idx, cd_opt = cd_indices[-1]
        raw_cd = raw_args[cd_idx]
        if cd_opt is not None:
            prefix = cd_opt + "="
            raw_cd_val = raw_cd[len(prefix) :] if raw_cd.startswith(prefix) else None
        else:
            raw_cd_val = raw_cd
        parsed_cd = (
            _parse_var_word(raw_cd_val, allow_colon=False)
            if raw_cd_val is not None
            else None
        )
        if parsed_cd is not None:
            cd_var = (cd_idx, cd_opt, *parsed_cd)
        else:
            cds = [o.split("=", 1)[1] for o in top.options if o.startswith("--cd=")]
            literal_run_dir = cds[-1] if cds else None

    target_var: tuple[int, str, str, bool] | None = None
    literal_target: str | None = None
    if pos_indices:
        target_idx = sub_offset + pos_indices[0]
        parsed_target = _parse_var_word(raw_args[target_idx], allow_colon=True)
        if parsed_target is not None:
            target_var = (target_idx, *parsed_target)
        else:
            literal_target = level.positionals[0]

    if cd_var is None and target_var is None:
        return []

    # Any other expanding argument in this DVC command could shift argv or inject
    # non-executing flags like `--dry`, so refuse conservatively.
    managed_indices: set[int] = set()
    if cd_var is not None:
        managed_indices.add(cd_var[0])
    if target_var is not None:
        managed_indices.add(target_var[0])
    for idx, raw_tok in enumerate(raw_args):
        if idx in managed_indices:
            continue
        tok_s, tok_e = arg_spans[idx]
        if _expansion(raw_tok)[0] or any(ch in masked[tok_s:tok_e] for ch in "*?[{"):
            return []

    def _expand_part(name: str, rest_part: str, is_quoted: bool) -> str | None:
        value = values.get(name)
        if value is None or name in _SHELL_SET_NAMES or name.startswith("BASH"):
            return None
        if not is_quoted and _UNQUOTED_EXPANSION_UNSAFE_RX.search(value):
            return None
        expanded = value + rest_part
        if not expanded or expanded.startswith("-") or "\0" in expanded:
            return None
        return expanded

    run_dir = literal_run_dir
    cd_replacement: tuple[int, int, str] | None = None
    if cd_var is not None:
        cd_idx, cd_opt, name, rest_part, is_quoted = cd_var
        cd_expanded = _expand_part(name, rest_part, is_quoted)
        if cd_expanded is None:
            return []
        run_dir = cd_expanded
        span_start, span_end = arg_spans[cd_idx]
        if cd_opt is not None:
            span_start += len(cd_opt) + 1
        cd_replacement = (span_start, span_end, shlex.quote(cd_expanded))

    target_val = literal_target
    target_replacement: tuple[int, int, str] | None = None
    if target_var is not None:
        target_idx, name, rest_part, is_quoted = target_var
        target_expanded = _expand_part(name, rest_part, is_quoted)
        if target_expanded is None:
            return []
        target_val = target_expanded
        span_start, span_end = arg_spans[target_idx]
        target_replacement = (span_start, span_end, shlex.quote(target_expanded))

    cwd_unknown = _effective_cwd_unknown(safe_raw, dvc_pos, cwd)
    base: Path | None
    if run_dir is not None:
        if "\0" in run_dir:
            return []
        if not Path(run_dir).is_absolute() and cwd_unknown:
            return []
        base = _resolve_runner_directory(run_dir, effective_cwd)
        if base is None:
            return []
    else:
        base = None if cwd_unknown else effective_cwd

    if target_val is not None:
        path_part = target_val.rsplit(":", 1)[0]
        if not path_part or "\0" in path_part:
            return []
        target_path = Path(path_part)
        if not target_path.is_absolute():
            if base is None:
                return []
            target_path = base / target_path
        candidate = (
            target_path
            if target_path.name == "dvc.yaml"
            else target_path / "dvc.yaml"
        )
    else:
        if base is None:
            return []
        candidate = base / "dvc.yaml"

    try:
        if not candidate.is_file():
            return []
    except (OSError, ValueError):
        return []

    replacements: list[tuple[int, int, str]] = []
    if cd_replacement is not None:
        replacements.append(cd_replacement)
    if target_replacement is not None:
        replacements.append(target_replacement)
    replacements.sort(key=lambda item: item[0])
    return replacements


def _literal_statement(command: str, start: int) -> tuple[str | None, bool]:
    """(the literal value at ``start``, just after `NAME=`; whether `&&`
    ends the statement). The value is None unless the assignment is a whole
    statement, ended by `;`, a newline or `&&`: a prefix assignment (`S=x
    cmd`) does not set the name for a later command, and one in a pipeline
    or background job (`S=x |`, `S=x &`) runs in a subshell. After `&&` the
    value holds only for the rest of that list, since the list may be
    backgrounded or piped as a whole (`S=x && job &`)."""
    literal = _LITERAL_VALUE_RX.match(command, start)
    if literal is None:
        return None, False
    end = _LITERAL_STATEMENT_END_RX.match(command, literal.end())
    if end is None:
        return None, False
    return (next(g for g in literal.groups() if g is not None) or None,
            end.group().endswith("&&"))


_SCALAR_SPECIAL_PARAM_CHARS = frozenset("?#$!-_")
_SAFE_TRIM_PAT_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_./*@?+-"
)


def _scan_braced_plain_param_end(
    text: str, lbrace_pos: int, *, allow_trim: bool = False
) -> int | None:
    """If ``text[lbrace_pos:]`` is a plain braced scalar parameter
    (``{IDENT}``, ``{0}``..``{99}``, or ``{?}``/``{#}``/``{$}``/``{!}``/
    ``{-}``/``{_}`` — or, when ``allow_trim`` is True, scalar length
    ``{#IDENT}`` / non-mutating POSIX prefix/suffix trimming ``{IDENT%pat}``/
    ``{IDENT%%pat}``/``{IDENT#pat}``/``{IDENT##pat}`` / non-assigning default
    or alternate ``{IDENT-val}``/``{IDENT:-val}``/``{IDENT+val}``/
    ``{IDENT:+val}``/``{IDENT?val}``/``{IDENT:?val}`` with plain literal/glob
    characters only; never ``{@}``, ``{*}``, ``=``/``:=``/``::=``, ``[``,
    quotes, expansions, or zsh flags ``{(e)X}``), return the offset
    immediately after ``}``; else None."""
    n = len(text)
    k = lbrace_pos + 1
    if k >= n:
        return None
    # Length form `${#IDENT}` (no trailing operator allowed).
    if allow_trim and text[k] == "#" and k + 1 < n and _is_ident_start(text[k + 1]):
        k += 2
        while k < n and _is_ident_char(text[k]):
            k += 1
        if k < n and text[k] == "}":
            return k + 1
        return None
    is_ident = False
    if _is_ident_start(text[k]):
        is_ident = True
        k += 1
        while k < n and _is_ident_char(text[k]):
            k += 1
    elif "0" <= text[k] <= "9":
        k += 1
        while k < n and "0" <= text[k] <= "9":
            k += 1
    elif text[k] in _SCALAR_SPECIAL_PARAM_CHARS:
        k += 1
    else:
        return None
    if allow_trim and is_ident and k < n:
        if text[k] in ("%", "#"):
            op_ch = text[k]
            k += 1
            if k < n and text[k] == op_ch:
                k += 1
            while k < n and text[k] in _SAFE_TRIM_PAT_CHARS:
                k += 1
        elif text[k] == ":" and k + 1 < n and text[k + 1] in ("-", "+", "?"):
            k += 2
            while k < n and text[k] in _SAFE_TRIM_PAT_CHARS:
                k += 1
        elif text[k] in ("-", "+", "?"):
            k += 1
            while k < n and text[k] in _SAFE_TRIM_PAT_CHARS:
                k += 1
    if k >= n or text[k] != "}":
        return None
    return k + 1


def _is_ident_start(ch: str) -> bool:
    return ("a" <= ch <= "z") or ("A" <= ch <= "Z") or ch == "_"


def _is_ident_char(ch: str) -> bool:
    return ("a" <= ch <= "z") or ("A" <= ch <= "Z") or ("0" <= ch <= "9") or ch == "_"


def _scan_subscript_hazard(
    text: str, bracket_pos: int, stop_char: str | None
) -> tuple[bool, int]:
    """Scan ``[...]`` starting at ``bracket_pos`` on one line in O(len).

    Returns ``(is_hazard, end_pos)`` where ``is_hazard`` is True when the
    bracket expression is unclosed before newline/``stop_char``, contains
    quotes or dangerous escapes that could desync shell quote polarity or
    join lines, or contains a character sequence that can mutate a variable
    in arithmetic/subscript evaluation (``=``, ``$``, `` ` ``, nested ``[``,
    ``++``, or ``--``). Non-mutating literals like ``rg 'C[0-9]+'`` or
    ``--row "| rs151[T] |"`` return ``(False, end_pos)``.
    """
    n = len(text)
    j = bracket_pos + 1
    while j < n:
        ch = text[j]
        if ch == "\n" or (stop_char is not None and ch == stop_char):
            return True, j
        if stop_char is None and ch in ("'", '"', "\\"):
            return True, j
        if stop_char == '"' and ch == "\\":
            if (
                j + 1 >= n
                or text[j + 1] in ('"', "\\", "$", "`", "\n", "=", "[", "]", "+", "-")
            ):
                return True, j
            j += 2
            continue
        if ch == "]":
            return False, j + 1
        if ch in ("=", "$", "`", "["):
            return True, j
        if ch in ("+", "-") and j + 1 < n and text[j + 1] == ch:
            return True, j
        j += 1
    return True, n


def _first_assigning_expansion_offset(
    visible: str,
    masked: str,
    *,
    reject_backtick: bool = False,
) -> int | None:
    """Single-pass O(N) scan returning the earliest safe-prefix cutoff offset
    for shell constructs that can assign variables or break quote modelling:

    - ANSI-C ``$'...'`` / locale ``$"..."`` outside quotes
    - backticks outside single quotes (when ``reject_backtick`` is True)
    - arithmetic ``((`` / ``$[`` outside single quotes
    - parameter expansions ``${...}`` other than plain scalar parameters
      (``${IDENT}``, ``${#IDENT}``, ``${0}``..``${99}``, ``${?}``/``${#}``/
      ``${$}``/``${!}``/``${-}``/``${_}``) or non-mutating POSIX trimming/
      default/alternate forms (``%``/``%%``/``#``/``##``/``-``/``:-``/``+``/
      ``:+``/``?``/``:?`` with plain literal/glob characters only) outside
      single quotes
    - any ``[`` following an unbraced ``$`` in the same unquoted word or
      non-whitespace double-quoted token (blocking zsh subscripts such as
      ``$x[Y]``, ``$#x[Y]``, ``$0[Y]``, and Unicode ``$série[Y]``)
    - mid-word ``\\<newline>`` line continuations (or any ``\\<newline>``
      inside double quotes) that could splice assigning tokens across lines
    - subscript expressions ``IDENT[...]`` that are unclosed, contain a
      mutating/expanding/quoting token, or (when unquoted) are immediately
      followed by ``=``, ``+=``, or ``\\<newline>``
    - unquoted ``export -<flag>``
    - unbalanced trailing quotes

    When a hazard occurs inside a quoted string, returns the opening quote's
    offset so slicing ``[:cutoff]`` always keeps quotes balanced.
    """
    n = len(visible)
    best: int | None = None
    m_exp = _EXPORT_FLAG_RX.search(masked)
    if m_exp is not None:
        best = m_exp.start()

    def _cap(pos: int) -> int:
        return pos if best is None else min(best, pos)

    quote: str | None = None
    q_start = -1
    saw_dollar_in_word = False
    saw_dollar_in_dq = False
    i = 0
    while i < n:
        if best is not None and i >= best:
            break
        ch = visible[i]
        if quote is None:
            if ch in " \t\n;|&()<>":
                saw_dollar_in_word = False
            if ch == "\\":
                if i + 1 >= n:
                    return _cap(i)
                if visible[i + 1] == "\n":
                    if i > 0 and visible[i - 1] not in " \t\n":
                        return _cap(i)
                i += 2
                continue
            if ch == "'":
                quote = "'"
                q_start = i
                i += 1
                continue
            if ch == '"':
                quote = '"'
                q_start = i
                saw_dollar_in_dq = False
                i += 1
                continue
            if reject_backtick and ch == "`":
                return _cap(i)
            if ch == "(" and i + 1 < n and visible[i + 1] == "(":
                return _cap(i)
            if ch == "$" and i + 1 < n:
                nxt = visible[i + 1]
                if nxt in ("'", '"', "["):
                    return _cap(i)
                if nxt == "(" and i + 2 < n and visible[i + 2] == "(":
                    return _cap(i)
                if nxt == "{":
                    braced_end = _scan_braced_plain_param_end(
                        visible, i + 1, allow_trim=True
                    )
                    if braced_end is None:
                        return _cap(i)
                    i = braced_end
                    continue
                saw_dollar_in_word = True
                i += 1
                continue
            if ch == "[":
                if saw_dollar_in_word:
                    return _cap(i)
                if i > 0 and (visible[i - 1].isalnum() or visible[i - 1] == "_"):
                    hazard, end_pos = _scan_subscript_hazard(visible, i, None)
                    if hazard or (
                        end_pos < n
                        and (
                            visible[end_pos] == "="
                            or visible[end_pos : end_pos + 2] in ("+=", "\\\n")
                        )
                    ):
                        return _cap(i - 1)
                    i = end_pos
                    continue
            i += 1
            continue
        if quote == "'":
            if ch == "'":
                quote = None
                q_start = -1
                i += 1
                continue
            if ch == "[" and i > q_start + 1 and (
                visible[i - 1].isalnum() or visible[i - 1] == "_"
            ):
                hazard, end_pos = _scan_subscript_hazard(visible, i, "'")
                if hazard:
                    return _cap(q_start)
                i = end_pos
                continue
            i += 1
            continue
        # quote == '"'
        if ch in " \t\n":
            saw_dollar_in_dq = False
        if ch == "\\":
            if i + 1 >= n or visible[i + 1] == "\n":
                return _cap(q_start)
            i += 2
            continue
        if ch == '"':
            quote = None
            q_start = -1
            saw_dollar_in_dq = False
            i += 1
            continue
        if reject_backtick and ch == "`":
            return _cap(q_start)
        if ch == "(" and i + 1 < n and visible[i + 1] == "(":
            return _cap(q_start)
        if ch == "$" and i + 1 < n:
            nxt = visible[i + 1]
            if nxt == "[":
                return _cap(q_start)
            if nxt == "(" and i + 2 < n and visible[i + 2] == "(":
                return _cap(q_start)
            if nxt == "{":
                braced_end = _scan_braced_plain_param_end(
                    visible, i + 1, allow_trim=True
                )
                if braced_end is None:
                    return _cap(q_start)
                i = braced_end
                continue
            saw_dollar_in_dq = True
            i += 1
            continue
        if ch == "[":
            if saw_dollar_in_dq:
                return _cap(q_start)
            if i > q_start + 1 and (visible[i - 1].isalnum() or visible[i - 1] == "_"):
                hazard, end_pos = _scan_subscript_hazard(visible, i, '"')
                if hazard:
                    return _cap(q_start)
                i = end_pos
                continue
        i += 1
    if quote is not None:
        return _cap(q_start)
    return best


_SAFE_TEST_UNARY_OPS = frozenset({
    "-a", "-e", "-f", "-d", "-s", "-r", "-w", "-x", "-L", "-h", "-p", "-S",
    "-b", "-c", "-g", "-u", "-k", "-O", "-G", "-N", "-n", "-z",
})
_SAFE_TEST_BINARY_OPS = frozenset({
    "=", "==", "!=", "-nt", "-ot", "-ef",
})
_SAFE_TEST_NUMERIC_OPS = frozenset({
    "-eq", "-ne", "-lt", "-le", "-gt", "-ge",
})
_SAFE_NUMERIC_TEST_OPERAND_RX = re.compile(
    r'^(?:[0-9]+|"[0-9]+"|\'[0-9]+\'|"\$(?:\?|\{\?\}|#|\{#\})"|\$(?:\?|\{\?\}|#|\{#\}))$'
)


_UNSET_M_FLAG_RX = re.compile(r"(?:^|[ \t])-[A-Za-z]*m")
_SAFE_SET_SHORT_FLAG_RX = re.compile(r"^[-+][afEeuxvTC]+$")
_SAFE_SET_LONG_OPTS = frozenset({
    "allexport", "noglob", "pipefail", "errexit", "nounset", "xtrace",
    "errtrace", "functrace", "verbose", "noclobber",
})
_UNQUOTED_SCALAR_VAR_RX = re.compile(
    rf"^\$(?:\{{(?P<b>{_SHELL_NAME})\}}|(?P<n>{_SHELL_NAME}))(?:/[A-Za-z0-9_./+@%,:=-]*)?$"
)


def _setter_segment_is_unsafe(
    segment: str, masked_segment: str, *, is_unset: bool = False
) -> bool:
    """True when an ``unset`` / ``set`` command segment contains quotes,
    expansions, subscripts, brace expansions, globs, zsh extendedglob
    operators, ``unset -m``, or process substitutions that could hide or
    construct a variable name."""
    if (
        any(ch in segment for ch in "$[`{}*?~#^")
        or "<(" in segment
        or ">(" in segment
        or segment != masked_segment
    ):
        return True
    if is_unset and _UNSET_M_FLAG_RX.search(segment) is not None:
        return True
    return False


def _set_cmd_is_untrackable(
    safe_raw: str, masked: str, start: int, limit: int
) -> bool:
    """True when a ``set`` statement sets shell options outside the benign
    error/trace allowlist (such as zsh ``set -o extendedglob``, which acts as
    ``setopt`` and alters later parsing/matching)."""
    spans, _ = _scan_simple_command_token_spans(
        safe_raw, start, limit, allow_line_continuation=True
    )
    if spans is None:
        return True
    idx = 0
    while idx < len(spans):
        s, e = spans[idx]
        raw_tok = safe_raw[s:e]
        masked_tok = masked[s:e]
        if raw_tok == "--":
            return False
        if raw_tok != masked_tok and (raw_tok.startswith(("-", "+")) or "o" in raw_tok):
            return True
        if _SAFE_SET_SHORT_FLAG_RX.fullmatch(raw_tok):
            idx += 1
            continue
        if raw_tok in ("-o", "+o"):
            if idx + 1 >= len(spans):
                return True
            ns, ne = spans[idx + 1]
            opt_raw = safe_raw[ns:ne]
            if opt_raw != masked[ns:ne] or opt_raw not in _SAFE_SET_LONG_OPTS:
                return True
            idx += 2
            continue
        if raw_tok.startswith(("-", "+")) and "o" in raw_tok:
            # Combined flags like `-Eeuo pipefail` or `+eo errexit`.
            if raw_tok.endswith("o") and _SAFE_SET_SHORT_FLAG_RX.fullmatch(raw_tok[:-1]):
                if idx + 1 >= len(spans):
                    return True
                ns, ne = spans[idx + 1]
                opt_raw = safe_raw[ns:ne]
                if opt_raw != masked[ns:ne] or opt_raw not in _SAFE_SET_LONG_OPTS:
                    return True
                idx += 2
                continue
            return True
        if raw_tok.startswith(("-", "+")):
            return True
        idx += 1
    return False


def _statement_ends(
    starts: list[tuple[int, str, int, int]] | tuple[tuple[int, str, int, int], ...],
    safe_limit: int,
) -> list[int]:
    """For each command start in ``starts``, return the offset of the next
    start at the same or outer nesting depth (or ``safe_limit``), in O(N).

    Unlike ``start_offsets[i + 1]``, this skips nested command starts inside
    ``$(...)`` or ``<(...)`` belonging to the same simple command.
    """
    ends = [safe_limit] * len(starts)
    stack: list[int] = []
    for idx, (s_off, _boundary, s_depth, _control) in enumerate(starts):
        while stack and starts[stack[-1]][2] >= s_depth:
            ends[stack.pop()] = s_off
        stack.append(idx)
    return ends


def _is_safe_test_operand(raw_tok: str) -> bool:
    """True when one raw shell word passed as an operand to ``test``/``[``
    (including partially quoted forms such as ``"$D"/fit.py`` or double-quoted
    simple command substitutions such as ``"$(uname)"``) is guaranteed to
    expand to a single non-mutating argv word in bash and zsh (blocking
    unquoted expansions/globs, process substitutions, and multi-arg
    double-quoted expansions such as ``"$@"`` or ``"${arr[@]}"``)."""
    if not raw_tok:
        return False
    if "`" in raw_tok or "<(" in raw_tok or ">(" in raw_tok:
        return False
    i = 0
    n = len(raw_tok)
    while i < n:
        ch = raw_tok[i]
        if ch == "'":
            close = raw_tok.find("'", i + 1)
            if close < 0 or "\n" in raw_tok[i + 1 : close]:
                return False
            i = close + 1
            continue
        if ch == '"':
            j = i + 1
            closed = False
            while j < n:
                c2 = raw_tok[j]
                if c2 == "\\":
                    if j + 1 >= n or raw_tok[j + 1] == "\n":
                        return False
                    j += 2
                    continue
                if c2 == "$":
                    if j + 1 >= n:
                        return False
                    nxt = raw_tok[j + 1]
                    if nxt == "(":
                        # A simple single-line `"$(cmd)"` expands in a subshell
                        # to exactly one double-quoted word; forbid quotes,
                        # nested expansions, backslashes, redirections, pipes,
                        # and command separators so shell quoting stays exact.
                        k = j + 2
                        while k < n and raw_tok[k] != ")":
                            if raw_tok[k] in (
                                '"', "'", "$", "`", "(", "\\",
                                "\n", "#", ";", "&", "|", "<", ">",
                            ):
                                return False
                            k += 1
                        if k >= n:
                            return False
                        j = k + 1
                        continue
                    if nxt == "{":
                        braced_end = _scan_braced_plain_param_end(
                            raw_tok, j + 1, allow_trim=True
                        )
                        if braced_end is None:
                            return False
                        j = braced_end
                        continue
                    if _is_ident_start(nxt):
                        k = j + 2
                        while k < n and _is_ident_char(raw_tok[k]):
                            k += 1
                    elif "0" <= nxt <= "9":
                        k = j + 2
                        while k < n and "0" <= raw_tok[k] <= "9":
                            k += 1
                    elif nxt in _SCALAR_SPECIAL_PARAM_CHARS:
                        k = j + 2
                    else:
                        return False
                    if k < n and raw_tok[k] == "[":
                        return False
                    j = k
                    continue
                if c2 == '"':
                    closed = True
                    j += 1
                    break
                j += 1
            if not closed:
                return False
            i = j
            continue
        if ch in "$`*?[]\\{}()<>":
            return False
        i += 1
    return True


def _first_quoted_or_escaped_keyword_offset(visible: str, masked: str) -> int | None:
    """Return the earliest quote-balanced safe-prefix cutoff where a quoted or
    escaped spelling of a `_VARIABLE_ANY_WORD_RX` keyword appears (such as
    `\\source`, `'eval'`, `ev"al"`, or `"| rs151[T] | for review |"`), or None
    when every `_VARIABLE_ANY_WORD_RX` match in dequoted text already appears
    unquoted at the same span in ``masked``. Linear in ``len(visible)``."""
    deq_chars: list[str] = []
    orig_offsets: list[int] = []
    safe_cuts: list[int] = []
    quote: str | None = None
    q_start = -1
    i = 0
    n = len(visible)
    while i < n:
        ch = visible[i]
        if quote is None:
            if ch == "\\":
                if i + 1 < n:
                    deq_chars.append(visible[i + 1])
                    orig_offsets.append(i + 1)
                    safe_cuts.append(i)
                    i += 2
                    continue
                i += 1
                continue
            if ch == "'":
                quote = "'"
                q_start = i
                i += 1
                continue
            if ch == '"':
                quote = '"'
                q_start = i
                i += 1
                continue
            deq_chars.append(ch)
            orig_offsets.append(i)
            safe_cuts.append(i)
            i += 1
            continue
        if quote == "'":
            if ch == "'":
                quote = None
                q_start = -1
                i += 1
                continue
            deq_chars.append(ch)
            orig_offsets.append(i)
            safe_cuts.append(q_start)
            i += 1
            continue
        # quote == '"'
        if ch == "\\":
            if i + 1 < n:
                deq_chars.append(visible[i + 1])
                orig_offsets.append(i + 1)
                safe_cuts.append(q_start)
                i += 2
                continue
            i += 1
            continue
        if ch == '"':
            quote = None
            q_start = -1
            i += 1
            continue
        deq_chars.append(ch)
        orig_offsets.append(i)
        safe_cuts.append(q_start)
        i += 1
    deq_text = "".join(deq_chars)
    for m in _VARIABLE_ANY_WORD_RX.finditer(deq_text):
        word = m.group()
        orig_start = orig_offsets[m.start()]
        orig_end = orig_offsets[m.end() - 1] + 1
        if orig_end - orig_start != len(word) or masked[orig_start:orig_end] != word:
            return safe_cuts[m.start()]
    return None


def _inspect_test_operand(raw_tok: str) -> tuple[bool, str | None]:
    """Return ``(ok, unquoted_scalar_var)`` for one raw operand to ``test``/``[``.

    - ``(True, None)``: provably expands to a single non-mutating argv word.
    - ``(True, var_name)``: single unquoted ``$IDENT`` / ``${IDENT}`` operand,
      safe ONLY if the caller proves ``var_name`` holds a non-splitting,
      non-globbing literal.
    - ``(False, None)``: unsafe (void variables)."""
    if _is_safe_test_operand(raw_tok):
        return True, None
    m = _UNQUOTED_SCALAR_VAR_RX.fullmatch(raw_tok)
    if m is not None:
        return True, (m.group("b") or m.group("n"))
    return False, None


def _classify_test_clause(clause: list[str]) -> tuple[str, tuple[str, ...]]:
    """Classify one non-compound ``test`` / ``[`` clause."""
    if clause and clause[0] == "!":
        clause = clause[1:]
    if not clause:
        return "unsafe", ()
    check_operands: list[str]
    if len(clause) == 1:
        check_operands = [clause[0]]
    elif len(clause) == 2:
        op, operand = clause
        if op not in _SAFE_TEST_UNARY_OPS:
            return "unsafe", ()
        check_operands = [operand]
    elif len(clause) == 3:
        lhs, op, rhs = clause
        if op in _SAFE_TEST_NUMERIC_OPS:
            if (
                _SAFE_NUMERIC_TEST_OPERAND_RX.fullmatch(lhs) is not None
                and _SAFE_NUMERIC_TEST_OPERAND_RX.fullmatch(rhs) is not None
            ):
                return "safe", ()
            return "unsafe", ()
        if op not in _SAFE_TEST_BINARY_OPS:
            return "unsafe", ()
        check_operands = [lhs, rhs]
    else:
        return "unsafe", ()
    unquoted_vars: list[str] = []
    for operand in check_operands:
        ok, var_name = _inspect_test_operand(operand)
        if not ok:
            return "unsafe", ()
        if var_name is not None:
            unquoted_vars.append(var_name)
    if unquoted_vars:
        return "check_vars", tuple(unquoted_vars)
    return "safe", ()


def _classify_test_cmd(
    dequoted_head: str,
    safe_raw: str,
    cmd_end: int,
    seg_end: int,
    *,
    truncated_at_safe_limit: bool = False,
    safe_limit: int | None = None,
) -> tuple[str, tuple[str, ...]]:
    """Classify a ``test`` / ``[`` command (including compound ``-a`` / ``-o``
    combinations of proven non-mutating clauses) as ``("safe", ())``,
    ``("check_vars", (var_names...))``, or ``("unsafe", ())``."""
    if dequoted_head not in {"test", "["}:
        return "safe", ()
    spans, end_pos = _scan_simple_command_token_spans(
        safe_raw, cmd_end, seg_end, allow_line_continuation=True
    )
    if spans is None:
        return "unsafe", ()
    if truncated_at_safe_limit and safe_limit is not None and end_pos >= safe_limit:
        return "unsafe", ()
    raw_args = [safe_raw[s:e] for s, e in spans]
    if dequoted_head == "[":
        if not raw_args or raw_args[-1] != "]":
            return "unsafe", ()
        raw_args = raw_args[:-1]
    if not raw_args:
        return "safe", ()
    # Split compound expressions on literal `-a` / `-o` connectors (preserving
    # unary `-a <file>` at the start of a clause or immediately after `!`).
    clauses: list[list[str]] = []
    cur: list[str] = []
    for tok in raw_args:
        if tok in ("-a", "-o") and cur and cur != ["!"]:
            clauses.append(cur)
            cur = []
        else:
            cur.append(tok)
    if not cur:
        return "unsafe", ()
    clauses.append(cur)
    all_vars: list[str] = []
    for clause in clauses:
        status, vars_found = _classify_test_clause(clause)
        if status == "unsafe":
            return "unsafe", ()
        all_vars.extend(vars_found)
    if all_vars:
        return "check_vars", tuple(all_vars)
    return "safe", ()


def _is_subscript_evaluating_test_cmd(
    dequoted_head: str,
    safe_raw: str,
    cmd_end: int,
    seg_end: int,
    *,
    truncated_at_safe_limit: bool = False,
    safe_limit: int | None = None,
) -> bool:
    """True unless a ``test`` / ``[`` command matches a narrow allowlist of
    non-mutating file/string tests with provably single-word operands."""
    status, _ = _classify_test_cmd(
        dequoted_head,
        safe_raw,
        cmd_end,
        seg_end,
        truncated_at_safe_limit=truncated_at_safe_limit,
        safe_limit=safe_limit,
    )
    return status != "safe"


def _expand_script_variables(command: str, cwd: Path) -> str:
    """The command with each variable used as an interpreter's script operand
    replaced by the literal it was assigned earlier in the same command, so
    `S=scripts/run.py; python "$S"` is detected as the analysis run that
    `python scripts/run.py` is. Strictly literal, and never a guess:

    - the value is the LAST assignment to the name before the run, and that
      assignment is a plain statement `NAME=literal` (bare, single- or
      double-quoted, optionally `export`ed) with no expansion, substitution,
      glob, tilde or concatenation in it, at the top level;
    - an assignment reached through `&&` counts only for a run in the same
      unbroken `&&` list (the run then implies the assignment happened);
    - any other unquoted mention of the name (`for S in`, `read S`, `unset`,
      `S+=`, a conditional, piped or nested assignment) voids it, as do the
      words listed above for every name;
    - the run itself is at the top level, outside loops and branches (a
      later iteration could see another value);
    - an unquoted `$S` is expanded only when the shell would neither split
      nor glob the value;
    - the result, resolved against the effective cwd the way a literal
      script operand is, is an existing file with the interpreter's script
      suffix.

    Anything else is left as written (and is recorded as before). This is
    independent of `_variable_script_path`, which reads `$P/skills/...` for
    Mycelium's own helpers through the plugin-root pointer. One forward pass
    over the command."""
    if "$" not in command or "=" not in command:
        return command
    # Each entry is (limit, kind, payload):
    # - ("interpreter", (match, suffixes))
    # - ("direct_script", (cmd_pos, cmd_end, tok_raw))
    # - ("dvc", dvc_pos)
    uses: list[tuple[int, str, Any]] = []
    for pattern, group, basename, suffixes in _SCRIPT_VARIABLE_PATTERNS:
        for match in _scan_word_pattern(pattern, command):
            word = _decode_shell_word(match.group(group))
            if word is not None and basename.fullmatch(Path(word).name) is not None:
                uses.append((match.start(), "interpreter", (match, suffixes)))
    has_direct_or_dvc_var = bool(_DIRECT_OR_DVC_VAR_PRECHECK_RX.search(command))
    if not uses and not has_direct_or_dvc_var:
        return command
    without_heredocs = _blank_heredoc_bodies(command)
    if "<<" in command:
        import io_observer

        if io_observer.read_shell(command).uncertain:
            return command  # where a heredoc body ends is in doubt
    nested_off = _first_nested_double_quoted_subst(without_heredocs)
    if nested_off == 0:
        return command
    safe_limit = nested_off if nested_off is not None else len(without_heredocs)
    truncated_at_safe_limit = safe_limit < len(without_heredocs)
    safe_raw = without_heredocs[:safe_limit]
    masked = _unquoted_shell_text(safe_raw)
    visible = _strip_unquoted_shell_comments(safe_raw)
    if masked is None or visible is None:
        return command
    cut: int | None = None
    m_untrack = _VARIABLE_UNTRACKABLE_RX.search(masked)
    if m_untrack is not None:
        cut = m_untrack.start()
    assign_off = _first_assigning_expansion_offset(visible, masked, reject_backtick=True)
    if assign_off is not None:
        cut = assign_off if cut is None else min(cut, assign_off)
    if cut is not None and cut < safe_limit:
        if cut == 0:
            return command
        safe_limit = cut
        truncated_at_safe_limit = True
        safe_raw = without_heredocs[:safe_limit]
        masked = masked[:safe_limit]
        visible = visible[:safe_limit]
    quoted_kw_off = _first_quoted_or_escaped_keyword_offset(visible, masked)
    if quoted_kw_off is not None and quoted_kw_off < safe_limit:
        if quoted_kw_off == 0:
            return command
        safe_limit = quoted_kw_off
        truncated_at_safe_limit = True
        safe_raw = without_heredocs[:safe_limit]
        masked = masked[:safe_limit]
        visible = visible[:safe_limit]
    # Any flag-bearing/non-assignment `export` (e.g. zsh `export "-T" S s` /
    # `export "-L" 9 S`) can attach persistent variable attributes that mutate
    # later assignments, so truncate `safe_limit` there; ordinary
    # `export PATH=.venv/bin:$PATH` only voids earlier variables.
    export_scanned_until = -1
    export_voids: list[int] = []
    for setter in _VARIABLE_SETTER_RX.finditer(masked):
        if setter.group() != "export":
            continue
        if setter.start() < export_scanned_until:
            continue
        status, end_pos = _export_targets_explicit_names(
            safe_raw, masked, setter.end(), safe_limit
        )
        export_scanned_until = max(export_scanned_until, end_pos)
        if status == "untrackable":
            if setter.start() == 0:
                return command
            safe_limit = setter.start()
            truncated_at_safe_limit = True
            safe_raw = without_heredocs[:safe_limit]
            masked = masked[:safe_limit]
            visible = visible[:safe_limit]
            break
        if status == "void":
            export_voids.append(setter.start())
    starts = _shell_command_starts(safe_raw, masked, visible)
    start_offsets = [start[0] for start in starts]
    stmt_ends = _statement_ends(starts, safe_limit)
    heads: dict[int, tuple[str, Any]] = {}
    test_voids: list[int] = []
    test_var_checks: dict[int, tuple[str, ...]] = {}
    for idx_s, (offset, _boundary, s_depth, s_control) in enumerate(starts):
        if s_depth == 0:
            head = _simple_command_head(safe_raw, masked, offset, safe_limit)
            heads[offset] = head
            seg_end = stmt_ends[idx_s]
            if head[0] == "command":
                cmd_pos, cmd_end, tok_raw, _tok_masked, saw_redir, saw_prefix = head[1]
                dequoted_head = _SHELL_QUOTING_RX.sub("", tok_raw.replace("\\\n", ""))
                if dequoted_head == "set" and _set_cmd_is_untrackable(
                    safe_raw, masked, cmd_end, seg_end
                ):
                    if offset == 0:
                        return command
                    safe_limit = offset
                    truncated_at_safe_limit = True
                    safe_raw = without_heredocs[:safe_limit]
                    masked = masked[:safe_limit]
                    visible = visible[:safe_limit]
                    starts = starts[:idx_s]
                    start_offsets = start_offsets[:idx_s]
                    stmt_ends = _statement_ends(starts, safe_limit)
                    break
                t_status, t_vars = _classify_test_cmd(
                    dequoted_head,
                    safe_raw,
                    cmd_end,
                    seg_end,
                    truncated_at_safe_limit=truncated_at_safe_limit,
                    safe_limit=safe_limit,
                )
                if t_status == "unsafe":
                    test_voids.append(offset)
                elif t_status == "check_vars":
                    test_var_checks[offset] = t_vars
            if s_control == 0 and head[0] == "command":
                cmd_pos, cmd_end, tok_raw, _tok_masked, saw_redir, saw_prefix = head[1]
                if (
                    not saw_redir
                    and not saw_prefix
                    and _DIRECT_SCRIPT_VAR_WORD_RX.match(tok_raw)
                ):
                    uses.append((cmd_pos, "direct_script", (cmd_pos, cmd_end, tok_raw)))
                elif "dvc" in command:
                    decoded_head = _decode_shell_word(tok_raw)
                    head_name = Path(decoded_head).name if decoded_head else ""
                    if (
                        head_name == "dvc"
                        and masked[cmd_pos] == command[cmd_pos]
                        and visible[cmd_pos] == command[cmd_pos]
                    ):
                        uses.append((cmd_pos, "dvc", cmd_pos))
                    elif head_name in _EXECUTION_WRAPPERS:
                        w_spans, _w_end = _scan_simple_command_token_spans(
                            safe_raw, cmd_pos, safe_limit
                        )
                        if w_spans:
                            for w_start, w_end in w_spans[1:]:
                                w_raw = safe_raw[w_start:w_end]
                                if _PREFIX_ASSIGNMENT_OR_APPEND_RX.match(w_raw):
                                    continue
                                w_dec = _decode_shell_word(w_raw)
                                if (
                                    w_dec is not None
                                    and Path(w_dec).name == "dvc"
                                    and masked[w_start] == command[w_start]
                                    and visible[w_start] == command[w_start]
                                ):
                                    uses.append((w_start, "dvc", w_start))
                                    break
    if not uses:
        return command
    mentions = [(m.start(1), m.group(1)) for m in _VAR_MENTION_RX.finditer(masked)]
    void_all = [m.start() for m in _VARIABLE_VOID_ALL_RX.finditer(masked)]
    void_all.extend(v for v in export_voids if v < safe_limit)
    void_all.extend(test_voids)
    for setter in _VARIABLE_SETTER_RX.finditer(masked):
        word = setter.group()
        if word == "export":
            continue
        cur_idx = bisect.bisect_right(start_offsets, setter.start()) - 1
        end = stmt_ends[cur_idx] if cur_idx >= 0 else safe_limit
        segment = safe_raw[setter.start():end]
        if _setter_segment_is_unsafe(
            segment, masked[setter.start():end], is_unset=(word == "unset")
        ):
            void_all.append(setter.start())
    void_all.sort()
    uses.sort(key=lambda use: use[0])

    values: dict[str, str | None] = {}
    chained: set[str] = set()  # names set after `&&`: good within that list only
    consumed = -1  # the offset of the name a modeled assignment just set
    start_index = mention_index = void_index = 0
    control = 0
    depth_cursor = 0
    live_parens = 0
    live_backtick = False

    def nesting_depth_at(limit: int) -> int:
        nonlocal depth_cursor, live_parens, live_backtick
        bound = min(limit, len(masked))
        while depth_cursor < bound:
            ch = masked[depth_cursor]
            if ch == "(":
                live_parens += 1
            elif ch == ")":
                live_parens = max(0, live_parens - 1)
            elif ch == "`":
                live_backtick = not live_backtick
            depth_cursor += 1
        return live_parens + int(live_backtick)

    def forget(limit: int) -> None:
        nonlocal mention_index, void_index
        while void_index < len(void_all) and void_all[void_index] <= limit:
            void_index += 1
            values.clear()
            chained.clear()
        while mention_index < len(mentions) and mentions[mention_index][0] < limit:
            position, name = mentions[mention_index]
            mention_index += 1
            if position != consumed:
                values[name] = None

    out: list[str] = []
    last = 0
    poisoned_computed = False
    for limit, kind, payload in uses:
        if poisoned_computed or limit >= safe_limit:
            continue
        defer_clear = False
        while start_index < len(starts) and starts[start_index][0] <= limit:
            offset, boundary, s_depth, s_control = starts[start_index]
            start_index += 1
            if s_depth == 0:
                control = s_control
            forget(offset)
            if s_depth == 0 and boundary != "&&":
                for name in chained:
                    values[name] = None
                chained.clear()
            assignment = _VAR_ASSIGNMENT_AT_RX.match(safe_raw, offset)
            if assignment is not None:
                name = assignment.group(1)
                value, in_list = None, False
                if boundary in ("^", ";", "\n", "&&") and s_depth == 0 and s_control == 0:
                    value, in_list = _literal_statement(safe_raw, assignment.end())
                values[name] = value
                chained.discard(name)
                if value is not None and (in_list or boundary == "&&"):
                    chained.add(name)
                consumed = assignment.start(1)
                if value is not None:
                    continue
            if s_depth > 0:
                if assignment is None and (
                    safe_raw[offset] in _COMPUTED_WORD_START
                    or re.match(r"[0-9]+[<>]", safe_raw[offset:offset + 12])
                ):
                    values.clear()
                    chained.clear()
                continue
            head_kind, head_info = heads.get(offset, ("unsafe", None))
            if head_kind in ("assignments_only", "export"):
                continue
            if head_kind == "unsafe":
                values.clear()
                chained.clear()
                continue
            cmd_pos, _cmd_end, tok_raw, _tok_masked, saw_redir, _saw_prefix = head_info
            req_vars = test_var_checks.get(offset)
            if req_vars is not None:
                if any(
                    (val := values.get(v)) is None
                    or v in _SHELL_SET_NAMES
                    or v.startswith("BASH")
                    or _UNQUOTED_EXPANSION_UNSAFE_RX.search(val) is not None
                    for v in req_vars
                ):
                    values.clear()
                    chained.clear()
            is_computed_cmd = (
                saw_redir
                or tok_raw[0] in _COMPUTED_WORD_START
                or any(ch in tok_raw for ch in "$`{<>")
            )
            if is_computed_cmd:
                if kind == "direct_script" and limit == cmd_pos:
                    defer_clear = True
                else:
                    values.clear()
                    chained.clear()
                    if any(ch in tok_raw for ch in "$`{<>"):
                        poisoned_computed = True
                        break
        if poisoned_computed:
            break
        forget(limit)
        depth = nesting_depth_at(limit)
        if kind == "direct_script":
            cmd_pos, cmd_end, tok_raw = payload
            expanded_direct = False
            if (
                not depth
                and not control
                and cmd_pos >= last
                and cmd_end <= safe_limit
                and not (truncated_at_safe_limit and cmd_end >= safe_limit)
                and (
                    cmd_end == len(without_heredocs)
                    or without_heredocs[cmd_end] in " \t;\n&|)<>"
                )
            ):
                parsed = _parse_var_word(tok_raw, allow_colon=False)
                if parsed is not None:
                    name, rest_part, is_quoted = parsed
                    value = values.get(name)
                    if (
                        value is not None
                        and name not in _SHELL_SET_NAMES
                        and not name.startswith("BASH")
                        and (is_quoted or not _UNQUOTED_EXPANSION_UNSAFE_RX.search(value))
                    ):
                        operand = value + rest_part
                        if (
                            not operand.startswith("-")
                            and "\0" not in operand
                            and "/" in operand
                            and operand.endswith((".sh", ".bash"))
                        ):
                            effective_cwd = _command_effective_cwd(safe_raw, cmd_pos, cwd)
                            if effective_cwd is not None:
                                script = Path(operand)
                                resolved_ok = True
                                if not script.is_absolute():
                                    if _effective_cwd_unknown(safe_raw, cmd_pos, cwd):
                                        resolved_ok = False
                                    else:
                                        script = effective_cwd / script
                                if resolved_ok:
                                    try:
                                        if script.is_file():
                                            rewritten = (
                                                "./" + operand
                                                if not Path(operand).is_absolute()
                                                and _PREFIX_ASSIGNMENT_OR_APPEND_RX.match(operand)
                                                else operand
                                            )
                                            out.append(command[last:cmd_pos])
                                            out.append(shlex.quote(rewritten))
                                            last = cmd_end
                                            expanded_direct = True
                                    except (OSError, ValueError):
                                        pass
            if defer_clear and not expanded_direct:
                values.clear()
                chained.clear()
                poisoned_computed = True
            continue
        if kind == "dvc":
            if depth or control or limit < last:
                continue
            replacements = _resolve_dvc_var_replacements(
                limit,
                command,
                safe_raw,
                masked,
                safe_limit,
                truncated_at_safe_limit,
                cwd,
                values,
            )
            for rep_start, rep_end, rep_text in replacements:
                if rep_start >= last and rep_end <= safe_limit:
                    out.append(command[last:rep_start])
                    out.append(rep_text)
                    last = rep_end
            continue
        match, suffixes = payload
        if match.end("var_word") > safe_limit:
            continue
        if depth or control or match.start("var_word") < last:
            continue
        if masked[limit] != command[limit] or visible[limit] != command[limit]:
            continue  # the interpreter word is quoted, commented or heredoc text
        before_operand = command[limit:match.start("var_word")]
        if "\n" in before_operand:
            continue  # a newline ended the interpreter's command
        if "$" in before_operand or "`" in before_operand:
            continue  # a word that may expand to nothing shifts the operand
        quoted = match.group("qb") or match.group("qn") or match.group("qpb") or match.group("qpn")
        name = quoted or match.group("b") or match.group("n")
        value = values.get(name)
        if value is None or name in _SHELL_SET_NAMES or name.startswith("BASH"):
            continue
        if not quoted and _UNQUOTED_EXPANSION_UNSAFE_RX.search(value):
            continue
        operand = value + (
            match.group("qrest") or match.group("qprest") or match.group("rest") or ""
        )
        if operand.startswith("-") or "\0" in operand or not operand.endswith(suffixes):
            continue
        script = Path(operand)
        if not script.is_absolute():
            effective_cwd = _command_effective_cwd(safe_raw, limit, cwd)
            if effective_cwd is None or _effective_cwd_unknown(safe_raw, limit, cwd):
                continue
            script = effective_cwd / script
        try:
            if not script.is_file():
                continue
        except (OSError, ValueError):
            continue
        out.append(command[last:match.start("var_word")])
        out.append(shlex.quote(operand))
        last = match.end("var_word")
    if not out:
        return command
    out.append(command[last:])
    return "".join(out)


_ROOT_VAR_RAW_WORD_RX = re.compile(
    r"""(?:"\$(?:\{(?P<qb>[A-Za-z_][A-Za-z0-9_]*)\}|(?P<qn>[A-Za-z_][A-Za-z0-9_]*))(?P<qrest>/[^"$`\\\x00]*)"$"""
    r"""|"\$(?:\{(?P<qpb>[A-Za-z_][A-Za-z0-9_]*)\}|(?P<qpn>[A-Za-z_][A-Za-z0-9_]*))"(?P<qprest>/[^\s;&|$'"`\\<>()\x00]*)$"""
    r"""|\$(?:\{(?P<b>[A-Za-z_][A-Za-z0-9_]*)\}|(?P<n>[A-Za-z_][A-Za-z0-9_]*))(?P<rest>/[^\s;&|$'"`\\<>()\x00]*)$)"""
)


def _split_raw_var_script_word(path_word: str) -> tuple[str, str, str] | None:
    """Parse ``(var_name, rest, expansion_mode)`` directly from the raw shell
    script word before ``shlex.split`` can merge adjacent quoted components
    (so ``"$S"'_evil/setup_workflow.py'`` cannot splice into ``$S_evil``)."""
    m = _ROOT_VAR_RAW_WORD_RX.match(path_word)
    if m is None:
        return None
    if m.group("qb") or m.group("qn"):
        return (m.group("qb") or m.group("qn"), m.group("qrest"), "quoted")
    if m.group("qpb") or m.group("qpn"):
        return (m.group("qpb") or m.group("qpn"), m.group("qprest"), "quoted")
    return (m.group("b") or m.group("n"), m.group("rest"), "unquoted")


def _first_nested_double_quoted_subst(text: str) -> int | None:
    """Return the offset of the opening ``"`` of the first double-quoted string
    in ``text`` that contains a ``$(...)`` embedding ``"``, ``$``, ````` , ``(``,
    or an unclosed ``)``.

    Everything strictly before that offset has reliable quote polarity under
    ``_unquoted_shell_text``; anything at or after it is refused by variable
    resolvers rather than failing the whole command.
    """
    quote: str | None = None
    dq_start = -1
    at_word_start = True
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if quote is None:
            if ch == "\\" and i + 1 < n:
                if text[i + 1] != "\n":
                    at_word_start = False
                i += 2
                continue
            if ch == "#" and at_word_start:
                while i < n and text[i] != "\n":
                    i += 1
                at_word_start = True
                continue
            if ch == "'":
                quote = "'"
                at_word_start = False
            elif ch == '"':
                quote = '"'
                dq_start = i
                at_word_start = False
            else:
                at_word_start = ch.isspace() or ch in ";|&()"
        elif quote == "'":
            if ch == "'":
                quote = None
        else:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                quote = None
            elif ch == "$" and i + 1 < n and text[i + 1] == "(":
                j = i + 2
                while j < n and text[j] != ")":
                    if text[j] == "'":
                        close_sq = text.find("'", j + 1)
                        if close_sq < 0:
                            return dq_start
                        sq_body = text[j + 1 : close_sq]
                        if '"' in sq_body or ")" in sq_body or "\n" in sq_body:
                            return dq_start
                        j = close_sq + 1
                        continue
                    if text[j] in ('"', "$", "`", "(", "\n", "#", ";"):
                        return dq_start
                    if text[j] == "\\":
                        if j + 1 >= n or text[j + 1] == "\n":
                            return dq_start
                        j += 2
                        continue
                    j += 1
                if j >= n:
                    return dq_start
                if re.search(r"(?<![A-Za-z0-9_])case(?![A-Za-z0-9_])", text[i + 2 : j]):
                    return dq_start
                i = j
        i += 1
    return None


def _inspect_root_var_command_start(
    safe_raw: str,
    masked: str,
    s_off: int,
    seg_end: int,
    *,
    truncated_at_safe_limit: bool = False,
    safe_limit: int | None = None,
) -> str:
    """Classify the command word at simple-command start ``s_off``.

    Returns ``"untrackable"`` when the command word (even quoted/escaped or
    after redirections/prefix assignments/`builtin`/`command`/`time`) is a
    shell declaration or control keyword, ``"void"`` when it can mutate
    arbitrary shell variables (`eval`, `source`, `.`, `exec`, `alias`, `trap`,
    computed command word, leading redirection, or quoted/expanded
    `export`/`unset`/`set`/`test`/`[`), and ``"ok"`` for ordinary commands
    whose arguments (such as `--target-dir .` or `--title "Preserve source
    files"`) cannot mutate shell variables.
    """
    seg = safe_raw[s_off:seg_end]
    pos = 0
    n = len(seg)
    saw_assign = False
    saw_leading_redir = False
    saw_void_prefix = False
    try:
        while pos < n:
            while pos < n and seg[pos] in " \t":
                pos += 1
            if (
                pos >= n
                or seg[pos] in ";\n|)#"
                or (seg[pos] == "&" and not seg.startswith("&>", pos))
            ):
                break
            op = None if seg.startswith(("<(", ">("), pos) else _REDIRECTION_OPERATOR_RX.match(seg, pos)
            if op is not None:
                if seg[op.end() : op.end() + 1] == "!":
                    return "untrackable"
                saw_leading_redir = True
                pos = op.end()
                while pos < n and seg[pos] in " \t":
                    pos += 1
                if op.group("op") in {"<<", "<<-"} and seg[pos : pos + 1] in {"'", '"'}:
                    end = _quoted_delimiter_end(seg, pos)
                else:
                    end = _shell_word_end(seg, pos)
                if end is None or "\\\n" in seg[pos:end]:
                    return "untrackable"
                pos = end
                continue
            end = _shell_word_end(seg, pos)
            if end is None or "\\\n" in seg[pos:end]:
                return "untrackable"
            raw_tok = seg[pos:end]
            tok_masked = masked[s_off + pos : s_off + end]
            pos = end
            assign = _PREFIX_ASSIGNMENT_OR_APPEND_RX.match(tok_masked)
            if assign is not None and raw_tok[: assign.end()] == tok_masked[: assign.end()]:
                saw_assign = True
                continue
            dequoted = _SHELL_QUOTING_RX.sub("", raw_tok.replace("\\\n", ""))
            if not dequoted or dequoted in _VARIABLE_UNTRACKABLE_WORDS_SET:
                return "untrackable"
            if dequoted in _SHELL_PREFIX_WORDS_SET:
                if dequoted in {"builtin", "command"}:
                    saw_void_prefix = True
                    while pos < n:
                        while pos < n and seg[pos] in " \t":
                            pos += 1
                        if (
                            pos >= n
                            or seg[pos] in ";\n|)#"
                            or (seg[pos] == "&" and not seg.startswith("&>", pos))
                        ):
                            break
                        f_end = _shell_word_end(seg, pos)
                        if f_end is None or "\\\n" in seg[pos:f_end]:
                            return "untrackable"
                        f_deq = _SHELL_QUOTING_RX.sub("", seg[pos:f_end].replace("\\\n", ""))
                        if f_deq == "--":
                            pos = f_end
                            break
                        if f_deq.startswith("-"):
                            pos = f_end
                            continue
                        break
                elif dequoted == "time":
                    while pos < n:
                        while pos < n and seg[pos] in " \t":
                            pos += 1
                        if (
                            pos >= n
                            or seg[pos] in ";\n|)#"
                            or (seg[pos] == "&" and not seg.startswith("&>", pos))
                        ):
                            break
                        f_end = _shell_word_end(seg, pos)
                        if f_end is None or "\\\n" in seg[pos:f_end]:
                            return "untrackable"
                        f_deq = _SHELL_QUOTING_RX.sub("", seg[pos:f_end].replace("\\\n", ""))
                        if f_deq == "--":
                            pos = f_end
                            break
                        if f_deq == "-p":
                            pos = f_end
                            continue
                        break
                continue
            if any(ch in raw_tok for ch in "$`{<>"):
                if (
                    not saw_leading_redir
                    and not saw_void_prefix
                    and not any(ch in raw_tok for ch in "`<>")
                ):
                    return "untrackable_after"
                return "untrackable"
            if dequoted in _ROOT_VOID_ALL_WORDS_SET:
                return "void"
            if dequoted in _VARIABLE_SETTER_WORDS_SET:
                if dequoted == "export":
                    if (
                        raw_tok == "export"
                        and not saw_assign
                        and not saw_leading_redir
                        and not saw_void_prefix
                    ):
                        status, _ = _export_targets_explicit_names(
                            safe_raw, masked, s_off + pos, seg_end
                        )
                        return status
                    return "untrackable"
                if dequoted == "set":
                    if raw_tok != "set" or _set_cmd_is_untrackable(
                        safe_raw, masked, s_off + pos, seg_end
                    ):
                        return "untrackable"
                if _setter_segment_is_unsafe(
                    seg, masked[s_off:seg_end], is_unset=(dequoted == "unset")
                ):
                    return "void"
                return "void" if (saw_leading_redir or saw_void_prefix) else "ok"
            if _is_subscript_evaluating_test_cmd(
                dequoted,
                safe_raw,
                s_off + pos,
                seg_end,
                truncated_at_safe_limit=truncated_at_safe_limit,
                safe_limit=safe_limit,
            ):
                return "void"
            return "void" if (saw_leading_redir or saw_void_prefix) else "ok"
    except RecursionError:
        return "untrackable"
    return "void" if (saw_leading_redir or saw_void_prefix) else "ok"


def _has_parent_traversal(part: str) -> bool:
    return bool(part) and ".." in Path(part).parts


@functools.lru_cache(maxsize=4)
def _root_var_command_context(
    command: str,
) -> tuple[
    str,
    str,
    int,
    bool,
    tuple[tuple[int, str, int, int], ...],
    tuple[int, ...],
    dict[str, tuple[int, ...]],
    tuple[int, ...],
    dict[str, tuple[tuple[int, str, int, int, re.Match[str], bool], ...]],
] | None:
    """Cached per-command shell parse for ``_variable_script_path``.

    Applies the same safety gates as ``_expand_script_variables`` scoped to the
    prefix before any nested double-quoted substitution, checks untrackable and
    void-all builtins strictly at shell command-start positions (so ordinary
    helper arguments like ``--target-dir .`` or ``--title "Preserve source files"``
    never void helper variables), and pre-indexes assignments, mentions, and
    void-all sites so repeated calls stay O(log N) per call.
    """
    without_heredocs = _blank_heredoc_bodies(command)
    if "<<" in command:
        import io_observer

        if io_observer.read_shell(command).uncertain:
            return None
    nested_off = _first_nested_double_quoted_subst(without_heredocs)
    if nested_off == 0:
        return None
    safe_limit = nested_off if nested_off is not None else len(without_heredocs)
    truncated_at_safe_limit = safe_limit < len(without_heredocs)
    safe_raw = without_heredocs[:safe_limit]
    masked = _unquoted_shell_text(safe_raw)
    visible = _strip_unquoted_shell_comments(safe_raw)
    if masked is None or visible is None:
        return None
    cut: int | None = None
    m_struct = _VARIABLE_UNTRACKABLE_STRUCT_RX.search(masked)
    if m_struct is not None:
        cut = m_struct.start()
    assign_off = _first_assigning_expansion_offset(visible, masked, reject_backtick=True)
    if assign_off is not None:
        cut = assign_off if cut is None else min(cut, assign_off)
    if cut is not None and cut < safe_limit:
        if cut == 0:
            return None
        safe_limit = cut
        truncated_at_safe_limit = True
        safe_raw = without_heredocs[:safe_limit]
        masked = masked[:safe_limit]
        visible = visible[:safe_limit]

    starts = tuple(_shell_command_starts(safe_raw, masked, visible))
    start_offsets = tuple(s[0] for s in starts)
    stmt_ends = _statement_ends(starts, safe_limit)

    assignments_map: dict[str, list[tuple[int, str, int, int, re.Match[str], bool]]] = {}
    void_all: list[int] = []
    for idx, (s_off, s_boundary, s_depth, s_control) in enumerate(starts):
        seg_end = stmt_ends[idx]
        m = _ROOT_ASSIGNMENT_AT_RX.match(safe_raw, s_off)
        if m is not None:
            end_m = _LITERAL_STATEMENT_END_RX.match(visible, m.end())
            if end_m is not None:
                export_safe = True
                if m.start("name") > s_off:
                    exp_status, _ = _export_targets_explicit_names(
                        safe_raw, masked, s_off + len("export"), seg_end
                    )
                    export_safe = exp_status == "ok"
                if export_safe:
                    assignments_map.setdefault(m.group("name"), []).append(
                        (s_off, s_boundary, s_depth, s_control, m, end_m.group().endswith("&&"))
                    )
                    continue
        verdict = _inspect_root_var_command_start(
            safe_raw,
            masked,
            s_off,
            seg_end,
            truncated_at_safe_limit=truncated_at_safe_limit,
            safe_limit=safe_limit,
        )
        if verdict == "untrackable":
            if s_off == 0:
                return None
            safe_limit = s_off
            truncated_at_safe_limit = True
            safe_raw = without_heredocs[:safe_limit]
            masked = masked[:safe_limit]
            starts = starts[:idx]
            start_offsets = start_offsets[:idx]
            break
        if verdict == "untrackable_after":
            # A variable-expanded command word (e.g. `$PY "$R/lineage_index.py"`)
            # cannot mutate shell variables until after its own argv words are
            # expanded, so keep variables valid within `[s_off, seg_end)` and
            # truncate strictly at the statement boundary `seg_end`.
            if seg_end < safe_limit:
                safe_limit = seg_end
                truncated_at_safe_limit = True
                safe_raw = without_heredocs[:safe_limit]
                masked = masked[:safe_limit]
                starts = starts[: idx + 1]
                start_offsets = start_offsets[: idx + 1]
            break
        if verdict == "void":
            void_all.append(s_off)
    void_all.sort()

    mentions_map: dict[str, list[int]] = {}
    for m in _VAR_MENTION_RX.finditer(masked):
        mentions_map.setdefault(m.group(1), []).append(m.start(1))

    return (
        safe_raw,
        masked,
        safe_limit,
        truncated_at_safe_limit,
        starts,
        start_offsets,
        {k: tuple(v) for k, v in mentions_map.items()},
        tuple(void_all),
        {k: tuple(v) for k, v in assignments_map.items()},
    )


def _variable_script_path(
    command: str,
    offset: int,
    raw_path: str,
    cwd: Path | None,
    *,
    command_cwd: Path | None = None,
    raw_word: str | None = None,
    operand_end: int | None = None,
) -> Path | None:
    """`$S/helper.py` resolved through bounded same-command assignments
    (`P=$(cat .mycelium/plugin-root)`, literal absolute paths, or up to
    `_MAX_ROOT_VAR_HOPS` variable-to-variable hops like
    `S="$P/skills/core/scripts"`).

    Returns None for anything outside that grammar, any unmodeled later
    reassignment/mutation, any path traversal (`..`), or any cycle. Used
    only to recognize verified Mycelium helpers, never to infer analysis I/O
    (a literal variable naming an analysis script is expanded up front by
    `_expand_script_variables`)."""
    if "=" not in command[:offset]:
        return None
    expansion_mode: str | None = None
    if raw_word is not None:
        parsed = _split_raw_var_script_word(raw_word)
        if parsed is None:
            return None
        name, rest, expansion_mode = parsed
    else:
        match = re.fullmatch(
            r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))(/.*)",
            raw_path,
        )
        if match is None:
            return None
        name = match.group(1) or match.group(2)
        rest = match.group(3)
    if "\0" in rest or _has_parent_traversal(rest):
        return None
    ctx = _root_var_command_context(command)
    if ctx is None:
        return None
    (
        safe_raw,
        masked,
        safe_limit,
        truncated_at_safe_limit,
        starts,
        start_offsets,
        mentions_by_name,
        void_all,
        assignments_by_name,
    ) = ctx
    end_limit = operand_end if operand_end is not None else offset
    if end_limit > safe_limit or (truncated_at_safe_limit and end_limit >= safe_limit):
        return None

    def _resolve_var(
        var_name: str,
        limit: int,
        visited: frozenset[str],
        hops: int,
    ) -> str | None:
        if (
            hops > _MAX_ROOT_VAR_HOPS
            or var_name in visited
            or var_name in _SHELL_SET_NAMES
            or var_name.startswith("BASH")
        ):
            return None
        candidates = assignments_by_name.get(var_name)
        if not candidates:
            return None
        # Last modeled assignment strictly before `limit`.
        idx = bisect.bisect_left([c[0] for c in candidates], limit) - 1
        if idx < 0:
            return None
        a_off, a_boundary, a_depth, a_control, assignment, a_ended_and = candidates[idx]
        if a_control != 0 or a_boundary not in ("^", ";", "\n", "&&", "("):
            return None
        a_end = assignment.end()
        if a_depth > 0:
            depth_now = a_depth
            for ch in masked[a_end:limit]:
                if ch == "(":
                    depth_now += 1
                elif ch == ")":
                    depth_now -= 1
                    if depth_now < a_depth:
                        return None
        use_cmd_start = _simple_command_start(safe_raw, limit)
        if a_boundary == "&&" or a_ended_and:
            s_idx = bisect.bisect_right(start_offsets, a_off)
            while s_idx < len(starts) and starts[s_idx][0] <= limit:
                _so, s_boundary, s_depth, _sc = starts[s_idx]
                if s_depth == a_depth and s_boundary != "&&":
                    return None
                s_idx += 1
        var_mentions = mentions_by_name.get(var_name, ())
        m_idx = bisect.bisect_left(var_mentions, a_end)
        if m_idx < len(var_mentions) and var_mentions[m_idx] < limit:
            return None
        v_idx = bisect.bisect_left(void_all, a_end)
        if v_idx < len(void_all) and void_all[v_idx] < use_cmd_start:
            return None

        literal = (
            assignment.group("literal_sq")
            or assignment.group("literal_dq")
            or assignment.group("literal")
        )
        ref_name = (
            assignment.group("ref_qb")
            or assignment.group("ref_qn")
            or assignment.group("ref_b")
            or assignment.group("ref_n")
        )
        if literal is not None:
            if "\0" in literal or _has_parent_traversal(literal):
                return None
            value: str | None = literal
        elif ref_name is not None:
            ref_suffix = (
                (assignment.group("ref_suffix_q") or "")
                + (assignment.group("ref_suffix_after") or "")
                + (assignment.group("ref_suffix") or "")
            )
            if "\0" in ref_suffix or _has_parent_traversal(ref_suffix):
                return None
            ref_val = _resolve_var(
                ref_name, a_off, visited | {var_name}, hops + 1
            )
            value = (ref_val + ref_suffix) if ref_val else None
        else:
            reader_raw = assignment.group("reader_q") or assignment.group("reader") or "cat"
            reader = "cat" if reader_raw == "cat" else "sed"
            suffix = (
                (assignment.group("suffix_q") or "")
                + (assignment.group("suffix_after") or "")
                + (assignment.group("suffix") or "")
            )
            if "\0" in suffix or _has_parent_traversal(suffix):
                return None
            up = assignment.group("up_q") or assignment.group("up") or ""
            assign_cwd = cwd
            if command_cwd is not None:
                eff_cwd, prefix_modeled = _effective_cwd_state(safe_raw, a_off, command_cwd)
                if not prefix_modeled or _effective_cwd_unknown(safe_raw, a_off, command_cwd):
                    return None
                assign_cwd = _command_effective_cwd(safe_raw, a_off, command_cwd)
                if assign_cwd is None:
                    return None
            if assign_cwd is None:
                return None
            try:
                real_cwd = Path(os.path.realpath(assign_cwd))
            except (OSError, ValueError):
                return None
            base = (
                Path(os.path.normpath(os.path.join(str(real_cwd), up)))
                if up
                else real_cwd
            )
            pointer = _pointer_expansion_value(base, reader)
            value = (pointer + suffix) if pointer else None
        if not value or not value.startswith("/") or "\0" in value:
            return None
        return value

    value = _resolve_var(name, offset, frozenset(), 1)
    if value is None:
        return None
    if expansion_mode == "unquoted" and _UNQUOTED_EXPANSION_UNSAFE_RX.search(value):
        return None
    try:
        return Path(os.path.realpath(value + rest))
    except (OSError, ValueError):
        return None


IGNORED_SCRIPT_BASENAMES = {"setup.py"}
ANALYSIS_PATTERNS = (
    RX_PYTHON_C,
    RX_PYTHON_M,
    RX_PYTHON_SCRIPT_PATH,
    RX_R_E,
    RX_RSCRIPT_E,
    RX_R_SCRIPT_PATH,
    RX_R_FILE_PATH,
    RX_R_CMD_BATCH_PATH,
    RX_JUPYTER_SCRIPT_PATH,
)

# --- Linear-time candidate scanning ---
# Every analysis and runner pattern has the shape
#   (?<![A-Za-z0-9_.-]) (?P<exe> COMPONENT* ENDING (?=boundary)) TAIL
# A quoted component can span whitespace, so from a start inside a run of
# quoted words (`"$x" "$x" ...`) the leading COMPONENT* reaches the end of the
# run, and `finditer` repeats that walk from every start: quadratic, and
# 5,000 such words took ~58 s inside a hook that runs on every shell command.
# `_scan_word_pattern` yields exactly what `finditer` yields but skips starts
# that provably cannot match. If an attempt at `i` (lookbehind satisfied)
# fails, an attempt at any later component boundary `j` of a parse from `i`
# fails too: every word `j` can form, prefixed by the components between `i`
# and `j`, is a word `i` can form, and TAIL does not depend on the start.
_WORD_LOOKBEHIND = "(?<![A-Za-z0-9_.-])(?P<"
_LOOKBEHIND_BLOCKED = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_.-"
)
_WORD_COMPONENT_RX = {
    False: re.compile(_SHELL_WORD_COMPONENT),
    True: re.compile(_SHELL_WORD_COMPONENT, re.DOTALL),
}


@functools.lru_cache(maxsize=4)
def _double_quote_closes(text: str, dotall: bool) -> tuple[int, ...]:
    """``closes[j]``: the quote closing a ``"`` component whose body starts at j.

    Mirrors ``_SHELL_DOUBLE_QUOTED_COMPONENT``: a backslash pairs with the next
    character (not a newline unless DOTALL), and -1 means unterminated.
    """
    n = len(text)
    closes = [-1] * (n + 2)
    for j in range(n - 1, -1, -1):
        char = text[j]
        if char == '"':
            closes[j] = j
        elif char == "\\":
            if j + 1 < n and (dotall or text[j + 1] != "\n"):
                closes[j] = closes[j + 2]
        else:
            closes[j] = closes[j + 1]
    return tuple(closes)


def _scan_word_pattern(pattern: re.Pattern, text: str) -> Iterator[re.Match[str]]:
    """Yield ``pattern.finditer(text)``'s matches without its quadratic retries.

    Only for patterns built as ``_WORD_LOOKBEHIND`` + a
    ``_shell_word_ending_pattern`` word (see the block comment above).
    """
    n = len(text)
    dotall = bool(pattern.flags & re.DOTALL)
    component = _WORD_COMPONENT_RX[dotall]
    dead = bytearray(n + 1)
    # A start at `"` whose component closes at a quote where an earlier,
    # failed `"` start also closed can only form a subset of that start's
    # words: its body is a suffix of the earlier body on the same parse.
    dead_closes: set[int] = set()
    pos = 0
    while pos <= n:
        if dead[pos] or (pos and text[pos - 1] in _LOOKBEHIND_BLOCKED):
            pos += 1
            continue
        close = -1
        if pos < n and text[pos] == '"':
            close = _double_quote_closes(text, dotall)[pos + 1]
            if close < 0 or close in dead_closes:
                # An unterminated `"` starts no component, and no ending
                # alternative begins with one.
                pos += 1
                continue
        match = pattern.match(text, pos)
        if match is not None:
            yield match
            pos = match.end() if match.end() > pos else pos + 1
            continue
        if close >= 0:
            dead_closes.add(close)
        cursor = pos
        while not dead[cursor]:
            dead[cursor] = 1
            step = component.match(text, cursor)
            if step is None:
                break
            cursor = step.end()
        pos += 1


_PATTERN_EXECUTABLES = {
    RX_PYTHON_C: ("python_exe", re.compile(_PYTHON_EXE_NAME)),
    RX_PYTHON_M: ("python_exe", re.compile(_PYTHON_EXE_NAME)),
    RX_PYTHON_SCRIPT_PATH: ("python_exe", re.compile(_PYTHON_EXE_NAME)),
    RX_R_E: ("r_exe", re.compile(r"R")),
    RX_RSCRIPT_E: ("rscript_exe", re.compile(r"Rscript")),
    RX_R_SCRIPT_PATH: ("rscript_exe", re.compile(r"Rscript")),
    RX_R_FILE_PATH: ("r_exe", re.compile(r"R")),
    RX_R_CMD_BATCH_PATH: ("r_exe", re.compile(r"R")),
    RX_JUPYTER_SCRIPT_PATH: ("jupyter_exe", re.compile(r"jupyter")),
}


def _decode_shell_word(raw: str) -> str | None:
    """Decode exactly one POSIX shell word, failing closed on malformed input."""
    try:
        words = shlex.split(raw, comments=False, posix=True)
    except ValueError:
        return None
    return words[0] if len(words) == 1 else None


def _match_has_expected_executable(match: re.Match[str], pattern: re.Pattern) -> bool:
    """Validate a permissive raw shell-word candidate after quote decoding."""
    group, basename_pattern = _PATTERN_EXECUTABLES[pattern]
    word = _decode_shell_word(match.group(group))
    return word is not None and basename_pattern.fullmatch(Path(word).name) is not None

# The hook receives a shell command string and one overall exit status, not an
# execution trace. AND/OR lists can be reasoned about conservatively, and
# closed top-level heredocs are validated and blanked via
# `_shell_text_for_execution_proof` (using `io_observer.read_shell`), while
# shell compound commands and here-strings (`<<<`) remain rejected: an
# interpreter token may live in a skipped branch, a zero-iteration loop, or a
# function body. Reject the whole command in those cases rather than fabricate
# provenance.
_CONTROL_BOUNDARY = r"(?:^|&&|\|\||[;|\n])"
RX_UNSUPPORTED_SHELL_STRUCTURE = re.compile(
    rf"(?m){_CONTROL_BOUNDARY}[ \t]*"
    r"(?:if|then|elif|else|fi|for|while|until|do|done|case|esac|select|function|coproc)\b"
    rf"|{_CONTROL_BOUNDARY}[ \t]*[A-Za-z_][A-Za-z0-9_]*[ \t]*\([ \t]*\)[ \t]*\{{"
    rf"|{_CONTROL_BOUNDARY}[ \t]*\{{"
    r"|<<<"
)


def _strip_unquoted_shell_comments(command: str) -> str | None:
    """Mask shell comments while preserving offsets and quoted/escaped hashes."""
    masked = list(command)
    quote: str | None = None
    at_word_start = True
    index = 0
    while index < len(command):
        char = command[index]
        if quote is None:
            if char == "\\":
                # A line continuation vanishes and keeps the word-start state.
                if command[index + 1 : index + 2] != "\n":
                    at_word_start = False
                index += 2
                continue
            if char in {"'", '"'}:
                quote = char
                at_word_start = False
                index += 1
                continue
            if char == "#" and at_word_start:
                while index < len(command) and command[index] != "\n":
                    masked[index] = " "
                    index += 1
                at_word_start = True
                continue
            at_word_start = char.isspace() or char in ";|&()"
            index += 1
            continue
        if quote == "'":
            if char == "'":
                quote = None
            index += 1
            continue
        if char == "\\" and index + 1 < len(command):
            index += 2
            continue
        if char == '"':
            quote = None
        index += 1
    return None if quote is not None else "".join(masked)


@functools.lru_cache(maxsize=4)
def _unquoted_shell_text(command: str) -> str | None:
    """Mask quoted arguments while preserving unquoted shell structure.

    The returned text has the same length as ``command`` so boundaries remain
    intact, but quoted language source cannot be mistaken for shell syntax.
    Return ``None`` for an unterminated quote so callers can fail closed.
    """
    command_without_comments = _strip_unquoted_shell_comments(command)
    if command_without_comments is None:
        return None
    masked: list[str] = []
    quote: str | None = None
    index = 0
    while index < len(command_without_comments):
        char = command_without_comments[index]
        if quote is None:
            if char == "\\":
                masked.append(" ")
                if index + 1 < len(command_without_comments):
                    masked.append(" ")
                    index += 2
                    continue
                return None
            elif char in {"'", '"'}:
                quote = char
                masked.append(" ")
                index += 1
                continue
            else:
                masked.append(char)
                index += 1
                continue
        elif quote == "'":
            masked.append(" ")
            if char == "'":
                quote = None
            index += 1
            continue
        else:
            masked.append(" ")
            if char == "\\" and index + 1 < len(command_without_comments):
                masked.append(" ")
                index += 2
                continue
            if char == '"':
                quote = None
            index += 1
            continue

    return None if quote is not None else "".join(masked)

# --- Data I/O source-scanning regexes ---
INPUT_REGEXES = [
    re.compile(
        r"""pd\.read_(?:parquet|csv|tsv|feather|hdf|h5|json|excel|stata|sas|orc|pickle|table)\s*\(\s*["']([^"']+)["']\s*(?=[,)])"""
    ),
    re.compile(r"""ad\.read_h5ad\s*\(\s*["']([^"']+)["']\s*(?=[,)])"""),
    re.compile(r"""ad\.read_csv\s*\(\s*["']([^"']+)["']\s*(?=[,)])"""),
    re.compile(r"""np\.load\s*\(\s*["']([^"']+)["']\s*(?=[,)])"""),
    re.compile(
        r"""xr\.open_(?:dataset|dataarray|zarr|mfdataset)\s*\(\s*["']([^"']+)["']\s*(?=[,)])"""
    ),
    re.compile(
        r"""sc\.read(?:_h5ad|_csv|_mtx|_10x_h5|_10x_mtx)?\s*\(\s*["']([^"']+)["']\s*(?=[,)])"""
    ),
]
OUTPUT_REGEXES = [
    re.compile(
        r"""\.to_(?:parquet|csv|tsv|feather|hdf|h5|json|excel|stata|sas|orc|pickle|table)\s*\(\s*["']([^"']+)["']\s*(?=[,)])"""
    ),
    re.compile(r"""\.write_(?:csv|parquet|json|h5ad)\s*\(\s*["']([^"']+)["']\s*(?=[,)])"""),
    re.compile(r"""np\.save(?:_compressed|z)?\s*\(\s*["']([^"']+)["']\s*(?=[,)])"""),
    re.compile(r"""(?:plt|fig|ax)\.savefig\s*\(\s*["']([^"']+)["']\s*(?=[,)])"""),
    re.compile(r"""\.to_netcdf\s*\(\s*["']([^"']+)["']\s*(?=[,)])"""),
]
FILTER_REGEXES = [
    re.compile(r"""(\.query\s*\(\s*["'][^"']*["']\s*\))"""),
    re.compile(r"""(\.sample\s*\([^)]*\))"""),
    re.compile(r"""(\.filter\s*\([^)]*\))"""),
    # Boolean-mask subset: `df[df.col CMP val]` or `df[df['col'] CMP val]`,
    # with optional leading ~ for negation. Conservative — single bracket
    # depth only, won't capture deeply-nested boolean algebra.
    re.compile(r"""(\w+\s*\[\s*~?\w+(?:\.\w+|\[\s*["'][^"']+["']\s*\])[^\]]*\])"""),
    # .loc[...] / .iloc[...] — capture the full bracket contents. The bracket
    # may include a column selector after a comma (e.g., .loc[mask, 'col']) —
    # the manifest preserves all of it so replicators see the exact slice.
    re.compile(r"""(\.[il]oc\[[^\]]+\])"""),
    # Joins / merges / concat as subset-like operations (replicators care
    # which other table got merged in, with what keys).
    re.compile(r"""(\.merge\s*\([^)]*\))"""),
    re.compile(r"""(\.join\s*\([^)]*\))"""),
    re.compile(r"""(pd\.concat\s*\([^)]*\))"""),
]
SEED_REGEXES = [
    re.compile(
        r"""(?:np\.random\.seed|random\.seed|torch\.manual_seed)\s*\(\s*(\d+)\s*\)"""
    ),
    re.compile(r"""np\.random\.default_rng\s*\(\s*(\d+)\s*\)"""),
]
R_SEED_REGEXES = [
    re.compile(r"""(?<![\w.])set\.seed\s*\(\s*(?:seed\s*=\s*)?(\d+)L?\s*[,)]"""),
]

# --- R readers and writers ---
#
# Call form only, with a literal path: the first argument for readers (or a
# named path argument), and for writers the argument after a simple object
# (or a named path argument anywhere in the call). Anything computed
# (`file.path(...)`, `paste0(...)`, a call as the object) claims nothing,
# so the event stays unresolved rather than naming a guessed path. The
# lookbehind keeps methods and look-alikes (`obj$read.csv`, `my.read.csv`,
# `pd.read_parquet`) out; an explicit `pkg::` prefix is allowed.
_R_LITERAL = r"""["']([^"'\n]+)["']\s*(?=[,)])"""
_R_OBJECT = r"[A-Za-z.][\w.]*(?:\$[\w.]+|\[[^\[\]()\"'\n]*\])*"


def _r_call(names: str, path_args: str, namespace: str = r"[A-Za-z][\w.]*") -> str:
    return (
        rf"(?<![\w.$@:])(?:{namespace}::)?(?:{names})\s*\(\s*"
        rf"(?:(?:{path_args})\s*=\s*)?{_R_LITERAL}"
    )


def _r_writer(names: str, path_args: str) -> list[re.Pattern]:
    call = rf"(?<![\w.$@:])(?:[A-Za-z][\w.]*::)?(?:{names})\s*\("
    return [
        # write.csv(df, "out.csv"), saveRDS(object = fit, "x.rds")
        re.compile(
            rf"{call}\s*(?:[A-Za-z.][\w.]*\s*=\s*)?{_R_OBJECT}\s*,\s*"
            rf"(?:(?:{path_args})\s*=\s*)?{_R_LITERAL}"
        ),
        # write.csv(df[df$x > 1, ], file = "out.csv"): a named path argument
        # at depth one, after arguments with no nested call or string.
        re.compile(rf"{call}[^()\"'\n]*?\b(?:{path_args})\s*=\s*{_R_LITERAL}"),
    ]


R_INPUT_REGEXES = [
    re.compile(_r_call(r"read\.(?:csv2?|table|delim2?|fwf|dcf)", "file")),
    re.compile(
        _r_call(r"read_(?:csv2?|tsv|delim|table|fwf|lines|rds|file|excel|xlsx?|parquet|feather)",
                "file|path")
    ),
    re.compile(_r_call(r"fread", "file|input")),
    re.compile(_r_call(r"readRDS|load|readMM|h5read|vroom", "file")),
    re.compile(_r_call(r"Read10X(?:_h5)?", r"data\.dir|filename")),
]
R_OUTPUT_REGEXES = [
    *_r_writer(r"write\.(?:csv2?|table)", "file"),
    *_r_writer(
        r"write_(?:csv2?|tsv|delim|rds|lines|excel_csv|parquet|feather)", "file|path|sink"
    ),
    *_r_writer(r"fwrite|saveRDS|h5write", "file"),
    # save(a, b, file = "x.RData"): the path is only ever named.
    re.compile(
        r"(?<![\w.$@:])(?:base::)?save\s*\([^()\"'\n]*?\bfile\s*=\s*" + _R_LITERAL
    ),
    re.compile(_r_call(r"ggsave", "filename")),
    re.compile(
        r"(?<![\w.$@:])(?:[A-Za-z][\w.]*::)?ggsave\s*\([^()\"'\n]*?\bfilename\s*=\s*"
        + _R_LITERAL
    ),
    re.compile(_r_call(r"pdf|png|jpeg|tiff|bmp|svg|cairo_pdf", "file|filename")),
]


def _blank(source: str, spans: list[tuple[int, int]]) -> str:
    """Replace each span with spaces, keeping newlines and offsets."""
    if not spans:
        return source
    chars = list(source)
    for start, end in spans:
        for index in range(start, end):
            if chars[index] != "\n":
                chars[index] = " "
    return "".join(chars)


class _SourceSpans(NamedTuple):
    comments: list[tuple[int, int]]
    strings: list[tuple[int, int]]


def _python_spans(source: str) -> _SourceSpans | None:
    """Comment and string spans from Python's own tokenizer, or None.

    An f-string or t-string counts as one string span from its start token
    to its matching end token, so a call inside its replacement field is not
    claimed (a missed path stays unresolved; it is never invented).
    """
    import io
    import tokenize

    line_starts = [0]
    for line in source.splitlines(keepends=True):
        line_starts.append(line_starts[-1] + len(line))

    def offset(position: tuple[int, int]) -> int:
        return line_starts[position[0] - 1] + position[1]

    starts = {getattr(tokenize, name) for name in ("FSTRING_START", "TSTRING_START")
              if hasattr(tokenize, name)}
    ends = {getattr(tokenize, name) for name in ("FSTRING_END", "TSTRING_END")
            if hasattr(tokenize, name)}
    comments: list[tuple[int, int]] = []
    strings: list[tuple[int, int]] = []
    open_starts: list[int] = []
    try:
        for token in tokenize.generate_tokens(io.StringIO(source).readline):
            if token.type == tokenize.COMMENT:
                comments.append((offset(token.start), offset(token.end)))
            elif token.type == tokenize.STRING and not open_starts:
                strings.append((offset(token.start), offset(token.end)))
            elif token.type in starts:
                open_starts.append(offset(token.start))
            elif token.type in ends and open_starts:
                begin = open_starts.pop()
                if not open_starts:
                    strings.append((begin, offset(token.end)))
    except (tokenize.TokenError, IndentationError, SyntaxError, IndexError):
        return None
    return _SourceSpans(comments, strings)


_R_RAW_STRING_RX = re.compile(r"""[rR](["'])(-*)([(\[{])""")
_R_RAW_CLOSERS = {"(": ")", "[": "]", "{": "}"}


def _r_spans(source: str) -> _SourceSpans | None:
    """Comment and string spans of R source, or None when one never ends.

    Strings ('...', "..." with backslash escapes), raw strings (r"(...)",
    with optional dashes and any of the three bracket pairs, R >= 4.0) and
    backtick names are skipped; `#` outside them starts a comment.
    """
    comments: list[tuple[int, int]] = []
    strings: list[tuple[int, int]] = []
    index = 0
    length = len(source)
    while index < length:
        char = source[index]
        if char == "#":
            end = source.find("\n", index)
            end = length if end == -1 else end
            comments.append((index, end))
            index = end
            continue
        if char in "rR" and (index == 0 or not (source[index - 1].isalnum()
                                                or source[index - 1] in "._")):
            raw = _R_RAW_STRING_RX.match(source, index)
            if raw:
                closer = _R_RAW_CLOSERS[raw.group(3)] + raw.group(2) + raw.group(1)
                end = source.find(closer, raw.end())
                if end == -1:
                    return None
                strings.append((index, end + len(closer)))
                index = end + len(closer)
                continue
        if char in "\"'`":
            begin = index
            index += 1
            while index < length and source[index] != char:
                index += 2 if source[index] == "\\" and char != "`" else 1
            if index >= length:
                return None
            index += 1
            if char != "`":
                strings.append((begin, index))
            continue
        index += 1
    return _SourceSpans(comments, strings)


def _source_spans(source: str, language: str | None) -> _SourceSpans | None:
    """Spans for a known language; None when unknown or the lexer fails.

    A lexer that cannot finish (unterminated string, a tokenizer error)
    yields None, so the source is scanned as written and a real call is
    never hidden by a confused lexer.
    """
    if language == "python":
        return _python_spans(source)
    if language == "r":
        return _r_spans(source)
    return None


def _inside(spans: list[tuple[int, int]], index: int) -> bool:
    position = bisect.bisect_right(spans, (index, float("inf"))) - 1
    return position >= 0 and spans[position][0] <= index < spans[position][1]


def sha256_file(p: Path) -> str | None:
    try:
        info = p.stat()
        # Only a regular file can be read to its end: a FIFO or device named
        # by a command would block this hook forever.
        if not stat.S_ISREG(info.st_mode) or info.st_size > SIZE_LIMIT_BYTES:
            return None
        h = hashlib.sha256()
        with _open_regular(p) as f:
            if f is None:
                return None
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


@contextlib.contextmanager
def _open_regular(p: Path) -> Iterator[Any]:
    """Open ``p`` for reading only if it is a regular file when opened.

    The open itself never blocks (O_NONBLOCK), and the check is on the
    opened descriptor, so a path swapped for a FIFO between a stat and the
    open yields None instead of a hook that waits forever."""
    fd = os.open(p, os.O_RDONLY | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            yield None
            return
    except BaseException:
        os.close(fd)
        raise
    with os.fdopen(fd, "rb") as handle:
        yield handle


def is_analysis(bash_cmd: str) -> bool:
    return any(
        _match_has_expected_executable(match, pattern)
        for pattern in ANALYSIS_PATTERNS
        for match in _scan_word_pattern(pattern, bash_cmd)
    ) or any(
        _runner_word(match) is not None
        for pattern in RUNNER_PATTERNS
        for match in _scan_word_pattern(pattern, bash_cmd)
    )


def detect_script(bash_cmd: str, cwd: Path) -> tuple[Path | None, str | None]:
    """Return (script_path, inline_source). At most one is non-None.

    Kept for compatibility — returns only the FIRST detection. Use
    detect_scripts() for `&&`-chained commands with multiple scripts.
    """
    detections = detect_scripts(bash_cmd, cwd)
    return detections[0] if detections else (None, None)


def _strip_assignments(segment: list[str]) -> list[str]:
    """Remove leading POSIX-style environment assignments from a command."""
    segment = list(segment)
    while segment and ("=" in segment[0] and not segment[0].startswith(("./", "/"))):
        name, _, _ = segment[0].partition("=")
        if not name.replace("_", "a").isalnum() or name[:1].isdigit():
            break
        segment = segment[1:]
    return segment


def _cdpath_may_be_set(text: str) -> bool:
    """Whether shell text may set CDPATH for a later ``cd`` in the same shell.

    Any mention of the variable counts (an assignment, ``export``,
    ``unset``, ``declare``, ``${CDPATH:=...}``), as does running code this
    hook cannot see (``source``, ``.``, ``eval``) or a variable-setting
    builtin with a computed name. Errs toward True, like `_home_may_change`.
    """
    if re.search(r"(?<![A-Za-z0-9_])CDPATH(?![A-Za-z0-9_])", text):
        return True
    if re.search(r"(?<![A-Za-z0-9_.-])(source|eval|fc|enable|trap)(?![A-Za-z0-9_.-])", text):
        return True
    if re.search(r"(?:^|[\s;&|(){}!`])\.(?:\s|$)", text):
        return True  # `. file`: the POSIX spelling of source
    for segment in re.split(r"[;&|\n()]+", text):
        words = set(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", segment))
        if words & _DYNAMIC_ASSIGN_BUILTINS and re.search(r"[$`]", segment):
            return True
    return False


def _cdpath_env_set() -> bool:
    """The hook's own CDPATH: the agent's shell may well share it."""
    return bool(os.environ.get("CDPATH"))


def _cd_operand_searches_cdpath(operand: str) -> bool:
    """bash searches $CDPATH for a relative operand that does not begin
    with ``/``, ``./`` or ``../`` (and is not ``.`` or ``..``)."""
    if operand in (".", "..") or operand.startswith(("/", "./", "../")):
        return False
    expanded = _expanded_static_path(operand)
    return expanded is None or not expanded.is_absolute()


def _cd_is_cdpath_uncertain(segment: list[str], cdpath: bool = False) -> bool:
    """A ``cd`` whose target depends on a CDPATH this hook cannot know.

    ``cdpath`` says the command may have set CDPATH before this segment;
    the hook's own environment and the segment's prefix assignments
    (``CDPATH=x cd run``) are checked here.
    """
    stripped = _strip_assignments(segment)
    if not stripped or stripped[0] != "cd":
        return False
    prefix_sets = any(w.startswith("CDPATH=") for w in segment[: len(segment) - len(stripped)])
    if not (cdpath or prefix_sets or _cdpath_env_set()):
        return False
    operands: list[str] = []
    options_done = False
    for value in stripped[1:]:
        if not options_done and value == "--":
            options_done = True
            continue
        if not options_done and value.startswith("-") and value != "-":
            continue
        operands.append(value)
        options_done = True
    return len(operands) == 1 and _cd_operand_searches_cdpath(operands[0])


def _simple_cd_status(
    segment: list[str], cwd: Path, cdpath: bool = False
) -> tuple[bool | None, Path]:
    """Return a simple cd's known status and resulting cwd without executing it.

    Documented flags are modeled (`cd [-L|[-P [-e]]] [--] dir`): ``-P``
    resolves the target physically through symlinks, ``-L`` (the default)
    resolves lexically, later flags override earlier ones, and ``-e`` only
    affects exit status in cases a known-good directory cannot hit. Any
    other option (``-@``, ``cd -``) stays unknown.

    An unqualified relative operand (``cd run``) is searched for in
    $CDPATH first: when CDPATH may be set (``cdpath``, the hook's own
    environment, or a prefix assignment) the target is unknown, so the cd
    is unmodeled like any other unknown form.
    """
    if _cd_is_cdpath_uncertain(segment, cdpath):
        return None, cwd
    segment = _strip_assignments(segment)
    if not segment or segment[0] != "cd":
        return None, cwd
    physical = False
    options_done = False
    arguments: list[str] = []
    for value in segment[1:]:
        if not options_done and value == "--":
            options_done = True
            continue
        if not options_done and value.startswith("-") and value != "-":
            flags = value[1:]
            if not flags or set(flags) - {"L", "P", "e"}:
                return None, cwd
            for flag in flags:
                if flag == "P":
                    physical = True
                elif flag == "L":
                    physical = False
            continue
        arguments.append(value)
        # Options end at the first operand: bash treats a later dash word as
        # another operand (`cd nested -P` is "too many arguments" on current
        # bash), so it must land in `arguments` and force the unknown path.
        options_done = True
    if len(arguments) != 1 or arguments[0] == "-" or any(c in arguments[0] for c in ("$", "<", ">")):
        return None, cwd
    target = _expanded_static_path(arguments[0])
    if target is None:
        return None, cwd
    if not target.is_absolute():
        target = cwd / target
    if physical:
        resolved = _physical_cd_target(target)
        if resolved is None:
            return False, cwd
        target = resolved
    else:
        target = Path(os.path.abspath(target))
    # The hook sees the command only after the shell ran. Do not propagate a
    # directory change that the shell could not have made: in
    # ``cd missing || python a.py`` the Python command runs from the old cwd.
    if not target.is_dir() or not os.access(target, os.X_OK):
        return False, cwd
    return True, target


def _physical_cd_target(target: Path) -> Path | None:
    """Emulate bash `cd -P`: resolve each component physically, in order.

    Every component is resolved (symlinks included) before a following
    `..` is applied, so a missing intermediate or a regular file followed
    by `..` is a cd failure — never a lexical collapse. Implemented as an
    explicit walk because `os.path.realpath(strict=True)` only rejects the
    non-directory-before-`..` case on newer Python versions.
    """
    resolved = Path(target.anchor or "/")
    for part in target.parts[1:]:
        if part == ".":
            continue
        if part == "..":
            if not resolved.is_dir():
                return None
            resolved = resolved.parent
            continue
        try:
            resolved = (resolved / part).resolve(strict=True)
        except (OSError, RuntimeError, ValueError):
            return None
    return resolved


def _expanded_static_path(value: str) -> Path | None:
    """Expand `~` in a command-derived path, or ``None`` if no OS call can take it.

    A NUL byte makes `os.path.expanduser`, `realpath` and `os.access` raise
    ValueError rather than OSError; such a word is never a path the shell
    could have used, so callers treat it as unknown instead of crashing.
    """
    if "\x00" in value:
        return None
    try:
        return Path(os.path.expanduser(value))
    except (OSError, ValueError):
        return None


def _apply_cd(segment: list[str], cwd: Path, cdpath: bool = False) -> Path:
    """Apply a simple shell ``cd`` segment without executing user input."""
    status, target = _simple_cd_status(segment, cwd, cdpath)
    return target if status is True else cwd


_AND_REDIR_SHIELD = chr(0xE000 + ord("&"))


def _shield_and_redirections(fragment: str) -> tuple[str, bool]:
    """Shield unquoted ``&>`` / ``&>>`` so ``_shell_tokens`` keeps them as
    redirection words instead of splitting ``&`` into a background operator."""
    if "&>" not in fragment or _AND_REDIR_SHIELD in fragment:
        return fragment, False
    out: list[str] = []
    quote: str | None = None
    changed = False
    index = 0
    length = len(fragment)
    while index < length:
        char = fragment[index]
        if quote is None:
            if char == "\\" and index + 1 < length:
                out.append(fragment[index : index + 2])
                index += 2
                continue
            if char in {"'", '"'}:
                quote = char
                out.append(char)
                index += 1
                continue
            if (
                char == "&"
                and index + 1 < length
                and fragment[index + 1] == ">"
                and (index == 0 or fragment[index - 1] not in "<>&|")
            ):
                out.append(_AND_REDIR_SHIELD)
                changed = True
                index += 1
                continue
            out.append(char)
            index += 1
        elif quote == "'":
            if char == "'":
                quote = None
            out.append(char)
            index += 1
        else:
            if char == "\\" and index + 1 < length:
                out.append(fragment[index : index + 2])
                index += 2
                continue
            if char == '"':
                quote = None
            out.append(char)
            index += 1
    return ("".join(out), True) if changed else (fragment, False)


def _shell_tokens(fragment: str) -> list[str] | None:
    """Tokenize shell control punctuation while preserving quoted content."""
    fragment = _strip_unquoted_shell_comments(fragment)
    if fragment is None:
        return None
    fragment, shielded = _shield_and_redirections(fragment)
    try:
        lexer = shlex.shlex(fragment, posix=True, punctuation_chars=";&|()\n")
        lexer.whitespace = " \t\r"
        lexer.whitespace_split = True
        lexer.commenters = ""
        raw_tokens = list(lexer)
    except ValueError:
        return None

    tokens: list[str] = []
    punctuation = set(";&|()\n")
    for token in raw_tokens:
        if token and set(token) <= punctuation:
            index = 0
            while index < len(token):
                pair = token[index : index + 2]
                if pair in {"&&", "||"}:
                    tokens.append(pair)
                    index += 2
                else:
                    tokens.append(token[index])
                    index += 1
        else:
            tokens.append(token.replace(_AND_REDIR_SHIELD, "&") if shielded else token)
    return tokens


_JUPYTER_TERMINAL_OPTIONS = {
    "--generate-config",
    "--help",
    "--help-all",
    "--show-config",
    "--show-config-json",
    "--version",
}

_SHELL_REDIRECTION_OPERATORS = {
    "<",
    "<<",
    "<<<",
    "<>",
    "<&",
    ">",
    ">>",
    ">&",
    ">|",
    "&>",
    "&>>",
}


def _simple_command_suffix(command: str, offset: int) -> str | None:
    """Return one simple command from offset, respecting shell quoting."""
    quote: str | None = None
    index = offset
    word_start = True
    while index < len(command):
        char = command[index]
        at_word_start, word_start = word_start, False
        if quote is None:
            if char == "\\":
                if index + 1 >= len(command):
                    return None
                if command[index + 1] == "\n":
                    # A line continuation vanishes: `\<newline># ...` still
                    # starts a word, so that `#` begins a comment.
                    word_start = at_word_start
                index += 2
                continue
            if char in {"'", '"'}:
                quote = char
            elif char in " \t":
                word_start = True
            elif char in ";\n)":
                break
            elif char == "#" and at_word_start:
                # An unquoted word-initial `#` comments out the rest of the
                # line, so its text (parens, apostrophes) is not shell syntax.
                # An escaped space (`a\ #b`) keeps `#` inside the word.
                break
            elif char == "(":
                # Process substitutions and other nested shell structures can
                # rejoin the same simple command after their closing paren.
                # Treat unsupported structure as terminal rather than missing
                # a later option that prevents notebook execution.
                return None
            elif char == "&":
                previous = command[index - 1] if index > offset else ""
                following = command[index + 1] if index + 1 < len(command) else ""
                if previous not in "<>" and following != ">":
                    break
            elif char == "|":
                if index == offset or command[index - 1] != ">":
                    break
        elif quote == "'":
            if char == "'":
                quote = None
        else:
            if char == "\\" and index + 1 < len(command):
                index += 2
                continue
            if char == '"':
                quote = None
        index += 1
    return None if quote is not None else command[offset:index]


_IO_NUMBER_RX = re.compile(r"\d+|\{[A-Za-z_][A-Za-z0-9_]*\}")


def _blank_io_numbers(fragment: str) -> str:
    """Blank redirection I/O numbers (``2>err``, ``{fd}>log``).

    In ``[n]>word`` the number belongs to the redirection only when it is a
    whole unquoted word immediately followed by the operator; ``cmd 2 >x``,
    ``cmd "2">x``, and ``cmd a2>x`` keep their argument. Offsets are kept so
    later shell scanning is unchanged.
    """
    out = list(fragment)
    quote: str | None = None
    word_start = True
    index = 0
    while index < len(fragment):
        char = fragment[index]
        if quote == "'":
            if char == "'":
                quote = None
            index += 1
            continue
        if quote == '"':
            if char == "\\":
                index += 2
                continue
            if char == '"':
                quote = None
            index += 1
            continue
        if char == "\\":
            word_start = False
            index += 2
            continue
        if char in {"'", '"'}:
            quote = char
            word_start = False
            index += 1
            continue
        if char in " \t\r\n;&|()":
            word_start = True
            index += 1
            continue
        if char in "<>":
            # The next word is the redirection target, never an I/O number.
            word_start = False
            index += 1
            continue
        if word_start:
            match = _IO_NUMBER_RX.match(fragment, index)
            if match and fragment[match.end() : match.end() + 1] in {"<", ">"}:
                for position in range(match.start(), match.end()):
                    out[position] = " "
                index = match.end()
                continue
        word_start = False
        index += 1
    return "".join(out)


def _join_line_continuations(fragment: str) -> str:
    """Remove backslash-newline pairs the shell removes (not in single quotes)."""
    out: list[str] = []
    quote: str | None = None
    index = 0
    while index < len(fragment):
        char = fragment[index]
        if quote != "'" and char == "\\" and index + 1 < len(fragment):
            if fragment[index + 1] == "\n":
                index += 2
                continue
            out.append(fragment[index : index + 2])
            index += 2
            continue
        if char in {"'", '"'}:
            if quote is None:
                quote = char
            elif quote == char:
                quote = None
        out.append(char)
        index += 1
    return "".join(out)


_SHELL_PUNCTUATION = ";&|()<>\n"
# Private-use stand-ins for quoted or escaped shell punctuation, so the
# tokenizer cannot mistake a literal `')'` or `\>` argument for an operator.
_PUNCTUATION_SHIELD = {char: chr(0xE000 + ord(char)) for char in _SHELL_PUNCTUATION}
_PUNCTUATION_UNSHIELD = str.maketrans(
    {shield: char for char, shield in _PUNCTUATION_SHIELD.items()}
)


def _shield_quoted_punctuation(fragment: str) -> str:
    """Replace shell punctuation that is quoted or escaped with stand-ins."""
    out: list[str] = []
    quote: str | None = None
    index = 0
    while index < len(fragment):
        char = fragment[index]
        if quote is None:
            if fragment.startswith("<<<", index):
                out.append("<<<")
                index += 3
                continue
            if fragment.startswith("<<-", index):
                # Normalize `<<-` to `<<` so shlex does not split `-` into a
                # separate redirection target and leak the real delimiter into argv.
                out.append("<<")
                index += 3
                continue
        if quote is None and char == "\\" and index + 1 < len(fragment):
            following = fragment[index + 1]
            out.append("\\" + _PUNCTUATION_SHIELD.get(following, following))
            index += 2
            continue
        if quote == '"' and char == "\\" and index + 1 < len(fragment):
            out.append(fragment[index : index + 2])
            index += 2
            continue
        if char in {"'", '"'}:
            if quote is None:
                quote = char
            elif quote == char:
                quote = None
            out.append(char)
        elif quote is not None:
            out.append(_PUNCTUATION_SHIELD.get(char, char))
        else:
            out.append(char)
        index += 1
    return "".join(out)


def _simple_command_argv(fragment: str) -> list[str] | None:
    """Tokenize argv while consuming shell redirection operators and targets."""
    fragment = _join_line_continuations(fragment)
    fragment = _strip_unquoted_shell_comments(_blank_io_numbers(fragment))
    if fragment is None:
        return None
    fragment = _shield_quoted_punctuation(fragment)
    try:
        lexer = shlex.shlex(
            fragment,
            posix=True,
            punctuation_chars=";&|()<>\n",
        )
        lexer.whitespace_split = True
        lexer.commenters = ""
        tokens = list(lexer)
    except ValueError:
        return None

    argv: list[str] = []
    consume_redirection_target = False
    punctuation = set(";&|()<>\n")
    for token in tokens:
        if consume_redirection_target:
            consume_redirection_target = False
        elif token in _SHELL_REDIRECTION_OPERATORS:
            consume_redirection_target = True
        elif token and set(token) <= punctuation:
            # The suffix scanner should already have bounded one simple
            # command. Any other control operator is unsupported structure.
            return None
        else:
            argv.append(token.translate(_PUNCTUATION_UNSHIELD))
    if consume_redirection_target:
        return None
    return argv


def _jupyter_match_has_terminal_option(command: str, offset: int) -> bool:
    """Whether this Jupyter simple command exits before notebook execution."""
    fragment = _simple_command_suffix(command, offset)
    if fragment is None:
        return True
    tokens = _simple_command_argv(fragment)
    if tokens is None:
        return True
    return any(
        token.split("=", 1)[0] in _JUPYTER_TERMINAL_OPTIONS for token in tokens
    )


# --- R command lines ---
#
# One rule covers every R form. R's argv is read word by word, redirections
# dropped, up to `--args` (R ignores every later word). A word the shell
# computes -- one with a `$` or backtick outside single quotes -- is an
# unknown word. When the expansion sits inside double quotes (`"$D/a.R"`) it
# is still exactly one word, so reading goes on past it; an unquoted one may
# split into any number of words, and it, an unknown word where an option
# belongs, or shell syntax this reader cannot follow ends the readable argv:
# the words before it are exact and the rest are unknown. Unknown words never
# reject a run; only a proven stop word (help, version, R_HOME, CMD, a
# debugger) or `-e` together with `-f` does. Known `-e` expressions are
# recorded, computed ones never are, and the script of an `R -f`/`R CMD BATCH`
# run is unresolved when its file word is unknown or later words could name a
# different file.

# Words the R front end or binary honors anywhere before `--args`: they exit
# (help, version, R_HOME), hand off to Rcmd (CMD), or run a debugger.
_R_STOP_WORDS = {
    "-h", "--help", "--version", "--print-home", "RHOME", "CMD", "-d", "--debugger",
}
_R_SEPARATED_VALUE_OPTIONS = {
    "-e", "-f", "-g", "-d", "--debugger", "--arch", "--encoding", "--gui",
    "--max-connections", "--max-nsize", "--max-ppsize", "--max-vsize",
    "--min-nsize", "--min-vsize",
}
# `&>` and `&>>` take no descriptor: bash passes the `2` of `2&>f` as a word.
_REDIRECTION_OPERATOR_RX = re.compile(
    r"(?:\d+|\{[A-Za-z_][A-Za-z0-9_]*\})?(?P<op><<<|<<-?|<>|>>|>\||>&|<&|>|<)"
    r"|&>>?"
)
# What may follow a `$` that starts an expansion (a name, positional or
# special parameter, `${`, `$(`, `$[`); any other `$` is a literal character. Outside
# double quotes `$'...'` and `$"..."` also start one.
_EXPANSION_START_RX = re.compile(r"[A-Za-z0-9_@*#?$!{(\[-]")
# `${NAME}`, `${NAME:-default}` and the like with no quotes, escapes, or
# nesting inside: the only braced expansions whose extent this scan follows.
_SIMPLE_BRACED_RX = re.compile(r"\$\{[^{}'\"\\`$\n]*\}")


class _RWord(NamedTuple):
    text: str  # the word after quote removal (as written if it cannot be)
    known: bool  # False when the shell computes part of it
    splits: bool = False  # computed outside quotes: may become 0 or 2+ words


class UnresolvedScript(NamedTuple):
    """A script run whose script this scan cannot name with certainty.

    ``candidate`` is the file word as written on the command line; shell
    syntax (or, for ``R CMD BATCH``, ``R_BATCH_OPTIONS``) may make R read a
    different file. With ``cwd_unknown`` the word is a relative path and
    the directory it resolves against is not modeled (``pushd``, ``cd -``,
    a CDPATH-searched ``cd``, ...), whatever the interpreter.
    """

    candidate: str
    batch: bool = False  # an `R CMD BATCH` run rather than `R -f`
    cwd_unknown: bool = False


def _decode_r_word(raw: str) -> str | None:
    """Decode one shell word, including the `\\$` and `\\`` that bash
    unescapes inside double quotes but shlex leaves alone."""
    out: list[str] = []
    quote: str | None = None
    index = 0
    while index < len(raw):
        char = raw[index]
        if char == "\\" and quote != "'":
            pair = raw[index : index + 2]
            out.append(pair[1:] if quote == '"' and pair[1:] in {"$", "`"} else pair)
            index += 2
            continue
        if char in "'\"" and quote in (None, char):
            quote = None if quote else char
        out.append(char)
        index += 1
    return _decode_shell_word("".join(out))


def _expansion(raw: str) -> tuple[bool, bool]:
    """(computed, splits) for one shell word.

    Computed: an expansion (a `$` that starts one, a backtick, or a process
    substitution) outside '...'. Splits: a `$` expansion or backtick outside
    any quotes, so the shell may make the word into zero or several words. A
    process substitution is one word (a pipe path).
    """
    computed = False
    quote: str | None = None
    index = 0
    while index < len(raw):
        char = raw[index]
        if char == "\\" and quote != "'":
            index += 2
            continue
        if char in "'\"" and quote in (None, char):
            quote = None if quote else char
        elif quote != "'" and (
            char == "`"
            or (
                char == "$"
                and (
                    _EXPANSION_START_RX.match(raw, index + 1)
                    or (quote is None and raw[index + 1 : index + 2] in {"'", '"'})
                )
            )
        ):
            if quote is None:
                return True, True
            computed = True
        elif char in "<>" and raw[index + 1 : index + 2] == "(" and quote is None:
            computed = True
        index += 1
    return computed, False


def _scan_shell_group(command: str, index: int, closer: str) -> int | None:
    """Offset just past `closer`, skipping nested quotes and substitutions.

    Returns None (unknown) for a comment or a `${...}` expansion with quotes
    or nesting inside, whose quoting rules this scan does not model, and,
    inside `(...)`, for anything beyond one simple pipeline on one line (a
    newline, `;`, a line continuation, or `case`, whose patterns and heredocs
    carry unbalanced parentheses). Ordinary targets like `$(date +%s)`,
    `>(tee log)` and `"${LOG}"` pass.
    """
    while index < len(command):
        char = command[index]
        following = command[index + 1 : index + 2]
        if char == "$" and following == "{":
            braced = _SIMPLE_BRACED_RX.match(command, index)
            if braced is None:
                return None
            index = braced.end()
            continue
        # `#` inside double quotes is literal text, not a comment.
        if char == "#" and closer != '"':
            return None
        if closer == ")" and (
            char in "\n;"
            or (char == "\\" and following == "\n")
            or (
                command.startswith("case", index)
                and command[index - 1 : index] in {"", " ", "\t", "(", "|", "&"}
                and command[index + 4 : index + 5] in {"", " ", "\t"}
            )
        ):
            return None
        if char == closer:
            return index + 1
        if char == "\\":
            index += 2
            continue
        next_index: int | None
        if closer == "`":
            next_index = index + 1
        elif closer == '"':
            if char == "$" and command[index + 1 : index + 2] == "(":
                next_index = _scan_shell_group(command, index + 2, ")")
            elif char == "`":
                next_index = _scan_shell_group(command, index + 1, "`")
            else:
                next_index = index + 1
        elif char == "'":
            end = command.find("'", index + 1)
            next_index = None if end < 0 else end + 1
        elif char == '"':
            next_index = _scan_shell_group(command, index + 1, '"')
        elif char == "`":
            next_index = _scan_shell_group(command, index + 1, "`")
        elif char == "(":
            next_index = _scan_shell_group(command, index + 1, ")")
        else:
            next_index = index + 1
        if next_index is None:
            return None
        index = next_index
    return None


def _shell_word_end(command: str, index: int) -> int | None:
    """End offset of the shell word at index, substitutions included.

    The command must already have its line continuations joined.
    """
    start = index
    while index < len(command):
        char = command[index]
        following = command[index + 1 : index + 2]
        next_index: int | None
        if char in " \t\n;&|)":
            break
        if char in "<>":
            if following != "(":
                break
            next_index = _scan_shell_group(command, index + 2, ")")
        elif char == "$" and following == "{":
            braced = _SIMPLE_BRACED_RX.match(command, index)
            next_index = None if braced is None else braced.end()
        elif char == "$" and following == "(":
            next_index = _scan_shell_group(command, index + 2, ")")
        elif char == "`":
            next_index = _scan_shell_group(command, index + 1, "`")
        elif char == '"':
            next_index = _scan_shell_group(command, index + 1, '"')
        elif char == "'":
            end = command.find("'", index + 1)
            next_index = None if end < 0 else end + 1
        elif char == "\\":
            next_index = index + 2
        elif char == "(":
            return None
        else:
            next_index = index + 1
        if next_index is None:
            return None
        index = next_index
    index = min(index, len(command))
    return index if index > start else None


def _quoted_delimiter_end(command: str, index: int) -> int | None:
    """End of a heredoc delimiter that starts with a quote. Bash never
    expands a delimiter, so `$` and backticks inside it are plain text."""
    quote: str | None = None
    while index < len(command) and (quote or command[index] not in " \t\n;&|()<>"):
        char = command[index]
        if char == "\\" and quote != "'":
            index += 2
            continue
        if char in "'\"" and quote in (None, char):
            quote = None if quote else char
        index += 1
    return None if quote or index > len(command) else index


def _r_words(command: str, offset: int) -> Generator[_RWord, None, bool]:
    """Yield the words of the simple command at offset, redirections dropped.

    The generator returns True when it read to the end of the command and
    False when it stopped at syntax it cannot follow, such as a subshell.
    A heredoc's body starts after the newline, where the command ends, so its
    delimiter is skipped like any redirection target. Words are decoded only
    as a caller asks for them.
    """
    index = offset
    if command.find("\\\n", offset) >= 0:
        # Bash joins line continuations before it reads words or operators,
        # so `2\<newline>>&1` is the redirection `2>&1`.
        command, index = _join_line_continuations(command[offset:]), 0
    try:
        while True:
            while command[index : index + 1] in {" ", "\t"}:
                index += 1
            if index >= len(command) or command[index] in ";\n|)#":
                return True
            operator = None
            if not command.startswith(("<(", ">("), index):
                operator = _REDIRECTION_OPERATOR_RX.match(command, index)
            if operator is not None:
                index = operator.end()
                while command[index : index + 1] in {" ", "\t"}:
                    index += 1
                if operator.group("op") in {"<<", "<<-"} and command[
                    index : index + 1
                ] in {"'", '"'}:
                    end = _quoted_delimiter_end(command, index)
                else:
                    end = _shell_word_end(command, index)
                if end is None:
                    return False
                index = end
                continue
            if command[index] == "&":
                return True
            end = _shell_word_end(command, index)
            if end is None:
                return False
            raw = command[index:end]
            index = end
            computed, splits = _expansion(raw)
            decoded = _decode_r_word(raw)
            if computed:
                yield _RWord(raw if decoded is None else decoded, False, splits)
            elif decoded is not None:
                yield _RWord(decoded, True)
            else:
                return False
    except RecursionError:
        return False


def _known_words(texts: list[str]) -> Generator[_RWord, None, bool]:
    yield from (_RWord(text, True) for text in texts)
    return True


class _Words:
    """Words read from a word generator only as far as a caller looks."""

    def __init__(self, source: Generator[_RWord, None, bool]) -> None:
        self._source = source
        self._read: list[_RWord] = []
        self.complete: bool | None = None  # set once the source is exhausted

    def get(self, index: int) -> _RWord | None:
        while index >= len(self._read) and self.complete is None:
            try:
                self._read.append(next(self._source))
            except StopIteration as stop:
                self.complete = bool(stop.value)
        return self._read[index] if index < len(self._read) else None


class _RArgv(NamedTuple):
    expressions: list[str]  # every known `-e` value, in order
    file: _RWord | None  # the last `-f`/`--file=` value
    stopped: bool  # a stop word, or `-e` with `-f`: the payload never runs
    complete: bool  # False when unknown words may follow


def _walk_r_argv(words: _Words, *, rscript: bool) -> _RArgv:
    """Read R's (or Rscript's) options from words 1.. by the rule above.

    R honors stop words and the last `-f`/`--file=` anywhere before `--args`
    (checked on R 4.6). Rscript reads consecutive `-e EXPR` pairs and stops at
    the first other word; its stop words are left to its regex.
    """
    expressions: list[str] = []
    file: _RWord | None = None
    has_expression = False  # computed expressions are not recorded, but count
    complete = False
    index = 1  # word 0 is the executable itself
    while (word := words.get(index)) is not None:
        text = word.text
        if not word.known:
            # Where an option belongs, an unknown word may be one that takes
            # the next word as its value, so nothing after it is known. Only
            # a quoted `--file="$F"` is certain to be one word and the file.
            if rscript or not text.startswith("--file="):
                break
            file = _RWord(text[len("--file=") :], False)
            if word.splits:
                break
            index += 1
            continue
        if text == "--args":
            complete = True
            break
        takes_value = text in _R_SEPARATED_VALUE_OPTIONS
        value = words.get(index + 1) if takes_value else None
        if rscript and text != "-e":
            if has_expression:
                break
            index += 1
            continue
        if not rscript and (
            text in _R_STOP_WORDS
            or text.startswith("--debugger=")
            # R exits when -e/-f has no value (not merely an unreadable one).
            or (text in {"-e", "-f"} and value is None and words.complete)
        ):
            return _RArgv(expressions, file, True, True)
        if text == "-e" and value is not None:
            has_expression = True
            if value.known:  # a computed expression is not recorded as source
                expressions.append(value.text)
        elif text == "-f" and value is not None:
            file = value
        elif text.startswith("--file="):
            file = _RWord(text[len("--file=") :], True)
        if value is not None and value.splits:
            break  # an unquoted computed value may split into more words
        index += 2 if takes_value else 1
    else:
        complete = bool(words.complete)
    stopped = not rscript and has_expression and file is not None
    return _RArgv(expressions, file, stopped, complete)


def _r_inline_argv(command: str, offset: int, *, rscript: bool) -> _RArgv:
    return _walk_r_argv(_Words(_r_words(command, offset)), rscript=rscript)


def _r_file_script(command: str, match: re.Match[str]) -> _RWord | None:
    """The script an `R -f`/`R --file=` run reads, or None if R never runs it.

    Returns an unknown word when unknown words may override the file.
    """
    argv = _r_inline_argv(command, match.start(), rscript=False)
    if argv.stopped:
        return None
    if argv.file is None:
        if argv.complete:
            return None
        # An unknown word before the matched `-f` (`$OPTS -f a.R`).
        matched_word = match.group("path")
        return _RWord(_decode_shell_word(matched_word) or matched_word, False)
    return argv.file if argv.complete else argv.file._replace(known=False)


def _ifs_split(text: str) -> list[str]:
    """Field splitting with the shell's default IFS (space, tab, newline),
    not Python's Unicode whitespace."""
    return [field for field in re.split(r"[ \t\n]+", text) if field]


def _literal_batch_options(command: str, offset: int) -> str | None:
    """The literal `R_BATCH_OPTIONS=...` value assigned on the command at
    offset itself, or None when its prefix has anything but assignments or
    the value is computed."""
    prefix = _command_prefix_before(command, offset)
    if not prefix or not all(_ASSIGNMENT_RX.match(token) for token in prefix):
        return None
    values = [t.split("=", 1)[1] for t in prefix if t.startswith("R_BATCH_OPTIONS=")]
    if not values or re.search(r"[$`]", values[-1]):
        return None
    return values[-1]


def _r_batch_script(command: str, match: re.Match[str]) -> _RWord | None:
    """The script R reads for an `R CMD BATCH` match, or None if none runs.

    Mirrors R's BATCH script (R 4.6): it exits on -h/--help/-v/--version,
    drops --no-timing, ends options at `--` or the first non-option word (the
    input), forwards -d/-g with their value and every other `-*` word, then
    runs `R -f INPUT $opts $R_BATCH_OPTIONS` with all three unquoted, so each
    splits into words. R then reads that argv by the rule above. A literal
    `R_BATCH_OPTIONS=...` assignment on this command itself is read exactly.
    Any other mention of the variable (export, `env`, a computed value) is
    not modelled: the run is unresolved unless the options already stop R.
    Otherwise the variable is ignored.
    """
    words = _Words(_r_words(command, match.start()))
    index = 0
    while (word := words.get(index)) is not None and not (
        word.known
        and word.text == "CMD"
        and getattr(words.get(index + 1), "text", None) == "BATCH"
    ):
        index += 1
    matched_word = match.group("path")
    matched = _RWord(_decode_shell_word(matched_word) or matched_word, False)
    if word is None:
        # `CMD BATCH` past syntax the reader cannot follow still runs.
        return None if words.complete else matched
    index += 2
    forwarded: list[str] = []
    infile: _RWord | None = None
    while (word := words.get(index)) is not None:
        if word.text in {"-d", "-g"} and word.known:
            value = words.get(index + 1)
            if value is None or value.known:
                forwarded.extend(w.text for w in (word, value) if w is not None)
                index += 2
                continue
            word = value  # BATCH splits a computed value unquoted
        if not word.known:
            # `$OPTS` may expand to anything, the input included: name the
            # first R-script-shaped word after it as the likely input.
            while (later := words.get(index)) is not None:
                if later.known and re.fullmatch(r"[^-].*\.[Rr]", later.text):
                    return later._replace(known=False)
                index += 1
            return matched
        if word.text in {"-h", "--help", "-v", "--version"}:
            return None
        if word.text == "--":
            infile = words.get(index + 1)
            break
        if word.text.startswith("-"):
            if word.text != "--no-timing":
                forwarded.append(word.text)
            index += 1
            continue
        infile = word
        break
    if infile is None:
        # Input past unreadable syntax: BATCH may well run it.
        return None if words.complete else matched
    if not infile.known:
        return infile
    # R's BATCH script runs `${R_HOME}/bin/R -f ${in} ...` with `${in}`
    # unquoted, so `R CMD BATCH 'my file.R'` reads `my`, never `my file.R`.
    # A spaced input is therefore split, not resolved as one path. The
    # contrived `'x.R y'`, where the first field is itself a script, is
    # deliberately left unrecorded (the locating regex wants an R-shaped word).
    in_words = _ifs_split(infile.text)
    if not in_words:
        return None
    batch_options = _literal_batch_options(command, match.start())
    r_argv = ["R", "-f", *in_words, *_ifs_split(" ".join(forwarded))]
    argv = _walk_r_argv(
        _Words(_known_words([*r_argv, *_ifs_split(batch_options or "")])),
        rscript=False,
    )
    if argv.stopped or argv.file is None:
        return None
    if batch_options is None and "R_BATCH_OPTIONS" in command:
        return _RWord(in_words[0], False)
    if not re.fullmatch(r".+\.[Rr]", argv.file.text):
        return None
    return argv.file


_CWD_AFFECTING_BUILTINS = {"pushd", "popd", "source", ".", "eval"}
# The builtins whose whole job is to move the cwd (`cd` is modeled apart).
_CWD_DIRECTORY_BUILTINS = {"pushd", "popd"}
_BUILTIN_LAUNCHER_PREFIXES = {"command", "builtin", "time"}
_REDIRECTION_TOKEN_RE = re.compile(r"^(?:\d+|&)?(?:>>|>\||<>|<<-|<<|>|<)")


def _strip_redirection_prefix(
    tokens: list[str],
) -> tuple[list[str] | None, bool]:
    """Consume leading redirection words and their separated targets.

    A leading redirection leaves the following builtin running in the
    parent shell (`>log cd nested` still changes the cwd), so callers must
    classify what remains — and know that a redirection was present. A
    dangling operator with no target in this segment (the tokenizer splits
    `2>&1` at the `&`) makes the tail unknowable: None is returned and the
    caller must treat the segment as unmodeled.
    """
    index = 0
    stripped_any = False
    while index < len(tokens):
        match = _REDIRECTION_TOKEN_RE.match(tokens[index])
        if match is None:
            break
        stripped_any = True
        if len(tokens[index]) > match.end():
            index += 1  # target or fd attached to the operator word
        elif index + 1 < len(tokens):
            index += 2  # separated target word
        else:
            return None, True
    return tokens[index:], stripped_any


def _strip_command_prefix_words(
    tokens: list[str],
) -> tuple[list[str] | None, bool]:
    """Strip interleaved assignment and redirection words to a fixpoint."""
    stripped_any = False
    before: list[str] | None = None
    while tokens != before:
        before = tokens
        tokens = _strip_assignments(tokens)
        tokens, had_redirection = _strip_redirection_prefix(tokens)
        if tokens is None:
            return None, True
        stripped_any = stripped_any or had_redirection or tokens != before
    return tokens, stripped_any


def _segment_cwd_is_modeled(
    segment: list[str], cwd: Path, cdpath: bool = False, *, directory_builtins_only: bool = False
) -> bool:
    """True when a completed segment cannot change the cwd in unmodeled ways.

    ``cd`` with a statically known status is modeled; other cwd-affecting
    builtins (and ``command``-prefixed forms of them) are not — a following
    trust decision must not assume the working directory it computed.

    ``directory_builtins_only`` asks the narrower question the cwd-unknown
    flag needs: only the directory builtins (``cd`` forms the walk cannot
    apply, ``pushd``, ``popd``) count, while code run through ``source`` /
    ``.`` / ``eval`` is left to the CDPATH check (``source venv/bin/activate
    && python a.py`` keeps its relative script).
    """
    builtins = (
        _CWD_DIRECTORY_BUILTINS if directory_builtins_only else _CWD_AFFECTING_BUILTINS
    )
    stripped = _strip_assignments(segment)
    if not stripped:
        return True
    stripped, had_redirection = _strip_redirection_prefix(stripped)
    if stripped is None:
        return False
    if not stripped:
        return True
    name = stripped[0]
    if any(c in name for c in ("<", ">")):
        base_name = name.split("<", 1)[0].split(">", 1)[0].rstrip("&")
        if base_name in ({"cd"} | builtins | _BUILTIN_LAUNCHER_PREFIXES):
            # Attached redirection (`cd<<EOF sub`, `cd<in sub`, `cd&>/dev/null sub`): unmodeled.
            return False
    if had_redirection and name in (
        {"cd"} | builtins | _BUILTIN_LAUNCHER_PREFIXES
    ):
        # `>log cd nested` still changes the cwd, but the cwd walker's
        # _apply_cd never tracks redirection-prefixed segments — unmodeled.
        return False
    if name in builtins:
        return False
    if name in _BUILTIN_LAUNCHER_PREFIXES:
        # `command cd`, `builtin cd`, `builtin source`, and the `time`
        # keyword all still run the builtin in the parent shell, so any
        # cwd-affecting continuation (including a nested launcher) leaves
        # the working directory unmodeled. Each launcher's own options are
        # consumed first: `command [-pVv] [--]` (where -v/-V only describe —
        # nothing executes), `builtin [--]`, `time [-p]`. An invalid option
        # makes bash error without running anything, which keeps the cwd.
        rest = stripped[1:]
        if name == "time":
            if rest[:1] == ["-p"]:
                rest = rest[1:]
            if rest[:1] == ["--"]:
                rest = rest[1:]
            # time's operand is a pipeline, so assignment prefixes and
            # leading redirections still reach the timed builtin:
            # `time X=1 >log cd nested` changes the cwd.
            rest, _ = _strip_command_prefix_words(rest)
            if rest is None:
                return False
        else:
            while rest and rest[0].startswith("-") and rest[0] not in {"-", "--"}:
                flags = set(rest[0][1:])
                if name != "command" or not flags or flags - {"p", "V", "v"}:
                    break
                if flags & {"V", "v"}:
                    return True
                rest = rest[1:]
            if rest[:1] == ["--"]:
                rest = rest[1:]
            rest, _ = _strip_command_prefix_words(rest)
            if rest is None:
                return False
        follower = rest[0] if rest else ""
        return follower not in (
            {"cd"} | builtins | _BUILTIN_LAUNCHER_PREFIXES
        )
    if name == "cd":
        status, _ = _simple_cd_status(segment, cwd, cdpath)
        return status is not None
    return True


# The punctuation ``_shell_tokens`` hands to shlex (redirections are words).
_SHELL_TOKEN_PUNCTUATION = frozenset(";&|()\n")


def _shell_token_cuts(command: str) -> list[int]:
    """Offsets where ``_shell_tokens`` restarts cleanly.

    A cut follows a whole unquoted, uncommented punctuation run, so the
    comment stripper and the lexer are both between words, outside any
    quote, at a word start. For every ``offset`` at or after a cut ``c``,
    ``_shell_tokens(command[:offset])`` equals the tokens of ``command[:c]``
    followed by those of ``command[c:offset]``.
    """
    cuts: list[int] = []
    quote: str | None = None
    at_word_start = True
    after_punctuation = False
    index = 0
    while index < len(command):
        char = command[index]
        if quote is None:
            if (
                char == "&"
                and command[index + 1 : index + 2] == ">"
                and (index == 0 or command[index - 1] not in "<>&|")
            ):
                if after_punctuation:
                    cuts.append(index)
                    after_punctuation = False
                at_word_start = False
                index += 1
                continue
            if char in _SHELL_TOKEN_PUNCTUATION:
                after_punctuation = True
                at_word_start = True
                index += 1
                continue
            if after_punctuation:
                cuts.append(index)
                after_punctuation = False
            if char == "\\":
                if command[index + 1 : index + 2] != "\n":
                    at_word_start = False
                index += 2
                continue
            if char in {"'", '"'}:
                quote = char
                at_word_start = False
                index += 1
                continue
            if char == "#" and at_word_start:
                newline = command.find("\n", index)
                index = len(command) if newline < 0 else newline
                continue
            at_word_start = char.isspace()
            index += 1
            continue
        if quote == "'":
            if char == "'":
                quote = None
            index += 1
            continue
        if char == "\\":
            index += 2
            continue
        if char == '"':
            quote = None
        index += 1
    return cuts


class _PrefixFolds:
    """Answer token folds over ``command[:offset]`` for many offsets.

    Each match used to re-tokenize its whole prefix, so a command with many
    interpreter calls (800 ``R -e`` lines) cost quadratic time. A fold's
    state is cached at each ``_shell_token_cuts`` cut, and a query tokenizes
    only the tail from the last cut, giving the same tokens in the same order.
    """

    def __init__(self, command: str) -> None:
        self.command = command
        self.cuts = _shell_token_cuts(command)
        self.segments: list[list[str] | None] = []
        self.states: dict[object, list[object]] = {}
        self.depth_index: _DepthIndex | None = None

    def _segment(self, index: int) -> list[str] | None:
        """Tokens between cut ``index - 1`` (or 0) and cut ``index`` (or the end)."""
        while len(self.segments) <= index:
            k = len(self.segments)
            start = self.cuts[k - 1] if k else 0
            end = self.cuts[k] if k < len(self.cuts) else len(self.command)
            self.segments.append(_shell_tokens(self.command[start:end]))
        return self.segments[index]

    def fold(self, offset: int, key: object, initial, step) -> object | None:
        """Fold ``step`` over the prefix tokens; ``None`` if they don't lex."""
        count = bisect.bisect_right(self.cuts, offset)
        states = self.states.setdefault(key, [initial()])
        while len(states) <= count:
            k = len(states) - 1
            tokens = self._segment(k)
            if tokens is None:
                # Unreachable for a clean cut; stay exact regardless.
                tokens = _shell_tokens(self.command[:offset])
                return None if tokens is None else step(initial(), tokens)
            states.append(step(states[-1], tokens))
        start = self.cuts[count - 1] if count else 0
        tail = _shell_tokens(self.command[start:offset])
        if tail is None:
            return None
        return step(states[count], tail)

    def _depth_index(self) -> _DepthIndex:
        """Index the control tokens of every segment by absolute paren depth."""
        if self.depth_index is None:
            raw_before: list[int] = []
            stoppers: dict[int, list[int]] = {}
            operators: dict[tuple[str, int], list[int]] = {}
            last_unlexed = -1
            raw = 0
            for k in range(len(self.cuts) + 1):
                raw_before.append(raw)
                tokens = self._segment(k)
                if tokens is None:
                    last_unlexed = k
                    continue
                for token in tokens:
                    if token == "(":
                        raw += 1
                    elif token == ")":
                        stoppers.setdefault(raw, []).append(k)
                        raw -= 1
                    elif token in {";", "\n", "&"}:
                        stoppers.setdefault(raw, []).append(k)
                    elif token in {"&&", "||"}:
                        operators.setdefault((token, raw), []).append(k)
            self.depth_index = _DepthIndex(
                raw_before, stoppers, operators, raw, last_unlexed
            )
        return self.depth_index

    def list_operators_after(self, offset: int) -> list[str] | None | object:
        """Fast ``_top_level_control_context(command[offset:])`` for a caller.

        Returns ``None`` where the context reports a later list or ambiguity,
        else operators equal as a set to the context's, or ``_UNANSWERED``
        when the shortcut does not apply. Lexing ``command[offset:]`` on its
        own matches the whole-command lexing from ``offset`` on when the
        prefix lexes cleanly, ``offset`` is outside a comment, and the first
        character cannot start a comment or a line continuation; the suffix
        then splits at the same cuts. Relative to ``offset``, a token is at
        depth 0 exactly when its absolute depth equals ``base`` below, and
        the context is unusable once any ``;``, newline, ``&`` or ``)`` sits
        there or the parentheses do not balance.
        """
        char = self.command[offset : offset + 1]
        if not char or char in "#\\" or char.isspace():
            return _UNANSWERED
        after = bisect.bisect_right(self.cuts, offset)
        if after == len(self.cuts):
            return _UNANSWERED
        start = self.cuts[after - 1] if after else 0
        masked = _strip_unquoted_shell_comments(self.command[start : offset + 1])
        if masked is None or masked[-1] != char:
            return _UNANSWERED
        if _shell_tokens(self.command[start:offset]) is None:
            return _UNANSWERED
        piece = _shell_tokens(self.command[offset : self.cuts[after]])
        if piece is None:
            return _UNANSWERED
        state = _fold_control_context(_CONTROL_FOLD_INITIAL, piece)
        if state.later_list or state.current_list_ambiguous or state.malformed:
            return None
        index = self._depth_index()
        rest = after + 1
        if index.last_unlexed >= rest:
            return None
        base = index.raw_before[rest] - state.depth
        if index.final_raw != base:
            return None
        stoppers = index.stoppers.get(base)
        if stoppers and stoppers[-1] >= rest:
            return None
        operators = list(state.operators)
        for operator in ("&&", "||"):
            found = index.operators.get((operator, base))
            if found and found[-1] >= rest:
                operators.append(operator)
        return operators


class _DepthIndex(NamedTuple):
    # raw_before[k]: unclamped paren depth before segment k.
    raw_before: list[int]
    # Segments holding a list-ending token (`;`, newline, `&`) at a depth, or
    # a `)` that closes back below it; both end a suffix's usable context.
    stoppers: dict[int, list[int]]
    # Segments holding `&&` / `||` at a depth.
    operators: dict[tuple[str, int], list[int]]
    final_raw: int
    last_unlexed: int


_UNANSWERED = object()


@functools.lru_cache(maxsize=4)
def _prefix_folds(command: str) -> _PrefixFolds:
    return _PrefixFolds(command)


# A checkpoint is cached after every shell operator, so fold states must not
# copy histories: a stack is a cons list ``(top, rest)`` (``None`` when empty)
# that later states share, and operator histories are reduced to the
# summaries their callers read. Otherwise a 6,000-command ``&&`` chain kept
# 6,000 growing copies (quadratic memory).
def _cons_items(cons: object) -> list:
    """The cons list's items, bottom first."""
    items = []
    while cons is not None:
        items.append(cons[0])
        cons = cons[1]
    items.reverse()
    return items


class _CwdFoldState(NamedTuple):
    cwd: Path
    fully_modeled: bool
    # Cons list of (cwd, segment_is_conditional, chain_has_or, cwd_unknown)
    # per open "(".
    subshell_states: object
    segment: tuple[str, ...]
    segment_is_conditional: bool
    chain_has_or: bool
    # An earlier segment may have set CDPATH (never cleared: conservative).
    cdpath: bool = False
    # A directory change the walk cannot apply ran (or may have run) in this
    # shell — a CDPATH-searched `cd`, `pushd`/`popd`, `cd -`, `cd $DIR`, a
    # skipped conditional `cd` — so the remembered cwd is a guess and nothing
    # relative may be proven against it.
    cwd_unknown: bool = False
    # The operator before the current segment in its AND-OR list (``None``
    # for the list's first command), and the list's exit status so far when
    # statically known: together they say whether a conditional `cd` ran.
    pending_op: str | None = None
    chain_status: bool | None = None
    # The current segment follows a `|`: in bash it runs in a subshell.
    in_pipeline: bool = False


def _fold_cwd_state(state: _CwdFoldState, tokens: list[str]) -> _CwdFoldState:
    """Advance ``_effective_cwd_state``'s walk over ``tokens``."""
    cwd = state.cwd
    fully_modeled = state.fully_modeled
    subshell_states = state.subshell_states
    segment = list(state.segment)
    segment_is_conditional = state.segment_is_conditional
    chain_has_or = state.chain_has_or
    cdpath = state.cdpath
    cwd_unknown = state.cwd_unknown
    pending_op = state.pending_op
    chain_status = state.chain_status
    in_pipeline = state.in_pipeline

    def complete_segment() -> None:
        nonlocal fully_modeled, cwd_unknown
        if not _segment_cwd_is_modeled(segment, cwd, cdpath):
            fully_modeled = False
        # The remembered cwd is a guess once this shell ran a directory change
        # the walk cannot apply: a CDPATH-searched `cd`, `pushd`/`popd`,
        # `cd -`, `cd $DIR`, a flagged or launcher-prefixed `cd`, ...
        if _cd_is_cdpath_uncertain(segment, cdpath) or not _segment_cwd_is_modeled(
            segment, cwd, cdpath, directory_builtins_only=True
        ):
            cwd_unknown = True

    def segment_runs() -> bool | None:
        """Whether the current segment ran, as far as the text proves."""
        if pending_op is None:
            return True
        if chain_status is None:
            return None
        return chain_status == (pending_op == "&&")

    def advance_chain(runs: bool | None) -> None:
        nonlocal chain_status
        status = _simple_command_status(segment, cwd, cdpath) if segment else None
        if runs is True:
            chain_status = status
        elif runs is None and status != chain_status:
            chain_status = None

    def unapplied_cd(runs: bool | None) -> None:
        # A `cd` the walk does not apply: when it ran (`true && cd sub;
        # python a.py` runs Python in sub) and is not inside a pipeline, it
        # moves the shell; when it may have run, the cwd is a guess.
        nonlocal cwd, cwd_unknown, fully_modeled
        if runs is False:
            return
        status, target = _simple_cd_status(segment, cwd, cdpath)
        if status is not True or target == cwd:
            return
        if runs is True and not in_pipeline:
            cwd = target
        else:
            cwd_unknown = True
            fully_modeled = False

    def after_segment() -> None:
        nonlocal cdpath
        if not cdpath and _cdpath_may_be_set(" ".join(segment)):
            cdpath = True

    for token in tokens:
        if token in {"&&", "||"}:
            complete_segment()
            runs = segment_runs()
            advance_chain(runs)
            if in_pipeline:
                # `echo | cd sub && ...`: bash runs the cd in a subshell,
                # zsh in this shell.
                unapplied_cd(None)
            elif not segment_is_conditional:
                # The first segment in an AND-OR list always executes.
                cwd = _apply_cd(segment, cwd, cdpath)
            elif token == "&&" and not chain_has_or:
                # Reaching the matched command at the end of an uninterrupted
                # AND chain proves that each earlier segment in that chain ran
                # successfully. A mixed OR chain is ambiguous: for
                # ``true || cd sub && python a.py``, Python runs while cd does
                # not, so it is applied only when the text proves it ran.
                cwd = _apply_cd(segment, cwd, cdpath)
            else:
                unapplied_cd(runs)
            after_segment()
            segment = []
            segment_is_conditional = True
            pending_op = token
            in_pipeline = False
            if token == "||":
                chain_has_or = True
        elif token in {";", "\n"}:
            complete_segment()
            runs = segment_runs()
            if in_pipeline:
                unapplied_cd(None)
            elif not segment_is_conditional:
                cwd = _apply_cd(segment, cwd, cdpath)
            else:
                unapplied_cd(runs)
            after_segment()
            segment = []
            segment_is_conditional = False
            chain_has_or = False
            pending_op = None
            chain_status = None
            in_pipeline = False
        elif token == "|":
            # A cd in a pipeline does not reliably affect the parent. The
            # pipeline runs exactly when its first command does, so the
            # AND-OR state carries over to its last command.
            complete_segment()
            after_segment()
            segment = []
            in_pipeline = True
        elif token == "&":
            # A backgrounded command runs in a subshell and ends the list.
            complete_segment()
            after_segment()
            segment = []
            pending_op = None
            chain_status = None
            in_pipeline = False
        elif token == "(":
            complete_segment()
            after_segment()
            segment = []
            subshell_states = (
                (cwd, segment_is_conditional, chain_has_or, cwd_unknown,
                 pending_op, chain_status, in_pipeline),
                subshell_states,
            )
            # A subshell's first command runs whenever the subshell does, so
            # `a && (cd sub; python x.py)` runs Python in sub.
            segment_is_conditional = False
            chain_has_or = False
            pending_op = None
            chain_status = None
            in_pipeline = False
        elif token == ")":
            complete_segment()
            after_segment()
            segment = []
            if subshell_states is not None:
                (
                    (cwd, segment_is_conditional, chain_has_or, cwd_unknown,
                     pending_op, chain_status, in_pipeline),
                    subshell_states,
                ) = subshell_states
        else:
            segment.append(token)
    return _CwdFoldState(
        cwd,
        fully_modeled,
        subshell_states,
        tuple(segment),
        segment_is_conditional,
        chain_has_or,
        cdpath,
        cwd_unknown,
        pending_op,
        chain_status,
        in_pipeline,
    )


def _effective_cwd_state(
    bash_cmd: str, offset: int, initial_cwd: Path
) -> tuple[Path, bool]:
    """Resolve preceding ``cd`` commands and report cwd-provenance fidelity.

    Returns the inferred cwd plus a flag that is True only when every
    completed segment in the prefix was fully modeled. The flag is
    deliberately conservative — an unmodeled builtin inside an already
    closed subshell also clears it — because its only consumer is the
    accessor trust decision, where a false negative merely costs a
    redundant reminder.
    """
    state = _cwd_fold(bash_cmd, offset, initial_cwd)
    if state is None:
        return initial_cwd, False
    return state.cwd, state.fully_modeled


def _cwd_fold(bash_cmd: str, offset: int, initial_cwd: Path) -> _CwdFoldState | None:
    # The hook's CDPATH is part of the key: a cached walk must not outlive it.
    return _prefix_folds(bash_cmd).fold(
        offset,
        ("cwd", initial_cwd, _cdpath_env_set()),
        lambda: _CwdFoldState(initial_cwd, True, None, (), False, False),
        _fold_cwd_state,
    )


def _effective_cwd_unknown(bash_cmd: str, offset: int, initial_cwd: Path) -> bool:
    """True when a directory change before ``offset`` is not modeled (a
    CDPATH-searched ``cd``, ``pushd``/``popd``, ``cd -``, ``cd $DIR``, a
    flagged or skipped conditional ``cd``), so the inferred cwd is a guess:
    relative paths resolved against it prove nothing (an unlexable prefix
    counts as unknown too)."""
    state = _cwd_fold(bash_cmd, offset, initial_cwd)
    return state is None or state.cwd_unknown


def _known_io_cwd(
    bash_cmd: str, offset: int, initial_cwd: Path, effective_cwd: Path
) -> Path | None:
    """The directory a detection's relative I/O resolves against, or
    ``None`` when an unmodeled directory change made it a guess."""
    return None if _effective_cwd_unknown(bash_cmd, offset, initial_cwd) else effective_cwd


def _effective_cwd(bash_cmd: str, offset: int, initial_cwd: Path) -> Path:
    """Resolve preceding top-level ``cd`` commands for a command match."""
    cwd, _ = _effective_cwd_state(bash_cmd, offset, initial_cwd)
    return cwd


class _ControlFoldState(NamedTuple):
    depth: int
    # The current list's distinct top-level operators (`&&`, `||`), first-seen
    # order: callers only ask whether there are any and whether all agree.
    operators: tuple[str, ...]
    later_list: bool
    current_list_ambiguous: bool
    malformed: bool


_CONTROL_FOLD_INITIAL = _ControlFoldState(0, (), False, False, False)


def _fold_control_context(
    state: _ControlFoldState, tokens: list[str]
) -> _ControlFoldState:
    """Advance ``_top_level_control_context``'s walk over ``tokens``."""
    depth, operators, later_list, current_list_ambiguous, malformed = state
    for token in tokens:
        if token == "(":
            depth += 1
        elif token == ")":
            if depth == 0:
                malformed = True
            else:
                depth -= 1
        elif depth == 0 and token in {";", "\n"}:
            operators = ()
            later_list = True
            # A completed list is an execution boundary. Unsupported control
            # operators in an earlier list cannot make the next list's first
            # command conditional or uncertain.
            current_list_ambiguous = False
        elif depth == 0 and token in {"&&", "||"}:
            if token not in operators:
                operators += (token,)
        elif depth == 0 and token == "&":
            current_list_ambiguous = True
    return _ControlFoldState(
        depth, operators, later_list, current_list_ambiguous, malformed
    )


def _finish_control_context(
    state: _ControlFoldState | None,
) -> tuple[list[str], bool, bool]:
    if state is None:
        return [], False, True
    malformed = state.malformed or bool(state.depth)
    return list(state.operators), state.later_list, (
        state.current_list_ambiguous or malformed
    )


def _top_level_control_context(fragment: str) -> tuple[list[str], bool, bool]:
    """Return current-list operators, whether a later list exists, and ambiguity.

    The operators are the distinct ``&&``/``||`` of the current list.
    """
    tokens = _shell_tokens(fragment)
    if tokens is None:
        return _finish_control_context(None)
    return _finish_control_context(
        _fold_control_context(_CONTROL_FOLD_INITIAL, tokens)
    )


def _control_context_before(bash_cmd: str, offset: int) -> tuple[list[str], bool, bool]:
    """``_top_level_control_context(bash_cmd[:offset])`` from cached folds."""
    return _finish_control_context(
        _prefix_folds(bash_cmd).fold(
            offset,
            "control",
            lambda: _CONTROL_FOLD_INITIAL,
            _fold_control_context,
        )
    )


class _CommandPrefixFoldState(NamedTuple):
    malformed: bool  # an unmatched ``)`` made the prefix unreadable
    # The innermost current-command segment as a cons list, last token on
    # top, and whether its context is dynamic (inside a command substitution).
    segment: object
    dynamic: bool
    # Cons list of (segment, dynamic) for each enclosing open ``(``.
    outer: object


_COMMAND_PREFIX_FOLD_INITIAL = _CommandPrefixFoldState(False, None, False, None)


def _fold_command_prefix(
    state: _CommandPrefixFoldState, tokens: list[str]
) -> _CommandPrefixFoldState:
    """Advance ``_current_command_prefix``'s walk over ``tokens``."""
    if state.malformed:
        return state
    # Keep one current-command segment per subshell depth. The fragment ends at
    # the candidate, so a legitimate command inside ``( ... )`` necessarily
    # has an unmatched opening parenthesis here. Command substitutions remain
    # conservative because their child context is marked dynamic.
    _, segment, dynamic, outer = state
    for token in tokens:
        if token == "(":
            command_substitution = segment is not None and segment[0].endswith("$")
            outer = ((segment, dynamic), outer)
            segment = None
            dynamic = dynamic or command_substitution
        elif token == ")":
            if outer is None:
                return _CommandPrefixFoldState(True, None, False, None)
            (segment, dynamic), outer = outer
            # A completed compound command is not an execution wrapper for a
            # later token in the same simple command.
            segment = ("__mycelium_compound_command__", segment)
        elif token in {";", "\n", "&&", "||", "|", "&"}:
            segment = None
        else:
            segment = (token, segment)
    return _CommandPrefixFoldState(False, segment, dynamic, outer)


def _finish_command_prefix(
    state: _CommandPrefixFoldState | None,
) -> list[str] | None:
    if state is None or state.malformed or state.dynamic:
        return None
    return _cons_items(state.segment)


def _current_command_prefix(fragment: str) -> list[str] | None:
    """Return tokens before a candidate in its current simple command."""
    tokens = _shell_tokens(fragment)
    if tokens is None:
        return None
    return _finish_command_prefix(
        _fold_command_prefix(_COMMAND_PREFIX_FOLD_INITIAL, tokens)
    )


def _command_prefix_before(bash_cmd: str, offset: int) -> list[str] | None:
    """``_current_command_prefix(bash_cmd[:offset])`` from cached folds."""
    return _finish_command_prefix(
        _prefix_folds(bash_cmd).fold(
            offset,
            "command_prefix",
            lambda: _COMMAND_PREFIX_FOLD_INITIAL,
            _fold_command_prefix,
        )
    )


_ASSIGNMENT_RX = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$")
_EXECUTION_WRAPPERS = {
    "command",
    "env",
    "time",
    "exec",
    "nice",
    "timeout",
    "conda",
    "uv",
    "poetry",
}


def _consume_value_option(
    tokens: list[str], index: int, value_options: set[str]
) -> int | None:
    """Consume one option plus its separate value, failing if it is absent."""
    if tokens[index] not in value_options:
        return None
    return index + 2 if index + 1 < len(tokens) else -1


def _resolve_wrapper_directory(value: str, cwd: Path) -> Path | None:
    """Resolve a static wrapper cwd, rejecting dynamic or unusable targets."""
    if not value or any(marker in value for marker in ("$", "`")):
        return None
    target = _expanded_static_path(value)
    if target is None:
        return None
    if not target.is_absolute():
        target = cwd / target
    lexical = Path(os.path.abspath(target))
    # chdir follows each symlink before a later `..`; abspath collapses `..`
    # textually. When the two disagree the real directory is not the lexical
    # one, so decline rather than guess. Every component must exist (chdir
    # fails on a missing one) and a glob word is not the directory used.
    if ".." in target.parts:
        if any(c in value for c in "*?["):
            return None
        scripts_dir = str(Path(__file__).resolve().parent)
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        import mycelium_guards

        if mycelium_guards.same_file(target, lexical) is not True:
            return None
    target = lexical
    if not target.is_dir() or not os.access(target, os.X_OK):
        return None
    return target


def _consume_execution_wrapper(
    tokens: list[str], index: int, cwd: Path
) -> tuple[int, Path] | None:
    """Return the next wrapper index/cwd, or ``None`` on misuse.

    ``tokens`` contains only text before the candidate interpreter. Therefore
    consuming the complete prefix proves that every preceding token is wrapper
    syntax and that the interpreter is the command those wrappers will execute.
    """
    wrapper = Path(tokens[index]).name
    index += 1

    if wrapper == "command":
        while index < len(tokens):
            token = tokens[index]
            if token in {"-v", "-V", "--help"}:
                return None
            if token == "--":
                next_index = index + 1 if index + 1 < len(tokens) else len(tokens)
                return next_index, cwd
            if token == "-p":
                index += 1
                continue
            break
        return index, cwd

    if wrapper == "env":
        value_options = {"-u", "--unset"}
        flag_options = {"-i", "-0", "--ignore-environment", "--null"}
        chdirs = 0
        while index < len(tokens):
            token = tokens[index]
            if token in {"--help", "--version"}:
                return None
            if token in {"-C", "--chdir"} or token.startswith("--chdir=") or (
                token.startswith("-C") and token != "-C"
            ):
                chdirs += 1
                if chdirs > 1:
                    # Which base a second -C resolves against is not portable.
                    return None
            if token in {"-S", "--split-string"} or token.startswith(
                ("-S", "--split-string=")
            ):
                # env expands this value into multiple argv entries. Without
                # reconstructing that command, a later interpreter token may
                # merely be an argument to the expanded executable.
                return None
            if token in {"-C", "--chdir"}:
                if index + 1 >= len(tokens):
                    return None
                updated_cwd = _resolve_wrapper_directory(tokens[index + 1], cwd)
                if updated_cwd is None:
                    return None
                cwd = updated_cwd
                index += 2
                continue
            if token.startswith("--chdir=") or (
                token.startswith("-C") and token != "-C"
            ):
                value = token.split("=", 1)[1] if "=" in token else token[2:]
                updated_cwd = _resolve_wrapper_directory(value, cwd)
                if updated_cwd is None:
                    return None
                cwd = updated_cwd
                index += 1
                continue
            consumed = _consume_value_option(tokens, index, value_options)
            if consumed == -1:
                return None
            if consumed is not None:
                index = consumed
                continue
            if any(token.startswith(f"{option}=") for option in value_options):
                index += 1
                continue
            if token in flag_options:
                index += 1
                continue
            if token == "--":
                next_index = index + 1 if index + 1 < len(tokens) else len(tokens)
                return next_index, cwd
            if _ASSIGNMENT_RX.match(token):
                index += 1
                continue
            break
        return index, cwd

    if wrapper == "time":
        value_options = {"-f", "--format", "-o", "--output"}
        flag_options = {
            "-p",
            "--portability",
            "-a",
            "--append",
            "-v",
            "--verbose",
            "--quiet",
        }
        while index < len(tokens):
            token = tokens[index]
            consumed = _consume_value_option(tokens, index, value_options)
            if consumed == -1:
                return None
            if consumed is not None:
                index = consumed
                continue
            if any(token.startswith(f"{option}=") for option in value_options):
                index += 1
                continue
            if token in flag_options:
                index += 1
                continue
            if token == "--":
                next_index = index + 1 if index + 1 < len(tokens) else len(tokens)
                return next_index, cwd
            break
        return index, cwd

    if wrapper == "exec":
        while index < len(tokens):
            token = tokens[index]
            if token == "-a":
                if index + 1 >= len(tokens):
                    return None
                index += 2
                continue
            if token.startswith("--argv0="):
                index += 1
                continue
            if token == "--":
                next_index = index + 1 if index + 1 < len(tokens) else len(tokens)
                return next_index, cwd
            if re.fullmatch(r"-[cl]+", token):
                index += 1
                continue
            break
        return index, cwd

    if wrapper == "nice":
        while index < len(tokens):
            token = tokens[index]
            if token in {"--help", "--version"}:
                return None
            if token in {"-n", "--adjustment"}:
                if index + 1 >= len(tokens):
                    return None
                index += 2
                continue
            if token.startswith("--adjustment=") or re.fullmatch(r"-\d+", token):
                index += 1
                continue
            if token == "--":
                next_index = index + 1 if index + 1 < len(tokens) else len(tokens)
                return next_index, cwd
            if token.startswith("-"):
                return None
            break
        return index, cwd

    if wrapper == "timeout":
        value_options = {"-k", "--kill-after", "-s", "--signal"}
        flag_options = {"--foreground", "--preserve-status", "--verbose"}
        while index < len(tokens):
            token = tokens[index]
            if token in {"--help", "--version"}:
                return None
            consumed = _consume_value_option(tokens, index, value_options)
            if consumed == -1:
                return None
            if consumed is not None:
                index = consumed
                continue
            if any(token.startswith(f"{option}=") for option in value_options):
                index += 1
                continue
            if token in flag_options:
                index += 1
                continue
            if token == "--":
                index += 1
                break
            if token.startswith("-"):
                return None
            break
        # timeout requires a duration before the command it executes.
        if index >= len(tokens):
            return None
        return index + 1, cwd

    if wrapper in {"conda", "uv", "poetry"}:
        if index >= len(tokens) or tokens[index] != "run":
            return None
        index += 1
        value_options = {
            "conda": {"-n", "--name", "-p", "--prefix"},
            "uv": {
                "--project",
                "--python",
                "--with",
                "--with-editable",
                "--with-requirements",
                "--env-file",
            },
            "poetry": set(),
        }[wrapper]
        cwd_option = {"conda": "--cwd", "uv": "--directory"}.get(wrapper)
        while index < len(tokens):
            token = tokens[index]
            if token in {"-h", "--help", "-V", "--version"}:
                return None
            if cwd_option and token == cwd_option:
                if index + 1 >= len(tokens):
                    return None
                updated_cwd = _resolve_wrapper_directory(tokens[index + 1], cwd)
                if updated_cwd is None:
                    return None
                cwd = updated_cwd
                index += 2
                continue
            if cwd_option and token.startswith(f"{cwd_option}="):
                updated_cwd = _resolve_wrapper_directory(token.split("=", 1)[1], cwd)
                if updated_cwd is None:
                    return None
                cwd = updated_cwd
                index += 1
                continue
            consumed = _consume_value_option(tokens, index, value_options)
            if consumed == -1:
                return None
            if consumed is not None:
                index = consumed
                continue
            if any(token.startswith(f"{option}=") for option in value_options):
                index += 1
                continue
            if token == "--":
                next_index = index + 1 if index + 1 < len(tokens) else len(tokens)
                return next_index, cwd
            if token.startswith("-"):
                index += 1
                continue
            break
        return index, cwd

    return None


def _prefix_execution_cwd(prefix: list[str], initial_cwd: Path) -> Path | None:
    """Return the cwd when a prefix is only assignments/execution wrappers."""
    index = 0
    while index < len(prefix) and _ASSIGNMENT_RX.match(prefix[index]):
        index += 1
    if index == len(prefix):
        return initial_cwd

    saw_wrapper = False
    cwd = initial_cwd
    while index < len(prefix):
        if Path(prefix[index]).name not in _EXECUTION_WRAPPERS:
            return None
        saw_wrapper = True
        consumed = _consume_execution_wrapper(prefix, index, cwd)
        if consumed is None or consumed[0] <= index:
            return None
        index, cwd = consumed
    return cwd if saw_wrapper else None


def _command_effective_cwd(
    bash_cmd: str, offset: int, initial_cwd: Path
) -> Path | None:
    """Return the candidate command cwd, or ``None`` if execution is unproven."""
    prefix = _command_prefix_before(bash_cmd, offset)
    if prefix is None:
        return None
    base_cwd = _effective_cwd(bash_cmd, offset, initial_cwd)
    return _prefix_execution_cwd(prefix, base_cwd)


def _simple_command_status(
    segment: list[str], cwd: Path, cdpath: bool = False
) -> bool | None:
    """Return a statically knowable simple-command status, if available."""
    if _cd_is_cdpath_uncertain(segment, cdpath):
        return None  # `CDPATH=x cd run`: the prefix assignment counts too
    segment = _strip_assignments(segment)
    if segment[:1] == ["command"]:
        segment = segment[1:]
    if not segment:
        return None
    name = Path(segment[0]).name
    if len(segment) == 1 and name == "false":
        return False
    if len(segment) == 1 and name in {"true", ":"}:
        return True
    status, _ = _simple_cd_status(segment, cwd, cdpath)
    return status


def _touches_cwd(segment: list[str]) -> bool:
    stripped = _strip_assignments(segment)
    return bool(stripped) and Path(stripped[0]).name in {
        "cd", "pushd", "popd", "source", ".", "eval"
    }


class _OrFoldState(NamedTuple):
    failed: bool
    cwd: Path
    segment: tuple[str, ...]
    # The current list's completed alternatives, summarized: the final
    # status check reads them with the cwd they were completed under, which
    # only a completed list (that also clears them) can change.
    alternatives: int
    alternatives_failed: bool
    alternatives_touch_cwd: bool
    operators_are_or: bool
    cdpath: bool = False  # an earlier segment may have set CDPATH


def _fold_or_prefix(state: _OrFoldState, tokens: list[str]) -> _OrFoldState:
    """Advance the pure-OR proof over ``tokens``."""
    if state.failed:
        return state
    cwd = state.cwd
    segment = list(state.segment)
    alternatives = state.alternatives
    alternatives_failed = state.alternatives_failed
    alternatives_touch_cwd = state.alternatives_touch_cwd
    operators_are_or = state.operators_are_or
    cdpath = state.cdpath
    for token in tokens:
        if token in {"(", ")"}:
            return state._replace(failed=True)
        if token in {";", "\n", "&&", "||", "|", "&"}:
            this_cdpath = cdpath
            cdpath = cdpath or _cdpath_may_be_set(" ".join(segment))
        if token in {";", "\n"}:
            if not alternatives:
                status, target = _simple_cd_status(segment, cwd, this_cdpath)
                if status is True:
                    cwd = target
            elif alternatives_touch_cwd or _touches_cwd(segment):
                # A completed conditional list may have changed the parent
                # shell's cwd, but the one overall status supplied to this
                # hook cannot say which branch ran. Refuse to infer a later
                # relative fallback.
                return state._replace(failed=True)
            segment = []
            alternatives = 0
            alternatives_failed = True
            alternatives_touch_cwd = False
            operators_are_or = True
        elif token in {"&&", "||", "|", "&"}:
            alternatives += 1
            alternatives_failed = (
                alternatives_failed
                and _simple_command_status(segment, cwd, this_cdpath) is False
            )
            alternatives_touch_cwd = alternatives_touch_cwd or _touches_cwd(segment)
            operators_are_or = operators_are_or and token == "||"
            segment = []
        else:
            segment.append(token)
    return _OrFoldState(
        False,
        cwd,
        tuple(segment),
        alternatives,
        alternatives_failed,
        alternatives_touch_cwd,
        operators_are_or,
        cdpath,
    )


def _or_prefix_is_proven_failed(
    bash_cmd: str, offset: int, initial_cwd: Path
) -> bool:
    """Prove that every alternative before a pure-OR candidate failed.

    ``segment`` ends as the wrapper/assignment prefix of the candidate itself;
    only the completed alternatives before its final || determine whether it
    ran. Each must have a statically known failure status.
    """
    return _or_fold_proves(
        _prefix_folds(bash_cmd).fold(
            offset,
            ("or", initial_cwd, _cdpath_env_set()),
            lambda: _OrFoldState(False, initial_cwd, (), 0, True, False, True),
            _fold_or_prefix,
        )
    )


def _or_fold_proves(state: _OrFoldState | None) -> bool:
    return (
        state is not None
        and not state.failed
        and state.operators_are_or
        and state.alternatives > 0
        and state.alternatives_failed
    )


class _AndFoldState(NamedTuple):
    failed: bool
    saw_operator: bool
    segment: tuple[str, ...]
    cwd: Path


def _fold_and_prefix(state: _AndFoldState, tokens: list[str]) -> _AndFoldState:
    """Advance the pure-AND proof over ``tokens``."""
    if state.failed:
        return state
    saw_operator = state.saw_operator
    segment = list(state.segment)
    cwd = state.cwd
    for token in tokens:
        if token in {"(", ")", ";", "\n", "||", "|", "&"}:
            return state._replace(failed=True)
        if token == "&&":
            saw_operator = True
            if _simple_command_status(segment, cwd) is not True:
                return state._replace(failed=True)
            _, cwd = _simple_cd_status(segment, cwd)
            segment = []
        else:
            segment.append(token)
    return _AndFoldState(False, saw_operator, tuple(segment), cwd)


def _and_prefix_is_proven_successful(
    bash_cmd: str, offset: int, initial_cwd: Path
) -> bool:
    """Prove that every simple command before a pure-AND candidate succeeded."""
    return _and_fold_proves(
        _prefix_folds(bash_cmd).fold(
            offset,
            ("and", initial_cwd, _cdpath_env_set()),
            lambda: _AndFoldState(False, False, (), initial_cwd),
            _fold_and_prefix,
        )
    )


def _and_fold_proves(state: _AndFoldState | None) -> bool:
    return state is not None and not state.failed and state.saw_operator


def _list_operators_after(bash_cmd: str, offset: int) -> list[str] | None:
    """Operators after ``offset`` in its AND-OR list; ``None`` if unusable."""
    operators = _prefix_folds(bash_cmd).list_operators_after(offset)
    if operators is not _UNANSWERED:
        return operators
    operators, has_later_list, ambiguous = _top_level_control_context(
        bash_cmd[offset:]
    )
    return None if has_later_list or ambiguous else operators


_TOP_LIST_SPLIT_RX = re.compile(r"&&|\|\||;|(?<![<>|])&(?![>&])")
_TOP_PIPE_SPLIT_RX = re.compile(r"(?<!>)\|&?")
_HEREDOC_OP_RX = re.compile(r"<<-?")
_HEREDOC_UNSUPPORTED_BRACE_OR_KEYWORD_RX = re.compile(
    r"(?:^|[ \t;&|!()])\{(?=$|[ \t;\n])"
    r"|(?:^|[ \t;&|()])\}(?=$|[ \t;&|<>])"
    r"|(?:^|&&|\|\||[;|\n])[ \t]*(?:(?:!|time)[ \t]+)*repeat\b"
)
_HEREDOC_DISALLOWED_BUILTINS = frozenset(
    {"source", ".", "eval", "exec", "exit", "return", "repeat", "trap"}
)
_SAFE_HEREDOC_SET_SHORT = frozenset("eux")
_SAFE_HEREDOC_SET_O_NAMES = frozenset({"errexit", "nounset", "pipefail", "xtrace"})
# Strict positive allowlist for single-line `|| { ...; }` error-logging
# fallback brace groups (`exit <1..255>` is handled separately outside pipelines).
_OR_BRACE_SAFE_CMDS = frozenset({
    "tail", "head", "cat", "cut", "grep", "egrep", "fgrep", "wc", "ls",
    "echo", "printf", "true", "false", ":",
})
_TRAP_WORD_RX = re.compile(r"(?<![A-Za-z0-9_])trap(?![A-Za-z0-9_])")
_PARAM_ASSIGN_OR_ERROR_EXPANSION_RX = re.compile(
    r"\$\{(?:[A-Za-z_][A-Za-z0-9_]*|[0-9]+|[@*#?$!-]):?[?=]"
)


def _is_safe_heredoc_set(raw_words: list[str], arg_start: int) -> bool:
    """Return True iff a `set` builtin invocation in a heredoc-containing
    command uses ONLY allowlisted execution flags (``-e``, ``-u``, ``-x``,
    ``-o errexit|nounset|pipefail|xtrace``).

    Rejects bare ``set``, ``-n``/``noexec``, ``+...``, ``--``, positional
    arguments, and unparseable words. Every accepted ``set`` invocation
    establishes ``min_abort_offset`` so matches after it require ``bash_exit == 0``.
    """
    n_words = len(raw_words)
    if arg_start >= n_words:
        return False
    idx = arg_start
    while idx < n_words:
        tok = _decode_shell_word(raw_words[idx])
        if tok is None or len(tok) < 2 or not tok.startswith("-") or tok.startswith("--"):
            return False
        flags = tok[1:]
        takes_o = flags[-1] == "o"
        letters = flags[:-1] if takes_o else flags
        if any(ch not in _SAFE_HEREDOC_SET_SHORT for ch in letters):
            return False
        if takes_o:
            if idx + 1 >= n_words:
                return False
            opt_name = _decode_shell_word(raw_words[idx + 1])
            if opt_name not in _SAFE_HEREDOC_SET_O_NAMES:
                return False
            idx += 2
        else:
            idx += 1
    return True


def _split_unquoted_semis_and_pipes(text: str) -> list[tuple[str, str | None]] | None:
    """Split a single-line brace-group body on unquoted, unescaped ``;`` and ``|``.

    Returns ``[(segment_text, trailing_sep), ...]`` where ``trailing_sep`` is
    ``";"`` or ``"|"`` for every separator and ``None`` for the final tail, or
    ``None`` on unclosed quotes or a trailing lone backslash.
    """
    parts: list[tuple[str, str | None]] = []
    buf: list[str] = []
    quote: str | None = None
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if quote is None:
            if ch == "\\":
                if i + 1 >= n:
                    return None
                buf.append(ch)
                buf.append(text[i + 1])
                i += 2
                continue
            if ch in ("'", '"'):
                quote = ch
                buf.append(ch)
                i += 1
                continue
            if ch in (";", "|"):
                parts.append(("".join(buf), ch))
                buf = []
                i += 1
                continue
            buf.append(ch)
            i += 1
        elif quote == "'":
            buf.append(ch)
            if ch == "'":
                quote = None
            i += 1
        else:
            if ch == "\\":
                if i + 1 >= n:
                    return None
                buf.append(ch)
                buf.append(text[i + 1])
                i += 2
                continue
            buf.append(ch)
            if ch == '"':
                quote = None
            i += 1
    if quote is not None:
        return None
    parts.append(("".join(buf), None))
    return parts


def _parse_or_brace_simple_command(segment: str) -> list[str] | None:
    """Tokenize one simple command inside a validated ``|| { ...; }`` fallback,
    allowing only diagnostic fd duplications (``>&2``, ``1>&2``, ``2>&1``, ``>&1``)
    or ``/dev/null`` sinks (``>/dev/null``, ``1>/dev/null``, ``2>/dev/null``,
    ``&>/dev/null``) and rejecting any other redirection or stray shell syntax."""
    words: list[str] = []
    index = 0
    length = len(segment)
    try:
        while index < length:
            while index < length and segment[index] in " \t":
                index += 1
            if index >= length:
                break
            if segment[index] in ";\n|)#&" or segment.startswith(("<(", ">("), index):
                return None
            operator = _REDIRECTION_OPERATOR_RX.match(segment, index)
            if operator is not None:
                full_op = operator.group(0)
                index = operator.end()
                while index < length and segment[index] in " \t":
                    index += 1
                if index >= length:
                    return None
                end = _shell_word_end(segment, index)
                if end is None or end == index:
                    return None
                target = _decode_shell_word(segment[index:end])
                if target is None:
                    return None
                if full_op in (">&", "1>&", "2>&"):
                    if target not in ("1", "2"):
                        return None
                elif full_op in (">", "1>", "2>", "&>"):
                    if target != "/dev/null":
                        return None
                else:
                    return None
                index = end
                continue
            end = _shell_word_end(segment, index)
            if end is None or end == index:
                return None
            words.append(segment[index:end])
            index = end
    except RecursionError:
        return None
    return words


def _validate_or_error_brace_body(inner: str) -> bool:
    """Validate the body of a single-line ``|| { ...; exit <1..255>; }`` fallback.

    Enforces strict POSIX syntax (requiring an unquoted, unescaped terminating
    ``;`` and forbidding empty segments like ``;;`` or ``| ;``), a positive
    read-only diagnostic command allowlist for any preceding commands, and a
    mandatory final non-piped ``exit <1..255>`` so entering the fallback always
    aborts the shell with a nonzero exit code (never masking a redirection or
    script failure into exit 0). Rejects prefix variable assignments and
    file-writing redirections.
    """
    pairs = _split_unquoted_semis_and_pipes(inner)
    if pairs is None or len(pairs) < 2:
        return False
    # Require an unquoted, unescaped `;` terminating the body before `}` with
    # only optional horizontal whitespace after it.
    tail_seg, tail_sep = pairs[-1]
    if tail_sep is not None or tail_seg.strip(" \t") != "":
        return False
    if pairs[-2][1] != ";":
        return False

    cmds = pairs[:-1]
    last_idx = len(cmds) - 1
    prev_sep: str | None = None
    for pos, (seg, sep) in enumerate(cmds):
        stripped = seg.strip(" \t")
        if not stripped:
            return False
        raw_words = _parse_or_brace_simple_command(stripped)
        if not raw_words:
            return False
        if _PREFIX_ASSIGNMENT_RX.match(raw_words[0]):
            return False
        decoded_words: list[str] = []
        for raw_w in raw_words:
            dec = _decode_shell_word(raw_w)
            if dec is None:
                return False
            decoded_words.append(dec)
        cmd = decoded_words[0]
        if pos == last_idx:
            # The final command MUST be a non-piped `exit <1..255>`.
            if cmd != "exit" or prev_sep == "|" or sep != ";":
                return False
            if len(decoded_words) != 2:
                return False
            arg = decoded_words[1]
            if not (1 <= len(arg) <= 3) or not arg.isascii() or not arg.isdigit():
                return False
            code = int(arg)
            if not (1 <= code <= 255):
                return False
        elif cmd in _OR_BRACE_SAFE_CMDS:
            if cmd == "printf":
                # Reject bash `printf -v VAR ...` which mutates shell variables in-process.
                for a in decoded_words[1:]:
                    if a == "--":
                        break
                    if a == "-v" or a.startswith("-v"):
                        return False
        else:
            return False
        prev_sep = sep
    return True


def _blank_safe_or_error_brace_groups(
    text: str,
) -> tuple[str, tuple[tuple[int, int], ...] | None]:
    """Replace validated single-line ``|| { <safe body>; exit <1..255>; }``
    fallback brace groups with a same-length POSIX no-op ``" :   ..."`` while
    preserving exact byte offsets.

    Returns ``(rewritten_text, guarded_spans)`` where ``guarded_spans`` is
    ``None`` when no fallback group was blanked, or a tuple of ``(seg_start,
    or_start)`` character ranges naming each simple command (containing no
    unquoted ``|``, ``&&``, or earlier ``||``) directly guarded by a blanked
    ``|| { ...; exit <1..255>; }`` fallback. Unrecognized or malformed brace
    groups are left untouched so downstream structural checks fail closed.
    """
    if "||" not in text or "{" not in text:
        return text, None
    n = len(text)
    out = list(text)
    guarded_spans: list[tuple[int, int]] = []
    seg_start = 0
    seg_has_ctrl = False
    has_trap_word: bool | None = None
    quote: str | None = None
    at_word_start = True
    i = 0
    while i < n:
        ch = text[i]
        if quote is None:
            if ch == "\\" and i + 1 < n:
                if text[i + 1] != "\n":
                    at_word_start = False
                i += 2
                continue
            if ch in ("'", '"'):
                quote = ch
                at_word_start = False
                i += 1
                continue
            if ch == "#" and at_word_start:
                while i < n and text[i] != "\n":
                    i += 1
                continue
            if ch in (";", "\n"):
                seg_start = i + 1
                seg_has_ctrl = False
                at_word_start = True
                i += 1
                continue
            if ch == "&":
                if i + 1 < n and text[i + 1] == "&":
                    seg_has_ctrl = True
                    at_word_start = True
                    i += 2
                    continue
                prev_c = text[i - 1] if i > 0 else ""
                next_c = text[i + 1] if i + 1 < n else ""
                if prev_c not in (">", "<") and next_c != ">":
                    seg_has_ctrl = True
                    at_word_start = True
                i += 1
                continue
            if ch == "|" and i + 1 < n and text[i + 1] == "|":
                p = i + 2
                while p < n and text[p] in " \t":
                    p += 1
                if (
                    not seg_has_ctrl
                    and p < n
                    and text[p] == "{"
                    and p + 1 < n
                    and text[p + 1] in " \t"
                ):
                    brace_start = p
                    q: str | None = None
                    j = brace_start + 1
                    bad = False
                    brace_end = -1
                    while j < n:
                        c = text[j]
                        if q is None:
                            if c == "\\" and j + 1 < n:
                                if text[j + 1] in ("\n", "\r"):
                                    bad = True
                                    break
                                j += 2
                                continue
                            if c in ("\n", "\r", "{", "(", ")", "`", "#"):
                                bad = True
                                break
                            if c == "$" and j + 1 < n and text[j + 1] in ("(", "["):
                                bad = True
                                break
                            if c == "<" and j + 1 < n and text[j + 1] == "<":
                                bad = True
                                break
                            if c == "|" and j + 1 < n and text[j + 1] == "|":
                                bad = True
                                break
                            if c == "&":
                                prev_c = text[j - 1] if j > brace_start else ""
                                next_c = text[j + 1] if j + 1 < n else ""
                                if prev_c in (">", "<") or next_c == ">":
                                    j += 1
                                    continue
                                bad = True
                                break
                            if c in ("'", '"'):
                                q = c
                                j += 1
                                continue
                            if c == "}":
                                brace_end = j
                                break
                            j += 1
                        elif q == "'":
                            if c in ("\n", "\r"):
                                bad = True
                                break
                            if c == "'":
                                q = None
                            j += 1
                        else:
                            if c == "\\" and j + 1 < n:
                                if text[j + 1] in ("\n", "\r"):
                                    bad = True
                                    break
                                j += 2
                                continue
                            if c in ("\n", "\r", "`"):
                                bad = True
                                break
                            if c == "$" and j + 1 < n and text[j + 1] in ("(", "["):
                                bad = True
                                break
                            if c == '"':
                                q = None
                            j += 1
                    if not bad and q is None and brace_end > brace_start + 3:
                        # Require end-of-line, `;`, or whitespace-separated `#` comment after `}`
                        # (`}#comment` without intervening space is a single shell word, not a close brace).
                        after = brace_end + 1
                        while after < n and text[after] in " \t":
                            after += 1
                        valid_after = (
                            after >= n
                            or text[after] in (";", "\n")
                            or (text[after] == "#" and after > brace_end + 1)
                        )
                        if valid_after:
                            inner = text[brace_start + 1 : brace_end]
                            if not _line_has_param_error_or_assign_expansion(inner):
                                ok = _validate_or_error_brace_body(inner)
                                if ok:
                                    if has_trap_word is None:
                                        has_trap_word = bool(_TRAP_WORD_RX.search(text))
                                    if has_trap_word:
                                        ok = False
                                if ok:
                                    span_len = brace_end - brace_start + 1
                                    out[brace_start : brace_end + 1] = list(
                                        " :" + " " * (span_len - 2)
                                    )
                                    guarded_spans.append((seg_start, i))
                                    seg_has_ctrl = True
                                    i = brace_end + 1
                                    at_word_start = True
                                    continue
                seg_has_ctrl = True
                i += 2
                at_word_start = True
                continue
            if ch == "|":
                seg_has_ctrl = True
                at_word_start = True
                i += 1
                continue
            at_word_start = ch in " \t\n;|&()"
            i += 1
        elif quote == "'":
            if ch == "'":
                quote = None
            i += 1
        else:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                quote = None
            i += 1
    if quote is not None or not guarded_spans:
        return text, None
    return "".join(out), tuple(guarded_spans)
_PARAM_ERROR_EXPANSION_RX = re.compile(
    r"\$\{(?:[A-Za-z_][A-Za-z0-9_]*|[0-9]+|[@*#?$!-]):?\?"
)


def _strip_single_quoted_for_param_scan(nc_line: str) -> str:
    """Replace single-quoted and backslash-escaped literals with spaces while
    keeping unquoted and double-quoted parameter expansions intact."""
    active: list[str] = []
    quote: str | None = None
    index = 0
    length = len(nc_line)
    while index < length:
        char = nc_line[index]
        if quote is None:
            if char == "\\" and index + 1 < length:
                active.append("  ")
                index += 2
                continue
            if char == "'":
                quote = "'"
                active.append(" ")
                index += 1
                continue
            if char == '"':
                quote = '"'
                active.append('"')
                index += 1
                continue
            active.append(char)
            index += 1
        elif quote == "'":
            if char == "'":
                quote = None
            active.append(" ")
            index += 1
        else:
            if char == "\\" and index + 1 < length:
                active.append("  ")
                index += 2
                continue
            if char == '"':
                quote = None
            active.append(char)
            index += 1
    return "".join(active)


def _line_has_param_error_expansion(nc_line: str) -> bool:
    """True when ``nc_line`` (comments already stripped) contains an active
    ``${VAR:?err}`` or ``${VAR?err}`` expansion outside single quotes."""
    if "?" not in nc_line or "${" not in nc_line:
        return False
    return bool(_PARAM_ERROR_EXPANSION_RX.search(_strip_single_quoted_for_param_scan(nc_line)))


def _line_has_param_error_or_assign_expansion(nc_line: str) -> bool:
    """True when ``nc_line`` contains an active ``${VAR:?err}``, ``${VAR?err}``,
    ``${VAR:=val}``, or ``${VAR=val}`` expansion outside single quotes."""
    if "${" not in nc_line or ("?" not in nc_line and "=" not in nc_line):
        return False
    return bool(
        _PARAM_ASSIGN_OR_ERROR_EXPANSION_RX.search(_strip_single_quoted_for_param_scan(nc_line))
    )


@functools.lru_cache(maxsize=4)
def _trim_trailing_blank_lines(text: str) -> str:
    """Strip trailing empty or spaces/tabs-only lines in O(N) time."""
    end = len(text)
    while end > 0:
        nl = text.rfind("\n", 0, end)
        if nl < 0:
            break
        if text[nl + 1 : end].strip(" \t"):
            break
        end = nl
    return text[:end]


def _heredoc_op_has_valid_prefix(raw_line: str, op_start: int) -> bool:
    """Whether ``<<`` at ``op_start`` is preceded by line start, whitespace,
    a control separator, or a standalone numeric fd (not ``cd<<EOF``)."""
    if op_start == 0:
        return True
    prev = raw_line[op_start - 1]
    if prev in " \t;|&(":
        return True
    if prev.isdigit():
        k = op_start - 1
        while k > 0 and raw_line[k - 1].isdigit():
            k -= 1
        return k == 0 or raw_line[k - 1] in " \t;|&("
    return False


def _audit_heredoc_line_commands(top_line: str, raw_line: str) -> tuple[bool, bool]:
    """Return ``(disallowed, requires_zero_exit)`` for one non-body line of a
    heredoc-containing command.

    Allowlists safe ``set`` flags (``-e``, ``-u``, ``-x``, ``-o errexit|nounset|pipefail|xtrace``)
    and reports ``requires_zero_exit=True`` whenever any supported ``set`` invocation appears.
    """
    enables_abort = False
    list_bounds = [0]
    for match in _TOP_LIST_SPLIT_RX.finditer(top_line):
        list_bounds.extend((match.start(), match.end()))
    list_bounds.append(len(top_line))
    for i in range(0, len(list_bounds), 2):
        l_start, l_end = list_bounds[i], list_bounds[i + 1]
        pipe_bounds = [l_start]
        for pmatch in _TOP_PIPE_SPLIT_RX.finditer(top_line, l_start, l_end):
            pipe_bounds.extend((pmatch.start(), pmatch.end()))
        pipe_bounds.append(l_end)
        for j in range(0, len(pipe_bounds), 2):
            p_start, p_end = pipe_bounds[j], pipe_bounds[j + 1]
            stage_raw = raw_line[p_start:p_end]
            if not stage_raw.strip():
                continue
            raw_words = _raw_shell_words(stage_raw)
            if raw_words is None:
                return True, False
            idx = 0
            n_words = len(raw_words)
            while idx < n_words:
                raw_word = raw_words[idx]
                if _PREFIX_ASSIGNMENT_RX.match(raw_word):
                    idx += 1
                    continue
                word = _decode_shell_word(raw_word)
                if word is None:
                    return True, False
                if word == "!":
                    idx += 1
                    continue
                if word in _BUILTIN_LAUNCHER_PREFIXES:
                    launcher = word
                    idx += 1
                    if launcher == "time":
                        while idx < n_words:
                            opt = _decode_shell_word(raw_words[idx])
                            if opt == "-p":
                                idx += 1
                            elif opt == "--":
                                idx += 1
                                break
                            else:
                                break
                    elif launcher == "command":
                        stopped = False
                        while idx < n_words:
                            opt = _decode_shell_word(raw_words[idx])
                            if opt == "--":
                                idx += 1
                                break
                            if opt and opt.startswith("-") and opt != "-":
                                flags = set(opt[1:])
                                if not flags or flags - {"p", "V", "v"}:
                                    break
                                if flags & {"V", "v"}:
                                    stopped = True
                                    break
                                idx += 1
                                continue
                            break
                        if stopped:
                            break
                    else:  # builtin
                        if idx < n_words and _decode_shell_word(raw_words[idx]) == "--":
                            idx += 1
                    continue
                if word == "set":
                    if not _is_safe_heredoc_set(raw_words, idx + 1):
                        return True, False
                    enables_abort = True
                    break
                if word in _HEREDOC_DISALLOWED_BUILTINS:
                    return True, False
                break
    return False, enables_abort


def _line_has_disallowed_shell_command(top_line: str, raw_line: str) -> bool:
    """True when any simple command on a non-body line of a heredoc-containing
    command invokes a disallowed control/sourcing builtin or cannot be decoded."""
    disallowed, _ = _audit_heredoc_line_commands(top_line, raw_line)
    return disallowed


def _audit_non_heredoc_blanked_command(
    rewritten: str, guarded_spans: tuple[tuple[int, int], ...]
) -> tuple[str | None, int | None, tuple[tuple[int, int], ...] | None]:
    """Audit a non-heredoc command in which a ``|| { ...; exit <1..255>; }``
    group was blanked, using the same whole-command structural and builtin
    audit as heredoc-containing commands (catching ``exit``, ``set -n``,
    shell-word-concatenated ``tr""ap``, ``eval``, ``source``, etc.), requiring
    ``bash_exit == 0`` (``min_abort_offset = -1``), and restricting execution
    credit strictly to matches inside ``guarded_spans``."""
    import io_observer

    if "\r" in rewritten:
        return None, None, None
    reading = io_observer.read_shell(rewritten)
    if (
        reading.uncertain
        or reading.unterminated
        or reading.bodies
        or any(reading.open_at_start)
    ):
        return None, None, None
    unquoted = _unquoted_shell_text(rewritten)
    no_comments = _command_without_comments(rewritten)
    if unquoted is None or no_comments is None:
        return None, None, None
    unquoted_lines = unquoted.split("\n")
    no_comments_lines = no_comments.split("\n")
    if len(unquoted_lines) != len(reading.lines) or len(no_comments_lines) != len(reading.lines):
        return None, None, None
    for ln, raw_line in enumerate(reading.lines):
        masked_line = reading.masked[ln]
        top_line = reading.top[ln]
        if masked_line is None or top_line is None:
            return None, None, None
        if raw_line.endswith("\\"):
            return None, None, None
        u_line = unquoted_lines[ln]
        nc_line = no_comments_lines[ln]
        if any(ch == "#" and masked_line[idx] != "#" for idx, ch in enumerate(u_line)):
            return None, None, None
        if (
            masked_line.rstrip(" \t").endswith(("&&", "||", "|", "|&"))
            or u_line.rstrip(" \t").endswith(("&&", "||", "|", "|&"))
            or nc_line.rstrip(" \t").endswith(("&&", "||", "|", "|&"))
        ):
            return None, None, None
        if "<<<" in u_line or "<<<" in masked_line:
            return None, None, None
        if _HEREDOC_UNSUPPORTED_BRACE_OR_KEYWORD_RX.search(u_line):
            return None, None, None
        if _line_has_param_error_expansion(nc_line):
            return None, None, None
        disallowed, _ = _audit_heredoc_line_commands(top_line, nc_line)
        if disallowed:
            return None, None, None
    return rewritten, -1, guarded_spans


@functools.lru_cache(maxsize=4)
def _execution_proof_shell_view(
    bash_cmd: str,
) -> tuple[str | None, int | None, tuple[tuple[int, int], ...] | None]:
    """Return ``(shell_text, min_abort_offset, guarded_spans)`` for execution-proof analysis.

    Blanks proven-safe heredoc bodies AND validated single-line
    ``|| { <safe body>; exit <1..255>; }`` error-logging fallback brace groups
    while preserving exact character offsets. When any fallback group is blanked:
      - ``min_abort_offset = -1`` requires ``bash_exit == 0`` for the whole command,
      - ``guarded_spans`` restricts execution credit strictly to simple commands
        directly guarded by a blanked ``|| { ...; exit <1..255>; }`` fallback
        (preventing unguarded earlier/later commands whose redirections failed
        from receiving false execution credit).
    """
    if "<<" not in bash_cmd:
        rewritten, guarded_spans = _blank_safe_or_error_brace_groups(bash_cmd)
        if guarded_spans is None:
            return rewritten, None, None
        return _audit_non_heredoc_blanked_command(rewritten, guarded_spans)
    import io_observer

    reading = io_observer.read_shell(bash_cmd)
    if reading.uncertain or reading.unterminated:
        return None, None, None
    if not reading.bodies:
        unquoted_raw = _unquoted_shell_text(bash_cmd)
        if unquoted_raw is None or "<<" in unquoted_raw:
            return None, None, None
        rewritten, guarded_spans = _blank_safe_or_error_brace_groups(bash_cmd)
        if guarded_spans is None:
            return rewritten, None, None
        return _audit_non_heredoc_blanked_command(rewritten, guarded_spans)
    if "\r" in bash_cmd or any(reading.open_at_start):
        return None, None, None
    bodies_per_line: dict[int, int] = {}
    for body in reading.bodies:
        if not body.closed or body.context or not body.clean_line:
            return None, None, None
        bodies_per_line[body.opener_line] = bodies_per_line.get(body.opener_line, 0) + 1
        if not body.quoted:
            for body_line in reading.lines[body.first : body.last]:
                if "$" in body_line or "`" in body_line or body_line.endswith("\\"):
                    return None, None, None
    lines = list(reading.lines)
    for body in reading.bodies:
        for line_no in range(body.first, body.last + 1):
            lines[line_no] = " " * len(lines[line_no])
    blanked = "\n".join(lines)
    if len(blanked) != len(bash_cmd):
        return None, None, None
    blanked, guarded_spans = _blank_safe_or_error_brace_groups(blanked)
    if len(blanked) != len(bash_cmd):
        return None, None, None
    blanked_lines = blanked.split("\n")
    unquoted_blanked = _unquoted_shell_text(blanked)
    no_comments_blanked = _command_without_comments(blanked)
    if unquoted_blanked is None or no_comments_blanked is None:
        return None, None, None
    unquoted_lines = unquoted_blanked.split("\n")
    no_comments_lines = no_comments_blanked.split("\n")
    if len(unquoted_lines) != len(reading.lines) or len(no_comments_lines) != len(reading.lines):
        return None, None, None
    min_abort_offset: int | None = -1 if guarded_spans is not None else None
    line_offset = 0
    for ln, raw_line in enumerate(reading.lines):
        cur_line_offset = line_offset
        line_offset += len(raw_line) + 1
        masked_line = reading.masked[ln]
        top_line = reading.top[ln]
        if masked_line is None or top_line is None:
            if unquoted_lines[ln].strip():
                return None, None, None
            continue
        if raw_line.endswith("\\"):
            return None, None, None
        u_line = unquoted_lines[ln]
        nc_line = no_comments_lines[ln]
        b_line = blanked_lines[ln]
        # Fail closed when `read_shell` treated a `#` after escaped whitespace
        # (`report\ #1; exit 0`) as a comment while POSIX comment stripping did not.
        if any(ch == "#" and masked_line[idx] != "#" for idx, ch in enumerate(u_line)):
            return None, None, None
        if (
            masked_line.rstrip(" \t").endswith(("&&", "||", "|", "|&"))
            or u_line.rstrip(" \t").endswith(("&&", "||", "|", "|&"))
            or nc_line.rstrip(" \t").endswith(("&&", "||", "|", "|&"))
        ):
            return None, None, None
        if "<<<" in u_line or "<<<" in masked_line:
            return None, None, None
        if _HEREDOC_UNSUPPORTED_BRACE_OR_KEYWORD_RX.search(u_line):
            return None, None, None
        if _line_has_param_error_expansion(nc_line):
            return None, None, None
        u_matches = list(_HEREDOC_OP_RX.finditer(u_line))
        expected = bodies_per_line.get(ln, 0)
        if (
            len(u_matches) != expected
            or len(_HEREDOC_OP_RX.findall(masked_line)) != expected
            or len(_HEREDOC_OP_RX.findall(top_line)) != expected
        ):
            return None, None, None
        for match in u_matches:
            if not _heredoc_op_has_valid_prefix(raw_line, match.start()):
                return None, None, None
            pos = match.end()
            while pos < len(raw_line) and raw_line[pos] in " \t":
                pos += 1
            if pos >= len(raw_line) or raw_line[pos] == "#":
                return None, None, None
        # When a safe `|| { ...; }` fallback group on this line was blanked, pass
        # the updated top-line view so `_audit_heredoc_line_commands` sees `:` instead
        # of the already-validated brace group.
        eff_top = u_line if b_line != raw_line else top_line
        disallowed, enables_abort = _audit_heredoc_line_commands(eff_top, nc_line)
        if disallowed:
            return None, None, None
        if enables_abort and (min_abort_offset is None or cur_line_offset < min_abort_offset):
            min_abort_offset = cur_line_offset
    return blanked, min_abort_offset, guarded_spans


def _shell_text_for_execution_proof(bash_cmd: str) -> str | None:
    """Return ``bash_cmd`` with proven-safe heredoc bodies and validated
    ``|| { ...; }`` fallback groups blanked to exact-offset equivalents, or
    ``None`` to fail closed."""
    return _execution_proof_shell_view(bash_cmd)[0]


_shell_text_for_execution_proof.cache_clear = _execution_proof_shell_view.cache_clear  # type: ignore[attr-defined]


# Whole-command views every candidate match consults: cache them per command
# instead of rescanning the command once per match.
@functools.lru_cache(maxsize=4)
def _command_without_comments(bash_cmd: str) -> str | None:
    return _strip_unquoted_shell_comments(bash_cmd)


@functools.lru_cache(maxsize=4)
def _has_unsupported_shell_structure(bash_cmd: str) -> bool:
    shell_text = _shell_text_for_execution_proof(bash_cmd)
    if shell_text is None:
        return True
    unquoted_shell = _unquoted_shell_text(shell_text)
    return unquoted_shell is None or bool(
        RX_UNSUPPORTED_SHELL_STRUCTURE.search(unquoted_shell)
    )


def _match_is_proven_executed(
    bash_cmd: str, offset: int, bash_exit: int | None, initial_cwd: Path
) -> bool:
    """Conservatively decide whether a textual script match actually ran."""
    shell_text, min_abort_offset, guarded_spans = _execution_proof_shell_view(bash_cmd)
    if shell_text is None:
        return False
    if min_abort_offset is not None and offset > min_abort_offset and bash_exit != 0:
        return False
    if guarded_spans is not None and not any(
        start <= offset < end for start, end in guarded_spans
    ):
        return False
    if shell_text[offset : offset + 1] != bash_cmd[offset : offset + 1]:
        return False
    command_without_comments = _command_without_comments(shell_text)
    if command_without_comments is None:
        return False
    if command_without_comments[offset : offset + 1] != shell_text[offset : offset + 1]:
        return False
    if _has_unsupported_shell_structure(bash_cmd):
        return False
    if _command_effective_cwd(shell_text, offset, initial_cwd) is None:
        return False
    before_ops, _, before_ambiguous = _control_context_before(shell_text, offset)
    if before_ambiguous:
        return False
    if not before_ops:
        # The first command in an AND-OR list always executes.
        return True
    trimmed = _trim_trailing_blank_lines(command_without_comments)
    if offset >= len(trimmed):
        return False
    after_ops = _list_operators_after(trimmed, offset)
    if after_ops is None:
        # The overall exit status belongs to a later list or an unsupported
        # compound construct, so it cannot prove this conditional branch ran.
        return False
    all_ops = before_ops + after_ops
    if all(operator == "&&" for operator in all_ops):
        return bash_exit == 0 or _and_prefix_is_proven_successful(
            shell_text, offset, initial_cwd
        )
    if all(operator == "||" for operator in all_ops):
        # A nonzero final status proves every OR alternative ran and failed.
        # A successful list is normally ambiguous, but a final fallback is
        # still proven to run when every preceding alternative has a known
        # failure (notably ``cd missing || python a.py``).
        return (bash_exit is not None and bash_exit != 0) or _or_prefix_is_proven_failed(
            shell_text, offset, initial_cwd
        )
    return False


def _runner_word(match: re.Match[str]) -> str | None:
    """Return a decoded runner command word, or ``None`` for a near miss.

    A bare ``x.sh`` is resolved through PATH rather than the cwd, so direct
    execution counts only for a word containing a directory separator. An
    unquoted shell variable assignment (``S=analysis/run.sh``) is never a
    runner executable.
    """
    raw = match.group("runner_exe")
    if _PREFIX_ASSIGNMENT_RX.match(raw):
        return None
    word = _decode_shell_word(raw)
    if word is None:
        return None
    name = Path(word).name
    if name in _SHELL_RUNNER_NAMES or name in _PIPELINE_RUNNER_NAMES:
        return word
    if name.endswith((".sh", ".bash")) and "/" in word:
        return word
    return None


class _RunnerRun(NamedTuple):
    """What one runner invocation executes.

    ``entry`` is the entry-point path as written (resolved against the
    invocation cwd) and ``source`` a descriptive pseudo-source when no entry
    file can be named; exactly one is set. ``run_dir`` is the directory the
    runner executes the workflow in when an option changes it
    (``snakemake --directory``, ``sbatch --chdir``), else ``None``;
    ``run_dir_unknown`` marks configuration outside argv (a Snakemake
    profile) that may move the run somewhere this parser cannot see.
    """

    entry: str | None
    source: str | None
    run_dir: str | None = None
    run_dir_unknown: bool = False


# Shell options form a small, closed set. Model it completely: an option
# outside it makes the shell exit with an error before running anything, so
# an unknown option is not execution evidence.
_SHELL_EXECUTING_SHORT = {
    "bash": frozenset("abefhkmptuvxBCEHPTilr"),
    # POSIX set options plus the login/privileged flags sh, dash, ksh, and
    # zsh all accept.
    "default": frozenset("abCefhiklmpuvx"),
}
# -c runs inline source, -n and -D only parse, -s reads the script from stdin.
_SHELL_NONEXECUTING_SHORT = frozenset("cnsD")
_BASH_EXECUTING_LONG = frozenset(
    {
        "--debugger",
        "--login",
        "--noediting",
        "--noprofile",
        "--norc",
        "--posix",
        "--restricted",
        "--verbose",
    }
)
_BASH_VALUE_LONG = frozenset({"--rcfile", "--init-file"})
_SHELL_SCRIPT_SUFFIXES = (".sh", ".bash")
# `set -o` and `shopt -s` names across Bash 3.2 (macOS) through 5.3. Bash
# exits before reading the script when `-o`/`-O` names anything else.
_BASH_SET_O_NAMES = frozenset(
    {
        "allexport", "braceexpand", "emacs", "errexit", "errtrace",
        "functrace", "hashall", "histexpand", "history", "ignoreeof",
        "interactive-comments", "keyword", "monitor", "noclobber", "noexec",
        "noglob", "nolog", "notify", "nounset", "onecmd", "physical",
        "pipefail", "posix", "privileged", "verbose", "vi", "xtrace",
    }
)
_BASH_SHOPT_NAMES = frozenset(
    {
        "array_expand_once", "assoc_expand_once", "autocd",
        "bash_source_fullpath", "cdable_vars", "cdspell", "checkhash",
        "checkjobs", "checkwinsize", "cmdhist", "compat31", "compat32",
        "compat40", "compat41", "compat42", "compat43", "compat44",
        "complete_fullquote", "direxpand", "dirspell", "dotglob", "execfail",
        "expand_aliases", "extdebug", "extglob", "extquote", "failglob",
        "force_fignore", "globasciiranges", "globskipdots", "globstar",
        "gnu_errfmt", "histappend", "histreedit", "histverify",
        "hostcomplete", "huponexit", "inherit_errexit", "interactive_comments",
        "lastpipe", "lithist", "localvar_inherit", "localvar_unset",
        "login_shell", "mailwarn", "no_empty_cmd_completion", "nocaseglob",
        "nocasematch", "noexpand_translation", "nullglob",
        "patsub_replacement", "progcomp", "progcomp_alias", "promptvars",
        "restricted_shell", "shift_verbose", "sourcepath", "varredir_close",
        "xpg_echo",
    }
)
# `sh` is bash in POSIX mode on macOS and dash on Debian; accept either's
# `set -o` names. zsh and ksh have large, version-specific option sets, so
# only their no-exec spelling is checked.
_SH_SET_O_NAMES = _BASH_SET_O_NAMES | frozenset({"debug", "interactive", "stdin"})
_SHELL_SET_O_NAMES = {"bash": _BASH_SET_O_NAMES, "sh": _SH_SET_O_NAMES, "dash": _SH_SET_O_NAMES}


def _shell_option_is_noexec(name: str) -> bool:
    """``-o noexec`` (zsh also spells it ``NO_EXEC``) parses without running."""
    return name.lower().replace("_", "") == "noexec"


def _shell_runner_script(shell: str, args: list[str]) -> str | None:
    """Return the script a shell argv executes, if it runs one."""
    executing_short = _SHELL_EXECUTING_SHORT.get(
        shell, _SHELL_EXECUTING_SHORT["default"]
    )
    index = 0
    while index < len(args):
        token = args[index]
        if token in {"--", "-"}:
            # A lone `-` ends option processing exactly like `--`.
            index += 1
            break
        if token.startswith("--"):
            if shell != "bash":
                return None
            if token in _BASH_VALUE_LONG:
                index += 2
            elif token in _BASH_EXECUTING_LONG:
                index += 1
            else:
                # --help, --version, --dump-strings, --dump-po-strings,
                # --pretty-print, and unknown options all exit without
                # running the script.
                return None
            continue
        if len(token) > 1 and token[0] in "-+":
            sign, flags = token[0], token[1:]
            takes_value = flags[-1] in "oO"
            letters = flags[:-1] if takes_value else flags
            if not letters.isalpha() and letters:
                return None
            if sign == "-" and _SHELL_NONEXECUTING_SHORT & set(letters):
                return None
            if set(letters) - executing_short:
                return None
            if takes_value:
                if index + 1 >= len(args):
                    return None
                value = args[index + 1]
                if flags[-1] == "O":
                    # shopt names exist only in bash.
                    if shell != "bash" or value not in _BASH_SHOPT_NAMES:
                        return None
                else:
                    if sign == "-" and _shell_option_is_noexec(value):
                        return None
                    known = _SHELL_SET_O_NAMES.get(shell)
                    if known is not None and value not in known:
                        return None
                index += 2
            else:
                index += 1
            continue
        break
    if index >= len(args):
        return None
    script = args[index]
    return script if script.endswith(_SHELL_SCRIPT_SUFFIXES) else None


_SNAKEMAKE_NONEXECUTING_LONG = frozenset(
    {
        "--archive",
        "--bash-completion",
        "--cleanup-metadata",
        "--cleanup-shadow",
        "--cm",
        "--conda-cleanup-envs",
        "--conda-cleanup-pkgs",
        "--conda-create-envs-only",
        "--containerize",
        "--create-envs-only",
        "--d3dag",
        "--dag",
        "--delete-all-output",
        "--delete-temp-output",
        "--detailed-summary",
        "--draft-notebook",
        "--dry-run",
        "--dryrun",
        "--export-cwl",
        "--filegraph",
        "--generate-unit-tests",
        "--help",
        "--lc",
        "--li",
        "--lint",
        "--list",
        "--list-changes",
        "--list-code-changes",
        "--list-conda-envs",
        "--list-input-changes",
        "--list-params-changes",
        "--list-rules",
        "--list-target-rules",
        "--list-untracked",
        "--list-version-changes",
        "--lp",
        "--lt",
        "--lu",
        "--lv",
        "--print-compilation",
        "--report",
        "--rulegraph",
        "--summary",
        "--touch",
        "--unlock",
        "--version",
    }
)
# Boolean short options that may be clustered (`-np`, `-pk`). A cluster made
# only of these letters is parsed; anything else is left as an option value.
_SNAKEMAKE_FLAG_SHORT = frozenset("nprkFSDlthv")
_SNAKEMAKE_NONEXECUTING_SHORT = frozenset("nSDlthv")
# Value options whose value changes what runs or where. Snakemake's built-in
# `dryrun` and `touch` executors are the dry-run and --touch modes.
_SNAKEMAKE_VALUE_OPTIONS = {
    "-s": "snakefile",
    "--snakefile": "snakefile",
    "-d": "directory",
    "--directory": "directory",
    "-e": "executor",
    "--executor": "executor",
    "--profile": "profile",
    "--workflow-profile": "workflow_profile",
}
_SNAKEMAKE_NONEXECUTING_EXECUTORS = frozenset({"dryrun", "touch"})
_SNAKEMAKE_DEFAULT_SNAKEFILES = (
    "Snakefile",
    "snakefile",
    "workflow/Snakefile",
    "workflow/snakefile",
)


_SNAKEMAKE_PROFILE_FILE_RX = re.compile(r"(?:profile|config)(?:\.v\d+\+)?\.yaml")
# A top-level YAML `key: value` line; nested keys are indented and skipped.
_SNAKEMAKE_PROFILE_LINE_RX = re.compile(
    r"""^["']?(?P<key>[A-Za-z][A-Za-z0-9_-]*)["']?[ \t]*:[ \t]*(?P<value>.*)$"""
)
_PROFILE_FALSE_VALUES = frozenset({"", "false", "no", "off", "0", "null", "~", "none"})


def _snakemake_user_profile_roots() -> list[Path]:
    """Every user/site config dir Snakemake's appdirs may search, any OS."""
    home = Path.home()
    roots = [
        home / ".config" / "snakemake",
        home / "Library" / "Application Support" / "snakemake",
        Path("/etc/xdg/snakemake"),
        Path("/Library/Application Support/snakemake"),
    ]
    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg:
        roots.insert(0, Path(xdg) / "snakemake")
    return roots


def _snakemake_profile_files(location: Path) -> list[Path]:
    if location.is_file():
        return [location]
    try:
        return [
            child
            for child in location.iterdir()
            if _SNAKEMAKE_PROFILE_FILE_RX.fullmatch(child.name) and child.is_file()
        ]
    except OSError:
        return []


def _profile_settings(content: str) -> dict[str, list[str]]:
    """Top-level profile keys (normalized to CLI spelling) and their values."""
    settings: dict[str, list[str]] = {}
    for line in content.splitlines():
        match = _SNAKEMAKE_PROFILE_LINE_RX.match(line)
        if match is None:
            continue
        value = match.group("value").split(" #", 1)[0].strip().strip("'\"")
        key = match.group("key").replace("_", "-")
        settings.setdefault(key, []).append(value)
    return settings


def _snakemake_profile_overrides(
    profiles: list[str],
    workflow_profile: str | None,
    cwd: Path,
    snakefile: str | None,
    env: dict[str, str | None],
) -> dict[str, list[str]] | None:
    """Return the settings active profiles apply, or ``None`` when an active
    profile cannot be inspected.

    Mirrors snakemake.cli: ``--profile`` (else ``$SNAKEMAKE_PROFILE``; the
    value ``none`` disables both) is a path or a name searched in the cwd and
    the user/site config dirs; the workflow profile defaults to ``default``
    under ``profiles/`` beside the cwd or the Snakefile unless ``none``.
    Every candidate location is inspected and every value kept, so a
    divergence from Snakemake's own choice can only leave the run
    unresolved, never wrong.
    """
    if not profiles and "SNAKEMAKE_PROFILE" in env:
        env_profile = env["SNAKEMAKE_PROFILE"]
        if env_profile is None:
            return None
        if env_profile:
            profiles = [env_profile]
    files: list[Path] = []
    for profile in profiles:
        if profile == "none":
            continue
        path = Path(profile)
        if not path.is_absolute():
            path = cwd / path
        if path.exists():
            candidates = [path]
        else:
            candidates = [
                root / profile
                for root in [cwd, *_snakemake_user_profile_roots()]
                if (root / profile).exists()
            ]
        found = [f for candidate in candidates for f in _snakemake_profile_files(candidate)]
        if not found:
            return None
        files.extend(found)
    if workflow_profile != "none":
        name = workflow_profile or "default"
        candidates = [Path(name), Path("profiles") / name]
        if snakefile:
            candidates.append(Path(snakefile).parent / "profiles" / name)
        # Snakemake stops at the first existing candidate (erroring if it
        # holds no profile file); inspecting all of them is a safe superset.
        for candidate in candidates:
            location = candidate if candidate.is_absolute() else cwd / candidate
            if location.exists():
                files.extend(_snakemake_profile_files(location))
    settings: dict[str, list[str]] = {}
    for profile_file in files:
        try:
            content = profile_file.read_bytes()[: 1024 * 1024]
        except OSError:
            return None
        for key, values in _profile_settings(
            content.decode("utf-8", errors="replace")
        ).items():
            settings.setdefault(key, []).extend(values)
    return settings


def _snakemake_detection(
    args: list[str], cwd: Path, env: dict[str, str | None]
) -> _RunnerRun | None:
    """Describe an executing snakemake argv, or ``None`` for a non-run.

    Snakemake resolves the Snakefile in the invocation directory and only
    then changes into ``--directory`` (snakemake.api.WorkflowApi), so the
    entry stays cwd-relative while the workflow's I/O uses the directory.
    """
    values: dict[str, str] = {}
    profiles: list[str] = []
    index = 0
    while index < len(args):
        token = args[index]
        name, has_value, value = token.partition("=")
        if token.startswith("--"):
            if name in _SNAKEMAKE_NONEXECUTING_LONG:
                return None
            if name in _SNAKEMAKE_VALUE_OPTIONS:
                if not has_value:
                    if index + 1 >= len(args):
                        return None
                    value = args[index + 1]
                    index += 1
                values[_SNAKEMAKE_VALUE_OPTIONS[name]] = value
                if name == "--profile":
                    profiles.append(value)
        elif token in _SNAKEMAKE_VALUE_OPTIONS:
            if index + 1 >= len(args):
                return None
            values[_SNAKEMAKE_VALUE_OPTIONS[token]] = args[index + 1]
            index += 1
        elif (
            len(token) > 1
            and token[0] == "-"
            and token[1:].isalpha()
            and set(token[1:]) <= _SNAKEMAKE_FLAG_SHORT
        ):
            if _SNAKEMAKE_NONEXECUTING_SHORT & set(token[1:]):
                return None
        elif len(token) > 2 and token[:2] in _SNAKEMAKE_VALUE_OPTIONS:
            values[_SNAKEMAKE_VALUE_OPTIONS[token[:2]]] = token[2:]
        index += 1
    if values.get("executor") in _SNAKEMAKE_NONEXECUTING_EXECUTORS:
        return None
    snakefile = values.get("snakefile")
    default_snakefile = next(
        (c for c in _SNAKEMAKE_DEFAULT_SNAKEFILES if (cwd / c).is_file()), None
    )
    overrides = _snakemake_profile_overrides(
        profiles,
        values.get("workflow_profile"),
        cwd,
        snakefile or default_snakefile,
        env,
    )
    if overrides is not None:
        # Profile keys are command-line options; the same modes run nothing.
        # Merge order across profiles is not modelled, so a mode decides only
        # when every active value agrees: a disagreement keeps the run.
        for key, settings in overrides.items():
            if f"--{key}" in _SNAKEMAKE_NONEXECUTING_LONG and all(
                value.lower() not in _PROFILE_FALSE_VALUES for value in settings
            ):
                return None
        executors = overrides.get("executor", [])
        if (
            "executor" not in values
            and executors
            and all(value in _SNAKEMAKE_NONEXECUTING_EXECUTORS for value in executors)
        ):
            return None
    run_dir = values.get("directory")
    run_dir_unknown = run_dir is None and (
        overrides is None or "directory" in overrides
    )
    if not snakefile:
        if overrides is None or "snakefile" in overrides:
            # A profile may name the Snakefile; do not hash a guessed one.
            return _RunnerRun(
                None,
                "# Snakemake workflow run (Snakefile set by a profile)",
                run_dir,
                run_dir_unknown,
            )
        snakefile = default_snakefile
    if snakefile:
        return _RunnerRun(snakefile, None, run_dir, run_dir_unknown)
    return _RunnerRun(
        None,
        "# Snakemake workflow run (no Snakefile found)",
        run_dir,
        run_dir_unknown,
    )


_NEXTFLOW_GLOBAL_VALUE_OPTIONS = {"-C", "-c", "-config", "-log", "-syslog", "-trace"}
_NEXTFLOW_GLOBAL_FLAG_OPTIONS = {"-q", "-quiet", "-bg", "-background", "-d", "-dockerize"}
_NEXTFLOW_NONEXECUTING_RUN_OPTIONS = {"-h", "-help", "-preview", "-stub", "-stub-run"}


def _nextflow_sets_main_script(pipeline_dir: Path) -> bool:
    """Whether ``manifest.mainScript`` may name an entry other than main.nf."""
    try:
        config = (pipeline_dir / "nextflow.config").read_bytes()[:1024 * 1024]
    except OSError:
        return False
    return b"mainScript" in config


def _nextflow_detection(args: list[str], cwd: Path) -> _RunnerRun | None:
    """Describe ``nextflow run``; any other subcommand is not a run."""
    index = 0
    while index < len(args):
        token = args[index]
        if token in _NEXTFLOW_GLOBAL_VALUE_OPTIONS:
            index += 2
        elif token in _NEXTFLOW_GLOBAL_FLAG_OPTIONS or token.startswith("-D"):
            index += 1
        else:
            break
    if index >= len(args) or args[index] != "run":
        return None
    run_args = args[index + 1 :]
    if any(token in _NEXTFLOW_NONEXECUTING_RUN_OPTIONS for token in run_args):
        return None
    if not run_args or run_args[0].startswith("-"):
        return _RunnerRun(None, "# Nextflow pipeline run")
    pipeline = run_args[0]
    if pipeline.endswith(".nf"):
        return _RunnerRun(pipeline, None)
    if (cwd / pipeline / "main.nf").is_file() and not _nextflow_sets_main_script(
        cwd / pipeline
    ):
        return _RunnerRun(str(Path(pipeline) / "main.nf"), None)
    return _RunnerRun(None, f"# Nextflow pipeline run: {pipeline}")


# DVC (3.x) parses its command line with argparse defaults: a long option
# may be any unambiguous prefix (`--dr` is `--dry`), and short flags cluster
# (`-fh` is `-f -h`). Only `repro`, `exp run` (`experiments run`) and
# `stage add --run` run stages now; `queue start` runs them later, in DVC's
# own workers, which no hook brackets.
_DVC_GLOBAL_LONG = {"--quiet": False, "--verbose": False, "--help": False,
                    "--version": False, "--cd": True, "--wait-for-lock": False,
                    "--cprofile": False, "--cprofile-dump": True, "--yappi": False,
                    "--yappi-separate-threads": False, "--viztracer": False,
                    "--viztracer-depth": True, "--viztracer-async": False,
                    "--instrument": False, "--instrument-open": False, "--pdb": False}
_DVC_GLOBAL_SHORT = {"q": False, "v": False, "h": False, "V": False}
_DVC_REPRO_LONG = {"--force": False, "--interactive": False, "--single-item": False,
                   "--pipeline": False, "--all-pipelines": False, "--recursive": False,
                   "--downstream": False, "--force-downstream": False, "--pull": False,
                   "--allow-missing": False, "--dry": False, "--keep-going": False,
                   "--ignore-errors": False, "--glob": False, "--no-commit": False,
                   "--no-run-cache": False, "--help": False}
_DVC_REPRO_SHORT = {"f": False, "i": False, "s": False, "p": False, "P": False,
                    "R": False, "k": False, "h": False}
_DVC_EXP_RUN_LONG = {**_DVC_REPRO_LONG, "--name": True, "--set-param": True,
                     "--queue": False, "--run-all": False, "--jobs": True, "--temp": False,
                     "--copy-paths": True, "--message": True, "--no-hydra": False}
_DVC_EXP_RUN_SHORT = {**_DVC_REPRO_SHORT, "n": True, "S": True, "j": True, "C": True,
                      "m": True}
_DVC_STAGE_ADD_LONG = {"--name": True, "--deps": True, "--outs": True,
                       "--outs-no-cache": True, "--outs-persist": True,
                       "--outs-persist-no-cache": True, "--metrics": True,
                       "--metrics-no-cache": True, "--plots": True, "--plots-no-cache": True,
                       "--params": True, "--wdir": True, "--desc": True, "--force": False,
                       "--always-changed": False, "--run": False, "--help": False}
_DVC_STAGE_ADD_SHORT = {"n": True, "d": True, "o": True, "O": True, "m": True, "M": True,
                        "p": True, "w": True, "f": False, "h": False}
_DVC_GROUP_LONG = {"--quiet": False, "--verbose": False, "--help": False}
_DVC_GROUP_SHORT = {"q": False, "v": False, "h": False}


class _DvcLevel(NamedTuple):
    options: list[str]
    positionals: list[str]
    index: int


def _dvc_parse(
    args: list[str],
    long_opts: dict[str, bool],
    short_opts: dict[str, bool],
    *,
    stop_at_positional: bool,
    strict: bool = True,
    positional_indices: list[int] | None = None,
    cd_indices: list[tuple[int, str | None]] | None = None,
) -> _DvcLevel | None:
    """One argparse level of a DVC command line, or ``None`` when DVC would
    run nothing there: help or a version, or (``strict``) an option it does
    not accept. Long options resolve as argparse does (exact, else a unique
    prefix). Options keep their order; ``--cd`` is also kept as
    ``--cd=<dir>``. With ``stop_at_positional`` the first positional ends
    the level (a subcommand, or `stage add`'s command)."""
    options: list[str] = []
    positionals: list[str] = []
    index = 0
    while index < len(args):
        token = args[index]
        if token == "--":
            if positional_indices is not None:
                positional_indices.extend(range(index + 1, len(args)))
            positionals.extend(args[index + 1:])
            return _DvcLevel(options, positionals, len(args))
        if token.startswith("--"):
            name, has_value, value = token.partition("=")
            matches = [o for o in long_opts if o.startswith(name)]
            if name in long_opts:
                resolved = name
            elif len(matches) == 1:
                resolved = matches[0]
            elif strict:
                return None  # unknown or ambiguous: argparse exits with an error
            else:
                resolved = name
            if resolved in ("--help", "--version"):
                return None
            takes_value = long_opts.get(resolved, False)
            if takes_value and not has_value:
                if index + 1 >= len(args):
                    return None if strict else _DvcLevel(options, positionals, len(args))
                value = args[index + 1]
            options.append(resolved)
            if resolved == "--cd":
                options.append("--cd=" + value)
                if cd_indices is not None:
                    cd_indices.append((index, name) if has_value else (index + 1, None))
            index += 2 if takes_value and not has_value else 1
            continue
        if token.startswith("-") and len(token) > 1:
            consumed = 1
            for offset, letter in enumerate(token[1:]):
                if letter in ("h", "V") and letter in short_opts:
                    return None
                if letter not in short_opts and strict:
                    return None
                options.append("-" + letter)
                if short_opts.get(letter):
                    if offset == len(token) - 2:
                        consumed = 2  # the value is the next word
                    break  # the rest of the cluster is the value
            index += consumed
            continue
        if stop_at_positional:
            return _DvcLevel(options, positionals + [token], index)
        if positional_indices is not None:
            positional_indices.append(index)
        positionals.append(token)
        index += 1
    return _DvcLevel(options, positionals, index)


def _dvc_detection(args: list[str], cwd: Path) -> _RunnerRun | None:
    """Describe a DVC command that runs stages now, or ``None``. The entry
    is the ``dvc.yaml`` named by the only target (a file, a folder holding
    one, or ``file:stage``), or the one in the run directory when there is
    no target. A bare stage name, two targets, or a run over several
    pipelines (`-P`, `-R`, `--run-all`) names no single file."""
    top = _dvc_parse(args, _DVC_GLOBAL_LONG, _DVC_GLOBAL_SHORT, stop_at_positional=True)
    if top is None:
        return None
    cds = [o.split("=", 1)[1] for o in top.options if o.startswith("--cd=")]
    run_dir = cds[-1] if cds else None  # argparse keeps the last
    rest = args[top.index:]
    command = rest[:1]
    level: _DvcLevel | None
    if command == ["repro"]:
        level = _dvc_parse(rest[1:], _DVC_REPRO_LONG, _DVC_REPRO_SHORT,
                           stop_at_positional=False)
    elif command in (["exp"], ["experiments"], ["stage"]):
        group = _dvc_parse(rest[1:], _DVC_GROUP_LONG, _DVC_GROUP_SHORT,
                           stop_at_positional=True)
        if group is None:
            return None
        sub = rest[1 + group.index:]
        if command != ["stage"] and sub[:1] == ["run"]:
            level = _dvc_parse(sub[1:], _DVC_EXP_RUN_LONG, _DVC_EXP_RUN_SHORT,
                               stop_at_positional=False)
        elif command == ["stage"] and sub[:1] == ["add"]:
            level = _dvc_parse(sub[1:], _DVC_STAGE_ADD_LONG, _DVC_STAGE_ADD_SHORT,
                               stop_at_positional=True, strict=False)
            if level is None or "--run" not in level.options:
                return None
            level = _DvcLevel(level.options, [], level.index)  # the rest is its command
        else:
            return None
    else:
        return None
    if level is None:
        return None
    options, targets = set(level.options), level.positionals
    if "--dry" in options or ("--queue" in options and "--run-all" not in options):
        return None
    base = cwd
    if run_dir is not None:
        resolved = _resolve_runner_directory(run_dir, cwd)
        root = _repository_root(cwd)
        if resolved is None or (root is not None and not os.path.realpath(resolved).startswith(
                os.path.realpath(root) + os.sep) and os.path.realpath(resolved)
                != os.path.realpath(root)):
            # Unknown, or another checkout (`--cd ../peer`): its files are not
            # this checkout's to read or record.
            return _RunnerRun(None, "# DVC pipeline run", None, True)
        base = resolved
    if options & {"--all-pipelines", "-P", "--recursive", "-R", "--run-all"} \
            or len(targets) > 1:
        return _RunnerRun(None, "# DVC pipeline run", run_dir)
    target = targets[0] if targets else ""
    path_part = target.rsplit(":", 1)[0]  # `dvc.yaml:stage` names a file and a stage
    if not targets:
        candidate: Path | None = Path("dvc.yaml")
    elif path_part.endswith("dvc.yaml"):
        candidate = Path(path_part)
    elif (base / path_part / "dvc.yaml").is_file():
        candidate = Path(path_part) / "dvc.yaml"
    else:
        candidate = None
    if candidate is not None and (base / candidate).is_file():
        entry = str(Path(run_dir) / candidate) if run_dir is not None else str(candidate)
        return _RunnerRun(entry, None, run_dir)
    return _RunnerRun(None, "# DVC pipeline run", run_dir)


# getopt optional arguments must be attached, so these are flags when bare.
_SBATCH_FLAG_SHORT = {"-H", "-I", "-k", "-O", "-Q", "-s", "-v", "-W"}
_SBATCH_FLAG_LONG = {
    "--contiguous",
    "--exclusive",
    "--get-user-env",
    "--hold",
    "--ignore-pbs",
    "--immediate",
    "--nice",
    "--no-kill",
    "--no-requeue",
    "--overcommit",
    "--oversubscribe",
    "--parsable",
    "--quiet",
    "--requeue",
    "--spread-job",
    "--use-min-nodes",
    "--verbose",
    "--wait",
}
_SBATCH_NONEXECUTING = {"-h", "--help", "-V", "--version", "-u", "--usage", "--test-only"}


class _SbatchOptions(NamedTuple):
    executes: bool
    chdir: str | None
    wrap: str | None
    script: str | None


def _parse_sbatch_options(args: list[str]) -> _SbatchOptions:
    """Parse sbatch options up to the job script (CLI or ``#SBATCH`` line)."""
    chdir: str | None = None
    wrap: str | None = None
    index = 0
    while index < len(args):
        token = args[index]
        name, has_value, value = token.partition("=")
        if name in _SBATCH_NONEXECUTING:
            return _SbatchOptions(False, chdir, wrap, None)
        if token.startswith("--"):
            if name in _SBATCH_FLAG_LONG or has_value:
                index += 1
            elif index + 1 < len(args):
                value = args[index + 1]
                index += 2
            else:
                return _SbatchOptions(False, chdir, wrap, None)
            if name == "--wrap":
                wrap = value
            elif name == "--chdir":
                chdir = value
        elif token.startswith("-") and len(token) > 1:
            # `-J name` takes a value; `-Jname` carries it attached.
            if len(token) > 2:
                value = token[2:]
                index += 1
            elif token in _SBATCH_FLAG_SHORT:
                index += 1
                continue
            elif index + 1 < len(args):
                value = args[index + 1]
                index += 2
            else:
                return _SbatchOptions(False, chdir, wrap, None)
            if token[:2] == "-D":
                chdir = value
        else:
            return _SbatchOptions(True, chdir, wrap, token)
    return _SbatchOptions(True, chdir, wrap, None)


_SBATCH_DIRECTIVE_READ_LIMIT_BYTES = 1024 * 1024


def _sbatch_script_directives(script: Path) -> list[str] | None:
    """Return the option words of a job script's ``#SBATCH`` header.

    Slurm reads ``#SBATCH`` lines only before the first command; blank and
    other comment lines do not end the header. ``None`` means the header
    could not be read or parsed.
    """
    words: list[str] = []
    try:
        with script.open("rb") as handle:
            raw = handle.read(_SBATCH_DIRECTIVE_READ_LIMIT_BYTES)
    except OSError:
        return None
    for line in raw.decode("utf-8", errors="replace").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if not stripped.startswith("#"):
            break
        if not re.match(r"#SBATCH(?:\s|$)", line):
            continue
        try:
            words.extend(shlex.split(line[len("#SBATCH") :], comments=True))
        except ValueError:
            return None
    return words


def _sbatch_detection(args: list[str], cwd: Path) -> _RunnerRun | None:
    """Describe an ``sbatch`` submission, or ``None`` when nothing is queued.

    Slurm resolves a relative job script against ``--chdir`` when given, else
    the submission directory, and runs the job in the command line's
    ``--chdir``, else the script header's, else the submission directory.
    """
    options = _parse_sbatch_options(args)
    if not options.executes:
        return None
    if options.wrap is not None and options.script is not None:
        # Slurm rejects a script name or arguments alongside --wrap.
        return None
    if options.wrap is not None:
        return _RunnerRun(None, f"# sbatch --wrap: {options.wrap}", options.chdir)
    if options.script is None:
        return _RunnerRun(
            None, "# sbatch job submission (script from stdin)", options.chdir
        )
    script = Path(options.script)
    if not script.is_absolute():
        base = (
            cwd
            if options.chdir is None
            else _resolve_runner_directory(options.chdir, cwd)
        )
        if base is None:
            return _RunnerRun(
                None,
                f"# sbatch job script {options.script} "
                "(submission directory unresolved)",
                options.chdir,
            )
        script = base / script
    chdir = options.chdir
    directives = _sbatch_script_directives(script) if script.is_file() else []
    if directives is None:
        directives = []
    header = _parse_sbatch_options(directives)
    if not header.executes:
        return None
    if chdir is None and header.chdir is not None:
        chdir = header.chdir
    raw_script_entry = (
        str(Path(options.chdir) / options.script)
        if options.chdir is not None and not Path(options.script).is_absolute()
        else options.script
    )
    return _RunnerRun(raw_script_entry, None, chdir)


def _bash_script_path(script: str, cwd: Path, env: dict[str, str | None]) -> str:
    """Bash opens its script operand in the cwd, then searches ``PATH``."""
    if "/" in script or (cwd / script).is_file():
        return script
    search_path = env.get("PATH")
    if not search_path:
        return script
    for directory in search_path.split(":"):
        candidate = Path(directory or ".")
        if not candidate.is_absolute():
            candidate = cwd / candidate
        candidate = candidate / script
        if candidate.is_file():
            return str(candidate)
    return script


def _runner_environment(
    bash_cmd: str, prefix: list[str]
) -> dict[str, str | None]:
    """The environment a runner sees: the hook's, plus this command's prefix
    assignments (``VAR=x cmd``, ``env VAR=x cmd``). A variable the command
    sets any other way (``export``, an expansion) is unknown (``None``).
    """
    env: dict[str, str | None] = dict(os.environ)
    assigned: dict[str, int] = {}
    for token in prefix:
        if not _ASSIGNMENT_RX.match(token):
            continue
        key, value = token.split("=", 1)
        env[key] = None if any(marker in value for marker in ("$", "`")) else value
        assigned[key] = assigned.get(key, 0) + 1
    counts = _environment_key_counts(bash_cmd)
    for key in ("PATH", "SNAKEMAKE_PROFILE"):
        if counts[key] > assigned.get(key, 0):
            env[key] = None
    return env


@functools.lru_cache(maxsize=4)
def _environment_key_counts(bash_cmd: str) -> dict[str, int]:
    """How often the command names each modelled variable, counted once per
    command rather than once per runner match (pattern 42)."""
    return {key: bash_cmd.count(key) for key in ("PATH", "SNAKEMAKE_PROFILE")}


def _runner_detection(
    argv: list[str], cwd: Path, env: dict[str, str | None] | None = None
) -> _RunnerRun | None:
    """Dispatch a runner argv to what it executes, or ``None`` for a non-run."""
    env = dict(os.environ) if env is None else env
    name = Path(argv[0]).name
    args = argv[1:]
    if name in _SHELL_RUNNER_NAMES:
        script = _shell_runner_script(name, args)
        if script is None:
            return None
        if name == "bash":
            script = _bash_script_path(script, cwd, env)
        return _RunnerRun(script, None)
    if name == "snakemake":
        return _snakemake_detection(args, cwd, env)
    if name == "nextflow":
        return _nextflow_detection(args, cwd)
    if name == "sbatch":
        return _sbatch_detection(args, cwd)
    if name == "dvc":
        return _dvc_detection(args, cwd)
    return _RunnerRun(argv[0], None)


def _resolve_runner_directory(value: str, cwd: Path) -> Path | None:
    """Resolve a runner's static run directory; ``None`` when unknowable.

    The directory need not exist yet (snakemake creates it), but a value the
    shell would expand (``$VAR``, a backtick substitution, ``~``) cannot be
    reproduced from argv, so I/O under it is left unresolved, not guessed.
    """
    if not value or any(marker in value for marker in ("$", "`", "~")):
        return None
    target = Path(value)
    if not target.is_absolute():
        target = cwd / target
    try:
        return Path(os.path.abspath(target))
    except ValueError:
        return None


def _is_bundled_plugin_file(canonical: Path) -> bool:
    """True for a file shipped inside the running Mycelium plugin tree."""
    try:
        return canonical.is_relative_to(_EXECUTING_PLUGIN_ROOT)
    except ValueError:
        return False


def _raw_shell_words(fragment: str) -> list[str] | None:
    """Return the raw (still-quoted) non-redirection words of one simple command."""
    joined = _join_line_continuations(fragment)
    words: list[str] = []
    index = 0
    length = len(joined)
    try:
        while index < length:
            while index < length and joined[index] in " \t":
                index += 1
            if index >= length or joined[index] in ";\n|)#":
                break
            operator = None
            if not joined.startswith(("<(", ">("), index):
                operator = _REDIRECTION_OPERATOR_RX.match(joined, index)
            if operator is not None:
                index = operator.end()
                while index < length and joined[index] in " \t":
                    index += 1
                if operator.group("op") in {"<<", "<<-"} and joined[index : index + 1] in {"'", '"'}:
                    end = _quoted_delimiter_end(joined, index)
                else:
                    end = _shell_word_end(joined, index)
                if end is None:
                    return None
                index = end
                continue
            if joined[index] == "&":
                break
            end = _shell_word_end(joined, index)
            if end is None:
                return None
            words.append(joined[index:end])
            index = end
    except RecursionError:
        return None
    return words


def _runner_entry_has_expansion(
    fragment: str, argv: list[str], entry: str
) -> bool | None:
    """Whether the shell word naming ``entry`` in ``fragment`` carries an
    unquoted or double-quoted shell expansion (not a literal single-quoted or
    escaped ``$``)."""
    raw_words = _raw_shell_words(fragment)
    if raw_words is None or len(raw_words) != len(argv):
        return None
    matched = [raw for raw, dec in zip(raw_words, argv) if dec == entry]
    if not matched:
        matched = [raw for raw, dec in zip(raw_words, argv) if dec.endswith("=" + entry)]
    if not matched:
        return False
    return any(_expansion(raw)[0] for raw in matched)


def _detect_runners(
    bash_cmd: str,
    cwd: Path,
    *,
    bash_exit: int | None,
    require_execution_evidence: bool,
    offsets: list[int] | None = None,
    launch_cwds: list[Path | None] | None = None,
    raw_entries: list[str | None] | None = None,
    uncollapsed_paths: list[Path | None] | None = None,
    entry_has_expansion: list[bool | None] | None = None,
    shell_cmd: str | None = None,
) -> list[tuple[Path | None, str | None, Path | None]]:
    """Detect proven pipeline-runner and shell-script executions.

    The third element is the directory the run's I/O resolves against, or
    ``None`` when a runner option moves the run somewhere unknowable. With
    ``offsets``, the position of each detection's runner word is appended
    in the same order, so its stage settings come from its own argv. With
    ``launch_cwds``, the directory each runner was started in (before any
    `--directory` change; None when unknown) is appended likewise.
    """
    if shell_cmd is None:
        shell_cmd = (
            _shell_text_for_execution_proof(bash_cmd)
            if require_execution_evidence
            else bash_cmd
        )
        if shell_cmd is None:
            return []
    out: list[tuple[Path | None, str | None, Path | None]] = []
    for pattern in RUNNER_PATTERNS:
        for m in _scan_word_pattern(pattern, shell_cmd):
            word = _runner_word(m)
            if word is None:
                continue
            effective_cwd = _command_effective_cwd(shell_cmd, m.start(), cwd)
            if effective_cwd is None:
                continue
            if require_execution_evidence and not _match_is_proven_executed(
                bash_cmd, m.start(), bash_exit, cwd
            ):
                continue
            fragment = _simple_command_suffix(shell_cmd, m.start())
            if fragment is None:
                continue
            argv = _simple_command_argv(fragment)
            if not argv or argv[0] != word:
                continue
            prefix = _command_prefix_before(shell_cmd, m.start()) or []
            run = _runner_detection(
                argv, effective_cwd, _runner_environment(shell_cmd, prefix)
            )
            if run is None:
                continue
            # An unmodeled directory change (a CDPATH-searched `cd`, `pushd`,
            # `cd -`, ...): the run's directory is a
            # guess, so its relative I/O and entry file prove nothing.
            cwd_unknown = _effective_cwd_unknown(shell_cmd, m.start(), cwd)
            if run.run_dir_unknown or cwd_unknown:
                io_cwd = None
            elif run.run_dir is None:
                io_cwd = effective_cwd
            else:
                io_cwd = _resolve_runner_directory(run.run_dir, effective_cwd)
            if run.entry is None:
                out.append((None, run.source, io_cwd))
                if offsets is not None:
                    offsets.append(m.start())
                if launch_cwds is not None:
                    launch_cwds.append(None if cwd_unknown else effective_cwd)
                if raw_entries is not None:
                    raw_entries.append(None)
                if uncollapsed_paths is not None:
                    uncollapsed_paths.append(None)
                if entry_has_expansion is not None:
                    entry_has_expansion.append(None)
                continue
            unresolved = Path(run.entry)
            if not unresolved.is_absolute():
                if cwd_unknown:
                    continue
                unresolved = effective_cwd / unresolved
            try:
                path = Path(os.path.abspath(unresolved))
                canonical = Path(os.path.realpath(unresolved))
            except ValueError:
                continue
            if _is_bundled_plugin_file(canonical) or _is_managed_utility_path(
                canonical
            ):
                continue
            out.append((path, None, io_cwd))
            if offsets is not None:
                offsets.append(m.start())
            if launch_cwds is not None:
                launch_cwds.append(None if cwd_unknown else effective_cwd)
            if raw_entries is not None:
                raw_entries.append(run.entry)
            if uncollapsed_paths is not None:
                uncollapsed_paths.append(unresolved)
            if entry_has_expansion is not None:
                entry_has_expansion.append(
                    _runner_entry_has_expansion(fragment, argv, run.entry)
                )
    return out


def _detect_scripts_with_cwd(
    bash_cmd: str,
    cwd: Path,
    *,
    bash_exit: int | None = None,
    require_execution_evidence: bool = False,
    include_inline: bool = True,
    invocations: list[dict[str, Any]] | None = None,
    allow_helper_launcher: bool = True,
) -> list[tuple[Path | UnresolvedScript | None, str | None, Path | None]]:
    """Return (script_path, inline_source, effective_cwd) detections.

    ``script_path`` is an ``UnresolvedScript`` for an R script run whose
    script cannot be named with certainty. ``include_inline=False`` drops
    inline one-liners (``python -c``, ``R -e``, ``Rscript -e``) for the
    post-action check; lineage keeps them.

    Detections are deduplicated per shell stage: ``python a.py --seed 1 &&
    python a.py --seed 2`` is two runs. With ``invocations``, one dict per
    detection (same order) records where it matched (``offset``), its kind,
    and the script word, so the step's settings can be read from that
    stage's own argv.
    """
    shell_cmd = (
        _shell_text_for_execution_proof(bash_cmd)
        if require_execution_evidence
        else bash_cmd
    )
    if shell_cmd is None:
        return []
    out: list[tuple[Path | UnresolvedScript | None, str | None, Path | None]] = []
    seen_paths: set[tuple[Path, Any]] = set()
    seen_unresolved: set[tuple[UnresolvedScript, Path, str]] = set()
    seen_inline: set[tuple[str, Path | None, Any]] = set()

    def record(offset: int | None, kind: str, word: str | None = None,
               form: str | None = None, *, operand: int | None = None,
               launch_cwd: Path | None = None,
               runner_entry: str | None = None,
               unquoted_glob: bool = False,
               uncollapsed_path: Path | None = None,
               script_has_expansion: bool | None = None) -> None:
        if invocations is not None:
            entry: dict[str, Any] = {"offset": offset, "kind": kind, "script_word": word}
            if unquoted_glob:
                entry["script_has_unquoted_glob"] = True
            if uncollapsed_path is not None:
                entry["uncollapsed_path"] = uncollapsed_path
            if script_has_expansion is not None:
                entry["script_has_expansion"] = script_has_expansion
            if form is not None:
                # `r-file`: an `R -f`/`R --file=` run, whose script arguments
                # follow `--args` rather than the script word.
                entry["form"] = form
            if operand is not None:
                # Where the matched operand (inline body, module, script
                # word) begins: a startup option may consume a word spelled
                # like it (`python -X -c -c 'print(1)'`), so build_step must
                # not re-find it by spelling.
                entry["operand_offset"] = operand
            if launch_cwd is not None:
                # The directory the runner was started in, before any
                # `--directory` change (Snakemake reads its profile and
                # config files there).
                entry["launch_cwd"] = launch_cwd
            if runner_entry is not None:
                # Uncollapsed runner script/workflow operand before `abspath`,
                # so pre-run proof can reject `..` / symlink traversal.
                entry["runner_entry"] = runner_entry
            invocations.append(entry)
    inline_patterns = (RX_PYTHON_C, RX_R_E, RX_RSCRIPT_E) if include_inline else ()
    for pattern in inline_patterns:
        inline_language = "python" if pattern is RX_PYTHON_C else "r"
        for m in _scan_word_pattern(pattern, shell_cmd):
            if not _match_has_expected_executable(m, pattern):
                continue
            r_argv = None
            if pattern in (RX_R_E, RX_RSCRIPT_E):
                r_argv = _r_inline_argv(
                    shell_cmd, m.start(), rscript=pattern is RX_RSCRIPT_E
                )
                if r_argv.stopped:
                    continue
            effective_cwd = _command_effective_cwd(shell_cmd, m.start(), cwd)
            if effective_cwd is None:
                continue
            if require_execution_evidence and not _match_is_proven_executed(
                bash_cmd, m.start(), bash_exit, cwd
            ):
                continue
            source_word = m.group("source_word")
            if r_argv is not None:
                if not r_argv.expressions and _expansion(source_word)[0]:
                    continue  # a computed expression is never recorded
                src = _decode_r_word(source_word)
            else:
                src = _decode_shell_word(source_word)
            if src is None:
                continue
            if r_argv is not None and r_argv.expressions:
                src = "\n".join(r_argv.expressions)
            src = InlineSource(src, inline_language)
            identity = (src, effective_cwd, _stage_key(shell_cmd, m.start()))
            if identity not in seen_inline:
                out.append((None, src, _known_io_cwd(shell_cmd, m.start(), cwd, effective_cwd)))
                record(m.start(), "inline", operand=m.start("source_word"))
                seen_inline.add(identity)
    for m in _scan_word_pattern(RX_PYTHON_M, shell_cmd):
        if not _match_has_expected_executable(m, RX_PYTHON_M):
            continue
        effective_cwd = _command_effective_cwd(shell_cmd, m.start(), cwd)
        if effective_cwd is None:
            continue
        if require_execution_evidence and not _match_is_proven_executed(
            bash_cmd, m.start(), bash_exit, cwd
        ):
            continue
        module = m.group("module")
        if module in IGNORED_PYTHON_MODULES:
            continue
        source = f"# Python module execution: {module}"
        identity = (source, effective_cwd, _stage_key(shell_cmd, m.start()))
        if identity not in seen_inline:
            out.append((None, source, _known_io_cwd(shell_cmd, m.start(), cwd, effective_cwd)))
            record(m.start(), "module", module, operand=m.start("module"))
            seen_inline.add(identity)
    for pattern in (
        RX_PYTHON_SCRIPT_PATH,
        RX_R_SCRIPT_PATH,
        RX_R_FILE_PATH,
        RX_R_CMD_BATCH_PATH,
        RX_JUPYTER_SCRIPT_PATH,
    ):
        for m in _scan_word_pattern(pattern, shell_cmd):
            if not _match_has_expected_executable(m, pattern):
                continue
            r_script = None
            if pattern is RX_R_FILE_PATH:
                r_script = _r_file_script(shell_cmd, m)
            elif pattern is RX_R_CMD_BATCH_PATH:
                r_script = _r_batch_script(shell_cmd, m)
            if pattern in (RX_R_FILE_PATH, RX_R_CMD_BATCH_PATH) and r_script is None:
                continue
            if (
                pattern is RX_JUPYTER_SCRIPT_PATH
                and _jupyter_match_has_terminal_option(shell_cmd, m.start())
            ):
                continue
            effective_cwd = _command_effective_cwd(shell_cmd, m.start(), cwd)
            if effective_cwd is None:
                continue
            if require_execution_evidence and not _match_is_proven_executed(
                bash_cmd, m.start(), bash_exit, cwd
            ):
                continue
            path_word = m.group("path")
            # The script word's own position; an R `-f`/BATCH script is read
            # from its argv instead (the matched word may not be the file).
            path_operand = m.start("path") if r_script is None else None
            if r_script is not None:
                if not r_script.known:
                    unresolved_key = (
                        UnresolvedScript(
                            r_script.text, pattern is RX_R_CMD_BATCH_PATH
                        ),
                        effective_cwd,
                        _stage_key(shell_cmd, m.start()),
                    )
                    if unresolved_key not in seen_unresolved:
                        out.append((unresolved_key[0], None,
                                    _known_io_cwd(shell_cmd, m.start(), cwd, effective_cwd)))
                        record(m.start(), "unresolved", r_script.text,
                               "r-file" if pattern is RX_R_FILE_PATH else None)
                        seen_unresolved.add(unresolved_key)
                    continue
                path_word = shlex.quote(r_script.text)
            try:
                path_words = shlex.split(path_word, comments=False, posix=True)
            except ValueError:
                continue
            if len(path_words) != 1:
                continue
            raw_path = path_words[0]
            if Path(raw_path).name in IGNORED_SCRIPT_BASENAMES:
                continue
            if "$" in raw_path:
                # `P=$(cat .mycelium/plugin-root); S="$P/skills/core/scripts";
                # python3 "$S/..."` runs a bundled helper: managed, not an
                # unreadable script. Single-quoted `'$P/...'` and quote-spliced
                # `"$S"'_evil/...'` are rejected by `_split_raw_var_script_word`.
                via_variable = _variable_script_path(
                    bash_cmd,
                    m.start(),
                    raw_path,
                    effective_cwd,
                    command_cwd=cwd,
                    raw_word=m.group("path"),
                    operand_end=m.end("path"),
                )
                if via_variable is not None and _is_managed_utility_path(via_variable):
                    continue
            # The accessor dereferences a pointer relative to the effective
            # cwd, so it may resolve only when every cwd change in the prefix
            # was fully modeled; an unmodeled `pushd`/`source`/flagged-cd
            # form means the pointer's directory is unknown (issue #71).
            expanded = None
            _, prefix_cwd_modeled = _effective_cwd_state(shell_cmd, m.start(), cwd)
            cwd_unknown = _effective_cwd_unknown(shell_cmd, m.start(), cwd)
            if prefix_cwd_modeled and not cwd_unknown:
                expanded = _accessor_expanded_script_path(
                    m.group("path"), raw_path, effective_cwd
                )
            if expanded is not None:
                unresolved = expanded
            else:
                unresolved = Path(raw_path)
                if not unresolved.is_absolute():
                    if cwd_unknown:
                        # `cd run` may have gone to $CDPATH/run, `pushd`
                        # somewhere the walk does not follow: which file
                        # ran is unknown, so the run is recorded under its
                        # word alone, with nothing read, hashed or proven.
                        unresolved_key = (
                            UnresolvedScript(raw_path, cwd_unknown=True),
                            effective_cwd,
                            _stage_key(shell_cmd, m.start()),
                        )
                        if unresolved_key not in seen_unresolved:
                            out.append((unresolved_key[0], None, None))
                            record(m.start(), "unresolved", raw_path,
                                   "r-file" if pattern is RX_R_FILE_PATH else None,
                                   operand=path_operand)
                            seen_unresolved.add(unresolved_key)
                        continue
                    unresolved = effective_cwd / unresolved
            # Judge trust on the canonical filesystem path of the UNCOLLAPSED
            # word: lexical abspath folds "symlink/.." differently than the
            # shell resolves it, so a link inside a verified tree must not
            # smuggle a user script past the gate (while a symlinked alias of
            # a verified root still verifies). A word no shell could execute
            # (e.g. an embedded NUL from a corrupt payload) is skipped rather
            # than allowed to crash the surrounding hook.
            try:
                path = Path(os.path.abspath(unresolved))
                canonical = Path(os.path.realpath(unresolved))
            except ValueError:
                continue
            if _is_managed_utility_path(canonical):
                continue
            if (
                allow_helper_launcher
                and pattern is RX_PYTHON_SCRIPT_PATH
                and not _has_unquoted_glob_or_tilde(m.group("path"))
                and not _expansion(m.group("path"))[0]
                and (
                    require_execution_evidence
                    or _match_is_proven_executed(bash_cmd, m.start(), 0, cwd)
                )
                and _is_verified_helper_launcher_call(
                    unresolved,
                    shell_cmd,
                    m.end("path"),
                    cwd_modeled=prefix_cwd_modeled and not cwd_unknown,
                )
            ):
                continue
            stage_key = (path, _stage_key(shell_cmd, m.start()))
            if stage_key not in seen_paths:
                has_unquoted_glob = (
                    _has_unquoted_glob_or_tilde(m.group("path"))
                    if r_script is None
                    else False
                )
                has_var_expansion = (
                    _expansion(m.group("path"))[0]
                    if r_script is None
                    else False
                )
                out.append((path, None, None if cwd_unknown else effective_cwd))
                record(m.start(), "script", raw_path,
                       "r-file" if pattern is RX_R_FILE_PATH else None,
                       operand=path_operand,
                       unquoted_glob=has_unquoted_glob,
                       uncollapsed_path=unresolved,
                       script_has_expansion=has_var_expansion)
                seen_paths.add(stage_key)
    runner_offsets: list[int] = []
    runner_launch_cwds: list[Path | None] = []
    runner_raw_entries: list[str | None] = []
    runner_uncollapsed_paths: list[Path | None] = []
    runner_has_expansions: list[bool | None] = []
    runners = _detect_runners(
        bash_cmd,
        cwd,
        bash_exit=bash_exit,
        require_execution_evidence=require_execution_evidence,
        offsets=runner_offsets,
        launch_cwds=runner_launch_cwds,
        raw_entries=runner_raw_entries,
        uncollapsed_paths=runner_uncollapsed_paths,
        entry_has_expansion=runner_has_expansions,
        shell_cmd=shell_cmd,
    )
    for (path, source, io_cwd), offset, launch_cwd, raw_entry, uncollapsed_path, has_exp in zip(
            runners, runner_offsets, runner_launch_cwds, runner_raw_entries,
            runner_uncollapsed_paths, runner_has_expansions):
        # Each runner stage is its own run: the same Snakefile with two
        # different config files is two events, each with its own settings.
        stage = _stage_key(shell_cmd, offset)
        if path is not None:
            if (path, stage) not in seen_paths:
                out.append((path, None, io_cwd))
                record(offset, "runner", None, launch_cwd=launch_cwd,
                       runner_entry=raw_entry, uncollapsed_path=uncollapsed_path,
                       script_has_expansion=has_exp)
                seen_paths.add((path, stage))
        elif (source, io_cwd, stage) not in seen_inline:
            out.append((None, source, io_cwd))
            record(offset, "runner", None, launch_cwd=launch_cwd)
            seen_inline.add((source, io_cwd, stage))
    return out


@functools.lru_cache(maxsize=8)
def _stage_starts(command: str) -> tuple[int, ...]:
    """Every index where a simple command can begin: 0, and just after each
    unquoted control operator (``;``, newline, ``&&``, ``||``, ``|``,
    ``&``, a parenthesis). One linear scan per command, cached, so many
    matches in one long command cost a bisect each."""
    starts = [0]
    quote: str | None = None
    index = 0
    length = len(command)
    while index < length:
        char = command[index]
        if quote is None:
            if char == "\\":
                index += 2
                continue
            if char in ("'", '"'):
                quote = char
            elif char in ";\n()":
                starts.append(index + 1)
            elif char == "&":
                previous = command[index - 1] if index > 0 else ""
                following = command[index + 1] if index + 1 < length else ""
                if previous not in "<>" and following != ">":
                    starts.append(index + 1)
            elif char == "|":
                if index == 0 or command[index - 1] != ">":
                    starts.append(index + 1)
        elif quote == "'":
            if char == "'":
                quote = None
        elif char == "\\":
            index += 2
            continue
        elif char == '"':
            quote = None
        index += 1
    return tuple(starts)


def _simple_command_start(command: str, offset: int) -> int:
    """Where the simple command containing ``offset`` begins."""
    starts = _stage_starts(command)
    return starts[bisect.bisect_right(starts, offset) - 1]


def _stage_key(command: str, offset: int) -> str:
    """The full text of the stage a match sits in (assignments and wrappers
    included). Identical stages are one run's settings repeated (a loop
    body); stages that differ in any argument are separate runs."""
    start = _simple_command_start(command, offset)
    starts = _stage_starts(command)
    following = bisect.bisect_right(starts, offset)
    stop = starts[following] if following < len(starts) else len(command)
    return command[start:stop].strip(" \t;&|\n()")


def detect_scripts(
    bash_cmd: str, cwd: Path
) -> list[tuple[Path | UnresolvedScript | None, str | None]]:
    """Return every (script_path, inline_source) detection in the command.

    A `python a.py && python b.py` chain yields two tuples; mixed inline and
    file-based forms work too. Each tuple has exactly one non-None field;
    ``script_path`` is an ``UnresolvedScript`` when an R run's script is
    uncertain.
    Deduped by identity (same path or same inline source appears once).
    """
    return [
        (script_path, inline_source)
        for script_path, inline_source, _ in _detect_scripts_with_cwd(bash_cmd, cwd)
    ]


def _dedupe(seq: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for x in seq:
        if x not in seen:
            out.append(x)
            seen.add(x)
    return out


class InlineSource(str):
    """Inline source (`python -c`, `R -e`) that remembers its language, so
    the scan applies only that language's lexer and reader/writer calls."""

    language: str | None

    def __new__(cls, value: str, language: str | None) -> "InlineSource":
        instance = super().__new__(cls, value)
        instance.language = language
        return instance


def source_language(script_path: Path | None) -> str | None:
    """The language whose comments can be stripped exactly, if known."""
    if script_path is None:
        return None
    suffix = script_path.suffix
    if suffix == ".py":
        return "python"
    if suffix in (".R", ".r"):
        return "r"
    return None


def scan_source(
    source: str, language: str | None = None
) -> tuple[list[str], list[str], list[str], list[int]]:
    """Literal I/O paths, filters, and seeds named by reader/writer calls.

    With a known ``language``, comments are blanked first, so a commented-
    out call is not evidence. Without one, the source is scanned as written.
    Python and R patterns both apply either way: each matches only its own
    call forms.
    """
    spans = _source_spans(source, language)
    strings: list[tuple[int, int]] = []
    if spans is not None:
        source = _blank(source, spans.comments)
        strings = spans.strings

    def calls(regexes: list[re.Pattern]) -> list[str]:
        # A call that starts inside a string literal is text, not a call.
        return [
            m.group(1)
            for rx in regexes
            for m in rx.finditer(source)
            if not _inside(strings, m.start())
        ]

    # Each language's calls only on its own source: a Python helper named
    # `read_csv` is not R's readr. An unknown language gets both.
    input_rx = {"python": INPUT_REGEXES, "r": R_INPUT_REGEXES}.get(
        language, [*INPUT_REGEXES, *R_INPUT_REGEXES])
    output_rx = {"python": OUTPUT_REGEXES, "r": R_OUTPUT_REGEXES}.get(
        language, [*OUTPUT_REGEXES, *R_OUTPUT_REGEXES])
    inputs: list[str] = calls(input_rx)
    outputs: list[str] = calls(output_rx)
    # Filters are no longer collected: the regex text was never evaluated
    # and had false positives. The slot stays in the return value so callers
    # keep their shape; it is always empty.
    filters: list[str] = []
    seeds: list[int] = []
    seed_rx = {"python": SEED_REGEXES, "r": R_SEED_REGEXES}.get(
        language, [*SEED_REGEXES, *R_SEED_REGEXES])
    for rx in seed_rx:
        for m in rx.finditer(source):
            if _inside(strings, m.start()):
                continue  # a seed call quoted in a string is text
            try:
                seeds.append(int(m.group(1)))
            except ValueError:
                pass
    return _dedupe(inputs), _dedupe(outputs), filters, sorted(set(seeds))


_DATA_FILE_SUFFIXES = {
    ".csv",
    ".tsv",
    ".txt",
    ".json",
    ".jsonl",
    ".parquet",
    ".feather",
    ".h5",
    ".hdf5",
    ".h5ad",
    ".loom",
    ".xlsx",
    ".xls",
    ".rds",
    ".rdata",
    ".npy",
    ".npz",
    ".pkl",
    ".pickle",
    ".png",
    ".jpg",
    ".jpeg",
    ".svg",
    ".pdf",
}
_REPOSITORY_SCAN_EXCLUDES = {
    ".git",
    ".mycelium",
    ".living",
    ".venv",
    "node_modules",
    "__pycache__",
}
_REPOSITORY_SCAN_ENTRY_LIMIT = 50_000

_INPUT_CALL_LEAVES = {
    "open_dataarray",
    "open_dataset",
    "open_mfdataset",
    "open_zarr",
    "read_10x_h5",
    "read_10x_mtx",
    "read_csv",
    "read_excel",
    "read_feather",
    "read_h5",
    "read_h5ad",
    "read_hdf",
    "read_json",
    "read_loom",
    "read_mtx",
    "read_orc",
    "read_parquet",
    "read_pickle",
    "read_sas",
    "read_stata",
    "read_table",
    "read_tsv",
}
_OUTPUT_CALL_LEAVES = {
    "savefig",
    "to_csv",
    "to_excel",
    "to_feather",
    "to_h5",
    "to_hdf",
    "to_json",
    "to_netcdf",
    "to_orc",
    "to_parquet",
    "to_pickle",
    "to_sas",
    "to_stata",
    "to_table",
    "to_tsv",
    "write_csv",
    "write_h5ad",
    "write_json",
    "write_parquet",
}
_PATH_KEYWORDS = {
    "file",
    "filename",
    "filepath_or_buffer",
    "fname",
    "path",
    "path_or_buf",
    "store",
}
_KNOWN_IO_MODULE_ROOTS = {
    "anndata",
    "dask",
    "geopandas",
    "matplotlib",
    "numpy",
    "pandas",
    "polars",
    "pyarrow",
    "scanpy",
    "xarray",
}
_DETERMINISTIC_PATH_CALLS = {
    "Path",
    "PurePath",
    "os.path.join",
    "pathlib.Path",
    "pathlib.PurePath",
}


# Values a script receives at run time. A path built from one may point outside
# the repository, so repository recovery must not match its literal suffix
# against a same-named repository file.
_RUNTIME_PATH_SOURCES = {
    "fileinput.input",
    "input",
    "os.environ",
    "os.environb",
    "os.getenv",
    "os.getenvb",
    "sys.argv",
    "sys.stdin",
}
# ``parser.parse_args()`` and friends return the parsed command line.
_RUNTIME_ARGUMENT_PARSERS = {
    "parse_args",
    "parse_intermixed_args",
    "parse_known_args",
    "parse_known_intermixed_args",
}


def _repository_root(cwd: Path) -> Path | None:
    try:
        result = subprocess.run(
            ["git", "-C", str(cwd), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except Exception:
        return None
    root = result.stdout.strip()
    return Path(root) if result.returncode == 0 and root else None


def _call_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        prefix = _call_name(node.value)
        return f"{prefix}.{node.attr}" if prefix else node.attr
    return None


def _call_root(node: ast.AST) -> str | None:
    """The name a dotted callee starts from, or None for an unnamed receiver."""
    while isinstance(node, ast.Attribute):
        node = node.value
    return node.id if isinstance(node, ast.Name) else None


def _io_call_direction(
    node: ast.Call,
    import_aliases: dict[str, str],
    locally_bound_roots: set[str],
) -> str | None:
    raw_name = _call_name(node.func)
    if not raw_name:
        return None
    parts = raw_name.split(".")
    # ``_call_name`` reduces ``read_csv(...).to_csv`` to the bare ``to_csv``.
    # Only a callee rooted at a name may be resolved through an import alias;
    # otherwise ``from helpers import x as to_csv`` would rename the method.
    if _call_root(node.func) is not None and parts[0] in import_aliases:
        parts = import_aliases[parts[0]].split(".") + parts[1:]
    name = ".".join(parts)
    leaf = name.rsplit(".", 1)[-1]
    if leaf in _OUTPUT_CALL_LEAVES or name in {
        "np.save",
        "np.savez",
        "np.savez_compressed",
    }:
        # Object methods such as ``frame.to_csv`` are conventional writers,
        # whatever the receiver: a name, a call result such as
        # ``pd.read_csv(...).to_csv`` or ``frame.head(n).to_csv``, or a
        # subscript. ``_call_name`` drops an unnamed receiver, so test the AST
        # node rather than the dotted name. As for a named receiver, a
        # receiver whose type cannot be known statically counts as a writer.
        # A bare writer name, however, is evidence only when an import maps
        # it to a known data-I/O package.
        if (
            isinstance(node.func, ast.Attribute)
            or parts[0] in _KNOWN_IO_MODULE_ROOTS
        ):
            return "output"
    if leaf in _INPUT_CALL_LEAVES or name in {
        "ad.read",
        "anndata.read",
        "np.load",
        "sc.read",
        "scanpy.read",
    }:
        # Readers are module functions, not arbitrary object methods. Require
        # an actual supported import and reject any alias rebound elsewhere in
        # the source; familiar spellings alone do not prove data I/O.
        raw_root = raw_name.split(".", 1)[0]
        if (
            raw_root in import_aliases
            and raw_root not in locally_bound_roots
            and "." in name
            and parts[0] in _KNOWN_IO_MODULE_ROOTS
        ):
            return "input"
    return None


def _io_literal_filenames(source: str) -> tuple[set[str], set[str]]:
    """Collect data-like literals reachable from actual I/O call arguments."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return set(), set()

    import_aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                local_name = alias.asname or alias.name.split(".", 1)[0]
                import_aliases[local_name] = alias.name
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            for alias in node.names:
                if alias.name == "*":
                    continue
                local_name = alias.asname or alias.name
                import_aliases[local_name] = f"{node.module}.{alias.name}"

    assignments: dict[str, list[ast.AST]] = {}
    shadowed_names = {
        node.arg for node in ast.walk(tree) if isinstance(node, ast.arg)
    }
    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            value = node.value
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Name) and value is not None:
                    assignments.setdefault(target.id, []).append(value)
    locally_bound_roots = {
        node.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store)
    }
    locally_bound_roots.update(shadowed_names)
    locally_bound_roots.update(
        node.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.AsyncFunctionDef, ast.ClassDef, ast.FunctionDef))
    )
    locally_bound_roots.update(
        node.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ExceptHandler) and node.name
    )
    match_name_nodes = tuple(
        node_type
        for node_type in (getattr(ast, "MatchAs", None), getattr(ast, "MatchStar", None))
        if node_type is not None
    )
    match_mapping_nodes = tuple(
        node_type
        for node_type in (getattr(ast, "MatchMapping", None),)
        if node_type is not None
    )
    if match_name_nodes or match_mapping_nodes:
        for node in ast.walk(tree):
            if match_name_nodes and isinstance(node, match_name_nodes) and node.name:
                locally_bound_roots.add(node.name)
            elif match_mapping_nodes and isinstance(node, match_mapping_nodes) and node.rest:
                locally_bound_roots.add(node.rest)

    unresolved = object()

    def static_value(
        expression: ast.AST, resolving: frozenset[str] = frozenset()
    ) -> object:
        if isinstance(expression, ast.Constant):
            return expression.value
        if isinstance(expression, ast.Name):
            if expression.id in shadowed_names or expression.id in resolving:
                return unresolved
            definitions = assignments.get(expression.id, [])
            if len(definitions) != 1:
                return unresolved
            return static_value(definitions[0], resolving | {expression.id})
        if isinstance(expression, (ast.List, ast.Tuple)):
            values = [static_value(item, resolving) for item in expression.elts]
            if any(value is unresolved for value in values):
                return unresolved
            return values if isinstance(expression, ast.List) else tuple(values)
        if isinstance(expression, ast.Dict):
            keys = [static_value(key, resolving) for key in expression.keys]
            values = [static_value(value, resolving) for value in expression.values]
            if any(value is unresolved for value in keys + values):
                return unresolved
            if len(keys) != len(values):
                return unresolved
            try:
                return dict(zip(keys, values))
            except (TypeError, ValueError):
                return unresolved
        if isinstance(expression, ast.Subscript):
            container = static_value(expression.value, resolving)
            index = static_value(expression.slice, resolving)
            if container is unresolved or index is unresolved:
                return unresolved
            try:
                return container[index]
            except (IndexError, KeyError, TypeError):
                return unresolved
        if isinstance(expression, ast.BinOp) and isinstance(expression.op, ast.Add):
            left = static_value(expression.left, resolving)
            right = static_value(expression.right, resolving)
            if isinstance(left, str) and isinstance(right, str):
                return left + right
            return unresolved
        return unresolved

    def collect(
        expression: ast.AST, resolving: frozenset[str] = frozenset()
    ) -> set[str] | None:
        if isinstance(expression, ast.Constant) and isinstance(expression.value, str):
            return {expression.value}
        if isinstance(expression, ast.Name):
            if expression.id in shadowed_names:
                return set()
            definitions = assignments.get(expression.id, [])
            if len(definitions) != 1 or expression.id in resolving:
                return set()
            return collect(definitions[0], resolving | {expression.id})
        if isinstance(
            expression,
            (
                ast.BoolOp,
                ast.DictComp,
                ast.GeneratorExp,
                ast.IfExp,
                ast.Lambda,
                ast.ListComp,
                ast.SetComp,
            ),
        ):
            return None
        if isinstance(expression, ast.Subscript):
            value = static_value(expression, resolving)
            if isinstance(value, str):
                return {value}
            if value is not unresolved:
                return set()
            # Dynamic selection from a literal container can choose among
            # multiple paths at runtime. Treat it as ambiguous rather than
            # collecting every branch from the container.
            if isinstance(expression.value, (ast.List, ast.Tuple, ast.Dict)):
                return None
            if isinstance(expression.value, ast.Name):
                definitions = assignments.get(expression.value.id, [])
                if len(definitions) == 1 and isinstance(
                    definitions[0], (ast.List, ast.Tuple, ast.Dict)
                ):
                    return None
            return set()
        if isinstance(expression, ast.BinOp):
            if isinstance(expression.op, ast.Add):
                value = static_value(expression, resolving)
                return {value} if isinstance(value, str) else None
            if not isinstance(expression.op, ast.Div):
                return None
            left = collect(expression.left, resolving)
            right = collect(expression.right, resolving)
            if left is None or right is None:
                return None
            return left | right
        if isinstance(expression, ast.Call):
            call_name = _call_name(expression.func)
            deterministic = call_name in _DETERMINISTIC_PATH_CALLS or (
                call_name is not None and call_name.endswith(".joinpath")
            )
            children = list(expression.args) + [
                keyword.value for keyword in expression.keywords
            ]
            if not deterministic:
                return set() if not children else None
            values: set[str] = set()
            for child in children:
                child_values = collect(child, resolving)
                if child_values is None:
                    return None
                values.update(child_values)
            return values
        if isinstance(expression, ast.Attribute):
            return collect(expression.value, resolving)
        return set()

    def canonical_name(node: ast.AST) -> str | None:
        raw_name = _call_name(node)
        if not raw_name:
            return None
        parts = raw_name.split(".")
        if parts[0] in import_aliases:
            parts = import_aliases[parts[0]].split(".") + parts[1:]
        return ".".join(parts)

    def reads_runtime_value(expression: ast.AST, tainted: set[str]) -> bool:
        for node in ast.walk(expression):
            if isinstance(node, ast.Name) and node.id in tainted:
                return True
            if isinstance(node, (ast.Attribute, ast.Name)):
                root = _call_name(node)
                root = root.split(".", 1)[0] if root else None
                if (
                    canonical_name(node) in _RUNTIME_PATH_SOURCES
                    and (root in import_aliases or root not in locally_bound_roots)
                ):
                    return True
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in _RUNTIME_ARGUMENT_PARSERS
            ):
                return True
        return False

    # Names any of whose assignments draw on a runtime value, propagated
    # through further assignments until nothing changes. A name with several
    # definitions is tainted by any one of them: recovery should then stay
    # unresolved rather than guess which definition ran. Function and lambda
    # parameters are runtime values too: every caller, and any default, can
    # pass a directory outside the repository. Matching by name across the
    # file only ever leaves more paths unresolved, never records a wrong file.
    # Unpacked names (``a, b = dirs``) carry their source's taint too, though
    # recovery never resolves them to a value.
    taint_sources = {name: list(values) for name, values in assignments.items()}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, (ast.List, ast.Tuple)):
                    for item in ast.walk(target):
                        if isinstance(item, ast.Name):
                            taint_sources.setdefault(item.id, []).append(node.value)
    runtime_names: set[str] = set(shadowed_names)
    changed = True
    while changed:
        changed = False
        for name, definitions in taint_sources.items():
            if name in runtime_names:
                continue
            if any(reads_runtime_value(item, runtime_names) for item in definitions):
                runtime_names.add(name)
                changed = True

    def runtime_dependent(expression: ast.AST) -> bool:
        """Whether a path expression draws on a value chosen at run time.

        A command-line argument, environment value or function parameter
        can name a directory outside the repository, so the literal filename
        appended to it says nothing about which repository file, if any, was
        read or written.
        """
        return reads_runtime_value(expression, runtime_names)

    inputs: set[str] = set()
    outputs: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        direction = _io_call_direction(node, import_aliases, locally_bound_roots)
        if direction is None:
            continue
        path_expressions = list(node.args[:1])
        path_expressions.extend(
            keyword.value
            for keyword in node.keywords
            if keyword.arg in _PATH_KEYWORDS
        )
        values: set[str] = set()
        for expression in path_expressions:
            expression_values = (
                None if runtime_dependent(expression) else collect(expression)
            )
            if expression_values is None:
                values.clear()
                break
            values.update(expression_values)
        destination = inputs if direction == "input" else outputs
        destination.update(values)

    def eligible(value: str) -> bool:
        value = value.strip()
        if not value or "\x00" in value or "$" in value:
            return False
        if Path(value).is_absolute() or re.match(
            r"^[A-Za-z][A-Za-z0-9+.-]*://", value
        ):
            return False
        return Path(value).suffix.lower() in _DATA_FILE_SUFFIXES

    return (
        {value.strip() for value in inputs if eligible(value)},
        {value.strip() for value in outputs if eligible(value)},
    )


# --- Standard-library static I/O (`open`, pathlib, argparse) ---
#
# A script that reads and writes through the standard library names its
# paths in `open(...)`, `Path(...).read_text()` or `args.output.open("w")`,
# not in a pandas-style reader the regex scan knows. On a host with no I/O
# observer (Antigravity App) this static reading is the only record.
#
# This is deliberately not an interpreter. A path or mode resolves only from
# a small grammar, and every expression has at most one value:
#   - a string literal;
#   - a module-level name assigned exactly once in the whole file;
#   - `os.path.join`, `Path(...)`, `Path / x`, `.joinpath`, `str` or `+` of those;
#   - a parameter of a module-level function with exactly one call site,
#     evaluated from that call (so a sink's path and mode come from the same
#     call);
#   - an option of an argparse namespace that never leaves view, replayed
#     through the real `argparse` with the command's literal arguments.
# Only calls in module-level code or in a function reachable from it count.
# Anything else, or a scan over its work budget, is left unresolved: a wrong
# path is worse than none.


class _StdPath(NamedTuple):
    text: str
    is_path: bool  # a pathlib.Path (has `.open`), not a str
    # Derived from `__file__` by the path's ancestors alone (`.parent`,
    # `.parents[n]`, `dirname`, `resolve()`): every ancestor of a certain
    # script file is a real directory, so these steps are exact.
    file: bool = False


class _ScriptFile(NamedTuple):
    """What `__file__` is in a script Python ran as `python word`.

    ``path`` is the script's absolute path. ``absolute`` is whether the
    command named it by an absolute word: only then is `__file__` itself
    absolute on every Python (a relative word stays relative before 3.9),
    so a relative word is used only through `os.path.abspath`/`realpath`
    or `Path(...).resolve()`/`.absolute()` of `__file__` itself."""
    path: str
    absolute: bool


_STDLIB_PATH_CONSTRUCTORS = frozenset({"pathlib.Path", "pathlib.PosixPath"})
_STDLIB_PATH_METHODS = {
    "read_text": "r", "read_bytes": "r", "write_text": "w", "write_bytes": "w",
}
# Mycelium's own reader (`text, source = read_source(path, ..., mode="r")`).
_STDLIB_READER_HELPERS = frozenset({"register_value.read_source"})
# Attribute names that, when assigned anywhere, may rebind an I/O call.
_STDLIB_GUARDED_ATTRS = frozenset({
    "open", "read_text", "read_bytes", "write_text", "write_bytes",
    "read_source", "join", "joinpath", "Path", "PosixPath", "fspath", "argv",
})
# Names whose use can rebind or mutate anything in the module unseen.
_STDLIB_OPAQUE_BUILTINS = frozenset({
    "__builtins__", "__import__", "delattr", "eval", "exec", "globals", "locals", "setattr", "vars",
})
# The whole scan is bounded: a source over the size cap is not parsed, every
# AST node visited and every value evaluated costs a tick, and a wall-clock
# deadline is checked as it ticks. Over any bound, nothing is resolved.
_STDLIB_SOURCE_LIMIT = 128 * 1024  # ast.parse cannot be interrupted
_STDLIB_WORK_LIMIT = 100_000
# At most this many paths are added; more means none (never a partial set).
_STDLIB_PATH_CAP = 64
# `open` keywords that cannot change which file is opened, when literal.
_STDLIB_OPEN_LITERAL_KEYWORDS = frozenset({"buffering", "encoding", "errors", "newline"})
_STDLIB_DEADLINE_SECONDS = 0.4  # parse, walks, resolution, stat and hashing
_STDLIB_PATH_LIMIT = 4096
# argparse replay is quadratic in options x arguments (prefix matching).
_ARGPARSE_REPLAY_LIMIT = 256
# Attributes that reach a module's or frame's namespace directly.
_STDLIB_NAMESPACE_ATTRS = frozenset({
    "__builtins__", "__dict__", "__globals__", "_getframe", "f_back",
    "f_globals", "f_locals",
})
# A subscript store through these (`sys.argv[:] = ...`) rewrites state.
_STDLIB_STATE_ATTRS = frozenset({"argv", "modules"}) | _STDLIB_NAMESPACE_ATTRS
_ARGPARSE_PARSER_KEYWORDS = frozenset({
    "add_help", "allow_abbrev", "color", "description", "epilog",
    "formatter_class", "prefix_chars", "prog", "suggest_on_error", "usage",
})
_ARGPARSE_PARSER_PASSED = frozenset({"add_help", "allow_abbrev", "prefix_chars"})
_ARGPARSE_ARGUMENT_KEYWORDS = frozenset({
    "action", "choices", "const", "default", "dest", "help", "metavar",
    "nargs", "required", "type",
})
_ARGPARSE_ACTIONS = frozenset({
    "append", "count", "extend", "help", "store", "store_const",
    "store_false", "store_true", "version",
})
# Every way to parse a command line: a wrapper is modelled only when its
# `parse_args` is the module's one such call.
_ARGPARSE_PARSE_METHODS = frozenset({
    "parse_args", "parse_intermixed_args", "parse_known_args",
    "parse_known_intermixed_args",
})
# Parser methods that neither add options nor change parsed values.
_ARGPARSE_INERT_METHODS = frozenset({
    "error", "exit", "format_help", "format_usage", "print_help", "print_usage",
})


class _OverBudget(Exception):
    """The scan did more work than a hook may spend on it."""


class _ArgparseExit(Exception):
    """argparse would have printed a message and exited the script."""


class _ReplayParser(argparse.ArgumentParser):
    def exit(self, status: int = 0, message: str | None = None):  # noqa: A003
        raise _ArgparseExit(status)

    def error(self, message: str):
        raise _ArgparseExit(2)

    def _print_message(self, message: str, file: Any = None) -> None:
        return None


def _open_mode_directions(mode: Any) -> tuple[str, ...]:
    """("input",) for `r`, ("output",) for `w`/`x`/`a`, and () for anything
    else, including the update modes (`r+`, `w+`, `a+`): such a handle may
    only read, only write, or both, so its direction is unknown."""
    if not isinstance(mode, str) or not re.fullmatch(r"[rwxabt+]+", mode):
        return ()
    if len(set(mode)) != len(mode) or ("b" in mode and "t" in mode):
        return ()
    kinds = set(mode) & set("rwxa")
    if len(kinds) != 1:
        return ()
    if "+" in mode:
        return ()
    return ("input",) if "r" in kinds else ("output",)


def _is_literal(node: ast.AST) -> bool:
    try:
        ast.literal_eval(node)
    except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
        return False
    return True


def _is_none_literal(node: ast.AST | None) -> bool:
    return isinstance(node, ast.Constant) and node.value is None


def _is_main_guard(node: ast.AST) -> bool:
    """`if __name__ == "__main__":`"""
    test = node.test if isinstance(node, ast.If) else None
    return (
        isinstance(test, ast.Compare) and isinstance(test.left, ast.Name)
        and test.left.id == "__name__" and len(test.ops) == 1
        and isinstance(test.ops[0], ast.Eq) and len(test.comparators) == 1
        and isinstance(test.comparators[0], ast.Constant)
        and test.comparators[0].value == "__main__"
    )


_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef, ast.Module)


class _StdlibIO:
    """The certain standard-library I/O of one Python source."""

    def __init__(self, tree: ast.Module, script_args: list[str] | None,
                 deadline: float, script_file: _ScriptFile | None = None,
                 extended: bool = False) -> None:
        self.tree = tree
        self.script_args = script_args
        # `extended` turns on what main's scan does not resolve (`__file__`,
        # the argparse wrapper); without it the scan is exactly main's.
        self.extended = extended
        self.script_file = script_file if extended else None
        self.deadline = deadline
        self.parents: dict[ast.AST, ast.AST] = {}
        # Each node's enclosing scope and each statement's (block, index),
        # computed once top-down so later lookups are O(1).
        self.scopes: dict[ast.AST, ast.AST] = {}
        self.blocks: dict[ast.AST, tuple[list, int]] = {}
        self.calls_by_scope: dict[ast.AST, list[ast.Call]] = {}
        self.argv_touched = False  # any `x.argv`: argparse may not see the command line
        self.parse_calls = 0  # `x.parse_args`, `x.parse_known_args`, ...
        # Nodes inside a `try` body with handlers or `with suppress(...)`:
        # an open there may fail and be recovered from.
        self.guarded: set[ast.AST] = set()
        self.root_stores: list[ast.AST] = []
        self.counts: dict[str, int] = {}
        self.binders: dict[str, ast.AST] = {}
        self.imports: dict[str, str] = {}
        self.loads: dict[str, list[ast.Name]] = {}
        self.stored_attrs: set[str] = set()
        self.mutated_names: set[str] = set()  # `X.attr = ...`
        self.opaque = False
        self.chdir = False
        self.work = 0
        self.memo: dict[str, _StdPath | None] = {}
        self.namespaces: dict[str, dict[str, Any] | None] = {}
        self._match_name_nodes = tuple(
            node_type
            for node_type in (getattr(ast, "MatchAs", None), getattr(ast, "MatchStar", None))
            if node_type is not None
        )
        self._match_mapping_nodes = tuple(
            node_type
            for node_type in (getattr(ast, "MatchMapping", None),)
            if node_type is not None
        )
        # ast.walk is breadth-first, so a node's parent and scope are known
        # before the node itself is indexed.
        for node in ast.walk(tree):
            self._tick()
            inner = node if isinstance(node, _SCOPES) else self.scopes.get(node, tree)
            for field in ("body", "orelse", "finalbody"):
                block = getattr(node, field, None)
                if isinstance(block, list):
                    for index, statement in enumerate(block):
                        self.blocks[statement] = (block, index)
            guarded_body = node in self.guarded or (
                isinstance(node, (ast.Try, getattr(ast, "TryStar", ast.Try)))
                and node.handlers
            ) or (
                # Any context manager but a plain open may swallow an
                # exception (`suppress` under any alias, a custom guard).
                isinstance(node, (ast.With, ast.AsyncWith)) and not all(
                    isinstance(item.context_expr, ast.Call)
                    and (_call_name(item.context_expr.func) == "open"
                         or (isinstance(item.context_expr.func, ast.Attribute)
                             and item.context_expr.func.attr == "open"))
                    for item in node.items)
            )
            body = set(map(id, getattr(node, "body", []) or [])) \
                if guarded_body and node not in self.guarded else None
            for child in ast.iter_child_nodes(node):
                self.parents[child] = node
                self.scopes[child] = inner
                if node in self.guarded or (body is not None and id(child) in body):
                    self.guarded.add(child)
            self._index(node)
        self._finish_index()
        self.functions = {
            node.name: node for node in tree.body
            if isinstance(node, ast.FunctionDef) and not node.decorator_list
            and self.counts.get(node.name) == 1 and node.name not in self.mutated_names
        }
        self.reachable = self._reachable_functions()
        self.guarded_functions = self._guarded_functions()

    def _tick(self) -> None:
        self.work += 1
        if self.work > _STDLIB_WORK_LIMIT or (
            not self.work & 255 and time.monotonic() > self.deadline
        ):
            raise _OverBudget

    def _bind(self, name: str, binder: ast.AST, weight: int = 1) -> None:
        self.counts[name] = self.counts.get(name, 0) + weight
        self.binders[name] = binder

    def _index(self, node: ast.AST) -> None:
        if isinstance(node, ast.Name):
            if node.id in ("chdir", "fchdir"):
                self.chdir = True  # any binding: imports may repeat in scopes
            if isinstance(node.ctx, ast.Load):
                self.loads.setdefault(node.id, []).append(node)
                if node.id in _STDLIB_OPAQUE_BUILTINS:
                    self.opaque = True
            else:
                self._bind(node.id, self.parents.get(node, node))
        elif isinstance(node, ast.Attribute):
            # Hazards are matched by name on any receiver, not through
            # `canonical`: a repeated import in another scope hides the binding.
            if node.attr in ("chdir", "fchdir"):
                self.chdir = True
            if node.attr == "argv":
                self.argv_touched = True
            if node.attr in _ARGPARSE_PARSE_METHODS:
                self.parse_calls += 1
            if node.attr == "mock":
                self.opaque = True  # `unittest.mock.patch(...)`
            if node.attr in _STDLIB_NAMESPACE_ATTRS or node.attr in _STDLIB_OPAQUE_BUILTINS:
                self.opaque = True  # `x.__dict__[...]`, `builtins.exec(...)`
            if not isinstance(node.ctx, ast.Load):
                self.stored_attrs.add(node.attr)
                self.root_stores.append(node)
                if node.attr in _STDLIB_GUARDED_ATTRS:
                    self.opaque = True
                if isinstance(node.value, ast.Name):
                    self.mutated_names.add(node.value.id)
        elif isinstance(node, ast.Subscript):
            if not isinstance(node.ctx, ast.Load):
                self.root_stores.append(node)
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                self.calls_by_scope.setdefault(self.scopes.get(node, self.tree), []).append(node)
                if node.func.id == "getattr" and len(node.args) >= 2:
                    name = node.args[1]
                    if not (isinstance(name, ast.Constant) and isinstance(name.value, str)):
                        self.opaque = True  # any attribute, chdir included
                    elif name.value in ("chdir", "fchdir"):
                        self.chdir = True
                    elif name.value == "argv":
                        self.argv_touched = True
                    elif name.value in _ARGPARSE_PARSE_METHODS:
                        self.parse_calls += 1
                    elif name.value in _STDLIB_NAMESPACE_ATTRS:
                        self.opaque = True
        elif isinstance(node, ast.arg):
            self._bind(node.arg, node)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            self._bind(node.name, node)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                if alias.name == "*":
                    self.opaque = True
                    continue
                if isinstance(node, ast.Import):
                    local = alias.asname or alias.name.split(".", 1)[0]
                    target = alias.name if alias.asname else local
                elif node.module and node.level == 0:
                    local = alias.asname or alias.name
                    target = f"{node.module}.{alias.name}"
                else:
                    local, target = alias.asname or alias.name, None
                self._bind(local, node)
                module_parts = (getattr(node, "module", None) or "").split(".")
                if {"mock", "builtins"} & {*module_parts, *alias.name.split(".")}:
                    # `patch("builtins.open", ...)`, `from builtins import
                    # setattr as set_attr`: either can redirect `open`.
                    self.opaque = True
                if target is not None:
                    self.imports[local] = target
                    if target.rsplit(".", 1)[-1] in ("chdir", "fchdir"):
                        self.chdir = True
                    if target.rsplit(".", 1)[-1] == "argv":
                        self.argv_touched = True
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            for name in node.names:
                self._bind(name, node, weight=2)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            self._bind(node.name, node)
        elif self._match_name_nodes and isinstance(node, self._match_name_nodes) and node.name:
            self._bind(node.name, node)
        elif self._match_mapping_nodes and isinstance(node, self._match_mapping_nodes) and node.rest:
            self._bind(node.rest, node)

    def _finish_index(self) -> None:
        """Checks that need every binding known."""
        for node in self.root_stores:
            self._tick()
            # An assignment into an imported module (`argparse.X.parse_args
            # = ...`, `s.argv[:] = ...`) can change any call into it.
            attrs = set()
            root = node
            while isinstance(root, (ast.Attribute, ast.Subscript, ast.Call)):
                self._tick()
                if isinstance(root, ast.Attribute):
                    attrs.add(root.attr)
                root = root.func if isinstance(root, ast.Call) else root.value
            if not isinstance(root, ast.Name) or not isinstance(
                    self.binders.get(root.id), (ast.Import, ast.ImportFrom)):
                continue
            if isinstance(node, ast.Attribute) or attrs & _STDLIB_STATE_ATTRS:
                self.opaque = True
        for name, binder in self.binders.items():
            if not isinstance(binder, ast.Import):
                continue
            for load in self.loads.get(name, []):
                self._tick()
                parent = self.parents.get(load)
                if not (isinstance(parent, ast.Attribute) and parent.value is load):
                    self.opaque = True  # a module aliased or passed on

    # -- structure --

    def _scope(self, node: ast.AST) -> ast.AST:
        return self.scopes.get(node, self.tree)

    def _call_sites(self, name: str) -> list[ast.Call] | None:
        """Every call of a module function, or None if it is used otherwise."""
        calls = []
        for load in self.loads.get(name, []):
            call = self.parents.get(load)
            if not isinstance(call, ast.Call) or call.func is not load:
                return None
            if any(isinstance(a, ast.Starred) for a in call.args) or any(
                k.arg is None for k in call.keywords
            ):
                return None
            calls.append(call)
        return calls

    def _reachable_functions(self) -> set[str]:
        """Module functions called from module-level code, transitively."""
        reachable: set[str] = set()
        pending: list[ast.AST] = [self.tree]
        while pending:
            scope = pending.pop()
            for node in self.calls_by_scope.get(scope, []):
                self._tick()
                name = node.func.id
                if name in self.functions and name not in reachable:
                    reachable.add(name)
                    pending.append(self.functions[name])
        return reachable

    def _guarded_functions(self) -> set[str]:
        """Module functions with any call site in guarded code, or in
        another such function: an open in them may fail and be recovered
        from by the caller."""
        guarded: set[str] = set()
        changed = True
        while changed:
            changed = False
            for scope, calls in self.calls_by_scope.items():
                in_guarded = isinstance(scope, ast.FunctionDef) and scope.name in guarded
                for call in calls:
                    self._tick()
                    name = call.func.id
                    if name in self.functions and name not in guarded \
                            and (in_guarded or call in self.guarded):
                        guarded.add(name)
                        changed = True
        return guarded

    def _runs(self, node: ast.AST) -> bool:
        """Whether a node is in module code or a reachable function."""
        scope = self._scope(node)
        return scope is self.tree or (
            isinstance(scope, ast.FunctionDef) and scope.name in self.reachable
            and self.functions.get(scope.name) is scope
        )

    def canonical(self, func: ast.AST) -> str | None:
        """The dotted name a callee denotes, through one import or a builtin."""
        name = _call_name(func)
        if name is None or _call_root(func) is None:
            return None
        root, _, rest = name.partition(".")
        count = self.counts.get(root, 0)
        if count == 0:
            return name  # a builtin (star imports and exec make `opaque`)
        if count == 1 and root in self.imports:
            return self.imports[root] + ("." + rest if rest else "")
        return None

    # -- values --

    def _bounded(self, text: str, is_path: bool) -> _StdPath | None:
        return _StdPath(text, is_path) if len(text) <= _STDLIB_PATH_LIMIT else None

    def value(self, node: ast.AST | None) -> _StdPath | None:
        """The one value a path or mode expression has, or None."""
        self._tick()
        if isinstance(node, ast.Constant):
            return self._bounded(node.value, False) if isinstance(node.value, str) else None
        if isinstance(node, ast.Name):
            return self._name_value(node.id)
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Div)):
            left = self.value(node.left)
            right = self.value(node.right) if left is not None else None
            if left is None or right is None:
                return None
            if isinstance(node.op, ast.Add):
                if left.is_path or right.is_path:
                    return None  # Path + str is a TypeError
                return self._bounded(left.text + right.text, False)
            if not (left.is_path or right.is_path):
                return None  # str / str is a TypeError
            return self._bounded(str(Path(left.text, right.text)), True)
        if isinstance(node, ast.Call):
            return self._call_value(node)
        if isinstance(node, ast.Attribute) and node.attr == "parent":
            inner = self.value(node.value)
            if inner is not None and inner.file and inner.is_path:
                return _StdPath(str(Path(inner.text).parent), True, True)
        if isinstance(node, ast.Subscript):
            return self._parents_value(node)
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            return self._namespace_value(node.value.id, node.attr)
        return None

    # -- `__file__` --

    def _file_bound(self) -> bool:
        """Whether `__file__` is the script's own path: certain, never
        rebound, and (for a relative word, made absolute only when the
        script asks) no chdir that could precede that."""
        return self.script_file is not None and "__file__" not in self.counts \
            and "__file__" not in self.stored_attrs \
            and (self.script_file.absolute or not self.chdir)

    def _file_read_before_binding(self) -> bool:
        """Whether `__file__` is read anywhere at or before its first
        assignment's line (or the binding is not a plain statement)."""
        binder = self.binders.get("__file__")
        line = getattr(binder, "lineno", None)
        if line is None:
            return True
        return any(isinstance(n, ast.Name) and n.id == "__file__"
                   and isinstance(n.ctx, ast.Load) and n.lineno <= line
                   for n in ast.walk(self.tree))

    def _file_operand(self, node: ast.AST) -> _StdPath | None:
        """`__file__` or `Path(__file__)` itself, made absolute: the operand
        of `abspath`/`realpath`/`resolve()`/`absolute()`. Every component of
        a certain script path is real, so all four give the same path."""
        if not self._file_bound():
            return None
        if isinstance(node, ast.Name) and node.id == "__file__":
            return _StdPath(self.script_file.path, False, True)
        if isinstance(node, ast.Call) and not node.keywords and len(node.args) == 1 \
                and self.canonical(node.func) in _STDLIB_PATH_CONSTRUCTORS \
                and isinstance(node.args[0], ast.Name) and node.args[0].id == "__file__":
            return _StdPath(self.script_file.path, True, True)
        return None

    def _file_value(self, node: ast.AST) -> _StdPath | None:
        """A value derived from `__file__` by its ancestors alone."""
        if self.script_file is None:
            return None  # main's scan: no `__file__` resolution at all
        value = self._file_operand(node)
        if value is None:
            value = self.value(node)
        return value if value is not None and value.file else None

    def _parents_value(self, node: ast.Subscript) -> _StdPath | None:
        """`<__file__ path>.parents[<literal non-negative int>]`."""
        index = node.slice
        if not (isinstance(node.value, ast.Attribute) and node.value.attr == "parents"
                and isinstance(index, ast.Constant) and type(index.value) is int
                and index.value >= 0):
            return None
        inner = self.value(node.value.value)
        if inner is None or not inner.file or not inner.is_path:
            return None
        parents = Path(inner.text).parents
        if index.value >= len(parents):
            return None  # an IndexError when the script runs
        return _StdPath(str(parents[index.value]), True, True)

    def _all(self, nodes: list[ast.AST]) -> list[str] | None:
        out = []
        for node in nodes:
            item = self.value(node)
            if item is None:
                return None
            out.append(item.text)
        return out

    def _call_value(self, node: ast.Call) -> _StdPath | None:
        if node.keywords or any(isinstance(a, ast.Starred) for a in node.args):
            return None
        name = self.canonical(node.func)
        if name in _STDLIB_PATH_CONSTRUCTORS:
            if len(node.args) == 1:
                inner = self.value(node.args[0])
                if inner is not None and inner.file:
                    return _StdPath(inner.text, True, True)
            parts = self._all(node.args)
            return None if parts is None else self._bounded(str(Path(*parts)), True)
        if name in ("os.path.abspath", "os.path.realpath") and len(node.args) == 1:
            inner = self._file_value(node.args[0])
            return None if inner is None else _StdPath(inner.text, False, True)
        if name == "os.path.dirname" and len(node.args) == 1:
            inner = self.value(node.args[0])
            return None if inner is None or not inner.file \
                else _StdPath(os.path.dirname(inner.text), False, True)
        if isinstance(node.func, ast.Attribute) and node.func.attr in ("resolve", "absolute") \
                and not node.args:
            inner = self._file_value(node.func.value)
            return None if inner is None or not inner.is_path \
                else _StdPath(inner.text, True, True)
        if name == "os.path.join" and node.args:
            parts = self._all(node.args)
            return None if parts is None else self._bounded(os.path.join(*parts), False)
        if name in ("str", "os.fspath") and len(node.args) == 1:
            inner = self.value(node.args[0])
            return None if inner is None else _StdPath(inner.text, False, inner.file)
        if isinstance(node.func, ast.Attribute) and node.func.attr == "joinpath":
            base = self.value(node.func.value)
            parts = self._all(node.args) if base is not None and base.is_path else None
            return None if parts is None else self._bounded(
                str(Path(base.text, *parts)), True)
        return None

    def _name_value(self, name: str) -> _StdPath | None:
        if name in self.memo:
            return self.memo[name]
        self.memo[name] = None  # a cycle resolves to nothing
        result = None
        if name == "__file__" and self._file_bound():
            result = self._file_operand(ast.Name("__file__")) \
                if self.script_file.absolute else None
        # A script that assigns `__file__` itself (or a scan with no certain
        # script) resolves the name as any module constant, as before, but
        # only when every read follows the assignment: a read before it is
        # the predefined `__file__`, not the later value.
        elif name == "__file__" and self._file_read_before_binding():
            result = None
        elif self.counts.get(name) == 1 and name not in self.stored_attrs:
            binder = self.binders.get(name)
            if isinstance(binder, ast.Assign) and self.parents.get(binder) is self.tree \
                    and all(isinstance(t, ast.Name) for t in binder.targets):
                result = self.value(binder.value)
            elif isinstance(binder, ast.arg):
                result = self._parameter_value(binder)
        self.memo[name] = result
        return result

    def _parameter_value(self, arg: ast.arg) -> _StdPath | None:
        arguments = self.parents.get(arg)
        function = self.parents.get(arguments)
        if not isinstance(function, ast.FunctionDef) \
                or self.functions.get(function.name) is not function \
                or function.name not in self.reachable:
            return None
        calls = self._call_sites(function.name)
        if calls is None or len(calls) != 1:
            return None
        certain, expression = self._argument_at(function, arg, calls[0])
        return self.value(expression) if certain and expression is not None else None

    def _argument_at(self, function: ast.FunctionDef, arg: ast.arg,
                     call: ast.Call) -> tuple[bool, ast.AST | None]:
        """(certain, the expression one call passes for `arg`)."""
        spec = function.args
        if arg is spec.vararg or arg is spec.kwarg:
            return False, None
        positional = [*spec.posonlyargs, *spec.args]
        if arg in positional:
            index = positional.index(arg)
            if index < len(call.args):
                return True, call.args[index]
            if arg not in spec.posonlyargs:
                for keyword in call.keywords:
                    if keyword.arg == arg.arg:
                        return True, keyword.value
            offset = index - (len(positional) - len(spec.defaults))
            return (True, spec.defaults[offset]) if offset >= 0 else (False, None)
        if arg in spec.kwonlyargs:
            for keyword in call.keywords:
                if keyword.arg == arg.arg:
                    return True, keyword.value
            default = spec.kw_defaults[spec.kwonlyargs.index(arg)]
            return (True, default) if default is not None else (False, None)
        return False, None

    # -- argparse --

    def _is_process_argv(self, node: ast.AST | None, guard: frozenset = frozenset()) -> bool:
        """Whether a `parse_args` argument means the script's own argv."""
        if node is None or (isinstance(node, ast.Constant) and node.value is None):
            return True
        if isinstance(node, ast.Name) and node.id not in guard \
                and self.counts.get(node.id) == 1 \
                and isinstance(self.binders.get(node.id), ast.arg):
            arg = self.binders[node.id]
            function = self.parents.get(self.parents.get(arg))
            if not isinstance(function, ast.FunctionDef) \
                    or self.functions.get(function.name) is not function:
                return False
            calls = self._call_sites(function.name)
            if not calls or len(calls) != 1:
                return False
            certain, expression = self._argument_at(function, arg, calls[0])
            return certain and self._is_process_argv(expression, guard | {node.id})
        return False

    def _namespace_escapes(self, name: str) -> bool:
        """Whether a namespace is used other than by reading `ns.option`."""
        for load in self.loads.get(name, []):
            attribute = self.parents.get(load)
            if not isinstance(attribute, ast.Attribute) or attribute.value is not load \
                    or not isinstance(attribute.ctx, ast.Load) \
                    or attribute.attr.startswith("_"):
                return True
            # `ns.option` itself must not be called or mutated through.
            outer = self.parents.get(attribute)
            if isinstance(outer, ast.Call) and outer.func is attribute:
                return True
        return name in self.mutated_names

    def _namespace(self, name: str) -> dict[str, Any] | None:
        if name not in self.namespaces:
            self.namespaces[name] = None
            try:
                self.namespaces[name] = self._replay_parser(name)
            except _OverBudget:
                raise
            except Exception:  # argparse exits, or a value is not a literal
                self.namespaces[name] = None
        return self.namespaces[name]

    def _replay_parser(self, name: str) -> dict[str, Any] | None:
        if self.script_args is None or self.opaque or self.counts.get(name) != 1 \
                or len(self.script_args) > _ARGPARSE_REPLAY_LIMIT:
            return None
        args_stmt = self.binders.get(name)
        if not (isinstance(args_stmt, ast.Assign) and len(args_stmt.targets) == 1
                and isinstance(args_stmt.targets[0], ast.Name)):
            return None
        parse_call = args_stmt.value
        # The statement that ends the parser's setup: `args = parser.parse_args()`
        # itself, or a wrapper's `return parser.parse_args(argv)`.
        end_stmt: ast.AST = args_stmt
        wrapped = isinstance(parse_call, ast.Call) and isinstance(parse_call.func, ast.Name)
        if wrapped:
            if not self.extended:
                return None
            found = self._wrapped_parse_call(args_stmt, parse_call)
            if found is None:
                return None
            parse_call, end_stmt = found
        if not (isinstance(parse_call, ast.Call) and isinstance(parse_call.func, ast.Attribute)
                and parse_call.func.attr == "parse_args"
                and isinstance(parse_call.func.value, ast.Name)):
            return None
        if parse_call.keywords or len(parse_call.args) > 1 or not (
                wrapped or self._is_process_argv(
                    parse_call.args[0] if parse_call.args else None)):
            return None
        if self._namespace_escapes(name) or self.argv_touched:
            return None
        if not self._runs(args_stmt):
            return None
        parser_name = parse_call.func.value.id
        if self.counts.get(parser_name) != 1 or parser_name in self.mutated_names:
            return None
        parser_stmt = self.binders[parser_name]
        parser_value = parser_stmt.value if isinstance(parser_stmt, ast.Assign) else None
        if not isinstance(parser_value, ast.Call) \
                or self.canonical(parser_value.func) != "argparse.ArgumentParser" \
                or len(parser_value.args) > 1 or len(parser_stmt.targets) != 1:
            return None
        settings: dict[str, Any] = {}
        for keyword in parser_value.keywords:
            if keyword.arg not in _ARGPARSE_PARSER_KEYWORDS:
                return None
            if keyword.arg in _ARGPARSE_PARSER_PASSED:
                settings[keyword.arg] = ast.literal_eval(keyword.value)
        block = self._block_of(parser_stmt)
        if block is None:
            return None
        start = self._position(parser_stmt)
        # `args = parser.parse_args()` follows in the same block, or in an
        # `if __name__ == "__main__":` that does.
        if self._block_of(end_stmt) is block:
            end = self._position(end_stmt)
        elif wrapped:
            return None
        else:
            guard = self.parents.get(args_stmt)
            if not (_is_main_guard(guard) and self._block_of(args_stmt) is guard.body
                    and self._block_of(guard) is block):
                return None
            end = self._position(guard)
        if start >= end:
            return None
        add_calls = []
        for load in self.loads.get(parser_name, []):
            attribute = self.parents.get(load)
            call = self.parents.get(attribute)
            if not isinstance(attribute, ast.Attribute) or not isinstance(call, ast.Call) \
                    or call.func is not attribute:
                return None
            if attribute.attr in _ARGPARSE_INERT_METHODS or call is parse_call:
                continue
            statement = self.parents.get(call)
            if attribute.attr != "add_argument" or not isinstance(statement, ast.Expr) \
                    or self._block_of(statement) is not block \
                    or not start < self._position(statement) < end:
                return None
            add_calls.append(call)
            if len(add_calls) > _ARGPARSE_REPLAY_LIMIT:
                return None
        parser = _ReplayParser(prog="script", **settings)
        # dest -> (marker, default expression, type is Path) for the options
        # whose value can be a path: a plain `store` with no nargs or const.
        eligible: dict[str, tuple[object, ast.AST | None, bool]] = {}
        dests: set[str] = set()
        variable_positionals = 0
        for call in add_calls:
            self._tick()
            if call.keywords and any(k.arg is None for k in call.keywords):
                return None
            if any(isinstance(a, ast.Starred) for a in call.args):
                return None
            flags = [ast.literal_eval(a) for a in call.args]
            if not all(isinstance(f, str) for f in flags):
                return None
            options: dict[str, Any] = {}
            type_kind = "str"
            default_node: ast.AST | None = None
            for keyword in call.keywords:
                if keyword.arg not in _ARGPARSE_ARGUMENT_KEYWORDS:
                    return None
                if keyword.arg in ("help", "metavar"):
                    continue
                if keyword.arg == "type":
                    kind = self.canonical(keyword.value)
                    if kind in _STDLIB_PATH_CONSTRUCTORS:
                        type_kind = "path"
                    elif kind in ("int", "float"):
                        type_kind = "number"
                        options["type"] = int if kind == "int" else float
                    elif kind != "str":
                        return None  # an unknown converter may reject a value
                elif keyword.arg == "default":
                    default_node = keyword.value
                else:
                    options[keyword.arg] = ast.literal_eval(keyword.value)
            if type_kind == "path" and "choices" in options:
                # argparse checks choices after `type=Path`, so string choices
                # reject every value; the replay (no converter) would not.
                return None
            action_name = options.get("action", "store")
            if action_name not in _ARGPARSE_ACTIONS:
                return None
            prefix = settings.get("prefix_chars", "-")
            if "nargs" in options and flags and not flags[0][:1] in prefix:
                # Several positionals with nargs make argparse backtrack,
                # with no bound on its cost: allow one, decline more.
                variable_positionals += 1
                if variable_positionals > 1:
                    return None
            path_like = action_name == "store" and type_kind != "number" \
                and "nargs" not in options and "const" not in options
            marker = object()
            if path_like:
                # A marker tells a default apart from a value given on the
                # command line; the default expression is resolved lazily.
                options["default"] = marker
            action = parser.add_argument(*flags, **options)
            if action.dest in dests:
                return None  # two options write one attribute
            dests.add(action.dest)
            if path_like:
                eligible[action.dest] = (marker, default_node, type_kind == "path")
        for _ in self.script_args:
            self._tick()
        namespace = parser.parse_args(list(self.script_args))
        result: dict[str, Any] = {}
        for dest, (marker, default_node, type_is_path) in eligible.items():
            raw = getattr(namespace, dest, None)
            if raw is marker:
                result[dest] = ("default", default_node, type_is_path)
            elif isinstance(raw, str):
                # argparse applies `type=Path`, which normalises the text.
                result[dest] = ("value", _StdPath(str(Path(raw)) if type_is_path else raw,
                                                  type_is_path))
        return result

    def _wrapped_parse_call(
        self, args_stmt: ast.Assign, call: ast.Call
    ) -> tuple[ast.Call, ast.Return] | None:
        """`(parser.parse_args(argv), its return)` for `args = wrapper(argv)`
        when the wrapper's `argv` is provably None, so argparse reads the
        command line. The one modelled shape:

            def parse_args(argv=None):
                parser = argparse.ArgumentParser(...)
                parser.add_argument(...)
                return parser.parse_args(argv)

            def main(argv=None):
                args = parse_args(argv)     # or parse_args()

            if __name__ == "__main__":
                main()     # or sys.exit(main()), raise SystemExit(main())

        Each `argv` is resolved in its own function, not by module-unique
        name, and must be used only where shown. The wrapper has this one
        call site, and its `parse_args` is the module's only parse call."""
        wrapper = self.functions.get(call.func.id)
        if wrapper is None or call.keywords or self.parse_calls != 1 \
                or self._call_sites(wrapper.name) != [call]:
            return None
        param = self._none_default_parameter(wrapper)
        last = wrapper.body[-1]
        if not self._straight_line(wrapper, last):
            return None
        inner = last.value if isinstance(last, ast.Return) else None
        if param is None or not isinstance(inner, ast.Call) or inner.keywords \
                or len(inner.args) != 1 or not isinstance(inner.args[0], ast.Name) \
                or inner.args[0].id != param.arg \
                or not self._used_only_at(wrapper, param, inner.args[0]):
            return None
        if not call.args:
            return inner, last
        caller = self._scope(args_stmt)
        if len(call.args) != 1 or not isinstance(call.args[0], ast.Name) \
                or not isinstance(caller, ast.FunctionDef) \
                or self.functions.get(caller.name) is not caller:
            return None
        outer = self._none_default_parameter(caller, call.args[0].id)
        if outer is None or not self._used_only_at(caller, outer, call.args[0]):
            return None
        sites = self._call_sites(caller.name)
        if not sites or len(sites) != 1 or sites[0].args or sites[0].keywords \
                or not self._called_from_main_guard(sites[0]):
            return None
        return inner, last

    def _straight_line(self, function: ast.FunctionDef, last: ast.stmt) -> bool:
        """Whether a function can only end at its last statement: before it,
        only assignments and expression statements, and nowhere a return,
        raise, yield, await or nested scope (no branch, loop, `with` or
        `try` can return some other value first)."""
        if not all(isinstance(statement, (ast.Assign, ast.AnnAssign, ast.Expr))
                   for statement in function.body[:-1]):
            return False
        for node in ast.walk(function):
            self._tick()
            if node is function or node is last:
                continue
            if isinstance(node, (ast.Return, ast.Raise, ast.Yield, ast.YieldFrom,
                                 ast.Await, ast.FunctionDef, ast.AsyncFunctionDef,
                                 ast.Lambda, ast.ClassDef)):
                return False
        return True

    def _none_default_parameter(
        self, function: ast.FunctionDef, name: str | None = None
    ) -> ast.arg | None:
        """The function's parameter (its only one when ``name`` is None)
        whose default is a literal None."""
        spec = function.args
        positional = [*spec.posonlyargs, *spec.args]
        if name is None and (len(positional) != 1 or spec.vararg or spec.kwarg
                             or spec.kwonlyargs):
            return None
        for index, arg in enumerate(positional):
            if name is None or arg.arg == name:
                offset = index - (len(positional) - len(spec.defaults))
                default = spec.defaults[offset] if offset >= 0 else None
                return arg if _is_none_literal(default) else None
        for arg, default in zip(spec.kwonlyargs, spec.kw_defaults):
            if arg.arg == name:
                return arg if _is_none_literal(default) else None
        return None

    def _used_only_at(self, function: ast.FunctionDef, param: ast.arg,
                      load: ast.Name) -> bool:
        """Whether a parameter is never rebound, shadowed or used except at
        ``load``, anywhere in its function (nested scopes included)."""
        for node in ast.walk(function):
            self._tick()
            if isinstance(node, ast.Name) and node.id == param.arg and node is not load:
                return False
            if isinstance(node, ast.arg) and node.arg == param.arg and node is not param:
                return False
            if isinstance(node, (ast.Global, ast.Nonlocal)) and param.arg in node.names:
                return False
        return True

    def _called_from_main_guard(self, call: ast.Call) -> bool:
        """`main()`, `sys.exit(main())` or `raise SystemExit(main())` as a
        statement of a module-level `if __name__ == "__main__":`."""
        statement = self.parents.get(call)
        if isinstance(statement, ast.Call):
            outer = statement
            name = self.canonical(outer.func)
            if outer.keywords or len(outer.args) != 1 or outer.args[0] is not call:
                return False
            statement = self.parents.get(outer)
            if not ((name == "sys.exit" and isinstance(statement, ast.Expr))
                    or (name == "SystemExit" and isinstance(statement, ast.Raise)
                        and statement.exc is outer and statement.cause is None)):
                return False
        elif not isinstance(statement, ast.Expr):
            return False
        guard = self.parents.get(statement)
        return _is_main_guard(guard) and self.parents.get(guard) is self.tree \
            and self._block_of(statement) is guard.body

    def _block_of(self, statement: ast.AST) -> list[ast.stmt] | None:
        entry = self.blocks.get(statement)
        return entry[0] if entry is not None else None

    def _position(self, statement: ast.AST) -> int:
        return self.blocks[statement][1]

    def _namespace_value(self, name: str, attr: str) -> _StdPath | None:
        namespace = self._namespace(name)
        entry = namespace.get(attr) if namespace is not None else None
        if entry is None:
            return None
        if entry[0] == "value":
            return entry[1]
        if entry[1] is None:
            return None
        default = self.value(entry[1])
        if default is None:
            return None
        # argparse converts a string default with the option's `type`;
        # `Path()` normalises the text (`analysis/` -> `analysis`).
        if entry[2] and not default.is_path:
            return _StdPath(str(Path(default.text)), True)
        return _StdPath(default.text, default.is_path or entry[2])

    # -- sinks --

    def collect(self) -> tuple[list[str], list[str]]:
        inputs: set[str] = set()
        outputs: set[str] = set()
        if self.opaque:
            return [], []
        for node in ast.walk(self.tree):
            self._tick()
            if not isinstance(node, ast.Call) or any(
                isinstance(a, ast.Starred) for a in node.args
            ) or any(k.arg is None for k in node.keywords):
                continue
            found = self._sink(node)
            if found is None or node in self.guarded or not self._runs(node):
                continue
            scope = self._scope(node)
            if isinstance(scope, ast.FunctionDef) and scope.name in self.guarded_functions:
                continue
            path_node, mode_node, needs_path = found
            path = self.value(path_node) if path_node is not None else None
            if path is None or (needs_path and not path.is_path):
                continue  # a str has no `.open`: the call fails
            if isinstance(mode_node, str):
                directions = _open_mode_directions(mode_node)
            else:
                mode = self.value(mode_node)
                directions = _open_mode_directions(mode.text) if mode else ()
            text = path.text
            if not directions or not text or "\0" in text or _is_url(text) \
                    or ".." in Path(text).parts:
                continue
            if self.chdir and not os.path.isabs(text):
                continue  # the working directory may have changed
            for direction in directions:
                (inputs if direction == "input" else outputs).add(text)
        return sorted(inputs), sorted(outputs)

    def _keyword(self, node: ast.Call, name: str) -> ast.AST | None:
        for keyword in node.keywords:
            if keyword.arg == name:
                return keyword.value
        return None

    def _plain_open_arguments(self, node: ast.Call, positional: int,
                              names: frozenset[str]) -> bool:
        """At most `positional` positionals (the path and mode slots), and
        only keywords in `names` or literal ones that cannot redirect the
        open (an `opener`, positional or not, can)."""
        if len(node.args) > positional:
            return False
        return all(
            keyword.arg in names
            or (keyword.arg in _STDLIB_OPEN_LITERAL_KEYWORDS
                and _is_literal(keyword.value))
            for keyword in node.keywords
        )

    def _sink(self, node: ast.Call):
        """(path expression, mode, receiver must be a Path) for an I/O call."""
        name = self.canonical(node.func)
        if name in ("open", "io.open"):
            if not self._plain_open_arguments(node, 2, frozenset({"file", "mode"})):
                return None
            path = node.args[0] if node.args else self._keyword(node, "file")
            mode = node.args[1] if len(node.args) > 1 else self._keyword(node, "mode")
            return path, mode if mode is not None else "r", False
        if name in _STDLIB_READER_HELPERS:
            path = node.args[0] if node.args else self._keyword(node, "path")
            return path, "r", False
        if isinstance(node.func, ast.Attribute):
            method = node.func.attr
            if method in _STDLIB_PATH_METHODS:
                return node.func.value, _STDLIB_PATH_METHODS[method], True
            if method == "open":
                if not self._plain_open_arguments(node, 1, frozenset({"mode"})):
                    return None
                mode = node.args[0] if node.args else self._keyword(node, "mode")
                return node.func.value, mode if mode is not None else "r", True
        return None


_CODING_COOKIE_RX = re.compile(r"^[ \t\f]*#.*?coding[:=][ \t]*([-\w.]+)", re.MULTILINE)


def _decoded_as_python_would(source: str) -> bool:
    """Whether the text is what Python itself decoded: UTF-8 with no
    replacement characters and no other encoding cookie."""
    if "\ufffd" in source:
        return False
    head = "\n".join(source.splitlines()[:2])
    cookie = _CODING_COOKIE_RX.search(head)
    return cookie is None or cookie.group(1).lower().replace("_", "-") in (
        "utf-8", "utf8", "utf-8-sig")


def _stdlib_analysis(
    source: str, script_args: list[str] | None, deadline: float | None = None,
    script_file: _ScriptFile | None = None, extended: bool = False,
) -> tuple[list[str], list[str]] | None:
    """Paths a Python source certainly opens through the standard library,
    or None when it cannot be analysed within the bounds (too large, not
    parsable, not decoded as Python would, over the work budget or past
    ``deadline``)."""
    if deadline is None:
        deadline = time.monotonic() + _STDLIB_DEADLINE_SECONDS
    if len(source) > _STDLIB_SOURCE_LIMIT \
            or len(source.encode("utf-8", "surrogatepass")) > _STDLIB_SOURCE_LIMIT:
        return None
    if not _decoded_as_python_would(source):
        return None  # a literal may name another file than Python opened
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return None
    if time.monotonic() > deadline:
        return None
    try:
        return _StdlibIO(tree, script_args, deadline, script_file, extended).collect()
    except (_OverBudget, RecursionError, MemoryError):
        return None


class _HashBudget:
    """One budget for hashing the files only the stdlib scan inferred, across
    every event of a call: a total of bytes and a deadline. A file over it is
    recorded with `sha256: null, hash_status: "skipped-budget"`, as a config
    over the config budget is."""

    def __init__(self, max_bytes: int = 128 * 1024**2, seconds: float = 0.25) -> None:
        self.bytes_left = max_bytes
        self.deadline = time.monotonic() + seconds

    def until(self, deadline: float) -> "_HashBudget":
        """This budget's bytes, with the earlier of the two deadlines."""
        self.deadline = min(self.deadline, deadline)
        return self

    def take(self, size: int) -> bool:
        if size > self.bytes_left or time.monotonic() >= self.deadline:
            return False
        self.bytes_left -= size
        return True


def _budgeted_file_record(path_str: str, cwd: Path, budget: _HashBudget) -> dict:
    """`file_record`, with hashing under the shared budget."""
    path = Path(path_str)
    if not path.is_absolute():
        path = cwd / path
    rec: dict = {"path": str(path)}
    try:
        info = path.stat()
    except (OSError, ValueError):
        rec["_missing"] = True
        return rec
    rec["size_bytes"] = info.st_size
    if not stat.S_ISREG(info.st_mode) or info.st_size > SIZE_LIMIT_BYTES:
        rec["sha256"] = None
        return rec
    if not budget.take(info.st_size):
        rec.update(sha256=None, hash_status="skipped-budget")
        return rec
    try:
        with _open_regular(path) as handle:
            if handle is None:
                rec["sha256"] = None
                return rec
            digest = hashlib.sha256()
            for chunk in iter(lambda: handle.read(1 << 20), b""):
                if time.monotonic() >= budget.deadline:
                    rec.update(sha256=None, hash_status="skipped-budget")
                    return rec
                digest.update(chunk)
    except OSError:
        rec["sha256"] = None
        return rec
    rec["sha256"] = digest.hexdigest()
    return rec


def _stdlib_static_io(
    source: str, script_args: list[str] | None,
    script_file: _ScriptFile | None = None,
) -> tuple[list[str], list[str]]:
    """Paths a Python source certainly opens through the standard library."""
    return _stdlib_analysis(
        source, script_args, script_file=script_file, extended=True) or ([], [])


def _certain_script_file(
    script_path: Path | None, script_word: str | None, cwd: Path | None
) -> _ScriptFile | None:
    """`__file__` for `python <script_word>` run in ``cwd``, or None unless
    it is certain.

    Python sets it to the word, made absolute (3.9+) by joining the physical
    working directory without normalising. So the word must be spelled in
    normal form (no `.`, `..` or doubled `/`), must name ``script_path``,
    and no component of that path, the working directory's included, may be
    a symlink: then `abspath`, `realpath` and `resolve()` all agree with it.
    """
    if not script_word or script_path is None or cwd is None:
        return None
    try:
        if "\0" in script_word or os.path.normpath(script_word) != script_word:
            return None
        named = script_word if os.path.isabs(script_word) \
            else os.path.join(str(cwd), script_word)
        path = str(script_path)
        if os.path.abspath(named) != path or os.path.realpath(path) != path:
            return None
    except (OSError, ValueError):
        return None
    return _ScriptFile(path, os.path.isabs(script_word))


def _stdlib_additions(
    source: str,
    language: str | None,
    script_args: list[str] | None,
    cwd: Path,
    args: argparse.Namespace,
    inputs: list[str],
    outputs: list[str],
    hash_budget: _HashBudget | None,
    script_file: _ScriptFile | None = None,
) -> tuple[list[dict], list[dict]]:
    """File records the stdlib scan adds to what the reader/writer scan and
    repository recovery found. Additive only: it reads their result but never
    changes it. Only paths inside the repository that are not already
    recorded (by full path identity) are added, at most `_STDLIB_PATH_CAP`;
    parse, walks, resolution, stat and hashing share one deadline, and over
    any bound nothing is added.

    Main's scan runs first, unchanged. The resolution main's scan lacks
    (`__file__`, the argparse wrapper) runs second, under its own cap, work
    budget and deadline, and adds only paths the first did not find: over
    any of its bounds it adds nothing, and main's records stand."""
    if language != "python":
        return [], []
    budget = hash_budget or _HashBudget()
    deadline = time.monotonic() + _STDLIB_DEADLINE_SECONDS
    found = _stdlib_analysis(source, script_args, deadline)
    added = _stdlib_records(found, cwd, args, inputs, outputs, budget, deadline)
    if not ((script_file is not None and "__file__" in source) or "parse_args" in source):
        return added  # the extended scan cannot resolve anything more
    deadline = time.monotonic() + _STDLIB_DEADLINE_SECONDS
    extended = _stdlib_analysis(source, script_args, deadline, script_file, extended=True)
    if not extended:
        return added
    known = found or ([], [])
    new = ([p for p in extended[0] if p not in known[0]],
           [p for p in extended[1] if p not in known[1]])
    more = _stdlib_records(
        new, cwd, args,
        [*inputs, *(record["path"] for record in added[0])],
        [*outputs, *(record["path"] for record in added[1])],
        budget, deadline)
    return added[0] + more[0], added[1] + more[1]


def _stdlib_records(
    found: tuple[list[str], list[str]] | None,
    cwd: Path,
    args: argparse.Namespace,
    inputs: list[str],
    outputs: list[str],
    budget: _HashBudget,
    deadline: float,
) -> tuple[list[dict], list[dict]]:
    """Records for one scan's paths: all of them, or none over a bound."""
    if not found or not (found[0] or found[1]):
        return [], []
    if len(found[0]) + len(found[1]) > _STDLIB_PATH_CAP:
        return [], []
    root = _record_root(args, cwd)
    if root is None:
        return [], []
    try:
        physical_cwd = os.path.realpath(cwd)
    except (OSError, ValueError):
        return [], []

    def identity(value: str) -> str:
        path = Path(value)
        if not path.is_absolute():
            path = cwd / path
        return os.path.normpath(os.path.abspath(path))

    budget = budget.until(deadline)
    added: tuple[list[dict], list[dict]] = ([], [])
    for found_paths, existing, out in zip(found, (inputs, outputs), added):
        known = {identity(value) for value in existing}
        for value in found_paths:
            if time.monotonic() > deadline:
                return [], []
            if identity(value) in known:
                continue
            located = os.path.normpath(os.path.join(physical_cwd, value))
            try:
                inside = os.path.commonpath([located, root]) == root
            except ValueError:
                inside = False
            if not inside:
                continue  # framing a path outside the repository is unbounded
            known.add(identity(value))
            record = _budgeted_file_record(value, cwd, budget)
            record["source"] = "inferred-static"
            out.append(record)
    if time.monotonic() > deadline + 0.05:
        return [], []  # a stat or hash chunk overran: add nothing
    return added


def _repository_literal_io(
    source: str,
    cwd: Path,
    static_inputs: list[str],
    static_outputs: list[str],
) -> tuple[list[str], list[str]]:
    """Recover unique existing paths named by dynamic Path expressions.

    This is a conservative post-execution fallback. It never guesses when a
    basename occurs more than once in the repository. Direction comes from the
    reader/writer call, never from a directory name. The literal regex scanner
    remains authoritative for direct reader/writer calls, which are removed
    before repository discovery so resolved I/O never pays for a tree scan.
    """
    input_literals, output_literals = _io_literal_filenames(source)

    def identity(value: str) -> str:
        path = Path(value)
        if not path.is_absolute():
            path = cwd / path
        return os.path.normpath(os.path.abspath(path))

    known_inputs = {identity(value) for value in static_inputs}
    known_outputs = {identity(value) for value in static_outputs}
    input_literals = {
        value for value in input_literals if identity(value) not in known_inputs
    }
    output_literals = {
        value for value in output_literals if identity(value) not in known_outputs
    }
    literals = input_literals | output_literals
    if not literals:
        return [], []
    root = _repository_root(cwd)
    if root is None:
        return [], []

    wanted_basenames = {Path(value).name for value in literals}
    matches: dict[str, list[Path]] = {name: [] for name in wanted_basenames}
    directories = [root]
    entries_seen = 0
    while directories:
        directory = directories.pop()
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    entries_seen += 1
                    if entries_seen > _REPOSITORY_SCAN_ENTRY_LIMIT:
                        return [], []
                    if entry.is_symlink():
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        if entry.name not in _REPOSITORY_SCAN_EXCLUDES:
                            directories.append(Path(entry.path))
                    elif entry.is_file(follow_symlinks=False) and entry.name in matches:
                        matches[entry.name].append(Path(entry.path))
        except OSError:
            # An incomplete walk cannot prove basename uniqueness.
            return [], []

    inputs: list[str] = []
    outputs: list[str] = []
    for value in sorted(input_literals):
        candidates = matches.get(Path(value).name, [])
        if len(candidates) == 1:
            inputs.append(str(candidates[0]))
    for value in sorted(output_literals):
        candidates = matches.get(Path(value).name, [])
        if len(candidates) == 1:
            outputs.append(str(candidates[0]))
    return _dedupe(inputs), _dedupe(outputs)


def _merge_recovered_paths(
    static_paths: list[str], recovered_paths: list[str], cwd: Path
) -> tuple[list[str], list[str]]:
    """Merge repository recovery without duplicating equivalent static paths."""

    def identity(value: str) -> str:
        path = Path(value)
        if not path.is_absolute():
            path = cwd / path
        return os.path.normpath(os.path.abspath(path))

    merged = list(static_paths)
    seen = {identity(value) for value in static_paths}
    added: list[str] = []
    for value in recovered_paths:
        canonical = identity(value)
        if canonical in seen:
            continue
        seen.add(canonical)
        merged.append(value)
        added.append(value)
    return merged, added


# A URL scheme (`https://`, `s3://`, `gs://`, `file://`). Two or more
# characters before the colon, so a Windows drive (`C:/`) is not one; the
# single-slash form is what `Path` leaves of `scheme://` once normalized.
_URL_RX = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]+:/")


def _is_url(value: object) -> bool:
    """Whether a literal names a URL rather than a filesystem path. A URL is
    never resolved against a working directory, hashed, or recorded as a
    local path."""
    return isinstance(value, str) and bool(_URL_RX.match(value.strip()))


def _split_urls(paths: list[str]) -> tuple[list[str], list[str]]:
    """(local paths, URLs) from scanned literals. A URL reaches the
    transient queue only; the committed warning keeps none of it."""
    local: list[str] = []
    remote: list[str] = []
    for value in paths:
        if _is_url(value):
            if value.strip() not in remote:
                remote.append(value.strip())
        else:
            local.append(value)
    return local, remote


def file_record(path_str: str, cwd: Path) -> dict:
    path = Path(path_str)
    if not path.is_absolute():
        path = cwd / path
    rec: dict = {"path": str(path)}
    try:
        exists = path.exists()
    except (OSError, ValueError):
        # A name the OS cannot stat (ENAMETOOLONG before Python 3.12) is
        # unhashable, not fatal: the event's other records still stand.
        exists = False
    if not exists:
        rec["_missing"] = True
        return rec
    try:
        rec["size_bytes"] = path.stat().st_size
    except OSError:
        pass
    rec["sha256"] = sha256_file(path)
    return rec


def get_git_sha(cwd: Path) -> str | None:
    try:
        out = subprocess.run(
            ["git", "-C", str(cwd), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        return out.stdout.strip() or None
    except Exception:
        return None


# --- Data commands: a minimal record for every other Bash call on data ---
#
# The analysis detector above records only interpreter runs it can prove.
# `head data/x.csv`, `cp a.tsv outputs/`, and inline reads it rejects (a
# heredoc it cannot model, a compound `cd ...; Rscript x.R`) used to leave
# nothing. Each such call now leaves one `"kind": "data_command"` record.
# The record is a different kind from an analysis event on purpose: it never
# claims that an analysis ran. It keeps the literal data-like words the
# command text names (`named_paths`, no direction, nothing read or hashed
# because a word in text is not evidence of access), and lists `inputs` or
# `outputs` only where shell syntax alone makes the direction certain: a
# redirection or a `cp`/`mv` operand in a command that exited 0.

# Extensions a shell command on data commonly names, beyond the repository
# scan's own list (which stays unchanged: it decides hashing, pattern 26).
_DATA_COMMAND_SUFFIXES = _DATA_FILE_SUFFIXES | {
    ".tab",
    ".dat",
    ".arrow",
    ".rda",
    ".mtx",
    ".fa",
    ".fasta",
    ".fna",
    ".fq",
    ".fastq",
    ".bam",
    ".sam",
    ".cram",
    ".bai",
    ".vcf",
    ".bcf",
    ".bed",
    ".bedgraph",
    ".bw",
    ".bigwig",
    ".gtf",
    ".gff",
    ".gff3",
    ".nwk",
    ".newick",
    ".tre",
    ".tree",
    ".phy",
    ".aln",
    ".maf",
    ".tif",
    ".tiff",
    ".fcs",
    ".zarr",
    ".mat",
    ".sqlite",
    ".db",
}
_DATA_COMMAND_COMPRESSION_SUFFIXES = {".gz", ".bgz", ".bz2", ".xz", ".zst", ".zip"}
# Path segments that hold tooling or Mycelium's own state, never project data.
_DATA_COMMAND_EXCLUDED_SEGMENTS = {
    ".git",
    ".living",
    ".mycelium",
    ".claude",
    ".codex",
    ".venv",
    "venv",
    "node_modules",
    "site-packages",
    "__pycache__",
}
# Configuration files that carry a data-like extension.
_DATA_COMMAND_TOOLING_BASENAMES = {
    "package.json",
    "package-lock.json",
    "tsconfig.json",
    "jsconfig.json",
    "composer.json",
    "plugin.json",
    "marketplace.json",
    "hooks.json",
    "settings.json",
    "settings.local.json",
    "launch.json",
    "pyrightconfig.json",
    "requirements.txt",
    "constraints.txt",
    "cmakelists.txt",
    "license.txt",
}
# A candidate word: a maximal run of characters that cannot delimit a path
# in shell or in the code a command embeds. One negated character class, so
# `finditer` is linear in the command (pattern 42).
_DATA_COMMAND_WORD_RX = re.compile(r"[^\s`;|&<>(){}\[\],=:]+")
DATA_COMMAND_NAMED_PATH_LIMIT = 64
UNPROVEN_DETECTION_LIMIT_CHARS = 64 * 1024


@functools.lru_cache(maxsize=8)
def _project_root(cwd: str) -> str | None:
    """The nearest ancestor of ``cwd`` holding `.git` (a checkout or a
    worktree), found without starting a process."""
    path = Path(cwd)
    for candidate in (path, *path.parents):
        if (candidate / ".git").exists():
            return str(candidate)
    return None


# An analysis's output directory: Mycelium's `outputs`, and `output`, which
# older projects use (SNP-tree has 78 `analysis/<name>/output/` directories).
_ANALYSIS_OUTPUT_SEGMENTS = frozenset({"outputs", "output"})
# 0.9.7's rule, kept exactly for a command over the size cap below.
_LEGACY_OUTPUT_SEGMENTS = frozenset({"outputs"})
# A command longer than this gets 0.9.7's data-command reading exactly:
# none of the added rules (`output/`, relative words, brace words) run, so
# their cost and their claims stay off the hook path for huge commands.
DATA_RULES_SIZE_CAP = 16 * 1024


def _output_segments(command: str) -> frozenset[str]:
    return (_LEGACY_OUTPUT_SEGMENTS if len(command) > DATA_RULES_SIZE_CAP
            else _ANALYSIS_OUTPUT_SEGMENTS)


def _is_data_like_path(word: str, root: str | None = None,
                       output_segments: frozenset[str] = _ANALYSIS_OUTPUT_SEGMENTS) -> bool:
    """Whether a literal word names data: a data file extension, or a path
    under `data/` or `analysis/**/outputs/`. Tooling and Mycelium state are
    not data. Under the project root, only the part inside it is judged, so
    a project that itself lives in `.claude/worktrees/<name>` still has
    data."""
    if not word or "://" in word or word.startswith("//"):
        # A URL; the word scan splits `https:` from `//host/...`.
        return False
    if root and word.startswith(root + "/"):
        word = word[len(root) + 1 :]
    segments = [segment for segment in word.split("/") if segment not in ("", ".")]
    if not segments:
        return False
    if any(segment in _DATA_COMMAND_EXCLUDED_SEGMENTS for segment in segments):
        return False
    name = segments[-1].lower()
    if name in _DATA_COMMAND_TOOLING_BASENAMES:
        return False
    stem, suffix = os.path.splitext(name)
    if suffix in _DATA_COMMAND_COMPRESSION_SUFFIXES and stem:
        return True
    if suffix in _DATA_COMMAND_SUFFIXES and stem:
        return True
    # A data directory itself (`ls data/`, `find analysis/x/outputs`) or
    # anything beneath one. A bare `data` with no slash is too common a word
    # (a variable, a column) to count.
    analysis_seen = False
    for index, segment in enumerate(segments):
        if segment == "data" and (index < len(segments) - 1 or "/" in word):
            return True
        if segment in output_segments and analysis_seen:
            return True
        analysis_seen = analysis_seen or segment == "analysis"
    return False


# How many relative words one call may resolve against the filesystem: a
# mention is a hint, and the hook must stay cheap on long commands.
_MENTION_STAT_BUDGET = 256


class _MentionBase:
    """Where a relative word is read from, with a bounded stat budget."""

    __slots__ = ("root", "stats")

    def __init__(self, root: str | None) -> None:
        self.root = root
        self.stats = _MENTION_STAT_BUDGET

    def names_data(self, word: str, base: str | None) -> bool:
        """Whether a relative word names data once read from ``base``, a
        directory inside the project (`ls outputs/` run in `analysis/x`).

        Only a word written as a path counts (in `data/`, `ls` is a
        command, not `data/ls`), and only when the resolved path exists:
        from inside an output directory, a `perl -pe 's/a/b/g'` program or a
        `git log -- src/main.py` pathspec is text, not a file there."""
        root = self.root
        if (not base or not root or "/" not in word
                or word.startswith(("/", "~", "$", "-"))):
            return False
        joined = os.path.normpath(os.path.join(base, word))
        if not joined.startswith(root + "/") or not _is_data_like_path(joined, root):
            return False
        if self.stats <= 0:
            return False
        self.stats -= 1
        # A glob (`outputs/run*`) exists as the directory it expands in:
        # the longest prefix without a pattern character.
        if any(ch in word for ch in "*?["):
            literal = re.split(r"[*?\[]", joined, maxsplit=1)[0]
            joined = literal.rsplit("/", 1)[0] if not literal.endswith("/") else literal
        return os.path.lexists(joined)


# Text between two words that puts the second in command position.
_COMMAND_BREAK = frozenset(";|&\n(`{")
_COMMAND_KEYWORDS = frozenset({"then", "do", "else", "!", "time"})
# A tracked directory longer than this stops relative resolution, so a
# chain of `cd x` cannot grow the work per word.
_TRACKED_DIR_LIMIT = 1024
# Brace words: distinct alternatives per group, and the characters all
# alternatives of a call may build together.
_BRACE_ALTERNATIVE_LIMIT = 64
_BRACE_WORK_BUDGET = 64 * 1024


def _cd_target_base(target: str | None, base: str | None) -> str | None:
    """The directory a literal `cd TARGET` moves to, or None when unknown
    (no operand: home; an option, `-`, `~`, or an expansion)."""
    if target is None or target.startswith(("~", "$", "-", "`")):
        return None
    if target.startswith("/"):
        moved = os.path.normpath(target)
    elif base:
        moved = os.path.normpath(os.path.join(base, target))
    else:
        return None
    return moved if len(moved) <= _TRACKED_DIR_LIMIT else None


def _data_path_mentions(
    command: str, root: str | None = None, cwd: str | None = None
) -> tuple[list[str], bool]:
    """Literal data-like words the command text names, in first-seen order.

    This is a mention list, not an access list: the word may sit in a
    comment, an `echo`, or an unexecuted branch. Returns (words, truncated).

    The literal scan comes first and is never narrowed. For a command up
    to `DATA_RULES_SIZE_CAP`, two readings may then add mentions:
    a relative word judged from where it was likely read (the call's
    directory, moved by each `cd` in command position whose operand is a
    literal path, when the resolved path exists), and a brace word inside
    one unquoted shell word (`tables/{a,b}.tsv`) judged by its
    alternatives. That is a lexical reading, not a model of the shell (a
    `cd` may fail or sit in a subshell), which is enough for a mention.
    """
    seen: dict[str, None] = {}
    segments = _output_segments(command)
    for match in _DATA_COMMAND_WORD_RX.finditer(command):
        # Quote removal joins a partly quoted word (`"data"/x.csv`). A
        # quoted name holding a space is read in pieces (`data/my`), which
        # still marks the call as touching data.
        word = match.group(0).replace("'", "").replace('"', "")
        if word in seen or not _is_data_like_path(word, root, segments):
            continue
        if len(seen) >= DATA_COMMAND_NAMED_PATH_LIMIT:
            return list(seen), True
        seen[word] = None
    if len(command) > DATA_RULES_SIZE_CAP:
        return list(seen), False

    def add(word: str) -> bool:
        """Add a mention; True once the cap is reached."""
        if word in seen:
            return False
        if len(seen) >= DATA_COMMAND_NAMED_PATH_LIMIT:
            return True
        seen[word] = None
        return False

    resolver = _MentionBase(root)
    base = cwd if cwd and len(cwd) <= _TRACKED_DIR_LIMIT else None
    # (offset, directory) at each change, so a brace word is read from
    # where it sits.
    bases: list[tuple[int, str | None]] = [(0, base)]
    previous: str | None = None
    previous_end = 0
    pending_cd = False
    for match in _DATA_COMMAND_WORD_RX.finditer(command):
        word = match.group(0).replace("'", "").replace('"', "")
        gap = command[previous_end:match.start()]
        command_position = (previous is None or previous in _COMMAND_KEYWORDS
                            or any(ch in _COMMAND_BREAK for ch in gap))
        if pending_cd:
            pending_cd = False
            # `cd && x`: no operand before the operator, so home.
            base = _cd_target_base(None if command_position else word, base)
            bases.append((match.start(), base))
        elif word == "cd" and command_position:
            pending_cd = True
        previous, previous_end = word, match.end()
        if word not in seen and resolver.names_data(word, base):
            if add(word):
                return list(seen), True
    if pending_cd:
        bases.append((len(command), None))
    # Heredoc bodies are blanked first (same length): an apostrophe in a
    # body is not an unterminated shell quote.
    masked = _unquoted_shell_text(_blank_heredoc_bodies(command))
    if masked is None:
        return list(seen), False
    offsets = [offset for offset, _ in bases]
    budget = _BRACE_WORK_BUDGET
    for start, word, alternatives in _brace_words(command, masked):
        work = len(word) * len(alternatives)
        if work > budget:
            break
        budget -= work
        word_base = bases[bisect.bisect_right(offsets, start) - 1][1]
        if word not in seen and any(
            _is_data_like_path(alternative, root)
            or resolver.names_data(alternative, word_base)
            for alternative in alternatives
        ):
            if add(word):
                return list(seen), True
    return list(seen), False


# A comma brace group inside one unquoted shell word: matched on the
# quote-masked text, so it never spans quotes, pipes, or redirections. The
# first run excludes the comma, so a `{` before a long comma run with no
# closing brace fails in one pass (pattern 42).
_BRACE_GROUP_RX = re.compile(r"\{[^\s{},;|&<>()`]*,[^\s{};|&<>()`]*\}")
# Characters that end the word around a brace group in the masked text.
_BRACE_WORD_STOP = frozenset(" \t\r\n`;|&<>(){}[]=:")
_BRACE_WORD_LIMIT = 1024


def _brace_words(command: str, masked: str) -> Iterator[tuple[int, str, list[str]]]:
    """(start, word, distinct alternatives) for each unquoted word holding a
    comma brace group. Each word extends at most a bounded distance to
    either side of its group, so the scan stays linear (pattern 42)."""
    for match in _BRACE_GROUP_RX.finditer(masked):
        left = match.start()
        floor = max(0, left - _BRACE_WORD_LIMIT)
        while left > floor and masked[left - 1] not in _BRACE_WORD_STOP:
            left -= 1
        right = match.end()
        ceiling = min(len(masked), right + _BRACE_WORD_LIMIT)
        while right < ceiling and masked[right] not in _BRACE_WORD_STOP:
            right += 1
        head = command[left:match.start()]
        tail = command[match.end():right]
        parts = list(dict.fromkeys(command[match.start() + 1:match.end() - 1].split(",")))
        parts = parts[:_BRACE_ALTERNATIVE_LIMIT]
        yield left, command[left:right], [head + part + tail for part in parts]


# Flags that leave `cp SRC... DST` / `mv SRC... DST` operand roles unchanged
# and always perform the copy or move when the command exits 0. Anything else
# makes the argv unmodelled, and no direction is claimed (pattern 13):
# `-t DIR`, `-T`, `-s`, `-S SUFFIX`, any long option, and `-n`/`-i`/`-u`,
# which can skip an existing destination and still exit 0.
_CP_FLAGS = frozenset("fpRrvaLHP")
_MV_FLAGS = frozenset("fv")
_INPUT_REDIRECTIONS = {"<"}
# Command words after which a zero exit no longer proves that this or a later
# command in the `&&` list ran, or that its redirections opened.
_STATUS_UNPROVEN_WORDS = frozenset(
    {"!", "exit", "return", "logout", "exec", "set", "shopt", "trap", "kill",
     "eval", "source", ".", "builtin", "command", "enable", "alias",
     "break", "continue",
     # A wrapper or reserved word runs something this parser does not read
     # (`time exit 0`, `coproc cmd` whose status is the shell's, `env -S`).
     "time", "coproc", "nohup", "env", "nice", "timeout", "stdbuf", "taskset",
     "xargs", "sudo", "doas", "function", "select", "wait", "disown",
     # These change which program a later name runs (`hash -p /bin/true cp`,
     # `unset -f`, `export PATH=...`), so a later `cp` may not be cp.
     "hash", "unset", "export", "declare", "typeset", "readonly", "local",
     "unalias"}
)
# Builtins that set a shell variable named by an operand (besides those in
# _STATUS_UNPROVEN_WORDS); `printf -v NAME` is checked where it is used.
_VARIABLE_SETTING_WORDS = frozenset({"read", "readarray", "mapfile", "getopts", "let"})
# Commands that cannot move or remove a directory, so the remembered working
# directory still names the shell's own after they run.
_CWD_STABLE_COMMANDS = frozenset(
    {"head", "tail", "cat", "wc", "ls", "echo", "printf", "true", "stat", "file",
     "md5", "md5sum", "shasum", "sha256sum", "sha1sum", "du", "diff", "cmp",
     "pwd", "cut", "uniq", "grep", "rg", "column", "zcat", "gzcat", "mkdir",
     "touch", "sort", "tr", "paste", "join", "tee", "jq", "test", "["}
)  # not cp: `cp -P` can replace a symlink the working directory went through
# Commands that, later in the same `&&` list, cannot change which file a
# `cp`/`mv` wrote or whether it is still a directory; anything else after a
# copy makes its destination, read from the final filesystem, uncertain.
_INERT_AFTER_COPY = frozenset(
    {"head", "tail", "cat", "wc", "ls", "echo", "printf", "true", "stat", "file",
     "md5", "md5sum", "shasum", "sha256sum", "sha1sum", "du", "diff", "cmp", "cd",
     "pwd", "cut", "uniq", "grep", "rg", "column", "zcat", "gzcat"}
)
_OUTPUT_REDIRECTIONS = {">", ">>", ">|", "&>", "&>>"}
# Unquoted characters that make a word's value depend on the shell (globs,
# braces, tilde) rather than on its literal text.
_EXPANDING_UNQUOTED = frozenset("*?[]{}~")


class _ShellIO(NamedTuple):
    inputs: list[tuple[str, str]]
    outputs: list[tuple[str, str]]


def _literal_and_list(command: str) -> list[str] | None:
    """Split a command that is only simple commands joined by `&&`.

    Any other control operator, subshell, substitution, expansion, heredoc,
    or unquoted glob returns None: the shell decides what those run or
    name, so no direction is certain.
    """
    if "$" in command or "`" in command:
        return None
    masked = _unquoted_shell_text(command)
    if masked is None:
        return None
    parts: list[str] = []
    start = 0
    index = 0
    length = len(masked)
    while index < length:
        char = masked[index]
        if char == "&" and masked[index + 1 : index + 2] == "&":
            parts.append(command[start:index])
            index += 2
            start = index
            continue
        previous = masked[index - 1] if index else ""
        if char == "&":
            # `&>`, `&>>`, and descriptor duplication (`2>&1`, `<&3`) are
            # redirections; a lone `&` backgrounds a command.
            if masked[index + 1 : index + 2] != ">" and previous not in ("<", ">"):
                return None
        elif char == "|" and previous == ">":
            pass  # `>|` is a redirection, not a pipe.
        elif char in ";|()\n\r":
            return None
        elif char in _EXPANDING_UNQUOTED:
            return None
        elif char == "<" and masked[index + 1 : index + 2] == "<":
            return None
        elif char == "#":
            # `_unquoted_shell_text` already blanked comments, so this `#`
            # sits inside a word; harmless.
            pass
        index += 1
    parts.append(command[start:])
    return [part for part in parts]


_LITERAL_OPERATORS = ("&>>", ">>", ">|", "&>", "<&", ">&", "<>", "<<", "<", ">")


def _simple_command_words(fragment: str) -> tuple[list[str], list[tuple[str, str]]] | None:
    """Return (argv, [(redirection operator, target)]) for one simple command
    of literal words (the caller already refused `$`, backticks, globs, and
    control operators). A single linear pass: `shlex` rebuilds each token one
    character at a time, which is quadratic on a long literal argument."""
    fragment = _strip_unquoted_shell_comments(_blank_io_numbers(fragment))
    if fragment is None:
        return None
    tokens: list[tuple[str, bool]] = []  # (text, is_operator)
    word: list[str] = []
    in_word = False
    index = 0
    length = len(fragment)
    while index < length:
        char = fragment[index]
        if char in " \t\r":
            if in_word:
                tokens.append(("".join(word), False))
                word, in_word = [], False
            index += 1
        elif char == "\\":
            if index + 1 >= length:
                return None
            word.append(fragment[index + 1])
            in_word = True
            index += 2
        elif char == "'":
            close = fragment.find("'", index + 1)
            if close < 0:
                return None
            word.append(fragment[index + 1 : close])
            in_word = True
            index = close + 1
        elif char == '"':
            index += 1
            while index < length and fragment[index] != '"':
                if fragment[index] == "\\" and fragment[index + 1 : index + 2] in ('"', "\\"):
                    index += 1
                word.append(fragment[index])
                index += 1
            if index >= length:
                return None
            in_word = True
            index += 1
        elif char in "<>&|":
            if in_word:
                tokens.append(("".join(word), False))
                word, in_word = [], False
            operator = next(
                (op for op in _LITERAL_OPERATORS if fragment.startswith(op, index)),
                None,
            )
            if operator is None:
                return None
            tokens.append((operator, True))
            index += len(operator)
        else:
            word.append(char)
            in_word = True
            index += 1
    if in_word:
        tokens.append(("".join(word), False))
    argv: list[str] = []
    redirections: list[tuple[str, str]] = []
    pending: str | None = None
    for text, is_operator in tokens:
        if pending is not None:
            if is_operator:
                return None
            redirections.append((pending, text))
            pending = None
        elif is_operator:
            pending = text
        else:
            argv.append(text)
    if pending is not None:
        return None
    return argv, redirections


def _resolve_shell_path(word: str, cwd: Path | None) -> Path | None:
    path = Path(word)
    if path.is_absolute():
        return path
    if cwd is None:
        return None
    return cwd / path


def _copy_move_pairs(argv: list[str], cwd: Path | None) -> list[tuple[Path, Path]] | None:
    """(source, destination file) pairs for a modelled `cp`/`mv` argv, after
    the command ran. None when the argv or a destination is not certain."""
    flags = _CP_FLAGS if argv[0] == "cp" else _MV_FLAGS
    operands: list[str] = []
    options_done = False
    for word in argv[1:]:
        if not options_done and word == "--":
            options_done = True
        elif not options_done and word.startswith("-") and word != "-":
            if word.startswith("--") or not set(word[1:]) <= flags:
                return None
        else:
            operands.append(word)
    if len(operands) < 2:
        return None
    resolved = [_resolve_shell_path(word, cwd) for word in operands]
    if any(path is None for path in resolved):
        return None
    *sources, destination = resolved
    assert destination is not None
    if len(sources) > 1 and not destination.is_dir():
        return None
    pairs: list[tuple[Path, Path]] = []
    for source in sources:
        assert source is not None
        if source.is_symlink():
            # `cp -a`/`-P` copies the link itself; plain `cp` reads its
            # target. Which one happened depends on flags and platform.
            return None
        into = destination / source.name
        if argv[0] == "cp":
            # A copied directory's destination name depends on whether the
            # destination existed beforehand, which is no longer knowable.
            if not source.is_file():
                return None
            target = into if destination.is_dir() else destination
            if target.is_symlink() or (
                target.exists() and os.path.samefile(source, target)
            ):
                return None
        else:
            # The source is gone after a real move; if it is still there
            # (`mv x ./x` is a no-op that exits 0) nothing moved.
            if source.exists() or source.is_symlink():
                return None
            # Only a plain rename onto a regular file is certain. After the
            # move, a file inside a destination directory could equally be a
            # child of a renamed directory, and a moved symlink would hash
            # its referent, so both claim nothing.
            if (
                len(sources) == 1
                and destination.is_file()
                and not destination.is_symlink()
            ):
                target = destination
            else:
                return None
        pairs.append((source, target))
    return pairs


def _certain_shell_io(command: str, cwd: Path, bash_exit: int | None) -> _ShellIO:
    """Paths whose direction shell syntax alone proves.

    Only for a command that exited 0 and is a plain `&&` list of literal
    simple commands: then every command ran and succeeded, so its
    redirections were opened and a modelled `cp`/`mv` read its sources and
    wrote its destinations. `cd DIR` with a literal existing directory moves
    the cwd; any other cwd-changing builtin makes later relative paths
    unknown. Everything else claims nothing.
    """
    io = _ShellIO([], [])
    if bash_exit != 0:
        return io
    root = _project_root(str(cwd))
    segments = _output_segments(command)
    parts = _literal_and_list(command)
    if parts is None:
        return io
    parsed = []
    for part in parts:
        words = _simple_command_words(_join_line_continuations(part))
        if words is None:
            return io
        parsed.append(words)
    # inert_after[i]: every command after the i-th leaves files alone.
    inert_after = [True] * len(parsed)
    for position in range(len(parsed) - 2, -1, -1):
        argv_next, redirections_next = parsed[position + 1]
        words_next = [w for w in argv_next if not _ASSIGNMENT_RX.match(w)][:1]
        inert_after[position] = inert_after[position + 1] and bool(words_next) and (
            words_next[0] in _INERT_AFTER_COPY
            and not any(op in _OUTPUT_REDIRECTIONS or op == "<>" for op, _ in redirections_next)
        )
    cdpath_possible = _cdpath_may_be_set(command) or _cdpath_env_set()
    current: Path | None = cwd
    for position, (argv, redirections) in enumerate(parsed):
        first = 0
        while first < len(argv) and _ASSIGNMENT_RX.match(argv[first]):
            if argv[first].startswith(("PATH=", "BASH_ENV=", "ENV=")):
                return io  # the command name may now resolve elsewhere
            first += 1
        argv = argv[first:]
        # `printf -v PATH ...`, `read PATH`: any variable, PATH included, may
        # now differ, so a later `cp` may not be cp. The setter's own
        # redirections (`read v < data/in.csv`) still opened: they are
        # claimed below, and only what comes after it is not.
        sets_variable = bool(argv) and (argv[0] in _VARIABLE_SETTING_WORDS
                                        or (argv[0] == "printf" and "-v" in argv[1:2]))
        if argv and argv[0] in _STATUS_UNPROVEN_WORDS:
            # `exit 0 && ...`, `set -n && ...`, `! cmd < missing`: the final
            # status no longer proves this or any later command ran (or
            # that its redirections opened). Earlier commands' claims stand.
            return io
        for operator, target in redirections:
            if _is_url(target):
                # A URL-shaped word (`> s3://user:pass@b/o.csv`) is never
                # recorded as a local path: it would carry its userinfo.
                continue
            if not _is_data_like_path(target, root, segments) and not _is_data_like_path(
                str(_resolve_shell_path(target, current) or ""), root, segments
            ):
                continue
            path = _resolve_shell_path(target, current)
            if path is None:
                continue
            if operator in _INPUT_REDIRECTIONS:
                io.inputs.append((str(path), "redirection"))
            elif operator in _OUTPUT_REDIRECTIONS:
                io.outputs.append((str(path), "redirection"))
        if sets_variable:
            return io
        if not argv:
            continue
        if argv[0] in ("cp", "mv"):
            # The destination's kind is read from the final filesystem, so
            # only when nothing later in the list could have changed it.
            pairs = _copy_move_pairs(argv, current) if inert_after[position] and not any(
                _is_url(word) for word in argv[1:]) else None
            for source, target in pairs or []:
                if _is_data_like_path(str(source), root, segments) or _is_data_like_path(
                    str(target), root, segments
                ):
                    io.inputs.append((str(source), argv[0]))
                    io.outputs.append((str(target), argv[0]))
        elif argv[0] == "cd":
            relative_name = not argv[1].startswith(("/", "./", "../")) and argv[1] not in (
                ".", "..") if len(argv) == 2 else False
            if len(argv) == 2 and relative_name and cdpath_possible:
                # `cd name` searches $CDPATH first, which the agent's shell
                # may set; `./name`, `../name`, and absolute paths do not.
                current = None
            elif len(argv) == 2 and not argv[1].startswith("-"):
                target_dir = _resolve_shell_path(argv[1], current)
                # Plain `cd` is logical: `..` drops the last component of
                # the path as written, not of a symlink's target.
                if target_dir is not None:
                    target_dir = Path(os.path.normpath(target_dir))
                current = target_dir if target_dir is not None and target_dir.is_dir() else None
            else:
                current = None
        elif argv[0] in _CWD_AFFECTING_BUILTINS or argv[0] in ("exec", "command", "builtin"):
            current = None
        if argv[0] != "cd" and argv[0].rsplit("/", 1)[-1] not in _CWD_STABLE_COMMANDS:
            # Anything else may have moved or removed the working directory
            # (`mv`, `/bin/mv`, `git mv`, a script): the shell stays in the
            # renamed directory while the remembered path names another, so
            # later relative paths are unresolved. Absolute paths still are.
            current = None
    return io


def _io_records(paths: list[tuple[str, str]], cwd: Path) -> list[dict]:
    records: list[dict] = []
    seen: set[str] = set()
    for path, evidence in paths:
        if path in seen or _is_url(path):
            # A URL-shaped word (`> s3://user:pass@b/o.csv`) is never
            # recorded as a local path: it would carry its userinfo along.
            continue
        seen.add(path)
        record = file_record(path, cwd)
        record["evidence"] = evidence
        records.append(record)
    return records


# Words that may precede the command word of a simple command without
# changing which program runs.
_COMMAND_POSITION_PREFIXES = frozenset(
    {"do", "then", "else", "elif", "if", "while", "until", "!", "{"}
)
_SEGMENT_WORD_LIMIT = 256
_SEGMENT_TEXT_LIMIT = 16 * 1024
# Segments the detector reads per command (distinct ones; repeats are free).
_SEGMENT_DETECTION_LIMIT = 256


def _segment_run_labels(
    run_words: list[str], cwd: Path, *, allow_helper_launcher: bool = True
) -> list[str]:
    """What the detector's own grammar says one simple command runs, without
    requiring proof that it ran. Shared grammar, not an imitation of it
    (pattern 36): terminal and non-executing modes, payload boundaries,
    tooling modules, and Mycelium's helpers are excluded exactly as there."""
    text = " ".join(shlex.quote(word) for word in run_words)
    if len(text) > _SEGMENT_TEXT_LIMIT or not is_analysis(text):
        # A simple command this long is a data payload (`printf '<800 KB>'`),
        # not a run to name; reading it would cost more than the label.
        return []
    try:
        detections = _detect_scripts_with_cwd(
            text,
            cwd,
            require_execution_evidence=False,
            allow_helper_launcher=allow_helper_launcher,
        )
    except Exception:  # noqa: BLE001 - a label only; never fail the record
        return []
    labels: list[str] = []
    for script_path, inline_source, _ in detections:
        if isinstance(script_path, UnresolvedScript):
            label = script_path.candidate
        elif script_path is not None:
            label = str(script_path)
            if _names_managed_utility(label):
                continue
        elif inline_source is not None:
            label = f"{run_words[0]} (inline)"
        else:
            continue
        labels.append(label)
    return labels


def _stdin_fed_run_label(
    run_words: list[str], via_xargs: bool, heredoc: bool
) -> list[str]:
    """An interpreter that reads its program or file names from stdin, which
    the detector cannot see: `python3 - <<'PY'`, `R --no-save <<'RS'`,
    `... | xargs python3`. Only a bare interpreter (options, or `-`, and no
    other operand) qualifies, so `python3 --version` and the like do not.
    An explicit `-` operand names stdin as the program whatever feeds it (a
    pipe, or a heredoc the segment split cut off at a `$(...)` argument)."""
    name = run_words[0].rsplit("/", 1)[-1]
    if (not (heredoc or via_xargs or "-" in run_words[1:])
            or not _STDIN_INTERPRETER_RX.fullmatch(name)):
        return []
    rest = run_words[1:]
    python = name not in ("R", "Rscript")
    position = 0
    while position < len(rest):
        word = rest[position]
        if word in ("-W", "-X", "--encoding"):
            position += 2  # an option and its separate value
            continue
        if word == "-":
            # The program comes from stdin; every later word is its own
            # argv (`python3 - "$F" <<'PY'`), never an interpreter option.
            break
        if not word.startswith("-") or word in ("-c", "-m", "-e", "-f", "--file"):
            return []  # a payload operand: the detector's case, not stdin's
        if word in _STDIN_TERMINAL_FLAGS:
            return []
        if python and not word.startswith("--"):
            cluster = word[1:]
            # A short cluster ends at a value-taking letter; `c`/`m` start a
            # payload and `V`/`h` print and exit (`-uV`).
            for letter in cluster:
                if letter in "cm" or letter in "Vh?":
                    return []
                if letter in "WX":
                    break
        position += 1
    label = " ".join(run_words[:2]) if rest else name
    return [label + (" <<heredoc" if heredoc else "")]


_STDIN_INTERPRETER_RX = re.compile(rf"(?:{_PYTHON_EXE_NAME}|R|Rscript)")
_STDIN_TERMINAL_FLAGS = frozenset({"--version", "-V", "--help", "-h", "-?"})


_LABELLED_SCRIPT_SUFFIXES = (".sh", ".bash", ".py", ".R", ".r")
# Wrappers that run the command after their own options, and the options of
# theirs that take a separate value (labels only; nothing here is proof).
_LABEL_WRAPPERS = frozenset(
    {"time", "nohup", "nice", "timeout", "env", "stdbuf", "taskset", "xargs",
     "uv", "poetry", "pipenv", "pixi", "hatch", "conda", "mamba", "micromamba",
     "srun", "sudo", "exec", "command", "builtin"}
)
_CONDA_VALUE_OPTIONS = frozenset({"-n", "--name", "-p", "--prefix"})
_LABEL_WRAPPER_VALUE_OPTIONS: dict[str, frozenset[str]] = {
    "nice": frozenset({"-n", "--adjustment"}),
    "timeout": frozenset({"-s", "--signal", "-k", "--kill-after"}),
    "env": frozenset({"-u", "--unset", "-C", "--chdir"}),
    "sudo": frozenset({"-u", "--user", "-g", "--group"}),
    "xargs": frozenset({"-n", "-P", "-L", "-I", "-s", "-d", "-a", "-E",
                        "--max-args", "--max-procs", "--delimiter", "--arg-file"}),
    "uv": frozenset({"--with", "--python", "-p", "--project", "--directory",
                     "--env-file"}),
    "poetry": frozenset({"-C", "--directory", "-P", "--project"}),
    "conda": _CONDA_VALUE_OPTIONS,
    "mamba": _CONDA_VALUE_OPTIONS,
    "micromamba": _CONDA_VALUE_OPTIONS,
    "pixi": frozenset({"-e", "--environment", "--manifest-path"}),
    "hatch": frozenset({"-e", "--env"}),
}
_DURATION_RX = re.compile(r"\d+(?:\.\d+)?[smhd]?")


def _skip_command_wrappers(words: list[str]) -> tuple[int, bool]:
    """Index of the command a segment's wrappers finally run, and whether
    `xargs` was one of them. Linear in the segment's words."""
    index = 0
    via_xargs = False
    while index < len(words):
        word = words[index]
        name = word.rsplit("/", 1)[-1]
        if word in _COMMAND_POSITION_PREFIXES or _ASSIGNMENT_RX.match(word):
            index += 1
            continue
        if name not in _LABEL_WRAPPERS:
            break
        via_xargs = via_xargs or name == "xargs"
        value_options = _LABEL_WRAPPER_VALUE_OPTIONS.get(name, frozenset())
        index += 1
        while index < len(words):
            arg = words[index]
            if arg in ("run", "exec", "--"):
                index += 1
            elif arg.startswith("-") and arg != "-":
                index += 2 if arg in value_options else 1
            elif _ASSIGNMENT_RX.match(arg) or _DURATION_RX.fullmatch(arg):
                index += 1
            else:
                break
    return index, via_xargs
_SEGMENT_SPLIT_RX = re.compile(r"[;&|()\n]")


def _names_managed_utility(text: str) -> bool:
    """Whether text names a bundled Mycelium helper by its managed suffix.

    Only gates an unproven label, never lineage: Mycelium's own tool calls
    are not data commands (pattern 18). The plugin root is not verified, so
    a same-named user script that is not proven to run also gets no label.
    """
    if _MANAGED_SCRIPTS_DIR_SUFFIX not in text:
        return False
    return any(suffix in text for suffix in IGNORED_SCRIPT_SUFFIXES)


def _blank_heredoc_bodies(command: str) -> str:
    """The command with heredoc body lines blanked, offsets preserved.

    A body is data for the program reading it (a script, a README), not
    shell text, so `cat > NOTES.md <<EOF` followed by `python fit.py` names
    no run. The reader is the observer's, so the two cannot disagree about
    where a body is.
    """
    if "<<" not in command:
        return command
    import io_observer

    return io_observer.blank_heredoc_bodies(command)[0]


def _interpreter_runs_named(command: str, cwd: Path) -> list[str]:
    """Runs named by the simple commands inside structure the detector does
    not model as a whole (`for ...; do Rscript x.R; done`, `python3 - <<'PY'`).
    Each segment, unwrapped, goes through the detector's own grammar without
    requiring execution proof; stdin-fed interpreters it cannot see get a
    label of their own. A label of what the command names, not proof that it
    ran. Heredoc bodies are not shell text and are skipped. Segment
    splitting is linear; the detector reads at most a bounded number of
    distinct segments."""
    command = _blank_heredoc_bodies(command)
    masked = _unquoted_shell_text(command)
    if masked is None:
        # An apostrophe in a heredoc body leaves an "unterminated" quote to
        # this masker. Missing a label is the unsafe direction (pattern 33),
        # so read the raw text instead and accept a spurious label.
        masked = command
    found: list[str] = []
    seen: set[str] = set()
    examined: set[str] = set()
    detector_budget = _SEGMENT_DETECTION_LIMIT

    def add(label: str) -> bool:
        """Record a label; True once the cap is reached."""
        if label not in seen:
            seen.add(label)
            found.append(label)
        return len(found) >= DATA_COMMAND_NAMED_PATH_LIMIT

    start = 0
    for boundary in _SEGMENT_SPLIT_RX.finditer(masked + "\n"):
        seg_start = start
        segment = masked[start : boundary.start()]
        raw_segment = command[start : boundary.start()]
        start = boundary.end()
        # The masked text decides where segments end (a quoted `;` is not
        # one); the raw words, quotes removed, decide what runs, so a
        # quoted command word (`"Rscript" fit.R`) is still read.
        decoded = _simple_command_words(raw_segment)
        words = (
            decoded[0]
            if decoded is not None
            else [word.replace('"', "").replace("'", "") for word in raw_segment.split()]
        )
        index, via_xargs = _skip_command_wrappers(words)
        if index >= len(words):
            continue
        run_words = words[index : index + _SEGMENT_WORD_LIMIT]
        seg_cwd = cwd
        allow_helper = True
        if (
            len(run_words) >= 2
            and any("helper.py" in w for w in run_words[1:])
            and _PATTERN_EXECUTABLES[RX_PYTHON_SCRIPT_PATH][1].fullmatch(
                os.path.basename(run_words[0])
            )
        ):
            if len(command) > UNPROVEN_DETECTION_LIMIT_CHARS or via_xargs:
                allow_helper = False
            else:
                seg_matches = list(
                    _scan_word_pattern(
                        RX_PYTHON_SCRIPT_PATH, command[seg_start : boundary.start()]
                    )
                )
                m_py = seg_matches[0] if len(seg_matches) == 1 else None
                interp_offset = seg_start + m_py.start() if m_py is not None else -1
                if m_py is None or not _match_is_proven_executed(
                    command, interp_offset, 0, cwd
                ):
                    allow_helper = False
                else:
                    wrapper_cwd = _command_effective_cwd(command, interp_offset, cwd)
                    _, prefix_modeled = _effective_cwd_state(command, interp_offset, cwd)
                    if (
                        wrapper_cwd is not None
                        and prefix_modeled
                        and not _effective_cwd_unknown(command, interp_offset, cwd)
                    ):
                        seg_cwd = wrapper_cwd
                    else:
                        allow_helper = False
            key = f"{seg_cwd}\0{int(allow_helper)}\0" + "\0".join(run_words)
        else:
            key = "\0".join(run_words)
        if key in examined:
            continue
        examined.add(key)
        if detector_budget > 0:
            detector_budget -= 1
            labels = _segment_run_labels(
                run_words, seg_cwd, allow_helper_launcher=allow_helper
            )
        else:
            labels = []
        if not labels:
            labels = _stdin_fed_run_label(run_words, via_xargs, "<<" in segment)
        prefix = "xargs " if via_xargs else ""
        if any(add(prefix + label) for label in labels):
            break
    return found


def _unproven_analysis_candidates(
    command: str, cwd: Path, analysis_named: bool | None = None
) -> list[str]:
    """Analysis runs the command names when the detector proves none: what
    the detector finds without execution proof, else interpreter commands
    in shell structure it does not model. The command may not run them."""
    # Heredoc bodies are input to a program, not shell text: a README
    # written with `cat <<EOF` that shows `python fit.py` names no run.
    shell_text = _blank_heredoc_bodies(command)
    if len(shell_text) > UNPROVEN_DETECTION_LIMIT_CHARS:
        # The detector's per-runner work is linear but heavy (about 0.2 ms a
        # match), and these are only labels: past the bound, the cheap
        # command-position scan names them instead (pattern 42).
        return _interpreter_runs_named(command, cwd)
    if shell_text != command or analysis_named is None:
        analysis_named = is_analysis(shell_text)
    try:
        detections = (
            _detect_scripts_with_cwd(shell_text, cwd, require_execution_evidence=False)
            if analysis_named
            else []
        )
    except Exception:  # noqa: BLE001 - a label only; never fail the record
        detections = []
    if not detections:
        return _interpreter_runs_named(command, cwd)
    candidates: list[str] = []
    seen: set[str] = set()
    for script_path, inline_source, _ in detections:
        if len(candidates) >= DATA_COMMAND_NAMED_PATH_LIMIT:
            break
        if isinstance(script_path, UnresolvedScript):
            label = script_path.candidate
        elif script_path is not None:
            label = str(script_path)
            if _names_managed_utility(label):
                continue
        elif inline_source is not None:
            label = "(inline)"
        else:
            continue
        if label not in seen:
            seen.add(label)
            candidates.append(label)
    if not candidates:
        # Every run the detector saw was Mycelium's own helper. A stdin-fed
        # interpreter beside it (`python3 - <<'PY'`) is invisible to the
        # detector, so the command-position scan still has to look.
        return _interpreter_runs_named(command, cwd)
    return candidates


def build_data_command_event(
    args: argparse.Namespace, cwd: Path, analysis_named: bool | None = None
) -> dict | None:
    """One minimal `data_command` record for a Bash call that touches data
    and has no analysis event, or None when the call names no data and no
    analysis run."""
    named, truncated = _data_path_mentions(args.bash_cmd, _project_root(str(cwd)), str(cwd))
    candidates = _unproven_analysis_candidates(args.bash_cmd, cwd, analysis_named)
    io = _certain_shell_io(args.bash_cmd, cwd, getattr(args, "bash_exit", None))
    observation = getattr(args, "observation", None) or {}
    observed_change = bool(observation.get("changed"))
    observation_failed = observation.get("status") == "unavailable"
    if (not named and not candidates and not io.inputs and not io.outputs
            and not observed_change and not observation_failed):
        return None
    signals = []
    if observed_change:
        # The call changed watched files. Without this record an output
        # written by a command nothing else recognises would leave no
        # lineage at all; the changes themselves are in the observation.
        signals.append("observed-change")
    if observation_failed:
        # Whether this call changed files is unknown (no Pre snapshot, a
        # walk over its bound, a lock timeout). Recorded so the gap is
        # visible in the manifest rather than reading as "nothing happened".
        signals.append("observation-unavailable")
    if named:
        signals.append("data-path")
    if io.inputs or io.outputs:
        # A redirection or copy proven to touch a data path, which may only
        # be data-like once resolved (`cd data && wc -l < counts`).
        signals.append("shell-io")
    if candidates:
        signals.append("analysis-unproven")
    return {
        "ts": args.ts,
        "kind": "data_command",
        "event_id": uuid.uuid4().hex,
        "agent_id": args.agent_id or None,
        "agent_type": args.agent_type or None,
        "bash_cmd": getattr(args, "recorded_bash_cmd", args.bash_cmd),
        "bash_exit": getattr(args, "bash_exit", None),
        "cwd": str(cwd),
        "signals": signals,
        "named_paths": named,
        "named_paths_truncated": truncated,
        "analysis_candidates": candidates,
        "inputs": _label_sources(_io_records(io.inputs, cwd), "inferred-shell"),
        "outputs": _label_sources(_io_records(io.outputs, cwd), "inferred-shell"),
        "io_detection": "unresolved",
        **_observation_fields(args),
    }


def build_event_for_detection(
    detection: tuple[Path | UnresolvedScript | None, str | None],
    args: argparse.Namespace,
    cwd: Path | None,
    git_sha: str | None,
    *,
    script_args: list[str] | None = None,
    hash_budget: "_HashBudget | None" = None,
    script_word: str | None = None,
) -> dict | None:
    """Build one NDJSON event dict for a single (script_path, inline) detection.

    ``script_args`` are the script's own arguments when every word is
    literal, so argparse options can be resolved; None when unknown.
    ``script_word`` is the word that named a script Python ran directly
    (`python word`), which binds `__file__` when it is certain. The
    standard-library scan only ever adds records to what the reader/writer
    scan and repository recovery found (see `_stdlib_additions`).

    ``cwd`` is the directory the run's relative I/O resolves against, or
    ``None`` when a runner moved the run somewhere unknowable; its literal
    paths are then left unresolved rather than recorded under a wrong root.
    Returns None if the script is missing or unreadable (main() reports it so
    the tracker records a skip) or the detection is empty.
    """
    script_path, inline_source = detection
    if isinstance(script_path, UnresolvedScript):
        # The run happened, but the interpreter may have read a file other
        # than the one named, so nothing is read, hashed, or scanned.
        if script_path.cwd_unknown:
            warning = (
                "A script ran, but an earlier directory change (pushd, cd -, "
                "a CDPATH search, ...) left the working directory unknown, so "
                f"which file {script_path.candidate} names is unknown."
            )
        else:
            warning = (
                "R ran a script, but shell syntax"
                + (" or R_BATCH_OPTIONS" if script_path.batch else "")
                + " may have changed which one; the command names "
                + f"{script_path.candidate}."
            )
        return _event_dict(
            args,
            None,
            None,
            None,
            git_sha,
            inputs=[],
            outputs=[],
            io_detection="unresolved",
            lineage_warnings=[warning],
            filters=[],
            seeds=[],
            script_candidate=script_path.candidate,
        )
    source = ""
    script_sha: str | None = None
    script_source_embed: str | None = None

    if script_path:
        # A script that does not exist (or is not a regular file, e.g. a
        # directory or FIFO) is no evidence of an execution: the existence
        # check is part of the trust gate (`python #a.py` names a comment, not
        # a script, and opening a FIFO would block the hook). main() reports
        # such a path to the tracker, which records a skip with a bounded
        # reason code, not an event.
        try:
            st = script_path.stat()
        except (OSError, ValueError):
            return None
        if not stat.S_ISREG(st.st_mode):
            return None
        try:
            source = script_path.read_text(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            return None
        script_sha = sha256_file(script_path)
        if len(source.encode("utf-8")) < EMBED_LIMIT_BYTES:
            # In the transient queue only: a manifest keeps its digest.
            script_source_embed = source
    elif inline_source:
        source = inline_source
        script_sha = hashlib.sha256(source.encode("utf-8")).hexdigest()
        script_source_embed = source
    else:
        return None

    inputs, outputs, filters, seeds = scan_source(
        source,
        source_language(script_path if isinstance(script_path, Path) else None)
        or getattr(inline_source, "language", None),
    )
    # A URL literal (`pd.read_csv("https://...")`) is remote I/O, not a
    # file under the cwd: it is never resolved, hashed, or recorded as a
    # path, and is named only in a warning.
    inputs, remote_inputs = _split_urls(inputs)
    outputs, remote_outputs = _split_urls(outputs)
    remote_warnings = []
    if remote_inputs or remote_outputs:
        remote_warnings.append(
            "Remote URLs were not recorded as local files: "
            + ", ".join(remote_inputs + [u for u in remote_outputs if u not in remote_inputs])
            + "."
        )
    if cwd is None:
        return _event_dict(
            args,
            script_path,
            script_sha,
            script_source_embed,
            git_sha,
            inputs=[],
            outputs=[],
            io_detection="unresolved",
            lineage_warnings=[
                "The runner's working directory could not be resolved "
                "statically, so the script's literal I/O paths were not "
                "recorded."
            ] + remote_warnings,
            filters=filters,
            seeds=seeds,
        )
    recovered_inputs, recovered_outputs = _repository_literal_io(
        source, cwd, inputs, outputs
    )
    inputs, added_inputs = _merge_recovered_paths(inputs, recovered_inputs, cwd)
    outputs, added_outputs = _merge_recovered_paths(outputs, recovered_outputs, cwd)
    if added_inputs or added_outputs:
        io_detection = "static+repository"
    else:
        io_detection = "static" if inputs or outputs else "unresolved"
    lineage_warnings = []
    if io_detection == "unresolved":
        lineage_warnings.append(
            "No literal input/output paths were detected; the script may "
            "resolve paths dynamically or delegate I/O through imports."
        )
    lineage_warnings.extend(remote_warnings)

    recovered = set(added_inputs) | set(added_outputs)

    language = (
        source_language(script_path if isinstance(script_path, Path) else None)
        or getattr(inline_source, "language", None)
    )
    script_file = _certain_script_file(
        script_path if isinstance(script_path, Path) else None, script_word, cwd)
    extra_inputs, extra_outputs = _stdlib_additions(
        source, language, script_args, cwd, args, inputs, outputs, hash_budget,
        script_file)
    if (extra_inputs or extra_outputs) and io_detection == "unresolved":
        io_detection = "static"
        lineage_warnings = [w for w in lineage_warnings
                            if not w.startswith("No literal input/output paths")]

    def labelled(path: str) -> dict:
        # Which inference produced the path: the reader/writer call scan,
        # or the repository recovery of a dynamic path. Never "observed":
        # observations live in the call's observation record.
        record = file_record(path, cwd)
        record["source"] = "inferred-repository" if path in recovered else "inferred-static"
        return record

    return _event_dict(
        args,
        script_path,
        script_sha,
        script_source_embed,
        git_sha,
        inputs=[labelled(p) for p in inputs] + extra_inputs,
        outputs=[labelled(p) for p in outputs] + extra_outputs,
        io_detection=io_detection,
        lineage_warnings=lineage_warnings,
        filters=filters,
        seeds=seeds,
    )


# --- Step settings (v2): what the matched stage actually ran with ---
#
# Read from the detected stage's own text: its argv, the assignments and
# wrappers before the interpreter, config files it names, and literal seeds.
# Nothing is expanded or guessed; what the parser cannot model is marked
# `partial`. The text is raw (the queue is transient); a committed manifest
# keeps only what the commit allowlist allows.

_CONFIG_SUFFIXES = frozenset({".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf"})
_SCRIPT_CONFIG_FLAGS = frozenset({
    "--config", "--config-file", "--configfile", "--params", "--params-file", "--settings",
})
_SNAKEMAKE_CONFIG_FLAGS = frozenset({"--configfile", "--configfiles"})
# Operands Snakemake opens before it changes into `--directory`: profiles
# are resolved while parsing arguments, and `--configfile`s are loaded when
# its ConfigSettings are built (snakemake.settings.types), both relative to
# the invocation directory. Positional targets and the workflow's own
# I/O stay relative to `--directory`.
_SNAKEMAKE_LAUNCH_RELATIVE = frozenset({"--profile", "--configfile", "--configfiles"})
_NEXTFLOW_CONFIG_FLAGS = frozenset({"-params-file", "-c", "-config", "-C"})
_SEED_FLAGS = frozenset({"--seed", "--random-state", "--random_state", "--random-seed"})
CONFIG_MAX_FILES = 8
MAX_EVENTS_PER_CALL = 64
CONFIG_MAX_BYTES = 5 * 1024 * 1024
CONFIG_BUDGET_SECONDS = 0.25
STEP_TOKEN_MAX = 4096
_TRUNCATED_MARK = "…[truncated]"


def _clip(token: Any) -> Any:
    """One token clipped to STEP_TOKEN_MAX (a clipped word is never kept
    in a committed record: the allowlist makes it `<v>`)."""
    if isinstance(token, str) and len(token) > STEP_TOKEN_MAX:
        return token[:STEP_TOKEN_MAX] + _TRUNCATED_MARK
    return token


def _clipped_argv(argv: list[Any]) -> tuple[list[Any], bool]:
    """(argv with each long token clipped, whether any was)."""
    out = [_clip(token) for token in argv]
    return out, out != list(argv)


def _secret_values_masked(argv: list[Any]) -> list[Any]:
    """The argv with each value a secret-named option or assignment takes
    (`--token X`, `--token=X`, `API_KEY=X`) replaced by None, in place, so
    it is never read as a config path or a seed."""
    import lineage_redact

    out: list[Any] = []
    masked = False
    for token in argv:
        if masked or not isinstance(token, str):
            out.append(None)
            masked = False
            continue
        name, eq, _ = token.partition("=")
        out.append(None if eq and lineage_redact.is_secret_name(name) else token)
        masked = lineage_redact.takes_secret_value(token)
    return out


_NAME_RX = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_NON_RUN_WORDS = frozenset({"cd", "pushd", "popd", "export", "set", "source", ".", "unset"})


_RUNNER_WORD_RX = re.compile(
    r"(?:^|[\s;&|(])((?:[\w./-]*/)?(?:snakemake|nextflow|sbatch|dvc))(?=\s|$)")


def _interpreter_name(token: str) -> str:
    name = os.path.basename(token)
    for prefix in ("python", "Rscript", "R", "jupyter", "snakemake", "nextflow", "sbatch",
                   "dvc"):
        if name == prefix or (
            prefix == "python"
            and re.fullmatch(r"(?:python|pypy)(?:\d+(?:\.\d+)*(?:[td]{1,2})?)?(?:\.exe)?", name)
        ):
            return "python" if prefix == "python" else prefix
    return name


def _prefix_settings(prefix: str) -> tuple[dict[str, Any], list[str], bool]:
    """(env, wrappers, partial) from the words before the interpreter."""
    env: dict[str, Any] = {}
    wrappers: list[str] = []
    try:
        words = shlex.split(prefix, comments=False, posix=True)
    except ValueError:
        return env, wrappers, True
    in_env = False
    for word in words:
        name, eq, value = word.partition("=")
        if eq and _NAME_RX.fullmatch(name):
            env[name] = _env_value(value)
            continue
        if word == "env":
            in_env = True
            wrappers.append(word)
            continue
        if in_env and word.startswith("-"):
            wrappers.append(word)
            continue
        wrappers.append(word)
    return env, wrappers, False


def _env_value(value: str) -> Any:
    if "$" in value or "`" in value:
        return {"text": value, "expanded": False}
    return value


def _inline_placeholder(body: str) -> dict[str, Any]:
    return {"inline_sha256": hashlib.sha256(body.encode("utf-8")).hexdigest(),
            "length": len(body)}


# Characters that zsh or bash may expand or treat specially when unquoted:
# globs (and zsh's extended `^ # ~`), braces, history `!`, parameter and
# command substitution, and shell syntax.
_REPLAY_UNSAFE_UNQUOTED = frozenset("*?[]{}~^#!$`()<>|&;")


def _replay_safe_word(raw: str) -> bool:
    """Whether a script argument, as written, is the same literal word under
    zsh (which Codex runs commands in) and bash, so argparse can be replayed
    with it. A leading unquoted `=` is zsh's `=command` expansion."""
    if "\\" in raw or any(char in raw for char in "\r\x0b\x0c"):
        return False  # escapes and splitting characters shlex reads differently
    if _expansion(raw)[0]:
        return False
    unquoted = list(_unquoted_chars(raw))
    if unquoted and unquoted[0] == (0, "="):
        return False
    positions = {index for index, char in unquoted if char == "="}
    if any(index + 1 in positions for index in positions):
        return False  # `--in==cmd`: zsh's magicequalsubst expands `=cmd`
    return not any(char in _REPLAY_UNSAFE_UNQUOTED for _, char in unquoted)


def _stage_raw_words(fragment: str) -> list[str] | None:
    """The words of one simple command as written (quotes kept), with
    redirections dropped: the same words `_simple_command_argv` decodes, so
    a caller can tell `~/c.yaml` from `'~/c.yaml'`. None where the scan
    cannot follow the syntax."""
    command = _join_line_continuations(fragment)
    words: list[str] = []
    index = 0
    try:
        while True:
            while command[index: index + 1] in {" ", "\t"}:
                index += 1
            if index >= len(command) or command[index] in ";\n|)#":
                return words
            operator = None
            if not command.startswith(("<(", ">("), index):
                operator = _REDIRECTION_OPERATOR_RX.match(command, index)
            if operator is not None:
                index = operator.end()
                while command[index: index + 1] in {" ", "\t"}:
                    index += 1
                if operator.group("op") in {"<<", "<<-"} and command[
                        index: index + 1] in {"'", '"'}:
                    end = _quoted_delimiter_end(command, index)
                else:
                    end = _shell_word_end(command, index)
                if end is None:
                    return None
                index = end
                continue
            if command[index] == "&":
                return words
            end = _shell_word_end(command, index)
            if end is None:
                return None
            words.append(command[index:end])
            index = end
    except RecursionError:
        return None


def _unquoted_chars(raw: str) -> Iterator[tuple[int, str]]:
    """(index, char) for every character of a shell word outside quotes
    and not escaped."""
    quote: str | None = None
    index = 0
    while index < len(raw):
        char = raw[index]
        if char == "\\" and quote != "'":
            index += 2
            continue
        if char in "'\"" and quote in (None, char):
            quote = None if quote else char
        elif quote is None:
            yield index, char
        index += 1


def _has_unquoted_pattern(raw: str) -> bool:
    """A glob (`*`, `?`, `[`) or brace expansion the shell would apply."""
    chars = [c for _, c in _unquoted_chars(raw)]
    if any(c in "*?[" for c in chars):
        return True
    return "{" in chars and "}" in chars[chars.index("{"):]


# Builtins that can set a variable whose name is computed at run time
# (`declare "$v=..."`, `read "$name"`, `printf -v "$x"`), so a line that
# runs one with any expansion may have set HOME without naming it.
_DYNAMIC_ASSIGN_BUILTINS = frozenset({
    "declare", "typeset", "export", "readonly", "local", "read", "printf",
    "mapfile", "readarray", "unset", "let", "getopts",
})


def _home_may_change(before: str, stage: str = "") -> bool:
    """Whether the command text may have changed HOME before the stage's
    words are expanded, so the hook's own HOME may not be the one bash used
    for a bare `~`.

    ``before`` is the command up to the stage's command word (earlier
    stages and the stage's own prefix assignments); ``stage`` is the stage
    itself. Any mention of the HOME variable other than a plain `$HOME` or
    `${HOME}` read counts (`HOME=`, `export HOME`, `env HOME=`, `unset
    HOME`, `declare/typeset/readonly HOME`, `read HOME`, `${HOME:=x}`), as
    does running code this hook cannot see (`source`, `.`, `eval`) or a
    variable-setting builtin with a computed name. Errs toward True.
    """
    for text in (before, stage):
        for match in re.finditer(r"(?<![A-Za-z0-9_])HOME(?![A-Za-z0-9_])", text):
            start, end = match.start(), match.end()
            if text[max(0, start - 1):start] == "$":
                continue  # `$HOME`: a read
            if text[max(0, start - 2):start] == "${" and text[end:end + 1] == "}":
                continue  # `${HOME}`: a read
            return True
    if re.search(r"(?<![A-Za-z0-9_.-])(source|eval|fc|enable|trap)(?![A-Za-z0-9_.-])", before):
        return True
    if re.search(r"(?:^|[\s;&|(){}!`])\.(?:\s|$)", before):
        return True  # `. file`: the POSIX spelling of source
    for segment in re.split(r"[;&|\n()]+", before):
        words = set(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", segment))
        if words & _DYNAMIC_ASSIGN_BUILTINS and re.search(r"[$`]", segment):
            return True
    return False


def _resolve(token: str, base: Path | None, raw: str | None = None, *,
             tilde: bool = True, home: bool = True) -> Path | None:
    """The path a shell operand names, by bash's expansion rules, or None
    where it depends on an expansion this hook cannot reproduce.

    ``raw`` is the word as written. An unquoted leading `~` or `~/` is the
    home directory (and `~user` that user's, when known), a quoted one is a
    literal; a parameter, command or arithmetic expansion, a glob or a
    brace expansion is unresolved. Without ``raw`` the quoting is unknown,
    so anything the shell might have expanded is unresolved. ``tilde``
    False (the value after `--flag=`, which bash does not tilde-expand but
    other shells may) leaves a leading `~` unresolved rather than guessed.
    ``home`` False (the command may have changed HOME first, see
    `_home_may_change`) leaves a bare `~` or `~/` unresolved, since bash
    expands it with the command's HOME, not the hook's. A URL
    (`scheme://...`) is never a local path, so it is unresolved too.
    """
    if _is_url(token):
        return None
    if not token or "\0" in token:
        return None
    if raw is None:
        if token.startswith("~") or "$" in token or "`" in token or _has_unquoted_pattern(token):
            return None
    else:
        if _expansion(raw)[0] or _has_unquoted_pattern(raw):
            return None
        if raw.startswith("~"):
            slash = raw.find("/")
            prefix = raw if slash < 0 else raw[:slash]
            if not any(c in prefix for c in "'\"\\"):
                # An unquoted tilde prefix: expanded by the shell.
                if not tilde:
                    return None
                user = prefix[1:]
                if not user and not home:
                    return None  # HOME may differ from the hook's
                if user and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9._-]*", user):
                    return None  # `~+`, `~-`, `~1`: the shell's directory stack
                home = os.path.expanduser(prefix)
                if home.startswith("~") or not os.path.isabs(home):
                    return None
                token = home + token[len(prefix):]
    path = Path(token)
    if not path.is_absolute():
        if base is None:
            return None
        path = base / path
    return path


class _ConfigOperand(NamedTuple):
    token: str  # decoded value
    via: str  # the flag, "suffix", or "--profile" (a profile directory)
    index: int  # position in the scanned args of the word holding it
    eq: str | None  # the `--flag` before `=` when the value shares its word


_SNAKEMAKE_PARAM_FLAGS = frozenset({"--config", "-C"})


def _config_operands(interpreter: str, args: list[Any]) -> list[_ConfigOperand]:
    """Operands naming config files, by interpreter-specific rules. `.json`
    counts only after a config flag (a JSON operand is as often data);
    python's `-c` is code and snakemake's `-c` is cores, so neither is a
    config flag. Snakemake's `--config`/`-C` values are KEY=VALUE params,
    never files."""
    flags = {
        "snakemake": _SNAKEMAKE_CONFIG_FLAGS,
        "nextflow": _NEXTFLOW_CONFIG_FLAGS,
    }.get(interpreter, _SCRIPT_CONFIG_FLAGS)
    found: list[_ConfigOperand] = []
    expect: str | None = None
    for index, token in enumerate(args):
        if not isinstance(token, str):
            expect = None
            continue
        if expect is not None:
            if token.startswith("-"):
                expect = None
            else:
                if expect != "params":
                    found.append(_ConfigOperand(token, expect, index, None))
                if expect not in ("--configfiles", "params"):
                    expect = None
                continue
        name, eq, value = token.partition("=")
        if interpreter == "snakemake" and (
                name in _SNAKEMAKE_PARAM_FLAGS or token.startswith("-C")):
            expect = "params"
            continue
        if name in flags:
            if eq:
                found.append(_ConfigOperand(value, name, index, name))
            else:
                expect = name
            continue
        if interpreter == "snakemake" and name == "--profile":
            if eq:
                if value:
                    found.append(_ConfigOperand(value, "--profile", index, name))
            else:
                expect = "--profile"
            continue
        if not token.startswith("-") and Path(token).suffix.lower() in _CONFIG_SUFFIXES:
            found.append(_ConfigOperand(token, "suffix", index, None))
    return found


def _config_candidates(interpreter: str, args: list[str]) -> list[tuple[str, str]]:
    """(token, via) pairs naming config files; a profile is shown by its
    `config.yaml` (build_step lists the profile's actual config files)."""
    return [(str(Path(o.token) / "config.yaml"), o.via) if o.via == "--profile"
            else (o.token, o.via) for o in _config_operands(interpreter, args)]


def _snakemake_params(args: list[str]) -> list[str]:
    """Snakemake's `--config`/`-C` KEY=VALUE overrides, verbatim (a
    committed record keeps a secret-named key's value as `<v>`)."""
    values: list[str] = []
    collecting = False
    for token in args:
        if not isinstance(token, str):
            collecting = False
            continue
        if token in _SNAKEMAKE_PARAM_FLAGS:
            collecting = True
            continue
        if token.startswith("--config="):
            collecting = True
            token = token[len("--config="):]
        elif token.startswith("-C") and len(token) > 2:
            collecting = True
            token = token[2:]
        elif token.startswith("-"):
            collecting = False
            continue
        elif not collecting:
            continue
        values.append(_clip(token))
    return values


def _snakemake_profile_configs(directory: Path, token: str) -> list[Path]:
    """The config files of a `--profile` directory: every
    `config.yaml`/`config.vN+.yaml` in it (which one Snakemake reads depends
    on its version), searched like Snakemake does for a bare profile name.
    A profile with none is named by its `config.yaml`, listed as missing."""
    location = directory
    if not location.is_dir() and "/" not in token:
        for root in _snakemake_user_profile_roots():
            if (root / token).is_dir():
                location = root / token
                break
    try:
        files = sorted(
            child for child in location.iterdir()
            if _SNAKEMAKE_PROFILE_FILE_RX.fullmatch(child.name)
            and child.name.startswith("config") and child.is_file())
    except OSError:
        files = []
    return files or [location / "config.yaml"]


class ConfigBudget:
    """One budget for every config file a call names, across all its stages:
    at most CONFIG_MAX_FILES files and CONFIG_BUDGET_SECONDS in total."""

    def __init__(self) -> None:
        self.deadline = time.monotonic() + CONFIG_BUDGET_SECONDS
        self.files_left = CONFIG_MAX_FILES

    def take(self) -> bool:
        if self.files_left <= 0 or time.monotonic() >= self.deadline:
            return False
        self.files_left -= 1
        return True


# Every config digest this process took, by path: (dev, ino, size, mtime_ns,
# ctime_ns) when read, and the digest. The proof pass reuses a digest whose
# file still has that identity instead of reading it again, so the whole
# config budget is the one ConfigBudget spends.
_HASHED_CONFIGS: dict[str, tuple[tuple[int, int, int, int, int], str]] = {}


def _hash_config(path: Path, deadline: float) -> dict[str, Any]:
    """Hash one config file: regular file only, opened without blocking or
    following a final symlink, within the size cap and the call's budget,
    and only if it provably did not change while it was read."""
    record: dict[str, Any] = {"path": str(path)}
    if time.monotonic() >= deadline:
        record.update(sha256=None, hash_status="skipped-budget")
        return record
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        record.update(sha256=None, hash_status="missing")
        return record
    except OSError:
        record.update(sha256=None, hash_status="unavailable")
        return record
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            record.update(sha256=None, hash_status="not-a-regular-file")
            return record
        record["size_bytes"] = st.st_size
        if st.st_size > CONFIG_MAX_BYTES:
            record.update(sha256=None, hash_status="too-large")
            return record
        digest = hashlib.sha256()
        read = 0
        while True:
            if time.monotonic() >= deadline:
                record.update(sha256=None, hash_status="skipped-budget")
                return record
            chunk = os.read(fd, min(1 << 20, CONFIG_MAX_BYTES + 1 - read))
            if not chunk:
                break
            read += len(chunk)
            if read > CONFIG_MAX_BYTES:
                record.update(sha256=None, hash_status="too-large")
                return record
            digest.update(chunk)
        ident = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
        after = os.fstat(fd)
        try:
            on_path = os.stat(path, follow_symlinks=False)
        except OSError:
            on_path = None
        if on_path is None or any(
                (x.st_dev, x.st_ino, x.st_size, x.st_mtime_ns, x.st_ctime_ns) != ident
                for x in (after, on_path)):
            record.update(sha256=None, hash_status="unstable")
            return record
        record.update(sha256=digest.hexdigest(), hash_status="hashed-at-post",
                      hash_origin="hook-post")
        _HASHED_CONFIGS[str(path)] = (ident, record["sha256"])
        return record
    finally:
        os.close(fd)


def _matched_operand_index(bash_cmd: str, offset: int, operand_offset: Any,
                           argv_length: int) -> int | None:
    """The argv index of the word starting at ``operand_offset`` in the
    simple command starting at ``offset``: the number of words before it.
    None when unknown or out of range (callers then search by spelling)."""
    if not isinstance(operand_offset, int) or operand_offset <= offset:
        return None
    words = _stage_raw_words(bash_cmd[offset:operand_offset])
    if words is None or not 0 < len(words) < argv_length:
        return None
    return len(words)


def build_step(
    bash_cmd: str,
    invocation: dict[str, Any] | None,
    inline_source: str | None,
    io_cwd: Path | None,
    budget: "ConfigBudget | None" = None,
    literal_args: list[list[str]] | None = None,
    literal_only: bool = False,
) -> dict[str, Any]:
    """The `step` object for one detection: argv, interpreter, script
    arguments, environment assignments, config files, and literal seeds of
    the stage that ran it. Partial, with a reason, where it cannot tell.

    When the script's arguments are all literal words (no expansion, glob,
    or tilde the shell would rewrite), they are appended to
    ``literal_args`` so the script's argparse options can be resolved.
    ``literal_only`` stops there, before any config file is hashed."""
    shell_cmd = _shell_text_for_execution_proof(bash_cmd) or bash_cmd
    if invocation and invocation.get("kind") == "runner" and invocation.get("offset") is None:
        # Only an unambiguous runner stage is used: with several runner
        # words, which stage this detection ran is not known here.
        found = list(_RUNNER_WORD_RX.finditer(shell_cmd))
        if len(found) == 1:
            invocation = {**invocation, "offset": found[0].start(1)}
        elif len(found) > 1:
            return {"partial": True, "reason": "runner-stage-ambiguous"}
    if not invocation or invocation.get("offset") is None:
        kind = (invocation or {}).get("kind") or "unknown"
        return {"partial": True, "reason": f"{kind}-argv-not-captured"}
    offset = invocation["offset"]
    start = _simple_command_start(shell_cmd, offset)
    suffix = _simple_command_suffix(shell_cmd, offset)
    argv = _simple_command_argv(suffix) if suffix is not None else None
    step: dict[str, Any] = {}
    if not argv:
        return {"partial": True, "reason": "unmodeled-shell-structure"}
    env, wrappers, prefix_partial = _prefix_settings(shell_cmd[start:offset])
    interpreter = _interpreter_name(argv[0])
    kind = invocation.get("kind")
    # Where the step's own operands begin.
    operand_index: int | None = None
    shown: list[Any] = list(argv)
    # The word the detector matched, by position: a startup option may take
    # a value spelled like the operand (`python -X -c -c 'print(1)'`,
    # `python -X fit.py fit.py`), so a search by spelling finds the wrong one.
    matched = _matched_operand_index(shell_cmd, offset, invocation.get("operand_offset"),
                                     len(argv))
    if matched is not None and kind == "inline" and interpreter == "python" \
            and argv[matched - 1] == "-c":
        shown[matched] = _inline_placeholder(argv[matched])
        operand_index = matched + 1
    elif matched is not None and kind == "inline" and interpreter != "python" \
            and argv[matched - 1] in ("-e", "--eval"):
        # R evaluates every `-e` from the matched one up to `--args`.
        shown[matched] = _inline_placeholder(argv[matched])
        operand_index = matched + 1
        for index in range(matched + 1, len(argv) - 1):
            token = argv[index]
            if token == "--args":
                operand_index = index + 1
                break
            if token in ("-e", "--eval"):
                shown[index + 1] = _inline_placeholder(argv[index + 1])
                operand_index = index + 2
    elif matched is not None and kind == "module" and argv[matched - 1] == "-m" \
            and argv[matched] == invocation.get("script_word"):
        operand_index = matched + 1
    elif matched is not None and kind in ("script", "unresolved") \
            and invocation.get("form") != "r-file" \
            and argv[matched] == invocation.get("script_word"):
        operand_index = matched + 1
    elif kind == "inline":
        if interpreter == "python":
            # Python takes one `-c` body; everything after it is sys.argv.
            for index, token in enumerate(argv[:-1]):
                if token == "-c":
                    shown[index + 1] = _inline_placeholder(argv[index + 1])
                    operand_index = index + 2
                    break
        else:
            # R evaluates every `-e` up to `--args`; after it, arguments.
            for index, token in enumerate(argv[:-1]):
                if token == "--args":
                    operand_index = index + 1
                    break
                if token in ("-e", "--eval"):
                    shown[index + 1] = _inline_placeholder(argv[index + 1])
                    operand_index = index + 2
    elif kind == "module":
        for index, token in enumerate(argv[:-1]):
            if token == "-m" and argv[index + 1] == invocation.get("script_word"):
                operand_index = index + 2
                break
    elif kind in ("script", "unresolved") and invocation.get("form") == "r-file":
        # `R -f X` / `R --file=X`: R reads its own options anywhere before
        # `--args`; the script's arguments are only the words after it.
        operand_index = len(argv)
        for index, token in enumerate(argv[1:], start=1):
            if token == "--args":
                operand_index = index + 1
                break
    elif kind in ("script", "unresolved"):
        word = invocation.get("script_word")
        for index, token in enumerate(argv[1:], start=1):
            if token == word:
                operand_index = index + 1
                break
    script_args = argv[operand_index:] if operand_index is not None else []
    # Seeds and config paths are read from a list where a word a secret flag
    # consumed (`--password --seed=482731`, where the option parser takes
    # `--seed=482731` as the password) is masked: it is neither.
    masked = _secret_values_masked(argv)
    step["argv"], truncated = _clipped_argv(shown)
    step["executable"] = argv[0]
    step["interpreter"] = interpreter
    step["script_args"], _ = _clipped_argv(script_args)
    if env:
        step["env"] = env
    if wrappers:
        step["wrappers"] = wrappers
    if interpreter == "snakemake":
        params = _snakemake_params(argv[1:])
        if params:
            step["params"] = params
    # Config files: the operands after the script for script runners, the
    # whole argv for runners driven by flags. Each is resolved by the shell's
    # expansion of the word as written, so the raw words ride along.
    scan_from = operand_index if operand_index else 1
    raws = _stage_raw_words(suffix)
    if raws is not None and len(raws) != len(argv):
        raws = None  # the two scans disagree: treat the quoting as unknown
    if literal_args is not None and operand_index is not None and raws is not None \
            and not prefix_partial and not truncated \
            and all(_replay_safe_word(raw) for raw in raws[operand_index:]):
        literal_args.append(list(script_args))
    if literal_only:
        return step
    resolved: list[tuple[str, str, Path | None]] = []
    remote: list[dict[str, Any]] = []
    # bash expands a bare `~` with the command's HOME: when anything before
    # this stage may have set it, the hook's own HOME proves nothing.
    home_stable = not _home_may_change(shell_cmd[:offset], suffix or "")
    for operand in _config_operands(interpreter, masked[scan_from:]):
        if _is_url(operand.token):
            # A remote config is not a local file: never resolved against
            # the cwd or hashed. One a flag names is kept as a reference (a
            # committed record has no evidence for it: `<v>`); a bare `.yaml`
            # URL may be anything.
            if operand.via != "suffix":
                remote.append({"path": operand.token, "via": operand.via,
                               "sha256": None, "hash_status": "remote"})
            continue
        raw = raws[scan_from + operand.index] if raws is not None else None
        if raw is not None and operand.eq is not None:
            prefix = operand.eq + "="
            raw = raw[len(prefix):] if raw.startswith(prefix) else None
        base = io_cwd
        if interpreter == "snakemake" and operand.via in _SNAKEMAKE_LAUNCH_RELATIVE \
                and "launch_cwd" in invocation:
            # Snakemake reads its profile (argument parsing) and its
            # `--configfile`s (ConfigSettings, built before WorkflowApi
            # changes into `--directory`) from the invocation directory.
            base = invocation["launch_cwd"]
        path = _resolve(operand.token, base, raw, tilde=operand.eq is None,
                        home=home_stable)
        if operand.via == "--profile":
            if path is None:
                resolved.append((str(Path(operand.token) / "config.yaml"), operand.via, None))
            else:
                resolved.extend((str(p), operand.via, p)
                                for p in _snakemake_profile_configs(path, operand.token))
            continue
        resolved.append((operand.token, operand.via, path))
    budget = budget or ConfigBudget()
    configs: list[dict[str, Any]] = list(remote)
    skipped = 0
    for token, via, path in resolved:
        if path is None:
            configs.append({"path": token, "via": via, "sha256": None,
                            "hash_status": "unresolved"})
            continue
        if via == "suffix" and not path.exists():
            continue  # a config-like operand that is not a file may be an output
        if not budget.take():
            skipped += 1
            configs.append({"path": str(path), "via": via, "sha256": None,
                            "hash_status": "skipped-budget"})
            continue
        record = _hash_config(path, budget.deadline)
        record["via"] = via
        if record.get("sha256") is not None:
            # Unproven until the Pre snapshot says otherwise: with no
            # snapshot (no observer, a failed Pre) the digest describes the
            # file after the call, so the settings the step read are unknown.
            record["pre_run_proven"] = False
            record["proof_reason"] = "no-pre-snapshot"
        configs.append(record)
    if skipped:
        step["config_files_over_budget"] = skipped
    if configs:
        step["config_files"] = configs
    seeds: list[dict[str, Any]] = []
    expect_seed = False
    for token in (masked[operand_index:] if operand_index is not None else []):
        if not isinstance(token, str):
            expect_seed = False
            continue
        if token == "--":
            # An operand boundary: after it, an option parser (argparse,
            # getopt, optparse) reads every word as a positional value, so
            # `-- --seed 4839…` names no seed.
            break
        if expect_seed:
            expect_seed = False
            if re.fullmatch(r"-?\d{1,19}", token):
                seeds.append({"value": int(token), "origin": "argv"})
            continue
        name, eq, value = token.partition("=")
        if name in _SEED_FLAGS:
            if eq and re.fullmatch(r"-?\d{1,19}", value):
                seeds.append({"value": int(value), "origin": "argv"})
            elif not eq:
                expect_seed = True
    if seeds:
        step["seeds"] = seeds
    if truncated:
        step["truncated"] = True
    if prefix_partial:
        step["partial"] = True
        step["reason"] = "unparsed-prefix"
    return step


# The longest simple command data_command_step tokenizes, and the longest
# named path it matches against a stage's words.
_STEP_STAGE_LIMIT = 16 * 1024
_STEP_NAMED_PATH_LIMIT = 1024


def data_command_step(bash_cmd: str, named_paths: list[str] | None = None) -> dict[str, Any] | None:
    """The argv of the data command's working stage: the first stage that
    names one of the data paths the record lists, else the first stage that
    does something other than change directory or set variables."""
    # A named path over 1 KB is never compared: each argument would scan it
    # whole (a 114 KB path against thousands of words cost seconds).
    named = [p for p in named_paths or []
             if isinstance(p, str) and p and len(p) <= _STEP_NAMED_PATH_LIMIT]
    fallback: dict[str, Any] | None = None
    offset = 0
    stages = 0
    while offset < len(bash_cmd) and stages < 256:
        stages += 1
        suffix = _simple_command_suffix(bash_cmd, offset)
        if suffix is None:
            return fallback or {"partial": True, "reason": "unmodeled-shell-structure"}
        if len(suffix) > _STEP_STAGE_LIMIT:
            # shlex builds a token one character at a time: a stage holding
            # a long literal (a 250 KB quoted argument) would cost seconds on
            # the hook path. Such a stage is not tokenized.
            return fallback or {"partial": True, "reason": "stage-too-long"}
        argv = _simple_command_argv(suffix)
        if argv:
            words = [w for w in argv if not (_NAME_RX.fullmatch(w.partition("=")[0])
                                              and "=" in w)]
            if words and words[0] not in _NON_RUN_WORDS:
                record = {"argv": _clipped_argv(argv)[0],
                          "executable": words[0]}
                if named and any(any(p in w or w in p for p in named) for w in argv[1:]
                                 if len(w) > 1):
                    return {**record, "stage": "names-data"}
                if fallback is None:
                    fallback = {**record, "stage": "first-run-stage"}
                if not named:
                    return fallback
        offset += len(suffix)
        if offset < len(bash_cmd) and bash_cmd[offset] == "#":
            newline = bash_cmd.find("\n", offset)
            offset = len(bash_cmd) if newline < 0 else newline
        offset += 1
        while offset < len(bash_cmd) and bash_cmd[offset] in " \t;&|\n":
            offset += 1
    return fallback


def _event_dict(
    args: argparse.Namespace,
    script_path: Path | None,
    script_sha: str | None,
    script_source_embed: str | None,
    git_sha: str | None,
    *,
    inputs: list[dict],
    outputs: list[dict],
    io_detection: str,
    lineage_warnings: list[str],
    filters: list[str],
    seeds: list[int],
    script_candidate: str | None = None,
) -> dict:
    return {
        "ts": args.ts,
        "agent_id": args.agent_id or None,
        "agent_type": args.agent_type or None,
        "bash_cmd": getattr(args, "recorded_bash_cmd", args.bash_cmd),
        "bash_exit": getattr(args, "bash_exit", None),
        "bash_wall_s": None,
        "script": str(script_path) if script_path else None,
        "script_sha256": script_sha,
        "script_source": script_source_embed,
        "script_candidate": script_candidate,
        "git_sha": git_sha,
        "inputs": inputs,
        "outputs": outputs,
        "io_detection": io_detection,
        "lineage_warnings": lineage_warnings,
        # `filters_detected` is no longer written (v2): it held unevaluated
        # regex text. Evaluated row/feature access is a separate, in-process
        # record (docs/plans/row-feature-access.md).
        "seeds_detected": seeds,
        **_observation_fields(args),
    }


def _record_root(args: argparse.Namespace, cwd: Path) -> str | None:
    """The physical repository root this record's paths are relative to.

    The tracker passes the root it already resolved; without it (a direct
    call), git is asked once and the answer is cached on ``args``.
    """
    cached = getattr(args, "_record_root", False)
    if cached is not False:
        return cached
    raw = getattr(args, "repo_root", None)
    root = Path(raw) if raw else _repository_root(cwd)
    resolved = os.path.realpath(root) if root is not None else None
    args._record_root = resolved
    return resolved


def _stamp_file_frame(record: dict, root: str | None) -> None:
    """Add `rel_path`, the record's path relative to its own root, with the
    observer's rules: no `..`, no symlinked component below the root. A
    path that cannot be framed keeps `rel_path: null` and says why, so the
    index never joins it to a repository path by guesswork."""
    raw = record.get("path")
    if not isinstance(raw, str):
        return
    if _is_url(raw):
        # A remote reference (a config URL): nothing under any root. The
        # schema's reason for a path outside the repository fits it.
        record["rel_path"] = None
        record["rel_path_reason"] = "outside-scope"
        return
    if root is None:
        record["rel_path"] = None
        record["rel_path_reason"] = "no-repository-root"
        return
    import io_observer

    rel, reason = io_observer.repo_relative_unfollowed(raw, root)
    record["rel_path"] = rel
    if reason is not None:
        record["rel_path_reason"] = reason


_ISOLATION_SHELL_BINARIES = frozenset({"sh", "bash", "zsh", "dash", "ksh", "fish"})


def _tokenize_isolation_stage(stage: str) -> list[tuple[str, bool]] | None:
    """Tokenize one simple raw shell stage into ``[(word, quoted_or_escaped), ...]``."""
    tokens: list[tuple[str, bool]] = []
    buf: list[str] = []
    in_word = False
    word_special = False
    quote: str | None = None
    n = len(stage)
    i = 0

    while i < n:
        c = stage[i]
        if quote is None:
            if c in " \t":
                if in_word:
                    tokens.append(("".join(buf), word_special))
                    buf.clear()
                    in_word = False
                    word_special = False
                i += 1
                continue
            if c == "\\":
                if i + 1 >= n:
                    return None
                in_word = True
                word_special = True
                buf.append(stage[i + 1])
                i += 2
                continue
            if c == "$" and i + 1 < n and stage[i + 1] == "'":
                quote = "$'"
                in_word = True
                word_special = True
                i += 2
                continue
            if c in ("'", '"'):
                quote = c
                in_word = True
                word_special = True
                i += 1
                continue
            in_word = True
            buf.append(c)
            i += 1
        elif quote == "'":
            if c == "'":
                quote = None
            else:
                buf.append(c)
            i += 1
        elif quote == "$'":
            if c == "\\":
                if i + 1 >= n:
                    return None
                buf.append(stage[i + 1])
                i += 2
                continue
            if c == "'":
                quote = None
            else:
                buf.append(c)
            i += 1
        else:  # double quotes
            if c == "\\":
                if i + 1 >= n:
                    return None
                buf.append(stage[i + 1])
                i += 2
                continue
            if c == '"':
                quote = None
                i += 1
                continue
            buf.append(c)
            i += 1

    if quote is not None:
        return None
    if in_word:
        tokens.append(("".join(buf), word_special))
    return tokens


_EXPLICIT_UNSAFE_STARTUP_ENV_VARS = frozenset({
    "PATH",
    "BASH_ENV",
    "ENV",
    "ZDOTDIR",
    "CDPATH",
    "BASHOPTS",
    "SHELLOPTS",
    "IFS",
    "FPATH",
    "PYTHONPATH",
    "PYTHONHOME",
    "PYTHONUSERBASE",
    "PYTHONEXECUTABLE",
    "PYTHONSTARTUP",
    "PYTHONINSPECT",
    "R_PROFILE",
    "R_PROFILE_USER",
    "R_ENVIRON",
    "R_ENVIRON_USER",
    "R_DEFAULT_PACKAGES",
    "R_SCRIPT_DEFAULT_PACKAGES",
    "R_TESTS",
    "R_LIBS",
    "R_LIBS_USER",
    "R_LIBS_SITE",
    "R_HOME",
    "LD_PRELOAD",
    "DYLD_INSERT_LIBRARIES",
    "DYLD_LIBRARY_PATH",
})
_PYTHON_STARTUP_ENV_VARS = (
    "PYTHONPATH",
    "PYTHONHOME",
    "PYTHONUSERBASE",
    "PYTHONEXECUTABLE",
    "PYTHONSTARTUP",
    "PYTHONINSPECT",
)
_PYTHON_INTERP_RE = re.compile(
    r"^(?:python|pypy)(?:\d+(?:\.\d+)*(?:[td]{1,2})?)?(?:\.exe)?$",
    re.IGNORECASE,
)
_SHELL_STARTUP_ENV_BY_CMD: dict[str, tuple[str, ...]] = {
    "bash": ("BASH_ENV", "ENV", "BASHOPTS", "SHELLOPTS", "CDPATH"),
    "sh": ("ENV", "BASH_ENV", "SHELLOPTS", "CDPATH"),
    "dash": ("ENV", "CDPATH"),
    "ksh": ("ENV", "FPATH", "CDPATH"),
    "zsh": ("ZDOTDIR", "FPATH", "CDPATH"),
    "R": (
        "R_PROFILE",
        "R_PROFILE_USER",
        "R_ENVIRON",
        "R_ENVIRON_USER",
        "R_DEFAULT_PACKAGES",
        "R_SCRIPT_DEFAULT_PACKAGES",
        "R_TESTS",
        "R_LIBS",
        "R_LIBS_USER",
        "R_LIBS_SITE",
        "R_HOME",
    ),
    "Rscript": (
        "R_PROFILE",
        "R_PROFILE_USER",
        "R_ENVIRON",
        "R_ENVIRON_USER",
        "R_DEFAULT_PACKAGES",
        "R_SCRIPT_DEFAULT_PACKAGES",
        "R_TESTS",
        "R_LIBS",
        "R_LIBS_USER",
        "R_LIBS_SITE",
        "R_HOME",
    ),
}


def _parse_cd_isolation_stage(stage: str) -> tuple[bool, bool, str | None]:
    """Return ``(is_plain_cd, is_physical, target_token)`` for a ``cd`` stage."""
    tokens = _tokenize_isolation_stage(stage)
    if not tokens:
        return False, False, None
    first_word, first_special = tokens[0]
    if first_word != "cd" or first_special:
        return False, False, None
    seen_ddash = False
    is_physical = False
    targets: list[str] = []
    for tok, special in tokens[1:]:
        if not seen_ddash and not special:
            if tok == "--":
                seen_ddash = True
                continue
            if tok == "-P":
                is_physical = True
                continue
            if tok == "-L":
                is_physical = False
                continue
            if tok.startswith("-"):
                return False, False, None
        if not tok:
            return False, False, None
        targets.append(tok)
    if len(targets) != 1:
        return False, False, None
    return True, is_physical, targets[0]


def _is_plain_cd_isolation_stage(stage: str) -> bool:
    """Return True iff ``stage`` is a plain ``cd [-P|-L] [--] <single_target>``."""
    is_plain, _is_phys, _target = _parse_cd_isolation_stage(stage)
    return is_plain


_UNCONDITIONAL_STARTUP_ENV_VARS = frozenset({
    "BASH_ENV",
    "ENV",
    "BASHOPTS",
    "SHELLOPTS",
    "LD_PRELOAD",
    "DYLD_INSERT_LIBRARIES",
})


def _cd_target_is_proof_safe(
    is_physical: bool,
    target_tok: str,
    base_cwd: Path,
    root_real: str | None,
) -> bool:
    """Return True iff a ``cd`` target is non-physical, free of ``..``, and symlink-free inside repo."""
    if is_physical or not target_tok or ".." in Path(target_tok).parts:
        return False
    if root_real is None:
        return False
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import io_observer

    uncollapsed = target_tok if os.path.isabs(target_tok) else str(base_cwd / target_tok)
    rel, _reason = io_observer.repo_relative_unfollowed(uncollapsed, root_real)
    if rel is not None:
        return True
    # [R14-P3-1 + R15-P2-4] Accept the physical repository root itself (e.g. `cd .` or `cd /repo`)
    # ONLY if walking EVERY path component below the outermost ancestor resolving to `root_real`
    # finds zero symlinks (rejecting `/repo/again/.` where `again -> .`).
    parts = (
        list(Path(target_tok).parts)
        if os.path.isabs(target_tok)
        else list(Path(os.path.abspath(base_cwd)).parts) + list(Path(target_tok).parts)
    )
    if not parts:
        return False
    root_prefix_idx: int | None = None
    cur = Path(parts[0])
    if os.path.realpath(cur) == root_real:
        if cur.is_symlink():
            return False
        root_prefix_idx = 0
    for idx in range(1, len(parts)):
        part = parts[idx]
        if part in ("", "."):
            continue
        cur = cur / part
        if root_prefix_idx is None:
            if os.path.realpath(cur) == root_real:
                if cur.is_symlink():
                    return False
                root_prefix_idx = idx
        elif cur.is_symlink():
            return False
    if root_prefix_idx is None:
        return False
    return os.path.realpath(cur) == root_real


def _read_shebang_interpreter_full(
    cmd_tok: str, cwd: Path | None
) -> tuple[str | None, list[str], dict[str, str], bool, str | None]:
    """Return ``(interpreter_basename, shebang_args, env_assignments, shebang_unsafe, raw_interp_tok)``.

    Uses non-blocking `O_RDONLY | O_NOFOLLOW | O_NONBLOCK` + descriptor `fstat` `S_ISREG` check
    so a FIFO or non-regular file cannot block and a symlink at the final path component is not
    followed (parent directory components are not re-checked here) [R15-P2-5, R17-P3-1].
    Marks ``shebang_unsafe=True`` on truncated >1024-byte shebangs or dynamic/chdir `env` flags
    such as `-S`/`--split-string`, `-C`/`--chdir`, or `-P` [R16-P1-1].
    """
    if not cmd_tok or ("/" not in cmd_tok and not cmd_tok.startswith(".")):
        return None, [], {}, False, None
    cand = Path(cmd_tok)
    if not cand.is_absolute():
        if cwd is None:
            return None, [], {}, False, None
        cand = cwd / cand
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(str(cand), flags)
    except OSError:
        return None, [], {}, False, None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None, [], {}, False, None
        head = os.read(fd, 1024)
    except OSError:
        return None, [], {}, False, None
    finally:
        os.close(fd)
    if not head.startswith(b"#!"):
        return None, [], {}, False, None
    if len(head) == 1024 and b"\n" not in head:
        return None, [], {}, True, None
    first = head.splitlines()[0][2:].decode("utf-8", errors="replace").strip()
    parts = first.split()
    if not parts:
        return None, [], {}, False, None
    interp = os.path.basename(parts[0])
    rest = parts[1:]
    if interp == "env":
        idx = 0
        env_vars: dict[str, str] = {}
        while idx < len(rest):
            tok = rest[idx]
            if tok == "--":
                idx += 1
                break
            if tok in ("-i", "-"):
                idx += 1
                continue
            if tok in ("-u", "--unset") and idx + 1 < len(rest):
                idx += 2
                continue
            if tok.startswith("--unset="):
                idx += 1
                continue
            if tok.startswith("-") and len(tok) > 1:
                # Reject `-C`/`--chdir`, `-S`/`--split-string`, `-P`, and unknown `env` flags:
                # they can shift cwd, alter PATH, or split/interpolate arguments dynamically.
                return None, [], env_vars, True, None
            if "=" in tok:
                k, _, v = tok.partition("=")
                if k:
                    env_vars[k] = v
                idx += 1
                continue
            break
        if idx >= len(rest):
            return None, [], env_vars, False, None
        return os.path.basename(rest[idx]), rest[idx + 1:], env_vars, False, rest[idx]
    return interp, rest, {}, False, parts[0]


def _read_shebang_interpreter(
    cmd_tok: str, cwd: Path | None
) -> tuple[str | None, list[str], dict[str, str], bool]:
    """Backwards-compatible 4-tuple wrapper around `_read_shebang_interpreter_full`."""
    interp, args, env_vars, unsafe, _raw = _read_shebang_interpreter_full(cmd_tok, cwd)
    return interp, args, env_vars, unsafe


def _scan_python_short_flags(args: list[str]) -> set[str]:
    """Return single-letter Python CLI option flags appearing before `-c`/`-m`/`--`/`-`/script.

    Mirrors CPython's option parser: stops scanning a short-option token at `W`/`X`/`Q` (since
    any trailing chars in that token are the option's argument, and if `W`/`X`/`Q` is the last
    char of the token—e.g. `-BX`—CPython consumes the NEXT argv token as its value) [R22-P1-1, R23-P1-1].
    """
    seen: set[str] = set()
    idx = 0
    while idx < len(args):
        arg = args[idx]
        if arg in ("--", "-"):
            break
        if arg == "--check-hash-based-pycs" and idx + 1 < len(args):
            idx += 2
            continue
        if arg.startswith("-") and not arg.startswith("--") and len(arg) > 1:
            tail = arg[1:]
            consumed_next = False
            for pos, ch in enumerate(tail):
                if ch in ("W", "X", "Q"):
                    if pos == len(tail) - 1:
                        consumed_next = True
                    break
                seen.add(ch)
                if ch in ("c", "m"):
                    return seen
            idx += 2 if consumed_next else 1
            continue
        if arg.startswith("-"):
            idx += 1
            continue
        break
    return seen


def _python_args_disable_user_site(args: list[str]) -> bool:
    """Return True if Python CLI options before the script operand pass `-I`, `-s`, or `-S`."""
    flags = _scan_python_short_flags(args)
    return bool(flags & {"I", "s", "S"})


def _python_args_ignore_env(args: list[str]) -> bool:
    """Return True if Python CLI options pass `-E` (ignoring `PYTHON*` env vars)."""
    flags = _scan_python_short_flags(args)
    return "E" in flags


def _env_disables_python_user_site(val: str | None) -> bool:
    """Return True iff `PYTHONNOUSERSITE` disables CPython user site-packages.

    CPython leaves user site enabled for empty string and `"0"` (integer zero) [R22-P1-1].
    """
    if not val:
        return False
    s = val.strip()
    if not s:
        return False
    try:
        return int(s) != 0
    except ValueError:
        return True


def _dir_has_python_customize_module(dir_path: str) -> bool:
    """Return True if `dir_path` contains a `usercustomize*` or `sitecustomize*` entry."""
    try:
        with os.scandir(dir_path) as it:
            for entry in it:
                name = entry.name
                if name in ("usercustomize", "sitecustomize") or name.startswith(
                    ("usercustomize.", "sitecustomize.")
                ):
                    return True
    except OSError:
        return False
    return False


def _zip_has_python_customize_module(file_path: str) -> bool:
    """Return True if `file_path` is a ZIP archive containing top-level `usercustomize*` or
    `sitecustomize*` (or is an unreadable/non-regular file) [R22-P1-2]."""
    import zipfile as _zipfile

    try:
        st = os.stat(file_path)
        if not stat.S_ISREG(st.st_mode):
            return True
        if not _zipfile.is_zipfile(file_path):
            return False
        with _zipfile.ZipFile(file_path, "r") as zf:
            for member in zf.namelist():
                top = member.lstrip("/").split("/", 1)[0]
                if top in ("usercustomize", "sitecustomize") or top.startswith(
                    ("usercustomize.", "sitecustomize.")
                ):
                    return True
    except Exception:
        return True
    return False


_TRUSTED_DISTUTILS_PTH_LINES = frozenset({
    "import os; var = 'SETUPTOOLS_USE_DISTUTILS'; enabled = os.environ.get(var, 'local') == 'local'; enabled and __import__('_distutils_hack').add_shim();",
    "import os; var = 'SETUPTOOLS_USE_DISTUTILS'; enabled = os.environ.get(var, 'local') == 'local'; enabled and __import__('_distutils_hack').add_shim()",
    "import os; var = 'SETUPTOOLS_USE_DISTUTILS'; enabled = os.environ.get(var, 'stdlib') == 'local'; enabled and __import__('_distutils_hack').add_shim();",
    "import os; var = 'SETUPTOOLS_USE_DISTUTILS'; enabled = os.environ.get(var, 'stdlib') == 'local'; enabled and __import__('_distutils_hack').add_shim()",
})

# Exact SHA-256 digests of all 62 official unmodified `pypa/setuptools`
# `_distutils_hack/__init__.py` commits (2020-2026, covering setuptools 49-82+ across
# CPython 3.10-3.14, ensurepip, Homebrew, and GitHub Actions hostedtoolcache).
# Unknown or modified variants fail closed (`unisolated`).
_TRUSTED_SETUPTOOLS_DISTUTILS_HACK_SHA256 = frozenset({
    "ced72e54431ecf2d8d7dbd8a1e27724f1b171af3ca1503c304bf11c59a7fe861",
    "df81e6bcba34ee3e3952f776551fb669143b9490fdd6c4caeb32609f97e985b4",
    "68f1849ca90d55fb543684c9c56c394fd18cbae73ae1198a31b9101f493e63a7",
    "a325c4f62f92a19daaa558088e4339afd78e14df40c20a7d51c9dc3a714dc237",
    "9b737c2ccce2dad2e896acfb6285c708419121078c00231a5439a7647cdd72e4",
    "bc75ea5c659497ab62aad39914bca92253e8cfd2a76871b79f8ed857a9c9e791",
    "1542e30b6d07156f447ab4bcaec4a3a330feb93167d5dcaf548f6d6b2cdb852c",
    "13b1c60be2efd69d9bb915e0602edfdacce076a603370cdcf18859efcf9bc411",
    "4bf5b0bc8f8af7ce7096e96f7167cf4f776f2cc0983f5c8f876ca780b3a67781",
    "2e20882c4d752cad28bb07388401660aab0dbe4900f3454e98d27a3a90871e95",
    "f6187b6a3e8fd36f849e400fceb37edea0076fc8941f64fe10f1a76d8e56eafb",
    "718e46da736a54b7ba3754e7c298388fad4f78e739c4ee1ffdf84c966d6a21d8",
    "46849a60a7cc85189cf6b5ac62b3f135004862ce6a96540a81c95ef6fbc4dc3e",
    "b621045abf0e42e36d41611e313432ecd6b551361b1e4bc1977a1d476c3a4f48",
    "8750f64139e01a00aac1b72f934ee065fcc1544d17c11631e42b3d0fccd63f7c",
    "bb13c03fa36c46856790f9c0059ba635caf3b5ee3afb9d1ee7f8603efc3b5d1d",
    "4d27a48545b57dd137ae35376fcf326d2064271084a487960686f8704b94de4a",
    "026d425507ed93f30700abdf25056940cc15c7796b01b2863e1288520c1ac036",
    "228181f268b46192561e7b9a3c57ff31483e10b2584f6494e5256feb86d5e674",
    "415924e2bb0b04fe3470ee707348af0a9f2f689c65c53b707b1febbc7dbb46fc",
    "5266d599562975671fa62a438171ca28f215a941147a01b1f30e0beeb8acddd6",
    "06c27ded9e7642a2d5d5ea432989050e91987b2d00cfdc5c0477f23cffda06b4",
    "c45c67c9dbcc6ce0432d98491eaca039563d9df5fb9d8a68608de3b9e41d80a4",
    "1d627634ab67c2f3f3a3069b122ec34f7ed700a089483ca442b00cd374223669",
    "4513b154dbf2fa7776a1d0812e6d4396770a8e6f286000d30bf6694ff3294dd5",
    "d8bcb89859ea9906e24ce72b64e135451923103b4bb58ba93fbcb97c40d45fb5",
    "a5eeb58d4feb9b9256cc56a13595a0d776f76141832e950bf124cfbdd03f9ed1",
    "ff5211e88547f78633feafd0c5631efbbad68461ee0bc0dc199bee1e7678378b",
    "e4a51d09fa11eb20b12a2861f82c5c5587ae4d3d096cf2d3246109b60991818d",
    "52c30c27c38334fa426ba8d8784f7bb5e15df8511387ec0d0fbca8772fa224c1",
    "1476fb218abe6877c54af4804ee9c98413c655c807d8a203fc2e111e41ae9bb8",
    "600ff3472bad5c46ee6438a9516e844282c2e8fb946ef62c1b2060f9a2fe3c2b",
    "be21549775ea54ef451b295caf37b32c13de9c2ce73eefedc6fd109fa6614465",
    "062515fab4063eac84c0d8507f891a60b01ce27f17fec4cdb3ee316e7d25259c",
    "3bd7a14ce4b730a5d37e4df12a7240488a16a5c220851ad40c27b6ade4d36e30",
    "1076c492462fbf62495c3e8dc557fdfa24e22bc086d5b61ad2f1e96ab5ac8f53",
    "fcc99a0fb405120ec879fd8f8d35f974134d4c88e5ec814d42cbb06442b22f17",
    "fbf8a2533f23eb2e380417a47641e686bb316cbe45870a7d697eed82c567afac",
    "a390f4d5ada584de84c5fed69fffd50fe43393401438d1615cdb9fd07e03c34a",
    "f0016db17603c3430ca7a444e28b1577445d9da7f7f32f746ed6820c3442a07d",
    "f9686e3a0036ebd09444983544196d6ea0a8bc74584da3335ff692a6a1b8547e",
    "7688a23bb369b867ca503635e94c625981671c1e01adf621da6c59d2d07d5114",
    "4c2531daa12158dcabb8bce3e03386640407dfd866d9f27fc0377dd2894d3a6a",
    "0e22c45dde94534fc2374bed7ac7431e9f9429c7dba6963eac628354c0d8033b",
    "5889874e4365a22c9fce03b98618eadbefb624551b8fb70a33c63ff6a056c540",
    "5f7454880e8a04fa0499ca3f0a3002ca5b7241b15119552965101b4a43c6c0cb",
    "322f93bf23a7b8ccd421cfeeb68129e66dccfc363a40b2d2917aa0e9ef30848f",
    "c05b8045c9a51ed915db41df44195068c3d8ee1431f93104b670695decac8b02",
    "0b8b78956969f0e76fa545f6e338d34be91369e410b70daabc4c2aba21e8fe04",
    "ccb3a83ef896531388f58fec08c15ee7998fa0a36b83196c374b74a7ca93022f",
    "9bc5b111a0a9cfbe403c5ca562f18a715571dfc12f7577a5123a4a32427112dc",
    "e1d21987df00de20d4729c8afacee31bec8bcd6d799092908249a6e3d6a5e3b2",
    "870913c1cb82e84d190b5b700c4cc71af16ace684b88e19b5f6149af7b833435",
    "c5addfaf07dc70e7ab31193384606aa722c0d44ec4845637821c032af636e5af",
    "09a2271cc6b1e1d0d28ba76b2222e8232d330906819c19e4ce6387f52867fa5b",
    "738b8e55d354dce69e785f18ff53cf880fabe8d48588b06bdbe2327b51ea70ca",
    "870c6f4869d409d7434c7ef7b99175568095b5541ac621538e5d8145fd01194f",
    "f35937bc16593f4f750db784672318f6b06e5d997c472521a80a5868f3df1277",
    "03b38d1d8d6e9e14d4f12116683368d472a943c75ffe99986304b7b8bba0189c",
    "e1312fc2b262cffe4f4f71a5d0c96124b1985a94d91041cfbfc1bf88dbf7b493",
    "a48e73a816a42c0704b8fe46732df33d2a6aafc4566974f54eb15436e75545e1",
    "63b330b10404b9cc9020164dd58e4783e9a1a403436b58a7f19fb3617bcb2211",
})


def _dir_or_zip_has_named_module(target: str, mod_name: str) -> bool:
    """Return True if directory or ZIP archive `target` could satisfy `import <mod_name>`
    (or if an existing target is unreadable / unsafe to inspect — fail closed)."""
    if not os.path.lexists(target):
        return False
    if os.path.isdir(target):
        try:
            with os.scandir(target) as it:
                prefix = mod_name + "."
                for entry in it:
                    if entry.name == mod_name or entry.name.startswith(prefix):
                        return True
        except OSError:
            return True
        return False
    import zipfile as _zipfile

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(target, flags)
    except OSError:
        return True
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return True
        with os.fdopen(fd, "rb") as fh:
            if not _zipfile.is_zipfile(fh):
                return False
            fh.seek(0)
            with _zipfile.ZipFile(fh, "r") as zf:
                prefix = mod_name + "."
                for member in zf.namelist():
                    top = member.lstrip("/").split("/", 1)[0]
                    if top == mod_name or top.startswith(prefix):
                        return True
    except Exception:
        return True
    return False


def _collect_pth_added_paths(dir_path: str) -> list[str] | None:
    """Return all path entries added by `.pth` files inside `dir_path`, or None if unreadable."""
    out: list[str] = []
    seen: set[str] = set()
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        with os.scandir(dir_path) as it:
            entries = sorted(it, key=lambda e: e.name)
    except OSError:
        return None
    for entry in entries:
        if not entry.name.endswith(".pth"):
            continue
        if entry.is_symlink():
            return None
        try:
            fd = os.open(entry.path, flags)
        except OSError:
            return None
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_size > 1_048_576:
                return None
            data = os.read(fd, 1_048_576)
        except OSError:
            return None
        finally:
            os.close(fd)
        for line in data.decode("utf-8-sig", errors="replace").splitlines():
            s = line.lstrip()
            if not s or s.startswith("#") or s.startswith(("import ", "import\t")):
                continue
            target_str = line.rstrip()
            if not target_str:
                continue
            target_path = (
                target_str if os.path.isabs(target_str) else os.path.join(dir_path, target_str)
            )
            if target_path not in seen:
                seen.add(target_path)
                out.append(target_path)
    return out


def _is_benign_setuptools_distutils_pth(
    path: Path,
    code_lines: list[str],
    *,
    shadow_check_paths: list[str] | None = None,
) -> bool:
    """Return True iff `path` is an exact stock `setuptools` `distutils-precedence.pth`
    paired with an exact trusted-SHA-256 non-symlink `_distutils_hack/__init__.py` AND
    positively verified not to be shadowed by any earlier `sys.path` entry (`shadow_check_paths`).

    Fails closed when `shadow_check_paths` is None (caller did not establish effective `sys.path`),
    when `_distutils_hack/__init__.py` does not match an official `setuptools` digest, or when any
    preceding `sys.path` directory/ZIP (including `cwd`, script dir, stdlib, user-site, other
    site-packages, or `.pth`-added targets) or sibling file could shadow `_distutils_hack`.
    """
    if shadow_check_paths is None:
        return False
    if path.name != "distutils-precedence.pth" or len(code_lines) != 1:
        return False
    if code_lines[0].strip() not in _TRUSTED_DISTUTILS_PTH_LINES:
        return False

    # Reject any sibling `_distutils_hack.*` (e.g. `.py`, `.so`, `.pyd`) in the same site-packages dir.
    sp_dir_str = str(path.parent)
    try:
        with os.scandir(sp_dir_str) as it:
            for entry in it:
                if entry.name.startswith("_distutils_hack."):
                    return False
    except OSError:
        return False

    hack_dir = path.parent / "_distutils_hack"
    hack_init = hack_dir / "__init__.py"
    try:
        st_dir = os.lstat(hack_dir)
        if not stat.S_ISDIR(st_dir.st_mode):
            return False
    except OSError:
        return False
    # Ensure no compiled extension inside `_distutils_hack/` overrides `__init__.py`.
    try:
        with os.scandir(str(hack_dir)) as it:
            for entry in it:
                if entry.name.startswith("__init__.") and entry.name != "__init__.py":
                    return False
    except OSError:
        return False

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(str(hack_init), flags)
    except OSError:
        return False
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > 65536:
            return False
        raw = os.read(fd, 65537)
        if len(raw) > 65536:
            return False
    except OSError:
        return False
    finally:
        os.close(fd)

    digest_raw = hashlib.sha256(raw).hexdigest()
    digest_lf = hashlib.sha256(raw.replace(b"\r\n", b"\n")).hexdigest()
    if (
        digest_raw not in _TRUSTED_SETUPTOOLS_DISTUTILS_HACK_SHA256
        and digest_lf not in _TRUSTED_SETUPTOOLS_DISTUTILS_HACK_SHA256
    ):
        return False

    # Positive non-shadowing check: verify NO earlier or alternate `sys.path` entry contains
    # `_distutils_hack` (file, package, extension, symlink, or ZIP member).
    sp_real = os.path.realpath(sp_dir_str)
    for cand in shadow_check_paths:
        if not cand:
            continue
        try:
            if os.path.realpath(cand) == sp_real:
                continue
        except OSError:
            return False
        if _dir_or_zip_has_named_module(cand, "_distutils_hack"):
            return False
    return True


def _pth_file_has_exec_code(
    path: Path, *, distutils_shadow_paths: list[str] | None = None
) -> bool:
    """Return True if a `.pth` file executes `import`, redirects `sys.path` to a dir or ZIP with
    `usercustomize*`/`sitecustomize*`, or is unsafe/unreadable/oversized [R21-P1-2, R22-P1-2]."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(str(path), flags)
    except OSError:
        return True
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return True
        if st.st_size > 1_048_576:
            return True
        data = os.read(fd, 1_048_576)
    except OSError:
        return True
    finally:
        os.close(fd)
    text = data.decode("utf-8-sig", errors="replace")
    base_dir = path.parent
    non_empty_lines = [
        line.lstrip()
        for line in text.splitlines()
        if line.lstrip() and not line.lstrip().startswith("#")
    ]
    if _is_benign_setuptools_distutils_pth(
        path, non_empty_lines, shadow_check_paths=distutils_shadow_paths
    ):
        return False
    for line in text.splitlines():
        s = line.lstrip()
        if not s or s.startswith("#"):
            continue
        if s.startswith(("import ", "import\t")):
            return True
        # `.pth` entries extend `sys.path` (directories OR ZIP archives via `zipimporter`)
        # BEFORE `site.execsitecustomize()` / `site.execusercustomize()` runs!
        target_str = line.rstrip()
        if target_str:
            target_path = (
                target_str if os.path.isabs(target_str) else os.path.join(str(base_dir), target_str)
            )
            if os.path.isdir(target_path):
                if _dir_has_python_customize_module(target_path):
                    return True
            elif os.path.exists(target_path):
                if _zip_has_python_customize_module(target_path):
                    return True
    return False


def _resolve_python_interp_path(
    raw_cmd: str | None, cwd: Path | None, path_env: str | None
) -> str | None:
    """Locate the invoked Python executable without collapsing a virtualenv symlink."""
    if not raw_cmd:
        return None
    if "/" in raw_cmd or (os.sep in raw_cmd) or raw_cmd.startswith("."):
        if os.path.isabs(raw_cmd):
            cand = os.path.normpath(raw_cmd)
        elif cwd is not None:
            cand = os.path.normpath(os.path.join(str(cwd), raw_cmd))
        else:
            return None
        return cand if os.path.lexists(cand) else None
    import shutil as _shutil

    return _shutil.which(raw_cmd, path=path_env)


_PY_VER_RE = re.compile(r"(?:python[@/]?|Versions/)(\d+\.\d+)(?:[^\d]|$)", re.IGNORECASE)


def _extract_py_xy_version(text: str) -> str | None:
    m = _PY_VER_RE.search(text)
    return m.group(1) if m else None


def _scan_site_packages_dir(
    d: str, *, distutils_shadow_paths: list[str] | None = None
) -> bool:
    """Return True if a `site-packages` directory has `usercustomize*`/`sitecustomize*` or an
    executable/redirecting/symlinked `.pth` file (or is unreadable)."""
    if not os.path.isdir(d):
        return False
    if _dir_has_python_customize_module(d):
        return True
    try:
        with os.scandir(d) as it:
            for entry in it:
                if entry.name.endswith(".pth"):
                    if entry.is_symlink() or _pth_file_has_exec_code(
                        Path(entry.path), distutils_shadow_paths=distutils_shadow_paths
                    ):
                        return True
    except OSError:
        return True
    return False


def _py_dir_matches_version(dir_name: str, py_ver: str | None) -> bool:
    """Return True if a `lib/` subdirectory name matches Python version `py_ver` (or any Python 3).

    Covers standard `pythonX.Y`, free-threaded `pythonX.Yt`, debug `pythonX.Yd`/`pythonX.Ytd`,
    and Debian's unversioned `python3` (`lib/python3/dist-packages`), while NOT matching an
    unrelated version like `python3.11` when `py_ver == "3.14"` [R23-P1-2, R24-P1-1].
    """
    low = dir_name.lower()
    if low == "python3":
        return True
    if not low.startswith("python"):
        return False
    if py_ver is None:
        return True
    target = "python" + py_ver.lower()
    if low == target:
        return True
    if low.startswith(target):
        # Accept ABI suffixes like `t` (free-threaded) or `d` (debug), NOT another digit (`3.1` vs `3.14`).
        nxt = low[len(target)]
        return not nxt.isdigit()
    return False


def _prefix_site_packages_dirs(prefix: str, py_ver: str | None) -> list[str]:
    """Return existing `site-packages`/`dist-packages` dirs under `prefix`, covering Debian
    `python3/dist-packages`, `/usr/local/lib/...`, and free-threaded `pythonX.Yt/site-packages`,
    scoped to `py_ver` when known [R23-P1-2, R24-P1-1]."""
    if not prefix:
        return []
    out: list[str] = []
    seen: set[str] = set()

    def _add(p: str) -> None:
        if os.path.isdir(p) and p not in seen:
            seen.add(p)
            out.append(p)

    for lib_rel in ("lib", "lib64", os.path.join("local", "lib")):
        lib_dir = os.path.join(prefix, lib_rel)
        if not os.path.isdir(lib_dir):
            continue
        try:
            with os.scandir(lib_dir) as it:
                for entry in it:
                    if not _py_dir_matches_version(entry.name, py_ver):
                        continue
                    if not entry.is_dir():
                        continue
                    for pkg_sub in ("site-packages", "dist-packages"):
                        _add(os.path.join(entry.path, pkg_sub))
        except OSError:
            continue
    _add(os.path.join(prefix, "Lib", "site-packages"))
    return out


def _parse_pyvenv_cfg(cfg_path: str) -> tuple[bool, bool, str | None, str | None]:
    """Return ``(ok, include_system_site_packages, base_home_dir, py_xy_version)``."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(cfg_path, flags)
    except OSError:
        return False, False, None, None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return False, False, None, None
        data = os.read(fd, 65536)
    except OSError:
        return False, False, None, None
    finally:
        os.close(fd)
    include_sys = False
    base_home: str | None = None
    py_ver: str | None = None
    for line in data.decode("utf-8-sig", errors="replace").splitlines():
        if "=" not in line:
            continue
        k, _, v = line.partition("=")
        k_norm = k.strip().lower()
        v_norm = v.strip()
        if k_norm == "include-system-site-packages":
            include_sys = v_norm.lower() == "true"
        elif k_norm == "home" and v_norm:
            base_home = v_norm
        elif k_norm in ("version", "version_info") and py_ver is None:
            m = re.match(r"(\d+\.\d+)", v_norm)
            if m:
                py_ver = m.group(1)
    return True, include_sys, base_home, py_ver


def _prefix_stdlib_paths(prefix: str, py_ver: str | None) -> list[str]:
    """Return candidate stdlib directories and ZIP archives under `prefix` for `py_ver`."""
    if not prefix:
        return []
    out: list[str] = []
    seen: set[str] = set()

    def _add(p: str) -> None:
        if p not in seen and os.path.lexists(p):
            seen.add(p)
            out.append(p)

    ver_nodot = py_ver.replace(".", "") if py_ver else None
    for lib_rel in ("lib", "lib64", os.path.join("local", "lib")):
        lib_dir = os.path.join(prefix, lib_rel)
        if not os.path.isdir(lib_dir):
            continue
        if ver_nodot:
            _add(os.path.join(lib_dir, f"python{ver_nodot}.zip"))
        try:
            with os.scandir(lib_dir) as it:
                for entry in it:
                    if not _py_dir_matches_version(entry.name, py_ver):
                        continue
                    if entry.is_dir():
                        _add(entry.path)
                        _add(os.path.join(entry.path, "lib-dynload"))
        except OSError:
            continue
    _add(os.path.join(prefix, "Lib"))
    _add(os.path.join(prefix, "DLLs"))
    return out


def _collect_python_user_site_dirs(
    homes: list[str],
    args: list[str],
    *,
    no_user_site_env: bool = False,
    check_default_home: bool = False,
    cwd: Path | None = None,
) -> tuple[list[str], bool]:
    """Return ``(candidate_user_site_dirs, failed_closed)`` for the given Python invocation."""
    if _python_args_disable_user_site(args):
        return [], False
    if no_user_site_env and not _python_args_ignore_env(args):
        return [], False
    import glob as _glob
    import site as _site

    cand_dirs: list[str] = []
    seen_dirs: set[str] = set()

    def _add_dir(d: str) -> None:
        if d and d not in seen_dirs and os.path.isdir(d):
            seen_dirs.add(d)
            cand_dirs.append(d)

    effective_homes: list[str] = []
    for home in homes:
        if not home:
            continue
        if not os.path.isabs(home):
            if cwd is None:
                return [], True  # fail closed: cannot resolve relative HOME without stage cwd
            resolved_h = os.path.normpath(os.path.join(str(cwd), home))
        else:
            resolved_h = home
        if resolved_h not in effective_homes:
            effective_homes.append(resolved_h)

    try:
        real_default_home = os.path.realpath(os.path.expanduser("~"))
    except Exception:
        real_default_home = ""
    if check_default_home and real_default_home and real_default_home not in effective_homes:
        effective_homes.append(real_default_home)

    for home in effective_homes:
        esc_home = _glob.escape(home)
        for pat in (
            os.path.join(esc_home, ".local", "lib", "python*", "site-packages"),
            os.path.join(esc_home, ".local", "lib", "python*", "dist-packages"),
            os.path.join(esc_home, "Library", "Python", "*", "lib", "python", "site-packages"),
        ):
            for match in _glob.glob(pat):
                _add_dir(match)
    try:
        if (
            check_default_home
            or not effective_homes
            or (
                real_default_home
                and any(os.path.realpath(h) == real_default_home for h in effective_homes if h)
            )
        ):
            usp = _site.getusersitepackages()
            if isinstance(usp, str):
                _add_dir(usp)
            elif isinstance(usp, (list, tuple)):
                for u in usp:
                    if isinstance(u, str):
                        _add_dir(u)
    except Exception:
        pass
    return cand_dirs, False


def _python_interp_site_has_startup_code(
    raw_cmd: str | None,
    args: list[str],
    *,
    cwd: Path | None = None,
    path_env: str | None = None,
    user_site_dirs: list[str] | None = None,
    platlibdir_active: bool = False,
) -> bool:
    """Return True if an invoked Python interpreter's active `site-packages` (virtualenv, global/
    system site-packages, or system site-packages inherited via `include-system-site-packages = true`)
    contains startup code (`sitecustomize*`/`usercustomize*` or executable/redirecting `.pth`) and
    `-S` is not passed [R22-P1-2, R23-P1-2].

    Global and virtualenv `site-packages` run even under `-s`, `-I`, and `PYTHONNOUSERSITE=1`
    (only `-S` disables `site.main()`).
    """
    short_flags = _scan_python_short_flags(args)
    if "S" in short_flags:
        return False
    interp_path = _resolve_python_interp_path(raw_cmd, cwd, path_env)
    if not interp_path:
        return False

    # Walk symlinks step-by-step (without jumping straight past a venv's `bin/python` symlink)
    # to collect venv roots, base prefixes, and the target Python X.Y version.
    venv_roots: list[str] = []
    seen_venv_roots: set[str] = set()
    hops: list[str] = []
    py_ver: str | None = None
    cur = interp_path
    seen_hops: set[str] = set()
    for _ in range(16):
        if cur in seen_hops:
            break
        seen_hops.add(cur)
        hops.append(cur)
        if py_ver is None:
            py_ver = _extract_py_xy_version(cur)
        parent = os.path.dirname(cur)
        grand = os.path.dirname(parent)
        for cand_root in (grand, parent):
            if cand_root and cand_root not in seen_venv_roots and os.path.lexists(
                os.path.join(cand_root, "pyvenv.cfg")
            ):
                seen_venv_roots.add(cand_root)
                venv_roots.append(cand_root)
        if not os.path.islink(cur):
            break
        try:
            link_target = os.readlink(cur)
        except OSError:
            break
        cur = (
            os.path.normpath(link_target)
            if os.path.isabs(link_target)
            else os.path.normpath(os.path.join(parent, link_target))
        )

    base_prefixes_to_scan: list[str] = []
    seen_prefixes: set[str] = set()

    def _add_prefix(p: str | None) -> None:
        if p and p not in seen_prefixes and os.path.isdir(p):
            seen_prefixes.add(p)
            base_prefixes_to_scan.append(p)
            # Homebrew Cellar/opt formulas (e.g. `/opt/homebrew/Cellar/python@3.14/...`,
            # `/opt/homebrew/opt/python@3.14/...`, `/usr/local/opt/python@3.11/...`) also load
            # `<brew_root>/lib/pythonX.Y/site-packages`. Require `idx_m > 1` and an actual
            # `<brew_root>/Cellar` directory so Linux `/opt/hostedtoolcache/...` never treats `/`
            # as a Homebrew prefix (which on UsrMerge Ubuntu would scan `/lib/python3/dist-packages`).
            parts = Path(p).parts
            for idx_m, part in enumerate(parts):
                if part in ("Cellar", "opt") and idx_m > 1:
                    brew_root = str(Path(*parts[:idx_m]))
                    if (
                        brew_root not in seen_prefixes
                        and os.path.isdir(os.path.join(brew_root, "Cellar"))
                    ):
                        seen_prefixes.add(brew_root)
                        base_prefixes_to_scan.append(brew_root)

    venv_sp_dirs: list[str] = []
    seen_venv_sp: set[str] = set()
    scan_global = not venv_roots
    if venv_roots:
        for vroot in venv_roots:
            cfg_ok, include_sys, base_home, cfg_ver = _parse_pyvenv_cfg(
                os.path.join(vroot, "pyvenv.cfg")
            )
            if not cfg_ok:
                return True  # fail closed on symlinked or unreadable pyvenv.cfg
            eff_ver = cfg_ver or py_ver
            if py_ver is None and cfg_ver is not None:
                py_ver = cfg_ver
            for sp_dir in _prefix_site_packages_dirs(vroot, eff_ver):
                if sp_dir not in seen_venv_sp:
                    seen_venv_sp.add(sp_dir)
                    venv_sp_dirs.append(sp_dir)
            if include_sys:
                scan_global = True
            if base_home:
                _add_prefix(os.path.dirname(base_home.rstrip(os.sep)))
                _add_prefix(base_home)

    for hop in hops:
        pref = os.path.dirname(os.path.dirname(hop))
        if pref not in seen_venv_roots:
            _add_prefix(pref)

    global_sp_dirs: list[str] = []
    seen_sp: set[str] = set()
    if scan_global:
        # Inspect site-packages dirs under every resolved base prefix (scoped to `py_ver` when known).
        for pref in base_prefixes_to_scan:
            for sp_dir in _prefix_site_packages_dirs(pref, py_ver):
                if sp_dir not in seen_sp:
                    seen_sp.add(sp_dir)
                    global_sp_dirs.append(sp_dir)
        # If the resolved base executable matches the current Python runtime (e.g. Homebrew where
        # `/opt/homebrew/lib/pythonX.Y/site-packages` is added via site.getsitepackages()), also
        # check `site.getsitepackages()` for this exact runtime version.
        try:
            import site as _site

            cur_real = os.path.realpath(sys.executable)
            interp_real = os.path.realpath(interp_path)
            cur_xy = f"{sys.version_info.major}.{sys.version_info.minor}"
            if interp_real == cur_real or (
                py_ver == cur_xy
                and any(
                    os.path.realpath(p) == os.path.realpath(sys.base_prefix)
                    for p in base_prefixes_to_scan
                )
            ):
                sp_candidates = list(_site.getsitepackages([sys.base_prefix]))
                if sys.prefix == sys.base_prefix:
                    sp_candidates.extend(_site.getsitepackages())
                for sp_dir in sp_candidates:
                    if isinstance(sp_dir, str) and sp_dir not in seen_sp and os.path.isdir(sp_dir):
                        seen_sp.add(sp_dir)
                        global_sp_dirs.append(sp_dir)
        except Exception:
            pass

    all_sp_dirs = list(dict.fromkeys([*venv_sp_dirs, *global_sp_dirs]))

    # Build the complete list of preceding / alternate `sys.path` locations that CPython's
    # `site.main()` searches before importing `_distutils_hack` from `distutils-precedence.pth`
    # (`sys.path[0]` / script dir is only prepended after `site.main()` finishes; `PYTHONPATH`,
    # `PYTHONHOME`, and `PYTHONUSERBASE` are rejected by `_PYTHON_STARTUP_ENV_VARS`).
    shadow_paths: list[str] | None = []
    if platlibdir_active and not (short_flags & {"E", "I"}):
        shadow_paths = None  # PYTHONPLATLIBDIR can redirect stdlib/site-packages -> fail closed
    else:
        seen_shadow: set[str] = set()

        def _add_shadow(p: str | None) -> None:
            if shadow_paths is not None and p and p not in seen_shadow:
                seen_shadow.add(p)
                shadow_paths.append(p)

        # 1. Stdlib directories & stdlib ZIP archives across all resolved base prefixes.
        for pref in base_prefixes_to_scan:
            for std_p in _prefix_stdlib_paths(pref, py_ver):
                _add_shadow(std_p)
        for sp_d in all_sp_dirs:
            sp_parent = os.path.dirname(sp_d.rstrip(os.sep))
            if sp_parent and os.path.isdir(sp_parent):
                _add_shadow(sp_parent)
                _add_shadow(os.path.join(sp_parent, "lib-dynload"))

        # 2. Active user-site dirs (CPython runs `addusersitepackages()` BEFORE `addsitepackages()`!),
        #    other site-packages dirs, and every `.pth`-added target path!
        eff_user_site_dirs = user_site_dirs
        if eff_user_site_dirs is None:
            eff_user_site_dirs, u_fail_default = _collect_python_user_site_dirs(
                [], args, check_default_home=True, cwd=cwd
            )
            if u_fail_default:
                shadow_paths = None

        if shadow_paths is not None:
            for u_dir in eff_user_site_dirs or ():
                # When `py_ver` is known, only user-site dirs matching `py_ver` (or unversioned
                # `python3`) are on `sys.path` for this interpreter; unrelated versions (e.g.
                # `~/.local/lib/python3.12/site-packages` when running Python 3.11) cannot shadow it.
                if py_ver is not None:
                    u_ver = _extract_py_xy_version(u_dir)
                    if u_ver is None:
                        m_mac = re.search(r"[/\\]Python[/\\](\d+\.\d+)(?:[/\\]|$)", u_dir)
                        if m_mac:
                            u_ver = m_mac.group(1)
                    if u_ver is not None and u_ver != py_ver:
                        continue
                _add_shadow(u_dir)
                pth_targets = _collect_pth_added_paths(u_dir)
                if pth_targets is None:
                    shadow_paths = None
                    break
                for pt in pth_targets:
                    _add_shadow(pt)

        if shadow_paths is not None:
            for sp_d in all_sp_dirs:
                _add_shadow(sp_d)
                pth_targets = _collect_pth_added_paths(sp_d)
                if pth_targets is None:
                    shadow_paths = None
                    break
                for pt in pth_targets:
                    _add_shadow(pt)

    for sp_dir in all_sp_dirs:
        if _scan_site_packages_dir(sp_dir, distutils_shadow_paths=shadow_paths):
            return True
    return False


def _python_user_site_has_startup_code(
    homes: list[str],
    args: list[str],
    *,
    no_user_site_env: bool = False,
    check_default_home: bool = False,
    cwd: Path | None = None,
) -> bool:
    """Return True if Python user site-packages contains `usercustomize`/`sitecustomize` or an
    executable/redirecting `.pth` file and user site-packages is not disabled (`-I`/`-s`/`-S`,
    or non-zero `PYTHONNOUSERSITE` without `-E`) [R21-P1-2, R22-P1-1, R22-P1-2]."""
    cand_dirs, failed_closed = _collect_python_user_site_dirs(
        homes,
        args,
        no_user_site_env=no_user_site_env,
        check_default_home=check_default_home,
        cwd=cwd,
    )
    if failed_closed:
        return True
    for d in cand_dirs:
        if _dir_has_python_customize_module(d):
            return True
        try:
            with os.scandir(d) as it:
                for entry in it:
                    if entry.name.endswith(".pth"):
                        if entry.is_symlink() or _pth_file_has_exec_code(Path(entry.path)):
                            return True
        except OSError:
            continue
    return False


def _shell_args_enable_startup_files(interp: str, args: list[str]) -> bool:
    """Return True if interpreter options allow startup files, `.RData` restore, or custom
    default packages to run.

    Covers POSIX/bash/zsh shells (interactive/login/rcfile flags, and `zsh` without `-f`),
    `R`/`Rscript` (requiring `--vanilla` or all four of `--no-init-file`, `--no-environ`,
    `--no-site-file`, `--no-restore`/`--no-restore-data`, rejecting `--restore`/`--restore-data`/
    `--init-file`/`--default-packages` and `R CMD`, and stopping `Rscript` option parsing at `-e`
    or first script arg while scanning `R` options up to `--args`), and Python `-i`
    [R15-P1-1, R20-P1-1, R21-P1-1, R22-P1-3, R22-P3-2].
    """
    if interp in ("R", "Rscript"):
        has_vanilla = False
        has_no_init = False
        has_no_environ = False
        has_no_site = False
        has_no_restore = False
        idx = 0
        while idx < len(args):
            arg = args[idx]
            # Neither `R` nor `Rscript` stops option parsing at `--` (both still honor
            # `--restore` after `--`!); only `--args` terminates R option parsing.
            if arg == "--args":
                break
            if interp == "R" and arg == "CMD":
                return True
            if interp == "Rscript" and arg == "-e":
                # `Rscript` appends `--args` immediately after its `-e` expression block, so any
                # tokens following `-e` (`--vanilla`, `--restore`, etc.) are script args, not R
                # options [R22-P3-2].
                break
            if arg in ("-f", "-e", "--file") and idx + 1 < len(args):
                # In `R`, `-f <file>` / `-e <expr>` is an option and R KEEPS parsing trailing
                # options like `--restore` until `--args`.
                idx += 2
                continue
            if arg.startswith("--file="):
                idx += 1
                continue
            if arg == "--vanilla":
                has_vanilla = True
                idx += 1
                continue
            if arg == "--no-init-file":
                has_no_init = True
                idx += 1
                continue
            if arg == "--no-environ":
                has_no_environ = True
                idx += 1
                continue
            if arg == "--no-site-file":
                has_no_site = True
                idx += 1
                continue
            if arg in ("--no-restore", "--no-restore-data"):
                has_no_restore = True
                idx += 1
                continue
            if (
                arg in ("--restore", "--restore-data", "--init-file", "--default-packages")
                or arg.startswith("--init-file=")
                or arg.startswith("--default-packages=")
            ):
                return True
            if arg.startswith("-"):
                idx += 1
                continue
            # First positional argument: for `Rscript`, stops R option parsing; for `R`, continue
            # scanning until `--args` in case a trailing `--restore` appears.
            if interp == "Rscript":
                break
            idx += 1
        return not (
            has_vanilla or (has_no_init and has_no_environ and has_no_site and has_no_restore)
        )

    if _PYTHON_INTERP_RE.match(interp):
        return "i" in _scan_python_short_flags(args)

    if interp not in ("bash", "sh", "dash", "ksh", "zsh"):
        return False
    zsh_no_rcs = False
    idx = 0
    while idx < len(args):
        arg = args[idx]
        if arg in ("--", "-"):
            break
        if arg.startswith("--"):
            low = arg.lower()
            if low in (
                "--login",
                "--interactive",
                "--rcfile",
                "--init-file",
                "--posix",
                "--rcs",
                "--global-rcs",
                "--globalrcs",
                "--debug",
                "--debugger",
            ):
                return True
            if low.startswith(("--rcfile=", "--init-file=")):
                return True
            if interp == "zsh" and low in ("--no-rcs", "--norcs"):
                zsh_no_rcs = True
            idx += 1
            continue
        if arg.startswith(("-", "+")) and len(arg) > 1:
            sign = arg[0]
            flags = arg[1:]
            if sign == "-" and ("i" in flags or "l" in flags):
                return True
            if interp == "zsh":
                if sign == "-" and "f" in flags:
                    zsh_no_rcs = True
                if sign == "+" and "f" in flags:
                    return True
            if flags.endswith(("o", "O")):
                if idx + 1 < len(args):
                    opt_norm = args[idx + 1].lower().replace("_", "").replace("-", "")
                    if sign == "-" and opt_norm in (
                        "login",
                        "interactive",
                        "posix",
                        "privileged",
                        "rcs",
                        "globalrcs",
                    ):
                        return True
                    if interp == "zsh" and (
                        (sign == "-" and opt_norm == "norcs")
                        or (sign == "+" and opt_norm == "rcs")
                    ):
                        zsh_no_rcs = True
                    if interp == "zsh" and sign == "+" and opt_norm == "norcs":
                        return True
                    idx += 2
                    continue
            idx += 1
            continue
        # First non-option token is the script operand; subsequent words are script arguments.
        break
    # Plain `zsh ./script.sh` (without `-f` / `--no-rcs`) always sources `~/.zshenv`.
    if interp == "zsh" and not zsh_no_rcs:
        return True
    return False


def _path_has_cwd_or_relative_entry(path_val: str) -> bool:
    """Return True if a PATH string contains an empty or relative entry (which searches cwd) [R18-P1-1]."""
    return any(seg == "" or not os.path.isabs(seg) for seg in path_val.split(os.pathsep))


def _unwrap_stage_command(
    tokens: list[tuple[str, bool]],
    *,
    inherited_env: dict[str, str],
) -> tuple[int, dict[str, str], set[str], bool, list[tuple[str, str]]]:
    """Unwrap leading assignments and execution wrappers (`env`, `nice`, `exec`, `timeout`, `uv`, `conda`, `poetry`, ...).

    Returns ``(cmd_idx, explicit_vars, unset_vars, wrapper_unsafe, seen_explicit_vars)``.
    ``seen_explicit_vars`` records every explicit assignment across ALL wrapper layers and is
    NEVER cleared by inner ``env -i``/``env -u``/``exec -c`` because earlier-layer settings
    (e.g. ``LD_PRELOAD=... env -i ...`` or ``PATH= env -u PATH ...``) already took effect when
    the outer wrapper started [R17-P2-1].
    """
    idx = 0
    unset_vars: set[str] = set()
    explicit_vars: dict[str, str] = {}
    seen_explicit_vars: list[tuple[str, str]] = []

    def _consume_assignments(start: int) -> int:
        pos = start
        while pos < len(tokens):
            word, _special = tokens[pos]
            if "=" in word:
                name, _, val = word.partition("=")
                if name and (name[0].isalpha() or name[0] == "_") and all(
                    ch.isalnum() or ch == "_" for ch in name
                ):
                    explicit_vars[name] = val
                    seen_explicit_vars.append((name, val))
                    unset_vars.discard(name)
                    pos += 1
                    continue
            break
        return pos

    idx = _consume_assignments(idx)
    while idx < len(tokens):
        cmd_base = os.path.basename(tokens[idx][0])
        if cmd_base == "env":
            idx += 1
            while idx < len(tokens):
                tok = tokens[idx][0]
                if tok == "--":
                    idx += 1
                    break
                if tok == "-u" and idx + 1 < len(tokens):
                    unset_vars.add(tokens[idx + 1][0])
                    explicit_vars.pop(tokens[idx + 1][0], None)
                    idx += 2
                    continue
                if tok.startswith("--unset="):
                    uvar = tok.split("=", 1)[1]
                    unset_vars.add(uvar)
                    explicit_vars.pop(uvar, None)
                    idx += 1
                    continue
                if tok in ("-i", "-"):
                    unset_vars.update(inherited_env.keys())
                    explicit_vars.clear()
                    idx += 1
                    continue
                if tok.startswith("-") and len(tok) > 1:
                    # `env -C` / `--chdir` / `-S` can shift cwd or split arguments dynamically.
                    return idx, explicit_vars, unset_vars, True, seen_explicit_vars
                break
            idx = _consume_assignments(idx)
            continue
        if cmd_base == "command":
            idx += 1
            while idx < len(tokens) and tokens[idx][0] in ("-p", "--"):
                is_end = tokens[idx][0] == "--"
                idx += 1
                if is_end:
                    break
            continue
        if cmd_base in ("builtin", "nohup", "setsid"):
            idx += 1
            if idx < len(tokens) and tokens[idx][0] == "--":
                idx += 1
            continue
        if cmd_base == "exec":
            idx += 1
            while idx < len(tokens):
                tok = tokens[idx][0]
                if tok == "--":
                    idx += 1
                    break
                if tok == "-c":
                    unset_vars.update(inherited_env.keys())
                    explicit_vars.clear()
                    idx += 1
                    continue
                if tok == "-a" and idx + 1 < len(tokens):
                    # `exec -a -bash bash ...` sets argv[0] starting with `-`, starting a login shell.
                    if tokens[idx + 1][0].startswith("-"):
                        return idx, explicit_vars, unset_vars, True, seen_explicit_vars
                    idx += 2
                    continue
                if tok.startswith("-"):
                    # Includes `exec -l` (login shell), which sources profile startup files!
                    return idx, explicit_vars, unset_vars, True, seen_explicit_vars
                break
            continue
        if cmd_base == "nice":
            idx += 1
            while idx < len(tokens):
                tok = tokens[idx][0]
                if tok == "--":
                    idx += 1
                    break
                if tok == "-n" and idx + 1 < len(tokens):
                    idx += 2
                    continue
                if tok.startswith("--adjustment=") or (tok.startswith("-n") and len(tok) > 2):
                    idx += 1
                    continue
                if tok.startswith("-") and len(tok) > 1 and tok[1:].lstrip("+-").isdigit():
                    idx += 1
                    continue
                if tok.startswith("-"):
                    return idx, explicit_vars, unset_vars, True, seen_explicit_vars
                break
            continue
        if cmd_base == "time":
            idx += 1
            while idx < len(tokens) and tokens[idx][0] in ("-p", "--"):
                is_end = tokens[idx][0] == "--"
                idx += 1
                if is_end:
                    break
            continue
        if cmd_base == "timeout":
            idx += 1
            while idx < len(tokens):
                tok = tokens[idx][0]
                if tok == "--":
                    idx += 1
                    break
                if tok in ("-s", "--signal", "-k", "--kill-after") and idx + 1 < len(tokens):
                    idx += 2
                    continue
                if tok.startswith(("--signal=", "--kill-after=")) or tok in (
                    "--preserve-status",
                    "--foreground",
                    "-v",
                    "--verbose",
                ):
                    idx += 1
                    continue
                if tok.startswith("-"):
                    return idx, explicit_vars, unset_vars, True, seen_explicit_vars
                break
            if idx < len(tokens):
                idx += 1  # consume duration argument
            continue
        if cmd_base == "stdbuf":
            idx += 1
            while idx < len(tokens):
                tok = tokens[idx][0]
                if tok == "--":
                    idx += 1
                    break
                if tok in ("-i", "-o", "-e", "--input", "--output", "--error") and idx + 1 < len(tokens):
                    idx += 2
                    continue
                if tok.startswith(("-i", "-o", "-e", "--input=", "--output=", "--error=")):
                    idx += 1
                    continue
                if tok.startswith("-"):
                    return idx, explicit_vars, unset_vars, True, seen_explicit_vars
                break
            continue
        if cmd_base == "caffeinate":
            idx += 1
            while idx < len(tokens):
                tok = tokens[idx][0]
                if tok == "--":
                    idx += 1
                    break
                if tok in ("-t", "-w") and idx + 1 < len(tokens):
                    idx += 2
                    continue
                if tok.startswith("-") and len(tok) > 1 and set(tok[1:]) <= set("dimsu"):
                    idx += 1
                    continue
                if tok.startswith("-"):
                    return idx, explicit_vars, unset_vars, True, seen_explicit_vars
                break
            continue
        # [R18-P1-2 + R19-P1-1] Package/environment launchers (`uv`, `conda`, `mamba`, `micromamba`,
        # `poetry`, `pixi`, `pipenv`, `hatch`, `pdm`, `rye`, `srun`, `sudo`, `taskset`) honor external
        # launcher env vars (`UV_WORKING_DIR`, `UV_ENV_FILE`, `UV_CONFIG_FILE`, `CONDA_*`, `POETRY_*`),
        # project configs, and activation hooks that can redirect or run unmodeled code. Fail closed
        # (`wrapper_unsafe=True`) so they never receive `pre-run-proven` / `single-stage`.
        if cmd_base in (
            "uv",
            "conda",
            "mamba",
            "micromamba",
            "poetry",
            "pixi",
            "pipenv",
            "hatch",
            "pdm",
            "rye",
            "srun",
            "sudo",
            "taskset",
        ):
            return idx, explicit_vars, unset_vars, True, seen_explicit_vars
        break
    return idx, explicit_vars, unset_vars, False, seen_explicit_vars


def _stage_has_unsafe_startup_env(
    tokens: list[tuple[str, bool]],
    *,
    has_cd: bool = False,
    inherited_env: dict[str, str] | None = None,
    cwd: Path | None = None,
) -> bool:
    """Return True if explicit or inherited startup settings can execute unmodeled code."""
    env_map = dict(os.environ) if inherited_env is None else inherited_env
    idx, explicit_vars, unset_vars, wrapper_unsafe, seen_explicit_vars = _unwrap_stage_command(
        tokens, inherited_env=env_map
    )
    if wrapper_unsafe:
        return True

    # [R17-P1-1 + R17-P2-1] Check ALL explicit assignments across every wrapper layer (including
    # empty `PATH=`, which resolves executables from cwd, and settings preceding `env -i`/`exec -c`).
    for name, val in seen_explicit_vars:
        if name == "PATH" or (
            val and (name in _EXPLICIT_UNSAFE_STARTUP_ENV_VARS or name.startswith("BASH_FUNC_"))
        ):
            return True

    # [R17-P1-1 + R18-P1-1] An inherited PATH containing an empty component (e.g. `""`, `":/usr/bin"`,
    # `"/usr/bin:"`, `"/usr/bin::/bin"`) or any relative entry (e.g. `.`, `./bin`) searches cwd!
    if "PATH" in env_map and _path_has_cwd_or_relative_entry(env_map["PATH"]):
        return True

    def _active_val(var: str) -> str | None:
        if var in explicit_vars:
            return explicit_vars[var]
        if var in unset_vars:
            return None
        return env_map.get(var)

    def _active(var: str) -> bool:
        return bool(_active_val(var))

    # [R14-P1-1 + R15-P1-1] Evaluate unconditional startup-code / shell-injection env vars
    # directly at the outer launch layer (BEFORE any inner `env -u`/`env -i`/`exec -c`), because
    # the outer shell executing `bash_cmd` already sourced them before inner commands ran!
    for var in _UNCONDITIONAL_STARTUP_ENV_VARS:
        if env_map.get(var) or _active(var):
            return True
    for k in env_map:
        if k.startswith("BASH_FUNC_") and env_map.get(k):
            return True

    if idx >= len(tokens):
        return False
    raw_cmd_tok = tokens[idx][0]
    cmd_word = os.path.basename(raw_cmd_tok)
    shebang_interp, shebang_args, shebang_env, shebang_unsafe, shebang_raw_tok = _read_shebang_interpreter_full(
        raw_cmd_tok, cwd
    )
    if shebang_unsafe:
        return True
    for k, v in shebang_env.items():
        if k == "PATH" or (
            v and (k in _EXPLICIT_UNSAFE_STARTUP_ENV_VARS or k.startswith("BASH_FUNC_"))
        ):
            return True
    effective_interps = {cmd_word}
    if shebang_interp:
        effective_interps.add(shebang_interp)
    cmd_args = [tok for tok, _ in tokens[idx + 1:]]

    # [R15-P1-1] Reject interactive / login / rcfile shell flags (e.g. `bash -i`, `bash -l`,
    # `bash --login`, `bash --rcfile`, `zsh` without `-f`, `sh -l`) on both invocations & shebangs.
    if _shell_args_enable_startup_files(cmd_word, cmd_args):
        return True
    if shebang_interp and _shell_args_enable_startup_files(shebang_interp, shebang_args):
        return True

    # [R21-P1-2 + R22-P1-1 + R22-P1-2] Check Python user site-packages (`usercustomize*`/
    # `sitecustomize*`/`.pth`, resolving relative `HOME` against stage `cwd` and treating
    # `PYTHONNOUSERSITE=0` as enabled) AND invoked virtualenv / prefix `site-packages` (active
    # even under `-s` and `-I`; only disabled by `-S`).
    homes_to_check: list[str] = []
    if env_map.get("HOME"):
        homes_to_check.append(env_map["HOME"])
    for k, v in seen_explicit_vars:
        if k == "HOME" and v and v not in homes_to_check:
            homes_to_check.append(v)
    if shebang_env.get("HOME") and shebang_env["HOME"] not in homes_to_check:
        homes_to_check.append(shebang_env["HOME"])
    check_default_home = (
        ("HOME" in unset_vars)
        or (not homes_to_check)
        or (explicit_vars.get("HOME") == "")
        or (shebang_env.get("HOME") == "")
    )
    no_user_site = _env_disables_python_user_site(_active_val("PYTHONNOUSERSITE"))
    shebang_no_user_site = (
        _env_disables_python_user_site(shebang_env["PYTHONNOUSERSITE"])
        if "PYTHONNOUSERSITE" in shebang_env
        else no_user_site
    )
    active_path_env = _active_val("PATH")
    platlibdir_active = _active("PYTHONPLATLIBDIR")
    if _PYTHON_INTERP_RE.match(cmd_word):
        if _python_user_site_has_startup_code(
            homes_to_check,
            cmd_args,
            no_user_site_env=no_user_site,
            check_default_home=check_default_home,
            cwd=cwd,
        ):
            return True
        u_dirs, u_fail = _collect_python_user_site_dirs(
            homes_to_check,
            cmd_args,
            no_user_site_env=no_user_site,
            check_default_home=check_default_home,
            cwd=cwd,
        )
        if u_fail:
            return True
        if _python_interp_site_has_startup_code(
            raw_cmd_tok,
            cmd_args,
            cwd=cwd,
            path_env=active_path_env,
            user_site_dirs=u_dirs,
            platlibdir_active=platlibdir_active,
        ):
            return True
    if shebang_interp and _PYTHON_INTERP_RE.match(shebang_interp):
        if _python_user_site_has_startup_code(
            homes_to_check,
            shebang_args,
            no_user_site_env=shebang_no_user_site,
            check_default_home=check_default_home,
            cwd=cwd,
        ):
            return True
        su_dirs, su_fail = _collect_python_user_site_dirs(
            homes_to_check,
            shebang_args,
            no_user_site_env=shebang_no_user_site,
            check_default_home=check_default_home,
            cwd=cwd,
        )
        if su_fail:
            return True
        if _python_interp_site_has_startup_code(
            shebang_raw_tok,
            shebang_args,
            cwd=cwd,
            path_env=active_path_env,
            user_site_dirs=su_dirs,
            platlibdir_active=platlibdir_active or bool(shebang_env.get("PYTHONPLATLIBDIR")),
        ):
            return True

    for interp in effective_interps:
        for var in _SHELL_STARTUP_ENV_BY_CMD.get(interp, ()):
            if _active(var):
                return True
        if _PYTHON_INTERP_RE.match(interp):
            for var in _PYTHON_STARTUP_ENV_VARS:
                if _active(var):
                    return True
    # Direct executable scripts whose shebang could not be read: check R/Python/CDPATH/ZDOTDIR
    # conservatively when filename suggests those interpreters.
    low_cmd = cmd_word.lower()
    if low_cmd.endswith(".zsh") and _active("ZDOTDIR"):
        return True
    if low_cmd.endswith(".py"):
        for var in _PYTHON_STARTUP_ENV_VARS:
            if _active(var):
                return True
    if low_cmd.endswith(".r"):
        for var in (
            "R_PROFILE",
            "R_PROFILE_USER",
            "R_ENVIRON",
            "R_ENVIRON_USER",
            "R_DEFAULT_PACKAGES",
            "R_SCRIPT_DEFAULT_PACKAGES",
            "R_TESTS",
            "R_LIBS",
            "R_LIBS_USER",
            "R_LIBS_SITE",
            "R_HOME",
        ):
            if _active(var):
                return True
    if has_cd and (env_map.get("CDPATH") or _active("CDPATH")):
        return True
    return False


def _is_simple_non_eval_stage(
    stage: str, *, has_cd: bool = False, cwd: Path | None = None
) -> bool:
    """Return True iff ``stage`` tokenizes to a non-empty simple command (not eval / shell -c / startup injection)."""
    tokens = _tokenize_isolation_stage(stage)
    if not tokens:
        return False
    if _stage_has_unsafe_startup_env(tokens, has_cd=has_cd, cwd=cwd):
        return False
    idx, _exp, _unset, wrapper_unsafe, _seen = _unwrap_stage_command(
        tokens, inherited_env=dict(os.environ)
    )
    if wrapper_unsafe or idx >= len(tokens):
        return False
    cmd_word = os.path.basename(tokens[idx][0])
    if cmd_word == "eval":
        return False
    if cmd_word in _ISOLATION_SHELL_BINARIES:
        for arg, _ in tokens[idx + 1:]:
            if arg == "--":
                break
            if arg.startswith("-") and not arg.startswith("--") and "c" in arg[1:]:
                return False
    return True


def _has_unquoted_glob_or_tilde(text: str, *, stop_at_stage_end: bool = False) -> bool:
    """Return True if ``text`` contains an unquoted shell glob (``*``, ``?``, ``[``),
    tilde/zsh-equals expansion, or live ``$`` shell parameter/command expansion."""
    n = len(text)
    i = 0
    quote: str | None = None
    at_word_start = True
    word_has_content = False
    after_tilde_delim = True
    while i < n:
        c = text[i]
        if quote is None:
            if stop_at_stage_end and c in ("\n", "\r", ";", "|", "&"):
                return False
            if c in (" ", "\t"):
                at_word_start = True
                word_has_content = False
                after_tilde_delim = True
                i += 1
                continue
            if c == "\\":
                if i + 1 >= n:
                    return True
                at_word_start = False
                word_has_content = True
                after_tilde_delim = False
                i += 2
                continue
            if c in ("'", '"'):
                quote = c
                at_word_start = False
                i += 1
                continue
            if c == "#" and at_word_start:
                return False
            if c == "$":
                if i + 1 < n and text[i + 1] == "'":
                    quote = "$'"
                    at_word_start = False
                    i += 2
                    continue
                return True
            if c in ("*", "?", "[", "]", "`", "^", "!"):
                return True
            if c == "=" and not word_has_content:
                return True
            if c == "~" and (after_tilde_delim or not word_has_content):
                return True
            at_word_start = False
            word_has_content = True
            after_tilde_delim = c in ("=", ":")
            i += 1
        elif quote == "'":
            if c == "'":
                quote = None
            else:
                word_has_content = True
                after_tilde_delim = False
            i += 1
        elif quote == "$'":
            if c == "\\":
                word_has_content = True
                after_tilde_delim = False
                i += 2
                continue
            if c == "'":
                quote = None
            else:
                word_has_content = True
                after_tilde_delim = False
            i += 1
        else:  # double quotes
            if c == "\\":
                word_has_content = True
                after_tilde_delim = False
                i += 2
                continue
            if c == '"':
                quote = None
                i += 1
                continue
            if c == "`" or c == "$":
                return True
            word_has_content = True
            after_tilde_delim = False
            i += 1
    return False


def _split_stage_spans(bash_cmd: str) -> list[tuple[int, int]]:
    """Single-pass O(N) scan returning sorted non-overlapping ``(start, end)`` spans per shell stage."""
    spans: list[tuple[int, int]] = []
    n = len(bash_cmd)
    i = 0
    quote: str | None = None
    at_word_start = True
    stage_start = 0
    while i < n:
        c = bash_cmd[i]
        if quote is None:
            if c in (" ", "\t"):
                at_word_start = True
                i += 1
                continue
            if c == "\\":
                at_word_start = False
                i += 2
                continue
            if c in ("'", '"'):
                quote = c
                at_word_start = False
                i += 1
                continue
            if c == "$" and i + 1 < n and bash_cmd[i + 1] == "'":
                quote = "$'"
                at_word_start = False
                i += 2
                continue
            if c == "#" and at_word_start:
                spans.append((stage_start, i))
                while i < n and bash_cmd[i] not in ("\n", "\r"):
                    i += 1
                if i < n:
                    i += 1
                stage_start = i
                at_word_start = True
                continue
            if c in ("\n", "\r", ";", "|", "&"):
                spans.append((stage_start, i))
                sep_end = i + 2 if (c in ("|", "&") and i + 1 < n and bash_cmd[i + 1] == c) else i + 1
                stage_start = sep_end
                at_word_start = True
                i = sep_end
                continue
            at_word_start = False
            i += 1
        elif quote == "'":
            if c == "'":
                quote = None
            i += 1
        elif quote == "$'":
            if c == "\\":
                i += 2
                continue
            if c == "'":
                quote = None
            i += 1
        else:
            if c == "\\":
                i += 2
                continue
            if c == '"':
                quote = None
            i += 1
    if stage_start <= n:
        spans.append((stage_start, n))
    return spans


def _classify_call_isolation(
    raw_cmd: str | None,
    *,
    stage_count: int,
    dropped: int,
    cwd: Path | None = None,
    root: str | None = None,
) -> str:
    """Classify whether raw unredacted ``raw_cmd`` is a single isolated script call.

    Returns ``"single-stage"`` ONLY when ``stage_count == 1``, ``dropped == 0``,
    and ``raw_cmd`` contains zero shell control operators, redirections,
    command/process substitutions, subshells, unquoted pathname/tilde expansions,
    or newlines outside single quotes (also rejecting ``$(``, backticks, and
    bash-5.3 ``${ `` inside double quotes), allowing at most a plain
    ``cd [-P|-L] [--] <target> && <simple command>``.
    Otherwise returns ``"unisolated"``.
    """
    if stage_count != 1 or dropped != 0:
        return "unisolated"
    if not isinstance(raw_cmd, str) or not raw_cmd.strip() or "\x00" in raw_cmd:
        return "unisolated"

    n = len(raw_cmd)
    i = 0
    quote: str | None = None
    at_word_start = True
    word_has_content = False
    after_tilde_delim = True
    stage_start = 0
    stages: list[str] = []
    ended_by_comment = False

    while i < n:
        c = raw_cmd[i]
        if quote is None:
            if c in ("\n", "\r"):
                return "unisolated"
            if c in (" ", "\t"):
                at_word_start = True
                word_has_content = False
                after_tilde_delim = True
                i += 1
                continue
            if c == "\\":
                if i + 1 >= n or raw_cmd[i + 1] in ("\n", "\r"):
                    return "unisolated"
                at_word_start = False
                word_has_content = True
                after_tilde_delim = False
                i += 2
                continue
            if c in ("'", '"'):
                quote = c
                at_word_start = False
                i += 1
                continue
            if c == "#" and at_word_start:
                if "\n" in raw_cmd[i:] or "\r" in raw_cmd[i:]:
                    return "unisolated"
                stages.append(raw_cmd[stage_start:i])
                ended_by_comment = True
                break
            if c in ("<", ">", "`", "(", ")", "{", "}", "|", ";", "*", "?", "[", "]", "^", "!"):
                return "unisolated"
            if c == "=" and not word_has_content:
                return "unisolated"
            if c == "~" and (after_tilde_delim or not word_has_content):
                return "unisolated"
            if c == "$":
                if i + 1 < n and raw_cmd[i + 1] == "'":
                    quote = "$'"
                    at_word_start = False
                    i += 2
                    continue
                return "unisolated"
            if c == "&":
                if i + 1 < n and raw_cmd[i + 1] == "&":
                    if i + 2 < n and raw_cmd[i + 2] == "&":
                        return "unisolated"
                    stages.append(raw_cmd[stage_start:i])
                    i += 2
                    stage_start = i
                    at_word_start = True
                    word_has_content = False
                    after_tilde_delim = True
                    continue
                return "unisolated"
            at_word_start = False
            word_has_content = True
            after_tilde_delim = c in ("=", ":")
            i += 1
        elif quote == "'":
            if c == "'":
                quote = None
            else:
                word_has_content = True
                after_tilde_delim = False
            i += 1
        elif quote == "$'":
            if c == "\\":
                if i + 1 >= n:
                    return "unisolated"
                word_has_content = True
                after_tilde_delim = False
                i += 2
                continue
            if c == "'":
                quote = None
            else:
                word_has_content = True
                after_tilde_delim = False
            i += 1
        else:  # double quotes
            if c in ("\n", "\r"):
                return "unisolated"
            if c == "\\":
                if i + 1 >= n or raw_cmd[i + 1] in ("\n", "\r"):
                    return "unisolated"
                word_has_content = True
                after_tilde_delim = False
                i += 2
                continue
            if c == '"':
                quote = None
                i += 1
                continue
            if c == "`" or c == "$":
                return "unisolated"
            word_has_content = True
            after_tilde_delim = False
            i += 1

    if quote is not None:
        return "unisolated"
    if not ended_by_comment:
        stages.append(raw_cmd[stage_start:])

    if len(stages) == 1:
        return (
            "single-stage"
            if _is_simple_non_eval_stage(stages[0], has_cd=False, cwd=cwd)
            else "unisolated"
        )
    if len(stages) == 2:
        is_cd, is_phys, cd_target = _parse_cd_isolation_stage(stages[0])
        if is_cd and cd_target is not None:
            if is_phys or ".." in Path(cd_target).parts:
                return "unisolated"
            cd_cwd = cwd
            if cwd is not None and root is not None:
                if not _cd_target_is_proof_safe(is_phys, cd_target, cwd, os.path.realpath(root)):
                    return "unisolated"
                cd_cwd = (
                    Path(cd_target)
                    if os.path.isabs(cd_target)
                    else Path(os.path.abspath(cwd / cd_target))
                )
            if _is_simple_non_eval_stage(stages[1], has_cd=True, cwd=cd_cwd):
                return "single-stage"
    return "unisolated"


def _stamp_v2(
    record: dict,
    args: argparse.Namespace,
    cwd: Path,
    *,
    stage_count: int | None = None,
    dropped: int = 0,
) -> dict:
    """Identity and frame every v2 lineage record carries.

    `event_id` is minted here unless the builder already set one (data
    commands do). `host_session_id` falls back to the observation's, which
    the observer took from the same payload. `ts_ns` orders records within
    a second; the observation's journal sequence orders writes without any
    clock.
    """
    record.setdefault("event_id", uuid.uuid4().hex)
    observation = getattr(args, "observation", None) or {}
    record["host"] = getattr(args, "host", None) or record.get("host")
    record["host_session_id"] = (
        getattr(args, "host_session_id", None)
        or observation.get("host_session_id")
        or record.get("host_session_id")
    )
    record["ts_ns"] = time.time_ns()
    root = _record_root(args, cwd)
    record["repo_root"] = root
    for key in ("inputs", "outputs"):
        for file_rec in record.get(key) or []:
            if isinstance(file_rec, dict):
                _stamp_file_frame(file_rec, root)
                _stamp_hash_origin(file_rec, is_input=key == "inputs")
    step = record.get("step") if isinstance(record.get("step"), dict) else None
    for config in (step or {}).get("config_files") or []:
        if isinstance(config, dict) and isinstance(config.get("path"), str):
            _stamp_file_frame(config, root)
            if config.get("sha256") is not None:
                _stamp_hash_origin(config, is_input=True)
                if config.get("pre_run_proven") is False:
                    # Changed (or unprovable) across the call: the digest is
                    # of the file afterwards, not what the step read.
                    config["effective"] = "unknown"
    if (
        isinstance(record.get("script_sha256"), str)
        and record["script_sha256"]
        and "script_sha256_origin" not in record
    ):
        record["script_sha256_origin"] = "hook-post"
    is_analysis_event = (
        record.get("kind") not in ("data_command", "skip")
        and (
            (isinstance(record.get("script"), str) and bool(record["script"]))
            or (isinstance(record.get("script_sha256"), str) and bool(record["script_sha256"]))
        )
    )
    unresolved_script_id = bool(record.pop("_script_identity_unresolved", False))
    if is_analysis_event and "call_isolation" not in record:
        if unresolved_script_id:
            record["call_isolation"] = "unisolated"
        else:
            raw_cmd = getattr(args, "recorded_bash_cmd", None)
            if raw_cmd is None:
                raw_cmd = getattr(args, "bash_cmd", None)
            if raw_cmd is None:
                raw_cmd = record.get("bash_cmd")
            eff_stage_count = 1 if stage_count is None else stage_count
            eff_dropped = dropped or (
                record.get("stages_not_recorded")
                if isinstance(record.get("stages_not_recorded"), int)
                else 0
            )
            record["call_isolation"] = _classify_call_isolation(
                raw_cmd,
                stage_count=eff_stage_count,
                dropped=eff_dropped,
                cwd=cwd,
                root=root,
            )
    return record


def _stamp_hash_origin(record: dict, *, is_input: bool) -> None:
    """Say how a recorded hash was taken, so no reader overstates it.

    - `pre-run-proven`: the bytes at the path matched the Pre snapshot (an
      input the observer proved unchanged across the call).
    - `hashed-at-post`: the observer's stable protocol hash, taken at Post,
      without a pre-run proof.
    - `hook-post`: the hook's plain digest at Post, with no stability or
      timing guarantee (outputs, and inputs no proof was attempted for,
      which 0.9.7 labelled `hash_status: hashed-at-post`).
    """
    if record.get("sha256") is None:
        return
    if is_input and record.get("pre_run_proven") is True:
        record["hash_origin"] = "pre-run-proven"
    elif is_input and record.get("hash_status") not in (None, "hashed-at-post"):
        record["hash_origin"] = "hashed-at-post"
    else:
        record["hash_origin"] = "hook-post"


def write_events(lines: list[str], append_to: Path | None) -> None:
    """Emit NDJSON lines. With --append-to, append under fcntl.flock(LOCK_EX)
    so parallel-tool invocations can't interleave large lines."""
    if not lines:
        return
    payload = "".join(lines)
    if append_to is None:
        sys.stdout.write(payload)
        return
    append_to.parent.mkdir(parents=True, exist_ok=True)
    with append_to.open("ab") as f:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        try:
            f.write(payload.encode("utf-8"))
            f.flush()
        finally:
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)


def _append_with_stable_lock(path: Path, line: str) -> None:
    """Append under `<path>.lock`, the lock Stop takes before it rewrites
    the shared file by atomic replacement; never through a symlink."""
    # Non-blocking opens and a regular-file check on each descriptor: a FIFO
    # in place of either file must fail (exit 70, a recorded gap), not hang.
    flags = os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CREAT
    lock_fd = os.open(f"{path}.lock", os.O_RDWR | flags, 0o644)
    try:
        if not stat.S_ISREG(os.fstat(lock_fd).st_mode):
            raise OSError("shared lock is not a regular file")
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | flags, 0o644)
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            raise OSError("shared file is not a regular file")
        with os.fdopen(fd, "ab") as handle:
            handle.write(line.encode("ascii"))
            handle.flush()
    finally:
        os.close(lock_fd)


def _record_unowned_data_command(
    args: argparse.Namespace, cwd: Path, analysis_named: bool | None = None
) -> None:
    """Keep a data_command for a host session that has no transaction.

    It waits in the shared file until that session's next Stop. A record
    that cannot be built becomes a skip there instead, so the gap is still
    reported; a record that cannot be written at all exits 70, a gap the
    tracker records.
    """
    keys = {"host": args.host, "host_session_id": args.host_session_id}
    try:
        event = build_data_command_event(args, cwd, analysis_named)
    except Exception as exc:  # noqa: BLE001 - recorded as a gap below
        event = {
            "ts": args.ts,
            "kind": "skip",
            "skip_id": uuid.uuid4().hex,
            "skip_reason": "data-command-failed",
            "detail": type(exc).__name__,
            "bash_cmd": getattr(args, "recorded_bash_cmd", args.bash_cmd),
            "agent_id": args.agent_id or None,
            "agent_type": args.agent_type or None,
            "bash_exit": args.bash_exit,
        }
    if event is None:
        return
    event.update(keys)
    if event.get("kind") == "data_command":
        step = data_command_step(args.bash_cmd, event.get("named_paths"))
        if step is not None:
            event["step"] = step
        _withhold_launch_outputs(event, args)
        _stamp_v2(event, args, cwd)
    else:
        event["ts_ns"] = time.time_ns()
    # A failed append propagates: the guarded main exits 70, which the
    # tracker records as a `detector-failed` gap rather than silence.
    _append_with_stable_lock(args.data_command_to, json.dumps(event) + "\n")


_OBSERVATION_STATUSES = frozenset({"no-known-overlap", "overlap", "background", "unavailable"})


def _is_background_launch(args: argparse.Namespace) -> bool:
    """The host says the hook ran when a background job started
    (`--background-launch`: `run_in_background`, or a `backgroundTaskId`).
    The observer's `background` status is not enough on its own: in
    `python3 fit.py && nohup true` the script ran to completion first."""
    return bool(getattr(args, "background_launch", False))


def _withhold_launch_outputs(record: dict, args: argparse.Namespace) -> None:
    """At a background launch nothing has been written yet: no output is
    recorded at all, not even as a bare path (a predicted name would reach
    the Stop archive outside the commit allowlist). The command text keeps
    its mentions, which the allowlist does govern."""
    if not _is_background_launch(args) or not record.get("outputs"):
        return
    record["outputs"] = []
    record.setdefault("lineage_warnings", []).append(
        "Background launch: the job had not finished when this was recorded, "
        "so no output is listed.")


def _parse_observation(raw: str | None) -> dict | None:
    """The observer's one-line summary, reduced to typed known fields.

    A summary that does not parse still says an observation was attempted:
    it becomes `unavailable` with a reason, never silently nothing.
    """
    if raw is None:
        return None
    try:
        value = json.loads(raw)
    except ValueError:
        value = None
    if not isinstance(value, dict):
        return {"status": "unavailable", "reason": "observation-summary-unreadable"}
    status = value.get("status")
    observation = {
        "observation_id": value.get("observation_id")
        if isinstance(value.get("observation_id"), str) else None,
        "host_session_id": value.get("host_session_id")
        if isinstance(value.get("host_session_id"), str) else None,
        "status": status if status in _OBSERVATION_STATUSES else "unavailable",
        "reason": value.get("reason") if isinstance(value.get("reason"), str) else None,
        "changed": value.get("changed") is True,
    }
    for key in ("pre_snapshot", "state_dir"):
        if isinstance(value.get(key), str) and "\0" not in value[key]:
            observation[key] = value[key]
    return observation


def _observation_fields(args: argparse.Namespace) -> dict:
    """The fields every lineage record carries about its call's observation.

    Absent (no PreToolUse support, an older install) is null, which readers
    must treat as "not observed", never as "nothing changed".
    """
    observation = getattr(args, "observation", None)
    outcome = getattr(args, "outcome", None)
    if not observation:
        fields = {"observation_id": None, "observation_status": None,
                  "observation_session": None}
        if outcome:
            fields["tool_outcome"] = outcome
        return fields
    fields = {
        "observation_id": observation.get("observation_id"),
        "observation_status": observation.get("status"),
        "observation_session": observation.get("host_session_id"),
    }
    if observation.get("reason"):
        fields["observation_reason"] = observation["reason"]
    if outcome:
        # "failure" with a null bash_exit: the host reported a failed call
        # (interrupt, timeout) without an exit code.
        fields["tool_outcome"] = outcome
    return fields


def _discard_retired_snapshot_path(snapshot: str | None, state_dir: str | None) -> bool:
    """Safely delete a retired `.done` Pre snapshot under `<state_dir>/io/pre/`.

    Refuses any path that is not a `.done` regular file at
    `<state_dir>/io/pre/<host>/<session>/<call>.done`, or that traverses `..`
    or a symlink in `state_dir` or any directory component from `<state_dir>/io`
    downward. Uses `dir_fd` with `O_NOFOLLOW` to avoid path-swap TOCTOU.
    """
    if (
        not isinstance(snapshot, str)
        or not snapshot
        or "\0" in snapshot
        or not snapshot.endswith(".done")
        or not isinstance(state_dir, str)
        or not state_dir
        or "\0" in state_dir
    ):
        return False
    snap_path = Path(snapshot)
    state_path = Path(state_dir)
    if ".." in snap_path.parts or ".." in state_path.parts:
        return False
    if not snap_path.name.endswith(".done") or snap_path.name == ".done":
        return False
    io_root = state_path / "io"
    pre_root = io_root / "pre"
    try:
        rel_pre = snap_path.parent.relative_to(pre_root)
    except ValueError:
        return False
    if len(rel_pre.parts) != 2 or any(part in ("", ".", "..") for part in rel_pre.parts):
        return False
    scripts_dir = str(Path(__file__).resolve().parent)
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import io_observer

    if not io_observer._io_dir_chain_safe(io_root, snap_path.parent):
        return False
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    dfd: int | None = None
    try:
        dfd = os.open(state_path, dir_flags)
        for part in ("io", "pre", *rel_pre.parts):
            nxt = os.open(part, dir_flags, dir_fd=dfd)
            os.close(dfd)
            dfd = nxt
        info = os.stat(snap_path.name, dir_fd=dfd, follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode):
            return False
        os.unlink(snap_path.name, dir_fd=dfd)
        return True
    except OSError:
        return False
    finally:
        if dfd is not None:
            with contextlib.suppress(OSError):
                os.close(dfd)


def _discard_retired_snapshot(args: argparse.Namespace) -> None:
    """Delete the call's retired Pre snapshot when nothing will prove
    inputs against it (its observation is already published)."""
    observation = getattr(args, "observation", None)
    if not isinstance(observation, dict):
        return
    _discard_retired_snapshot_path(
        observation.get("pre_snapshot"),
        observation.get("state_dir"),
    )


def _label_sources(records: list[dict], source: str) -> list[dict]:
    for record in records:
        record.setdefault("source", source)
    return records


def _apply_input_proofs(events: list[dict], args: argparse.Namespace, cwd: Path) -> None:
    """Prove each inferred input's pre-run content against the call's
    retired Pre snapshot, where the observer left one."""
    observation = getattr(args, "observation", None) or {}
    snapshot = observation.get("pre_snapshot")
    state_dir = observation.get("state_dir")
    if not snapshot or not state_dir:
        return
    try:
        root_text = _record_root(args, cwd)
        if root_text is None:
            return
        root = Path(root_text)

        def proved_records(event: dict) -> list[dict]:
            # Inputs, and the config files a step named: a config replaced
            # during the call must not pass as the settings the step read.
            step = event.get("step") if isinstance(event.get("step"), dict) else {}
            configs = [c for c in step.get("config_files") or []
                       if isinstance(c, dict) and c.get("sha256") is not None]
            return [*event.get("inputs", []), *configs]

        # The config budget was spent in build_step: reuse each config digest
        # whose file still has the identity it was read with, so the proof pass
        # reads no config bytes again. A config that changed since is unstable
        # and is not proved (proving it would mean reading it a second time).
        reused: dict[tuple[int, int, int, int, int], str] = {}
        for event in events:
            step = event.get("step") if isinstance(event.get("step"), dict) else {}
            for config in step.get("config_files") or []:
                if not isinstance(config, dict) or config.get("sha256") is None:
                    continue
                known = _HASHED_CONFIGS.get(config.get("path"))
                if known is None or known[1] != config["sha256"]:
                    continue  # not a digest this process took: proved as before
                try:
                    st = os.stat(config["path"], follow_symlinks=False)
                    ident = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
                except (OSError, ValueError):
                    ident = None
                if ident != known[0]:
                    config.update(sha256=None, hash_status="unstable", pre_run_proven=False,
                                  proof_reason="changed-after-hash")
                    config.pop("hash_origin", None)
                    continue
                reused[ident] = known[1]

        scripts_dir = str(Path(__file__).resolve().parent)
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        import io_observer

        root_real = os.path.realpath(root)

        def script_proof_path(event: dict) -> str | None:
            raw_word = event.get("_raw_script_word")
            raw_uncollapsed = event.get("_raw_script_uncollapsed")
            has_unquoted_glob = bool(event.get("_script_has_unquoted_glob"))
            if event.get("_script_identity_unresolved"):
                return None
            raw = event.get("script")
            sha = event.get("script_sha256")
            if (
                not isinstance(raw, str)
                or not raw
                or not isinstance(sha, str)
                or not sha
                or event.get("script_sha256_of") == "sanitized"
            ):
                return None
            if has_unquoted_glob:
                event["_script_identity_unresolved"] = True
                return None
            # Reject lexically-collapsed `..` or symlink-traversing raw script operands:
            # `symlink_dir/../other.py` collapses differently in abspath vs OS resolution.
            if isinstance(raw_word, str) and ".." in Path(raw_word).parts:
                event["_script_identity_unresolved"] = True
                return None
            if isinstance(raw_uncollapsed, str):
                uncol_rel, uncol_reason = io_observer.repo_relative_unfollowed(raw_uncollapsed, root_real)
                if uncol_rel is None:
                    if uncol_reason in ("parent-traversal", "symlinked-path"):
                        event["_script_identity_unresolved"] = True
                    return None
            sp = raw if os.path.isabs(raw) else str(cwd / raw)
            sp_rel, sp_reason = io_observer.repo_relative_unfollowed(sp, root_real)
            if sp_rel is None:
                if sp_reason in ("parent-traversal", "symlinked-path"):
                    event["_script_identity_unresolved"] = True
                return None
            return sp

        paths = [r["path"] for e in events for r in proved_records(e) if r.get("path")]
        script_paths_by_idx: dict[int, str] = {}
        for idx, e in enumerate(events):
            sp = script_proof_path(e)
            e.pop("_raw_script_word", None)
            e.pop("_raw_script_uncollapsed", None)
            e.pop("_script_has_unquoted_glob", None)
            if sp:
                script_paths_by_idx[idx] = sp
                paths.append(sp)
        paths = list(dict.fromkeys(paths))
        if not paths:
            return

        # Configs hashed this call are offered by identity, so the proof pass
        # reads none of them again (one config budget, not two).
        seeded = {":".join(str(part) for part in ident): digest
                  for ident, digest in (reused or {}).items()}
        proofs = io_observer.prove_inputs(Path(state_dir), Path(snapshot), root, paths,
                                          known_digests=seeded)
        for idx, event in enumerate(events):
            for record in proved_records(event):
                proof = proofs.get(record.get("path"))
                if not proof:
                    continue
                record["pre_run_proven"] = proof["pre_run_proven"]
                if proof.get("reason"):
                    record["proof_reason"] = proof["reason"]
                if proof.get("hash_status"):
                    # The protocol's result replaces the unchecked digest,
                    # including when it is null (unstable, pending): a digest
                    # the protocol could not stand behind is not kept.
                    record["hash_status"] = proof["hash_status"]
                    record["sha256"] = proof.get("sha256")
                    if "size_bytes" in proof:
                        record["size_bytes"] = proof["size_bytes"]
                elif record.get("sha256"):
                    # No protocol hash was attempted (outside the watched scope,
                    # a symlinked path): the digest is of the content at Post.
                    record["hash_status"] = "hashed-at-post"
            sp = script_paths_by_idx.get(idx)
            if sp:
                sproof = proofs.get(sp)
                if (
                    sproof
                    and sproof.get("pre_run_proven") is True
                    and isinstance(sproof.get("sha256"), str)
                    and sproof["sha256"] == event.get("script_sha256")
                ):
                    event["script_sha256_origin"] = "pre-run-proven"
    finally:
        _discard_retired_snapshot_path(snapshot, state_dir)


def _in_command_order(
    detections: list[Any], invocations: list[dict[str, Any]]
) -> tuple[list[Any], list[dict[str, Any] | None]]:
    """Detections, each with its invocation, sorted by shell offset. A
    detection without a known offset keeps its place relative to the others
    without one, after every positioned stage."""
    paired = [(d, invocations[i] if i < len(invocations) else None)
              for i, d in enumerate(detections)]
    order = sorted(range(len(paired)), key=lambda i: (
        (paired[i][1] or {}).get("offset") is None,
        (paired[i][1] or {}).get("offset") or 0,
        i))
    return [paired[i][0] for i in order], [paired[i][1] for i in order]


SESSION_LOG_COMMAND_CHARS = 120


def _label_repo_root(cwd: Path) -> Path | None:
    """The repository the run happened in: the nearest ancestor of ``cwd``
    holding `.git` (a directory, or a worktree's file)."""
    try:
        cur = Path(os.path.realpath(cwd))
    except (OSError, ValueError):
        return None
    for candidate in (cur, *cur.parents):
        if os.path.lexists(candidate / ".git"):
            return candidate
    return None


def session_log_label(
    detections: list[tuple[Path | UnresolvedScript | None, str | None, Path | None]],
    cwd: Path,
    invocations: list[dict[str, Any]] | None = None,
) -> str:
    """The run's label for the committed session log.

    Only what is verified and safe to commit: the repo-relative path of each
    detected script that exists as a regular file inside the repository the
    run happened in. Arguments are never kept (a subject ID or a site number
    is a value like any other), and neither is a script outside the
    repository or one that does not exist (a mistyped absolute path names
    the user's directories). The label is ASCII, one line, without backticks,
    and at most SESSION_LOG_COMMAND_CHARS long, so it can neither break the
    Markdown heading it sits in nor depend on the output encoding.
    """
    root = _label_repo_root(cwd)
    labels: list[str] = []
    if root is not None:
        for idx, (path, _inline, _cwd) in enumerate(detections):
            if not isinstance(path, Path):
                continue
            inv = invocations[idx] if invocations and idx < len(invocations) else None
            check_path = (
                inv.get("uncollapsed_path")
                if inv and isinstance(inv.get("uncollapsed_path"), Path)
                else path
            )
            try:
                st = check_path.stat()
                if not stat.S_ISREG(st.st_mode):
                    continue
                real = Path(os.path.realpath(check_path))
                rel = real.relative_to(root).as_posix()
            except (OSError, ValueError):
                continue
            if rel and rel not in labels:
                labels.append(rel)
    line = ", ".join(labels)
    line = "".join(ch if " " <= ch <= "~" and ch != "`" else "?" for ch in line)
    if len(line) > SESSION_LOG_COMMAND_CHARS:
        line = line[: SESSION_LOG_COMMAND_CHARS - 3].rstrip() + "..."
    return line or "analysis command"


_PYTHON_INTERP_BASE_RX = re.compile(r"^python(?:\d+(?:\.\d+)*(?:[td]{1,2})?)?$")
_SIMPLE_ASSIGN_RAW_RX = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_PY_NOARG_FLAGS = frozenset({"-B", "-E", "-I", "-O", "-OO", "-P", "-S", "-b", "-bb", "-d", "-i", "-q", "-s", "-u", "-v"})
_PY_ARG_FLAGS = frozenset({"-W", "-X"})
_COMPOUND_OPEN_WORDS = frozenset({"{", "if", "for", "while", "until", "case"})
_COMPOUND_CLOSE_WORDS = frozenset({"}", "fi", "done", "esac"})


def _decode_dvc_export_word(val: str, kind: str, raw: str) -> str:
    """Return the decoded string for a shell word from ``shell_ast.scan_shell_tokens``,
    also decoding simple ANSI-C ``$'...'`` escapes when present."""
    if kind == "literal":
        return val
    if raw.startswith("$'") and raw.endswith("'") and len(raw) >= 3:
        inner = raw[2:-1]
        out: list[str] = []
        i = 0
        n = len(inner)
        simple = {"\\": "\\", "'": "'", '"': '"', "a": "\a", "b": "\b", "e": "\x1b",
                  "E": "\x1b", "f": "\f", "n": "\n", "r": "\r", "t": "\t", "v": "\v"}
        while i < n:
            if inner[i] == "\\" and i + 1 < n:
                nxt = inner[i + 1]
                if nxt in simple:
                    out.append(simple[nxt])
                    i += 2
                    continue
                if nxt == "x" and i + 3 < n and all(c in "0123456789abcdefABCDEF" for c in inner[i + 2 : i + 4]):
                    out.append(chr(int(inner[i + 2 : i + 4], 16)))
                    i += 4
                    continue
            out.append(inner[i])
            i += 1
        return "".join(out)
    return val


def _unwrap_stmt_prefix(
    words: list[tuple[str, str, str]],
) -> list[tuple[str, str, str]]:
    """Strip leading env assignments and transparent runners (env/exec/command/time/uv run/poetry run/conda run)."""
    idx = 0
    n = len(words)
    while idx < n:
        val, kind, raw = words[idx]
        if kind != "argv_pass" and _SIMPLE_ASSIGN_RAW_RX.match(raw):
            idx += 1
            continue
        if kind != "literal":
            break
        base = os.path.basename(val)
        if base in ("exec", "command", "time", "nohup", "noglob", "builtin"):
            idx += 1
            while idx < n and words[idx][1] == "literal" and words[idx][0].startswith("-"):
                if words[idx][0] == "--":
                    idx += 1
                    break
                idx += 1
            continue
        if base == "env":
            idx += 1
            while idx < n:
                wval, wkind, wraw = words[idx]
                if wkind != "argv_pass" and _SIMPLE_ASSIGN_RAW_RX.match(wraw):
                    idx += 1
                elif wkind == "literal" and wval == "--":
                    idx += 1
                    break
                elif wkind == "literal" and wval in ("-u", "-C", "-S"):
                    idx += 2
                elif wkind == "literal" and wval.startswith("-"):
                    idx += 1
                else:
                    break
            continue
        if base == "nice":
            idx += 1
            if idx < n and words[idx][1] == "literal" and words[idx][0] == "-n":
                idx += 2
            elif idx < n and words[idx][1] == "literal" and words[idx][0].startswith("-"):
                idx += 1
            continue
        if base in ("uv", "poetry", "conda", "mamba", "micromamba") and idx + 1 < n:
            if words[idx + 1][1] == "literal" and words[idx + 1][0] == "run":
                idx += 2
                while idx < n and words[idx][1] == "literal" and words[idx][0].startswith("-"):
                    flag = words[idx][0]
                    if flag == "--":
                        idx += 1
                        break
                    if flag in ("-n", "--name", "-p", "--prefix", "--project", "--directory",
                                "--python", "--with", "--group", "--extra", "-C", "--cwd"):
                        idx += 2
                    else:
                        idx += 1
                continue
        break
    return words[idx:]


def _is_workspace_dvc_run_stmt(words: list[tuple[str, str, str]]) -> bool:
    """True when a parsed simple command runs DVC in the workspace (not --temp/--run-all/--queue/--dry)."""
    cmd = _unwrap_stmt_prefix(words)
    if not cmd:
        return False
    head_val = _decode_dvc_export_word(*cmd[0])
    head_base = os.path.basename(head_val)
    if head_base == "dvc":
        dvc_args = [_decode_dvc_export_word(*w) for w in cmd[1:]]
    elif _PYTHON_INTERP_BASE_RX.fullmatch(head_base):
        rest = cmd[1:]
        i = 0
        while i < len(rest) and rest[i][1] == "literal":
            tok = rest[i][0]
            if tok in _PY_NOARG_FLAGS:
                i += 1
            elif tok in _PY_ARG_FLAGS and i + 1 < len(rest):
                i += 2
            else:
                break
        if (
            i + 1 < len(rest)
            and rest[i][1] == "literal"
            and rest[i][0] == "-m"
            and rest[i + 1][1] == "literal"
            and rest[i + 1][0] == "dvc"
        ):
            dvc_args = [_decode_dvc_export_word(*w) for w in rest[i + 2 :]]
        else:
            return False
    else:
        return False

    top = _dvc_parse(dvc_args, _DVC_GLOBAL_LONG, _DVC_GLOBAL_SHORT, stop_at_positional=True)
    if top is None:
        return False
    after_top = dvc_args[top.index :]
    subcmd = after_top[:1]
    level: _DvcLevel | None = None
    if subcmd == ["repro"]:
        level = _dvc_parse(after_top[1:], _DVC_REPRO_LONG, _DVC_REPRO_SHORT, stop_at_positional=False)
    elif subcmd in (["exp"], ["experiments"], ["stage"]):
        group = _dvc_parse(after_top[1:], _DVC_GROUP_LONG, _DVC_GROUP_SHORT, stop_at_positional=True)
        if group is None:
            return False
        sub = after_top[1 + group.index :]
        if subcmd != ["stage"] and sub[:1] == ["run"]:
            level = _dvc_parse(sub[1:], _DVC_EXP_RUN_LONG, _DVC_EXP_RUN_SHORT, stop_at_positional=False)
        elif subcmd == ["stage"] and sub[:1] == ["add"]:
            level = _dvc_parse(
                sub[1:], _DVC_STAGE_ADD_LONG, _DVC_STAGE_ADD_SHORT,
                stop_at_positional=True, strict=False,
            )
            if level is None or "--run" not in level.options:
                return False
    if level is None:
        return False
    return not bool(set(level.options) & {"--dry", "--temp", "--run-all", "--queue"})


def _is_dvc_export_stmt(words: list[tuple[str, str, str]]) -> bool:
    """True when a parsed simple command invokes ``export_declared_steps`` for ``dvc``
    (directly or via ``helper.py`` / ``mycelium_helper.py``), without ``--help``."""
    cmd = _unwrap_stmt_prefix(words)
    if len(cmd) < 3:
        return False
    head_base = os.path.basename(_decode_dvc_export_word(*cmd[0]))
    if not _PYTHON_INTERP_BASE_RX.fullmatch(head_base):
        return False
    idx = 1
    while idx < len(cmd) and cmd[idx][1] == "literal":
        tok = cmd[idx][0]
        if tok in _PY_NOARG_FLAGS:
            idx += 1
        elif tok in _PY_ARG_FLAGS and idx + 1 < len(cmd):
            idx += 2
        else:
            break
    if idx >= len(cmd):
        return False
    script_str = _decode_dvc_export_word(*cmd[idx])
    script_base = os.path.basename(script_str)
    if script_base == "export_declared_steps.py":
        rest = cmd[idx + 1 :]
    elif script_base in ("helper.py", "mycelium_helper.py"):
        if idx + 1 >= len(cmd):
            return False
        helper_word = cmd[idx + 1]
        if helper_word[1] != "literal" and not (
            helper_word[2].startswith("$'") and helper_word[2].endswith("'")
        ):
            return False
        scripts_dir = str(Path(__file__).resolve().parent)
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        import mycelium_helper as _mh

        helper_tok = _decode_dvc_export_word(*helper_word)
        if _mh.normalize_helper_name(helper_tok) != "export_declared_steps":
            return False
        rest = cmd[idx + 2 :]
    else:
        return False

    positionals: list[tuple[str, str, str]] = []
    i = 0
    while i < len(rest):
        wval, wkind, wraw = rest[i]
        decoded = _decode_dvc_export_word(wval, wkind, wraw)
        if wkind == "literal" and decoded in ("-h", "--help"):
            return False
        if wkind == "literal" and decoded == "--root":
            if i + 1 >= len(rest):
                return False
            i += 2
            continue
        if decoded.startswith("--root="):
            if len(decoded) <= len("--root="):
                return False
            i += 1
            continue
        if wkind == "literal" and decoded.startswith("-"):
            return False
        positionals.append(rest[i])
        i += 1
    if len(positionals) != 1:
        return False
    p_val, p_kind, p_raw = positionals[0]
    if p_kind != "literal" and not (p_raw.startswith("$'") and p_raw.endswith("'")):
        return False
    return _decode_dvc_export_word(p_val, p_kind, p_raw) == "dvc"


def _dvc_run_needs_export(bash_cmd: str, *, fallback_has_dvc: bool = False) -> bool:
    """Derive whether ``bash_cmd`` ran a workspace DVC command that was not
    followed by a top-level ``export_declared_steps ... dvc`` call.

    Uses ``io_observer.read_shell()`` (stripping heredoc bodies) and
    ``shell_ast.scan_shell_tokens()`` (stripping ``#`` comments and tracking
    quotes and control operators) so comments, heredocs, earlier exports,
    ``||`` / ``|`` / ``&`` branches, and lookalike script names never suppress
    the export reminder.
    """
    scripts_dir = str(Path(__file__).resolve().parent)
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import io_observer
    import shell_ast

    reading = io_observer.read_shell(bash_cmd)
    if reading.unterminated:
        return fallback_has_dvc
    non_heredoc_text = "\n".join(
        line if mask is not None else ""
        for line, mask in zip(reading.lines, reading.masked)
    )
    tokens = shell_ast.scan_shell_tokens(non_heredoc_text)
    if tokens is None:
        return fallback_has_dvc

    needs_export = False
    prec_op = "start"
    cur: list[tuple[str, str, str]] = []
    paren_depth = 0
    compound_depth = 0

    def _process_stmt(stmt_op: str, stmt_words: list[tuple[str, str, str]]) -> None:
        nonlocal needs_export, compound_depth
        while stmt_words and stmt_words[0][1] == "literal":
            head = stmt_words[0][0]
            if head in _COMPOUND_OPEN_WORDS:
                compound_depth += 1
                stmt_words = stmt_words[1:]
                continue
            if head in ("then", "do", "else", "elif", "!"):
                stmt_words = stmt_words[1:]
                continue
            if head in _COMPOUND_CLOSE_WORDS:
                if compound_depth > 0:
                    compound_depth -= 1
                stmt_words = stmt_words[1:]
                continue
            break
        trailing_closes = 0
        while stmt_words and stmt_words[-1][1] == "literal" and stmt_words[-1][0] in _COMPOUND_CLOSE_WORDS:
            trailing_closes += 1
            stmt_words = stmt_words[:-1]
        if stmt_words:
            if _is_workspace_dvc_run_stmt(stmt_words):
                needs_export = True
            elif (
                needs_export
                and paren_depth == 0
                and compound_depth == 0
                and stmt_op in (";", "\n", "&&")
                and _is_dvc_export_stmt(stmt_words)
            ):
                needs_export = False
        if trailing_closes:
            compound_depth = max(0, compound_depth - trailing_closes)

    idx = 0
    n = len(tokens)
    while idx < n:
        val, kind, raw = tokens[idx]
        if kind == "op":
            if cur:
                _process_stmt(prec_op, cur)
                cur = []
            if val == "(":
                paren_depth += 1
            elif val == ")":
                paren_depth = max(0, paren_depth - 1)
            else:
                prec_op = val
            idx += 1
            continue
        if kind == "redir":
            idx += 2 if idx + 1 < n and tokens[idx + 1][1] != "op" else 1
            continue
        cur.append((val, kind, raw))
        idx += 1
    if cur:
        _process_stmt(prec_op, cur)
    return needs_export


def _print_session_log_label(
    detections, cwd: Path, invocations: list[dict[str, Any]] | None = None
) -> None:
    """Print the label for the hook. Formatting or printing it can never
    change the detector's verdict: any failure falls back to a fixed label,
    and output goes out as ASCII bytes whatever the locale."""
    try:
        label = session_log_label(detections, cwd, invocations)
    except Exception:
        label = "analysis command"
    try:
        sys.stdout.buffer.write((label + "\n").encode("ascii", "replace"))
        sys.stdout.buffer.flush()
    except Exception:
        pass


UNREADABLE_SCRIPT_REASONS = frozenset({
    "unresolved-variable",
    "missing-file",
    "not-a-regular-file",
    "permission-denied",
    "io-error",
})


def _classify_unreadable_script(
    script_path: Path,
    raw_script_word: str | None = None,
    *,
    has_expansion: bool | None = None,
) -> str:
    """Return a bounded ASCII reason code explaining why ``script_path`` could
    not be read as a regular script file. Kept pre-redaction so committed
    lineage manifests preserve the failure class without leaking paths."""
    try:
        st = script_path.stat()
    except FileNotFoundError:
        if has_expansion is not None:
            return "unresolved-variable" if has_expansion else "missing-file"
        if isinstance(raw_script_word, str):
            if "$" in raw_script_word:
                return "unresolved-variable"
        elif any("$" in part for part in script_path.parts):
            return "unresolved-variable"
        return "missing-file"
    except PermissionError:
        return "permission-denied"
    except (OSError, ValueError):
        return "io-error"
    if not stat.S_ISREG(st.st_mode):
        return "not-a-regular-file"
    try:
        with script_path.open("rb"):
            pass
    except FileNotFoundError:
        return "missing-file"
    except PermissionError:
        return "permission-denied"
    except (OSError, ValueError):
        return "io-error"
    return "io-error"


def _detection_passes_post_action(
    detection: tuple[Path | UnresolvedScript | None, str | None, Path | None],
    invocation: dict[str, Any] | None = None,
) -> bool:
    """True when a detection should open a post-action cycle and log entry.

    A named script ``Path`` must exist as a regular file (stat'd via the
    uncollapsed operand path when available so symlink-`..` traversal like
    ``current/../run.py`` resolves the same way the OS kernel resolves it), so
    phantom paths from unresolved variables (``$S/helper.py``) or nonexistent
    scripts never fire post-action or log ``analysis command``.
    ``UnresolvedScript`` (a proven R or unknown-cwd run) and non-file
    executions (``python -m``, runners whose entry is inline/implicit such as
    ``sbatch --wrap`` or ``dvc repro``) pass.
    """
    script_path, inline_source, _effective_cwd = detection
    if isinstance(script_path, Path):
        check_path = (
            invocation.get("uncollapsed_path")
            if invocation and isinstance(invocation.get("uncollapsed_path"), Path)
            else script_path
        )
        try:
            st = check_path.stat()
        except (OSError, ValueError):
            return False
        return stat.S_ISREG(st.st_mode)
    if isinstance(script_path, UnresolvedScript):
        return True
    return bool(inline_source)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--cwd", required=True)
    ap.add_argument("--ts", required=True)
    ap.add_argument("--bash-cmd", required=True)
    ap.add_argument("--agent-id", default=None)
    ap.add_argument("--agent-type", default=None)
    ap.add_argument("--bash-exit", type=int, default=None)
    check_group = ap.add_mutually_exclusive_group()
    check_group.add_argument(
        "--check-execution",
        action="store_true",
        help="Exit 0 only when a supported analysis invocation is proven to run.",
    )
    check_group.add_argument(
        "--check-post-action",
        action="store_true",
        help=(
            "Exit 0 only for a proven analysis that should open a Mycelium "
            "bookkeeping cycle; excludes inline one-liners (python -c, R/Rscript "
            "-e), tooling modules, and "
            "managed utility scripts."
        ),
    )
    ap.add_argument(
        "--log-command",
        action="store_true",
        help=(
            "With --check-post-action: when the check passes, print the run's "
            "label for the session log the hook appends to: the repo-relative "
            "paths of the verified scripts, never arguments, in ASCII."
        ),
    )
    ap.add_argument(
        "--dvc-export-status",
        action="store_true",
        help=(
            "With --check-post-action --log-command: prepend a line "
            "`dvc_needs_export=1` or `dvc_needs_export=0` derived from the "
            "parsed shell statements before the session log label."
        ),
    )
    ap.add_argument(
        "--append-to",
        type=Path,
        default=None,
        help="Append NDJSON to this file under fcntl.flock. Default: stdout.",
    )
    ap.add_argument(
        "--data-command-to",
        type=Path,
        default=None,
        help=(
            "With --check-execution: when no analysis run is proven, append "
            "this call's data_command record (if it touches data) to this "
            "shared file under its stable `.lock` sibling, keyed by --host "
            "and --host-session-id. The exit status is unchanged."
        ),
    )
    ap.add_argument("--host", default=None)
    ap.add_argument("--host-session-id", default=None)
    ap.add_argument(
        "--repo-root",
        default=None,
        help=(
            "The repository root the hook resolved. Every record stores it "
            "and frames its file paths relative to it (`rel_path`); without "
            "it, git is asked."
        ),
    )
    ap.add_argument(
        "--observation-json",
        default=None,
        help=(
            "The io_observer summary for this call: every record names its "
            "observation, and a call that changed files without any other "
            "record gets an observed-change data_command."
        ),
    )
    ap.add_argument("--outcome", choices=("success", "failure", "unknown"), default=None)
    ap.add_argument(
        "--background-launch",
        action="store_true",
        help=(
            "The hook ran when a background job started (the host's launch "
            "acknowledgement): no output is recorded as written."
        ),
    )
    global _LAST_PARSED_OBSERVATION
    args = ap.parse_args()
    args.observation = _parse_observation(args.observation_json)
    _LAST_PARSED_OBSERVATION = args.observation
    # Detection reads `$PY run.py` as the interpreter it was assigned; the
    # record keeps the command as written.
    args.recorded_bash_cmd = args.bash_cmd
    args.bash_cmd = _expand_interpreter_variables(args.bash_cmd)
    # Likewise `S=scripts/run.py; python "$S"` is read as the literal run.
    args.bash_cmd = _expand_script_variables(args.bash_cmd, Path(args.cwd))
    if args.data_command_to is not None and not (
        args.check_execution and args.host and args.host_session_id
    ):
        ap.error("--data-command-to needs --check-execution, --host, and --host-session-id")

    cwd = Path(args.cwd)
    detections = []
    invocations: list[dict[str, Any]] = []
    analysis_named = is_analysis(args.bash_cmd)
    if analysis_named:
        detections = _detect_scripts_with_cwd(
            args.bash_cmd,
            cwd,
            bash_exit=args.bash_exit,
            require_execution_evidence=True,
            include_inline=not args.check_post_action,
            invocations=invocations,
        )
    if args.check_execution or args.check_post_action:
        if args.check_post_action:
            matched_pairs = [
                (d, invocations[i] if i < len(invocations) else None)
                for i, d in enumerate(detections)
                if _detection_passes_post_action(
                    d, invocations[i] if i < len(invocations) else None
                )
            ]
            matched = [d for d, _inv in matched_pairs]
            matched_invs = [inv for _d, inv in matched_pairs]
        else:
            matched = detections
            matched_invs = invocations
        if matched:
            if args.check_post_action and args.log_command:
                if args.dvc_export_status:
                    has_dvc = any(
                        (isinstance(p, Path) and p.name == "dvc.yaml")
                        or (isinstance(src, str) and src.startswith("# DVC "))
                        for p, src, _ecwd in matched
                    )
                    needs_export = _dvc_run_needs_export(
                        args.bash_cmd, fallback_has_dvc=has_dvc
                    )
                    sys.stdout.buffer.write(
                        f"dvc_needs_export={1 if needs_export else 0}\n".encode("ascii")
                    )
                    sys.stdout.buffer.flush()
                _print_session_log_label(matched, cwd, matched_invs)
            # The tracker reopens and runs the owned extraction next; it
            # proves inputs against the retired snapshot and deletes it.
            return 0
        if args.data_command_to is not None:
            _record_unowned_data_command(args, cwd, analysis_named)
        _discard_retired_snapshot(args)
        return 1
    if not detections:
        # No proven analysis: a call that still touches data leaves one
        # minimal record of its own kind, never an analysis event.
        event = build_data_command_event(args, cwd, analysis_named)
        if event is not None:
            step = data_command_step(args.bash_cmd, event.get("named_paths"))
            if step is not None:
                event["step"] = step
            _withhold_launch_outputs(event, args)
            _apply_input_proofs([event], args, cwd)
            _stamp_v2(event, args, cwd)
            write_events([json.dumps(event) + "\n"], args.append_to)
        else:
            _apply_input_proofs([], args, cwd)
        return 0

    # git_sha is the same for every detection in this command — compute once.
    git_sha = get_git_sha(cwd)

    events: list[dict] = []
    unreadable: list[tuple[str, str]] = []
    budget = ConfigBudget()
    hash_budget = _HashBudget()
    shell_cmd = _shell_text_for_execution_proof(args.bash_cmd) or args.bash_cmd
    # Several runner stages in one call: the n-th runner detection is the
    # n-th runner word, but only when the counts agree (a runner name in an
    # echo would otherwise shift every stage).
    runner_matches = list(_RUNNER_WORD_RX.finditer(shell_cmd))
    runner_words = [m.start(1) for m in runner_matches]
    runner_names = {os.path.basename(m.group(1)) for m in runner_matches}
    runner_slots = [i for i, inv in enumerate(invocations) if inv.get("kind") == "runner"]
    # Detection lists one runner type's stages in command order, but not
    # different types relative to each other: assign only for one type.
    if (len(runner_slots) > 1 and len(runner_words) == len(runner_slots)
            and len(runner_names) == 1):
        for slot, offset in zip(runner_slots, runner_words):
            invocations[slot] = {**invocations[slot], "offset": offset}
    # Detection groups runs by interpreter and form; the cap and the shared
    # config budget go to the stages that ran first, so order by position.
    detections, invocations = _in_command_order(detections, invocations)
    total_stages = len(detections)
    dropped = max(0, total_stages - MAX_EVENTS_PER_CALL)
    detections = detections[:MAX_EVENTS_PER_CALL]
    # Single O(N) stage-span index computed once for the capped (<=64) emitted events,
    # avoiding quadratic rescans in `_detect_scripts_with_cwd`.
    stage_spans = _split_stage_spans(shell_cmd)
    stage_starts = [s for s, _ in stage_spans]
    stage_exp_cache: dict[tuple[int, int], bool] = {}

    def _offset_has_stage_expansion(offset: Any) -> bool:
        if not isinstance(offset, int) or not stage_spans:
            return False
        import bisect as _bisect

        idx = _bisect.bisect_right(stage_starts, offset) - 1
        if idx < 0:
            idx = 0
        span = stage_spans[idx]
        cached = stage_exp_cache.get(span)
        if cached is None:
            cached = _has_unquoted_glob_or_tilde(shell_cmd[span[0]:span[1]])
            stage_exp_cache[span] = cached
        return cached

    for index, (script_path, inline_source, effective_cwd) in enumerate(detections):
        invocation = invocations[index] if index < len(invocations) else None
        # The script's literal arguments resolve its argparse paths. This
        # pass hashes no config, so a stage that is later discarded spends
        # no budget.
        literal_args: list[list[str]] = []
        build_step(args.bash_cmd, invocation, inline_source, effective_cwd,
                   None, literal_args, literal_only=True)
        event = build_event_for_detection(
            (script_path, inline_source), args, effective_cwd, git_sha,
            script_args=literal_args[0] if literal_args else None,
            hash_budget=hash_budget,
            script_word=invocation.get("script_word")
            if invocation and invocation.get("kind") == "script" else None,
        )
        if event is not None:
            if invocation and invocation.get("kind") == "script":
                raw_sw = invocation.get("script_word")
                raw_base: Path | None = effective_cwd or cwd
            elif invocation and invocation.get("kind") == "runner":
                raw_sw = invocation.get("runner_entry")
                raw_base = invocation.get("launch_cwd")
            else:
                raw_sw = None
                raw_base = None
            if isinstance(raw_sw, str) and raw_sw:
                event["_raw_script_word"] = raw_sw
                if os.path.isabs(raw_sw):
                    event["_raw_script_uncollapsed"] = raw_sw
                elif raw_base is not None:
                    event["_raw_script_uncollapsed"] = str(raw_base / raw_sw)
                else:
                    # Relative runner operand with unknown launch_cwd cannot be proven safely.
                    event["_script_has_unquoted_glob"] = True
            if invocation and (
                invocation.get("script_has_unquoted_glob")
                or _offset_has_stage_expansion(invocation.get("offset"))
            ):
                event["_script_has_unquoted_glob"] = True
            # [R13-P1-1 & R13-P1-2] Withhold execution-bound proof (and mark unresolved) when
            # any preceding `cd` uses `-P` / `..` / a symlink, or when explicit/inherited startup
            # settings (e.g. `BASH_ENV`, `ENV`, `ZDOTDIR`, `R_PROFILE`, `env -C`) can run code.
            inv_off = invocation.get("offset") if invocation else None
            if isinstance(inv_off, int) and args.bash_cmd:
                raw_root_main = _record_root(args, cwd)
                root_real_main = (
                    os.path.realpath(raw_root_main) if raw_root_main is not None else None
                )
                cur_cd_base = cwd
                saw_cd_before = False
                for st_start, st_end in stage_spans:
                    st_text = shell_cmd[st_start:st_end]
                    if st_end <= inv_off:
                        st_toks = _tokenize_isolation_stage(st_text)
                        if st_toks and st_toks[0][0] == "cd":
                            saw_cd_before = True
                            is_plain, is_phys, cd_tok = _parse_cd_isolation_stage(st_text)
                            if (
                                not is_plain
                                or cd_tok is None
                                or is_phys
                                or ".." in Path(cd_tok).parts
                                or (
                                    root_real_main is not None
                                    and not _cd_target_is_proof_safe(
                                        is_phys, cd_tok, cur_cd_base, root_real_main
                                    )
                                )
                            ):
                                event["_script_identity_unresolved"] = True
                                break
                            cur_cd_base = (
                                Path(cd_tok)
                                if os.path.isabs(cd_tok)
                                else Path(os.path.abspath(cur_cd_base / cd_tok))
                            )
                    elif st_start <= inv_off < st_end:
                        st_toks = _tokenize_isolation_stage(st_text)
                        if st_toks is None or _stage_has_unsafe_startup_env(
                            st_toks, has_cd=saw_cd_before, cwd=cur_cd_base
                        ):
                            event["_script_identity_unresolved"] = True
                        break
            step = build_step(args.bash_cmd, invocation, inline_source,
                              effective_cwd, budget)
            source_seeds = [{"value": v, "origin": "source"}
                            for v in event.get("seeds_detected") or []]
            if source_seeds:
                step["seeds"] = [*step.get("seeds", []), *source_seeds]
            event["step"] = step
            events.append(event)
        elif isinstance(script_path, Path):
            raw_word = None
            has_exp = None
            if invocation:
                if invocation.get("kind") == "script":
                    raw_word = invocation.get("script_word")
                elif invocation.get("kind") == "runner":
                    raw_word = invocation.get("runner_entry")
                has_exp = invocation.get("script_has_expansion")
            reason = _classify_unreadable_script(
                script_path, raw_word, has_expansion=has_exp
            )
            unreadable.append((str(script_path), reason))

    if dropped and events:
        # A loop or generated chain of distinct runs: recording each with the
        # whole command text would grow quadratically, so the rest is named.
        events[-1]["lineage_warnings"].append(
            f"This call ran {dropped} more analysis stage(s) than the "
            f"{MAX_EVENTS_PER_CALL} recorded; their runs are not separately listed.")
        events[-1]["stages_not_recorded"] = dropped
    for event in events:
        _withhold_launch_outputs(event, args)
    _apply_input_proofs(events, args, cwd)
    for event in events:
        event.pop("_raw_script_word", None)
        event.pop("_raw_script_uncollapsed", None)
        event.pop("_script_has_unquoted_glob", None)
        _stamp_v2(event, args, cwd, stage_count=total_stages, dropped=dropped)
        event.pop("_script_identity_unresolved", None)
    write_events([json.dumps(event) + "\n" for event in events], args.append_to)
    if args.append_to is not None:
        # A detected script that is gone or unreadable at hook time (often a
        # temporary script the command itself removed) is neither an event
        # nor nothing: name it on stdout with a bounded reason code so the
        # tracker records a skip whose failure class survives redaction.
        for path, reason in unreadable:
            sys.stdout.write(
                json.dumps({"unreadable_script": path, "unreadable_reason": reason}) + "\n"
            )
    return 0


# Exit status for a crash. `--check-*` modes use 1 for "not analysis", and
# Python's own uncaught-exception status is also 1, so a detector failure was
# indistinguishable from a command that needs no lineage. The tracker records
# this status as a skip instead of reading it as "nothing to record".
EXIT_INTERNAL_ERROR = 70


_EXTRACTOR_VALUE_OPTIONS = frozenset({
    "--cwd",
    "--ts",
    "--bash-cmd",
    "--agent-id",
    "--agent-type",
    "--bash-exit",
    "--append-to",
    "--data-command-to",
    "--host",
    "--host-session-id",
    "--repo-root",
    "--outcome",
})


def _extract_observation_json_from_argv(argv: list[str] | None = None) -> str | None:
    tokens = list(sys.argv[1:] if argv is None else argv)
    raw: str | None = None
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--":
            break
        if tok == "--observation-json":
            if i + 1 < len(tokens):
                raw = tokens[i + 1]
                i += 2
                continue
            break
        if tok.startswith("--observation-json="):
            raw = tok.split("=", 1)[1]
            i += 1
            continue
        if tok in _EXTRACTOR_VALUE_OPTIONS:
            i += 2
            continue
        i += 1
    return raw


def _discard_retired_snapshot_from_argv(argv: list[str] | None = None) -> bool:
    obs = _parse_observation(_extract_observation_json_from_argv(argv))
    if not isinstance(obs, dict):
        return False
    return _discard_retired_snapshot_path(obs.get("pre_snapshot"), obs.get("state_dir"))


_OBS_UNSET: object = object()
_LAST_PARSED_OBSERVATION: Any = _OBS_UNSET


def _main_guarded() -> int:
    global _LAST_PARSED_OBSERVATION
    _LAST_PARSED_OBSERVATION = _OBS_UNSET
    try:
        return main()
    except Exception as exc:  # noqa: BLE001 - any crash must be reported, not read as "no"
        import traceback

        traceback.print_exc()
        try:
            scripts_dir = str(Path(__file__).resolve().parent)
            if scripts_dir not in sys.path:
                sys.path.insert(0, scripts_dir)
            import lineage_redact as lr

            diag = lr.build_extractor_crash_diagnostic(exc)
            sys.stderr.write(
                f"{lr.EXTRACTOR_DIAG_PREFIX}"
                f"{json.dumps(diag, sort_keys=True, separators=(',', ':'))}\n"
            )
            sys.stderr.flush()
        except Exception:  # noqa: BLE001 - never let diagnostic formatting mask exit 70
            pass
        try:
            if _LAST_PARSED_OBSERVATION is not _OBS_UNSET:
                if isinstance(_LAST_PARSED_OBSERVATION, dict):
                    _discard_retired_snapshot_path(
                        _LAST_PARSED_OBSERVATION.get("pre_snapshot"),
                        _LAST_PARSED_OBSERVATION.get("state_dir"),
                    )
            else:
                _discard_retired_snapshot_from_argv()
        except Exception:  # noqa: BLE001 - never let snapshot cleanup mask exit 70
            pass
        return EXIT_INTERNAL_ERROR
    finally:
        _LAST_PARSED_OBSERVATION = _OBS_UNSET


if __name__ == "__main__":
    sys.exit(_main_guarded())
