#!/usr/bin/env python3
"""Run every reviewer's input through the base and candidate versions of a function.

Review rounds on parsers and classifiers kept finding defects that the
previous round's fix had introduced: a fix for one input silently changed the
answer for another. This tool keeps those inputs and compares answers.

A corpus is a JSON Lines file in ``skills/core/scripts/testdata/corpora/``
named ``<module>.<function>.jsonl``. Each line is an object:

* ``args`` (list) and optional ``kwargs`` (object): the call. The string
  ``@TMPDIR@`` anywhere in them is replaced by one empty temporary directory,
  the same path for both versions.
* ``note`` (string, optional): where the input came from, such as a review
  round or attack-list item.
* ``expect`` (optional): a reviewed answer, compared with the candidate's
  result after JSON round-tripping. Leave it out for inputs whose answer is
  only tracked for changes.

When any module or corpus under the scripts tree changed since the merge
base of ``--base`` (or always, with ``--all``), every corpus is checked: a
helper module can change a classifier's answers. Both versions run in isolated interpreters
(``python -I -B``), so neither imports the other's code and neither writes
bytecode into the tree. An input that runs longer than ``--case-timeout``
is recorded as a ``Timeout`` answer and one that ends the interpreter as
``Exit <code>``, so a hang or a crash is a changed answer too, and later
inputs still run. Answers travel on their own pipe, so output the function
prints cannot shift them. Every input whose answer differs is listed; a change
from true to false is marked ``LOST`` and the reverse ``GAINED``, because in a
check where a miss is worse than a false alarm the first needs proof.

Answers are compared type-sensitively (``true`` never equals ``1``). A corpus
is clean only when both versions answered every input and the answers were
compared; the one exception is a base version confirmed absent (no module
file, or a module without the function).

Only top-level modules of the scripts folder are supported, and every row
is validated before either version runs. An input the branch deleted from a
corpus, or a deleted corpus, is reported as ``REMOVED``.

Exit status: 0 when nothing changed and every ``expect`` holds, 1 otherwise,
2 on a setup error, including an empty corpus or a base version that exists
but cannot run. Stdlib only and Python 3.10+ compatible.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import selectors
import subprocess
import sys
import tarfile
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

SCRIPTS_REL = "skills/core/scripts"
CORPORA_REL = f"{SCRIPTS_REL}/testdata/corpora"
PLACEHOLDER = "@TMPDIR@"
CASE_TIMEOUT_SECONDS = 10.0
STARTUP_ALLOWANCE_SECONDS = 30.0

# Runs inside an isolated interpreter:
# argv = scripts_dir module function corpus tmpdir first_case_index answer_fd
# Answers go to their own pipe, so whatever the function prints cannot be
# mistaken for an answer; the runner's stdout and stdin are /dev/null.
RUNNER = r"""
import importlib, json, os, sys
scripts, module, function, corpus, tmpdir, start, fd = sys.argv[1:8]
answers = os.fdopen(int(fd), "w", encoding="utf-8")
sys.path.insert(0, scripts)

def emit(record):
    answers.write(json.dumps(record) + "\n")
    answers.flush()

def fill(value):
    if isinstance(value, str):
        return value.replace("@TMPDIR@", tmpdir)
    if isinstance(value, list):
        return [fill(v) for v in value]
    if isinstance(value, dict):
        return {k: fill(v) for k, v in value.items()}
    return value

def encode(value):
    try:
        return {"value": json.loads(json.dumps(value, default=str))}
    except (TypeError, ValueError):
        return {"value": repr(value)}

def from_scripts_tree(path):
    current = os.path.dirname(os.path.abspath(path))
    while True:
        try:
            if os.path.samefile(current, scripts):
                return True
        except OSError:
            pass
        parent = os.path.dirname(current)
        if parent == current:
            return False
        current = parent

try:
    loaded = importlib.import_module(module)
    if not from_scripts_tree(getattr(loaded, "__file__", None) or "/"):
        raise ImportError(f"{module} is not loaded from the scripts tree")
    if not hasattr(loaded, function):
        emit({"absent": True})
        sys.exit(0)
    fn = getattr(loaded, function)
    with open(corpus, encoding="utf-8", newline="") as handle:
        cases = [json.loads(line) for line in handle.read().split("\n") if line.strip()]
except BaseException as error:
    emit({"setup_error": f"{type(error).__name__}: {error}"})
    sys.exit(0)
emit({"ready": True})
for case in cases[int(start):]:
    try:
        result = encode(fn(*fill(case.get("args", [])), **fill(case.get("kwargs", {}))))
    except BaseException as error:
        result = {"error": type(error).__name__}
    emit(result)
"""


class SetupError(RuntimeError):
    pass


@dataclass
class CorpusReport:
    name: str
    inputs: int
    changes: list[str]
    expect_failures: list[str]
    note: str = ""

    @property
    def clean(self) -> bool:
        return not self.changes and not self.expect_failures


def _git(repo: Path, *args: str, binary: bool = False) -> bytes | str:
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, check=False)
    if proc.returncode != 0:
        raise SetupError(f"git {' '.join(args)}: {proc.stderr.decode(errors='replace').strip()}")
    return proc.stdout if binary else proc.stdout.decode("utf-8", errors="replace")


def _export_base(repo: Path, ref: str, dest: Path) -> Path:
    archive = _git(repo, "archive", "--format=tar", ref, SCRIPTS_REL, binary=True)
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        for member in tar.getmembers():
            if not (member.isfile() or member.isdir()):
                continue
            if member.name.startswith("/") or ".." in Path(member.name).parts:
                raise SetupError(f"unsafe archive member {member.name!r}")
            tar.extract(member, dest)
    return dest / SCRIPTS_REL


def _run(scripts: Path, module: str, function: str, corpus: Path, tmpdir: Path,
         python: str, cases: int, case_timeout: float) -> list[dict] | str | None:
    """Answers for every case, ``None`` if the function does not exist, or a
    setup error message.

    A case that hangs is answered ``Timeout`` and a case that kills the
    interpreter is answered ``Exit <code>``; the runner then restarts at the
    next case, so one bad input never hides the answers for the others.
    """
    results: list[dict] = []
    while len(results) < cases:
        start = len(results)
        read_fd, write_fd = os.pipe()
        with tempfile.TemporaryFile() as errors:
            try:
                proc = subprocess.Popen(
                    [python, "-I", "-B", "-c", RUNNER, str(scripts), module, function,
                     str(corpus), str(tmpdir), str(start), str(write_fd)],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=errors,
                    cwd=tmpdir, pass_fds=(write_fd,),
                )
            finally:
                os.close(write_fd)
            try:
                status, detail = _collect(read_fd, results, cases, case_timeout)
            finally:
                os.close(read_fd)
                if proc.poll() is None:
                    proc.kill()
                proc.wait()
            if status == "setup":
                return detail
            if status == "absent":
                return None
            if status == "not-ready":
                errors.seek(0)
                tail = errors.read().decode(errors="replace").strip()[-300:]
                return f"exit {proc.returncode} before setup: {tail}"
        if len(results) < cases:
            results.append({"error": "Timeout"} if status == "timeout"
                           else {"error": f"Exit {proc.returncode}"})
    return results


def _collect(fd: int, results: list[dict], cases: int,
             case_timeout: float) -> tuple[str, str]:
    """Read answers until the runner ends, a case hangs, or setup fails.

    Returns ("ended", ""), ("timeout", ""), ("not-ready", ""), ("absent", ""),
    or ("setup", message). Setup has its own allowance; each case's budget
    starts when the previous answer (or readiness) arrives and is not renewed
    by partial reads.
    """
    buffer = b""
    ready = False
    deadline = time.monotonic() + STARTUP_ALLOWANCE_SECONDS
    with selectors.DefaultSelector() as selector:
        selector.register(fd, selectors.EVENT_READ)
        while len(results) < cases:
            wait = deadline - time.monotonic()
            if wait <= 0 or not selector.select(timeout=wait):
                return ("timeout", "") if ready else ("not-ready", "")
            chunk = os.read(fd, 65536)
            if not chunk:
                return ("ended", "") if ready else ("not-ready", "")
            buffer += chunk
            while b"\n" in buffer and len(results) < cases:
                line, buffer = buffer.split(b"\n", 1)
                if time.monotonic() > deadline:
                    return ("timeout", "") if ready else ("not-ready", "")
                record = json.loads(line)
                if "setup_error" in record:
                    return ("setup", str(record["setup_error"]))
                if record == {"absent": True}:
                    return ("absent", "")
                if record == {"ready": True}:
                    ready = True
                else:
                    results.append(record)
                deadline = time.monotonic() + case_timeout
    return ("ended", "")


CASE_KEYS = {"args", "kwargs", "note", "expect"}


def read_corpus(path: Path) -> list[dict]:
    """The validated rows of a corpus, split only at physical newlines."""
    rows = []
    text = path.read_text(encoding="utf-8")
    for number, line in enumerate(text.split("\n"), start=1):
        if not line.strip():
            continue
        try:
            case = json.loads(line)
        except json.JSONDecodeError as error:
            raise SetupError(f"{path.name}:{number}: not JSON ({error})") from None
        if not isinstance(case, dict) or not set(case) <= CASE_KEYS:
            raise SetupError(f"{path.name}:{number}: a row is an object with keys "
                             f"{sorted(CASE_KEYS)}")
        if not isinstance(case.get("args", []), list):
            raise SetupError(f"{path.name}:{number}: args must be a list")
        kwargs = case.get("kwargs", {})
        if not isinstance(kwargs, dict) or not all(isinstance(k, str) for k in kwargs):
            raise SetupError(f"{path.name}:{number}: kwargs must be an object")
        if "note" in case and not isinstance(case["note"], str):
            raise SetupError(f"{path.name}:{number}: note must be a string")
        rows.append(case)
    if not rows:
        raise SetupError(f"{path.name}: the corpus has no inputs")
    return rows


def _call_key(case: dict) -> str:
    return canonical([case.get("args", []), case.get("kwargs", {})])


def canonical(value: object) -> str:
    """A type-sensitive form for comparing answers: ``true`` never equals ``1``."""
    return json.dumps(value, sort_keys=True)


def _short(value: object) -> str:
    text = json.dumps(value)
    return text if len(text) <= 70 else text[:67] + "..."


def _label(case: dict) -> str:
    call = _short(case.get("args", []))
    note = case.get("note")
    return f"{call} ({note})" if note else call


def corpus_target(corpus: Path) -> tuple[str, str]:
    """The top-level module and function a corpus file name names."""
    module, _, function = corpus.stem.rpartition(".")
    if not module.isidentifier() or not function.isidentifier():
        raise SetupError(f"{corpus.name}: name must be <module>.<function>.jsonl for a "
                         "top-level module of the scripts folder")
    return module, function


def check_corpus(corpus: Path, head_scripts: Path, base_scripts: Path | None,
                 python: str, case_timeout: float = CASE_TIMEOUT_SECONDS,
                 base_corpus: Path | None = None) -> CorpusReport:
    module, function = corpus_target(corpus)
    cases = read_corpus(corpus)
    with tempfile.TemporaryDirectory(prefix="flip-") as tmp:
        tmpdir = Path(tmp).resolve()
        head = _run(head_scripts, module, function, corpus, tmpdir, python,
                    len(cases), case_timeout)
        if head is None:
            raise SetupError(f"{corpus.name}: the candidate has no function {function!r}")
        if isinstance(head, str):
            raise SetupError(f"{corpus.name}: candidate could not run: {head}")
        base: list[dict] | str | None = None
        if base_scripts is not None:
            base = _run(base_scripts, module, function, corpus, tmpdir, python,
                        len(cases), case_timeout)
    # Clean means compared. The only exception is a base that is confirmed
    # absent (no module file, or a module without the function); a base that
    # exists but cannot run is an error, never a pass.
    if isinstance(base, str):
        raise SetupError(f"{corpus.name}: the base version could not run: {base}")
    report = CorpusReport(corpus.name, len(cases), [], [])
    if base_corpus is not None:
        # Earlier reviewers' inputs stay visible: an input the branch
        # deleted from the corpus is reported, not silently dropped.
        kept = {_call_key(case) for case in cases}
        for case in read_corpus(base_corpus):
            if _call_key(case) not in kept:
                report.changes.append(f"REMOVED {_label(case)}: no longer in the corpus")
    if base is None:
        report.note = "no base version to compare (new module or function)"
    for index, case in enumerate(cases):
        new = head[index] if index < len(head) else {"error": "missing"}
        if base is not None:
            old = base[index] if index < len(base) else {"error": "missing"}
            if canonical(old) != canonical(new):
                tag = "CHANGED"
                if old.get("value") is True and new.get("value") is not True:
                    tag = "LOST"
                elif old.get("value") is not True and new.get("value") is True:
                    tag = "GAINED"
                report.changes.append(
                    f"{tag} {_label(case)}: {_short(old)} -> {_short(new)}")
        if "expect" in case and canonical(new) != canonical({"value": case["expect"]}):
            report.expect_failures.append(
                f"EXPECT {_label(case)}: expected {_short(case['expect'])}, got {_short(new)}")
    return report


def changed_modules(repo: Path, merge_base: str) -> set[str]:
    """Changed Python modules and corpora under the scripts tree."""
    names = _git(repo, "-c", "core.quotePath=false", "diff", "--name-only", "-z",
                 merge_base, "--", SCRIPTS_REL)
    names += _git(repo, "-c", "core.quotePath=false", "ls-files", "--others",
                  "--exclude-standard", "-z", "--", SCRIPTS_REL)
    return {name for name in names.split("\0") if name.endswith((".py", ".jsonl"))}


def run(repo: Path, base: str, *, all_corpora: bool, python: str,
        case_timeout: float = CASE_TIMEOUT_SECONDS) -> list[CorpusReport]:
    merge_base = _git(repo, "merge-base", base, "HEAD").strip()
    corpora = sorted((repo / CORPORA_REL).glob("*.jsonl"))
    changed = changed_modules(repo, merge_base)
    if not all_corpora and not changed:
        # A helper module can change a classifier's answers, so any change
        # under the scripts tree (code or corpus) runs every corpus.
        return []
    reports = []
    with tempfile.TemporaryDirectory(prefix="flip-base-") as tmp:
        base_scripts = _export_base(repo, merge_base, Path(tmp))
        base_corpora = base_scripts / "testdata" / "corpora"
        names = {corpus.name for corpus in corpora}
        for corpus in corpora:
            module, _ = corpus_target(corpus)
            has_base = (base_scripts / f"{module}.py").is_file()
            base_corpus = base_corpora / corpus.name
            reports.append(check_corpus(
                corpus, repo / SCRIPTS_REL, base_scripts if has_base else None, python,
                case_timeout, base_corpus if base_corpus.is_file() else None))
        for gone in sorted(base_corpora.glob("*.jsonl")):
            if gone.name not in names and (all_corpora or changed):
                reports.append(CorpusReport(gone.name, 0, [
                    f"REMOVED corpus {gone.name}: every earlier input is gone"], []))
    return reports


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("--base", default="origin/main",
                        help="ref to compare with (default: origin/main)")
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    parser.add_argument("--all", action="store_true",
                        help="check every corpus, not only those whose module changed")
    parser.add_argument("--case-timeout", type=float, default=CASE_TIMEOUT_SECONDS,
                        help="seconds one input may take before it counts as a hang")
    parser.add_argument("--python", default=sys.executable,
                        help="interpreter for both versions (default: this one)")
    args = parser.parse_args(argv)
    try:
        root = Path(_git(args.repo, "rev-parse", "--show-toplevel").strip())
        reports = run(root, args.base, all_corpora=args.all, python=args.python,
                      case_timeout=args.case_timeout)
    except (SetupError, json.JSONDecodeError) as error:
        print(f"corpus_flip_check: {error}", file=sys.stderr)
        return 2
    if not reports:
        print("corpus_flip_check: no corpus covers a changed module.")
        return 0
    for report in reports:
        status = "ok" if report.clean else "CHANGED"
        extra = f"; {report.note}" if report.note else ""
        print(f"{report.name}: {report.inputs} inputs, {len(report.changes)} changed answers, "
              f"{len(report.expect_failures)} failed expectations{extra} [{status}]")
        for line in report.changes + report.expect_failures:
            print(f"  {line}")
    if all(report.clean for report in reports):
        return 0
    print("Explain every changed answer in the PR; a LOST answer needs proof it was wrong.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
