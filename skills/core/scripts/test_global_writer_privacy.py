"""Agent-written global entries pass the same privacy filter as promotion.

`record_living_entry.py global` is what agents are told to use for the shared
store at `~/.mycelium/knowledge`. It must refuse text that names a filesystem
path, a non-public URL or the current project, and the hook directives must
send agents to it rather than to a raw `>>` append.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import record_living_entry as rle  # noqa: E402

HOOKS = _SCRIPT_DIR.parent / "hooks"
SKILL = _SCRIPT_DIR.parent / "SKILL.md"


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("MYCELIUM_KNOWLEDGE_DIR", str(tmp_path / "home" / ".mycelium" / "knowledge"))
    monkeypatch.delenv("MYCELIUM_GLOBAL_KNOWLEDGE_DIR", raising=False)


def _run_global(monkeypatch: pytest.MonkeyPatch, cwd: Path, gdir: Path, **fields: str) -> int:
    args = {
        "domain": "python-patterns",
        "title": "Pass a timeout to every HTTP call",
        "what": "requests.get without a timeout can hang a batch worker forever.",
        "evidence": "A batch job stalled overnight on one slow host.",
        "when-useful": "Writing code that calls remote HTTP services.",
    }
    args.update({k.replace("_", "-"): v for k, v in fields.items()})  # e.g. source_root -> --source-root
    argv = ["record_living_entry.py", "global", "--global-dir", str(gdir)]
    for key, value in args.items():
        argv += [f"--{key}", value]
    monkeypatch.chdir(cwd)
    monkeypatch.setattr(sys, "argv", argv)
    try:
        rle.main()
    except SystemExit as exc:
        return int(exc.code or 0)
    return 0


def _project(tmp_path: Path, name: str = "cellatlas-pilot") -> Path:
    repo = tmp_path / name
    (repo / ".living").mkdir(parents=True)
    return repo


def _store_text(gdir: Path) -> str:
    return "".join(p.read_text(encoding="utf-8") for p in gdir.glob("*.md")) if gdir.is_dir() else ""


def test_clean_global_entry_is_written(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gdir = tmp_path / "global"
    assert _run_global(monkeypatch, _project(tmp_path), gdir) == 0
    assert "Pass a timeout to every HTTP call" in _store_text(gdir)


@pytest.mark.parametrize(
    "field, value",
    [
        ("what", "requests.get on /mnt/clinic/visits.csv mirrors can hang forever."),
        ("evidence", "Seen while loading http://localhost:8000/preview?path=/srv/x.csv"),
        ("when_useful", "Reading s3://lab-bucket/cohort exports."),
        ("title", "Timeouts for ~/data downloads"),
    ],
)
def test_path_or_private_url_is_refused_without_writing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], field: str, value: str
) -> None:
    gdir = tmp_path / "global"
    code = _run_global(monkeypatch, _project(tmp_path), gdir, **{field: value})
    assert code != 0
    err = capsys.readouterr().err
    assert "global store" in err and "path" in err
    assert _store_text(gdir) == ""


def test_naming_the_current_project_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    gdir = tmp_path / "global"
    repo = _project(tmp_path)
    code = _run_global(monkeypatch, repo / ".living", gdir, evidence="Seen in cellatlas-pilot batch jobs.")
    assert code != 0
    assert "project" in capsys.readouterr().err
    assert _store_text(gdir) == ""


def test_naming_the_main_checkout_from_a_worktree_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gdir = tmp_path / "global"
    main = _project(tmp_path)
    worktree = main / ".claude" / "worktrees" / "feature-x"
    (worktree / ".living").mkdir(parents=True)
    code = _run_global(monkeypatch, worktree, gdir, evidence="Seen in cellatlas-pilot batch jobs.")
    assert code != 0
    assert _store_text(gdir) == ""


# The audit backfill runs from a parent checkout but promotes a child's learning.
def _umbrella(tmp_path: Path) -> tuple[Path, Path]:
    parent = _project(tmp_path, "lab-umbrella")
    child = parent / "clinic-cohort-study"
    (child / ".living").mkdir(parents=True)
    return parent, child


def test_source_root_project_name_is_refused_from_a_parent_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    gdir = tmp_path / "global"
    parent, child = _umbrella(tmp_path)
    title = "Timeouts in clinic-cohort-study loaders"
    code = _run_global(monkeypatch, parent, gdir, title=title, source_root=str(child))
    assert code != 0
    assert "names_a_project" in capsys.readouterr().err
    assert _store_text(gdir) == ""


def test_source_root_still_checks_the_cwd_projects(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gdir = tmp_path / "global"
    parent, child = _umbrella(tmp_path)
    other = _project(tmp_path, "unrelated-place")
    code = _run_global(monkeypatch, parent, gdir, evidence="Seen in lab-umbrella jobs.", source_root=str(other))
    assert code != 0
    assert _store_text(gdir) == ""


def test_clean_entry_with_a_source_root_is_written(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gdir = tmp_path / "global"
    parent, child = _umbrella(tmp_path)
    assert _run_global(monkeypatch, parent, gdir, source_root=str(child)) == 0
    assert "Pass a timeout to every HTTP call" in _store_text(gdir)


@pytest.mark.parametrize("kind", ["missing", "file"])
def test_source_root_must_be_a_real_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], kind: str
) -> None:
    gdir = tmp_path / "global"
    parent, _child = _umbrella(tmp_path)
    bad = tmp_path / "nowhere"
    if kind == "file":
        bad.write_text("x", encoding="utf-8")
    code = _run_global(monkeypatch, parent, gdir, source_root=str(bad))
    assert code != 0
    assert "--source-root must be an existing directory" in capsys.readouterr().err
    assert _store_text(gdir) == ""


def test_session_start_no_longer_asks_the_agent_to_write_the_store() -> None:
    # The daily audit lists candidates in code and points at the crystallize
    # mode (whose writer passes the checks above); SessionStart's own text
    # carries no write command for the global store.
    health = (HOOKS / "mycelium-health.sh").read_text(encoding="utf-8")
    assert "record_living_entry" not in health
    assert "knowledge_audit.py" in health


def test_private_text_reason_is_public() -> None:
    import federated_recall as fr

    assert fr.private_text_reason("see /mnt/x.csv", []) == "absolute_path"
    assert fr.private_text_reason("seen in cellatlas-pilot", ["cellatlas-pilot"]) == "names_a_project"
    assert fr.private_text_reason("pass a timeout", ["cellatlas-pilot"]) == ""


# The directives that tell agents to write the global store.
def _global_store_directives() -> dict[str, str]:
    post = (HOOKS / "mycelium-post-action.sh").read_text(encoding="utf-8")
    # The writer paragraph names the script; the knowledge promotion paragraph
    # runs its global subcommand.
    promotion = re.search(r"Writer: python3 .*?If no domain fits", post)
    skill = SKILL.read_text(encoding="utf-8")
    crystallize = re.search(r"5\. \*\*Promote transferable knowledge\*\*.*?\n6\. ", skill, re.S)
    assert promotion and crystallize
    return {"post-action": promotion.group(0), "SKILL.md": crystallize.group(0)}


def _writer_vars() -> set[str]:
    """Shell variables the hooks set to the record_living_entry.py path."""
    found: set[str] = set()
    for hook in HOOKS.glob("*.sh"):
        found |= set(re.findall(r"^\s*(\w+)=\$\(.*record_living_entry\.py", hook.read_text(encoding="utf-8"), re.M))
    return found


@pytest.mark.parametrize("where", ["post-action", "SKILL.md"])
def test_global_directives_use_the_checked_writer(where: str) -> None:
    text = _global_store_directives()[where]
    names_writer = (
        "record_living_entry.py" in text
        or ".mycelium/helper.py record_living_entry" in text
        or any(f"${{{v}}}" in text for v in _writer_vars())
    )
    assert names_writer and re.search(r"\bglobal\b", text), where
    assert ">>" not in text, where
    assert "cite source project" not in text, where


def test_no_hook_appends_raw_text_to_the_global_store() -> None:
    raw_append = re.compile(r">>\s*[\"']?\$\{?KNOWLEDGE_(?:DIR|TARGET)|printf >> (?:to the matching global|the entry)")
    for hook in sorted(HOOKS.glob("*.sh")):
        assert not raw_append.search(hook.read_text(encoding="utf-8")), hook.name


def test_skill_names_the_living_entry_writer() -> None:
    skill = SKILL.read_text(encoding="utf-8")
    for kind in ("learning", "decision", "finding"):
        assert re.search(rf"record_living_entry(?:\.py)?[^\n]*\b{kind}\b", skill), kind
