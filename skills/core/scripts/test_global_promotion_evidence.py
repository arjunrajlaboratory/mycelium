"""Global store: promotion evidence, cross-project independence, scope and quarantine.

Each negative case is paired with a positive control so a "not promoted / not
shown" result cannot come from the scan or query silently doing nothing.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import federated_recall as fr  # noqa: E402
import recall_attribution as ra  # noqa: E402

RULE = "Always pass `timeout=15` to `requests.get` so stalled sockets cannot hang batch workers."
TITLE = "Pass timeout to requests get helpers in batch workers"


def _learning(title: str, rule: str, extra: str = "") -> str:
    return (
        f"### [2026-11-10] {title}\n"
        "- **Category:** gotcha\n"
        f"- **Rule:** {rule}\n"
        f"{extra}"
        "- **Tags:** requests, timeout\n\n"
    )


def _project(root: Path, name: str, body: str) -> None:
    living = root / name / ".living"
    living.mkdir(parents=True, exist_ok=True)
    (living / "decisions.md").write_text("# Decisions\n", encoding="utf-8")
    (living / "learnings.md").write_text("# Learnings\n\n" + body, encoding="utf-8")


def _clusters(root: Path, gdir: Path) -> list[dict]:
    res = fr.scan_promotion_candidates(root / "alpha", siblings_root=root, global_dir=gdir)
    return res["cross_project_candidates"]


@pytest.fixture()
def gdir(tmp_path: Path) -> Path:
    g = tmp_path / "global"
    g.mkdir()
    return g


def test_cross_project_positive_control_two_independent_wordings(tmp_path: Path, gdir: Path) -> None:
    root = tmp_path / "lab"
    _project(root, "alpha", _learning(TITLE, RULE))
    _project(root, "beta", _learning(
        "Pass timeout to requests get helpers in batch workers jobs",
        "Set `timeout=15` on every `requests.get` call; a dead server otherwise blocks the scraper.",
    ))
    clusters = _clusters(root, gdir)
    assert len(clusters) == 1
    assert clusters[0]["distinct_projects"] == ["alpha", "beta"]


def test_umbrella_root_living_is_not_an_independent_project(tmp_path: Path, gdir: Path) -> None:
    root = tmp_path / "lab"
    _project(root, "alpha", _learning(TITLE, RULE))
    # The umbrella's own .living (an aggregate of its children) holds a reworded copy.
    (root / ".living").mkdir(parents=True)
    (root / ".living" / "learnings.md").write_text(
        "# Learnings\n\n" + _learning(
            "Pass timeout to requests get helpers in batch workers jobs",
            "Use `timeout=15` with `requests.get` in batch jobs.",
        ),
        encoding="utf-8",
    )
    assert _clusters(root, gdir) == []


@pytest.mark.parametrize(
    "marker",
    [
        "- **Source:** auto-transferred from alpha L-1\n",
        "- **Evidence:** Promoted from alpha L-1\n",
        "- **Note:** transferred from alpha (L-1)\n",
    ],
)
def test_provenance_marked_copies_do_not_count(tmp_path: Path, gdir: Path, marker: str) -> None:
    root = tmp_path / "lab"
    _project(root, "alpha", _learning(TITLE, RULE))
    _project(root, "beta", _learning(
        "Pass timeout to requests get helpers in batch workers jobs",
        "Set `timeout=15` on every `requests.get` call; a dead server otherwise blocks the scraper.",
        extra=marker,
    ))
    assert _clusters(root, gdir) == []


def test_verbatim_rule_copies_do_not_count(tmp_path: Path, gdir: Path) -> None:
    root = tmp_path / "lab"
    _project(root, "alpha", _learning(TITLE, RULE))
    _project(root, "beta", _learning(TITLE, RULE))
    _project(root, "gamma", _learning(TITLE, RULE.upper()))
    assert _clusters(root, gdir) == []


def test_cross_project_apply_writes_unreviewed(tmp_path: Path, gdir: Path) -> None:
    root = tmp_path / "lab"
    _project(root, "alpha", _learning(TITLE, RULE))
    _project(root, "beta", _learning(
        "Pass timeout to requests get helpers in batch workers jobs",
        "Set `timeout=15` on every `requests.get` call; a dead server otherwise blocks the scraper.",
    ))
    res = fr.apply_promotions(
        root / "alpha", global_dir=gdir, siblings_root=root, include_cross_project=True, confirm=True
    )
    assert res["ok"] is True and len(res["promoted"]) == 1
    statuses = {e["title"]: e["status"] for e in fr.parse_global_knowledge(gdir)}
    assert statuses == {TITLE: "unreviewed"}


# --- scope and the unreviewed hint lane -------------------------------------------


def _write_global(gdir: Path, scope: str, status: str = "active") -> None:
    (gdir / "python-patterns.md").write_text(
        "# Python Patterns\n\n"
        "### [2026-11-06] Reuse the session manager on duplicate mount\n"
        "**What:** Reuse the mounted session manager when `StreamableHTTPSessionError: duplicate mount` occurs.\n"
        f"**Scope:** {scope}\n"
        f"**Status:** {status}\n"
        "**Tags:** fastmcp, StreamableHTTPSessionError\n",
        encoding="utf-8",
    )


def _global_query(gdir: Path, *, error_event: bool) -> dict:
    return fr.query_global_index(
        gdir,
        mode="anchor" if error_event else "turn",
        prompt="" if error_event else "Configure fastmcp StreamableHTTPSessionError session manager reuse duplicate mount",
        error="StreamableHTTPSessionError: duplicate mount" if error_event else "",
        is_error_event=error_event,
        confirmed_failure=error_event,
        repo_name="anyrepo",
    )


def _global_hits(gdir: Path, *, error_event: bool) -> list[dict]:
    return _global_query(gdir, error_event=error_event)["matches"]


def test_free_text_scope_is_reactive_only_and_shown(gdir: Path) -> None:
    _write_global(gdir, "Only inside the campus cluster VPN environment")
    proactive = _global_query(gdir, error_event=False)
    assert proactive["matches"] == []
    assert proactive["suppressed_scope"] == 1  # reached the entry, then gated it
    hits = _global_hits(gdir, error_event=True)
    assert len(hits) == 1
    assert "scope: Only inside the campus cluster VPN environment" in hits[0]["tier_label"]


def test_general_scope_positive_control_pushes_proactively(gdir: Path) -> None:
    _write_global(gdir, "transferable")
    hits = _global_hits(gdir, error_event=False)
    assert len(hits) == 1
    assert "scope:" not in hits[0]["tier_label"]


# --- triage status rewriting ---------------------------------------------------------


def test_triage_rewrites_bold_wrapped_status_without_duplicating(gdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MYCELIUM_GLOBAL_RECALL", "1")
    (gdir / "python-patterns.md").write_text(
        "# Python Patterns\n\n"
        "### [2026-11-06] Reuse the session manager on duplicate mount\n"
        "**What:** Reuse the mounted session manager when `StreamableHTTPSessionError: duplicate mount` occurs.\n"
        "**Scope:** transferable\n"
        "**Status: unreviewed**\n"
        "**Tags:** fastmcp, StreamableHTTPSessionError\n",
        encoding="utf-8",
    )
    entry = fr.parse_global_knowledge(gdir)[0]
    assert entry["status"] == "unreviewed"
    fr.global_ledger_path(gdir).write_text(json.dumps({
        "schema_version": "3",
        "entries": {entry["canonical_key"]: {"projects_helped": ["proj:a", "proj:b"], "post_injection_error": 0}},
    }), encoding="utf-8")
    res = fr.triage_global_knowledge(gdir, apply=True)
    assert res["upgraded_to_auto_verified"] == 1
    text = (gdir / "python-patterns.md").read_text(encoding="utf-8")
    assert text.count("Status") == 1
    assert "**Status:** auto-verified" in text


def test_pre_v3_global_ledger_is_not_evidence(gdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MYCELIUM_GLOBAL_RECALL", "1")
    _write_global(gdir, "transferable", status="unreviewed")
    entry = fr.parse_global_knowledge(gdir)[0]
    fr.global_ledger_path(gdir).write_text(json.dumps({
        "schema_version": "2",
        "entries": {entry["canonical_key"]: {"projects_helped": ["proj:a", "proj:b"], "post_injection_error": 0,
                                             "quarantined": True}},
    }), encoding="utf-8")
    assert fr.triage_global_knowledge(gdir, apply=True)["upgraded_to_auto_verified"] == 0
    assert fr.load_global_quarantined_keys(gdir) == set()
    assert fr.audit_global_knowledge(gdir)["verified_healthy"] == []


# --- global quarantine needs two projects ------------------------------------------


@pytest.mark.parametrize(
    ("post_err", "crash_res", "helped", "errored", "expected"),
    [
        (3, 0, [], ["proj:a"], ("none", False)),
        (3, 0, [], ["proj:a", "proj:b"], ("quarantined", True)),
        (3, 2, [], ["proj:a", "proj:b"], ("none", False)),
        (0, 2, ["proj:a"], [], ("none", False)),
        (0, 2, ["proj:a", "proj:b"], [], ("verified_helpful", False)),
    ],
)
def test_global_escalation_requires_two_projects(
    post_err: int, crash_res: int, helped: list, errored: list, expected: tuple
) -> None:
    outcomes = {"post_injection_error": post_err, "verified_crash_resolved": crash_res}
    assert ra.compute_global_escalation(outcomes, helped, errored) == expected


# --- minor hardening: odd directory names, held decisions ---------------------------


def test_recall_works_in_directory_names_with_hash_and_question_mark(tmp_path: Path) -> None:
    import memory_index as mi

    living = tmp_path / "we#ird ?q%20" / "repo" / ".living"
    living.mkdir(parents=True)
    (living / "learnings.md").write_text(
        "# Learnings\n\n### [2026-11-10] NaN weights crash\n"
        "- **Rule:** Filter NaN weights; otherwise raises `ValueError: Input contains NaN weights`.\n",
        encoding="utf-8",
    )
    db = living.parent / ".mycelium" / "idx.sqlite"
    mi.build_index(living, db)
    res = mi.query_index(living, mode="anchor", error="ValueError: Input contains NaN weights", db_path=db)
    assert [m["entry_id"] for m in res["matches"]] == ["L-1"]
    assert res.get("db_mode", "disk") == "disk"


@pytest.mark.parametrize(
    ("status", "expected"),
    [("held", "held"), ("On hold pending data", "held"), ("shelved", "held"),
     ("paused", "held"), ("Deferred to Q1", "held"),
     ("active", "active"), ("accepted", "active"), ("superseded by D-4", "superseded"),
     ("active (threshold held at 0.05)", "active"), ("accepted; replaces the parked draft", "active"),
     ("currently on hold", "held"), ("temporarily shelved", "held"), ("[held]", "held"),
     ("provisional (held pending data)", "held"), ("active (replaces the deferred plan)", "active"),
     ("active; un-held 2026-11-02", "active"), ("holdout set validated", "active"), ("_held_", "held")],
)
def test_held_or_shelved_decisions_are_not_active(tmp_path: Path, status: str, expected: str) -> None:
    import memory_index as mi

    living = tmp_path / ".living"
    living.mkdir()
    (living / "decisions.md").write_text(
        "# Decisions\n\n### [2026-11-12] Use float64 in exports\n"
        f"- **Status:** {status}\n- **Decision:** Write `float64` in `scripts/export.py`.\n",
        encoding="utf-8",
    )
    entries = mi.parse_living_entries(living)
    assert entries[0]["status"] == expected


# --- regressions from the adversarial verification round -----------------------------


def _git(cwd: Path, *args: str) -> None:
    import subprocess

    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        cwd=cwd, check=True, capture_output=True,
    )


def test_project_identity_is_shared_by_worktrees_but_not_subprojects(tmp_path: Path) -> None:
    repo = tmp_path / "proj"
    (repo / ".living").mkdir(parents=True)
    (repo / "sub" / ".living").mkdir(parents=True)
    (repo / "README.md").write_text("x\n", encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "init")
    _git(repo, "worktree", "add", "-q", str(tmp_path / "proj-wt"))
    def same(x: Path, y: Path) -> bool:
        return bool(set(ra.project_identity(x)["aliases"]) & set(ra.project_identity(y)["aliases"]))

    assert same(repo, tmp_path / "proj-wt")
    assert not same(repo, repo / "sub")
    plain = tmp_path / "Plain"
    plain.mkdir()
    assert not same(plain, repo)
    _git(repo, "worktree", "add", "-q", "--orphan", "-b", "fresh", str(tmp_path / "proj-orphan"))
    assert same(repo, tmp_path / "proj-orphan")  # orphan branch: same git directory
    if sys.platform == "darwin":
        assert same(repo, Path(str(repo).upper()))  # same folder typed in another case
        assert same(plain, Path(str(plain).upper()))  # also without git history


def _global_item(outcome: str) -> dict:
    return {"canonical_key": "global:python:g1", "tier": "global", "store": "python", "stable_id": "g1",
            "entry_id": "G-python-1", "title": "t", "outcome": outcome}


def test_projects_helped_shrinks_when_a_credit_is_withdrawn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gdir = tmp_path / "home" / ".mycelium" / "knowledge"
    gdir.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("MYCELIUM_GLOBAL_KNOWLEDGE_DIR", str(gdir))
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    assert ra._apply_to_global_ledger(a, "s1", [_global_item("verified_crash_resolved")])
    assert ra._apply_to_global_ledger(b, "s2", [_global_item("verified_crash_resolved")])
    rec = json.loads(fr.global_ledger_path(gdir).read_text())["entries"]["global:python:g1"]
    assert len(rec["projects_helped"]) == 2
    # Session s1 is re-evaluated and its credit becomes a repeat failure.
    assert ra._apply_to_global_ledger(a, "s1", [_global_item("post_injection_error")])
    rec = json.loads(fr.global_ledger_path(gdir).read_text())["entries"]["global:python:g1"]
    assert len(rec["projects_helped"]) == 1
    assert len(rec["projects_errored"]) == 1
    assert fr._multi_project_evidence(rec)[0] is False


def _triage_file(gdir: Path, body: str, newline: str = "\n") -> Path:
    path = gdir / "python-patterns.md"
    path.write_bytes(body.replace("\n", newline).encode("utf-8"))
    return path


ENTRY = (
    "### [2026-11-06] Reuse the session manager on duplicate mount\n"
    "**What:** Reuse the mounted session manager when `StreamableHTTPSessionError: duplicate mount` occurs.\n"
    "**Scope:** transferable\n"
    "{status}"
    "**Tags:** fastmcp, StreamableHTTPSessionError\n\n"
)


def _evidence_for(gdir: Path, keys: list[str]) -> None:
    fr.global_ledger_path(gdir).write_text(json.dumps({
        "schema_version": "3",
        "entries": {k: {"projects_helped": ["proj:a", "proj:b"], "post_injection_error": 0} for k in keys},
    }), encoding="utf-8")


def test_triage_upgrades_only_the_evidenced_entry_among_identical_headings(
    gdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MYCELIUM_GLOBAL_RECALL", "1")
    _triage_file(gdir, "# Python\n\n" + "".join(ENTRY.format(status="**Status:** unreviewed\n") for _ in range(3)))
    entries = fr.parse_global_knowledge(gdir)
    assert len(entries) == 3 and len({e["canonical_key"] for e in entries}) == 3
    _evidence_for(gdir, [entries[1]["canonical_key"]])
    res = fr.triage_global_knowledge(gdir, apply=True)
    assert res["upgraded_to_auto_verified"] == 1
    assert [e["status"] for e in fr.parse_global_knowledge(gdir)] == ["unreviewed", "auto-verified", "unreviewed"]


@pytest.mark.parametrize(
    ("status_block", "kept"),
    [
        ("**Status : unreviewed**\n", None),
        ("- **Status:** unreviewed\n", None),
        # Lines the parser does not read as Status stay byte for byte; triage changes
        # (or, when no line is read, adds) only the line the parser reads.
        ("**Status:**\n**Status:** unreviewed\n", "**Status:**\n"),
        ("    **Status:** unreviewed\n", "    **Status:** unreviewed\n"),
        ("**Status: unreviewed** (promoted)\n", "**Status: unreviewed** (promoted)\n"),
    ],
)
def test_triage_handles_every_status_spelling_once(
    gdir: Path, monkeypatch: pytest.MonkeyPatch, status_block: str, kept: str | None
) -> None:
    monkeypatch.setenv("MYCELIUM_GLOBAL_RECALL", "1")
    neighbour = ENTRY.format(status="**Status:** active\n").replace("Reuse the session", "Neighbour entry about the session")
    path = _triage_file(gdir, "# Python\n\n" + ENTRY.format(status=status_block) + neighbour)
    target = fr.parse_global_knowledge(gdir)[0]
    assert target["status"] == "unreviewed"
    _evidence_for(gdir, [target["canonical_key"]])
    before_neighbour = path.read_text(encoding="utf-8").split("### ")[2]
    res = fr.triage_global_knowledge(gdir, apply=True)
    text = path.read_text(encoding="utf-8")
    first = text.split("### ")[1]
    assert res["upgraded_to_auto_verified"] == 1
    assert first.count("**Status:** auto-verified") == 1
    assert first.lower().count("status") == (1 if kept is None else 2)
    if kept is not None:
        assert kept in first
    assert fr.parse_global_knowledge(gdir)[0]["status"] == "auto-verified"
    assert text.split("### ")[2] == before_neighbour


def test_triage_inserts_status_before_a_section_heading_and_keeps_crlf(
    gdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MYCELIUM_GLOBAL_RECALL", "1")
    path = _triage_file(gdir, "# Python\n\n" + ENTRY.format(status="") + "## Next section\n\nprose\n", newline="\r\n")
    entry = fr.parse_global_knowledge(gdir)[0]
    _evidence_for(gdir, [entry["canonical_key"]])
    assert fr.triage_global_knowledge(gdir, apply=True)["upgraded_to_auto_verified"] == 1
    raw = path.read_bytes().decode("utf-8")
    assert "\n" not in raw.replace("\r\n", "")
    assert raw.index("**Status:** auto-verified") < raw.index("## Next section")


@pytest.mark.parametrize(
    ("extra", "expected_clusters"),
    [
        ("- **Source**: alpha\n", 0),
        ("- source : alpha\n", 0),
        ("- **Note:** Adapted from alpha.\n", 0),
        ("- **Note:** promoted from int64 to float64 in exports.\n", 1),
        ("- **Source:** https://docs.python-requests.org/\n", 1),
        ("- **Note:** data source: GEO.\n", 1),
        ("- **Note:** copied from the parent frame.\n", 1),
    ],
)
def test_copy_filters_use_sibling_project_names(tmp_path: Path, gdir: Path, extra: str, expected_clusters: int) -> None:
    root = tmp_path / "lab"
    _project(root, "alpha", _learning(TITLE, RULE))
    _project(root, "beta", _learning(
        "Pass timeout to requests get helpers in batch workers jobs",
        "Set `timeout=15` on every `requests.get` call; a dead server otherwise blocks the scraper.",
        extra=extra,
    ))
    assert len(_clusters(root, gdir)) == expected_clusters


@pytest.mark.parametrize("variant", [RULE.rstrip("."), "In beta, " + RULE])
def test_near_verbatim_copies_do_not_count(tmp_path: Path, gdir: Path, variant: str) -> None:
    root = tmp_path / "lab"
    _project(root, "alpha", _learning(TITLE, RULE))
    _project(root, "beta", _learning(TITLE, variant))
    assert _clusters(root, gdir) == []


def test_cross_project_promotion_keeps_the_earliest_source_date(tmp_path: Path, gdir: Path) -> None:
    """The heading keeps the earliest source date; Last validated is the promotion date."""
    root = tmp_path / "lab"
    _project(root, "alpha", _learning(TITLE, RULE).replace("2026-11-10", "2026-10-01"))
    _project(root, "beta", _learning(
        "Pass timeout to requests get helpers in batch workers jobs",
        "Set `timeout=15` on every `requests.get` call; a dead server otherwise blocks the scraper.",
    ))
    fr.apply_promotions(root / "alpha", global_dir=gdir, siblings_root=root, include_cross_project=True, confirm=True)
    text = (next(gdir.glob("*.md"))).read_text(encoding="utf-8")
    assert f"### [2026-10-01] {TITLE}" in text
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    assert f"**Last validated:** {today}" in text


def test_worktree_credit_counts_once_in_the_global_ledger(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gdir = tmp_path / "home" / ".mycelium" / "knowledge"
    gdir.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("MYCELIUM_GLOBAL_KNOWLEDGE_DIR", str(gdir))
    repo = tmp_path / "proj"
    repo.mkdir()
    (repo / "README.md").write_text("x\n", encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "init")
    _git(repo, "worktree", "add", "-q", str(tmp_path / "proj-wt"))
    other = tmp_path / "other"
    other.mkdir()
    assert ra._apply_to_global_ledger(repo, "s1", [_global_item("verified_crash_resolved")])
    assert ra._apply_to_global_ledger(tmp_path / "proj-wt", "s2", [_global_item("verified_crash_resolved")])
    rec = json.loads(fr.global_ledger_path(gdir).read_text())["entries"]["global:python:g1"]
    assert len(rec["projects_helped"]) == 1  # one project, two checkouts
    assert ra._apply_to_global_ledger(other, "s3", [_global_item("verified_crash_resolved")])
    rec = json.loads(fr.global_ledger_path(gdir).read_text())["entries"]["global:python:g1"]
    assert len(rec["projects_helped"]) == 2  # control: a genuinely different project


def _ledger_rec(gdir: Path) -> dict:
    return json.loads(fr.global_ledger_path(gdir).read_text())["entries"]["global:python:g1"]


@pytest.fixture()
def ghome(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    gdir = tmp_path / "home" / ".mycelium" / "knowledge"
    gdir.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("MYCELIUM_GLOBAL_KNOWLEDGE_DIR", str(gdir))
    return gdir


def test_credit_before_and_after_the_first_commit_is_one_project(tmp_path: Path, ghome: Path) -> None:
    repo = tmp_path / "newproj"
    repo.mkdir()
    _git(repo, "init", "-q")
    assert ra._apply_to_global_ledger(repo, "s-before", [_global_item("verified_crash_resolved")])
    (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "first")
    assert ra._apply_to_global_ledger(repo, "s-after", [_global_item("verified_crash_resolved")])
    assert len(_ledger_rec(ghome)["projects_helped"]) == 1
    other = tmp_path / "otherproj"
    other.mkdir()
    assert ra._apply_to_global_ledger(other, "s-other", [_global_item("verified_crash_resolved")])
    assert len(_ledger_rec(ghome)["projects_helped"]) == 2  # control


def test_record_without_per_project_counts_keeps_its_lists(tmp_path: Path, ghome: Path) -> None:
    fr.global_ledger_path(ghome).write_text(json.dumps({
        "schema_version": "3",
        "entries": {"global:python:g1": {
            "canonical_key": "global:python:g1", "tier": "global", "store": "python", "stable_id": "g1",
            "entry_id": "G-python-1", "title": "t",
            "outcomes": {"post_injection_error": 2}, "times_injected": 2,
            "projects_helped": [], "projects_errored": ["proj:p1", "proj:p2"], "quarantined": True,
        }},
    }), encoding="utf-8")
    third = tmp_path / "third"
    third.mkdir()
    assert ra._apply_to_global_ledger(third, "s3", [_global_item("recovered_without_change")])
    rec = _ledger_rec(ghome)
    assert rec["projects_errored"] == ["proj:p1", "proj:p2"]
    assert rec["quarantined"] is True


def test_triage_keeps_plain_prose_status_lines(gdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MYCELIUM_GLOBAL_RECALL", "1")
    prose = "Status: 407 Proxy Authentication Required means the proxy wants credentials.\n"
    path = _triage_file(gdir, "# Python\n\n" + ENTRY.format(status=prose + "**Status:** unreviewed\n"))
    _evidence_for(gdir, [fr.parse_global_knowledge(gdir)[0]["canonical_key"]])
    assert fr.triage_global_knowledge(gdir, apply=True)["upgraded_to_auto_verified"] == 1
    text = path.read_text(encoding="utf-8")
    assert prose in text and "**Status:** auto-verified" in text and "unreviewed" not in text


def test_triage_bullet_without_space_is_rewritten_once(gdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MYCELIUM_GLOBAL_RECALL", "1")
    path = _triage_file(gdir, "# Python\n\n" + ENTRY.format(status="-**Status:** unreviewed\n"))
    _evidence_for(gdir, [fr.parse_global_knowledge(gdir)[0]["canonical_key"]])
    assert fr.triage_global_knowledge(gdir, apply=True)["upgraded_to_auto_verified"] == 1
    assert path.read_text(encoding="utf-8").lower().count("status") == 1


@pytest.mark.parametrize(
    ("status_line", "expected_line"),
    [
        ("- **Status:** unreviewed", "- **Status:** auto-verified"),
        ("- **Status**: unreviewed", "- **Status:** auto-verified"),
        ("* **Status:** unreviewed", "* **Status:** auto-verified"),
        ("-**Status:** unreviewed", "-**Status:** auto-verified"),
    ],
)
def test_triage_keeps_the_bullet_spelling(
    gdir: Path, monkeypatch: pytest.MonkeyPatch, status_line: str, expected_line: str
) -> None:
    """A bulleted Status line stays a bullet: the space after the bullet is kept."""
    monkeypatch.setenv("MYCELIUM_GLOBAL_RECALL", "1")
    path = _triage_file(gdir, "# Python\n\n" + ENTRY.format(status=status_line + "\n"))
    _evidence_for(gdir, [fr.parse_global_knowledge(gdir)[0]["canonical_key"]])
    assert fr.triage_global_knowledge(gdir, apply=True)["upgraded_to_auto_verified"] == 1
    assert expected_line in path.read_text(encoding="utf-8").splitlines()


def test_triage_keeps_each_lines_own_ending(gdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MYCELIUM_GLOBAL_RECALL", "1")
    neighbour = ENTRY.format(status="**Status:** active\r\n").replace("Reuse the session", "Neighbour entry about the session")
    path = _triage_file(gdir, "# Python\n\n" + ENTRY.format(status="**Status:** unreviewed\n") + neighbour)
    _evidence_for(gdir, [fr.parse_global_knowledge(gdir)[0]["canonical_key"]])
    before = path.read_bytes().decode("utf-8")
    assert fr.triage_global_knowledge(gdir, apply=True)["upgraded_to_auto_verified"] == 1
    after = path.read_bytes().decode("utf-8")
    assert after.count("\r\n") == before.count("\r\n") == 1
    assert after.split("### ")[2] == before.split("### ")[2]


@pytest.mark.parametrize(
    ("extra", "sibling", "expected_clusters"),
    [
        ("- **Note:** The warning comes from counts loaded with read_csv.\n", "counts", 1),
        ("- **Note:** Transferred from the umbrella meta-project.\n", "projC", 0),
        ("- **Note:** Transferred from projC last week.\n", "projC", 0),
    ],
)
def test_copy_filter_needs_a_provenance_verb_and_a_project(
    tmp_path: Path, gdir: Path, extra: str, sibling: str, expected_clusters: int
) -> None:
    root = tmp_path / "lab"
    _project(root, "alpha", _learning(TITLE, RULE))
    _project(root, "beta", _learning(
        "Pass timeout to requests get helpers in batch workers jobs",
        "Set `timeout=15` on every `requests.get` call; a dead server otherwise blocks the scraper.",
        extra=extra,
    ))
    _project(root, sibling, _learning("Unrelated note about plotting colours", "Use the Okabe-Ito palette in `plots.py`."))
    assert len(_clusters(root, gdir)) == expected_clusters
