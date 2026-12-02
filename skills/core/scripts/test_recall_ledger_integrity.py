"""Recall ledger integrity: release, cross-tier pauses, mixed builds, project identity, trims.

Each negative case is paired with a positive control in the same test or file, so a
"not shown / not counted / not promoted" result cannot come from the harness
silently doing nothing.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import active_recall as ar  # noqa: E402
import federated_recall as fr  # noqa: E402
import memory_index as mi  # noqa: E402
import recall_attribution as ra  # noqa: E402
from test_active_recall import _make_sample_repo  # noqa: E402

# Drives real shell hooks (bash 3.2 on macOS), so it runs in the macOS CI job too.
pytestmark = pytest.mark.platform

NAN_ERR = "ValueError: Input contains NaN weights"
CLAUDE_OK = {"stderr": "", "interrupted": False, "isImage": False, "noOutputExpected": False}
CMD = "pytest tests/test_quant.py"
LESSON = (
    "# Learnings\n\n"
    "### [2026-11-11] Legacy scipy quantile_transform crash on NaN weights\n"
    "- **Category:** failure\n"
    "- **Rule:** Filter NaN weights before calling quantile_transform; otherwise raises "
    "`ValueError: Input contains NaN weights`.\n"
    "- **Tags:** scipy, crash\n"
)
PROMPT = "Why does scipy quantile_transform crash with NaN weights?"
REPO_ROOT = _SCRIPT_DIR.parents[2]


@pytest.fixture()
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    (home / ".mycelium" / "knowledge").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("MYCELIUM_ACTIVE_RECALL", "1")
    monkeypatch.setenv("MYCELIUM_FEDERATED_RECALL", "0")
    monkeypatch.setenv("MYCELIUM_GLOBAL_RECALL", "0")
    monkeypatch.setenv("MYCELIUM_GLOBAL_KNOWLEDGE_DIR", str(home / ".mycelium" / "knowledge"))
    monkeypatch.delenv("MYCELIUM_KNOWLEDGE_DIR", raising=False)
    return home


@pytest.fixture()
def repo(tmp_path: Path, env: Path) -> Path:
    r = _make_sample_repo(tmp_path)
    (r / "src").mkdir(exist_ok=True)
    (r / "src" / "fix.py").write_text("x = 1\n", encoding="utf-8")
    return r


def _hook(payload: dict) -> dict:
    return ar.run_active_recall(payload)


def _fail(repo: Path, sid: str, cmd: str = CMD, err: str = NAN_ERR) -> dict:
    return _hook({"hook_event_name": "PostToolUseFailure", "session_id": sid, "cwd": str(repo),
                  "tool_name": "Bash", "tool_input": {"command": cmd}, "error": f"Exit code 1\n{err}"})


def _pass(repo: Path, sid: str, cmd: str = CMD) -> dict:
    return _hook({"hook_event_name": "PostToolUse", "session_id": sid, "cwd": str(repo),
                  "tool_name": "Bash", "tool_input": {"command": cmd},
                  "tool_response": {"stdout": "3 passed in 0.12s\n", **CLAUDE_OK}})


def _edit(repo: Path, sid: str, path: str = "src/fix.py") -> None:
    _hook({"hook_event_name": "PreToolUse", "session_id": sid, "cwd": str(repo), "tool_name": "Edit",
           "tool_input": {"file_path": path, "old_string": "a", "new_string": "b"}})
    target = repo / path
    target.write_text(target.read_text(encoding="utf-8") + "# fixed\n", encoding="utf-8")


def _stop(repo: Path, sid: str) -> dict:
    return _hook({"hook_event_name": "Stop", "session_id": sid, "cwd": str(repo), "stop_hook_active": False})


def _prompt(repo: Path, sid: str, prompt: str = PROMPT) -> dict:
    return _hook({"hook_event_name": "UserPromptSubmit", "session_id": sid, "cwd": str(repo), "prompt": prompt})


def _credit_session(repo: Path, sid: str) -> None:
    _fail(repo, sid)
    _edit(repo, sid)
    _pass(repo, sid)
    _stop(repo, sid)


def _blame_session(repo: Path, sid: str) -> dict:
    _fail(repo, sid)
    _fail(repo, sid)
    return _stop(repo, sid)


def _key_for(repo: Path, eid: str = "L-2") -> str:
    return next(e for e in mi.parse_living_entries(repo / ".living") if e["entry_id"] == eid)["canonical_key"]


def _rec(repo: Path, ckey: str) -> dict:
    return json.loads((repo / ".mycelium" / "recall-ledger.json").read_text(encoding="utf-8"))["entries"][ckey]


def _shown(res: dict) -> bool:
    text = json.dumps(res.get("hook_output") or {})
    return "quantile_transform" in text


# --- Release lifts the pause, not the failure history ---------------------


def test_release_lifts_pause_but_failures_still_block_helpful_and_promotion(repo: Path, env: Path) -> None:
    ck = _key_for(repo)
    for i in range(2):
        _credit_session(repo, f"cred{i}")
    # Positive control: two credits and no failures is helpful and a promotion candidate.
    assert _rec(repo, ck)["verified_crash_resolved"] == 2
    assert [r["entry_id"] for r in ra.build_report(repo, include_promotion=False)["verified_helpful"]] == ["L-2"]
    scan = fr.scan_promotion_candidates(repo, global_dir=env / ".mycelium" / "knowledge")
    assert [c["entry_id"] for c in scan["candidate_global_promotion"]] == ["L-2"]

    for i in range(4):
        _blame_session(repo, f"blame{i}")
    rec = _rec(repo, ck)
    assert rec["quarantined"] is True and rec["post_injection_error"] == 4
    assert ck.lower() in mi._load_quarantined_keys(repo)

    assert ra.main(["release", "L-2", "--repo", str(repo)]) == 0
    rec = _rec(repo, ck)
    # The pause is lifted ...
    assert rec["quarantined"] is False
    assert ck.lower() not in mi._load_quarantined_keys(repo)
    # ... but the four repeat failures still count against helpfulness and promotion.
    assert rec["post_injection_error"] == 4
    assert rec["released_post_injection_error"] == 4
    assert rec["escalation"] != "verified_helpful"
    report = ra.build_report(repo, include_promotion=False)
    assert "L-2" not in [r["entry_id"] for r in report["verified_helpful"]]
    assert "L-2" not in [r["entry_id"] for r in report["quarantined"]]
    text = ra.format_report_text(report)
    helpful_block = text.split("## Verified Helpful", 1)[1].split("##", 1)[0]
    assert "L-2" not in helpful_block
    scan = fr.scan_promotion_candidates(repo, global_dir=env / ".mycelium" / "knowledge")
    assert scan["candidate_global_promotion"] == []


def test_release_then_two_new_net_failures_pause_again(repo: Path) -> None:
    ck = _key_for(repo)
    for i in range(2):
        _blame_session(repo, f"b{i}")
    assert _rec(repo, ck)["quarantined"] is True
    assert ra.release_entry(repo, ck)["ok"] is True
    assert _rec(repo, ck)["quarantined"] is False
    _blame_session(repo, "after0")
    # One new failure since release does not re-pause (the released two are not recounted).
    assert _rec(repo, ck)["quarantined"] is False
    assert _rec(repo, ck)["post_injection_error"] == 3
    _blame_session(repo, "after1")
    rec = _rec(repo, ck)
    assert rec["quarantined"] is True
    assert rec["post_injection_error"] == 4


def _local_item(repo: Path, outcome: str) -> dict:
    ck = _key_for(repo)
    return {"canonical_key": ck, "tier": "local", "store": "sample_repo", "stable_id": ck.rsplit(":", 1)[-1],
            "entry_id": "L-2", "source_file": "learnings", "title": "t", "mitigation_type": "ambient-awareness",
            "status": "active", "outcome": outcome}


def test_released_failure_reevaluated_away_leaves_the_lifetime_count(repo: Path) -> None:
    ck = _key_for(repo)
    for sid in ("s1", "s2"):
        assert ra._apply_to_ledger(repo, sid, [_local_item(repo, "post_injection_error")])[0]
    assert _rec(repo, ck)["quarantined"] is True
    assert ra.release_entry(repo, ck)["ok"] is True
    assert _rec(repo, ck)["post_injection_error"] == 2  # lifetime kept
    # s1 is re-evaluated and is no longer a repeat failure: one failure remains in total.
    assert ra._apply_to_ledger(repo, "s1", [_local_item(repo, "injected_reactive_unresolved")])[0]
    rec = _rec(repo, ck)
    assert rec["post_injection_error"] == 1
    assert rec["released_post_injection_error"] == 1
    assert rec["outcomes"]["post_injection_error"] == 0
    assert rec["quarantined"] is False


def _global_item(outcome: str) -> dict:
    return {"canonical_key": "global:python:g1", "tier": "global", "store": "python", "stable_id": "g1",
            "entry_id": "G-python-1", "title": "t", "outcome": outcome}


def _grec(gdir: Path) -> dict:
    return json.loads(fr.global_ledger_path(gdir).read_text(encoding="utf-8"))["entries"]["global:python:g1"]


def test_global_release_keeps_failures_out_of_auto_verified_evidence(tmp_path: Path, env: Path) -> None:
    gdir = env / ".mycelium" / "knowledge"
    projects = {}
    for name in ("a", "b", "c", "d"):
        projects[name] = tmp_path / name
        projects[name].mkdir()
    assert ra._apply_to_global_ledger(projects["a"], "s1", [_global_item("verified_crash_resolved")])
    assert ra._apply_to_global_ledger(projects["b"], "s2", [_global_item("verified_crash_resolved")])
    # Positive control: credits from two projects and no failures are auto-verified evidence.
    assert fr._multi_project_evidence(_grec(gdir))[0] is True
    for i, name in enumerate(("c", "c", "d", "d")):
        assert ra._apply_to_global_ledger(projects[name], f"e{i}", [_global_item("post_injection_error")])
    rec = _grec(gdir)
    assert rec["quarantined"] is True
    assert fr._multi_project_evidence(rec)[0] is False

    res = ra.release_entry(projects["a"], "global:python:g1", use_global=True)
    assert res["ok"] is True
    rec = _grec(gdir)
    assert rec["quarantined"] is False
    assert rec["post_injection_error"] == 4
    assert rec["escalation"] != "verified_helpful"
    assert fr._multi_project_evidence(rec)[0] is False
    # A later neutral session in another project neither re-pauses nor unblocks it.
    e = tmp_path / "e"
    e.mkdir()
    assert ra._apply_to_global_ledger(e, "s9", [_global_item("recovered_without_change")])
    rec = _grec(gdir)
    assert rec["quarantined"] is False
    assert rec["post_injection_error"] == 4
    assert fr._multi_project_evidence(rec)[0] is False


# --- A pause recorded in the child applies to parent and global lessons ---


def _umbrella(tmp_path: Path) -> tuple[Path, Path]:
    umb = tmp_path / "lab"
    (umb / ".living").mkdir(parents=True)
    (umb / ".living" / "learnings.md").write_text(LESSON, encoding="utf-8")
    child = umb / "child"
    (child / ".living").mkdir(parents=True)
    (child / ".living" / "learnings.md").write_text("# Learnings\n", encoding="utf-8")
    (child / ".living" / "conventions.md").write_text("# Conventions\n", encoding="utf-8")
    (child / ".mycelium").mkdir()
    return umb, child


def test_child_quarantine_of_parent_lesson_suppresses_unprompted_push(
    tmp_path: Path, env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MYCELIUM_FEDERATED_RECALL", "1")
    _umb, child = _umbrella(tmp_path)
    assert _shown(_prompt(child, "p0"))  # control: pushed before any blame
    advisory = ""
    for i in range(2):
        out = _blame_session(child, f"b{i}")
        advisory += json.dumps(out.get("hook_output") or {})
    lg = json.loads((child / ".mycelium" / "recall-ledger.json").read_text(encoding="utf-8"))
    paused = [k for k, v in lg["entries"].items() if v.get("quarantined")]
    assert paused and all(k.lower().startswith("parent:lab:") for k in paused)
    assert "Paused" in advisory
    # The announced pause holds: the next unprompted prompt does not push the lesson ...
    assert not _shown(_prompt(child, "after"))
    # ... a matching confirmed failure still shows it ...
    assert _shown(_fail(child, "err-after"))
    # ... and releasing it restores the push.
    assert ra.release_entry(child, paused[0])["ok"] is True
    assert _shown(_prompt(child, "released"))


def test_child_quarantine_of_global_lesson_suppresses_unprompted_push(
    tmp_path: Path, env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MYCELIUM_GLOBAL_RECALL", "1")
    gdir = env / ".mycelium" / "knowledge"
    (gdir / "python-patterns.md").write_text(
        "# Python Patterns\n\n### [2026-11-06] Filter NaN weights before scipy quantile_transform\n"
        "**What:** Drop NaN weights before calling `quantile_transform`; otherwise it raises "
        "`ValueError: Input contains NaN weights`.\n"
        "**Scope:** transferable\n**Status:** active\n**Tags:** scipy, quantile_transform, NaN\n",
        encoding="utf-8",
    )
    proj = tmp_path / "gamma"
    (proj / ".living").mkdir(parents=True)
    (proj / ".living" / "learnings.md").write_text("# Learnings\n", encoding="utf-8")
    (proj / ".mycelium").mkdir()
    assert _shown(_prompt(proj, "p0"))  # control
    for i in range(2):
        _blame_session(proj, f"b{i}")
    lg = json.loads((proj / ".mycelium" / "recall-ledger.json").read_text(encoding="utf-8"))
    paused = [k for k, v in lg["entries"].items() if v.get("quarantined")]
    assert paused and all(k.startswith("global:") for k in paused)
    assert not _shown(_prompt(proj, "after"))
    assert _shown(_fail(proj, "err-after"))
    # The shared global ledger still needs two projects: it is not paused for everyone.
    other = tmp_path / "delta"
    (other / ".living").mkdir(parents=True)
    (other / ".living" / "learnings.md").write_text("# Learnings\n", encoding="utf-8")
    assert _shown(_prompt(other, "o0"))


# --- An older build relabelling the ledger does not erase history ---------


def _old_build_relabel(repo: Path) -> None:
    """What an older build's Stop does to a v3 ledger: keep known fields, write schema "2"."""
    path = repo / ".mycelium" / "recall-ledger.json"
    raw = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps({
        "schema_version": "2",
        "updated_at": raw.get("updated_at", ""),
        "sessions_seen": raw.get("sessions_seen", []) + ["old1"],
        "session_outcomes": raw.get("session_outcomes", {}),
        "entries": raw.get("entries", {}),
    }, indent=2, sort_keys=True), encoding="utf-8")


PARQUET = (
    "\n### [2026-11-12] Parquet writer rejects object columns\n- **Category:** failure\n"
    "- **Rule:** Cast object columns to string before `to_parquet`; otherwise raises "
    "`ArrowTypeError: Expected bytes, got a 'int' object`.\n- **Tags:** parquet, arrow\n"
)
ARROW_ERR = "ArrowTypeError: Expected bytes, got a 'int' object"


def _quarantine_in_upgraded_repo(repo: Path) -> str:
    with open(repo / ".living" / "learnings.md", "a", encoding="utf-8") as fh:
        fh.write(PARQUET)
    ck = _key_for(repo)
    # The repo was used by the older build first: the one-time migration archive exists.
    (repo / ".mycelium").mkdir(parents=True, exist_ok=True)
    first = {"schema_version": "2", "entries": {"local:sample_repo:old": {"entry_id": "L-9", "quarantined": True}}}
    (repo / ".mycelium" / "recall-ledger.json").write_text(json.dumps(first), encoding="utf-8")
    _fail(repo, "mig", "python3 other.py", err=ARROW_ERR)
    _stop(repo, "mig")
    assert (repo / ".mycelium" / "recall-ledger.pre-v3.json").is_file()
    for i in range(2):
        _blame_session(repo, f"new{i}")
    assert _rec(repo, ck)["quarantined"] is True
    return ck


def _assert_history_survives(repo: Path, ck: str, capsys: pytest.CaptureFixture[str]) -> None:
    archive = repo / ".mycelium" / "recall-ledger.pre-v3.json"
    archived_first = archive.read_text(encoding="utf-8")
    # Recall keeps reading the pause while the relabelled file is in place.
    assert ck.lower() in mi._load_quarantined_keys(repo)
    capsys.readouterr()
    _fail(repo, "new9")
    _stop(repo, "new9")
    rec = _rec(repo, ck)
    assert json.loads((repo / ".mycelium" / "recall-ledger.json").read_text())["schema_version"] == "3"
    assert rec["quarantined"] is True
    assert rec["post_injection_error"] >= 2
    assert ck.lower() in mi._load_quarantined_keys(repo)
    # Nothing is deleted: the first archive is untouched and the relabelled file is kept.
    assert archive.read_text(encoding="utf-8") == archived_first
    kept = sorted(p.name for p in (repo / ".mycelium").glob("recall-ledger.downgraded-*.json"))
    assert len(kept) == 1
    assert json.loads((repo / ".mycelium" / kept[0]).read_text())["schema_version"] == "2"
    assert "older build" in capsys.readouterr().err


def test_relabelled_ledger_is_recovered_not_reset(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    ck = _quarantine_in_upgraded_repo(repo)
    _old_build_relabel(repo)
    _assert_history_survives(repo, ck, capsys)
    # Recovery is idempotent: another Stop neither re-archives nor changes the record.
    _stop(repo, "new9")
    assert len(list((repo / ".mycelium").glob("recall-ledger.downgraded-*.json"))) == 1


def test_genuine_first_migration_still_archives_once(repo: Path) -> None:
    """Negative twin: with no v3 mirror, a schema-2 ledger is the old data and is archived."""
    old = {"schema_version": "2", "entries": {_key_for(repo): {"entry_id": "L-2", "quarantined": True}}}
    (repo / ".mycelium").mkdir(parents=True, exist_ok=True)
    (repo / ".mycelium" / "recall-ledger.json").write_text(json.dumps(old), encoding="utf-8")
    assert mi._load_quarantined_keys(repo) == set()
    _fail(repo, "s1")
    _stop(repo, "s1")
    assert json.loads((repo / ".mycelium" / "recall-ledger.pre-v3.json").read_text()) == old
    assert not list((repo / ".mycelium").glob("recall-ledger.downgraded-*.json"))


def test_deleted_ledger_is_not_resurrected_from_the_mirror(repo: Path) -> None:
    ck = _key_for(repo)
    for i in range(2):
        _blame_session(repo, f"b{i}")
    assert _rec(repo, ck)["quarantined"] is True
    (repo / ".mycelium" / "recall-ledger.json").unlink()
    assert ck.lower() not in mi._load_quarantined_keys(repo)
    _fail(repo, "s9")
    _stop(repo, "s9")
    assert _rec(repo, ck)["quarantined"] is False


def test_later_rewrite_without_mirror_is_kept_not_discarded(repo: Path) -> None:
    """A relabel of a ledger written before mirrors existed is kept under its own name."""
    myc = repo / ".mycelium"
    myc.mkdir(parents=True, exist_ok=True)
    first = json.dumps({"schema_version": "2", "entries": {"local:sample_repo:old": {"entry_id": "L-9"}}})
    (myc / "recall-ledger.pre-v3.json").write_text(first, encoding="utf-8")
    later = json.dumps({"schema_version": "2", "entries": {_key_for(repo): {"entry_id": "L-2", "quarantined": True,
                                                                           "post_injection_error": 2}}})
    (myc / "recall-ledger.json").write_text(later, encoding="utf-8")
    _fail(repo, "s1")
    _stop(repo, "s1")
    assert (myc / "recall-ledger.pre-v3.json").read_text(encoding="utf-8") == first
    kept = list(myc.glob("recall-ledger.downgraded-*.json"))
    assert len(kept) == 1 and kept[0].read_text(encoding="utf-8") == later
    assert json.loads((myc / "recall-ledger.json").read_text())["schema_version"] == "3"


def test_relabelled_global_ledger_is_recovered(
    tmp_path: Path, env: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    gdir = env / ".mycelium" / "knowledge"
    for i, name in enumerate(("c", "c", "d", "d")):
        p = tmp_path / name
        p.mkdir(exist_ok=True)
        assert ra._apply_to_global_ledger(p, f"e{i}", [_global_item("post_injection_error")])
    assert _grec(gdir)["quarantined"] is True
    gpath = fr.global_ledger_path(gdir)
    raw = json.loads(gpath.read_text(encoding="utf-8"))
    raw["schema_version"] = "2"
    gpath.write_text(json.dumps(raw), encoding="utf-8")
    capsys.readouterr()
    e = tmp_path / "e"
    e.mkdir()
    assert ra._apply_to_global_ledger(e, "s9", [_global_item("recovered_without_change")])
    rec = _grec(gdir)
    assert rec["quarantined"] is True and rec["post_injection_error"] == 4
    assert len(list(gpath.parent.glob("global-recall-ledger.downgraded-*.json"))) == 1
    assert "older build" in capsys.readouterr().err


def test_genuine_pre_v3_global_ledger_is_not_restored(tmp_path: Path, env: Path) -> None:
    """Negative twin: with no mirror, a schema-2 global ledger is old data and is not carried over."""
    gdir = env / ".mycelium" / "knowledge"
    gpath = fr.global_ledger_path(gdir)
    gpath.write_text(json.dumps({"schema_version": "2", "entries": {"global:python:g1": {
        "quarantined": True, "post_injection_error": 9}}}), encoding="utf-8")
    p = tmp_path / "p"
    p.mkdir()
    assert ra._apply_to_global_ledger(p, "s1", [_global_item("recovered_without_change")])
    rec = _grec(gdir)
    assert rec["quarantined"] is False and rec["post_injection_error"] == 0
    assert not list(gpath.parent.glob("global-recall-ledger.downgraded-*.json"))


# --- An unrelated-history merge does not split one project ----------------


def _git(cwd: Path, *args: str, date: str = "2026-01-01T00:00:00Z") -> str:
    env = {**os.environ, "GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date, "GIT_CONFIG_NOSYSTEM": "1"}
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "init.defaultBranch=main",
         "-c", "commit.gpgsign=false", *args],
        cwd=cwd, check=True, capture_output=True, text=True, env=env,
    ).stdout.strip()


def _repo_with_root(path: Path, label: str) -> str:
    path.mkdir(parents=True)
    (path / ".living").mkdir()
    (path / f"{label}.txt").write_text(label + "\n", encoding="utf-8")
    _git(path, "init", "-q")
    _git(path, "add", "-A")
    _git(path, "commit", "-qm", label)
    return _git(path, "rev-parse", "HEAD")


def _lib_and_app(tmp_path: Path) -> tuple[Path, Path, Path]:
    """lib root sorts below app root (the case where sorted()[0] picks the merged-in root)."""
    for n in range(200):
        base = tmp_path / f"t{n}"
        lib_root = _repo_with_root(base / "lib", f"lib{n}")
        app_root = _repo_with_root(base / "app", f"app{n}")
        if lib_root < app_root:
            clone = base / "app-clone"
            _git(base, "clone", "-q", str(base / "app"), str(clone))
            app = base / "app"
            _git(app, "pull", "-q", "--no-rebase", "--allow-unrelated-histories", "--no-edit", str(base / "lib"), "main")
            roots = _git(app, "rev-list", "--max-parents=0", "HEAD").split()
            assert sorted(roots) == sorted([lib_root, app_root])
            return base / "lib", app, clone
    pytest.fail("could not build a lib root that sorts below the app root")


def _overlap(x: Path, y: Path) -> bool:
    return bool(set(ra.project_identity(x)["aliases"]) & set(ra.project_identity(y)["aliases"]))


def test_unrelated_history_merge_keeps_one_project_identity(tmp_path: Path, env: Path) -> None:
    _lib, app, clone = _lib_and_app(tmp_path)
    assert _overlap(app, clone)
    gdir = env / ".mycelium" / "knowledge"
    assert ra._apply_to_global_ledger(app, "s1", [_global_item("verified_crash_resolved")])
    assert ra._apply_to_global_ledger(clone, "s2", [_global_item("verified_crash_resolved")])
    rec = _grec(gdir)
    assert len(rec["projects_helped"]) == 1
    assert fr._multi_project_evidence(rec)[0] is False


def test_unrelated_repositories_still_count_twice(tmp_path: Path, env: Path) -> None:
    x, y = tmp_path / "x", tmp_path / "y"
    _repo_with_root(x, "x")
    _repo_with_root(y, "y")
    assert not _overlap(x, y)
    gdir = env / ".mycelium" / "knowledge"
    assert ra._apply_to_global_ledger(x, "s1", [_global_item("verified_crash_resolved")])
    assert ra._apply_to_global_ledger(y, "s2", [_global_item("verified_crash_resolved")])
    assert len(_grec(gdir)["projects_helped"]) == 2


# --- Re-evaluating every session is idempotent past the session cap -------


def _blame_folder(repo: Path, sid: str, mtime: float) -> None:
    _fail(repo, sid)
    _fail(repo, sid)
    p = repo / ".mycelium" / "sessions" / sid / "active-recall-events.jsonl"
    os.utime(p, (mtime, mtime))


def _all_sessions(repo: Path) -> None:
    assert ra.main(["evaluate", "--repo", str(repo), "--all-sessions", "--update-ledger"]) == 0


def test_all_sessions_reevaluation_is_idempotent_past_the_cap(repo: Path) -> None:
    ck = _key_for(repo)
    _blame_folder(repo, "real0", 1_000_000)
    _blame_folder(repo, "real1", 1_000_100)
    _all_sessions(repo)
    assert _rec(repo, ck)["post_injection_error"] == 2
    # Fill the session list up to the cap with sessions that touched nothing.
    path = repo / ".mycelium" / "recall-ledger.json"
    lg = json.loads(path.read_text(encoding="utf-8"))
    fillers = [f"filler-{i:04d}" for i in range(998)]
    lg["sessions_seen"] += fillers
    lg["session_outcomes"].update({f: {} for f in fillers})
    path.write_text(json.dumps(lg), encoding="utf-8")
    _blame_folder(repo, "real2", 1_000_200)
    _all_sessions(repo)  # real2 is new: counted once; the oldest session ids leave the map
    assert _rec(repo, ck)["post_injection_error"] == 3
    for _ in range(3):
        _all_sessions(repo)
        assert _rec(repo, ck)["post_injection_error"] == 3
        assert _rec(repo, ck)["times_injected"] == 3
    # A plain Stop for an old, already folded session is a no-op too.
    ra.evaluate_session(repo, session_id="real0", update_ledger=True)
    assert _rec(repo, ck)["post_injection_error"] == 3
    # Positive control: a genuinely new session after the cap is still counted.
    _blame_folder(repo, "real3", 1_000_300)
    _all_sessions(repo)
    assert _rec(repo, ck)["post_injection_error"] == 4


# --- Ledgers released by an earlier build ----------------------
# That build's release set the stored top-level post_injection_error to 0 (keeping the
# count only in released_post_injection_error). promote and triage-global read the
# ledger JSON directly, so they must derive the lifetime count instead of trusting it.


def _as_earlier_build_release(path: Path, ckey: str) -> None:
    lg = json.loads(path.read_text(encoding="utf-8"))
    rec = lg["entries"][ckey]
    assert rec["released_post_injection_error"] >= 1 and rec["outcomes"]["post_injection_error"] == 0
    rec["post_injection_error"] = 0  # what that build's release_entry stored
    rec["escalation"] = "verified_helpful" if int(rec.get("verified_crash_resolved", 0)) >= 2 else "none"
    rec["quarantined"] = False
    path.write_text(json.dumps(lg, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def test_promotion_gate_counts_failures_released_by_an_older_build(repo: Path, env: Path) -> None:
    gdir = env / ".mycelium" / "knowledge"
    ck = _key_for(repo)
    for i in range(2):
        _credit_session(repo, f"cred{i}")
    for i in range(4):
        _blame_session(repo, f"blame{i}")
    assert ra.release_entry(repo, ck)["ok"] is True
    path = repo / ".mycelium" / "recall-ledger.json"
    _as_earlier_build_release(path, ck)
    # No Stop in between: promote reads the stale record as written.
    assert fr.scan_promotion_candidates(repo, global_dir=gdir)["candidate_global_promotion"] == []
    # Positive control: the same record with no released failures is a candidate.
    lg = json.loads(path.read_text(encoding="utf-8"))
    lg["entries"][ck]["released_post_injection_error"] = 0
    path.write_text(json.dumps(lg), encoding="utf-8")
    assert [c["entry_id"] for c in fr.scan_promotion_candidates(repo, global_dir=gdir)["candidate_global_promotion"]] == ["L-2"]


def test_auto_verified_gate_counts_failures_released_by_an_older_build(tmp_path: Path, env: Path) -> None:
    gdir = env / ".mycelium" / "knowledge"
    for name in ("a", "b", "c", "d"):
        (tmp_path / name).mkdir()
    assert ra._apply_to_global_ledger(tmp_path / "a", "s1", [_global_item("verified_crash_resolved")])
    assert ra._apply_to_global_ledger(tmp_path / "b", "s2", [_global_item("verified_crash_resolved")])
    for i, name in enumerate(("c", "c", "d", "d")):
        assert ra._apply_to_global_ledger(tmp_path / name, f"e{i}", [_global_item("post_injection_error")])
    assert ra.release_entry(tmp_path / "a", "global:python:g1", use_global=True)["ok"] is True
    path = fr.global_ledger_path(gdir)
    _as_earlier_build_release(path, "global:python:g1")
    rec = _grec(gdir)
    assert fr._multi_project_evidence(rec)[0] is False
    # Positive control: no released failures, credits from two projects -> evidence.
    assert fr._multi_project_evidence({**rec, "released_post_injection_error": 0})[0] is True
    # Unknown or malformed counts degrade to "no evidence", never a crash.
    assert fr._multi_project_evidence({**rec, "released_post_injection_error": "x"})[0] is False
    assert fr._multi_project_evidence({**rec, "outcomes": "x", "released_post_injection_error": 0})[0] is False
    no_outcomes = {k: v for k, v in rec.items() if k != "outcomes"}
    assert fr._multi_project_evidence({**no_outcomes, "released_post_injection_error": 0})[0] is True


# --- The first-parent root identifies the project ----------------


def _with_lib_root(tmp_path: Path, tag: str, names: tuple[str, ...], lib_above: bool) -> tuple[Path, dict[str, str]]:
    """Build lib plus project repos whose roots sort on the requested side of lib's root."""
    for n in range(400):
        base = tmp_path / f"{tag}{n}"
        roots = {"lib": _repo_with_root(base / "lib", f"lib{tag}{n}")}
        for name in names:
            roots[name] = _repo_with_root(base / name, f"{name}{tag}{n}")
        if all((roots["lib"] > roots[x]) == lib_above for x in names):
            return base, roots
    pytest.fail("could not build the requested root order")


def _merge_lib(base: Path, project: str) -> None:
    _git(base / project, "pull", "-q", "--no-rebase", "--allow-unrelated-histories", "--no-edit",
         str(base / "lib"), "main")


@pytest.mark.parametrize("lib_above", [True, False])
def test_projects_that_merged_the_same_history_stay_distinct(tmp_path: Path, env: Path, lib_above: bool) -> None:
    base, roots = _with_lib_root(tmp_path, "v", ("pa", "pc"), lib_above)
    for p in ("pa", "pc"):
        _merge_lib(base, p)
        first_parent_roots = _git(base / p, "rev-list", "--max-parents=0", "--first-parent", "HEAD").split()
        assert first_parent_roots == [roots[p]]
    assert not _overlap(base / "pa", base / "pc")
    gdir = env / ".mycelium" / "knowledge"
    for i, p in enumerate(("pa", "pc")):
        for j in range(2):
            assert ra._apply_to_global_ledger(base / p, f"e{i}{j}", [_global_item("post_injection_error")])
    rec = _grec(gdir)
    assert len(rec["projects_errored"]) == 2
    assert rec["quarantined"] is True


@pytest.mark.parametrize("lib_above", [True, False])
def test_merged_in_library_project_stays_distinct_from_the_app(tmp_path: Path, env: Path, lib_above: bool) -> None:
    base, _roots = _with_lib_root(tmp_path, "b", ("app",), lib_above)
    clone = base / "app-clone"
    _git(base, "clone", "-q", str(base / "app"), str(clone))
    _merge_lib(base, "app")
    # The lagging clone (before the merge) and the merged app are one project ...
    assert _overlap(base / "app", clone)
    # ... and the library's own checkout is a different project.
    assert not _overlap(base / "app", base / "lib")
    gdir = env / ".mycelium" / "knowledge"
    assert ra._apply_to_global_ledger(base / "app", "s1", [_global_item("verified_crash_resolved")])
    assert ra._apply_to_global_ledger(clone, "s2", [_global_item("verified_crash_resolved")])
    assert len(_grec(gdir)["projects_helped"]) == 1
    assert ra._apply_to_global_ledger(base / "lib", "s3", [_global_item("verified_crash_resolved")])
    assert len(_grec(gdir)["projects_helped"]) == 2
