"""Tests for SessionStart additionalContext size capping in mycelium-health.sh."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import date, timedelta
from pathlib import Path

import pytest

pytestmark = pytest.mark.platform

PLUGIN_ROOT = Path(__file__).resolve().parents[3]
HEALTH_HOOK = PLUGIN_ROOT / "skills" / "core" / "hooks" / "mycelium-health.sh"
HOOK_BUDGET = PLUGIN_ROOT / "skills" / "core" / "scripts" / "hook_budget.py"

sys.path.insert(0, str(HOOK_BUDGET.parent))
import hook_budget as hb  # noqa: E402
from finalize_handoff import HANDOFF_SCHEMAS  # noqa: E402


@pytest.fixture(autouse=True)
def fake_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Run every hook against a throwaway HOME with a fresh knowledge audit.

    The hook reads and writes ``~/.mycelium/knowledge/.last-audit``. The real
    home must never be touched, and a stale real stamp must not add the audit
    directive to the context these tests measure.
    """
    home = tmp_path / "home"
    knowledge = home / ".mycelium" / "knowledge"
    knowledge.mkdir(parents=True)
    (knowledge / ".last-audit").write_text(f"{int(time.time())} daily-audit\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    for name in list(os.environ):
        if name.startswith("MYCELIUM_"):
            monkeypatch.delenv(name)
    # Every start launches the store checks detached; wait for them, so one
    # start's audit never overlaps the next start's.
    monkeypatch.setenv("MYCELIUM_KNOWLEDGE_AUDIT_WAIT", "1")
    return home


def _make_audit_due(home: Path, repo: Path) -> None:
    """Leave a knowledge-audit notice pending for the repository's next start.

    A start launches a due audit after its context is out, and the audit's
    notice is shown by the start after it. So: make the audit due, run one
    start that waits for it (MYCELIUM_KNOWLEDGE_AUDIT_WAIT=1), and forget the
    transfer offer that start may have recorded, so the next start shows both.
    """
    store = home / ".mycelium" / "knowledge"
    (store / ".last-audit").write_text(f"{int(time.time()) - 3 * 86400} daily-audit\n", encoding="utf-8")
    _run_health(repo, {"MYCELIUM_KNOWLEDGE_AUDIT_WAIT": "1", "MYCELIUM_SESSION_START_MAX_CHARS": "0"})
    for offered in repo.rglob("transfer-offered"):
        offered.unlink()
    assert list(repo.rglob("knowledge-audit-notice.txt")), "the audit left no notice"


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    (repo / ".living" / "log").mkdir(parents=True, exist_ok=True)
    (repo / ".living" / "findings").mkdir(parents=True, exist_ok=True)
    (repo / ".living" / "decisions.md").write_text("# Decisions\n", encoding="utf-8")
    (repo / ".living" / "conventions.md").write_text("# Conventions\n", encoding="utf-8")
    (repo / ".living" / "learnings.md").write_text("# Learnings\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)


def _run_health(
    repo: Path, env_extra: dict[str, str] | None = None, *, source: str = "startup"
) -> dict:
    env = os.environ.copy()
    if env_extra:
        env.update(env_extra)
    payload = json.dumps({"cwd": str(repo), "source": source, "session_id": "test-cap-1"})
    proc = subprocess.run(
        ["bash", str(HEALTH_HOOK)],
        input=payload,
        text=True,
        capture_output=True,
        cwd=repo,
        env=env,
        check=True,
    )
    return json.loads(proc.stdout)


def test_small_repo_session_start_is_uncut(tmp_path: Path) -> None:
    repo = tmp_path / "small-repo"
    _init_git_repo(repo)
    (repo / ".living" / "learnings.md").write_text(
        "# Learnings\n\n### [2026-11-01] Small entry\n- **Tags:** alpha\nBody text.\n",
        encoding="utf-8",
    )
    out = _run_health(repo)
    ctx = out["hookSpecificOutput"]["additionalContext"]
    assert "MYCELIUM SUMMARY" in ctx
    assert "KNOWLEDGE MAP" in ctx
    assert "[trimmed" not in ctx
    assert len(ctx) <= 6000


def test_oversized_repo_session_start_is_capped_and_keeps_map(tmp_path: Path) -> None:
    meta = tmp_path / "meta"
    (meta / ".living" / "findings").mkdir(parents=True)
    # Create a ~30 KB parent findings INDEX.md like parent/.living/findings/INDEX.md
    big_findings = "# Cross-Project Findings Index\n\n" + "\n".join(
        f"- [Finding {i}](topic-{i}.md): Detailed summary of finding {i} across experiments."
        for i in range(400)
    )
    (meta / ".living" / "findings" / "INDEX.md").write_text(big_findings, encoding="utf-8")

    repo = meta / "subproject"
    _init_git_repo(repo)

    # Create 180 learnings with varied tags so generate_index produces a huge KNOWLEDGE SUMMARY
    entries = ["# Learnings\n"]
    for i in range(180):
        entries.append(
            f"### [2026-11-{(i % 28) + 1:02d}] Learning number {i} about pipeline stage {i}\n"
            f"- **Tags:** topic-{i % 40}, stage-{i % 25}\n"
            f"Details for entry {i}.\n"
        )
    (repo / ".living" / "learnings.md").write_text("\n".join(entries), encoding="utf-8")

    out = _run_health(repo)
    ctx = out["hookSpecificOutput"]["additionalContext"]
    assert len(ctx) <= 6000
    assert "MYCELIUM SUMMARY" in ctx
    assert "KNOWLEDGE MAP" in ctx
    assert "[trimmed" in ctx


def test_custom_budget_env_var_respected(tmp_path: Path) -> None:
    repo = tmp_path / "budget-repo"
    _init_git_repo(repo)
    entries = ["# Learnings\n"] + [
        f"### [2026-11-01] Entry {i}\n- **Tags:** tag-{i % 20}\nBody {i}.\n"
        for i in range(60)
    ]
    (repo / ".living" / "learnings.md").write_text("\n".join(entries), encoding="utf-8")

    out = _run_health(repo, {"MYCELIUM_SESSION_START_MAX_CHARS": "2500"})
    ctx = out["hookSpecificOutput"]["additionalContext"]
    assert len(ctx) <= 2500
    assert "MYCELIUM SUMMARY" in ctx


def test_over_cap_session_log_keeps_only_the_newest_two_rows(tmp_path: Path) -> None:
    repo = tmp_path / "log-repo"
    _init_git_repo(repo)
    slug = "log-repo"
    header = (
        "# Session Log Registry\n\n"
        "| Date | Session ID | Project | Branch | Duration | Files Changed | Summary | Key Outputs | Status | Tags | Log |\n"
        "|------|-----------|---------|--------|----------|---------------|---------|-------------|--------|------|-----|\n"
    )
    rows = [
        f"| 2026-11-0{i} | 2026-11-0{i}-001 | {slug} | main | 1h | 3 | "
        f"ROW-{i} " + "summary text " * 40 + f"| out-{i} | done | tag | log-{i}.md |"
        for i in range(1, 6)
    ]
    (repo / ".living" / "log" / "LOG_REGISTRY.md").write_text(
        header + "\n".join(rows) + "\n", encoding="utf-8"
    )
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "registry"], cwd=repo, check=True)

    full = _run_health(repo, {"MYCELIUM_SESSION_START_MAX_CHARS": "0"})
    full_ctx = full["hookSpecificOutput"]["additionalContext"]
    assert all(f"ROW-{i} " in full_ctx for i in range(1, 6))
    # The hook shows the newest five registry rows; cut just under the full size
    # so the older rows must go and the remaining text still fits.
    cap = len(full_ctx) - 50

    out = _run_health(repo, {"MYCELIUM_SESSION_START_MAX_CHARS": str(cap)})
    ctx = out["hookSpecificOutput"]["additionalContext"]
    assert len(ctx) <= cap
    assert "older rows omitted; full logs: .living/log/" in ctx
    assert "ROW-4 " in ctx and "ROW-5 " in ctx
    assert not any(f"ROW-{i} " in ctx for i in range(1, 4))


def test_hook_reads_the_knowledge_stamp_from_the_fake_home(tmp_path: Path, fake_home: Path) -> None:
    repo = tmp_path / "stamp-repo"
    _init_git_repo(repo)
    _write_tagged_learnings(repo, 3)
    ctx = _run_health(repo)["hookSpecificOutput"]["additionalContext"]
    assert "KNOWLEDGE AUDIT" not in ctx and "KNOWLEDGE PROMOTION" not in ctx
    _make_audit_due(fake_home, repo)
    ctx = _run_health(repo)["hookSpecificOutput"]["additionalContext"]
    assert "KNOWLEDGE PROMOTION:" in ctx
    stamp = (fake_home / ".mycelium" / "knowledge" / ".last-audit").read_text().split()
    assert stamp[1] == "daily-audit" and abs(int(stamp[0]) - time.time()) < 120


def _write_tagged_learnings(repo: Path, count: int) -> None:
    entries = ["# Learnings\n"]
    for i in range(count):
        entries.append(
            f"### [{(date.today() - timedelta(days=i % 10)).isoformat()}] Learning number {i} about stage {i}\n"
            f"- **Tags:** topic-{i % 12}, stage-{i % 7}\n"
            f"Details for entry {i}.\n"
        )
    (repo / ".living" / "learnings.md").write_text("\n".join(entries), encoding="utf-8")


def _write_registry(repo: Path, slug: str, rows: int, row_chars: int = 450) -> None:
    header = (
        "# Session Log Registry\n\n"
        "| Date | Session ID | Project | Branch | Duration | Files Changed | Summary | Key Outputs | Status | Tags | Log |\n"
        "|------|-----------|---------|--------|----------|---------------|---------|-------------|--------|------|-----|\n"
    )
    lines = []
    for i in range(1, rows + 1):
        start = f"| 2026-11-0{i} | 2026-11-0{i}-001 | {slug} | main | 1h | 3 | ROW-{i} "
        end = f"| out-{i} | done | tag | log-{i}.md |"
        lines.append(start + "x" * max(0, row_chars - len(start) - len(end)) + end)
    (repo / ".living" / "log" / "LOG_REGISTRY.md").write_text(
        header + "\n".join(lines) + "\n", encoding="utf-8"
    )


def _deep_dir(tmp_path: Path) -> Path:
    # Cloud-synced lab folders give long absolute paths, and the fixed
    # directives repeat them; keep the scenario over budget on any machine.
    return (
        tmp_path
        / "Shared drives with the lab group for long running studies"
        / "projects started in 2026 by the whole team for the review"
        / "an analysis folder whose name describes the experiment well"
    )


def test_advisory_blocks_are_shortened_before_the_map_is_cut(
    tmp_path: Path, fake_home: Path
) -> None:
    # A meta-project whose daily audit and cross-project transfer are both
    # due. Their fixed directives sit near the head of the context, so a
    # head-keeping hard cut used to drop the summary and the map at the tail.
    meta = _deep_dir(tmp_path) / "meta"
    (meta / ".living" / "findings").mkdir(parents=True)
    (meta / ".living" / "findings" / "INDEX.md").write_text(
        "# Cross-Project Findings Index\n\n"
        + "\n".join(f"- [Finding {i}](topic-{i}.md): Summary of finding {i}." for i in range(60)),
        encoding="utf-8",
    )
    repo = meta / "subproject"
    _init_git_repo(repo)
    _write_tagged_learnings(repo, 60)
    _write_registry(repo, "subproject", rows=5, row_chars=700)
    (repo / ".mycelium").mkdir(exist_ok=True)
    (repo / ".mycelium" / "last-session.md").write_text(
        "## What was worked on\n"
        + "\n".join(f"- Verified step {i} of the clustering pipeline." for i in range(40)),
        encoding="utf-8",
    )
    _make_audit_due(fake_home, repo)

    full = _run_health(repo, {"MYCELIUM_SESSION_START_MAX_CHARS": "0"})
    full_ctx = full["hookSpecificOutput"]["additionalContext"]
    assert "SESSION HANDOFF PATH" in full_ctx
    assert "KNOWLEDGE PROMOTION:" in full_ctx
    assert "KNOWLEDGE TRANSFER DUE" in full_ctx
    assert "KNOWLEDGE MAP" in full_ctx
    assert len(full_ctx) > 6000

    _make_audit_due(fake_home, repo)  # the start above showed and removed the notice
    ctx = _run_health(repo)["hookSpecificOutput"]["additionalContext"]
    assert len(ctx) <= 6000
    assert "MYCELIUM SUMMARY" in ctx
    assert "KNOWLEDGE MAP" in ctx
    # Shortened, not dropped: the model still learns what is due and where
    # the handoff goes. The audit's notice can be shortened too: the audit
    # already ran, so no step of it lives in the text (and a notice that is
    # not carried whole stays pending for the next start).
    assert "KNOWLEDGE PROMOTION:" in ctx
    assert "KNOWLEDGE TRANSFER DUE" in ctx
    assert "last-session.md" in ctx


def test_compaction_with_audit_due_keeps_the_map_under_a_small_cap(
    tmp_path: Path, fake_home: Path
) -> None:
    repo = _deep_dir(tmp_path) / "compact-repo"
    _init_git_repo(repo)
    _write_tagged_learnings(repo, 60)
    _run_health(repo)  # starts the session and builds .living/INDEX.md
    _make_audit_due(fake_home, repo)

    full = _run_health(repo, {"MYCELIUM_SESSION_START_MAX_CHARS": "0"}, source="compact")
    full_ctx = full["hookSpecificOutput"]["additionalContext"]
    assert "KNOWLEDGE PROMOTION:" in full_ctx
    _make_audit_due(fake_home, repo)  # the start above showed and removed the notice
    assert "KNOWLEDGE MAP (re-injected after compaction" in full_ctx

    # The compaction context is mostly fixed text plus the repository path,
    # and its map is capped, so its full length moves with the temp path
    # (under 3000 on a runner with a short TMPDIR). Derive the cap from the
    # measured length: it always bites by 500 characters and never exceeds
    # the small cap this test is about.
    cap = min(3000, len(full_ctx) - 500)
    out = _run_health(repo, {"MYCELIUM_SESSION_START_MAX_CHARS": str(cap)}, source="compact")
    ctx = out["hookSpecificOutput"]["additionalContext"]
    assert len(ctx) <= cap < len(full_ctx)
    assert "KNOWLEDGE MAP (re-injected after compaction" in ctx
    assert "KNOWLEDGE PROMOTION:" in ctx


def test_log_trim_keeps_rows_that_contain_a_literal_backslash_n() -> None:
    # The hook joins its lines with real newlines; a row's own text (a
    # Windows path) may contain a literal backslash-n, which never splits it.
    title = "RECENT SESSION LOG (proj):"
    header = "| Date | Summary |"
    sep = "|------|---------|"
    rows = [f"| 2026-11-0{i} | ROW-{i} saved C:\\new\\file-{i} |" for i in range(1, 6)]
    log_piece = "\n".join([title, header, sep, *rows]) + "\n\nFull logs: .living/log/"
    messages = "MYCELIUM SUMMARY: x.\n\n" + log_piece + "\n\n"
    out, _ = hb.budget_session_start(
        messages, log_piece=log_piece, max_context_chars=len(messages) - 10
    )
    assert "older rows omitted" in out
    assert rows[3] in out and rows[4] in out
    assert "ROW-1 " not in out


def test_budget_cli_survives_invalid_utf8_on_stdin() -> None:
    messages = b"MYCELIUM SUMMARY: \xff bad byte. " + b"filler " * 400
    raw = b"\0".join([messages, b"", b"", b"", b"", b""])
    proc = subprocess.run(
        [sys.executable, "-I", str(HOOK_BUDGET), "--mode", "session-start", "--max-context", "500"],
        input=raw,
        capture_output=True,
        check=True,
    )
    fields = proc.stdout.split(b"\0")
    assert fields[2] == b"OK"
    ctx = fields[0].decode("utf-8")  # the output stays valid UTF-8
    assert len(ctx) <= 500
    assert ctx.startswith("MYCELIUM SUMMARY:")


def test_shortened_advisories_keep_their_first_sentence_and_the_tail() -> None:
    handoff = (
        "SESSION HANDOFF PATH: Write the handoff to /state/dir/last-session.md, "
        "using these headings: `## What was worked on`, `## Next steps`. "
        + "Detail sentence. " * 30
    )
    directive = "INCOMPLETE SESSION LOG: Append a summary to the old log. " + "Task. " * 200
    transfer = "KNOWLEDGE TRANSFER DUE (never run): Dispatch the transfer. " + "Step. " * 60
    tail = "MYCELIUM SUMMARY: 3 learnings.\n\nKNOWLEDGE MAP (read .living/INDEX.md):\n- alpha\n\n"
    messages = "\n\n".join([handoff, directive, transfer]) + "\n\n" + tail
    out, _ = hb.budget_session_start(
        messages, advisory_pieces=[handoff, directive, transfer], max_context_chars=600
    )
    assert len(out) <= 600
    assert out.endswith(tail)
    assert "/state/dir/last-session.md" in out and "`## Next steps`." in out
    assert "INCOMPLETE SESSION LOG: Append a summary to the old log." in out
    assert "KNOWLEDGE TRANSFER DUE (never run): Dispatch the transfer." in out
    assert out.count("[details omitted to fit the SessionStart budget]") == 3
    assert "Task. Task." not in out

    # Under the cap nothing is shortened.
    same, _ = hb.budget_session_start(
        messages, advisory_pieces=[handoff, directive, transfer], max_context_chars=len(messages)
    )
    assert same == messages


def test_shortening_the_advisories_alone_leaves_the_whole_map() -> None:
    directive = "KNOWLEDGE TRANSFER DUE (never run): Dispatch the transfer subagent. " + "Task. " * 200
    handoff = "## What was worked on\n" + "\n".join(f"- Step {i} done." for i in range(30))
    map_piece = (
        "## By topic\n"
        + "\n".join(f"- topic-{i}: 4 entries" for i in range(20))
        + "\n\n## By tag\n"
        + "\n".join(f"- tag-{i}: 2 entries" for i in range(20))
    )
    messages = (
        directive + "\n\n" + handoff + "\n\n"
        + "MYCELIUM SUMMARY: 3 learnings.\n\n"
        + "KNOWLEDGE MAP (read .living/INDEX.md):\n" + map_piece + "\n\n"
    )
    saving = len(directive) - len(hb.shorten_advisory(directive))
    cap = len(messages) - saving + 50  # the shortened directive alone fits
    out, _ = hb.budget_session_start(
        messages,
        map_piece=map_piece,
        handoff_piece=handoff,
        advisory_pieces=[directive],
        max_context_chars=cap,
    )
    assert len(out) <= cap
    assert "KNOWLEDGE TRANSFER DUE (never run): Dispatch the transfer subagent." in out
    assert map_piece in out  # "## By tag" included
    assert handoff in out
    assert "[trimmed" not in out


# The schema Stop checks first, so a schema change cannot leave the compact
# form stale while this test passes.
_HANDOFF_HEADINGS = tuple(f"`{heading}`" for heading in HANDOFF_SCHEMAS[0])


def _assert_keeps_stop_rules(line: str, path: str) -> None:
    """The rules Stop acceptance depends on, in a shortened handoff directive."""
    assert line.startswith("SESSION HANDOFF PATH:"), line
    assert f"{path}/last-session.md" in line
    positions = [line.index(heading) for heading in _HANDOFF_HEADINGS]
    assert positions == sorted(positions), line
    assert "Each needs a line or `- None.`" in line
    assert "`## Current state` (of the project)" in line
    assert "else Stop falls back to a generic handoff" in line
    assert "[details omitted to fit the SessionStart budget]" in line


def test_shortened_handoff_directive_keeps_the_rules_stop_relies_on(tmp_path: Path) -> None:
    # Just over the cap, the handoff directive (the longest fixed advisory) is
    # the one shortened. Its first sentence only lists the headings; Stop also
    # needs the `- None.` rule, the Current-state rule and the fallback
    # warning, so the hook supplies a compact form that keeps them.
    repo = _deep_dir(tmp_path) / "handoff-repo"
    _init_git_repo(repo)
    _write_tagged_learnings(repo, 40)

    full_ctx = _run_health(repo, {"MYCELIUM_SESSION_START_MAX_CHARS": "0"})[
        "hookSpecificOutput"
    ]["additionalContext"]
    full_line = next(ln for ln in full_ctx.splitlines() if ln.startswith("SESSION HANDOFF PATH:"))
    state_dir = full_line.split(" to ", 1)[1].split("/last-session.md", 1)[0]
    cap = len(full_ctx) - 100

    ctx = _run_health(repo, {"MYCELIUM_SESSION_START_MAX_CHARS": str(cap)})[
        "hookSpecificOutput"
    ]["additionalContext"]
    assert len(ctx) <= cap
    short_line = next(ln for ln in ctx.splitlines() if ln.startswith("SESSION HANDOFF PATH:"))
    _assert_keeps_stop_rules(short_line, state_dir)
    # Meaningfully shorter, and shortening it alone was enough: nothing else
    # was trimmed.
    # (Measured without the state path, which both repeat.)
    short_text, full_text = (ln.replace(state_dir, "") for ln in (short_line, full_line))
    assert len(short_text) <= len(full_text) * 0.6, (len(short_text), len(full_text))
    # Shorter than the first-sentence cut it replaces, so a context that fit
    # the cap exactly with the old cut still fits with its whole map.
    first_sentence = hb.shorten_advisory(full_line).replace(state_dir, "")
    assert len(short_text) < len(first_sentence), (len(short_text), len(first_sentence))
    assert "[trimmed" not in ctx
    assert ctx.replace(short_line, full_line, 1) == full_ctx


def test_budget_uses_a_supplied_short_form_and_the_cli_parses_it() -> None:
    handoff = (
        "SESSION HANDOFF PATH: Write the handoff to /s/last-session.md using "
        "`## What was worked on`, `## Next steps`. " + "Detail sentence. " * 40
    )
    short = (
        "SESSION HANDOFF PATH: Write the handoff to /s/last-session.md. Each section "
        "needs a line or `- None.`. [details omitted to fit the SessionStart budget]"
    )
    transfer = "KNOWLEDGE TRANSFER DUE (never run): Dispatch the transfer. " + "Step. " * 60
    tail = "MYCELIUM SUMMARY: 3 learnings.\n\n"
    messages = handoff + "\n\n" + transfer + "\n\n" + tail
    cap = len(messages) - (len(handoff) - len(short)) + 5
    out, _ = hb.budget_session_start(
        messages,
        advisory_pieces=[handoff, transfer],
        advisory_short_forms={handoff: short},
        max_context_chars=cap,
    )
    assert out == short + "\n\n" + transfer + "\n\n" + tail

    # A short form no shorter than the piece falls back to the first sentence.
    out, _ = hb.budget_session_start(
        messages,
        advisory_pieces=[handoff, transfer],
        advisory_short_forms={handoff: handoff + "x"},
        max_context_chars=cap,
    )
    assert out.startswith(hb.shorten_advisory(handoff))

    # The hook joins entries with the unit separator and a short form with the
    # record separator.
    advisory = f"{handoff}{hb.ADVISORY_SHORT_SEP}{short}{hb.ADVISORY_SEP}{transfer}{hb.ADVISORY_SEP}"
    raw = "\0".join([messages, "", "", "", "", "", advisory]).encode("utf-8")
    proc = subprocess.run(
        [sys.executable, "-I", str(HOOK_BUDGET), "--mode", "session-start", "--max-context", str(cap)],
        input=raw,
        capture_output=True,
        check=True,
    )
    fields = proc.stdout.decode("utf-8").split("\0")
    assert fields[2] == "OK"
    assert fields[0] == short + "\n\n" + transfer + "\n\n" + tail
