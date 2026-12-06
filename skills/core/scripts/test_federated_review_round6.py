"""Round-6 review regressions for the global store and federated recall.

Covers: domain files whose names reduce to the same slug, a leading UTF-8 BOM, an
index build racing an edit, a busy index lock on the hook path, parent-tier
exclusions, and a triage rewrite that has to find its entry again after a
concurrent insert. Each negative case has a positive control beside it.
"""

from __future__ import annotations

import json
import sqlite3
import sys
import time
from pathlib import Path

import pytest

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import federated_recall as fr  # noqa: E402
import memory_index as mi  # noqa: E402
import record_living_entry as rle  # noqa: E402
from mycelium_locks import durable_path_lock  # noqa: E402

# Holds real fcntl locks and runs the federated query over nested repositories,
# so it runs in the macOS CI job too.
pytestmark = pytest.mark.platform

READ_CSV_PROMPT = "pandas read_csv leading zeros ID columns dtype"


def _entry(title: str, status: str = "active", what: str = "Use `pd.read_csv(dtype=str)` to keep leading zeros in IDs.") -> str:
    return (
        f"### [2024-01-01] {title}\n"
        f"**What:** {what}\n"
        "**When useful:** reading ID columns with pandas\n"
        "**Scope:** transferable\n"
        f"**Status:** {status}\n"
        "**Last validated:** 2026-11-01\n"
    )


@pytest.fixture()
def gdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    g = home / "knowledge"
    g.mkdir()
    monkeypatch.setenv("MYCELIUM_KNOWLEDGE_DIR", str(g))
    monkeypatch.delenv("MYCELIUM_GLOBAL_KNOWLEDGE_DIR", raising=False)
    monkeypatch.setenv("MYCELIUM_GLOBAL_RECALL", "1")
    return g


def _repo(tmp_path: Path, name: str = "proj", learnings: str = "# Learnings\n") -> Path:
    repo = tmp_path / name
    (repo / ".living").mkdir(parents=True)
    (repo / ".living" / "learnings.md").write_text(learnings, encoding="utf-8")
    return repo


# --- 1. Two domain files with the same slug --------------------------------------------


def _colliding_store(gdir: Path) -> None:
    (gdir / "data-formats.md").write_text("# Data formats\n\n" + _entry("Leading zeros lost in pandas read_csv"), encoding="utf-8")
    (gdir / "data_formats.md").write_text(
        "# Data formats\n\n" + _entry("Excel mangles gene names like SEPT1", what="Read gene lists with `pd.read_csv(dtype=str)` so SEPT1 survives."),
        encoding="utf-8",
    )


def test_domain_files_with_the_same_slug_get_distinct_entry_ids(gdir: Path) -> None:
    _colliding_store(gdir)
    ids = [e["entry_id"] for e in fr.parse_global_knowledge(gdir)]
    assert len(ids) == len(set(ids)) == 2
    # The hyphenated file the writer creates keeps its ordinary ID.
    assert "G-data-formats-1" in ids
    # Positive control: a store with one file per slug keeps the plain scheme.
    (gdir / "data_formats.md").unlink()
    assert [e["entry_id"] for e in fr.parse_global_knowledge(gdir)] == ["G-data-formats-1"]


def test_colliding_slugs_do_not_break_the_global_index_or_federated_tier(gdir: Path, tmp_path: Path) -> None:
    _colliding_store(gdir)
    res = fr.query_global_index(gdir, prompt=READ_CSV_PROMPT)
    assert res["matches"], "the global index must still answer"
    repo = _repo(tmp_path)
    fed = fr.query_federated(repo / ".living", prompt=READ_CSV_PROMPT, include_global=True, global_dir=gdir)
    assert fed["tier_counts"]["global"] >= 1
    assert not fed.get("tier_errors")


def test_global_tier_failure_leaves_a_breadcrumb_and_prints_nothing(
    gdir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (gdir / "data-formats.md").write_text("# Data formats\n\n" + _entry("Leading zeros lost in pandas read_csv"), encoding="utf-8")
    repo = _repo(tmp_path)
    ok = fr.query_federated(repo / ".living", prompt=READ_CSV_PROMPT, include_global=True, global_dir=gdir)
    assert ok["tier_counts"]["global"] >= 1 and not ok.get("tier_errors")

    def boom(*_a: object, **_k: object) -> dict:
        raise sqlite3.IntegrityError("UNIQUE constraint failed: entries.entry_id")

    monkeypatch.setattr(fr, "query_global_index", boom)
    res = fr.query_federated(repo / ".living", prompt=READ_CSV_PROMPT, include_global=True, global_dir=gdir)
    assert res["tier_counts"]["global"] == 0
    assert "IntegrityError" in res["tier_errors"]["global"]
    out = capsys.readouterr()
    assert out.out == "" and out.err == ""


def test_triage_apply_reports_its_writes_when_the_index_rebuild_fails(gdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = gdir / "git-workflows.md"
    path.write_text("# Git\n\n" + _entry("Rebase drops empty commits silently with git-rebase", status="auto-verified"), encoding="utf-8")

    def boom(*_a: object, **_k: object) -> dict:
        raise sqlite3.IntegrityError("UNIQUE constraint failed: entries.entry_id")

    monkeypatch.setattr(fr, "build_global_index", boom)
    res = fr.triage_global_knowledge(gdir, apply=True)
    assert "**Status:** unreviewed" in path.read_text(encoding="utf-8")
    assert res["ok"] is False
    assert res["reason"] == "index_rebuild_failed"
    assert "IntegrityError" in res["error"]
    assert [r["title"] for r in res["relabelled_to_unreviewed"]] == ["Rebase drops empty commits silently with git-rebase"]


def test_triage_apply_with_colliding_slugs_completes(gdir: Path) -> None:
    _colliding_store(gdir)
    (gdir / "git-workflows.md").write_text(
        "# Git\n\n" + _entry("Rebase drops empty commits silently with git-rebase", status="auto-verified"), encoding="utf-8"
    )
    res = fr.triage_global_knowledge(gdir, apply=True)
    assert res["ok"] is True
    assert len(res["relabelled_to_unreviewed"]) == 1


def test_triage_cli_exits_nonzero_and_names_the_index_failure(gdir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    (gdir / "git-workflows.md").write_text(
        "# Git\n\n" + _entry("Rebase drops empty commits silently with git-rebase", status="auto-verified"), encoding="utf-8"
    )

    def boom(*_a: object, **_k: object) -> dict:
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(fr, "build_global_index", boom)
    rc = fr.main(["triage-global", "--global-dir", str(gdir), "--apply"])
    out = capsys.readouterr().out
    assert rc == 1
    assert "Relabelled 1" in out
    assert "index" in out.lower()


# --- 2. Leading UTF-8 BOM ---------------------------------------------------------------


def test_bom_does_not_hide_the_first_global_entry_or_defeat_dedup(gdir: Path) -> None:
    path = gdir / "python-patterns.md"
    path.write_bytes("﻿### [2024-01-01] asyncio.gather swallows exceptions\n**What:** Use return_exceptions=False.\n**Status:** active\n".encode())
    assert [e["title"] for e in fr.parse_global_knowledge(gdir)] == ["asyncio.gather swallows exceptions"]
    res = rle.record_global_learning(
        gdir, domain="python-patterns", title="asyncio.gather swallows exceptions", what="dup", evidence="e", when_useful="u"
    )
    assert res["status"] == "duplicate"
    assert path.read_text(encoding="utf-8").count("asyncio.gather swallows") == 1


def test_triage_rewrite_keeps_the_bom(gdir: Path) -> None:
    path = gdir / "git-workflows.md"
    path.write_bytes(("﻿" + _entry("Rebase drops empty commits silently with git-rebase", status="auto-verified")).encode())
    res = fr.triage_global_knowledge(gdir, apply=True)
    assert len(res["relabelled_to_unreviewed"]) == 1
    data = path.read_bytes()
    assert data.startswith("﻿### ".encode())
    assert b"**Status:** unreviewed" in data


# --- 3. The index never pairs old rules with a new fingerprint ---------------------------


def test_index_build_rechecks_sources_before_publishing(gdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = gdir / "data-formats.md"
    path.write_text("# Data formats\n\n" + _entry("Leading zeros lost in pandas read_csv"), encoding="utf-8")
    real_parse = fr.parse_global_knowledge
    calls = {"n": 0}

    def parse_then_owner_rejects(global_dir: Path) -> list:
        out = real_parse(global_dir)
        calls["n"] += 1
        if calls["n"] == 1:
            # The owner rejects the rule after the parse but before the build publishes.
            path.write_text("# Data formats\n\n" + _entry("Leading zeros lost in pandas read_csv", status="rejected"), encoding="utf-8")
        return out

    monkeypatch.setattr(fr, "parse_global_knowledge", parse_then_owner_rejects)
    fr.build_global_index(gdir, force=True)
    monkeypatch.setattr(fr, "parse_global_knowledge", real_parse)

    db = fr.default_global_db_path(gdir)
    conn = sqlite3.connect(str(db))
    try:
        meta = dict(conn.execute("SELECT key, value FROM meta").fetchall())
        statuses = [r[0] for r in conn.execute("SELECT status FROM entries")]
    finally:
        conn.close()
    if meta.get("sources_fp") == fr._global_fingerprints(gdir):
        assert statuses == ["rejected"], "a fresh-looking index must hold the current rule"
    assert fr.query_global_index(gdir, prompt=READ_CSV_PROMPT)["matches"] == []


def test_index_build_positive_control_publishes_when_sources_are_steady(gdir: Path) -> None:
    (gdir / "data-formats.md").write_text("# Data formats\n\n" + _entry("Leading zeros lost in pandas read_csv"), encoding="utf-8")
    info = fr.build_global_index(gdir, force=True)
    assert info["ok"] and info["rebuilt"] and info["total_entries"] == 1
    assert fr._is_global_index_fresh(gdir, fr.default_global_db_path(gdir))


def test_hook_query_waits_only_briefly_for_a_busy_index_lock(gdir: Path) -> None:
    (gdir / "data-formats.md").write_text("# Data formats\n\n" + _entry("Leading zeros lost in pandas read_csv"), encoding="utf-8")
    db = fr.default_global_db_path(gdir)
    with durable_path_lock(db, root=db.parent, timeout=1.0):
        t0 = time.monotonic()
        res = fr.query_global_index(gdir, prompt=READ_CSV_PROMPT)
        waited = time.monotonic() - t0
        # No builder published while another one held the lock.
        assert not db.exists()
    assert waited < 4.0
    assert res["db_mode"] == "memory_fallback"
    # Positive control: with the lock free, the query builds and publishes the index.
    res2 = fr.query_global_index(gdir, prompt=READ_CSV_PROMPT)
    assert res2["matches"] and db.is_file()


# --- 4. Parent-tier exclusions apply inside the parent query ----------------------------


def _parent_with_two_lessons(tmp_path: Path) -> tuple[Path, Path]:
    parent = tmp_path / "workspace"
    (parent / ".living").mkdir(parents=True)
    (parent / ".living" / "learnings.md").write_text(
        "# Learnings\n\n"
        "### [2026-11-01] Tarfile AppleDouble members break extraction\n"
        "- **Rule:** Always pass `filter='data'` and skip `._` members in `tarfile` extraction.\n"
        "- **Tags:** tarfile, extraction\n\n"
        "### [2026-11-02] Tarfile extraction needs the data filter on Python 3.12\n"
        "- **Rule:** Pass `filter='data'` to `tarfile.extractall` to avoid the deprecation warning on extraction.\n"
        "- **Tags:** tarfile, extraction\n",
        encoding="utf-8",
    )
    child = parent / "sub_repo"
    (child / ".living").mkdir(parents=True)
    (child / ".living" / "learnings.md").write_text(
        "# Learnings\n\n### [2026-11-03] Local pandas merge rule\n- **Rule:** Cast merge keys to `float64`.\n",
        encoding="utf-8",
    )
    return parent, child


def test_parent_exclusions_free_the_parent_slots_for_new_lessons(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    _, child = _parent_with_two_lessons(tmp_path)
    prompt = "Extract the tarfile bundle with the data filter and skip AppleDouble members"
    first = fr.query_federated(child / ".living", prompt=prompt, include_parent=True, include_global=False, max_results=1)
    shown = [m for m in first["matches"] if m["tier"] == "parent"]
    assert len(shown) == 1, first["matches"]
    shown_key = shown[0]["canonical_key"]
    assert shown_key.startswith("parent:workspace:")

    again = fr.query_federated(
        child / ".living", prompt=prompt, include_parent=True, include_global=False, max_results=1, exclude_ids=[shown_key]
    )
    parent_again = [m for m in again["matches"] if m["tier"] == "parent"]
    assert [m["canonical_key"] for m in parent_again] != [shown_key]
    assert len(parent_again) == 1, "the other relevant parent lesson must surface"
    assert shown_key in again["excluded_matched_keys"]


def test_parent_exclusion_for_another_store_does_not_suppress_this_parent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    _, child = _parent_with_two_lessons(tmp_path)
    prompt = "Extract the tarfile bundle with the data filter and skip AppleDouble members"
    first = fr.query_federated(child / ".living", prompt=prompt, include_parent=True, include_global=False, max_results=1)
    key = [m for m in first["matches"] if m["tier"] == "parent"][0]["canonical_key"]
    other_store = key.replace("parent:workspace:", "parent:elsewhere:", 1)
    res = fr.query_federated(
        child / ".living", prompt=prompt, include_parent=True, include_global=False, max_results=1, exclude_ids=[other_store]
    )
    assert [m["canonical_key"] for m in res["matches"] if m["tier"] == "parent"] == [key]


# --- 6. Triage rewrite finds its entry again on every attempt ---------------------------


def _blk(status: str, what: str) -> str:
    return f"### Rebase drops empty commits\n**What:** {what}\n**Status:** {status}\n\n"


def test_status_rewrite_relocates_by_heading_and_body_not_by_line(gdir: Path) -> None:
    f = gdir / "git-workflows.md"
    f.write_text("# Git\n\n" + _blk("auto-verified", "first") + _blk("owner-confirmed", "second"), encoding="utf-8")
    first = fr.parse_global_knowledge(gdir)[0]
    # A hand edit inserts a same-titled entry above both before the rewrite reads the file.
    f.write_text("# Git\n\n" + _blk("active", "inserted") + _blk("auto-verified", "first") + _blk("owner-confirmed", "second"), encoding="utf-8")
    fr._rewrite_status_lines(f, [(first, "unreviewed")], gdir.parent)
    assert f.read_text(encoding="utf-8") == "# Git\n\n" + _blk("active", "inserted") + _blk("unreviewed", "first") + _blk("owner-confirmed", "second")


def test_status_rewrite_retry_relocates_after_a_concurrent_insert(gdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    f = gdir / "git-workflows.md"
    f.write_text("# Git\n\n" + _blk("auto-verified", "first") + _blk("owner-confirmed", "second"), encoding="utf-8")
    first = fr.parse_global_knowledge(gdir)[0]
    real_write = fr._atomic_write_bytes
    state = {"n": 0}

    def write_racing_an_insert(target: Path, content: bytes, **kw: object) -> None:
        state["n"] += 1
        if state["n"] == 1:
            time.sleep(0.01)
            target.write_text(
                "# Git\n\n" + _blk("active", "inserted") + _blk("auto-verified", "first") + _blk("owner-confirmed", "second"),
                encoding="utf-8",
            )
        real_write(target, content, **kw)

    monkeypatch.setattr(fr, "_atomic_write_bytes", write_racing_an_insert)
    fr._rewrite_status_lines(f, [(first, "unreviewed")], gdir.parent)
    assert state["n"] == 2, "the first attempt must have been refused as a concurrent change"
    assert f.read_text(encoding="utf-8") == "# Git\n\n" + _blk("active", "inserted") + _blk("unreviewed", "first") + _blk("owner-confirmed", "second")


def test_status_rewrite_skips_an_entry_whose_body_changed(gdir: Path) -> None:
    f = gdir / "git-workflows.md"
    f.write_text("# Git\n\n" + _blk("auto-verified", "first"), encoding="utf-8")
    first = fr.parse_global_knowledge(gdir)[0]
    edited = "# Git\n\n" + _blk("auto-verified", "first, reworded by the owner")
    f.write_text(edited, encoding="utf-8")
    fr._rewrite_status_lines(f, [(first, "unreviewed")], gdir.parent)
    assert f.read_text(encoding="utf-8") == edited
