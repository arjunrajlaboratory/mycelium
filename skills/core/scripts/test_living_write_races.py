"""Writes to `.living/` and the global store must not lose a concurrent append.

Agents append to these files with ``printf >>``, outside any Mycelium lock. A
writer that reads the whole file and then replaces it drops an append that lands
between the read and the replace. Each test injects such an append into that
window.
"""

from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path

import pytest

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import federated_recall as fr  # noqa: E402
import record_living_entry as rle  # noqa: E402

pytestmark = pytest.mark.platform

INJECTED = "\n### [2026-12-01] Appended by printf while the helper was writing\n- **Rule:** keep me.\n"


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("MYCELIUM_KNOWLEDGE_DIR", str(tmp_path / "home" / ".mycelium" / "knowledge"))
    monkeypatch.delenv("MYCELIUM_FEDERATED_RECALL", raising=False)


def _inject_after_reading(monkeypatch: pytest.MonkeyPatch, target: Path) -> list[int]:
    """Append to ``target`` right after the writer reads it (once)."""
    real = Path.read_text
    fired: list[int] = []

    def read_then_append(self: Path, *args, **kwargs):
        text = real(self, *args, **kwargs)
        if not fired and os.path.abspath(self) == os.path.abspath(target):
            fired.append(1)
            with open(target, "a", encoding="utf-8") as fh:
                fh.write(INJECTED)
        return text

    monkeypatch.setattr(Path, "read_text", read_then_append)
    return fired


def _living(tmp_path: Path) -> Path:
    living = tmp_path / "repo" / ".living"
    living.mkdir(parents=True)
    (living / "learnings.md").write_text("# Learnings\n\n### [2026-01-01] First\n- **Rule:** one.\n", encoding="utf-8")
    (living / "decisions.md").write_text("# Decisions\n", encoding="utf-8")
    return living


def test_learning_append_keeps_a_concurrent_printf_append(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    living = _living(tmp_path)
    target = living / "learnings.md"
    fired = _inject_after_reading(monkeypatch, target)
    res = rle.record_learning(
        living, title="Recorded by the helper", category="gotcha", rule="r.", what_happened="w.", why_it_matters="y."
    )
    assert fired
    text = target.read_text(encoding="utf-8")
    assert "Appended by printf while the helper was writing" in text
    assert "Recorded by the helper" in text
    assert text.splitlines()[res["line_no"] - 1].endswith("Recorded by the helper")


def test_decision_append_keeps_a_concurrent_printf_append(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    living = _living(tmp_path)
    target = living / "decisions.md"
    fired = _inject_after_reading(monkeypatch, target)
    rle.record_decision(living, title="Use paired design", context="c.", decision="d.")
    assert fired
    text = target.read_text(encoding="utf-8")
    assert "Appended by printf" in text and "Use paired design" in text


def test_finding_append_keeps_a_concurrent_printf_append(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    living = _living(tmp_path)
    rle.record_finding(living, topic="calibration", claim="First claim.", implications="i.")
    target = living / "findings" / "calibration.md"
    fired = _inject_after_reading(monkeypatch, target)
    rle.record_finding(living, topic="calibration", claim="Second claim.", implications="i.")
    assert fired
    text = target.read_text(encoding="utf-8")
    assert "Appended by printf" in text and "Second claim." in text and "First claim." in text


def test_global_learning_append_keeps_a_concurrent_printf_append(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gdir = tmp_path / "home" / ".mycelium" / "knowledge"
    rle.record_global_learning(gdir, domain="python-patterns", title="First global", what="w.", evidence="e.", when_useful="u.")
    target = gdir / "python-patterns.md"
    fired = _inject_after_reading(monkeypatch, target)
    rle.record_global_learning(gdir, domain="python-patterns", title="Second global", what="w.", evidence="e.", when_useful="u.")
    assert fired
    text = target.read_text(encoding="utf-8")
    assert "Appended by printf" in text and "Second global" in text


def test_global_learning_default_dir_honours_knowledge_dir_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    kdir = tmp_path / "custom-knowledge"
    monkeypatch.setenv("MYCELIUM_KNOWLEDGE_DIR", str(kdir))
    res = rle.record_global_learning(None, domain="python-patterns", title="Env dir", what="w.", evidence="e.", when_useful="u.")
    assert Path(res["path"]).parent == kdir.resolve()
    assert not (tmp_path / "home" / ".mycelium").exists()


def test_append_keeps_bom_mode_and_missing_final_newline(tmp_path: Path) -> None:
    living = _living(tmp_path)
    target = living / "learnings.md"
    target.write_bytes(b"\xef\xbb\xbf# Learnings\n\n### [2026-01-01] First\n- **Rule:** one.")
    os.chmod(target, 0o600)
    res = rle.record_learning(
        living, title="After no newline", category="tip", rule="r.", what_happened="w.", why_it_matters="y."
    )
    data = target.read_bytes()
    assert data.startswith(b"\xef\xbb\xbf# Learnings\n")
    assert b"- **Rule:** one.\n\n### [" in data
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert target.read_text(encoding="utf-8").splitlines()[res["line_no"] - 1].endswith("After no newline")


@pytest.mark.parametrize("kind", ["learning", "global"])
def test_hard_linked_target_is_refused_and_both_copies_untouched(tmp_path: Path, kind: str) -> None:
    """Appending in place to a hard-linked file would change the other copy too."""
    if kind == "learning":
        living = _living(tmp_path)
        target = living / "learnings.md"
    else:
        gdir = tmp_path / "home" / ".mycelium" / "knowledge"
        gdir.mkdir(parents=True)
        target = gdir / "python-patterns.md"
        target.write_text("# Python Patterns\n", encoding="utf-8")
    backup = tmp_path / "backup.md"
    os.link(target, backup)
    before = target.read_bytes()
    with pytest.raises(rle.LockError, match="hard-linked"):
        if kind == "learning":
            rle.record_learning(
                living, title="Would leak", category="tip", rule="r.", what_happened="w.", why_it_matters="y."
            )
        else:
            rle.record_global_learning(gdir, domain="python-patterns", title="Would leak", what="w.", evidence="e.", when_useful="u.")
    assert target.read_bytes() == before and backup.read_bytes() == before


def test_new_file_gets_header_and_default_mode(tmp_path: Path) -> None:
    living = tmp_path / "repo" / ".living"
    living.mkdir(parents=True)
    old_umask = os.umask(0o077)
    try:
        res = rle.record_decision(living, title="First decision", context="c.", decision="d.")
    finally:
        os.umask(old_umask)
    target = living / "decisions.md"
    assert target.read_text(encoding="utf-8").startswith("# Decisions\n\n### [")
    assert res["line_no"] == 3
    assert stat.S_IMODE(target.stat().st_mode) == 0o644


# --- triage-global rewrites the Status line: it must notice a concurrent append ---

HEAD = "### [2026-11-06] Reuse the session manager on duplicate mount\n"
ENTRY = (
    "# Python\n\n"
    + HEAD
    + "**What:** Reuse the mounted session manager when `StreamableHTTPSessionError: duplicate mount` occurs.\n"
    "**Scope:** transferable\n"
    "**Status:** unreviewed\n"
    "**Tags:** fastmcp, StreamableHTTPSessionError\n"
)
GLOBAL_INJECTED = "\n### [2026-12-01] Promoted by another writer\n**What:** keep me.\n**Status:** unreviewed\n"


def _triage_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    gdir = tmp_path / "home" / ".mycelium" / "knowledge"
    gdir.mkdir(parents=True)
    monkeypatch.setenv("MYCELIUM_GLOBAL_RECALL", "1")
    path = gdir / "python-patterns.md"
    path.write_text(ENTRY, encoding="utf-8")
    key = next(e for e in fr.parse_global_knowledge(gdir) if e["title"].startswith("Reuse"))["canonical_key"]
    fr.global_ledger_path(gdir).write_text(
        json.dumps({
            "schema_version": "3",
            "entries": {key: {"canonical_key": key, "projects_helped": ["proj:a", "proj:b"], "post_injection_error": 0}},
        }),
        encoding="utf-8",
    )
    return gdir, path


def test_triage_rewrite_keeps_an_append_made_after_its_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gdir, path = _triage_store(tmp_path, monkeypatch)
    real = Path.read_bytes
    fired: list[int] = []

    def read_then_append(self: Path) -> bytes:
        data = real(self)
        caller = sys._getframe(1).f_code.co_name
        if not fired and caller == "_rewrite_status_lines" and os.path.abspath(self) == os.path.abspath(path):
            fired.append(1)
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(GLOBAL_INJECTED)
        return data

    monkeypatch.setattr(Path, "read_bytes", read_then_append)
    res = fr.triage_global_knowledge(gdir, apply=True)
    assert fired
    text = path.read_text(encoding="utf-8")
    assert "Promoted by another writer" in text
    assert res["upgraded_to_auto_verified"] == 1
    assert "**Status:** auto-verified\n**Tags:** fastmcp" in text


def test_triage_rewrite_rechecks_after_writing_the_temp_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An append that lands while the replacement temp file is being prepared
    (here: when its mode is set, the last step before the rename) is kept."""
    gdir, path = _triage_store(tmp_path, monkeypatch)
    real_chmod = os.chmod
    fired: list[int] = []

    def append_then_chmod(target, mode, *args, **kwargs):
        name = os.path.basename(str(target))
        if not fired and name.startswith(f".{path.name}.") and name.endswith(".tmp"):
            fired.append(1)
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(GLOBAL_INJECTED)
        return real_chmod(target, mode, *args, **kwargs)

    monkeypatch.setattr(os, "chmod", append_then_chmod)
    fr.triage_global_knowledge(gdir, apply=True)
    assert fired
    text = path.read_text(encoding="utf-8")
    assert "Promoted by another writer" in text
    assert "**Status:** auto-verified" in text
