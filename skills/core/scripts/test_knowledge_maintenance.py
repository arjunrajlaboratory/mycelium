"""SessionStart does the knowledge store's deterministic maintenance itself.

It used to tell the agent to "Dispatch a background capable subagent
(max_turns: 15)" for the daily knowledge audit and for the cross-project
transfer, "silently alongside your current task", and to create a missing
store "silently as a background task". The deterministic parts (creating the
store, finding promotion candidates by exact title, staleness, INDEX counts,
the stamp, the audit log) now run in code. Promotion stays automatic: the
agent gets the candidate list and the writer's command, to run in a
background subagent for the ones that apply beyond their project; the
transfer stays an optional offer.

SessionStart never waits on the audit: it emits its context, then launches
the audit in its own session. The audit leaves its notice for the
repository's next start, which shows it and removes it once the emitted
context carries it whole. Tests set MYCELIUM_KNOWLEDGE_AUDIT_WAIT=1 so the
launch waits for the audit (still after the context is emitted).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import stat
import subprocess
import sys
import time
from datetime import date, timedelta
from pathlib import Path

import pytest

pytestmark = pytest.mark.platform

HERE = Path(__file__).resolve().parent
HEALTH = HERE.parent / "hooks" / "mycelium-health.sh"
AUDIT = HERE / "knowledge_audit.py"
DELEGATION = ("Dispatch", "subagent", "silently", "max_turns", "background", "Do not block")
# Promotion stays automatic: the instruction names a background subagent, but
# none of the old directive's pressure words.
BOOSTERS = ("silently", "max_turns", "Do not block", "MANDATORY", "IMPORTANT", "optional")
RECORD = HERE / "record_living_entry.py"
TODAY = date.today()


def _days_ago(n: int) -> str:
    return (TODAY - timedelta(days=n)).isoformat()


@pytest.fixture
def home(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    (home / ".mycelium" / "knowledge").mkdir(parents=True)
    return home


def _store(home: Path) -> Path:
    return home / ".mycelium" / "knowledge"


def _stamp(home: Path, age_hours: int) -> Path:
    stamp = _store(home) / ".last-audit"
    stamp.write_text(f"{int(time.time()) - age_hours * 3600} daily-audit\n")
    return stamp


def _repo(root: Path, learnings: str = "# Learnings\n") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    living = root / ".living"
    living.mkdir(exist_ok=True)
    (living / "learnings.md").write_text(learnings)
    for name in ("decisions.md", "conventions.md"):
        (living / name).write_text(f"# {name}\n")
    return root


def _learning(day: str, title: str) -> str:
    return f"\n### [{day}] {title}\n\n**Category**: gotcha\n\n**Rule**: something\n"


def _health(repo: Path, home: Path, host: str = "claude", wait: bool = True,
            **env_extra: str) -> tuple[str, dict]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("MYCELIUM_")}
    env.update(HOME=str(home), MYCELIUM_HOOK_HOST=host, **env_extra)
    if wait:
        env.setdefault("MYCELIUM_KNOWLEDGE_AUDIT_WAIT", "1")
    res = subprocess.run(
        ["bash", str(HEALTH)], cwd=repo, env=env, text=True, capture_output=True, timeout=60,
        input=json.dumps({"cwd": str(repo), "source": "startup", "session_id": f"s-{time.time_ns()}",
                          "hook_event_name": "SessionStart"}),
    )
    assert res.returncode == 0, res.stderr
    emitted = json.loads(res.stdout) if res.stdout.strip() else {}
    out = emitted.get("hookSpecificOutput", emitted)
    return out.get("additionalContext", ""), emitted


def _audited(repo: Path, home: Path, host: str = "claude", **env_extra: str) -> str:
    """Two starts: the first runs the due audit after its context is out and
    must not show its notice; the second shows what the audit found."""
    first, _ = _health(repo, home, host, **env_extra)
    assert "KNOWLEDGE AUDIT" not in first and "KNOWLEDGE PROMOTION" not in first
    context, _ = _health(repo, home, host, **env_extra)
    return context


def _notice_files(repo: Path) -> list[Path]:
    return list((repo / ".mycelium").rglob("knowledge-audit-notice.txt"))


def _stamp_is_fresh(stamp: Path) -> bool:
    first = stamp.read_text().split("\n")[0].split()
    return len(first) == 2 and first[1] == "daily-audit" and abs(int(first[0]) - time.time()) < 120


def test_due_audit_runs_in_code_and_lists_unpromoted_recent_titles(tmp_path, home):
    stamp = _stamp(home, 48)
    (_store(home) / "python-patterns.md").write_text(
        "# Python Patterns\n\n### [2026-01-02] Already promoted lesson\n\n**What:** x\n"
        f"**Last validated:** {_days_ago(3)}\n"
    )
    repo = _repo(tmp_path / "repo", "# Learnings\n"
                 + _learning(_days_ago(2), "Pandas merge drops NaN keys")
                 + _learning(_days_ago(1), "Already promoted lesson")
                 + _learning(_days_ago(40), "An old lesson outside the window")
                 + "\n```markdown\n### [" + _days_ago(1) + "] Fenced example heading\n```\n")
    _repo(repo / "sub", "# Learnings\n" + _learning(_days_ago(0), "Subproject lesson"))

    context = _audited(repo, home)

    assert _stamp_is_fresh(stamp)
    audit = context[context.index("KNOWLEDGE PROMOTION:"):].split("\n\n")[0]
    assert "2 learnings" in audit
    assert [title for _id, title in _listed(audit)] == [
        "Subproject lesson", "Pandas merge drops NaN keys"]
    for absent in ("Already promoted lesson", "An old lesson", "Fenced example heading"):
        assert absent not in audit
    _promotion(audit, repo)

    # Shown once: the emitted context carried it, so it is gone; and the
    # audit is not due again the same day.
    assert _notice_files(repo) == []
    context, _ = _health(repo, home)
    assert "KNOWLEDGE AUDIT" not in context and "KNOWLEDGE PROMOTION" not in context


ID = r"[0-9a-f]{8}"


def _listed(text: str) -> list[tuple[str, str]]:
    """(id, title) of each candidate the text shows; a title runs to the next
    candidate or the end of the list."""
    return re.findall(
        rf"\(({ID})\) (.*?)(?=; \({ID}\) |\. More candidates: |; the other \d+ come back"
        rf"|\.(?: \d+ global|$)| \[details omitted)", text)


def _candidates_file(repo: Path) -> Path:
    [found] = list((repo / ".mycelium").rglob("knowledge-promotion-candidates.json"))
    return found


def _promotion(text: str, repo: Path) -> None:
    """An instruction a subagent can carry out from the text alone. Titles,
    source roots and the store come from the candidates file by id: none of
    them is ever an argument the agent copies."""
    cfile = _candidates_file(repo)
    for part in ("background subagent", "if your host has one",
                 "after the current task's work, without interrupting it",
                 f"python3 {RECORD} global --candidates-file {shlex.quote(str(cfile))} "
                 "--candidate <its id>",
                 "--domain", "--what", "--evidence", "--when-useful",
                 "--promoted-by 'backfill by mycelium'", "applies beyond its project",
                 "needs no user input"):
        assert part in text, (part, text)
    for absent in ("--title", "--source-root", "--global-dir", *BOOSTERS):
        assert absent not in text, absent


def _promote(cfile: Path, cid: str, cwd: Path, home: Path, *extra: str) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.startswith("MYCELIUM_")}
    env["HOME"] = str(home)
    return subprocess.run(
        [sys.executable, str(RECORD), "global", "--candidates-file", str(cfile), "--candidate", cid,
         "--domain", "data-io", "--what", "A general pattern.", "--evidence", "Seen in a run.",
         "--when-useful", "When it applies.", "--promoted-by", "backfill by mycelium", *extra],
        cwd=cwd, env=env, capture_output=True, text=True)


def _store_titles(store: Path) -> list[str]:
    return [line[len("### [2026-01-01] "):].rstrip("\n")
            for f in sorted(store.glob("*.md")) if f.name not in ("INDEX.md", ".audit-log.md")
            for line in f.read_text(encoding="utf-8").splitlines(keepends=True)
            if re.match(r"### \[\d{4}-\d{2}-\d{2}\] ", line)]


def test_candidates_reach_the_writer_by_id_never_through_a_shell(tmp_path, home):
    # Titles hold `code`, $(...), "quotes", a leading "--" and non-ASCII;
    # the last one listed ends in a full stop, which the list's own full
    # stop follows. The agent passes only an id: the writer takes the exact
    # title, the source root and the audited store from the worker's file.
    _stamp(home, 48)
    store = tmp_path / "other store"
    store.mkdir()
    (store / ".last-audit").write_text(f"{int(time.time()) - 48 * 3600} daily-audit\n")
    titles = ['Pandas treats "NA" as missing: use `keep_default_na=False` not $(guess) — 欠損値',
              "--force is not a flag here",
              "Track 2 review needs the propagation step."]
    repo = _repo(tmp_path / "repo", "# Learnings\n" + _learning(_days_ago(0), titles[0]))
    _repo(repo / "Batch 2", "# Learnings\n" + _learning(_days_ago(1), titles[1])
          + _learning(_days_ago(2), titles[2]))
    context = _audited(repo, home, MYCELIUM_KNOWLEDGE_DIR=str(store))
    line = context[context.index("KNOWLEDGE PROMOTION:"):].split("\n\n")[0]
    listed = _listed(line)
    assert [title for _id, title in listed] == titles
    _promotion(line, repo)
    cfile = _candidates_file(repo)
    assert stat.S_IMODE(cfile.stat().st_mode) == 0o600
    for cid, _title in listed:
        res = _promote(cfile, cid, repo, home)
        assert res.returncode == 0, res.stderr
    assert sorted(_store_titles(store)) == sorted(titles)
    assert _store_titles(_store(home)) == []


def test_a_cut_list_never_changes_the_title_written(tmp_path, home):
    # A budget cut can end the shown list anywhere, even inside a title or
    # an id. Whatever is shown, the writer writes the title the worker
    # recorded for a whole id, and refuses a clipped one.
    _stamp(home, 48)
    repo = _repo(tmp_path / "repo", "# Learnings\n" + _learning(_days_ago(1), "Vectorization beats loops"))
    _health(repo, home)
    [notice] = _notice_files(repo)
    text = notice.read_text().strip()
    cfile = _candidates_file(repo)
    [(cid, title)] = _listed(text)
    clipped = text[:text.index(f"({cid}) ") + len(f"({cid}) Vector")]
    assert _listed(clipped + " [details omitted to fit the SessionStart budget]") == [(cid, "Vector")]
    for short in (cid[:5], cid[:-1]):
        res = _promote(cfile, short, repo, home)
        assert res.returncode == 2 and "not in" in res.stderr, res.stderr
    assert _store_titles(_store(home)) == []
    assert _promote(cfile, cid, repo, home).returncode == 0
    assert _store_titles(_store(home)) == ["Vectorization beats loops"]


def test_writer_refuses_unknown_ids_mixed_arguments_and_unsafe_candidate_files(tmp_path, home):
    _stamp(home, 48)
    repo = _repo(tmp_path / "repo", "# Learnings\n" + _learning(_days_ago(1), "First lesson"))
    _health(repo, home)
    cfile = _candidates_file(repo)
    [(cid, _title)] = _listed(_notice_files(repo)[0].read_text())
    assert _promote(cfile, "0" * 8, repo, home).returncode == 2
    assert _promote(cfile, cid, repo, home, "--title", "Other").returncode == 2
    linked = tmp_path / "linked.json"
    linked.symlink_to(cfile)
    assert _promote(linked, cid, repo, home).returncode == 2
    linked_dir = tmp_path / "linked-dir"
    linked_dir.symlink_to(cfile.parent)
    assert _promote(linked_dir / cfile.name, cid, repo, home).returncode == 2
    assert _store_titles(_store(home)) == []


def _due(store: Path) -> None:
    store.mkdir(exist_ok=True)
    (store / ".last-audit").write_text(f"{int(time.time()) - 48 * 3600} daily-audit\n")


def _file_ids(cfile: Path) -> dict[str, str]:
    return {row["id"]: row["title"] for row in json.loads(cfile.read_text())["candidates"]}


def test_ids_name_the_learning_its_project_and_the_store(tmp_path, home):
    # An id from one store's or one project's notice must not select a
    # candidate in another's file; the same learning, project and store keep
    # their id from day to day.
    repo = _repo(tmp_path / "repo", "# Learnings\n" + _learning(_days_ago(1), "Units need conversion."))
    other = _repo(tmp_path / "other", "# Learnings\n" + _learning(_days_ago(1), "Units need conversion"))
    cfile = tmp_path / "state" / "candidates.json"
    cfile.parent.mkdir()
    ids = {}
    for name, root in (("a", repo), ("b", repo), ("a again", repo), ("other", other)):
        store = tmp_path / ("store-" + name.split()[0])
        _due(store)
        res = _cli(store, root, "--candidates-file", str(cfile))
        assert res.returncode == 0, res.stderr
        [ids[name]] = _file_ids(cfile)
    assert ids["a"] == ids["a again"]
    assert len({ids["a"], ids["b"], ids["other"]}) == 3
    # The file now lists the other project's candidate: store A's id is refused.
    res = _promote(cfile, ids["a"], repo, home)
    assert res.returncode == 2 and "not in" in res.stderr


def test_ids_do_not_depend_on_how_the_store_and_project_are_spelled(tmp_path, home):
    # MYCELIUM_KNOWLEDGE_DIR=../../knowledge from two subfolders reaches one
    # store and one candidates file through two spellings; the paths keep
    # their spelling (never collapsing ..), but the id is the same, so the
    # first notice's id still works after the second audit.
    project = _repo(tmp_path / "project", "# Learnings\n" + _learning(_days_ago(1), "Units need conversion"))
    for sub in ("analysis", "pipeline"):
        (project / sub).mkdir()
    (tmp_path / "knowledge").mkdir()
    cfile = project / ".mycelium" / "candidates.json"
    cfile.parent.mkdir(exist_ok=True)
    ids = []
    for sub in ("analysis", "pipeline"):
        store = project / sub / ".." / ".." / "knowledge"
        _due(store)
        res = _cli(store, project / sub / "..", "--candidates-file", str(cfile))
        assert res.returncode == 0, res.stderr
        [cid] = _file_ids(cfile)
        ids.append(cid)
        assert f"{sub}/../../knowledge" in json.loads(cfile.read_text())["candidates"][0]["global_dir"]
    assert ids[0] == ids[1]
    res = _promote(cfile, ids[0], project, home)
    assert res.returncode == 0, res.stderr
    assert _store_titles(tmp_path / "knowledge") == ["Units need conversion"]


def _candidates_under(roots: list[Path], per_root: int) -> list[tuple[str, str, Path, str]]:
    return [(_days_ago(1), f"Lesson {r} {i}", root / ".living" / "learnings.md", f"lesson {r} {i}")
            for r, root in enumerate(roots) for i in range(per_root)]


def test_ids_resolve_the_store_once_and_each_project_once(tmp_path, monkeypatch):
    # Resolving a path can take a metadata round trip per component on a
    # network home: ten candidates must not mean twenty resolutions.
    ka = _ka()
    store, roots = tmp_path / "store", [tmp_path / "a", tmp_path / "b"]
    candidates = _candidates_under(roots, 5)
    real = os.path.realpath
    calls: list[str] = []

    def counting(path, *args, **kwargs):
        calls.append(os.fspath(path))
        return real(path, *args, **kwargs)

    monkeypatch.setattr(ka.os.path, "realpath", counting)
    ids = ka.candidate_ids(candidates, store)
    monkeypatch.undo()
    assert sorted(calls) == sorted([str(store), *map(str, roots)])
    # Ids for ordinary paths are the ones 284733b gave, so candidates files
    # already written stay valid.
    assert ids == [hashlib.sha256("\0".join((key, real(path.parent.parent), real(store)))
                                  .encode("utf-8")).hexdigest()[:8]
                   for _w, _t, path, key in candidates]


def test_a_path_that_is_not_utf8_still_gets_an_id_and_the_audit_stamps(tmp_path, home, monkeypatch):
    # On Linux a store or project resolved through a symlink can name a
    # directory with a byte that is not UTF-8: realpath returns it
    # surrogate-escaped, and the id must still be made from it.
    ka = _ka()
    real = os.path.realpath
    odd = lambda path, *a, **k: real(path, *a, **k) + "/caf\udce9"  # noqa: E731
    monkeypatch.setattr(ka.os.path, "realpath", odd)
    ids = ka.candidate_ids(_candidates_under([tmp_path / "a"], 2), tmp_path / "store")
    monkeypatch.undo()
    assert len(set(ids)) == 2

    store = _store(home)
    stamp = _stamp(home, 48)
    repo = _repo(tmp_path / "repo", "# Learnings\n" + _learning(_days_ago(1), "A lesson"))
    (repo / ".mycelium").mkdir(exist_ok=True)
    for_root = lambda path, *a, **k: (  # noqa: E731
        real(path, *a, **k) + "/caf\udce9" if real(path) == real(repo) else real(path, *a, **k))
    monkeypatch.setattr(ka.os.path, "realpath", for_root)
    assert ka.audit(store, repo, 14, 90, time.monotonic() + 30,
                    repo / ".mycelium" / "notice.txt") == 0
    monkeypatch.undo()
    assert _stamp_is_fresh(stamp)
    assert "KNOWLEDGE PROMOTION" in (repo / ".mycelium" / "notice.txt").read_text()


def test_a_candidates_file_in_the_store_or_on_the_notice_is_refused(tmp_path, home):
    # A candidates file inside the knowledge store (directly or through a
    # symlink) or on the notice itself is neither written nor removed; the
    # audit still completes and stamps.
    store = tmp_path / "store"
    _due(store)
    (store / "INDEX.md").write_text("# Index\n")
    repo = _repo(tmp_path / "repo", "# Learnings\n" + _learning(_days_ago(1), "A lesson"))
    empty = _repo(tmp_path / "empty")
    link = tmp_path / "link.json"
    link.symlink_to(store / ".audit-log.md")
    for target, root in ((store / ".audit-log.md", repo), (link, repo),
                         (store / "INDEX.md", empty), (store / "new.json", repo)):
        _due(store)
        before = (store / "INDEX.md").read_text()
        res = _cli(store, root, "--candidates-file", str(target))
        assert res.returncode == 0, res.stderr
        assert _stamp_is_fresh(store / ".last-audit")
        assert (store / "INDEX.md").read_text().startswith(before.splitlines()[0])
        assert (store / ".audit-log.md").read_text().startswith("# Knowledge Audit Log\n")
        assert not (store / "new.json").exists()
        assert "KNOWLEDGE PROMOTION" not in res.stdout
    notice = tmp_path / "notice.txt"
    _due(store)
    res = _cli(store, repo, "--notice-file", str(notice), "--candidates-file", str(notice))
    assert res.returncode == 0, res.stderr
    assert _stamp_is_fresh(store / ".last-audit")
    assert not notice.exists() or "KNOWLEDGE PROMOTION" not in notice.read_text()


def test_writer_refuses_a_candidates_file_inside_the_store(tmp_path, home):
    store = _store(home)
    repo = _repo(tmp_path / "repo")
    cfile = store / "candidates.json"
    cfile.write_text(json.dumps({"version": 1, "candidates": [
        {"id": "abcdef12", "title": "A lesson", "source_root": str(repo),
         "global_dir": str(store)}]}))
    cfile.chmod(0o600)
    res = _promote(cfile, "abcdef12", repo, home)
    assert res.returncode == 2 and "store" in res.stderr, res.stderr
    assert _store_titles(store) == []


def test_an_unwritable_audit_log_does_not_stop_the_audit(tmp_path, home):
    # Appending to the log is best effort: the stamp and the notice still
    # land, so the audit is not due again at every start.
    stamp = _stamp(home, 48)
    log = _store(home) / ".audit-log.md"
    log.write_text("# Knowledge Audit Log\n")
    log.chmod(0o444)
    try:
        repo = _repo(tmp_path / "repo", "# Learnings\n" + _learning(_days_ago(1), "First lesson"))
        context = _audited(repo, home)
        assert "KNOWLEDGE PROMOTION:" in context
        assert _stamp_is_fresh(stamp)
        assert log.read_text() == "# Knowledge Audit Log\n"
    finally:
        log.chmod(0o644)


def test_one_candidate_reads_as_one(tmp_path, home):
    _stamp(home, 48)
    repo = _repo(tmp_path / "repo", "# Learnings\n" + _learning(_days_ago(1), "First lesson"))
    line = _audited(repo, home)
    assert "1 learning from the last 14 days is not in the global knowledge store, and promoting it " in line


def _strict(context: str) -> str:
    context.encode("utf-8")  # a lone surrogate (a split character) raises here
    return context


def test_long_non_ascii_candidates_keep_the_hook_output_strict_utf8(tmp_path, home):
    # Ten long Japanese titles make a promotion notice past the hook's
    # 4,000-byte read: the worker keeps the notice under it, whole candidates
    # only, and the rest come back with the next audit.
    _stamp(home, 48)
    titles = [f"{i:02d} " + "日本語のタイトルはとても長いです" * 6 for i in range(10)]
    repo = _repo(tmp_path / "repo", "# Learnings\n" + "".join(
        _learning(_days_ago(1), t) for t in titles))
    context = _strict(_audited(repo, home))
    line = context[context.index("KNOWLEDGE PROMOTION:"):].split("\n\n")[0]
    listed = _listed(line)
    assert listed and all(title in titles for _id, title in listed[:-1])


def test_a_notice_cut_at_the_read_limit_never_splits_a_character(tmp_path, home):
    # The hook reads at most 4,000 bytes of a notice; a cut inside a UTF-8
    # character used to reach the JSON encoder as a lone surrogate.
    _stamp(home, 1)
    repo = _repo(tmp_path / "repo")
    _health(repo, home)
    for pad in range(3):
        notice = repo / ".mycelium" / "knowledge-audit-notice.txt"
        notice.parent.mkdir(exist_ok=True)
        notice.write_text("KNOWLEDGE AUDIT: " + "x" * pad + "日本" * 1400 + ".\n")
        _, emitted = _health(repo, home)
        context = _strict(emitted["hookSpecificOutput"]["additionalContext"])
        assert "KNOWLEDGE AUDIT: " + "x" * pad + "日本" in context
        assert not notice.exists()


def test_promotion_lists_ten_candidates_and_leaves_the_rest_for_the_next_audit(tmp_path, home):
    _stamp(home, 48)
    titles = [f"Lesson number {i:02d}" for i in range(12)]
    repo = _repo(tmp_path / "repo", "# Learnings\n" + "".join(
        _learning(_days_ago(1), t) for t in titles))
    context = _audited(repo, home)
    line = context[context.index("KNOWLEDGE PROMOTION:"):].split("\n\n")[0]
    assert "12 learnings" in line
    assert [title for _id, title in _listed(line)] == titles[:10]
    assert "the other 2 come back with the next daily audit" in line
    assert "and 2 more" not in line
    _promotion(line, repo)


def _audit_log(home: Path) -> str:
    return (_store(home) / ".audit-log.md").read_text()


def test_each_completed_audit_appends_an_entry_to_the_audit_log(tmp_path, home):
    _stamp(home, 48)
    old = "# Knowledge Audit Log\n\n---\n\n### [2026-12-01] Daily audit\n**Action:** a\n**Result:** 3 promotions; 7 stale entries flagged\n"
    (_store(home) / ".audit-log.md").write_text(old)
    (_store(home) / "INDEX.md").write_text("# Index\n")
    (_store(home) / "debugging-patterns.md").write_text(
        f"# D\n\n### [2025-01-01] Old check\n\n**What:** x\n**Last validated:** {_days_ago(200)}\n")
    repo = _repo(tmp_path / "repo", "# Learnings\n" + _learning(_days_ago(1), "First lesson"))
    _health(repo, home)
    log = _audit_log(home)
    assert log.startswith(old)
    entry = log[len(old):].strip().splitlines()
    assert re.fullmatch(r"### \[\d{4}-\d{2}-\d{2}\] Daily audit", entry[0]), entry
    assert entry[1].startswith("**Action:** ")
    result = entry[2]
    assert result.startswith("**Result:** ")
    assert "1 promotion candidate" in result and "1 stale entry" in result
    assert "INDEX.md counts rewritten" in result
    # Not due again: nothing more is recorded.
    _health(repo, home)
    assert _audit_log(home) == log


def test_audit_log_is_appended_never_rewritten(tmp_path, home, monkeypatch):
    # The log is appended to: a hand edit saved while the audit runs is
    # kept, and bytes that are not UTF-8 are left as they were.
    ka = _ka()
    store = _store(home)
    _stamp(home, 48)
    old = b"# Knowledge Audit Log\n\n### [2026-01-01] Daily audit\n**Result:** caf\xe9 7 stale entries\n"
    (store / ".audit-log.md").write_bytes(old)
    original = ka.emit

    def emit_then_edit(text, notice_file):
        with (store / ".audit-log.md").open("ab") as log:
            log.write(b"hand edit\n")
        original(text, notice_file)

    monkeypatch.setattr(ka, "emit", emit_then_edit)
    deadline = time.monotonic() + 30
    assert ka.audit(store, _repo(tmp_path / "repo"), 14, 90, deadline) == 0
    log = (store / ".audit-log.md").read_bytes()
    assert log.startswith(old + b"hand edit\n")
    assert log.count(b"] Daily audit") == 2


def test_audit_log_is_created_and_names_a_missing_index(tmp_path, home):
    _stamp(home, 48)
    _health(_repo(tmp_path / "repo"), home)
    log = _audit_log(home)
    assert log.startswith("# Knowledge Audit Log")
    assert log.count("] Daily audit") == 1
    assert "0 promotion candidates" in log and "0 stale entries" in log
    assert "no INDEX.md present" in log


@pytest.mark.parametrize("previous, shown", [
    (None, True), ("0 stale entries", True), ("1 stale entry", False),
    ("105 stale entries flagged across 15 domain files", False)])
def test_stale_count_is_mentioned_only_when_it_rose(tmp_path, home, previous, shown):
    _stamp(home, 48)
    if previous is not None:
        (_store(home) / ".audit-log.md").write_text(
            "# Knowledge Audit Log\n\n### [2026-12-01] Daily audit\n**Action:** a\n"
            f"**Result:** 2 promotions; {previous}; no INDEX.md present\n")
    (_store(home) / "debugging-patterns.md").write_text(
        f"# D\n\n### [2025-01-01] Old check\n\n**What:** x\n**Last validated:** {_days_ago(200)}\n")
    context = _audited(_repo(tmp_path / "repo"), home)
    assert ("last validated over 90 days ago" in context) == shown
    assert "1 stale entry" in _audit_log(home).split("] Daily audit")[-1]


def test_due_audit_with_nothing_to_review_says_nothing_but_stamps(tmp_path, home):
    stamp = _stamp(home, 30)
    repo = _repo(tmp_path / "repo")
    context = _audited(repo, home)
    assert "KNOWLEDGE AUDIT" not in context
    assert _stamp_is_fresh(stamp)
    assert _notice_files(repo) == []


@pytest.mark.parametrize("content", ["garbage\n", "", None])
def test_unreadable_or_future_stamp_is_repaired_by_the_audit(tmp_path, home, content):
    stamp = _store(home) / ".last-audit"
    if content is None:
        stamp.write_text(f"{int(time.time()) + 30 * 86400} daily-audit\n")
    else:
        stamp.write_text(content)
    _health(_repo(tmp_path / "repo"), home)
    assert _stamp_is_fresh(stamp)


def test_recent_stamp_leaves_the_store_alone(tmp_path, home):
    stamp = _stamp(home, 1)
    before = stamp.read_text()
    repo = _repo(tmp_path / "repo", "# Learnings\n" + _learning(_days_ago(0), "Fresh lesson"))
    context, _ = _health(repo, home)
    assert "KNOWLEDGE AUDIT" not in context
    assert stamp.read_text() == before


def test_stale_global_entries_are_counted(tmp_path, home):
    _stamp(home, 48)
    (_store(home) / "debugging-patterns.md").write_text(
        "# Debugging\n\n"
        f"### [2025-01-01] Old check\n\n**What:** x\n**Status:** active\n**Last validated:** {_days_ago(200)}\n\n"
        f"### [2025-01-02] Closed check\n\n**What:** y\n**Status:** rejected\n**Last validated:** {_days_ago(200)}\n\n"
        f"### [2025-01-03] Fresh check\n\n**What:** z\n**Last validated:** {_days_ago(5)}\n"
    )
    context = _audited(_repo(tmp_path / "repo"), home)
    assert "KNOWLEDGE AUDIT: 1 global knowledge entry was last validated over 90 days ago" in context


def test_store_index_counts_are_rewritten_in_place(tmp_path, home):
    _stamp(home, 48)
    (_store(home) / "python-patterns.md").write_text(
        "# P\n\n### [2026-01-01] One\n\n**What:** a\n\n### [2026-01-02] Two\n\n**What:** b\n")
    index = _store(home) / "INDEX.md"
    index.write_text("# My knowledge index\n\nkeep this note\n")
    _health(_repo(tmp_path / "repo"), home)
    text = index.read_text()
    assert "keep this note" in text
    assert "| python-patterns | 2 |" in text
    # Rerun rewrites the block, not a second copy.
    _stamp(home, 48)
    _health(_repo(tmp_path / "repo"), home)
    assert index.read_text().count("BEGIN DOMAIN COUNTS") == 1


def test_store_without_index_gets_none(tmp_path, home):
    _stamp(home, 48)
    _health(_repo(tmp_path / "repo"), home)
    assert not (_store(home) / "INDEX.md").exists()


def test_missing_store_gets_a_notice_and_nothing_is_created(tmp_path):
    # SessionStart no longer bootstraps the store: creating it raced other
    # starts, migrated a legacy store into an override, and failed on
    # symlinked homes. The knowledge-init mode creates it when asked.
    home = tmp_path / "home"
    memory = home / ".claude" / "projects" / "p" / "memory" / "MEMORY.md"
    memory.parent.mkdir(parents=True)
    memory.write_text("# Memory\n")
    legacy = home / ".claude" / "knowledge" / "python-patterns.md"
    legacy.parent.mkdir(parents=True)
    legacy.write_text("# legacy\n")
    repo = _repo(tmp_path / "repo")
    # SessionStart reads nothing from the global store: the detached worker
    # finds it missing and the next start shows its notice.
    first, _ = _health(repo, home)
    assert "KNOWLEDGE STORE" not in first
    context, _ = _health(repo, home)
    store = home / ".mycelium" / "knowledge"
    assert not store.exists() and not store.parent.exists()
    assert memory.read_text() == "# Memory\n"
    line = context[context.index("KNOWLEDGE STORE MISSING"):].split("\n\n")[0]
    assert "init_knowledge.py" in line and f"--knowledge-dir {store}" in line
    for word in DELEGATION:
        assert word not in line, word


def test_store_override_is_named_in_the_missing_store_notice(tmp_path, home):
    custom = tmp_path / "custom-store"
    repo = _repo(tmp_path / "repo")
    _health(repo, home, MYCELIUM_KNOWLEDGE_DIR=str(custom))
    context, _ = _health(repo, home, MYCELIUM_KNOWLEDGE_DIR=str(custom))
    assert not custom.exists()
    assert f"--knowledge-dir {custom}" in context


@pytest.mark.parametrize(("host", "command"), [("claude", "/mycelium:transfer"),
                                                ("codex", "$mycelium:transfer")])
def test_due_transfer_is_a_notice_with_its_command(tmp_path, home, host, command):
    _stamp(home, 1)
    meta = _repo(tmp_path / "meta")
    _repo(meta / "a")
    _repo(meta / "b")
    context, _ = _health(meta, home, host)
    line = context[context.index("KNOWLEDGE TRANSFER DUE (never run)"):].split("\n\n")[0]
    assert command in line
    assert "optional" in line
    for word in DELEGATION:
        assert word not in line, word


def test_audit_script_failure_keeps_the_audit_due(tmp_path, home):
    stamp = _stamp(home, 48)
    before = stamp.read_text()
    # A domain file the parser cannot open as a directory listing entry is
    # skipped, but an unreadable store directory fails the audit.
    store = _store(home)
    store.chmod(0o300)
    try:
        if os.access(store, os.R_OK):
            pytest.skip("running as a user that can read a mode-300 directory")
        repo = _repo(tmp_path / "repo")
        _health(repo, home)
    finally:
        store.chmod(0o755)
    assert stamp.read_text() == before
    context, _ = _health(repo, home, MYCELIUM_KNOWLEDGE_AUDIT_WAIT="0")
    assert "KNOWLEDGE AUDIT FAILED:" in context and "stays due" in context


def _ka():
    sys.path.insert(0, str(HERE))
    import knowledge_audit
    return knowledge_audit


def test_audit_scan_stops_the_whole_walk_at_its_bounds(tmp_path, monkeypatch):
    # Clearing os.walk's dirs pruned only the current directory's children;
    # siblings already queued were still visited, so a wide tree had no bound.
    ka = _ka()
    monkeypatch.setattr(ka, "MAX_DIRS", 40)
    root = _repo(tmp_path / "wide")
    for i in range(120):
        _repo(root / f"p{i:03d}")
    found = ka.find_learnings_files(root, deadline=time.monotonic() + 30)
    assert 0 < len(found) <= 40
    deep = root / "a" / "b" / "c" / "d" / "e"
    _repo(deep)
    monkeypatch.setattr(ka, "MAX_DIRS", 10_000)
    found = ka.find_learnings_files(root, deadline=time.monotonic() + 30)
    assert deep / ".living" / "learnings.md" not in found
    assert root / ".living" / "learnings.md" in found


def test_audit_scan_stops_at_its_deadline(tmp_path):
    ka = _ka()
    root = _repo(tmp_path / "repo")
    with pytest.raises(ka.DeadlineExceeded):
        ka.find_learnings_files(root, deadline=time.monotonic() - 1)


def _cli(store: Path, repo: Path, *extra: str, **env: str) -> subprocess.CompletedProcess:
    full = {k: v for k, v in os.environ.items() if not k.startswith("MYCELIUM_")}
    full.update(env)
    return subprocess.run([sys.executable, str(AUDIT), "--knowledge-dir", str(store),
                           "--scan-root", str(repo), *extra],
                          capture_output=True, text=True, env=full)


def test_audit_past_its_deadline_stays_due_and_says_nothing(tmp_path):
    store = tmp_path / "store"
    store.mkdir()
    repo = _repo(tmp_path / "repo", "# Learnings\n" + _learning(_days_ago(0), "A lesson"))
    res = _cli(store, repo, "--deadline-seconds", "0")
    assert res.returncode == 3, res.stdout + res.stderr
    assert res.stdout == ""
    assert not (store / ".last-audit").exists()


def test_audit_rechecks_the_stamp_itself(tmp_path):
    # Two starts can both see the audit due; the one that runs second finds
    # the fresh stamp under the store lock and does nothing.
    store = tmp_path / "store"
    store.mkdir()
    stamp = store / ".last-audit"
    stamp.write_text(f"{int(time.time()) - 60} daily-audit\n")
    before = stamp.read_text()
    repo = _repo(tmp_path / "repo", "# Learnings\n" + _learning(_days_ago(0), "A lesson"))
    res = _cli(store, repo)
    assert res.returncode == 0 and res.stdout == ""
    assert stamp.read_text() == before


def test_audit_skips_while_another_writer_holds_the_store_lock(tmp_path):
    # Skipped under a held lock: no stamp, and no audit-log entry either.
    sys.path.insert(0, str(HERE))
    import federated_recall as fr
    from mycelium_locks import durable_path_lock

    store = tmp_path / "store"
    store.mkdir()
    repo = _repo(tmp_path / "repo", "# Learnings\n" + _learning(_days_ago(0), "A lesson"))
    with durable_path_lock(fr.global_write_lock_path(store), root=store.resolve().parent):
        res = _cli(store, repo)
    assert res.returncode == 3 and res.stdout == "", res.stdout + res.stderr
    assert not (store / ".last-audit").exists()
    assert not (store / ".audit-log.md").exists()
    res = _cli(store, repo)
    assert res.returncode == 0 and ") A lesson." in res.stdout
    assert _stamp_is_fresh(store / ".last-audit")
    assert (store / ".audit-log.md").read_text().count("] Daily audit") == 1


def test_audit_notice_survives_an_ascii_stdout(tmp_path):
    store = tmp_path / "store"
    store.mkdir()
    repo = _repo(tmp_path / "repo", "# Learnings\n" + _learning(_days_ago(0), "Caf\u00e9 encoding lesson"))
    res = subprocess.run([sys.executable, str(AUDIT), "--knowledge-dir", str(store),
                          "--scan-root", str(repo)], capture_output=True,
                         env={**os.environ, "PYTHONIOENCODING": "ascii", "LC_ALL": "C"})
    assert res.returncode == 0, res.stdout + res.stderr
    assert "Caf\u00e9 encoding lesson".encode() in res.stdout
    assert _stamp_is_fresh(store / ".last-audit")


def test_unreadable_domain_file_fails_the_audit_instead_of_counting_it_empty(tmp_path, home):
    stamp = _stamp(home, 48)
    before = stamp.read_text()
    domain = _store(home) / "python-patterns.md"
    domain.write_text("# P\n\n### [2026-01-01] One\n\n**What:** a\n")
    domain.chmod(0o000)
    try:
        if os.access(domain, os.R_OK):
            pytest.skip("running as a user that can read a mode-000 file")
        repo = _repo(tmp_path / "repo")
        _health(repo, home)
        assert stamp.read_text() == before
        context, _ = _health(repo, home, MYCELIUM_KNOWLEDGE_AUDIT_WAIT="0")
    finally:
        domain.chmod(0o644)
    assert "KNOWLEDGE AUDIT FAILED" in context


@pytest.mark.parametrize("link", ["store", "parent", "home"])
def test_symlinked_store_is_left_alone_without_a_nag(tmp_path, link):
    # The global writer and recall refuse a store under a symlink (a dotfile
    # manager's ~/.mycelium, a cloud-synced home), so the audit has nothing
    # to maintain: no failure notice at every start, no stamp, no INDEX.
    real_home = tmp_path / "real-home"
    real_store = real_home / ".mycelium" / "knowledge"
    real_store.mkdir(parents=True)
    home = real_home
    if link == "store":
        target = tmp_path / "dotfiles-store"
        target.mkdir()
        real_store.rmdir()
        real_store.symlink_to(target)
    elif link == "parent":
        target = tmp_path / "dotfiles" / "mycelium"
        (target / "knowledge").mkdir(parents=True)
        (real_home / ".mycelium" / "knowledge").rmdir()
        (real_home / ".mycelium").rmdir()
        (real_home / ".mycelium").symlink_to(target)
    else:
        home = tmp_path / "linked-home"
        home.symlink_to(real_home)
    store = home / ".mycelium" / "knowledge"
    (store / "INDEX.md").write_text("# Index\n")
    stamp = store / ".last-audit"
    stamp.write_text(f"{int(time.time()) - 48 * 3600} daily-audit\n")
    before = stamp.read_text()
    repo = _repo(tmp_path / "repo", "# Learnings\n" + _learning(_days_ago(0), "A lesson"))
    context = _audited(repo, home)
    assert "KNOWLEDGE AUDIT" not in context
    assert "KNOWLEDGE STORE" not in context
    assert stamp.read_text() == before
    assert (store / "INDEX.md").read_text() == "# Index\n"


def test_store_path_through_a_symlink_and_dotdot_is_left_alone(tmp_path, home):
    # MYCELIUM_KNOWLEDGE_DIR=<work>/current/../knowledge with <work>/current a
    # symlink to <vol>/project: the OS reaches <vol>/knowledge. Collapsing
    # `current/..` by text would audit <work>/knowledge instead, an unrelated
    # directory, and rewrite its hand-made counts table. The worker applies
    # the shared rule to the path as configured, so it refuses, like the
    # writer and recall: nothing is written in either directory.
    work, vol = tmp_path / "work", tmp_path / "vol"
    (vol / "project").mkdir(parents=True)
    (work).mkdir()
    (work / "current").symlink_to(vol / "project")
    stamp = f"{int(time.time()) - 48 * 3600} daily-audit\n"
    index_text = ("# Unrelated\n\n| Domain | Entries | Maintainer |\n|---|---|---|\n"
                  "| python-patterns | 7 | someone |\n")
    for store in (work / "knowledge", vol / "knowledge"):
        store.mkdir()
        (store / ".last-audit").write_text(stamp)
        (store / "INDEX.md").write_text(index_text)
        (store / "python-patterns.md").write_text("# P\n\n### [2026-01-01] One\n\n**What:** a\n")
    repo = _repo(tmp_path / "repo", "# Learnings\n" + _learning(_days_ago(0), "A lesson"))
    configured = f"{work}/current/../knowledge"
    context = _audited(repo, home, MYCELIUM_KNOWLEDGE_DIR=configured)
    assert "KNOWLEDGE AUDIT" not in context and "KNOWLEDGE STORE" not in context
    for store in (work / "knowledge", vol / "knowledge"):
        assert (store / "INDEX.md").read_text() == index_text, store
        assert (store / ".last-audit").read_text() == stamp, store


def test_audit_runs_after_the_locks_are_released_and_the_marker_published(tmp_path, home):
    _stamp(home, 48)
    evidence = tmp_path / "evidence.json"
    fake = tmp_path / "fake_audit.py"
    fake.write_text(
        "import glob, json, sys\n"
        "args = sys.argv[1:]\n"
        "root = args[args.index('--scan-root') + 1]\n"
        "state = root + '/.mycelium'\n"
        "json.dump({'markers': glob.glob(state + '/**/active-session-log.tmp', recursive=True),\n"
        "           'locks': glob.glob(state + '/**/mycelium-*.lock', recursive=True)},\n"
        f"          open({str(evidence)!r}, 'w'))\n"
    )
    _health(_repo(tmp_path / "repo"), home, MYCELIUM_KNOWLEDGE_AUDIT_HELPER=str(fake))
    seen = json.loads(evidence.read_text())
    assert seen["markers"], seen
    assert seen["locks"] == [], seen


def test_sessionstart_never_waits_on_the_audit(tmp_path, home):
    # A stalled read or fsync on a network home must not hold up the start
    # (Antigravity kills a slow startup hook and does not retry it): the
    # audit runs in its own session after the context is out.
    _stamp(home, 48)
    release = tmp_path / "release"
    done = tmp_path / "audit-finished"
    fake = tmp_path / "blocked_audit.py"
    # The fake audit blocks until the test releases it, so the hook can only
    # return if it did not wait (however loaded the machine is).
    fake.write_text(
        "import os, time\n"
        f"while not os.path.exists({str(release)!r}):\n"
        "    time.sleep(0.05)\n"
        f"open({str(done)!r}, 'w').write('ok')\n"
    )
    try:
        context, emitted = _health(_repo(tmp_path / "repo"), home, wait=False,
                                   MYCELIUM_KNOWLEDGE_AUDIT_HELPER=str(fake))
        assert emitted and not done.exists()
    finally:
        release.write_text("go")
    for _ in range(400):
        if done.exists():
            break
        time.sleep(0.05)
    assert done.exists()


def test_audit_is_bounded_by_a_hard_deadline(tmp_path):
    # The deadline used to be checked only between operations; a call that
    # never returns is now cut off, and the audit stays due.
    store = tmp_path / "store"
    store.mkdir()
    repo = _repo(tmp_path / "repo", "# Learnings\n" + _learning(_days_ago(0), "A lesson"))
    code = (
        "import sys, time\n"
        f"sys.path.insert(0, {str(HERE)!r})\n"
        "import knowledge_audit as ka\n"
        "ka.promotion_candidates = lambda *a, **k: time.sleep(120)\n"
        f"sys.exit(ka.main(['--knowledge-dir', {str(store)!r}, '--scan-root', {str(repo)!r},"
        " '--deadline-seconds', '1']))\n"
    )
    began = time.monotonic()
    res = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert time.monotonic() - began < 20
    assert res.returncode != 0
    assert not (store / ".last-audit").exists()


def _hook_budget():
    sys.path.insert(0, str(HERE))
    import hook_budget
    return hook_budget


def _offer(line: str) -> None:
    for part in ("optional", "not part of the current task"):
        assert part in line, (part, line)


def test_the_first_sentence_of_each_offer_is_the_whole_offer(tmp_path, home):
    # The budgeter cuts the longest advisories to their first sentence, so
    # that sentence must still say what is offered, that it is optional and
    # not part of the current task, and where to do it.
    shorten = _hook_budget().shorten_advisory
    _stamp(home, 48)
    repo = _repo(tmp_path / "repo", "# Learnings\n" + _learning(_days_ago(1), "First lesson"))
    context = _audited(repo, home)
    cut = shorten(context[context.index("KNOWLEDGE PROMOTION: "):].split("\n\n")[0])
    _promotion(cut, repo)
    assert "1 learning" in cut and _listed(cut)[0][1] == "First lesson"
    _stamp(home, 1)
    meta = _repo(tmp_path / "meta")
    _repo(meta / "a")
    _repo(meta / "b")
    context, _ = _health(meta, home, MYCELIUM_SESSION_START_MAX_CHARS="0")
    cut = shorten(context[context.index("KNOWLEDGE TRANSFER DUE"):].split("\n\n")[0])
    _offer(cut)
    assert "/mycelium:transfer" in cut
    store = tmp_path / "no-store"
    ka = _ka()
    ka.emit(ka.store_notice(store), notice := tmp_path / "notice.txt")
    cut = shorten(notice.read_text().strip())
    assert "init_knowledge.py" in cut and f"--knowledge-dir {store}" in cut


def test_a_notice_shown_cut_is_acknowledged(tmp_path, home):
    # Long candidate titles make the audit notice the longest advisory, so a
    # cap just under the full context cuts it first, to its first sentence:
    # the whole promotion instruction with the first candidate. Shown
    # cut, it counts as shown: the candidates not promoted come back with the
    # next daily audit.
    _stamp(home, 48)
    titles = [f"Lesson {i} " + "about a long pipeline gotcha " * 4 for i in range(5)]
    (_store(home) / "debugging-patterns.md").write_text(
        f"# D\n\n### [2025-01-01] Old check\n\n**What:** x\n**Last validated:** {_days_ago(200)}\n")
    repo = _repo(tmp_path / "repo", "# Learnings\n" + "".join(
        _learning(_days_ago(1), t.strip()) for t in titles))
    _health(repo, home)
    [notice] = _notice_files(repo)
    saved = notice.read_text()
    full, _ = _health(repo, home, MYCELIUM_SESSION_START_MAX_CHARS="0")
    notice.write_text(saved)
    cap = str(len(full) - 30)
    context, _ = _health(repo, home, MYCELIUM_SESSION_START_MAX_CHARS=cap)
    line = context[context.index("KNOWLEDGE PROMOTION: "):].split("\n\n")[0]
    assert "details omitted" in line and "More candidates" not in line
    _promotion(line, repo)
    shown = [f") {t.strip()}" in line for t in titles]
    assert shown[0] and not shown[-1] and shown == sorted(shown, reverse=True)
    assert "a candidate not promoted today comes back with the next daily audit" in line
    assert _notice_files(repo) == []
    context, _ = _health(repo, home, MYCELIUM_SESSION_START_MAX_CHARS=cap)
    assert "KNOWLEDGE PROMOTION" not in context


@pytest.mark.parametrize("cap", ["500", "700", "900", "1300"])
def test_a_notice_is_acknowledged_whenever_its_opening_was_shown(tmp_path, home, cap):
    # The budgeter's last resort keeps the head of the context and can cut a
    # notice mid-sentence. Shown at all, it is acknowledged, so a tight cap
    # never repeats the same clipped line at every start; never shown, it
    # stays for a start that shows it.
    _stamp(home, 48)
    repo = _repo(tmp_path / "repo", "# Learnings\n" + _learning(_days_ago(1), "First lesson"))
    _health(repo, home)
    assert len(_notice_files(repo)) == 1
    context, _ = _health(repo, home, MYCELIUM_SESSION_START_MAX_CHARS=cap)
    assert (_notice_files(repo) == []) == ("KNOWLEDGE PROMOTION: " in context)


def test_sessionstart_reads_nothing_from_the_global_store(tmp_path, home):
    # A stalled read of a network home must not hold up the start: the
    # store probes and the due check belong to the detached worker, which
    # the start launches every time without looking at the store.
    _stamp(home, 1)
    launched = tmp_path / "launched"
    fake = tmp_path / "fake_audit.py"
    fake.write_text(f"open({str(launched)!r}, 'a').write('run\\n')\n")
    repo = _repo(tmp_path / "repo")
    _health(repo, home, MYCELIUM_KNOWLEDGE_AUDIT_HELPER=str(fake))
    assert launched.read_text() == "run\n"
    _health(repo, home, MYCELIUM_KNOWLEDGE_DIR=str(tmp_path / "nowhere"),
            MYCELIUM_KNOWLEDGE_AUDIT_HELPER=str(fake))
    assert launched.read_text() == "run\nrun\n"


def test_unpromoted_candidates_come_back_with_the_next_audit(tmp_path, home):
    _stamp(home, 48)
    repo = _repo(tmp_path / "repo", "# Learnings\n" + _learning(_days_ago(1), "First lesson"))
    assert ") First lesson." in _audited(repo, home)
    assert not (_store(home) / ".audit-offered.json").exists()
    _stamp(home, 48)
    assert ") First lesson." in _audited(repo, home)


def test_transfer_notice_is_offered_once_a_week(tmp_path, home):
    _stamp(home, 1)
    meta = _repo(tmp_path / "meta")
    _repo(meta / "a")
    _repo(meta / "b")
    context, _ = _health(meta, home, MYCELIUM_SESSION_START_MAX_CHARS="200")
    assert "KNOWLEDGE TRANSFER DUE" not in context  # cut: not recorded as offered
    context, _ = _health(meta, home)
    assert "KNOWLEDGE TRANSFER DUE" in context
    context, _ = _health(meta, home)
    assert "KNOWLEDGE TRANSFER DUE" not in context


def test_legacy_index_counts_table_is_replaced_not_duplicated(tmp_path, home):
    _stamp(home, 48)
    (_store(home) / "python-patterns.md").write_text(
        "# P\n\n### [2026-01-01] One\n\n**What:** a\n")
    index = _store(home) / "INDEX.md"
    index.write_text(
        "# Knowledge index\n\n| Domain | Summary | File |\n|---|---|---|\n| python-patterns | Py | python-patterns.md |\n\n"
        "## Counts\n\n| Domain | Entries |\n|--------|---------|\n| python-patterns | 7 |\n| testing-patterns | 3 |\n\nnote\n")
    _health(_repo(tmp_path / "repo"), home)
    text = index.read_text()
    assert "| python-patterns | 7 |" not in text and "| testing-patterns | 3 |" not in text
    assert "| python-patterns | 1 |" in text
    assert text.count("BEGIN DOMAIN COUNTS") == 1
    assert "| python-patterns | Py | python-patterns.md |" in text and "note" in text


def test_audit_script_cli_prints_nothing_when_store_has_every_title(tmp_path):
    store = tmp_path / "store"
    store.mkdir()
    (store / "data-formats.md").write_text(
        f"# D\n\n### [2026-01-01] Same title\n\n**What:** a\n**Last validated:** {_days_ago(1)}\n")
    repo = _repo(tmp_path / "repo", "# Learnings\n" + _learning(_days_ago(0), "Same title"))
    res = subprocess.run([sys.executable, str(AUDIT), "--knowledge-dir", str(store),
                          "--scan-root", str(repo)], capture_output=True, text=True)
    assert res.returncode == 0, res.stdout + res.stderr
    assert res.stdout == ""
    assert _stamp_is_fresh(store / ".last-audit")
