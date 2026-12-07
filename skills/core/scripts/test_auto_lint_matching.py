#!/usr/bin/env python3
"""Auto-lint keeps one identity per finding across edits, and never loses an outcome row.

- Matching is content first: a finding is the same one when its rule, its line and the
  lines around it are unchanged, wherever it moved. Its own text alone is enough only
  for a finding on a line the session changed, so an identical untouched line elsewhere
  cannot take over the agent's finding. Position is the last resort, for a finding whose
  text was edited in place.
- Whether a finding was already shown to the agent, or already reported at a Stop, moves
  with it through that match: a shifted finding is not flagged again.
- Outcome rows go through an outbox saved with the state, so a failed append is retried
  by the next run and a retried append is not written twice.
- State from before outcome tracking (no `version`) kept every finding of an edited file;
  only the ones the agent was shown are carried over.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import random
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.platform

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import auto_lint as al  # noqa: E402

SID = "sess-matching"
RULE = "unchecked-merge"
FLAGGED = "df = pd.merge(a, b)"
FIXED = "df = pd.merge(a, b, validate='1:1')"

# Flags every line that ends in `pd.merge(a, b)`.
_FAKE_SCILINTR = """#!/bin/sh
grep -n 'pd.merge(a, b)$' "$1" | while IFS=: read n rest; do
  echo "$1:$n:5: [unchecked-merge] merge without validate"
done
grep -q 'pd.merge(a, b)$' "$1" && exit 1
exit 0
"""


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.name", "Test")
    _git(root, "config", "user.email", "test@example.invalid")
    (root / ".living").mkdir()
    (root / ".living" / "learnings.md").write_text("# Learnings\n", encoding="utf-8")
    (root / ".living" / "linters.json").write_text(
        json.dumps({"linters": {"scilintr": True}}) + "\n", encoding="utf-8"
    )
    (root / ".gitignore").write_text(".mycelium/\n", encoding="utf-8")
    fake = tmp_path / "fake_scilintr"
    fake.write_text(_FAKE_SCILINTR, encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setenv("MYCELIUM_AUTO_LINT", "1")
    monkeypatch.setenv("MYCELIUM_SCILINTR_BIN", str(fake))
    return root


def _commit(repo: Path, lines: list[str]) -> Path:
    script = repo / "analysis.py"
    script.write_text("\n".join(lines) + "\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "base")
    return script


def _write(script: Path, lines: list[str]) -> None:
    script.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _edit(repo: Path, script: Path) -> dict:
    return al.run_auto_lint(
        {
            "hook_event_name": "PostToolUse",
            "session_id": SID,
            "cwd": str(repo),
            "tool_name": "Write",
            "tool_input": {"file_path": str(script)},
            "tool_response": {"success": True},
        }
    )


def _sdir(repo: Path) -> Path:
    return repo / ".mycelium" / "sessions" / SID


def _events(repo: Path) -> list[dict]:
    p = _sdir(repo) / "auto-lint-events.jsonl"
    if not p.exists():
        return []
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()]


def _outcomes(repo: Path) -> list[tuple[str, int]]:
    return [
        (e["event"], e["line"])
        for e in _events(repo)
        if e["event"] in ("resolved_fixed", "resolved_waived", "unresolved_at_stop", "withdrawn_reverted")
    ]


def _flag_count(repo: Path) -> int:
    return sum(int(e["count"]) for e in _events(repo) if e["event"] == "flagged")


def _active_lines(repo: Path) -> list[int]:
    state = json.loads((_sdir(repo) / "auto-lint-state.json").read_text(encoding="utf-8"))
    return [f["line"] for f in state["files"]["analysis.py"]["active_findings"]]


BASE = ["import pandas as pd"] + ["x = 1"] * 10 + [FLAGGED]  # committed finding at line 12


def test_fixing_the_agents_copy_of_a_committed_line_is_a_fix(repo: Path) -> None:
    """The agent adds a line identical to a committed flagged one, then fixes its own."""
    script = _commit(repo, BASE)
    lines = list(BASE)
    lines.insert(1, FLAGGED)  # agent's finding at line 2; the committed one moves to 13
    _write(script, lines)
    assert _edit(repo, script)["status"] == "flagged"
    assert _active_lines(repo) == [2]

    lines[1] = FIXED
    _write(script, lines)
    _edit(repo, script)
    assert _outcomes(repo) == [("resolved_fixed", 2)]
    assert _active_lines(repo) == []

    res = al.record_stop_summary(repo, SID)
    assert res["unresolved_count"] == 0
    assert _outcomes(repo) == [("resolved_fixed", 2)]


def test_stop_does_not_hand_the_agents_finding_to_a_committed_duplicate(repo: Path) -> None:
    """Same, but the fix is a write the edit hook never saw, so Stop does the matching."""
    script = _commit(repo, BASE)
    lines = list(BASE)
    lines.insert(1, FLAGGED)
    _write(script, lines)
    assert _edit(repo, script)["status"] == "flagged"

    lines[1] = FIXED
    _write(script, lines)
    res = al.record_stop_summary(repo, SID)
    assert res["unresolved_count"] == 0
    assert _outcomes(repo) == [("resolved_fixed", 2)]


def test_removing_one_of_two_findings_fixes_that_one_and_keeps_the_other(repo: Path) -> None:
    """Deleting the first finding moves the second onto its line: content wins over position."""
    import adaptive_health as ah

    script = _commit(repo, ["import pandas as pd", "x = 1"])
    first = "df = pd.merge(a, b)"
    second = "df2 = pd.merge(a, b)"
    _write(script, ["import pandas as pd", first, "x = 1"])
    _edit(repo, script)
    assert al.record_stop_summary(repo, SID)["unresolved_count"] == 1  # the first, at line 2

    _write(script, ["import pandas as pd", first, second, "x = 1"])
    assert _edit(repo, script)["flagged_count"] == 1  # only the second is new
    _write(script, ["import pandas as pd", second, "x = 1"])  # the first is deleted
    _edit(repo, script)
    fixed = [e for e in _events(repo) if e["event"] == "resolved_fixed"]
    assert [(e["line"], e.get("supersedes_stop")) for e in fixed] == [(2, True)]
    assert _active_lines(repo) == [2]

    # The second never reached a Stop: it is reported now, not hidden by the first's history.
    res = al.record_stop_summary(repo, SID)
    assert res["unresolved_count"] == 1
    r = ah.build_adaptive_health(repo)["auto_lint"]["per_rule"][RULE]
    assert (r["fixed"], r["unresolved_at_stop"]) == (1, 1)


def test_a_finding_shifted_by_an_insert_above_it_is_flagged_once(repo: Path) -> None:
    script = _commit(repo, ["import pandas as pd", "x = 1"])
    _write(script, ["import pandas as pd", FLAGGED, "x = 1"])
    assert _edit(repo, script)["flagged_count"] == 1
    _write(script, ["# header", "import pandas as pd", FLAGGED, "x = 1"])
    res = _edit(repo, script)
    assert res["hook_output"] is None
    assert _flag_count(repo) == 1
    assert _outcomes(repo) == []
    assert _active_lines(repo) == [3]


def test_a_finding_whose_neighbour_changed_is_still_the_same_finding(repo: Path) -> None:
    """The agent edits the line above its finding, without fixing it."""
    script = _commit(repo, ["import pandas as pd", "x = 1"])
    _write(script, ["import pandas as pd", "y = 2", FLAGGED, "x = 1"])
    _edit(repo, script)
    _write(script, ["import pandas as pd", "# note", "y = 3", FLAGGED, "x = 1"])
    res = _edit(repo, script)
    assert res["hook_output"] is None
    assert _flag_count(repo) == 1
    assert _outcomes(repo) == []
    assert _active_lines(repo) == [4]


def test_a_finding_edited_in_place_but_not_fixed_stays_open(repo: Path) -> None:
    script = _commit(repo, ["import pandas as pd", "x = 1"])
    _write(script, ["import pandas as pd", FLAGGED, "x = 1"])
    _edit(repo, script)
    _write(script, ["import pandas as pd", "out = pd.merge(a, b)", "x = 1"])
    _edit(repo, script)
    assert _outcomes(repo) == []
    assert _active_lines(repo) == [2]


def _fail(*_a: object, **_k: object) -> None:
    raise OSError("disk full")


def test_stop_outcome_survives_a_failed_event_write(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = _commit(repo, ["import pandas as pd", "x = 1"])
    _write(script, ["import pandas as pd", FLAGGED, "x = 1"])
    _edit(repo, script)
    with monkeypatch.context() as m:
        m.setattr(al, "_append_events", _fail)
        al.record_stop_summary(repo, SID)
    assert _outcomes(repo) == []  # not written yet
    al.record_stop_summary(repo, SID)
    assert _outcomes(repo) == [("unresolved_at_stop", 2)]
    al.record_stop_summary(repo, SID)
    assert _outcomes(repo) == [("unresolved_at_stop", 2)]


def test_edit_outcome_survives_a_failed_event_write(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = _commit(repo, ["import pandas as pd", "x = 1"])
    _write(script, ["import pandas as pd", FLAGGED, "x = 1"])
    _edit(repo, script)
    _write(script, ["import pandas as pd", FIXED, "x = 1"])
    with monkeypatch.context() as m:
        m.setattr(al, "_append_events", _fail)
        _edit(repo, script)
    assert _active_lines(repo) == []
    al.record_stop_summary(repo, SID)
    assert _outcomes(repo) == [("resolved_fixed", 2)]


def test_rows_delivered_before_a_failed_state_write_are_not_written_twice(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The append succeeds but the state cannot record it: the retry finds the rows."""
    script = _commit(repo, ["import pandas as pd", "x = 1"])
    _write(script, ["import pandas as pd", FLAGGED, "x = 1"])
    _edit(repo, script)

    real = al.atomic_write_text
    calls = {"n": 0}

    def second_write_fails(*a: object, **k: object) -> None:
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("disk full")
        real(*a, **k)

    with monkeypatch.context() as m:
        m.setattr(al, "atomic_write_text", second_write_fails)
        al.record_stop_summary(repo, SID)
    assert _outcomes(repo) == [("unresolved_at_stop", 2)]
    al.record_stop_summary(repo, SID)
    _write(script, ["import pandas as pd", FIXED, "x = 1"])
    _edit(repo, script)
    assert _outcomes(repo) == [("unresolved_at_stop", 2), ("resolved_fixed", 2)]


def _legacy_hash(lines: list[str], line_no: int) -> str:
    """The pre-outcome-tracking key hash: the flagged line and one line either side."""
    snippet = "\n".join(ln.strip() for ln in lines[max(0, line_no - 2) : line_no + 1])
    return hashlib.sha256(snippet.encode("utf-8")).hexdigest()[:16]


def test_legacy_state_keeps_only_the_findings_the_agent_was_shown(repo: Path) -> None:
    """Older state listed every finding of an edited file; only the flagged ones are the session's."""
    script = _commit(repo, BASE)
    lines = list(BASE)
    lines.insert(1, FLAGGED)  # the agent's finding at 2; the committed one at 13
    _write(script, lines)
    legacy = {
        "files": {
            "analysis.py": {
                "active_findings": [
                    {"line": n, "rule": RULE, "msg": "m", "line_hash": _legacy_hash(lines, n)}
                    for n in (2, 13)
                ],
                "emitted_keys": [[RULE, 2, _legacy_hash(lines, 2)]],
            }
        },
        "updated_at": "",
    }
    _sdir(repo).mkdir(parents=True)
    (_sdir(repo) / "auto-lint-state.json").write_text(json.dumps(legacy), encoding="utf-8")

    res = al.record_stop_summary(repo, SID)
    assert res["unresolved_count"] == 1
    assert _outcomes(repo) == [("unresolved_at_stop", 2)]
    assert _active_lines(repo) == [2]

    # Edited again after the upgrade: the shown finding is not flagged a second time.
    lines.insert(0, "# header")
    _write(script, lines)
    assert _edit(repo, script)["hook_output"] is None
    assert _active_lines(repo) == [3]


# ---- A short or failed append never loses a row, and a torn line never spoils the log -----------


class _ShortWriteOs:
    """`os` for auto_lint, whose `write` takes at most `chunk` bytes, then fails after `fail_after` calls."""

    def __init__(self, chunk: int, fail_after: int | None = None) -> None:
        self.chunk = chunk
        self.fail_after = fail_after
        self.calls = 0

    def __getattr__(self, name: str) -> object:
        return getattr(os, name)

    def write(self, fd: int, data: bytes) -> int:
        self.calls += 1
        if self.fail_after is not None and self.calls > self.fail_after:
            raise OSError(errno.ENOSPC, "No space left on device")
        return os.write(fd, bytes(data)[: self.chunk])


def _tolerant_rows(repo: Path) -> tuple[list[dict], list[str]]:
    """The log's rows, and the lines that do not parse (as readers skip them)."""
    rows: list[dict] = []
    bad: list[str] = []
    p = _sdir(repo) / "auto-lint-events.jsonl"
    for raw in p.read_text(encoding="utf-8").splitlines():
        if not raw.strip():
            continue
        try:
            rows.append(json.loads(raw))
        except ValueError:
            bad.append(raw)
    return rows, bad


def test_short_writes_are_continued_until_every_row_is_appended(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = _commit(repo, ["import pandas as pd", "x = 1"])
    _write(script, ["import pandas as pd", FLAGGED, "x = 1"])
    with monkeypatch.context() as m:
        m.setattr(al, "os", _ShortWriteOs(chunk=7))
        _edit(repo, script)
        al.record_stop_summary(repo, SID)
    rows, bad = _tolerant_rows(repo)
    assert bad == []
    assert [r["event"] for r in rows] == ["flagged", "unresolved_at_stop"]
    state = json.loads((_sdir(repo) / "auto-lint-state.json").read_text(encoding="utf-8"))
    assert al._OUTBOX not in state


def test_a_partial_append_keeps_the_outbox_and_the_retry_starts_a_fresh_line(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import adaptive_health as ah

    script = _commit(repo, ["import pandas as pd", "x = 1"])
    _write(script, ["import pandas as pd", FLAGGED, "x = 1"])
    _edit(repo, script)
    with monkeypatch.context() as m:
        # Half of the Stop row reaches the log, then the disk is full.
        m.setattr(al, "os", _ShortWriteOs(chunk=40, fail_after=1))
        al.record_stop_summary(repo, SID)
    state = json.loads((_sdir(repo) / "auto-lint-state.json").read_text(encoding="utf-8"))
    assert [r["event"] for r in state[al._OUTBOX]] == ["unresolved_at_stop"]

    al.record_stop_summary(repo, SID)  # the retry
    rows, bad = _tolerant_rows(repo)
    assert len(bad) == 1  # the torn fragment, alone on its line
    assert [(r["event"], r.get("line")) for r in rows] == [
        ("flagged", None),
        ("unresolved_at_stop", 2),
    ]
    state = json.loads((_sdir(repo) / "auto-lint-state.json").read_text(encoding="utf-8"))
    assert al._OUTBOX not in state
    r = ah.build_adaptive_health(repo)["auto_lint"]["per_rule"][RULE]
    assert r["unresolved_at_stop"] == 1


# ---- Matching never builds every pair of repeated findings ---------------------------------------


def _reference_match(
    prior: list[dict], current: list[dict], *, movable: set[int]
) -> dict[int, int]:
    """The matcher before indexing: every eligible pair, sorted, taken greedily."""
    matched: dict[int, int] = {}
    used: set[int] = set()

    def ctx_same(pf: dict, cf: dict, ci: int) -> bool:
        return bool(pf.get("ctx_hash")) and pf.get("ctx_hash") == cf.get("ctx_hash")

    def text_same(pf: dict, cf: dict) -> bool:
        return bool(pf.get("line_hash")) and pf.get("line_hash") == cf.get("line_hash")

    def in_place(pf: dict, cf: dict, ci: int) -> bool:
        return text_same(pf, cf) and pf["line"] == cf["line"]

    def moved(pf: dict, cf: dict, ci: int) -> bool:
        return ci in movable and text_same(pf, cf)

    def edited(pf: dict, cf: dict, ci: int) -> bool:
        return ci in movable and pf["line"] == cf["line"]

    for same in (ctx_same, in_place, moved, edited):
        pairs = sorted(
            (abs(pf["line"] - cf["line"]), pi, ci)
            for pi, pf in enumerate(prior)
            if pi not in matched
            for ci, cf in enumerate(current)
            if ci not in used and cf["rule"] == pf["rule"] and same(pf, cf, ci)
        )
        for _, pi, ci in pairs:
            if pi in matched or ci in used:
                continue
            matched[pi] = ci
            used.add(ci)
    return matched


def _random_findings(rng: random.Random, n: int) -> list[dict]:
    return [
        {
            "line": rng.randint(1, 12),
            "rule": rng.choice("ab"),
            "msg": "m",
            "line_hash": rng.choice(["", "h1", "h2"]),
            "ctx_hash": rng.choice(["", "c1", "c2", "c3"]),
        }
        for _ in range(n)
    ]


def test_indexed_matching_takes_the_same_pairs_as_the_exhaustive_one() -> None:
    rng = random.Random(20261207)
    for _ in range(3000):
        prior = _random_findings(rng, rng.randint(0, 9))
        current = _random_findings(rng, rng.randint(0, 9))
        movable = {ci for ci in range(len(current)) if rng.random() < 0.5}
        got, used = al._match_findings_one_to_one(prior, current, movable=movable)
        want = _reference_match(prior, current, movable=movable)
        assert got == want, (prior, current, movable)
        assert used == set(want.values())


def test_thousands_of_repeated_findings_reconcile_quickly() -> None:
    """5,000 identical flagged statements, all moved: no pair list of 25 million entries."""
    n = 5000

    def finding(line: int) -> dict:
        return {"line": line, "rule": RULE, "msg": "m", "line_hash": "same", "ctx_hash": "same"}

    prior = [finding(i) for i in range(1, n + 1)]
    current = [finding(i) for i in range(n // 2 + 1, n // 2 + n + 1)]
    started = time.monotonic()
    outcome = al._reconcile_prior_findings(
        prior,
        current,
        [],
        movable=set(range(n)),
        lines=["df = pd.merge(a, b)"] * (n + n // 2),
        relpath="analysis.py",
        session_id=SID,
        now_iso="t",
    )
    elapsed = time.monotonic() - started
    assert elapsed < 5.0, elapsed
    assert len(outcome.surviving) == n and outcome.events == []


# ---- Two findings on one line are two findings ---------------------------------------------------

CHAINED = "df = pd.merge(a, b).merge(c)"
CHAINED_FIXED = "df = pd.merge(a, b, validate='1:1').merge(c, validate='1:1')"

# Like scilintr on a chained merge: one finding per unvalidated merge call, same line.
_TWO_PER_LINE = """#!/bin/sh
grep -n 'pd.merge(a, b).merge(c)$' "$1" | while IFS=: read n rest; do
  echo "$1:$n:6: [unchecked-merge] merge without validate"
  echo "$1:$n:20: [unchecked-merge] merge without validate"
done
grep -q 'pd.merge(a, b).merge(c)$' "$1" && exit 1
exit 0
"""


def test_two_findings_on_one_line_each_get_an_outcome(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import adaptive_health as ah

    linter = tmp_path / "two_per_line"
    linter.write_text(_TWO_PER_LINE, encoding="utf-8")
    linter.chmod(0o755)
    monkeypatch.setenv("MYCELIUM_SCILINTR_BIN", str(linter))

    script = _commit(repo, ["import pandas as pd", "x = 1"])
    _write(script, ["import pandas as pd", CHAINED, "x = 1"])
    assert _edit(repo, script)["flagged_count"] == 2
    assert _active_lines(repo) == [2, 2]

    assert al.record_stop_summary(repo, SID)["unresolved_count"] == 2
    assert _outcomes(repo) == [("unresolved_at_stop", 2), ("unresolved_at_stop", 2)]
    assert al.record_stop_summary(repo, SID)["unresolved_count"] == 0

    # Both move down a line: neither is shown again nor reported again.
    _write(script, ["# header", "import pandas as pd", CHAINED, "x = 1"])
    assert _edit(repo, script)["hook_output"] is None
    assert _flag_count(repo) == 2
    assert al.record_stop_summary(repo, SID)["unresolved_count"] == 0
    assert len(_outcomes(repo)) == 2

    _write(script, ["# header", "import pandas as pd", CHAINED_FIXED, "x = 1"])
    _edit(repo, script)
    fixed = [e for e in _events(repo) if e["event"] == "resolved_fixed"]
    assert [(e["line"], e.get("supersedes_stop")) for e in fixed] == [(3, True), (3, True)]
    # Both fixes supersede their Stop reports, so neither counts as left unresolved.
    r = ah.build_adaptive_health(repo)["auto_lint"]["per_rule"][RULE]
    assert (r["fixed"], r["unresolved_at_stop"]) == (2, 0)
