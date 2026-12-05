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
    args.update({k.replace("_", "-"): v for k, v in fields.items()})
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


# The directives that tell agents to write the global store.
def _global_store_directives() -> dict[str, str]:
    post = (HOOKS / "mycelium-post-action.sh").read_text(encoding="utf-8")
    health = (HOOKS / "mycelium-health.sh").read_text(encoding="utf-8")
    # Step 4 names the writer; its KNOWLEDGE PROMOTION part runs its global subcommand.
    promotion = re.search(r"4\. LEARNINGS:.*?\\n5\. DECISIONS", post)
    audit = re.search(r"KNOWLEDGE AUDIT DUE .*?\(2\) STALENESS", health)
    skill = SKILL.read_text(encoding="utf-8")
    crystallize = re.search(r"5\. \*\*Promote transferable knowledge\*\*.*?\n6\. ", skill, re.S)
    assert promotion and audit and crystallize
    return {"post-action": promotion.group(0), "health": audit.group(0), "SKILL.md": crystallize.group(0)}


def _writer_vars() -> set[str]:
    """Shell variables the hooks set to the record_living_entry.py path."""
    found: set[str] = set()
    for hook in HOOKS.glob("*.sh"):
        found |= set(re.findall(r"^\s*(\w+)=\$\(.*record_living_entry\.py", hook.read_text(encoding="utf-8"), re.M))
    return found


@pytest.mark.parametrize("where", ["post-action", "health", "SKILL.md"])
def test_global_directives_use_the_checked_writer(where: str) -> None:
    text = _global_store_directives()[where]
    names_writer = "record_living_entry.py" in text or any(f"${{{v}}}" in text for v in _writer_vars())
    assert names_writer and " global " in text, where
    assert ">>" not in text, where
    assert "cite source project" not in text, where


def test_no_hook_appends_raw_text_to_the_global_store() -> None:
    raw_append = re.compile(r">>\s*[\"']?\$\{?KNOWLEDGE_(?:DIR|TARGET)|printf >> (?:to the matching global|the entry)")
    for hook in sorted(HOOKS.glob("*.sh")):
        assert not raw_append.search(hook.read_text(encoding="utf-8")), hook.name


def test_skill_names_the_living_entry_writer() -> None:
    skill = SKILL.read_text(encoding="utf-8")
    for kind in ("learning", "decision", "finding"):
        assert re.search(rf"record_living_entry\.py[^\n]*\b{kind}\b", skill), kind
