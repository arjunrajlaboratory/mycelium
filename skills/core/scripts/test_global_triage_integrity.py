"""Global store integrity: triage rewrites, owner statuses, promotion identity and dates.

Covers the opt-in global store tools. Each negative case is
paired with a positive control so a "not changed / not shown" result cannot come from
the code path silently doing nothing.
"""

from __future__ import annotations

import datetime as _dt
import json
import re
import sqlite3
import sys
import threading
import time
from pathlib import Path

import pytest

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import federated_recall as fr  # noqa: E402
import memory_index as mi  # noqa: E402
import record_living_entry as rle  # noqa: E402

# Runs concurrent promote/triage writers (lock tests), so it runs in the macOS CI job too.
pytestmark = pytest.mark.platform


def _today() -> str:
    """Read when a test needs it: a suite can run past midnight UTC after this file is imported."""
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%d")


HEAD = "### [2026-11-06] Reuse the session manager on duplicate mount\n"
WHAT = "**What:** Reuse the mounted session manager when `StreamableHTTPSessionError: duplicate mount` occurs.\n"
NEIGHBOUR = (
    "### [2026-11-07] Neighbour entry about the session cache\n"
    "**What:** Clear the `SessionCache` when `SessionCacheError: stale handle` appears.\n"
    "**Scope:** transferable\n"
    "**Status:** active\n"
    "**Tags:** cache\n"
)


def _entry(status_block: str, tail: str = "**Tags:** fastmcp, StreamableHTTPSessionError\n") -> str:
    return HEAD + WHAT + "**Scope:** transferable\n" + status_block + tail + "\n"


@pytest.fixture()
def gdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    g = tmp_path / "home" / ".mycelium" / "knowledge"
    g.mkdir(parents=True)
    monkeypatch.setenv("MYCELIUM_GLOBAL_RECALL", "1")
    return g


def _write(gdir: Path, data: bytes | str) -> Path:
    path = gdir / "python-patterns.md"
    path.write_bytes(data.encode("utf-8") if isinstance(data, str) else data)
    return path


def _evidence(gdir: Path, keys: list[str], projects: tuple[str, ...] = ("proj:a", "proj:b")) -> None:
    fr.global_ledger_path(gdir).write_text(json.dumps({
        "schema_version": "3",
        "entries": {k: {"canonical_key": k, "projects_helped": list(projects), "post_injection_error": 0} for k in keys},
    }), encoding="utf-8")


def _target(gdir: Path) -> dict:
    return next(e for e in fr.parse_global_knowledge(gdir) if e["title"].startswith("Reuse the session"))


def _query(gdir: Path, *, error_event: bool, repo: str = "anyrepo") -> list[dict]:
    return fr.query_global_index(
        gdir,
        mode="anchor" if error_event else "turn",
        prompt="" if error_event else "Configure fastmcp StreamableHTTPSessionError session manager reuse duplicate mount",
        error="StreamableHTTPSessionError: duplicate mount" if error_event else "",
        is_error_event=error_event,
        confirmed_failure=error_event,
        repo_name=repo,
    )["matches"]


# --- Triage changes exactly the Status line the parser reads ---------------------------


@pytest.mark.parametrize(
    "decoy",
    [
        "+ **Status:** note from reviewer about the wording\n",
        "    **Status:** owner-confirmed\n",
        "    - **Status:** active until 2026-10-01, reopened after the fastmcp 3 upgrade\n",
        "**Status: unreviewed** (promoted)\n",
        "**Status:**\n",
    ],
    ids=["plus-bullet", "indented-example", "nested-history", "trailing-prose", "empty"],
)
def test_triage_rewrites_only_the_status_line_the_parser_reads(gdir: Path, decoy: str) -> None:
    before = "# Python\n\n" + _entry(decoy + "**Status:** unreviewed\n") + NEIGHBOUR
    path = _write(gdir, before)
    target = _target(gdir)
    assert target["status"] == "unreviewed"
    _evidence(gdir, [target["canonical_key"]])
    res = fr.triage_global_knowledge(gdir, apply=True)
    assert res["upgraded_to_auto_verified"] == 1
    after = path.read_text(encoding="utf-8")
    assert after == before.replace("**Status:** unreviewed\n", "**Status:** auto-verified\n", 1)
    assert decoy in after


def test_positive_control_single_status_line_is_a_one_line_change(gdir: Path) -> None:
    before = "# Python\n\n" + _entry("**Status:** unreviewed\n") + NEIGHBOUR
    path = _write(gdir, before)
    _evidence(gdir, [_target(gdir)["canonical_key"]])
    assert fr.triage_global_knowledge(gdir, apply=True)["upgraded_to_auto_verified"] == 1
    assert path.read_text(encoding="utf-8") == before.replace("unreviewed", "auto-verified")


def test_status_after_a_section_heading_inside_the_entry_is_the_one_rewritten(gdir: Path) -> None:
    """The parser reads to the next ### heading; a ## line inside the block does not end it."""
    before = "# Python\n\n" + HEAD + WHAT + "**Scope:** transferable\n## Notes\n**Status:** unreviewed\n**Tags:** fastmcp\n"
    path = _write(gdir, before)
    _evidence(gdir, [_target(gdir)["canonical_key"]])
    assert fr.triage_global_knowledge(gdir, apply=True)["upgraded_to_auto_verified"] == 1
    assert path.read_text(encoding="utf-8") == before.replace("unreviewed", "auto-verified")


def test_locator_is_shared_with_the_field_parser() -> None:
    body = ["+ **Status:** x", "    **Status:** y", "**Status:**", "- **Status:** unreviewed", "**Status:** z"]
    assert mi._locate_field_line(body, ("Status",)) == (3, "unreviewed")
    assert mi._extract_field_value(body, ("Status",)) == "unreviewed"
    assert mi._locate_field_line(["no field here"], ("Status",)) is None


# --- Every other byte round-trips ------------------------------------------------------


@pytest.mark.parametrize("sep", [" ", "\x0c", "\x1e", "\r", "\r\n", "\n"], ids=["u2028", "ff", "rs", "cr", "crlf", "lf"])
def test_status_line_terminator_is_kept(gdir: Path, sep: str) -> None:
    before = ("# Python\n\n" + HEAD + WHAT + "**Scope:** transferable\n**Status:** unreviewed" + sep
              + "**Tags:** fastmcp, StreamableHTTPSessionError\n\n" + NEIGHBOUR).encode("utf-8")
    path = _write(gdir, before)
    target = _target(gdir)
    assert target["tags_raw"] == "fastmcp, StreamableHTTPSessionError"
    _evidence(gdir, [target["canonical_key"]])
    assert fr.triage_global_knowledge(gdir, apply=True)["upgraded_to_auto_verified"] == 1
    assert path.read_bytes() == before.replace(b"**Status:** unreviewed", b"**Status:** auto-verified", 1)
    assert _target(gdir)["tags_raw"] == "fastmcp, StreamableHTTPSessionError"


def test_non_utf8_bytes_in_a_neighbour_entry_round_trip(gdir: Path) -> None:
    neighbour = NEIGHBOUR.encode("utf-8").replace(b"stale handle", b"stale 5 \xb5m handle \xff\xfe")
    before = ("# Python\n\n" + _entry("**Status:** unreviewed\n")).encode("utf-8") + neighbour
    path = _write(gdir, before)
    _evidence(gdir, [_target(gdir)["canonical_key"]])
    assert fr.triage_global_knowledge(gdir, apply=True)["upgraded_to_auto_verified"] == 1
    assert path.read_bytes() == before.replace(b"**Status:** unreviewed", b"**Status:** auto-verified", 1)


def test_non_utf8_bytes_in_the_target_heading_still_upgrade(gdir: Path) -> None:
    before = ("# Python\n\n" + _entry("**Status:** unreviewed\n")).encode("utf-8").replace(
        b"duplicate mount\n", b"duplicate mount \xb5\n", 1
    )
    path = _write(gdir, before)
    _evidence(gdir, [_target(gdir)["canonical_key"]])
    assert fr.triage_global_knowledge(gdir, apply=True)["upgraded_to_auto_verified"] == 1
    assert path.read_bytes() == before.replace(b"**Status:** unreviewed", b"**Status:** auto-verified", 1)


# --- Owner terminal statuses are never unreviewed ---------------------------------------


OWNER_TERMINAL = [
    "rejected by owner: wrong for fastmcp 3",
    "contradicted (see G-python-patterns-3)",
    "on hold pending owner review",
    "invalidated",
    "held",
    "On-hold",
    "[held]",
    "paused until the fastmcp 3 port",
    "retracted",
    "superseded by G-2",
    "Rejected — was unreviewed",
]


@pytest.mark.parametrize("status", OWNER_TERMINAL)
def test_owner_terminal_status_is_not_unreviewed_hinted_or_upgraded(gdir: Path, status: str) -> None:
    path = _write(gdir, "# Python\n\n" + _entry(f"**Status:** {status}\n"))
    target = _target(gdir)
    assert target["status"] not in {"unreviewed", "active", "owner-confirmed", "auto-verified"}
    assert target["status"] in fr.OWNER_TERMINAL_STATUSES
    _evidence(gdir, [target["canonical_key"]])
    before = path.read_bytes()
    res = fr.triage_global_knowledge(gdir, apply=True)
    assert res["upgraded_to_auto_verified"] == 0
    assert res["counts"]["unreviewed_eligible"] == 0
    assert path.read_bytes() == before
    assert _query(gdir, error_event=True) == []
    assert _query(gdir, error_event=False) == []


@pytest.mark.parametrize("status", ["unreviewed", "unreviewed (promoted by triage)", ""])
def test_positive_control_unreviewed_is_hinted_and_upgraded(gdir: Path, status: str) -> None:
    _write(gdir, "# Python\n\n" + _entry(f"**Status:** {status}\n" if status else ""))
    target = _target(gdir)
    assert target["status"] == "unreviewed"
    assert len(_query(gdir, error_event=True)) == 1
    _evidence(gdir, [target["canonical_key"]])
    assert fr.triage_global_knowledge(gdir, apply=True)["upgraded_to_auto_verified"] == 1


@pytest.mark.parametrize("status", ["rejected by owner", "superseded by G-2", "on hold"])
def test_owner_terminal_titles_are_never_re_promoted(gdir: Path, status: str) -> None:
    _write(gdir, "# Python\n\n" + _entry(f"**Status:** {status}\n"))
    res = rle.record_global_learning(
        gdir,
        domain="debugging-patterns",
        title="Reuse the session manager on duplicate mount",
        what="Reuse the mounted session manager on `StreamableHTTPSessionError`.",
        evidence="test",
        when_useful="test",
        scope="transferable",
    )
    assert res["skipped"] is True
    assert not (gdir / "debugging-patterns.md").exists()


def test_positive_control_new_title_is_recorded(gdir: Path) -> None:
    _write(gdir, "# Python\n\n" + _entry("**Status:** rejected\n"))
    res = rle.record_global_learning(
        gdir, domain="debugging-patterns", title="A different lesson about mount reuse in servers",
        what="Something concrete about `StreamableHTTPSessionError`.", evidence="test", when_useful="test",
    )
    assert res["skipped"] is False


def test_index_built_with_old_labels_is_rebuilt(gdir: Path) -> None:
    _write(gdir, "# Python\n\n" + _entry("**Status:** rejected by owner\n"))
    fr.build_global_index(gdir, force=True)
    db = fr.default_global_db_path(gdir)
    conn = sqlite3.connect(db)
    try:
        conn.execute("UPDATE entries SET status = 'unreviewed'")
        conn.execute("UPDATE meta SET value = 'g3' WHERE key = 'schema_version'")
        conn.commit()
    finally:
        conn.close()
    assert fr.GLOBAL_SCHEMA_VERSION != "g3"
    assert _query(gdir, error_event=True) == []


# --- Promote finds the credited entry by canonical key only ------------------------------


LEARNINGS = """# Learnings

### [2026-11-01] Pin pandas read_csv dtype for sample ids
- **Rule:** Pass `dtype={"sample_id": str}` to `pandas.read_csv` so leading zeros survive.
- **Tags:** pandas, read_csv

### [2026-11-02] Pass timeout to requests get in batch workers
- **Rule:** Always pass `timeout=15` to `requests.get` so stalled sockets cannot hang batch workers.
- **Tags:** requests, timeout

### [2026-11-03] Use subprocess run check true for git helpers
- **Rule:** Call `subprocess.run(..., check=True)` in git helpers so a failed `git fetch` stops the job.
- **Tags:** subprocess, git
"""


def _credited_repo(tmp_path: Path, learnings: str = LEARNINGS, credited: int = 1) -> tuple[Path, dict]:
    repo = tmp_path / "proj"
    (repo / ".living").mkdir(parents=True)
    (repo / ".mycelium").mkdir()
    (repo / ".living" / "learnings.md").write_text(learnings, encoding="utf-8")
    (repo / ".living" / "decisions.md").write_text("# Decisions\n", encoding="utf-8")
    ents = [e for e in mi.parse_living_entries(repo / ".living") if e.get("source_file") == "learnings"]
    t = ents[credited]
    (repo / ".mycelium" / "recall-ledger.json").write_text(json.dumps({"schema_version": "3", "entries": {
        t["canonical_key"]: {"canonical_key": t["canonical_key"], "tier": "local", "entry_id": t["entry_id"],
                             "title": t["title"], "verified_crash_resolved": 2, "post_injection_error": 0,
                             "quarantined": False}}}), encoding="utf-8")
    return repo, t


def test_promote_never_falls_back_to_a_positional_id(tmp_path: Path, gdir: Path) -> None:
    repo, credited = _credited_repo(tmp_path)
    lp = repo / ".living" / "learnings.md"
    lp.write_text(re.sub(r"### \[2026-11-02\].*?(?=### )", "", lp.read_text(), flags=re.S), encoding="utf-8")
    scan = fr.scan_promotion_candidates(repo, global_dir=gdir)
    assert scan["candidate_global_promotion"] == []
    assert [s["canonical_key"] for s in scan["skipped_missing_entries"]] == [credited["canonical_key"]]
    res = fr.apply_promotions(repo, global_dir=gdir, confirm=True)
    assert res["promoted"] == []
    assert [s["canonical_key"] for s in res["skipped_missing_entries"]] == [credited["canonical_key"]]
    assert list(gdir.glob("*.md")) == []


def test_positive_control_credited_entry_is_promoted(tmp_path: Path, gdir: Path) -> None:
    repo, credited = _credited_repo(tmp_path)
    scan = fr.scan_promotion_candidates(repo, global_dir=gdir)
    assert [c["title"] for c in scan["candidate_global_promotion"]] == [credited["title"]]
    assert scan["skipped_missing_entries"] == []
    res = fr.apply_promotions(repo, global_dir=gdir, confirm=True)
    assert len(res["promoted"]) == 1
    assert [e["title"] for e in fr.parse_global_knowledge(gdir)] == [credited["title"]]


def test_cli_names_the_skipped_key(tmp_path: Path, gdir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo, credited = _credited_repo(tmp_path)
    lp = repo / ".living" / "learnings.md"
    lp.write_text(re.sub(r"### \[2026-11-02\].*?(?=### )", "", lp.read_text(), flags=re.S), encoding="utf-8")
    assert fr.main(["promote", "--repo", str(repo), "--global-dir", str(gdir), "--apply", "--confirm"]) == 0
    out = capsys.readouterr().out
    assert credited["canonical_key"] in out and "skipped" in out.lower()


def test_sweep_triage_ignores_a_ledger_record_keyed_by_positional_id(gdir: Path) -> None:
    _write(gdir, "# Python\n\n" + _entry("**Status:** unreviewed\n"))
    target = _target(gdir)
    _evidence(gdir, [target["entry_id"]])  # G-python-patterns-1: shifts when entries move
    res = fr.triage_global_knowledge(gdir, apply=True)
    assert res["upgraded_to_auto_verified"] == 0
    assert fr.audit_global_knowledge(gdir)["verified_healthy"] == []
    _evidence(gdir, [target["canonical_key"]])
    assert fr.triage_global_knowledge(gdir, apply=True)["upgraded_to_auto_verified"] == 1


# --- Auto-verified means exact re-run credits from two projects --------------------------


def test_unbacked_auto_verified_is_not_pushed_and_triage_relabels_it(gdir: Path) -> None:
    before = "# Python\n\n" + _entry("**Status:** auto-verified\n") + NEIGHBOUR
    path = _write(gdir, before)
    assert _query(gdir, error_event=False) == []
    hints = _query(gdir, error_event=True)  # still a hint on a matching confirmed failure
    assert len(hints) == 1
    assert hints[0]["status"] == "unreviewed" and "unreviewed" in hints[0]["tier_label"]
    dry = fr.triage_global_knowledge(gdir, apply=False)
    assert dry["counts"]["auto_verified"] == 0
    assert dry["counts"]["auto_verified_unbacked"] == 1
    assert path.read_text(encoding="utf-8") == before
    audit = fr.audit_global_knowledge(gdir)
    assert [r["title"] for r in audit["unbacked_auto_verified"]] == ["Reuse the session manager on duplicate mount"]
    res = fr.triage_global_knowledge(gdir, apply=True)
    assert [r["title"] for r in res["relabelled_to_unreviewed"]] == ["Reuse the session manager on duplicate mount"]
    assert path.read_text(encoding="utf-8") == before.replace("auto-verified", "unreviewed", 1)
    assert _target(gdir)["status"] == "unreviewed"


def _cli_query(gdir: Path, tmp_path: Path, *, error_event: bool) -> list[str]:
    living = tmp_path / "other" / ".living"
    living.mkdir(parents=True, exist_ok=True)
    (living / "learnings.md").write_text("# Learnings\n", encoding="utf-8")
    (living / "decisions.md").write_text("# Decisions\n", encoding="utf-8")
    argv = ["query", "--living-dir", str(living), "--include-global", "--global-dir", str(gdir), "--json"]
    if error_event:
        argv += ["--mode", "anchor", "--error", "StreamableHTTPSessionError: duplicate mount", "--is-error-event"]
    else:
        argv += ["--prompt", "Configure fastmcp StreamableHTTPSessionError session manager reuse duplicate mount"]
    return argv


def _cli_matches(capsys: pytest.CaptureFixture[str], argv: list[str]) -> list[tuple[str, str]]:
    capsys.readouterr()
    assert fr.main(argv) == 0
    return [(m.get("tier"), m.get("title")) for m in json.loads(capsys.readouterr().out)["matches"]]


def test_real_query_entry_point(gdir: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = _write(gdir, "# Python\n\n" + _entry("**Status:** rejected by owner: wrong for fastmcp 3\n"))
    assert _cli_matches(capsys, _cli_query(gdir, tmp_path, error_event=True)) == []
    path.write_text("# Python\n\n" + _entry("**Status:** auto-verified\n"), encoding="utf-8")
    assert _cli_matches(capsys, _cli_query(gdir, tmp_path, error_event=False)) == []
    # positive controls through the same entry point
    path.write_text("# Python\n\n" + _entry("**Status:** unreviewed\n"), encoding="utf-8")
    assert len(_cli_matches(capsys, _cli_query(gdir, tmp_path, error_event=True))) == 1
    path.write_text("# Python\n\n" + _entry("**Status:** auto-verified\n"), encoding="utf-8")
    _evidence(gdir, [_target(gdir)["canonical_key"]])
    assert len(_cli_matches(capsys, _cli_query(gdir, tmp_path, error_event=False))) == 1


def test_ledger_key_case_is_read_the_same_by_query_and_triage(gdir: Path) -> None:
    before = "# Python\n\n" + _entry("**Status:** auto-verified\n")
    path = _write(gdir, before)
    _evidence(gdir, [_target(gdir)["canonical_key"].upper()])
    assert len(_query(gdir, error_event=False)) == 1
    res = fr.triage_global_knowledge(gdir, apply=True)
    assert res["counts"]["auto_verified"] == 1 and res["relabelled_to_unreviewed"] == []
    assert path.read_text(encoding="utf-8") == before


def test_one_project_is_not_enough(gdir: Path) -> None:
    _write(gdir, "# Python\n\n" + _entry("**Status:** auto-verified\n"))
    _evidence(gdir, [_target(gdir)["canonical_key"]], projects=("proj:a", "proj:a"))
    assert _query(gdir, error_event=False) == []


def test_positive_control_backed_auto_verified_is_pushed_and_kept(gdir: Path) -> None:
    before = "# Python\n\n" + _entry("**Status:** auto-verified\n")
    path = _write(gdir, before)
    _evidence(gdir, [_target(gdir)["canonical_key"]])
    assert len(_query(gdir, error_event=False)) == 1
    res = fr.triage_global_knowledge(gdir, apply=True)
    assert res["counts"]["auto_verified"] == 1 and res["relabelled_to_unreviewed"] == []
    assert path.read_text(encoding="utf-8") == before


def test_cli_reports_relabelled_entries(gdir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write(gdir, "# Python\n\n" + _entry("**Status:** auto-verified\n"))
    assert fr.main(["triage-global", "--global-dir", str(gdir), "--apply"]) == 0
    out = capsys.readouterr().out
    assert "Reuse the session manager on duplicate mount" in out and "unreviewed" in out


# --- Promote and triage share one lock -------------------------------------------------


def test_concurrent_promote_is_not_lost_by_triage(gdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write(gdir, "# Python\n\n" + _entry("**Status:** unreviewed\n"))
    _evidence(gdir, [_target(gdir)["canonical_key"]])
    results: dict[str, object] = {}

    def promote() -> None:
        try:
            results["promote"] = rle.record_global_learning(
                gdir, domain="python-patterns", title="Close sqlite cursors in long lived workers",
                what="Close `sqlite3.Cursor` objects so `sqlite3.OperationalError: database is locked` stops.",
                evidence="test", when_useful="test", scope="transferable",
            )
        except Exception as exc:  # pragma: no cover - surfaced by the assertion below
            results["promote"] = exc

    worker = threading.Thread(target=promote)

    def hooked(original):
        def wrapper(*args, **kwargs):
            if not worker.is_alive() and "promote" not in results:
                worker.start()
                time.sleep(0.5)
            return original(*args, **kwargs)
        return wrapper

    for name in ("atomic_write_text", "_atomic_write_bytes"):
        if hasattr(fr, name):
            monkeypatch.setattr(fr, name, hooked(getattr(fr, name)))
    res = fr.triage_global_knowledge(gdir, apply=True)
    worker.join(timeout=30)
    assert isinstance(results.get("promote"), dict), results
    titles = {e["title"]: e["status"] for e in fr.parse_global_knowledge(gdir)}
    assert titles == {
        "Reuse the session manager on duplicate mount": "auto-verified",
        "Close sqlite cursors in long lived workers": "unreviewed",
    }
    assert res["upgraded_to_auto_verified"] == 1


def test_triage_and_promote_name_the_same_lock(gdir: Path) -> None:
    assert fr.global_write_lock_path(gdir) == gdir.resolve() / ".global-write.lock"


# --- Origin spellings ------------------------------------------------------------------


RULE = "Always pass `timeout=15` to `requests.get` so stalled sockets cannot hang batch workers."
TITLE = "Pass timeout to requests get helpers in batch workers"


def _learning(title: str, rule: str, extra: str = "", date: str = "2026-11-10") -> str:
    return (
        f"### [{date}] {title}\n"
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


def _beta(extra: str = "", date: str = "2026-11-10") -> str:
    return _learning(
        "Pass timeout to requests get helpers in batch workers jobs",
        "Set `timeout=15` on every `requests.get` call; a dead server otherwise blocks the scraper.",
        extra=extra,
        date=date,
    )


@pytest.mark.parametrize(
    ("extra", "expected_clusters"),
    [
        ("- **Origin:** alpha\n", 0),
        ("- **Origin project:** alpha\n", 0),
        ("- **Note:** Copied over from alpha.\n", 0),
        ("- **Note:** Originally learned in alpha.\n", 0),
        ("- **Source:** lab/alpha L-12\n", 0),
        ("- **Source:** lab/alpha/.living/learnings.md (L-12)\n", 0),
        ("- **Note:** Transfer from alpha (manual).\n", 0),
        ("- **Source project:** alpha\n", 0),
        ("- **Note:** Ported over from alpha.\n", 0),
        ("- **Note:** Moved over from alpha.\n", 0),
        ("- **Note:** Adapted, with edits, from alpha.\n", 0),
        ("- **Note:** Originally recorded in alpha.\n", 0),
        ("- **Note:** Originally from the alpha project.\n", 0),
        ("- **Note:** Originally caught in alpha.\n", 0),
        ("- **Note:** Originally hit in alpha.\n", 0),
        ("- **Note:** Originally came from alpha.\n", 0),
        ("- **Source:** alpha.\n", 0),
        # controls that must stay independent recurrences
        ("", 1),
        ("- **Origin:** alpha-tools\n", 1),
        ("- **Source:** lab/alphabet L-12\n", 1),
        ("- **Note:** Originally learned the hard way.\n", 1),
        ("- **Source:** https://docs.python-requests.org/\n", 1),
        ("- **Note:** transfer from int64 to float64 in exports.\n", 1),
        ("- **Source:** data/alpha.csv\n", 1),
        ("- **Note:** Originally I suspected the proxy in alpha's network too.\n", 1),
        ("- **Note:** Not copied from alpha; found independently.\n", 1),
    ],
)
def test_origin_spellings_name_a_copy(tmp_path: Path, gdir: Path, extra: str, expected_clusters: int) -> None:
    root = tmp_path / "lab"
    _project(root, "alpha", _learning(TITLE, RULE))
    _project(root, "beta", _beta(extra))
    res = fr.scan_promotion_candidates(root / "alpha", siblings_root=root, global_dir=gdir)
    assert len(res["cross_project_candidates"]) == expected_clusters


# --- Last validated is the promotion date ----------------------------------------------


def test_local_promotion_keeps_heading_date_but_validates_today(tmp_path: Path, gdir: Path) -> None:
    repo, credited = _credited_repo(tmp_path, LEARNINGS.replace("2026-11-02", "2026-03-01"))
    res = fr.apply_promotions(repo, global_dir=gdir, confirm=True)
    assert len(res["promoted"]) == 1
    text = next(gdir.glob("*.md")).read_text(encoding="utf-8")
    assert "### [2026-03-01] Pass timeout to requests get in batch workers" in text
    assert f"**Last validated:** {_today()}" in text
    (entry,) = fr.parse_global_knowledge(gdir)
    assert entry["last_validated"] == _today() and entry["is_stale"] is False


def test_cross_project_promotion_validates_today(tmp_path: Path, gdir: Path) -> None:
    root = tmp_path / "lab"
    _project(root, "alpha", _learning(TITLE, RULE, date="2025-12-01"))
    _project(root, "beta", _beta())
    fr.apply_promotions(root / "alpha", global_dir=gdir, siblings_root=root, include_cross_project=True, confirm=True)
    text = next(gdir.glob("*.md")).read_text(encoding="utf-8")
    assert "### [2025-12-01]" in text and f"**Last validated:** {_today()}" in text
    (entry,) = fr.parse_global_knowledge(gdir)
    assert entry["is_stale"] is False


def test_record_global_learning_default_keeps_one_date(gdir: Path) -> None:
    rle.record_global_learning(
        gdir, domain="python-patterns", title="Close sqlite cursors in long lived workers",
        what="Close `sqlite3.Cursor` objects.", evidence="t", when_useful="t", date="2026-02-02",
    )
    text = (gdir / "python-patterns.md").read_text(encoding="utf-8")
    assert "### [2026-02-02]" in text and "**Last validated:** 2026-02-02" in text


# --- Held-out / hold-out are not held ---------------------------------------------------


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("held-out validation passed", "active"),
        ("hold-out set confirmed", "active"),
        ("Held-Out cohort agrees", "active"),
        ("hold-outs agree with training", "active"),
        ("held_out set confirmed", "active"),
        ("held\u2011out set confirmed", "active"),
        ("held\u2013out set confirmed", "active"),
        ("held\u2010outs agree", "active"),
        ("held", "held"),
        ("on hold", "held"),
        ("On-hold", "held"),
        ("[held]", "held"),
        ("currently on hold", "held"),
        ("held - pending data", "held"),
        ("held: waiting for the hold-out run", "held"),
        ("held \u2013 out of scope for now", "held"),
        ("held (outstanding data)", "held"),
        ("hold_until_review", "held"),
        ("active", "active"),
    ],
)
def test_held_out_is_not_held(status: str, expected: str) -> None:
    assert mi._parse_authored_status([f"**Status:** {status}"]) == expected
    global_status = fr._normalize_global_status(status)
    if expected == "held":
        assert global_status == "held"
    else:
        assert global_status != "held"


# --- An impossible ledger date never becomes Last validated ----------------------


@pytest.mark.parametrize(
    ("last_updated", "expected"),
    [("2026-02-30T10:00:00Z", None), ("2026-13-01T00:00:00Z", None), ("2026-11-20T10:00:00Z", "2026-11-20")],  # None: today
)
def test_ledger_credit_date_must_be_a_real_date(tmp_path: Path, gdir: Path, last_updated: str, expected: str | None) -> None:
    repo, credited = _credited_repo(tmp_path)
    lpath = repo / ".mycelium" / "recall-ledger.json"
    data = json.loads(lpath.read_text(encoding="utf-8"))
    data["entries"][credited["canonical_key"]].update(
        {"last_outcome": "verified_crash_resolved", "last_updated": last_updated}
    )
    lpath.write_text(json.dumps(data), encoding="utf-8")
    res = fr.apply_promotions(repo, global_dir=gdir, confirm=True)
    assert len(res["promoted"]) == 1
    (entry,) = fr.parse_global_knowledge(gdir)
    assert entry["last_validated"] == (expected or _today()) and entry["is_stale"] is False


@pytest.mark.parametrize("bad", ["2026-02-30", "2025-02-29", "2026-00-10"])
def test_sweep_record_living_entry_rejects_impossible_dates(gdir: Path, bad: str) -> None:
    with pytest.raises(ValueError):
        rle._validate_date(bad)
    assert rle._validate_date("2024-02-29") == "2024-02-29"


# --- An unreadable ledger is not "no credits" -----------------------------------


def _unreadable_ledgers() -> list[str]:
    return ["garbage", "future_schema", "no_schema_version", "empty_object", "entries_not_a_dict", "top_level_list",
            "symlink", "record_not_a_dict", "record_projects_string"]


def _make_bad_ledger(gdir: Path, kind: str, tmp_path: Path) -> None:
    lpath = fr.global_ledger_path(gdir)
    lpath.parent.mkdir(parents=True, exist_ok=True)
    if kind == "garbage":
        lpath.write_text("{not json", encoding="utf-8")
    elif kind == "future_schema":
        lpath.write_text(json.dumps({"schema_version": "4", "entries": {}}), encoding="utf-8")
    elif kind == "entries_not_a_dict":
        lpath.write_text(json.dumps({"schema_version": "3", "entries": []}), encoding="utf-8")
    elif kind == "top_level_list":
        lpath.write_text("[]", encoding="utf-8")
    elif kind == "no_schema_version":  # every build has written a schema_version
        lpath.write_text(json.dumps({"entries": {}}), encoding="utf-8")
    elif kind == "empty_object":
        lpath.write_text("{}", encoding="utf-8")
    elif kind in {"record_not_a_dict", "record_projects_string"}:
        key = _target(gdir)["canonical_key"]
        rec = ["proj:a", "proj:b"] if kind == "record_not_a_dict" else {"canonical_key": key, "projects_helped": "proj:a"}
        lpath.write_text(json.dumps({"schema_version": "3", "entries": {key: rec}}), encoding="utf-8")
    elif kind == "symlink":
        real = tmp_path / "elsewhere.json"
        real.write_text(json.dumps({"schema_version": "3", "entries": {}}), encoding="utf-8")
        lpath.symlink_to(real)


@pytest.mark.parametrize("kind", _unreadable_ledgers())
def test_unreadable_ledger_holds_the_relabel(gdir: Path, tmp_path: Path, kind: str) -> None:
    before = "# Python\n\n" + _entry("**Status:** auto-verified\n") + NEIGHBOUR
    path = _write(gdir, before)
    _make_bad_ledger(gdir, kind, tmp_path)
    record_level = kind.startswith("record_")
    # query side stays fail-safe: no proactive push without readable credits
    assert _query(gdir, error_event=False) == []
    res = fr.triage_global_knowledge(gdir, apply=True)
    # behaviour first: the owner's file is not rewritten on a failed measurement
    assert path.read_text(encoding="utf-8") == before
    assert res["ok"] is True and res["relabelled_to_unreviewed"] == []
    assert _target(gdir)["status"] == "auto-verified"
    assert res["ledger_state"] == ("ok" if record_level else "unreadable")
    dry = fr.triage_global_knowledge(gdir, apply=False)
    assert dry["counts"]["auto_verified_unbacked"] == 0
    assert dry["counts"]["auto_verified_unmeasured"] == 1
    audit = fr.audit_global_knowledge(gdir)
    assert audit["unbacked_auto_verified"] == []
    assert [r["title"] for r in audit["unmeasured_auto_verified"]] == ["Reuse the session manager on duplicate mount"]


def test_unreadable_permissions_ledger_holds_the_relabel(gdir: Path) -> None:
    import os

    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("root can read a mode-000 file")
    before = "# Python\n\n" + _entry("**Status:** auto-verified\n")
    path = _write(gdir, before)
    _evidence(gdir, [_target(gdir)["canonical_key"]])
    lpath = fr.global_ledger_path(gdir)
    lpath.chmod(0)
    try:
        res = fr.triage_global_knowledge(gdir, apply=True)
    finally:
        lpath.chmod(0o600)
    assert path.read_text(encoding="utf-8") == before
    assert res["relabelled_to_unreviewed"] == [] and res["ledger_state"] == "unreadable"


@pytest.mark.parametrize("kind", ["missing", "schema_2", "schema_1", "schema_3_empty", "schema_3_other_key"])
def test_positive_control_no_v3_credits_still_relabels(gdir: Path, kind: str) -> None:
    before = "# Python\n\n" + _entry("**Status:** auto-verified\n")
    path = _write(gdir, before)
    key = _target(gdir)["canonical_key"]
    lpath = fr.global_ledger_path(gdir)
    old_rec = {key: {"canonical_key": key, "projects_helped": ["proj:a", "proj:b"]}}
    if kind == "schema_2":  # the older similarity-era build wrote schema 2; the writer archives and discards it
        lpath.write_text(json.dumps({"schema_version": "2", "entries": old_rec}), encoding="utf-8")
    elif kind == "schema_1":
        lpath.write_text(json.dumps({"schema_version": 1, "entries": old_rec}), encoding="utf-8")
    elif kind == "schema_3_other_key":  # a readable ledger with no record for this key: no credits
        lpath.write_text(json.dumps({"schema_version": "3", "entries": {"global:other": {"projects_helped": "x"}}}),
                         encoding="utf-8")
    elif kind == "schema_3_empty":
        lpath.write_text(json.dumps({"schema_version": "3", "entries": {}}), encoding="utf-8")
    dry = fr.triage_global_knowledge(gdir, apply=False)
    assert dry["counts"]["auto_verified_unbacked"] == 1 and dry["counts"]["auto_verified_unmeasured"] == 0
    res = fr.triage_global_knowledge(gdir, apply=True)
    assert [r["title"] for r in res["relabelled_to_unreviewed"]] == ["Reuse the session manager on duplicate mount"]
    assert path.read_text(encoding="utf-8") == before.replace("auto-verified", "unreviewed", 1)
    assert res["ledger_state"] in {"absent", "pre_v3", "ok"}


def test_cli_says_why_the_relabel_was_held(gdir: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write(gdir, "# Python\n\n" + _entry("**Status:** auto-verified\n"))
    _make_bad_ledger(gdir, "garbage", tmp_path)
    assert fr.main(["triage-global", "--global-dir", str(gdir), "--apply"]) == 0
    out = capsys.readouterr().out
    assert "could not be read" in out


def test_sweep_string_projects_helped_is_not_two_projects(gdir: Path) -> None:
    # "proj:a" as a string has many distinct characters; it must not read as many projects.
    before = "# Python\n\n" + _entry("**Status:** unreviewed\n")
    path = _write(gdir, before)
    key = _target(gdir)["canonical_key"]
    fr.global_ledger_path(gdir).write_text(json.dumps({"schema_version": "3", "entries": {
        key: {"canonical_key": key, "projects_helped": "proj:a", "post_injection_error": 0}}}), encoding="utf-8")
    res = fr.triage_global_knowledge(gdir, apply=True)
    assert res["upgraded_to_auto_verified"] == 0
    assert path.read_text(encoding="utf-8") == before
    assert fr.audit_global_knowledge(gdir)["verified_healthy"] == []
    # positive control: a real two-project list upgrades
    _evidence(gdir, [key])
    assert fr.triage_global_knowledge(gdir, apply=True)["upgraded_to_auto_verified"] == 1


@pytest.mark.parametrize("bad", ["many", -1, True, [1]])
def test_sweep_unparseable_counters_do_not_crash_or_credit(tmp_path: Path, gdir: Path, bad: object) -> None:
    key_text = "# Python\n\n" + _entry("**Status:** unreviewed\n")
    _write(gdir, key_text)
    key = _target(gdir)["canonical_key"]
    fr.global_ledger_path(gdir).write_text(json.dumps({"schema_version": "3", "entries": {
        key: {"canonical_key": key, "projects_helped": ["proj:a", "proj:b"], "post_injection_error": bad,
              "times_injected": bad}}}), encoding="utf-8")
    assert fr.triage_global_knowledge(gdir, apply=True)["upgraded_to_auto_verified"] == 0
    assert fr.audit_global_knowledge(gdir)["ok"] is True
    # local promotion scan with an unparseable credit counter: no crash, no candidate
    repo, credited = _credited_repo(tmp_path)
    lpath = repo / ".mycelium" / "recall-ledger.json"
    data = json.loads(lpath.read_text(encoding="utf-8"))
    data["entries"][credited["canonical_key"]]["verified_crash_resolved"] = bad
    lpath.write_text(json.dumps(data), encoding="utf-8")
    assert fr.scan_promotion_candidates(repo, global_dir=gdir)["candidate_global_promotion"] == []


def test_sweep_local_ledger_entries_list_does_not_crash(tmp_path: Path, gdir: Path) -> None:
    repo, _credited = _credited_repo(tmp_path)
    (repo / ".mycelium" / "recall-ledger.json").write_text(json.dumps({"schema_version": "3", "entries": []}),
                                                           encoding="utf-8")
    assert fr.scan_promotion_candidates(repo, global_dir=gdir)["candidate_global_promotion"] == []
