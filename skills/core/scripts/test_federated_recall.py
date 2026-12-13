"""Unit and adversarial contract tests for grounded-automation federated recall."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import federated_recall as fr  # noqa: E402
import memory_index as mi  # noqa: E402
import record_living_entry as rle  # noqa: E402

# Runs git and the bash hook library (worktree parents, knowledge-dir resolver),
# so it runs in the macOS CI job too.
pytestmark = pytest.mark.platform


def _setup_hierarchy(tmp_path: Path) -> tuple[Path, Path, Path]:
    parent = tmp_path / "workspace"
    (parent / ".living").mkdir(parents=True)
    (parent / ".living" / "decisions.md").write_text("# Decisions\n", encoding="utf-8")
    (parent / ".living" / "learnings.md").write_text(
        "# Learnings\n\n"
        "### [2026-11-01] Parent tarfile AppleDouble filter\n"
        "- **Rule:** Always pass `filter='data'` or skip `._` members in `tarfile` extraction.\n"
        "- **Tags:** tarfile, parent\n",
        encoding="utf-8",
    )

    child = parent / "sub_repo"
    (child / ".living").mkdir(parents=True)
    (child / ".living" / "decisions.md").write_text("# Decisions\n", encoding="utf-8")
    (child / ".living" / "learnings.md").write_text(
        "# Learnings\n\n"
        "### [2026-11-02] Local pandas float64 merge rule\n"
        "- **Rule:** Cast merge keys to `float64` in `pandas` joins.\n"
        "- **Tags:** pandas, merge\n",
        encoding="utf-8",
    )

    gdir = tmp_path / "global_knowledge"
    gdir.mkdir(parents=True)
    (gdir / "python-patterns.md").write_text(
        "# Python Patterns\n\n"
        "### [2026-11-03] Unreviewed pandas gotcha should never push proactively\n"
        "**What:** Never mutate DataFrame slices during `pandas` groupby.\n"
        "**Scope:** ProjectA only\n"
        "**Status:** unreviewed\n"
        "**Tags:** pandas\n\n"
        "### [2026-11-04] Active project-restricted ProjectA rule\n"
        "**What:** Always pass `verify_project_a=True` to `pandas` loader.\n"
        "**Scope:** ProjectA only\n"
        "**Status:** active\n"
        "**Tags:** pandas\n\n"
        "### [2026-11-05] Owner-confirmed portable pydantic extra=ignore rule\n"
        "**What:** Set `extra=\"ignore\"` in `pydantic-settings` `SettingsConfigDict`.\n"
        "**Scope:** transferable\n"
        "**Status:** owner-confirmed\n"
        "**Tags:** pydantic-settings\n\n"
        "### [2026-11-06] Unreviewed concrete crash hint for StreamableHTTPSessionError\n"
        "**What:** Reuse mount namespace cleanly when `StreamableHTTPSessionError: duplicate mount` occurs.\n"
        "**Scope:** transferable\n"
        "**Status:** unreviewed\n"
        "**Tags:** fastmcp\n",
        encoding="utf-8",
    )
    return parent, child, gdir


def test_unreviewed_and_project_restricted_global_blocked_proactively(tmp_path: Path) -> None:
    _, child, gdir = _setup_hierarchy(tmp_path)

    # Proactive turn query on pandas: BOTH unreviewed and `ProjectA only` active entries MUST be blocked!
    res = fr.query_federated(
        child / ".living",
        mode="turn",
        prompt="Use pandas groupby and merge in sub_repo",
        include_parent=True,
        include_global=True,
        global_dir=gdir,
        is_error_event=False,
    )
    global_hits = [m for m in res["matches"] if m["tier"] == "global"]
    assert global_hits == [], f"Unexpected unvetted/out-of-scope global hits: {global_hits}"

    # Proactive turn query on pydantic-settings hits ONLY the owner-confirmed transferable entry
    res2 = fr.query_federated(
        child / ".living",
        mode="turn",
        prompt="Configure pydantic-settings SettingsConfigDict for env_file",
        include_parent=True,
        include_global=True,
        global_dir=gdir,
        is_error_event=False,
    )
    g2 = [m for m in res2["matches"] if m["tier"] == "global"]
    assert len(g2) == 1
    assert g2[0]["entry_id"] == "G-python-patterns-3"
    assert g2[0]["status"] == "owner-confirmed"

    # Reactive error lane CAN surface an unreviewed entry ONLY on a confirmed failure
    # whose message matches a concrete error anchor.
    def _err_query(confirmed: bool) -> list[dict]:
        r = fr.query_federated(
            child / ".living",
            mode="anchor",
            error="StreamableHTTPSessionError: duplicate mount",
            include_parent=True,
            include_global=True,
            global_dir=gdir,
            is_error_event=True,
            confirmed_failure=confirmed,
        )
        return [m for m in r["matches"] if m["tier"] == "global"]

    assert _err_query(False) == []
    g_err = _err_query(True)
    assert len(g_err) == 1
    assert g_err[0]["entry_id"] == "G-python-patterns-4"
    assert "unreviewed: not verified, check before applying" in g_err[0]["tier_label"]


def test_opt_in_defaults_keep_parent_and_global_off_unless_enabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, child, gdir = _setup_hierarchy(tmp_path)
    monkeypatch.delenv("MYCELIUM_FEDERATED_RECALL", raising=False)
    monkeypatch.delenv("MYCELIUM_GLOBAL_RECALL", raising=False)

    res = fr.query_federated(
        child / ".living",
        mode="turn",
        prompt="tarfile filter data and pydantic-settings SettingsConfigDict",
        global_dir=gdir,
    )
    assert res["tier_counts"]["parent"] == 0
    assert res["tier_counts"]["global"] == 0


def test_cross_tier_canonical_key_isolation_prevents_l1_collision(tmp_path: Path) -> None:
    _, child, gdir = _setup_hierarchy(tmp_path)

    # Excluding local L-1 (either by bare L-1 or by local canonical key) MUST NOT suppress parent L-1!
    res_bare = fr.query_federated(
        child / ".living",
        mode="turn",
        prompt="Extract tarfile bundle and skip AppleDouble members",
        exclude_ids=["L-1"],
        include_parent=True,
        include_global=False,
        global_dir=gdir,
    )
    parent_hits = [m for m in res_bare["matches"] if m["tier"] == "parent"]
    assert len(parent_hits) == 1
    assert parent_hits[0]["entry_id"] == "L-1"
    assert parent_hits[0]["canonical_key"].startswith("parent:workspace:")

    local_entries = mi.parse_living_entries(child / ".living")
    local_ckey = local_entries[0]["canonical_key"]
    assert local_ckey.startswith("local:sub_repo:")
    res_ckey = fr.query_federated(
        child / ".living",
        mode="turn",
        prompt="Extract tarfile bundle and skip AppleDouble members",
        exclude_ids=[local_ckey],
        include_parent=True,
        include_global=False,
        global_dir=gdir,
    )
    assert any(m["tier"] == "parent" and m["entry_id"] == "L-1" for m in res_ckey["matches"])


def test_promotion_writes_unreviewed_behind_guard_and_triage_needs_two_projects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parent, child, gdir = _setup_hierarchy(tmp_path)
    monkeypatch.setenv("MYCELIUM_GLOBAL_KNOWLEDGE_DIR", str(gdir))

    # Add a local entry with verified_crash_resolved == 2 in ledger -> eligible for promotion
    rle.record_learning(
        child / ".living",
        title="Pass timeout=15 in requests.get helpers",
        category="gotcha",
        rule="Always pass `timeout=15` to `requests.get` to prevent infinite hangs.",
        what_happened="Unbounded requests.get hung workers.",
        why_it_matters="Stalls batch jobs.",
        tags=["requests", "timeout"],
        date="2026-11-18",
    )
    entries = mi.parse_living_entries(child / ".living")
    target = next(e for e in entries if "requests.get" in e["title"])
    (child / ".mycelium").mkdir(parents=True, exist_ok=True)
    (child / ".mycelium" / "recall-ledger.json").write_text(
        json.dumps(
            {
                "schema_version": "3",
                "entries": {
                    target["canonical_key"]: {
                        "canonical_key": target["canonical_key"],
                        "tier": "local",
                        "entry_id": target["entry_id"],
                        "title": target["title"],
                        "verified_crash_resolved": 2,
                        "post_injection_error": 0,
                        "quarantined": False,
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    # Without the global opt-in or an explicit confirm, nothing is written.
    monkeypatch.delenv("MYCELIUM_GLOBAL_RECALL", raising=False)
    before = {p.name: p.read_text(encoding="utf-8") for p in gdir.glob("*.md")}
    refused = fr.apply_promotions(child, global_dir=gdir)
    assert refused["ok"] is False and refused["reason"] == "global_writes_disabled"
    assert {p.name: p.read_text(encoding="utf-8") for p in gdir.glob("*.md")} == before
    assert fr.triage_global_knowledge(gdir, apply=True)["reason"] == "global_writes_disabled"

    promo = fr.apply_promotions(child, global_dir=gdir, confirm=True)
    assert promo["ok"] is True
    assert len(promo["promoted"]) == 1

    # One project's credits are not enough: the copy is unreviewed. Its heading keeps the
    # source date (identity); Last validated is the promotion date, so it is not stale.
    parsed_g = {e["title"]: e for e in fr.parse_global_knowledge(gdir)}
    promoted_entry = parsed_g["Pass timeout=15 in requests.get helpers"]
    assert promoted_entry["status"] == "unreviewed"
    gtext = Path(promoted_entry["path"]).read_text(encoding="utf-8")
    assert "### [2026-11-18] Pass timeout=15 in requests.get helpers" in gtext
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    assert f"**Last validated:** {today}" in gtext

    # Dry-run triage: well-formed entries without two-project credits stay blocked.
    triage_dry = fr.triage_global_knowledge(gdir, apply=False)
    assert triage_dry["ok"] is True
    assert triage_dry["applied"] is False
    assert triage_dry["counts"]["owner_confirmed"] == 1
    assert triage_dry["counts"]["auto_verified"] == 0
    assert triage_dry["counts"]["unreviewed_eligible"] == 0
    assert triage_dry["block_reasons"].get("needs_exact_rerun_credits_in_2_projects", 0) >= 1

    # Credits from two distinct projects (and no repeat failures) make it eligible.
    fr.global_ledger_path(gdir).write_text(
        json.dumps(
            {
                "schema_version": "3",
                "entries": {
                    promoted_entry["canonical_key"]: {
                        "verified_crash_resolved": 2,
                        "post_injection_error": 0,
                        "projects_helped": ["proj:aaaa", "proj:bbbb"],
                        "quarantined": False,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    assert fr.triage_global_knowledge(gdir, apply=False)["counts"]["unreviewed_eligible"] == 1
    applied = fr.triage_global_knowledge(gdir, apply=True, confirm=True)
    assert applied["upgraded_to_auto_verified"] == 1
    gtext = Path(promoted_entry["path"]).read_text(encoding="utf-8")
    assert gtext.count("**Status:**") == gtext.count("### [")
    parsed_g = {e["title"]: e for e in fr.parse_global_knowledge(gdir)}
    assert parsed_g["Pass timeout=15 in requests.get helpers"]["status"] == "auto-verified"
    assert fr.triage_global_knowledge(gdir, apply=True, confirm=True)["upgraded_to_auto_verified"] == 0
    healthy = fr.audit_global_knowledge(gdir)["verified_healthy"]
    assert [r["title"] for r in healthy] == ["Pass timeout=15 in requests.get helpers"]


def test_mycelium_knowledge_dir_env_fallback_surfaces_unreviewed_crash_hint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, repo, gdir = _setup_hierarchy(tmp_path)
    (gdir / "data-pipelines.md").write_text(
        "# Data Pipelines\n\n"
        "### [2026-10-12] StreamableHTTPSessionError duplicate mount fix\n"
        "- **What:** Reuse existing session manager on `StreamableHTTPSessionError`.\n"
        "- **When useful:** `StreamableHTTPSessionError: duplicate mount namespace`\n"
        "- **Scope:** general\n"
        "- **Tags:** StreamableHTTPSessionError\n"
        "- **Status:** unreviewed\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("MYCELIUM_GLOBAL_KNOWLEDGE_DIR", raising=False)
    monkeypatch.setenv("MYCELIUM_KNOWLEDGE_DIR", str(gdir))
    monkeypatch.setenv("MYCELIUM_FEDERATED_RECALL", "1")
    monkeypatch.setenv("MYCELIUM_GLOBAL_RECALL", "1")

    resolved = fr.resolve_global_knowledge_dir()
    assert resolved == gdir.resolve()

    fed = fr.query_federated(
        repo / ".living",
        mode="anchor",
        error="StreamableHTTPSessionError: duplicate mount namespace",
        is_error_event=True,
        confirmed_failure=True,
    )
    assert any(m["entry_id"] == "G-data-pipelines-1" for m in fed["matches"])


def test_portability_generic_project_scope_windows_path_and_hash_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert fr._classify_scope("Only for this project")[0] == "project_restricted"
    assert fr._classify_scope("Specific to this repo")[0] == "project_restricted"
    assert fr._has_private_user_path(r"C:\Users\alice\data\input.csv") is True
    ok, reasons = fr.assess_global_portability(
        {
            "status": "active",
            "scope_kind": "domain_scoped",
            "rule_summary": r"Read C:\Users\alice\data.csv via pandas.read_csv",
            "anchors": [("symbol", "pandas.read_csv", "pandas.read_csv")],
            "title": "Windows path rule",
        }
    )
    assert ok is False
    assert "private_path" in reasons

    # `#` in parent repo path must open RO SQLite cleanly
    parent = tmp_path / "Parent#Dir"
    p_living = parent / ".living"
    p_living.mkdir(parents=True)
    (p_living / "learnings.md").write_text(
        "# Learnings\n\n### [2026-11-20] Parent SQLite hash path check\n"
        "- **Rule:** Always pass `encoding='utf-8'` with `pandas.read_csv`.\n",
        encoding="utf-8",
    )
    (p_living / "decisions.md").write_text("# Decisions\n", encoding="utf-8")
    mi.build_index(p_living)
    assert mi._is_index_fresh(p_living, mi.default_db_path(p_living)) is True

    child = parent / "ChildRepo"
    (child / ".living").mkdir(parents=True)
    (child / ".living" / "learnings.md").write_text("# Learnings\n", encoding="utf-8")
    (child / ".living" / "decisions.md").write_text("# Decisions\n", encoding="utf-8")
    monkeypatch.setenv("MYCELIUM_FEDERATED_RECALL", "1")
    fed = fr.query_federated(
        child / ".living",
        mode="turn",
        prompt="How should pandas.read_csv set encoding?",
        include_parent=True,
        include_global=False,
    )
    assert any(m.get("tier") == "parent" for m in fed["matches"])


# --- Promotion privacy, sibling opt-in, worktree parents, global dir ------------------

_PROMO_RULE = "Always pass `timeout=15` to `requests.get` so stalled sockets cannot hang batch workers."
_PROMO_TITLE = "Pass timeout to requests get helpers in batch workers"


def _promo_learning(title: str, rule: str) -> str:
    return (
        f"### [2026-11-10] {title}\n"
        "- **Category:** gotcha\n"
        f"- **Rule:** {rule}\n"
        "- **Tags:** requests, timeout\n\n"
    )


def _promo_project(root: Path, name: str, title: str, rule: str) -> None:
    living = root / name / ".living"
    living.mkdir(parents=True, exist_ok=True)
    (living / "decisions.md").write_text("# Decisions\n", encoding="utf-8")
    (living / "learnings.md").write_text("# Learnings\n\n" + _promo_learning(title, rule), encoding="utf-8")


_BETA_RULE = "Set `timeout=15` on every `requests.get` call; a dead server otherwise blocks the scraper."


def _two_sibling_lab(tmp_path: Path, alpha_rule: str = _PROMO_RULE, beta_rule: str = _BETA_RULE) -> Path:
    root = tmp_path / "lab"
    _promo_project(root, "alphaproj", _PROMO_TITLE, alpha_rule)
    _promo_project(root, "betaproj", "Pass timeout to requests get helpers in batch workers jobs", beta_rule)
    return root


@pytest.fixture()
def isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("MYCELIUM_KNOWLEDGE_DIR", raising=False)
    monkeypatch.delenv("MYCELIUM_GLOBAL_KNOWLEDGE_DIR", raising=False)
    monkeypatch.delenv("MYCELIUM_FEDERATED_RECALL", raising=False)
    monkeypatch.delenv("MYCELIUM_GLOBAL_RECALL", raising=False)
    return home


@pytest.mark.parametrize(
    "path",
    [
        "/mnt/clinic/cohort_unpublished/mrn_visits.csv",
        "~/cohort/mrn_visits.csv",
        r"C:\cohort\mrn_visits.csv",
    ],
)
def test_cross_project_promotion_refuses_absolute_paths(tmp_path: Path, isolated_home: Path, path: str) -> None:
    rule = f"Always pass `timeout=15` to `requests.get` when reading {path} so stalled sockets cannot hang batch workers."
    beta = f"Set `timeout=15` on every `requests.get` call for {path}; a dead server otherwise blocks the scraper."
    root = _two_sibling_lab(tmp_path, alpha_rule=rule, beta_rule=beta)
    gdir = tmp_path / "global"
    gdir.mkdir()
    res = fr.apply_promotions(
        root / "alphaproj", global_dir=gdir, siblings_root=root, include_cross_project=True, confirm=True
    )
    written = "".join(p.read_text(encoding="utf-8") for p in gdir.glob("*.md"))
    assert "mrn_visits" not in written
    assert res["promoted"] == []
    assert [r["reason"] for r in res["skipped_private"]] == ["absolute_path"]


def test_cross_project_promotion_writes_counts_not_project_names(tmp_path: Path, isolated_home: Path) -> None:
    root = _two_sibling_lab(tmp_path)
    gdir = tmp_path / "global"
    gdir.mkdir()
    res = fr.apply_promotions(
        root / "alphaproj", global_dir=gdir, siblings_root=root, include_cross_project=True, confirm=True
    )
    assert len(res["promoted"]) == 1  # positive control: the clean cluster is promoted
    written = "".join(p.read_text(encoding="utf-8") for p in gdir.glob("*.md"))
    assert "alphaproj" not in written and "betaproj" not in written
    assert "2 projects" in written


def test_cross_project_promotion_refuses_text_naming_a_sibling(tmp_path: Path, isolated_home: Path) -> None:
    rule = "Always pass `timeout=15` to `requests.get` in betaproj loaders so stalled sockets cannot hang batch workers."
    beta = "Set `timeout=15` on every `requests.get` call in alphaproj; a dead server otherwise blocks the scraper."
    root = _two_sibling_lab(tmp_path, alpha_rule=rule, beta_rule=beta)
    gdir = tmp_path / "global"
    gdir.mkdir()
    res = fr.apply_promotions(
        root / "alphaproj", global_dir=gdir, siblings_root=root, include_cross_project=True, confirm=True
    )
    written = "".join(p.read_text(encoding="utf-8") for p in gdir.glob("*.md"))
    assert "betaproj" not in written and "alphaproj" not in written
    assert res["promoted"] == []
    assert [s["reason"] for s in res["skipped_private"]] == ["names_a_project"]


def _credited_local_repo(tmp_path: Path, rule: str) -> Path:
    repo = tmp_path / "clinicstudy"
    (repo / ".living").mkdir(parents=True)
    (repo / ".mycelium").mkdir()
    (repo / ".living" / "learnings.md").write_text("# Learnings\n\n" + _promo_learning(_PROMO_TITLE, rule), encoding="utf-8")
    (repo / ".living" / "decisions.md").write_text("# Decisions\n", encoding="utf-8")
    (t,) = [e for e in mi.parse_living_entries(repo / ".living") if e["source_file"] == "learnings"]
    (repo / ".mycelium" / "recall-ledger.json").write_text(
        json.dumps({"schema_version": "3", "entries": {t["canonical_key"]: {
            "canonical_key": t["canonical_key"], "tier": "local", "entry_id": t["entry_id"], "title": t["title"],
            "verified_crash_resolved": 2, "post_injection_error": 0, "quarantined": False}}}),
        encoding="utf-8",
    )
    return repo


def test_local_promotion_omits_project_name_and_refuses_paths(tmp_path: Path, isolated_home: Path) -> None:
    gdir = tmp_path / "global"
    gdir.mkdir()
    clean = _credited_local_repo(tmp_path / "a", _PROMO_RULE)
    assert len(fr.apply_promotions(clean, global_dir=gdir, confirm=True)["promoted"]) == 1
    written = "".join(p.read_text(encoding="utf-8") for p in gdir.glob("*.md"))
    assert "clinicstudy" not in written

    gdir2 = tmp_path / "global2"
    gdir2.mkdir()
    leaky = _credited_local_repo(
        tmp_path / "b", "Always pass `timeout=15` to `requests.get` for /srv/clinic/mrn/visits.csv downloads in batch workers."
    )
    res = fr.apply_promotions(leaky, global_dir=gdir2, confirm=True)
    assert res["promoted"] == []
    assert [r["reason"] for r in res["skipped_private"]] == ["absolute_path"]
    assert "visits.csv" not in "".join(p.read_text(encoding="utf-8") for p in gdir2.glob("*.md"))


def test_absolute_path_detector_pairs() -> None:
    for text in (
        "/mnt/a/b.csv", "~/x/y", "~bob/x", r"C:\x\y", "C:/x", r"\\host\share\x", "(/var/lib/x)",
        "/Users/bob/x", "/home/bob/x", "/Volumes/lab/x", "/data/cohort/x.csv", "/tmp",
    ):
        assert fr._has_absolute_path(text), text
    for text in (
        "and/or", "src/model/fit.py", "https://example.org/a/b", "./rel/x", "s/a/b/", "TCP/IP",
        # the allowlist (device files, one executable under a bin dir) and a ratio
        "send stderr to /dev/null", "#!/usr/bin/env python3", "~5/10 runs flaked",
        "/usr/local/bin/python3", "/bin/sh -c", "pipe to /dev/stdout", "2>/dev/stderr",
        "/dev/tty", "/usr/bin/git", "run `/usr/local/bin/Rscript`", "end with /dev/null.",
    ):
        assert not fr._has_absolute_path(text), text


@pytest.mark.parametrize(
    "text",
    [
        "file:///tmp/x.csv",
        "see <file:///tmp/customer/cohort.csv>",
        "file://localhost/srv/x.csv",
        "smb://server/share/cohort.csv",
        "/proc/self/root/tmp/x.csv",
        "/proc/self/status",
        "/sys/x",
        "/sys/fs/cgroup",
        "/tmp/x",
        "/usr/bin/../../home/u/x",
        "/usr/bin/x/y",
        "path:/srv/a/b",
        "'/opt/lab/x'",
        "//server/share/x",
    ],
)
def test_strict_allowlist_refuses_every_other_path(text: str) -> None:
    assert fr._has_absolute_path(text), text


@pytest.mark.parametrize(
    "text",
    [
        # a whole http URL was blanked, so a path in its query reached the store
        "http://localhost:8000/preview?path=/mnt/clinic/visits.csv",
        "https://docs.example.org/view?file=/mnt/clinic/visits.csv",
        "https://docs.example.org/view?file=%2Fmnt%2Fclinic%2Fvisits.csv",
        "https://docs.example.org/view#/mnt/clinic/visits.csv",
        # a single segment is a path (a dataset bind-mounted at a container's root)
        "/cohort.csv",
        "load `/cohort.csv` first",
        "(/visits.db)",
        "key=/cohort.csv",
        "~",
        "~bob",
        "C:\\cohort.csv",
        # every URL that is not a public-looking http(s) web address
        "s3://bucket/key",
        "gs://bucket/key",
        "ftp://ftp.example.org/x",
        "file:/tmp/x.csv",
        "https://10.0.0.5/x",
        "http://[::1]/x",
        "http://localhost/x",
        "http://intranet/x",
        "http://lims.lab.local/x",
        "https://wiki.corp/x",
        "http://nas.home/x",
        "http://db.internal/x",
        "http://printer.lan/x",
        "https://user:pw@example.org/x",
    ],
)
def test_refuse_by_default_tokens(text: str) -> None:
    assert fr._has_absolute_path(text), text


@pytest.mark.parametrize(
    "text",
    [
        "https://docs.python.org/3/library/os.html",
        "see https://docs.python.org/3/library/os.html.",
        "[docs](https://docs.python.org/3/library/os.html)",
        "https://example.org/search?q=pandas+merge#top",
        "/dev/null",
        "and/or", "dose in mg/kg", "5/10 runs", "~5 runs", "mean ± sd / n", "a/b testing",
    ],
)
def test_refuse_by_default_keeps_web_links_devices_and_prose(text: str) -> None:
    assert not fr._has_absolute_path(text), text


def test_private_path_in_a_web_url_query_is_refused_and_reported(tmp_path: Path, isolated_home: Path) -> None:
    gdir = tmp_path / "global"
    gdir.mkdir()
    repo = _credited_local_repo(
        tmp_path,
        "Always pass `timeout=15` to `requests.get` when previewing "
        "http://localhost:8000/preview?path=/mnt/clinic/visits.csv in batch workers.",
    )
    res = fr.apply_promotions(repo, global_dir=gdir, confirm=True)
    assert res["promoted"] == []
    assert [r["reason"] for r in res["skipped_private"]] == ["absolute_path"]
    assert "visits.csv" not in "".join(p.read_text(encoding="utf-8") for p in gdir.glob("*.md"))


@pytest.mark.parametrize("path", ["file:///tmp/customer/cohort.csv", "/proc/self/root/tmp/customer/cohort.csv"])
def test_url_and_proc_root_paths_are_refused_and_reported(tmp_path: Path, isolated_home: Path, path: str) -> None:
    gdir = tmp_path / "global"
    gdir.mkdir()
    repo = _credited_local_repo(
        tmp_path, f"Always pass `timeout=15` to `requests.get` before writing {path} in batch workers."
    )
    res = fr.apply_promotions(repo, global_dir=gdir, confirm=True)
    assert res["promoted"] == []
    assert [r["reason"] for r in res["skipped_private"]] == ["absolute_path"]
    assert "cohort.csv" not in "".join(p.read_text(encoding="utf-8") for p in gdir.glob("*.md"))


def test_user_writable_and_data_locations_are_not_exempt() -> None:
    """Only device files and executables are exempt: /tmp, /var and /etc can hold
    anyone's data."""
    for text in (
        "/tmp/customer/cohort.csv", "/tmp/x.lock", "/etc/hosts", "/var/lib/clinic/visits.db",
        "/dev/shm/cohort.csv", "/proc/1234/environ", "/usr/bin/data/cohort.csv", "/usr/share/lab/x.csv",
    ):
        assert fr._has_absolute_path(text), text


def test_tmp_data_path_is_refused_and_reported(tmp_path: Path, isolated_home: Path) -> None:
    gdir = tmp_path / "global"
    gdir.mkdir()
    repo = _credited_local_repo(
        tmp_path, "Always pass `timeout=15` to `requests.get` before writing /tmp/customer/cohort.csv in batch workers."
    )
    res = fr.apply_promotions(repo, global_dir=gdir, confirm=True)
    assert res["promoted"] == []
    assert [r["reason"] for r in res["skipped_private"]] == ["absolute_path"]
    assert "cohort.csv" not in "".join(p.read_text(encoding="utf-8") for p in gdir.glob("*.md"))


def test_generic_system_path_learning_is_still_promoted(tmp_path: Path, isolated_home: Path) -> None:
    gdir = tmp_path / "global"
    gdir.mkdir()
    repo = _credited_local_repo(
        tmp_path, "Always pass `timeout=15` to `requests.get` and send its stderr to /dev/null in batch workers."
    )
    res = fr.apply_promotions(repo, global_dir=gdir, confirm=True)
    assert len(res["promoted"]) == 1 and res["skipped_private"] == []


def test_cross_project_cluster_uses_a_clean_wording_when_one_has_a_path(tmp_path: Path, isolated_home: Path) -> None:
    rule = "Always pass `timeout=15` to `requests.get` when reading /mnt/clinic/mrn_visits.csv so stalled sockets cannot hang batch workers."
    root = _two_sibling_lab(tmp_path, alpha_rule=rule)
    (root / "gammaproj" / ".living").mkdir(parents=True)
    (root / "gammaproj" / ".living" / "learnings.md").write_text(
        "# Learnings\n\n" + _promo_learning(
            "Pass timeout to requests get helpers in batch workers scripts",
            "Give `requests.get` a `timeout=15` so a hung server cannot stall the workers.",
        ),
        encoding="utf-8",
    )
    gdir = tmp_path / "global"
    gdir.mkdir()
    scan = fr.scan_promotion_candidates(root / "alphaproj", siblings_root=root, global_dir=gdir)
    (cand,) = scan["cross_project_candidates"]
    assert "mrn_visits" not in cand["rule_summary"]
    assert cand["project_count"] == 3


def _umbrella_lab(tmp_path: Path) -> Path:
    root = _two_sibling_lab(tmp_path)
    (root / ".living").mkdir()
    (root / ".living" / "learnings.md").write_text("# Learnings\n", encoding="utf-8")
    (root / ".living" / "decisions.md").write_text("# Decisions\n", encoding="utf-8")
    return root


def test_sibling_scan_needs_federation_opt_in(
    tmp_path: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _umbrella_lab(tmp_path)
    gdir = tmp_path / "global"
    gdir.mkdir()
    off = fr.scan_promotion_candidates(root / "alphaproj", global_dir=gdir)
    assert off["cross_project_candidates"] == []

    explicit = fr.scan_promotion_candidates(root / "alphaproj", siblings_root=root, global_dir=gdir)
    assert len(explicit["cross_project_candidates"]) == 1

    monkeypatch.setenv("MYCELIUM_FEDERATED_RECALL", "1")
    on = fr.scan_promotion_candidates(root / "alphaproj", global_dir=gdir)
    assert len(on["cross_project_candidates"]) == 1


def _git(*args: str, cwd: Path | None = None, home: Path) -> None:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(HOME=str(home), GIT_CONFIG_NOSYSTEM="1",
               GIT_AUTHOR_NAME="T", GIT_AUTHOR_EMAIL="t@example.invalid",
               GIT_COMMITTER_NAME="T", GIT_COMMITTER_EMAIL="t@example.invalid")
    subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True)


def _living_at(path: Path) -> None:
    (path / ".living").mkdir(parents=True, exist_ok=True)
    (path / ".living" / "learnings.md").write_text("# Learnings\n", encoding="utf-8")


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_worktree_does_not_read_its_own_main_checkout_as_parent(tmp_path: Path, isolated_home: Path) -> None:
    proj = tmp_path / "proj"
    proj.mkdir()
    _git("init", "-q", "-b", "main", str(proj), home=isolated_home)
    _living_at(proj)
    (proj / ".gitignore").write_text(".claude/\n", encoding="utf-8")
    _git("add", "-A", cwd=proj, home=isolated_home)
    _git("commit", "-q", "-m", "init", cwd=proj, home=isolated_home)
    wt = proj / ".claude" / "worktrees" / "feat"
    _git("worktree", "add", "-q", "-b", "feat", str(wt), cwd=proj, home=isolated_home)
    assert (wt / ".git").is_file()
    assert fr.find_parent_living_dirs(wt) == []


def test_worktree_in_an_umbrella_still_sees_the_umbrella(tmp_path: Path, isolated_home: Path) -> None:
    """Skipping its own main checkout must not use up the walk: the worktree sees
    the same parents as the main checkout."""
    umbrella = tmp_path / "umbrella"
    _living_at(umbrella)
    proj = umbrella / "projA"
    _living_at(proj)
    wt = proj / ".claude" / "worktrees" / "feat"
    _living_at(wt)
    assert fr.find_parent_living_dirs(proj) == [umbrella / ".living"]
    assert fr.find_parent_living_dirs(wt) == [umbrella / ".living"]


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_git_worktree_in_an_umbrella_still_sees_the_umbrella(tmp_path: Path, isolated_home: Path) -> None:
    umbrella = tmp_path / "umbrella"
    _living_at(umbrella)
    proj = umbrella / "projA"
    proj.mkdir()
    _git("init", "-q", "-b", "main", str(proj), home=isolated_home)
    _living_at(proj)
    (proj / ".gitignore").write_text("wt/\n", encoding="utf-8")
    _git("add", "-A", cwd=proj, home=isolated_home)
    _git("commit", "-q", "-m", "init", cwd=proj, home=isolated_home)
    wt = proj / "wt" / "a" / "feat"
    _git("worktree", "add", "-q", "-b", "feat", str(wt), cwd=proj, home=isolated_home)
    assert fr.find_parent_living_dirs(wt) == [umbrella / ".living"]


def test_claude_worktree_layout_without_git_metadata_is_not_a_parent(tmp_path: Path, isolated_home: Path) -> None:
    proj = tmp_path / "proj"
    _living_at(proj)
    wt = proj / ".claude" / "worktrees" / "feat"
    _living_at(wt)
    assert fr.find_parent_living_dirs(wt) == []


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_positive_control_nested_clone_in_meta_project_keeps_its_parent(tmp_path: Path, isolated_home: Path) -> None:
    meta = tmp_path / "meta"
    meta.mkdir()
    _git("init", "-q", "-b", "main", str(meta), home=isolated_home)
    _living_at(meta)
    child = meta / "child"
    child.mkdir()
    _git("init", "-q", "-b", "main", str(child), home=isolated_home)
    _living_at(child)
    assert fr.find_parent_living_dirs(child) == [(meta / ".living")]


def test_promotion_honours_knowledge_dir_env_when_absent(
    tmp_path: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _credited_local_repo(tmp_path, _PROMO_RULE)
    kdir = tmp_path / "custom-knowledge"
    monkeypatch.setenv("MYCELIUM_KNOWLEDGE_DIR", str(kdir))
    res = fr.apply_promotions(repo, confirm=True)
    assert len(res["promoted"]) == 1
    assert list(kdir.glob("*.md"))
    assert not (isolated_home / ".mycelium").exists()


def test_promotion_refuses_a_knowledge_dir_that_is_not_a_directory(
    tmp_path: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _credited_local_repo(tmp_path, _PROMO_RULE)
    kfile = tmp_path / "not-a-dir"
    kfile.write_text("x", encoding="utf-8")
    monkeypatch.setenv("MYCELIUM_KNOWLEDGE_DIR", str(kfile))
    res = fr.apply_promotions(repo, confirm=True)
    assert res["ok"] is False and res["reason"] == "global_dir_unavailable"
    assert not (isolated_home / ".mycelium").exists()


def test_global_writes_disabled_hint_says_to_ask_the_user(isolated_home: Path, tmp_path: Path) -> None:
    res = fr.apply_promotions(tmp_path)
    assert res["reason"] == "global_writes_disabled"
    assert "ask the user" in res["hint"].lower() and "explicitly" in res["hint"]
    tri = fr.triage_global_knowledge(tmp_path, apply=True)
    assert tri["reason"] == "global_writes_disabled" and tri["hint"] == res["hint"]


# --- The shell hooks name the same global store as the Python tools -------------------

_HOOKS = Path(__file__).resolve().parent.parent / "hooks"


def _shell_knowledge_dir(home: Path, env: dict[str, str]) -> str:
    base = {k: v for k, v in os.environ.items() if not k.startswith("MYCELIUM_")}
    base.update(HOME=str(home), **env)
    out = subprocess.run(
        ["bash", "-c", 'source "$1"; mycelium_knowledge_dir', "x", str(_HOOKS / "mycelium-hook-lib.sh")],
        env=base, capture_output=True, text=True, check=True,
    )
    return out.stdout.strip()


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({}, "{home}/.mycelium/knowledge"),
        ({"MYCELIUM_KNOWLEDGE_DIR": "/k/plain"}, "/k/plain"),
        ({"MYCELIUM_GLOBAL_KNOWLEDGE_DIR": "/k/global", "MYCELIUM_KNOWLEDGE_DIR": "/k/plain"}, "/k/global"),
        ({"MYCELIUM_GLOBAL_KNOWLEDGE_DIR": "  ", "MYCELIUM_KNOWLEDGE_DIR": "/k/plain"}, "/k/plain"),
    ],
)
def test_shell_knowledge_dir_follows_python_precedence(
    tmp_path: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch, env: dict, expected: str
) -> None:
    expected = expected.format(home=isolated_home)
    assert _shell_knowledge_dir(isolated_home, env) == expected
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    assert str(fr.global_knowledge_dir_candidate()) == expected


def test_post_action_directive_names_the_configured_store(tmp_path: Path, isolated_home: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git("init", "-q", str(repo), home=isolated_home)
    for name in ("learnings.md", "decisions.md", "conventions.md"):
        _living_at(repo)
        (repo / ".living" / name).write_text(f"# {name}\n", encoding="utf-8")
    (repo / "analysis.py").write_text("print('ok')\n", encoding="utf-8")
    kdir = tmp_path / "custom-knowledge"
    env = {k: v for k, v in os.environ.items() if not k.startswith("MYCELIUM_")}
    env.update(HOME=str(isolated_home), MYCELIUM_HOOK_HOST="codex", MYCELIUM_KNOWLEDGE_DIR=str(kdir))
    payload = {"cwd": str(repo), "tool_name": "Bash", "tool_input": {"command": "python analysis.py"}, "turn_id": "t1"}
    result = subprocess.run(
        [str(_HOOKS / "mycelium-post-action.sh")], cwd=repo, input=json.dumps(payload),
        text=True, capture_output=True, env=env, check=False,
    )
    assert result.returncode == 0, result.stderr
    context = json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]
    assert "Knowledge promotion:" in context
    assert f"{kdir}/{{domain}}.md" in context
    assert "~/.mycelium/knowledge" not in context
