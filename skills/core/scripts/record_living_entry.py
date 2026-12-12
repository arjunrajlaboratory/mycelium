#!/usr/bin/env python3
"""Schema-validated write-side helper and linter for `.living/` entries.

Normalizes learnings, decisions, and findings at write time so agents emit
predictable structure (explicit 1-line Rule, clean scope/anchors, unambiguous
Supersedes links) rather than relying on fragile free-form prose heuristics.

Stdlib-only and Python 3.9+ compatible.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import stat
import sys
from typing import Any

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import markdown_fences as fences  # noqa: E402
import memory_index as mi  # noqa: E402
from mycelium_locks import (  # noqa: E402
    LockError,
    coordination_root_for,
    durable_path_lock,
    preflight_target,
)

VALID_CATEGORIES = ("gotcha", "edge-case", "insight", "failure", "tip")
VALID_MITIGATIONS = ("structural", "convention", "ambient-awareness")
VALID_DECISION_STATUSES = ("active", "provisional", "held", "shelved", "rejected")
VALID_FINDING_STATUSES = ("preliminary", "supported", "robust", "contradicted")
VALID_DIRECTIONS = ("supports", "contradicts", "refines")
VALID_GLOBAL_DOMAINS = (
    "python-patterns",
    "debugging-patterns",
    "external-apis",
    "data-pipelines",
    "testing-patterns",
    "git-workflows",
    "environment-setup",
    "figure-standards",
    "scientific-analysis",
    "llm-patterns",
    "writing-conventions",
    "publishing-workflows",
    "spatial-biology",
    "data-formats",
    "architecture-patterns",
    "output-workflows",
    "documentation",
    "visualization",
    "conventions",
)
_GLOBAL_DOMAIN_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,40}$")

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_POSITIONAL_ID_RE = re.compile(r"\b[LD]-(?:legacy-|bullet-)?\d+\b", re.IGNORECASE)
_AMBIGUOUS_NONE_RE = re.compile(
    r"^(?:none|n/?a|no|nothing|null)\b\s*[;,:]\s*\S+", re.IGNORECASE
)
_PRESCRIPTIVE_KEYS = (
    "rule", "operational rule", "general principle", "correction",
    "actual root cause", "root cause", "fix", "resolution",
    "bottom line", "key rule", "takeaway", "implication", "implications",
)


def _today_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _clean_line(val: str, field_name: str, *, allow_empty: bool = False) -> str:
    cleaned = re.sub(r"\s+", " ", val).strip()
    if not cleaned and not allow_empty:
        raise ValueError(f"{field_name} must not be empty")
    return cleaned


def _validate_date(date_str: str) -> str:
    d = date_str.strip()
    if not _DATE_RE.match(d):
        raise ValueError(f"Invalid YYYY-MM-DD date: {date_str!r}")
    try:
        datetime.strptime(d, "%Y-%m-%d")
    except ValueError:
        raise ValueError(f"Invalid YYYY-MM-DD date: {date_str!r}") from None
    return d


def _normalize_anchor_arg(raw: str, repo_root: Path) -> str:
    s = raw.strip().strip("`'\"")
    if not s:
        return ""
    p = Path(s)
    if p.is_absolute():
        try:
            s = p.resolve().relative_to(repo_root.resolve()).as_posix()
        except ValueError:
            s = s.replace("\\", "/")
    else:
        s = s.replace("\\", "/")
    while s.startswith("./"):
        s = s[2:]
    return s


def _validate_supersedes(raw: str, *, forbid_positional: bool) -> str:
    val = _clean_line(raw, "--supersedes", allow_empty=True)
    if not val:
        return "none"
    if _AMBIGUOUS_NONE_RE.match(val):
        raise ValueError(
            "Ambiguous --supersedes value starting with 'none; ...': "
            "use --supersedes 'none' and pass additive links via --related."
        )
    if forbid_positional and val.lower() not in {"none", "n/a", "-"}:
        if _POSITIONAL_ID_RE.search(val):
            raise ValueError(
                "Positional ID (e.g. D-7) is forbidden in decision --supersedes; "
                "cite exact '[YYYY-MM-DD] Heading Title' per decision-status.md."
            )
    return val


def _ensure_regular_living_file(target: Path, header_text: str) -> None:
    living = target.parent
    if living.is_symlink():
        raise LockError(f"Refusing symlinked .living directory: {living}")
    if not living.exists():
        living.mkdir(parents=True, exist_ok=True)
    if living.is_symlink() or not living.is_dir():
        raise LockError(f"Unsafe .living path: {living}")
    if target.is_symlink():
        raise LockError(f"Refusing symlinked target file: {target}")
    if target.exists():
        st = target.lstat()
        if not stat.S_ISREG(st.st_mode):
            raise LockError(f"Unsafe non-regular target file: {target}")


def _refresh_index_if_present(living_dir: Path) -> None:
    """Eagerly rebuild existing `.mycelium/memory-index.sqlite` fail-open."""
    try:
        db_p = mi.default_db_path(living_dir)
        if db_p.is_file() and not db_p.is_symlink():
            mi.build_index(living_dir, db_p)
    except Exception:
        pass


def _closing_fence(text: str) -> str:
    """The line that closes a code fence left open at the end of ``text``, or ""."""
    if text.startswith("﻿"):
        text = text[1:]
    fence: fences.Fence | None = None
    for line in text.splitlines():
        if fence is not None:
            if fences.closes(line, fence):
                fence = None
            continue
        fence = fences.opening_fence(line)
    if fence is None:
        return ""
    prefix = "> " * fence.quote_depth
    prefix += " " * max(0, fence.column - fences.visual_column(prefix))
    closer = prefix + fence.marker
    if not fences.closes(closer, fence):  # pragma: no cover - defensive
        raise ValueError("The file ends inside a code fence that could not be closed; close it, then record again.")
    return closer


def append_in_place(
    target: Path,
    default_header: str,
    block: str,
    *,
    root: Path,
    existing: str | None = None,
    default_mode: int = 0o644,
) -> int:
    """Append ``block`` to ``target`` with one O_APPEND write, never rewriting it.

    The caller holds ``durable_path_lock``, but that lock only orders our own
    writers: agents also append to these files with ``printf >>``. Reading the
    file and replacing it would drop any such append that lands in between, so
    the existing bytes are never rewritten. A missing file is created with
    ``default_header`` and ``default_mode``; an existing file keeps its mode and
    any byte-order mark. ``existing`` is the caller's read of the file, used
    only to decide the separator. Returns the 1-based line where ``block`` starts.
    """
    target = Path(os.path.abspath(target))
    preflight_target(target, Path(os.path.abspath(root)))
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    created = False
    try:
        fd = os.open(target, os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_EXCL | nofollow, default_mode)
        created = True
    except FileExistsError:
        fd = os.open(target, os.O_RDWR | os.O_APPEND | nofollow)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise LockError(f"Unsafe non-regular target file: {target}")
        if st.st_nlink != 1:
            # An in-place append would also change every other name for these
            # bytes (another checkout, a backup); the old replace detached it.
            raise LockError(
                f"Refusing hard-linked target file: {target} "
                "(copy it to break the link, then record again)"
            )
        if created:
            os.fchmod(fd, default_mode)
            prior = ""
            head = default_header
        else:
            prior = existing if existing is not None else os.pread(fd, st.st_size, 0).decode("utf-8", errors="replace")
            head = ""
        if head and not head.endswith("\n"):
            head += "\n"
        has_content = bool((prior + head).strip())
        # Re-read the file right before writing: something may have been
        # appended since ``existing`` was read.
        size_now = os.fstat(fd).st_size
        current = os.pread(fd, size_now, 0) if size_now else b""
        last = current[-1:]
        lead = "\n" if last and last != b"\n" else ""
        # A code fence left open at the end would swallow the new entry, so it
        # is closed first. An unclosed fence already runs to the end of the
        # file, so closing it there changes nothing above it.
        closer = _closing_fence(current.decode("utf-8", errors="replace"))
        if closer:
            lead += f"{closer}\n"
        separator = "\n" if has_content else ""
        data = f"{lead}{head}{separator}{block.rstrip()}\n".encode("utf-8")
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            view = view[written:]
        os.fsync(fd)
        end = os.lseek(fd, 0, os.SEEK_CUR)
        start_offset = end - len(data)
        before = os.pread(fd, start_offset, 0) if start_offset > 0 else b""
        prefix_len = len(f"{lead}{head}{separator}".encode("utf-8"))
        start_line = before.count(b"\n") + data[:prefix_len].count(b"\n") + 1
    finally:
        os.close(fd)
    if created:
        directory_fd = os.open(target.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    return start_line


def _append_markdown_entry(target: Path, default_header: str, block: str) -> int:
    """Append a normalized markdown entry in place under durable_path_lock."""
    _ensure_regular_living_file(target, default_header)
    root = coordination_root_for(target)
    with durable_path_lock(target, root=root):
        if target.is_symlink():
            raise LockError(f"Refusing symlinked target file: {target}")
        existing: str | None = None
        if target.exists():
            st = target.lstat()
            if not stat.S_ISREG(st.st_mode):
                raise LockError(f"Unsafe non-regular target file: {target}")
            existing = target.read_text(encoding="utf-8")
        return append_in_place(target, default_header, block, root=root, existing=existing)


def record_learning(
    living_dir: Path,
    *,
    title: str,
    category: str,
    rule: str,
    what_happened: str,
    why_it_matters: str,
    resolution: str = "",
    applies_when: str = "",
    not_applies_when: str = "",
    anchors: list[str] | None = None,
    tags: list[str] | None = None,
    mitigation_type: str = "ambient-awareness",
    candidate: str = "",
    supersedes: str = "",
    related: str = "",
    source: str = "",
    date: str | None = None,
) -> dict[str, Any]:
    mi._validate_living_dir(living_dir)
    if category not in VALID_CATEGORIES:
        raise ValueError(f"Invalid --category {category!r}; choose from {VALID_CATEGORIES}")
    if mitigation_type not in VALID_MITIGATIONS:
        raise ValueError(
            f"Invalid --mitigation-type {mitigation_type!r}; choose from {VALID_MITIGATIONS}"
        )

    use_date = _validate_date(date or _today_utc())
    c_title = _clean_line(title, "--title")
    c_rule = _clean_line(rule, "--rule")
    c_what = _clean_line(what_happened, "--what-happened")
    c_why = _clean_line(why_it_matters, "--why-it-matters")
    c_res = _clean_line(resolution, "--resolution", allow_empty=True)
    c_app = _clean_line(applies_when, "--applies-when", allow_empty=True)
    c_not_app = _clean_line(not_applies_when, "--not-applies-when", allow_empty=True)
    c_cand = _clean_line(candidate, "--candidate", allow_empty=True)
    c_sup = _validate_supersedes(supersedes, forbid_positional=False) if supersedes else ""
    c_rel = _clean_line(related, "--related", allow_empty=True)
    c_src = _clean_line(source, "--source", allow_empty=True)

    repo_root = living_dir.resolve().parent
    norm_anchors = [
        a for a in (_normalize_anchor_arg(x, repo_root) for x in (anchors or [])) if a
    ]
    clean_tags = [t.strip().strip("#") for t in (tags or []) if t.strip()]

    lines = [
        f"### [{use_date}] {c_title}",
        "",
        f"**Category**: {category}",
        f"**Rule**: {c_rule}",
    ]
    if c_app:
        lines.append(f"**Applies when**: {c_app}")
    if c_not_app:
        lines.append(f"**Does NOT apply when**: {c_not_app}")
    if norm_anchors:
        lines.append("**Anchors**: " + ", ".join(f"`{a}`" for a in norm_anchors))
    if c_sup and c_sup.lower() != "none":
        lines.append(f"**Supersedes**: {c_sup}")
    if c_rel:
        lines.append(f"**Related**: {c_rel}")
    lines.extend(
        [
            "",
            f"**What happened**: {c_what}",
            "",
            f"**Why it matters**: {c_why}",
        ]
    )
    if c_res:
        lines.extend(["", f"**Resolution**: {c_res}"])
    if clean_tags:
        lines.extend(["", "**Tags**: [" + ", ".join(clean_tags) + "]"])
    lines.extend(["", f"**mitigation_type**: {mitigation_type}"])
    if c_cand:
        lines.extend(["", f"**structural_mitigation_candidate**: {c_cand}"])
    if c_src:
        lines.extend(["", f"source: {c_src}"])

    target = living_dir / "learnings.md"
    line_no = _append_markdown_entry(target, "# Learnings\n", "\n".join(lines))
    _refresh_index_if_present(living_dir)
    return {
        "kind": "learning",
        "path": str(target),
        "line_no": line_no,
        "heading": f"### [{use_date}] {c_title}",
        "anchors": norm_anchors,
        "tags": clean_tags,
    }


def record_decision(
    living_dir: Path,
    *,
    title: str,
    context: str,
    decision: str,
    status: str = "active",
    supersedes: str = "none",
    related: str = "",
    scope: str = "",
    revisit_when: str = "",
    resolved_by: str = "",
    alternatives: list[str] | None = None,
    rationale: str = "",
    consequences: str = "",
    tags: list[str] | None = None,
    date: str | None = None,
) -> dict[str, Any]:
    mi._validate_living_dir(living_dir)
    if status not in VALID_DECISION_STATUSES:
        raise ValueError(
            f"Invalid --status {status!r}; choose from {VALID_DECISION_STATUSES}"
        )

    use_date = _validate_date(date or _today_utc())
    c_title = _clean_line(title, "--title")
    c_ctx = _clean_line(context, "--context")
    c_dec = _clean_line(decision, "--decision")
    c_sup = _validate_supersedes(supersedes, forbid_positional=True)
    c_rel = _clean_line(related, "--related", allow_empty=True)
    c_scope = _clean_line(scope, "--scope", allow_empty=True) or "Project-wide unless narrowed."
    c_rev = _clean_line(revisit_when, "--revisit-when", allow_empty=True) or "New evidence invalidates the rationale."
    c_res_by = _clean_line(resolved_by, "--resolved-by", allow_empty=True)
    c_rat = _clean_line(rationale, "--rationale", allow_empty=True)
    c_cons = _clean_line(consequences, "--consequences", allow_empty=True)
    clean_tags = [t.strip().strip("#") for t in (tags or []) if t.strip()]

    lines = [
        f"### [{use_date}] {c_title}",
        "",
        f"**Context**: {c_ctx}",
        "",
        f"**Decision**: {c_dec}",
        "",
        f"**Status**: {status}",
        "",
        f"**Supersedes**: {c_sup}",
    ]
    if c_rel:
        lines.extend(["", f"**Related**: {c_rel}"])
    lines.extend(
        [
            "",
            f"**Scope**: {c_scope}",
            "",
            f"**Revisit when**: {c_rev}",
        ]
    )
    if c_res_by:
        lines.extend(["", f"**Resolved-by**: {c_res_by}"])
    if alternatives:
        lines.extend(["", "**Alternatives considered**:"])
        for alt in alternatives:
            c_alt = _clean_line(alt, "--alternative")
            lines.append(f"- {c_alt}")
    if c_rat:
        lines.extend(["", f"**Rationale**: {c_rat}"])
    if c_cons:
        lines.extend(["", f"**Consequences**: {c_cons}"])
    if clean_tags:
        lines.extend(["", "**Tags**: [" + ", ".join(clean_tags) + "]"])

    target = living_dir / "decisions.md"
    line_no = _append_markdown_entry(target, "# Decisions\n", "\n".join(lines))
    _refresh_index_if_present(living_dir)
    return {
        "kind": "decision",
        "path": str(target),
        "line_no": line_no,
        "heading": f"### [{use_date}] {c_title}",
        "status": status,
        "supersedes": c_sup,
    }


_F_HEADING_RE = re.compile(r"^##\s+F-(\d+)\b")


def _max_finding_number(living_dir: Path) -> int:
    """Highest F-NNN authored in any topic file of this project's findings/."""
    best = 0
    for path in mi._iter_finding_files(living_dir):
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        for line, fenced in fences.mark_fenced(lines):
            m = None if fenced else _F_HEADING_RE.match(line)
            if m:
                best = max(best, int(m.group(1)))
    return best


def record_finding(
    living_dir: Path,
    *,
    topic: str,
    claim: str,
    implications: str,
    status: str = "preliminary",
    tags: list[str] | None = None,
    session: str = "manual",
    dataset: str = "repo",
    project: str = "",
    result: str = "",
    direction: str = "supports",
    date: str | None = None,
    description: str = "",
) -> dict[str, Any]:
    mi._validate_living_dir(living_dir)
    if status not in VALID_FINDING_STATUSES:
        raise ValueError(
            f"Invalid --status {status!r}; choose from {VALID_FINDING_STATUSES}"
        )
    if direction not in VALID_DIRECTIONS:
        raise ValueError(
            f"Invalid --direction {direction!r}; choose from {VALID_DIRECTIONS}"
        )

    slug = re.sub(r"[^a-z0-9_-]+", "-", topic.strip().lower()).strip("-")
    if not slug:
        raise ValueError("--topic must produce a non-empty slug")
    use_date = _validate_date(date or _today_utc())

    def _cell(val: str, fallback: str = "-") -> str:
        # The fallback is escaped too: a `|` in it would split the table row.
        for raw in (val, fallback):
            s = re.sub(r"\s+", " ", raw).strip().replace("|", "/")
            if s:
                return s
        return "-"

    c_claim = _clean_line(claim, "--claim")
    c_imp = _clean_line(implications, "--implications")
    clean_tags = [t.strip().strip("#") for t in (tags or []) if t.strip()]
    proj_name = project.strip() or living_dir.resolve().parent.name

    findings_dir = living_dir / "findings"
    if findings_dir.is_symlink():
        raise LockError(f"Refusing symlinked findings directory: {findings_dir}")
    findings_dir.mkdir(parents=True, exist_ok=True)
    target = findings_dir / f"{slug}.md"
    if target.is_symlink():
        raise LockError(f"Refusing symlinked findings topic file: {target}")

    header = (
        f"---\n"
        f"topic: {slug}\n"
        f"description: {_cell(description, f'Empirical findings on {slug}')}\n"
        f"last_updated: {use_date}\n"
        f"status: active\n"
        f"---\n\n"
        f"# {slug}\n"
    )
    root = coordination_root_for(target)
    # Finding IDs are project-wide (FINDINGS_REGISTRY.md is keyed by F-NNN), so
    # every finding writer takes one lock for the findings directory first.
    with durable_path_lock(findings_dir / ".finding-ids", root=root), durable_path_lock(target, root=root):
        existing_text: str | None = None
        if target.exists():
            st = target.lstat()
            if not stat.S_ISREG(st.st_mode):
                raise LockError(f"Unsafe non-regular findings file: {target}")
            existing_text = target.read_text(encoding="utf-8")

        next_num = _max_finding_number(living_dir) + 1
        fid = f"F-{next_num:03d}"

        block_lines = [
            f"## {fid}: {mi._clip_word(c_claim, 100)}",
            f"**Status:** {status}",
            f"**Claim:** {c_claim}",
            f"**Implications:** {c_imp}",
            "**Tags:** " + (", ".join(clean_tags) if clean_tags else slug),
            "",
            "### Evidence Ledger",
            "| Date | Run/Session | Dataset | Project | Result | Direction |",
            "|------|-------------|---------|---------|--------|-----------|",
            f"| {use_date} | {_cell(session)} | {_cell(dataset)} | {_cell(proj_name)} | {_cell(result, c_claim)} | {direction} |",
        ]
        start_line = append_in_place(
            target, header, "\n".join(block_lines), root=root, existing=existing_text
        )

    _refresh_index_if_present(living_dir)
    return {
        "kind": "finding",
        "finding_id": fid,
        "path": str(target),
        "line_no": start_line,
        "status": status,
    }


_PRIVATE_GLOBAL_REASONS = {
    "absolute_path": "it names a filesystem path or a non-public URL",
    "names_a_project": "it names this project",
}


def _current_project_names(start: Path) -> list[str]:
    """Names of the projects around ``start``: every enclosing directory with a
    `.living/`, and the main checkout of a worktree among them."""
    import federated_recall as fr

    names: list[str] = []
    home = Path.home().resolve()
    here = start.resolve()
    for directory in (here, *here.parents):
        if directory == home:
            break
        if not (directory / ".living").is_dir():
            continue
        names.append(directory.name)
        main = fr._claude_worktree_main(directory)
        if main is not None:
            names.append(main.name)
        common = fr._git_common_dir(directory)
        if common is not None and common.name == ".git":
            names.append(common.parent.name)
    return list(dict.fromkeys(n for n in names if n))


def load_promotion_candidate(path: Path, candidate_id: str) -> dict[str, str]:
    """One candidate from the daily audit's candidates file: its exact title,
    source root and store, so none of them passes through a shell. The file
    must be this user's regular file, not a symlink, in a directory that is
    this user's and not a symlink; the id must be in it exactly."""
    path = Path(path).absolute()
    try:
        parent = os.lstat(path.parent)
    except OSError as exc:
        raise ValueError(f"Cannot read --candidates-file {path}: {exc}") from exc
    if (stat.S_ISLNK(parent.st_mode) or not stat.S_ISDIR(parent.st_mode)
            or parent.st_uid != os.getuid()):
        raise ValueError(f"Refusing --candidates-file in a symlinked or foreign directory: {path}")
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError as exc:
        raise ValueError(f"Refusing --candidates-file {path}: {exc}") from exc
    with os.fdopen(fd, "rb") as handle:
        st = os.fstat(handle.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            raise ValueError(f"Refusing --candidates-file that is not this user's regular file: {path}")
        try:
            data = json.loads(handle.read().decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"Unreadable --candidates-file {path}: {exc}") from exc
    rows = data.get("candidates") if isinstance(data, dict) else None
    for row in rows if isinstance(rows, list) else []:
        if isinstance(row, dict) and row.get("id") == candidate_id:
            if not all(isinstance(row.get(k), str) and row.get(k)
                       for k in ("title", "source_root", "global_dir")):
                raise ValueError(f"Malformed candidate {candidate_id!r} in {path}")
            store = Path(os.path.realpath(row["global_dir"]))
            real = Path(os.path.realpath(path))
            if real == store or store in real.parents:
                raise ValueError(f"Refusing --candidates-file inside the knowledge store {store}: {path}")
            return row
    raise ValueError(f"--candidate {candidate_id!r} is not in {path}")


def refuse_private_global_text(fields: list[str], project_names: list[str]) -> None:
    """Raise ValueError when text bound for the shared global store names a
    filesystem path, a non-public URL or one of ``project_names``.

    The same check promotion applies (federated_recall), so an entry an agent
    writes directly cannot carry what a promoted one may not.
    """
    import federated_recall as fr

    reason = fr.private_text_reason("\n".join(f for f in fields if f), project_names)
    if reason:
        raise ValueError(
            f"refusing to write to the global store: {_PRIVATE_GLOBAL_REASONS.get(reason, reason)} "
            f"({reason}). Describe the pattern and its evidence generically, then record again."
        )


def record_global_learning(
    global_dir: Path | None = None,
    *,
    domain: str,
    title: str,
    what: str,
    evidence: str,
    when_useful: str,
    scope: str = "cross-project",
    status: str = "unreviewed",
    tags: list[str] | None = None,
    promoted_by: str = "mycelium",
    date: str | None = None,
    last_validated: str | None = None,
) -> dict[str, Any]:
    """Append a deduplicated domain-file learning to global `~/.mycelium/knowledge/`.

    `date` is the heading date (part of the entry's identity); `last_validated`
    defaults to it. A title already in the store under any status (including
    superseded, rejected or held ones) is never appended again.
    """
    import federated_recall as fr

    raw_dom = domain.strip().lower()
    if raw_dom.endswith(".md"):
        raw_dom = raw_dom[:-3]
    if raw_dom not in VALID_GLOBAL_DOMAINS and not _GLOBAL_DOMAIN_RE.match(raw_dom):
        raise ValueError(f"Invalid global --domain {domain!r}")

    # Same resolution as promotion: --global-dir, then MYCELIUM_GLOBAL_KNOWLEDGE_DIR /
    # MYCELIUM_KNOWLEDGE_DIR, then ~/.mycelium/knowledge.
    target_dir = fr.global_knowledge_dir_candidate(global_dir)
    # The rule recall and the daily audit share: an entry written under a
    # linked ancestor would be one they never read.
    linked = fr.global_store_symlink(target_dir)
    if linked is not None:
        raise LockError(f"Refusing symlinked global knowledge path: {linked}")
    target_dir.mkdir(parents=True, exist_ok=True)
    resolved_gdir = target_dir.resolve()
    target = resolved_gdir / f"{raw_dom}.md"
    if target.is_symlink():
        raise LockError(f"Refusing symlinked global file: {target}")

    use_date = _validate_date(date or _today_utc())
    validated_date = _validate_date(last_validated) if last_validated else use_date
    c_title = _clean_line(title, "--title")
    c_what = _clean_line(what, "--what")
    c_ev = _clean_line(evidence, "--evidence")
    c_when = _clean_line(when_useful, "--when-useful")
    c_scope = _clean_line(scope, "--scope", allow_empty=True) or "cross-project"
    c_status = _clean_line(status, "--status", allow_empty=True) or "unreviewed"
    clean_tags = [t.strip().strip("#") for t in (tags or []) if t.strip()]

    # Title-level deduplication and append inside a directory-wide global write lock
    new_key = fr._norm_title_key(c_title)
    lines = [
        f"### [{use_date}] {c_title}",
        "",
        f"**What:** {c_what}",
        f"**Evidence:** {c_ev}",
        f"**When useful:** {c_when}",
        f"**Scope:** {c_scope}",
        f"**Status:** {c_status}",
        f"**Last validated:** {validated_date}",
        f"**Promoted:** {promoted_by}",
    ]
    if clean_tags:
        lines.append("**Tags:** " + ", ".join(clean_tags))
    block = "\n".join(lines)

    default_hdr = f"# {raw_dom.replace('-', ' ').title()}\n"
    lock_root = resolved_gdir.parent
    # The same lock triage-global holds for its whole read-classify-write.
    global_lock_path = fr.global_write_lock_path(resolved_gdir)
    with durable_path_lock(global_lock_path, root=lock_root):
        existing_entries = fr.parse_global_knowledge(resolved_gdir)
        for ex in existing_entries:
            if fr._norm_title_key(str(ex.get("title") or "")) == new_key:
                return {
                    "kind": "global",
                    "status": "duplicate",
                    "skipped": True,
                    "existing_id": ex["entry_id"],
                    "domain": raw_dom,
                    "title": c_title,
                    "path": str(resolved_gdir / f"{ex['domain']}.md"),
                }

        existing: str | None = None
        if target.exists():
            st = target.lstat()
            if not stat.S_ISREG(st.st_mode):
                raise LockError(f"Unsafe non-regular global file: {target}")
            existing = target.read_text(encoding="utf-8")
        line_no = append_in_place(target, default_hdr, block, root=lock_root, existing=existing)

    try:
        gdb = fr.default_global_db_path(resolved_gdir)
        if gdb.is_file() and not gdb.is_symlink():
            fr.build_global_index(resolved_gdir, db_path=gdb, force=True)
    except Exception:
        pass

    return {
        "kind": "global",
        "status": "recorded",
        "skipped": False,
        "domain": raw_dom,
        "path": str(target),
        "line_no": line_no,
        "heading": f"### [{use_date}] {c_title}",
    }


def validate_living(living_dir: Path) -> dict[str, Any]:
    """Audit `.living/` markdown logs for structural and semantic write drift."""
    issues: list[dict[str, Any]] = []

    def add_issue(severity: str, code: str, file_name: str, line: int, message: str) -> None:
        issues.append(
            {
                "severity": severity,
                "code": code,
                "file": file_name,
                "line": line,
                "message": message,
            }
        )

    if living_dir.is_symlink():
        add_issue("error", "symlink_violation", ".living", 0, f"Symlinked directory: {living_dir}")
        return {"valid": False, "error_count": 1, "warning_count": 0, "issues": issues}

    if not living_dir.is_dir():
        add_issue("error", "missing_living_dir", ".living", 0, f"Directory not found: {living_dir}")
        return {"valid": False, "error_count": 1, "warning_count": 0, "issues": issues}

    for fname, prefix in (("learnings.md", "L"), ("decisions.md", "D")):
        fpath = living_dir / fname
        if fpath.is_symlink():
            add_issue("error", "symlink_violation", fname, 0, f"Symlinked file refused: {fpath}")
            continue
        if not fpath.is_file():
            continue

        raw_lines = fpath.read_text(encoding="utf-8", errors="replace").splitlines()
        unclosed = fences.unclosed_fence_line(raw_lines)
        if unclosed is not None:
            add_issue(
                "warning",
                "unclosed_code_fence",
                fname,
                unclosed,
                f"Code fence opened at line {unclosed} is never closed",
            )

        entries, stats = mi._parse_single_file(fpath, fname.replace(".md", ""), prefix)

        # Identify non-canonical H2 entries and bullet-dated items via parsed IDs
        for e in entries:
            eid = e["entry_id"]
            if "-legacy-" in eid:
                add_issue(
                    "warning",
                    "non_canonical_h2_entry",
                    fname,
                    e["line_no"],
                    f"Entry uses '##' instead of canonical '### [YYYY-MM-DD] ...': {e['raw_heading'][:80]}",
                )
            elif "-bullet-" in eid:
                add_issue(
                    "warning",
                    "bullet_dated_learning",
                    fname,
                    e["line_no"],
                    f"Standalone dated bullet instead of canonical '### [YYYY-MM-DD]' entry: {e['title'][:80]}",
                )

            body_lines = e["body"].splitlines()[1:]
            if fname == "learnings.md" and eid.startswith("L-") and "-bullet-" not in eid:
                fields = mi._collect_bold_fields(body_lines)
                has_prescriptive = any(
                    any(h in k for h in _PRESCRIPTIVE_KEYS) for k, _ in fields
                )
                if not has_prescriptive:
                    add_issue(
                        "warning",
                        "missing_rule_summary",
                        fname,
                        e["line_no"],
                        f"Learning '{e['title'][:70]}' lacks an explicit **Rule** / **Resolution** / **Fix** field",
                    )

            for offset, ln, indent in fences.visible_lines(body_lines):
                if indent >= 4:
                    continue
                lm = mi._SUPERSEDES_LINE_RE.match(ln)
                if not lm:
                    continue
                sval = lm.group(1).strip()
                abs_line = e["line_no"] + offset + 1
                if _AMBIGUOUS_NONE_RE.match(sval):
                    add_issue(
                        "error",
                        "ambiguous_supersedes_negation",
                        fname,
                        abs_line,
                        f"Ambiguous **Supersedes** begins with negation followed by text: {sval[:80]}",
                    )
                if fname == "decisions.md" and sval.lower() not in {"none", "n/a", "-"}:
                    if not mi._NEGATION_PREFIX_RE.match(sval) and _POSITIONAL_ID_RE.search(sval):
                        add_issue(
                            "warning",
                            "positional_supersedes_id",
                            fname,
                            abs_line,
                            f"Decision **Supersedes** cites positional ID instead of '[YYYY-MM-DD] Title': {sval[:80]}",
                        )

        if stats["skipped_sections"] > 0:
            add_issue(
                "warning",
                "skipped_short_h2_sections",
                fname,
                0,
                f"{stats['skipped_sections']} short non-boilerplate '##' section(s) skipped",
            )

    findings_dir = living_dir / "findings"
    if findings_dir.is_symlink():
        add_issue("error", "symlink_violation", "findings", 0, f"Symlinked findings dir: {findings_dir}")
    elif findings_dir.is_dir():
        for tf in sorted(findings_dir.glob("*.md")):
            if tf.name in {"INDEX.md", "FINDINGS_REGISTRY.md"}:
                continue
            if tf.is_symlink():
                add_issue("error", "symlink_violation", f"findings/{tf.name}", 0, f"Symlinked topic file: {tf}")
                continue
            unclosed = fences.unclosed_fence_line(
                tf.read_text(encoding="utf-8", errors="replace").splitlines()
            )
            if unclosed is not None:
                add_issue(
                    "warning",
                    "unclosed_code_fence",
                    f"findings/{tf.name}",
                    unclosed,
                    f"Unclosed code fence at line {unclosed}",
                )

    err_cnt = sum(1 for i in issues if i["severity"] == "error")
    warn_cnt = sum(1 for i in issues if i["severity"] == "warning")
    return {
        "valid": err_cnt == 0,
        "error_count": err_cnt,
        "warning_count": warn_cnt,
        "issues": issues,
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Schema-validated write-side entry recorder and linter for .living/."
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_l = sub.add_parser("learning", help="Append a canonical learning entry.")
    p_l.add_argument("--living-dir", required=True, type=Path)
    p_l.add_argument("--title", required=True)
    p_l.add_argument("--category", required=True, choices=VALID_CATEGORIES)
    p_l.add_argument("--rule", required=True)
    p_l.add_argument("--what-happened", required=True)
    p_l.add_argument("--why-it-matters", required=True)
    p_l.add_argument("--resolution", default="")
    p_l.add_argument("--applies-when", default="")
    p_l.add_argument("--not-applies-when", default="")
    p_l.add_argument("--anchor", dest="anchors", action="append", default=[])
    p_l.add_argument("--tag", dest="tags", action="append", default=[])
    p_l.add_argument("--mitigation-type", default="ambient-awareness", choices=VALID_MITIGATIONS)
    p_l.add_argument("--candidate", default="")
    p_l.add_argument("--supersedes", default="")
    p_l.add_argument("--related", default="")
    p_l.add_argument("--source", default="")
    p_l.add_argument("--date", default=None)
    p_l.add_argument("--json", action="store_true")

    p_d = sub.add_parser("decision", help="Append a canonical decision entry.")
    p_d.add_argument("--living-dir", required=True, type=Path)
    p_d.add_argument("--title", required=True)
    p_d.add_argument("--context", required=True)
    p_d.add_argument("--decision", required=True)
    p_d.add_argument("--status", default="active", choices=VALID_DECISION_STATUSES)
    p_d.add_argument("--supersedes", default="none")
    p_d.add_argument("--related", default="")
    p_d.add_argument("--scope", default="")
    p_d.add_argument("--revisit-when", default="")
    p_d.add_argument("--resolved-by", default="")
    p_d.add_argument("--alternative", dest="alternatives", action="append", default=[])
    p_d.add_argument("--rationale", default="")
    p_d.add_argument("--consequences", default="")
    p_d.add_argument("--tag", dest="tags", action="append", default=[])
    p_d.add_argument("--date", default=None)
    p_d.add_argument("--json", action="store_true")

    p_f = sub.add_parser("finding", help="Append a canonical empirical finding entry.")
    p_f.add_argument("--living-dir", required=True, type=Path)
    p_f.add_argument("--topic", required=True)
    p_f.add_argument("--claim", required=True)
    p_f.add_argument("--implications", required=True)
    p_f.add_argument("--status", default="preliminary", choices=VALID_FINDING_STATUSES)
    p_f.add_argument("--tag", dest="tags", action="append", default=[])
    p_f.add_argument("--session", default="manual")
    p_f.add_argument("--dataset", default="repo")
    p_f.add_argument("--project", default="")
    p_f.add_argument("--result", default="")
    p_f.add_argument("--direction", default="supports", choices=VALID_DIRECTIONS)
    p_f.add_argument("--description", default="")
    p_f.add_argument("--date", default=None)
    p_f.add_argument("--json", action="store_true")

    p_v = sub.add_parser("validate", help="Audit .living/ entries for write drift.")
    p_v.add_argument("--living-dir", required=True, type=Path)
    p_v.add_argument("--strict", action="store_true")
    p_v.add_argument("--json", action="store_true")

    p_g = sub.add_parser("global", help="Append a deduplicated global learning to ~/.mycelium/knowledge.")
    p_g.add_argument("--global-dir", type=Path, default=None)
    p_g.add_argument("--domain", required=True)
    p_g.add_argument("--title", default=None,
                     help="Required unless --candidate gives it.")
    p_g.add_argument("--candidate", default=None,
                     help="A daily-audit candidate id: its exact title, source root and store "
                     "come from --candidates-file.")
    p_g.add_argument("--candidates-file", type=Path, default=None)
    p_g.add_argument("--what", required=True)
    p_g.add_argument("--evidence", required=True)
    p_g.add_argument("--when-useful", required=True)
    p_g.add_argument("--scope", default="cross-project")
    p_g.add_argument("--status", default="unreviewed")
    p_g.add_argument("--tag", dest="tags", action="append", default=[])
    p_g.add_argument("--promoted-by", default="mycelium")
    p_g.add_argument("--date", default=None)
    p_g.add_argument(
        "--source-root",
        type=Path,
        default=None,
        help="Root of the project the learning came from, when it is not the working directory; "
        "its project names are refused too.",
    )
    p_g.add_argument("--json", action="store_true")

    args = parser.parse_args()
    try:
        if args.cmd == "learning":
            res = record_learning(
                args.living_dir,
                title=args.title,
                category=args.category,
                rule=args.rule,
                what_happened=args.what_happened,
                why_it_matters=args.why_it_matters,
                resolution=args.resolution,
                applies_when=args.applies_when,
                not_applies_when=args.not_applies_when,
                anchors=args.anchors,
                tags=args.tags,
                mitigation_type=args.mitigation_type,
                candidate=args.candidate,
                supersedes=args.supersedes,
                related=args.related,
                source=args.source,
                date=args.date,
            )
            print(json.dumps(res, indent=2) if args.json else f"Recorded {res['heading']} -> {res['path']}:{res['line_no']}")
        elif args.cmd == "decision":
            res = record_decision(
                args.living_dir,
                title=args.title,
                context=args.context,
                decision=args.decision,
                status=args.status,
                supersedes=args.supersedes,
                related=args.related,
                scope=args.scope,
                revisit_when=args.revisit_when,
                resolved_by=args.resolved_by,
                alternatives=args.alternatives,
                rationale=args.rationale,
                consequences=args.consequences,
                tags=args.tags,
                date=args.date,
            )
            print(json.dumps(res, indent=2) if args.json else f"Recorded {res['heading']} -> {res['path']}:{res['line_no']}")
        elif args.cmd == "finding":
            res = record_finding(
                args.living_dir,
                topic=args.topic,
                claim=args.claim,
                implications=args.implications,
                status=args.status,
                tags=args.tags,
                session=args.session,
                dataset=args.dataset,
                project=args.project,
                result=args.result,
                direction=args.direction,
                description=args.description,
                date=args.date,
            )
            print(json.dumps(res, indent=2) if args.json else f"Recorded {res['finding_id']} -> {res['path']}:{res['line_no']}")
        elif args.cmd == "validate":
            res = validate_living(args.living_dir)
            if args.json:
                print(json.dumps(res, indent=2))
            else:
                print(
                    f"validate: {'OK' if res['valid'] else 'FAILED'} "
                    f"({res['error_count']} errors, {res['warning_count']} warnings)"
                )
                for iss in res["issues"][:25]:
                    print(f"  [{iss['severity']}] {iss['file']}:{iss['line']} {iss['code']}: {iss['message']}")
            if not res["valid"] or (args.strict and res["warning_count"] > 0):
                sys.exit(1)
        elif args.cmd == "global":
            # Agents write the shared store through this command, so it refuses
            # what promotion refuses before anything is written. A learning
            # copied from another project (the audit backfill runs from a parent
            # checkout) names that project with --source-root; its names are
            # checked as well as the ones around the working directory.
            if args.candidate is not None:
                if args.title is not None or args.source_root is not None or args.global_dir is not None:
                    raise ValueError("--candidate takes the title, source root and store from "
                                     "--candidates-file; do not pass --title, --source-root or --global-dir")
                if args.candidates_file is None:
                    raise ValueError("--candidate needs --candidates-file")
                row = load_promotion_candidate(args.candidates_file, args.candidate)
                args.title = row["title"]
                args.source_root = Path(row["source_root"])
                args.global_dir = Path(row["global_dir"])
            elif args.title is None:
                raise ValueError("global needs --title, or --candidate with --candidates-file")
            project_names = _current_project_names(Path.cwd())
            if args.source_root is not None:
                if not args.source_root.is_dir():
                    raise ValueError(f"--source-root must be an existing directory: {args.source_root}")
                project_names += [args.source_root.resolve().name, *_current_project_names(args.source_root)]
            refuse_private_global_text(
                [args.title, args.what, args.evidence, args.when_useful, args.scope, args.promoted_by, *args.tags],
                list(dict.fromkeys(project_names)),
            )
            res = record_global_learning(
                args.global_dir,
                domain=args.domain,
                title=args.title,
                what=args.what,
                evidence=args.evidence,
                when_useful=args.when_useful,
                scope=args.scope,
                status=args.status,
                tags=args.tags,
                promoted_by=args.promoted_by,
                date=args.date,
            )
            if args.json:
                print(json.dumps(res, indent=2))
            elif res.get("skipped"):
                print(f"Skipped duplicate global entry ({res['existing_id']}) at {res['path']}")
            else:
                print(f"Promoted global {res['heading']} -> {res['path']}:{res['line_no']}")
    except (ValueError, LockError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()
