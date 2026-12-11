#!/usr/bin/env python3
"""Flag recurring defect idioms in the lines a branch adds.

The develop skill's risk families (``skills/develop/references/risk-families.md``)
name idioms that reviewers have reported again and again. This lint looks only
at lines the branch adds or changes relative to ``--base`` (committed, staged,
unstaged, and untracked), so existing code does not drown the signal:

* ``path-text-compare`` (family C): a path compared as text after
  ``resolve()``, ``realpath``, or ``abspath``. Text comparison misses macOS case
  aliases, Unicode spellings, and hard links; use
  ``mycelium_guards.same_file`` or ``is_within``.
* ``local-atomic-writer`` (families D and E): a new local atomic-write helper.
  Six modules already carry their own copy; use
  ``mycelium_locks.atomic_write_text``.
* ``copied-rule`` (family E): a sentence of twelve or more words, added to a
  skill, convention, hook, or README document, that already appears in another
  such document. Copies of one rule drift apart; state it once and refer to it.

Suppress one finding with ``develop-lint: allow <rule>`` on the same line (a
``#`` comment in Python, an HTML comment in Markdown) and say why in the PR.

Exit status: 0 with no findings, 1 with findings, 2 when Git cannot answer.
Stdlib only and Python 3.10+ compatible.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

# A normalized path (resolve/realpath/abspath, optionally wrapped in str() or
# followed by .as_posix()) compared with == / != or tested with .startswith().
_NORMALIZED = (
    r"(?:\.resolve\([^()]*\)(?:\.as_posix\(\))?|realpath\([^()]*\)|abspath\([^()]*\))\)?"
)
PATH_TEXT_COMPARE = re.compile(
    _NORMALIZED + r"\s*(?:==|!=|\.startswith\()"
    r"|(?:==|!=)\s*[\w.\[\]()\"']*?(?:\.resolve\(|realpath\(|abspath\()"
)
LOCAL_ATOMIC_WRITER = re.compile(r"^\s*(?:async\s+)?def\s+_?\w*atomic\w*\s*\(")
ALLOW = re.compile(r"develop-lint:\s*allow\s+([\w-]+)")

RULE_DOC_ROOTS = ("skills/", "network/", "hooks/", "commands/")
RULE_DOC_FILES = ("README.md", "AGENTS.md", "CONTRIBUTING.md")
MIN_RULE_WORDS = 12
ATOMIC_HOME = "skills/core/scripts/mycelium_locks.py"


@dataclass(frozen=True)
class Finding:
    path: str
    line: int
    rule: str
    message: str

    def render(self) -> str:
        return f"{self.path}:{self.line}: {self.rule}: {self.message}"


class GitError(RuntimeError):
    pass


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode != 0:
        raise GitError(f"git {' '.join(args)}: {proc.stderr.strip()}")
    return proc.stdout


_C_ESCAPES = {"a": 7, "b": 8, "t": 9, "n": 10, "v": 11, "f": 12, "r": 13, '"': 34, "\\": 92}


def _unquote(name: str) -> str:
    """Undo Git's C-style quoting of a path that holds special characters.

    Octal escapes are bytes of the UTF-8 name; any other character (including
    literal non-ASCII text under ``core.quotePath=false``) is kept as is.
    """
    if len(name) < 2 or not (name.startswith('"') and name.endswith('"')):
        return name
    body = name[1:-1]
    out = bytearray()
    index = 0
    while index < len(body):
        char = body[index]
        if char == "\\" and index + 1 < len(body):
            octal = body[index + 1:index + 4]
            if len(octal) == 3 and all(c in "01234567" for c in octal):
                out.append(int(octal, 8))
                index += 4
                continue
            if body[index + 1] in _C_ESCAPES:
                out.append(_C_ESCAPES[body[index + 1]])
                index += 2
                continue
        out.extend(char.encode("utf-8"))
        index += 1
    return out.decode("utf-8", errors="replace")


def added_lines(repo: Path, base: str) -> dict[str, list[tuple[int, str]]]:
    """Lines added since the merge base of ``base`` and HEAD, by file."""
    merge_base = _git(repo, "merge-base", base, "HEAD").strip()
    # Pin every display setting that changes the patch headers, so a
    # user's Git configuration cannot make the lint silently read nothing.
    diff = _git(
        repo, "-c", "core.quotePath=false", "-c", "diff.noprefix=false",
        "-c", "diff.mnemonicPrefix=false", "diff", "--unified=0", "--no-color",
        "--no-ext-diff", "--no-renames", "--src-prefix=a/", "--dst-prefix=b/",
        "--inter-hunk-context=0",
        "--diff-filter=AM", merge_base, "--",
    )
    result: dict[str, list[tuple[int, str]]] = {}
    current: str | None = None
    in_header = False
    line_no = 0
    for raw in diff.splitlines():
        if raw.startswith("diff --git "):
            in_header = True
            current = None
            continue
        if in_header:
            # Only the header names the file; an added line that itself
            # starts with "++ " must not be read as one.
            if raw.startswith("+++ "):
                # Git ends the name with a tab when it contains a space.
                target = _unquote(raw[4:].split("\t", 1)[0])
                if not target.startswith("b/"):
                    raise GitError(f"unexpected patch header: {raw!r}")
                current = target[2:]
            elif raw.startswith("@@"):
                if current is None:
                    raise GitError("a patch hunk has no file name; cannot read the diff")
                in_header = False
            else:
                continue
            if in_header:
                continue
        if raw.startswith("@@"):
            match = re.search(r"\+(\d+)(?:,(\d+))?", raw)
            line_no = int(match.group(1)) if match else 0
            continue
        if current is None:
            continue
        if raw.startswith("+"):
            result.setdefault(current, []).append((line_no, raw[1:]))
            line_no += 1
        elif raw.startswith(" "):
            line_no += 1  # an unchanged context line still occupies a line
    untracked = _git(repo, "-c", "core.quotePath=false", "ls-files", "--others",
                     "--exclude-standard", "-z")
    for rel in filter(None, untracked.split("\0")):
        path = repo / rel
        if not path.is_file() or path.is_symlink():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        result[rel] = list(enumerate(text.splitlines(), start=1))
    return result


def _allowed(line: str, rule: str) -> bool:
    return any(match.group(1) == rule for match in ALLOW.finditer(line))


def _is_test(rel: str) -> bool:
    name = Path(rel).name
    return name.startswith("test_") or name == "conftest.py"


def check_python(rel: str, lines: list[tuple[int, str]]) -> list[Finding]:
    if not rel.endswith(".py") or _is_test(rel):
        return []
    findings = []
    for number, line in lines:
        code = line.split("#", 1)[0]
        if PATH_TEXT_COMPARE.search(code) and not _allowed(line, "path-text-compare"):
            findings.append(Finding(
                rel, number, "path-text-compare",
                "paths compared as text; use mycelium_guards.same_file or is_within",
            ))
        if (
            rel != ATOMIC_HOME
            and LOCAL_ATOMIC_WRITER.search(code)
            and not _allowed(line, "local-atomic-writer")
        ):
            findings.append(Finding(
                rel, number, "local-atomic-writer",
                "new local atomic writer; use mycelium_locks.atomic_write_text",
            ))
    return findings


def _is_rule_doc(rel: str) -> bool:
    if not rel.endswith(".md"):
        return False
    return rel in RULE_DOC_FILES or rel.startswith(RULE_DOC_ROOTS)


_MARKUP = re.compile(r"^\s*(?:>\s*)*(?:[-*+]\s+|\d+[.)]\s+|#+\s+)?")


def _normalize(text: str) -> str:
    stripped = "\n".join(_MARKUP.sub("", line) for line in text.splitlines())
    stripped = stripped.replace("*", "").replace("`", "")
    return " ".join(stripped.split()).lower()


_HTML_COMMENT = re.compile(r"<!--.*?-->")


def _sentences(block: list[tuple[int, str]]) -> list[tuple[set[int], str]]:
    """Sentences of a block, each with the line numbers it spans."""
    flat = ""
    owner: list[int] = []
    for number, line in block:
        visible = _HTML_COMMENT.sub("", line)
        piece = _MARKUP.sub("", visible).replace("*", "").replace("`", "") + " "
        flat += piece
        owner.extend([number] * len(piece))
    sentences = []
    start = 0
    for match in [*re.finditer(r"(?<=[.!?])\s+", flat), None]:
        end = match.start() if match else len(flat)
        text = flat[start:end].strip()
        if len(text.split()) >= MIN_RULE_WORDS:
            sentences.append((set(owner[start:end]), text))
        if match:
            start = match.end()
    return sentences


_HEADING = re.compile(r"^\s{0,3}#{1,6}(?:\s|$)")
_ITEM_START = re.compile(r"^\s*(?:>\s*)*(?:[-*+]|\d+[.)])\s")


def _blocks(lines: list[tuple[int, str]]) -> list[list[tuple[int, str]]]:
    """Paragraphs and list items of a document; headings are skipped."""
    blocks: list[list[tuple[int, str]]] = []
    previous = None
    for number, line in lines:
        if not line.strip() or _HEADING.match(line):
            previous = None
            continue
        if _ITEM_START.match(line):
            previous = None
        if previous is not None and number == previous + 1:
            blocks[-1].append((number, line))
        else:
            blocks.append([(number, line)])
        previous = number
    return blocks


def rule_docs(repo: Path) -> dict[str, str]:
    tracked = _git(repo, "-c", "core.quotePath=false", "ls-files", "-z", "--cached",
                   "--others", "--exclude-standard")
    docs = {}
    for rel in filter(None, tracked.split("\0")):
        if not _is_rule_doc(rel):
            continue
        path = repo / rel
        if not path.is_file() or path.is_symlink():
            continue
        try:
            docs[rel] = _normalize(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError):
            continue
    return docs


def check_copied_rules(
    rel: str, lines: list[tuple[int, str]], docs: dict[str, str], repo: Path
) -> list[Finding]:
    """Check every whole sentence of the document that touches a changed line.

    Reading the whole document, not only the changed lines, catches an edit
    to one line of a wrapped sentence that makes the sentence a copy.
    """
    if not _is_rule_doc(rel):
        return []
    try:
        document = (repo / rel).read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return []
    changed = {number for number, _ in lines}
    findings = []
    for block in _blocks(list(enumerate(document, start=1))):
        if not changed & {number for number, _ in block}:
            continue
        text_of = dict(block)
        for spanned, sentence in _sentences(block):
            if not spanned & changed:
                continue
            # A waiver covers only the sentence on whose lines it is written.
            if any(_allowed(text_of[number], "copied-rule") for number in spanned):
                continue
            start = min(spanned & changed)
            needle = _normalize(sentence)
            others = sorted(other for other, text in docs.items()
                            if other != rel and needle in text)
            if others:
                preview = sentence if len(sentence) <= 80 else sentence[:77] + "..."
                findings.append(Finding(
                    rel, start, "copied-rule",
                    f"sentence also in {', '.join(others[:3])}: \"{preview}\"",
                ))
    return findings


def lint(repo: Path, base: str) -> list[Finding]:
    changes = added_lines(repo, base)
    docs = rule_docs(repo) if any(_is_rule_doc(rel) for rel in changes) else {}
    findings: list[Finding] = []
    for rel in sorted(changes):
        findings.extend(check_python(rel, changes[rel]))
        findings.extend(check_copied_rules(rel, changes[rel], docs, repo))
    return findings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("--base", default="origin/main",
                        help="ref the branch is compared with (default: origin/main)")
    parser.add_argument("--repo", type=Path, default=Path.cwd(),
                        help="repository to lint (default: current directory)")
    args = parser.parse_args(argv)
    try:
        root = Path(_git(args.repo, "rev-parse", "--show-toplevel").strip())
        findings = lint(root, args.base)
    except GitError as error:
        print(f"develop_lint: {error}", file=sys.stderr)
        return 2
    for finding in findings:
        print(finding.render())
    if findings:
        print(f"{len(findings)} finding(s). Fix them, or explain each in the PR "
              "and suppress it with `develop-lint: allow <rule>`.")
        return 1
    print("develop_lint: no findings.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
