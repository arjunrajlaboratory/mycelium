"""Regression tests for wrapper argv verification in lineage_index (Risk Family B).

When ``extract_data_lineage_event.py::build_step`` builds a ``step`` object for
a shell-wrapper invocation (``./run.sh --dry``, ``bash analysis/ef/run.sh --dry``,
``analysis/ef/run.sh --single-item``), it sets ``step["script_args"] = []`` for
``kind == "runner"`` and records the wrapper's actual arguments in ``step["argv"]``.

``lineage_index._event_ref`` and ``Index._event_wrapper_ran_tool`` must always
preserve and reconcile ``step["argv"]`` against ``step["script_args"]``, and
fail closed on unsafe, redacted, unrecognized, disagreeing, partial, truncated,
or malformed step inputs whenever the wrapper forwards ``"$@"``.
"""

from __future__ import annotations

import json
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import export_declared_steps as eds  # noqa: E402
import extract_data_lineage as edl  # noqa: E402
import lineage_index as li  # noqa: E402

from test_lineage_declared_steps import (  # noqa: E402
    EVENT,
    OUT,
    entry,
    repo,
    step as declared_step,
    wrapper_ran,
    write_record,
)
from test_lineage_index import observation, sha, write_manifest, write_store  # noqa: E402

pytestmark = pytest.mark.platform

EXTRACTOR = HERE / "extract_data_lineage_event.py"

DVC_WRAPPER_WITH_ARGV = (
    "#!/usr/bin/env bash\n"
    "set -euo pipefail\n"
    'cd "$(dirname "$0")/../.."\n'
    'dvc repro "$@" analysis/ef/dvc.yaml\n'
)
DVC_WRAPPER_NO_ARGV = (
    "#!/usr/bin/env bash\n"
    "set -euo pipefail\n"
    'cd "$(dirname "$0")/../.."\n'
    "dvc repro analysis/ef/dvc.yaml\n"
)
SMK_WRAPPER_WITH_ARGV = (
    "#!/usr/bin/env bash\n"
    "set -euo pipefail\n"
    'cd "$(dirname "$0")/../.."\n'
    'snakemake "$@" --cores 1 analysis/ef/outputs/clean.csv\n'
)
SMK_WRAPPER_NO_ARGV = (
    "#!/usr/bin/env bash\n"
    "set -euo pipefail\n"
    'cd "$(dirname "$0")/../.."\n'
    "snakemake --cores 1 analysis/ef/outputs/clean.csv\n"
)
SMK_EVENT = "declared:snakemake:ef_prepare:analysis/ef/outputs/clean.csv"


def _seed_dvc_case(repo: Path, wrapper_body: str, step_obj: Any) -> list[dict[str, Any]]:
    (repo / OUT).write_text("G\n", encoding="utf-8")
    write_store(repo, [observation(repo, "c1", created=[(OUT, sha("G\n"))], pre=1, post=2)])
    wrapper_ran(
        repo,
        "c1",
        "analysis/ef/run.sh",
        wrapper_body,
        extra_action={"step": step_obj},
    )
    write_record(repo, [declared_step([], [entry(OUT, "G\n")])])
    return li.query_path(li.load(repo), OUT)["writes"]


def _seed_snakemake_case(repo: Path, wrapper_body: str, step_obj: Any) -> list[dict[str, Any]]:
    smk_step_id = "snakemake:ef_prepare:analysis/ef/outputs/clean.csv"
    (repo / OUT).write_text("G\n", encoding="utf-8")
    write_store(repo, [observation(repo, "c1", created=[(OUT, sha("G\n"))], pre=1, post=2)])
    wrapper_ran(
        repo,
        "c1",
        "analysis/ef/run.sh",
        wrapper_body,
        extra_action={"step": step_obj},
    )
    path = repo / eds.record_path("snakemake", "ef_prepare")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        eds._render(
            "snakemake",
            "ef_prepare",
            [
                {
                    "step_id": smk_step_id,
                    "tool": "snakemake",
                    "step": "ef_prepare",
                    "workflow_file": "Snakefile",
                    "inputs": [],
                    "outputs": [entry(OUT, "G\n", "at-export")],
                }
            ],
        ),
        encoding="utf-8",
    )
    return li.query_path(li.load(repo), OUT)["writes"]


# ---------------------------------------------------------------------------
# DVC "$@" wrapper: real build_step shape (script_args=[] + argv=[...])
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "step_obj",
    [
        # Direct wrapper runs with unsafe / redacted args and empty script_args
        {"argv": ["./run.sh", "--dry"], "script_args": []},
        {"argv": ["analysis/ef/run.sh", "--dry"], "script_args": []},
        {"argv": ["analysis/ef/run.sh", "--single-item"], "script_args": []},
        {"argv": ["./run.sh", "<v>"], "script_args": []},
        {"argv": ["analysis/ef/run.sh", "-n"], "script_args": []},
        {"argv": ["./run.sh", "--queue"], "script_args": []},
        {"argv": ["./run.sh", "--force", "--dry"], "script_args": []},
        # Shell-invoked wrappers with unsafe / redacted args and empty script_args
        {"argv": ["bash", "./run.sh", "--dry"], "script_args": []},
        {"argv": ["/bin/bash", "analysis/ef/run.sh", "--dry"], "script_args": []},
        {"argv": ["sh", "./run.sh", "--dry"], "script_args": []},
        {"argv": ["zsh", "analysis/ef/run.sh", "<v>"], "script_args": []},
        # Unrecognized argv shapes -> unknown -> must fail closed
        {"argv": ["bash", "-e", "./run.sh", "--dry"], "script_args": []},
        {"argv": ["bash", "-x", "./run.sh"], "script_args": []},
        {"argv": ["bash", "--", "./run.sh", "--dry"], "script_args": []},
        {"argv": ["env", "FOO=1", "./run.sh", "--dry"], "script_args": []},
        {"argv": ["env", "FOO=1", "./run.sh", "--force"], "script_args": []},
        {"argv": ["bash", "<v>"], "script_args": []},
        {"argv": ["analysis/ef/run.sh/", "--force"], "script_args": []},
        # Contradictory wrapper paths in argv -> must fail closed (P2-3)
        {"argv": ["bash", "/other/run.sh", "--force"], "script_args": []},
        {"argv": ["/other/run.sh", "--force"], "script_args": []},
        {"argv": ["other/run.sh", "--force"], "script_args": []},
        {"argv": ["../other/run.sh"], "script_args": []},
        {"argv": ["../ef/run.sh", "--force"], "script_args": []},
        {"argv": ["<v>/run.sh", "--force"], "script_args": []},
        {"argv": ["analysis/./ef/run.sh", "--force"], "script_args": []},
        {"argv": ["extra/analysis/ef/run.sh", "--force"], "script_args": []},
        # Incomplete modern runner step missing argv -> must fail closed (P2-1)
        {"executable": "analysis/ef/run.sh", "interpreter": "run.sh", "script_args": []},
        {"executable": "analysis/ef/run.sh", "script_args": []},
        {"interpreter": "run.sh", "script_args": []},
        # Disagreement between script_args and argv -> must fail closed
        {"argv": ["./run.sh", "--dry"], "script_args": ["--force"]},
        {"argv": ["./run.sh", "--force"], "script_args": ["--dry"]},
        {"argv": ["./run.sh"], "script_args": ["--dry"]},
        {"argv": ["./run.sh"], "script_args": ["--force"]},
        # Partial, truncated, or malformed step fields -> must fail closed (P2-2)
        {"argv": ["./run.sh"], "script_args": [], "partial": True, "reason": "unparsed-prefix"},
        {"argv": ["./run.sh"], "script_args": [], "partial": None},
        {"argv": ["./run.sh"], "script_args": [], "partial": False},
        {"argv": ["./run.sh"], "script_args": [], "partial": {}},
        {"argv": ["./run.sh", "--force"], "script_args": [], "truncated": True},
        {"argv": ["./run.sh", "--force"], "script_args": [], "truncated": []},
        {"argv": ["./run.sh", "--force"], "script_args": [], "truncated": False},
        {"argv": ["./run.sh", "--force"], "script_args": [], "truncated": None},
        {"argv": ["./run.sh", "x" * 64 + "\u2026[truncated]"], "script_args": []},
        {"argv": ["./run.sh", {"inline": "sha256:abc"}], "script_args": []},
        {"argv": [], "script_args": []},
        {"argv": None, "script_args": []},
        {"argv": "./run.sh", "script_args": []},
        {"argv": ["./run.sh"], "script_args": None},
        {"argv": ["./run.sh"], "script_args": "bad"},
        {"argv": ["./run.sh"], "script_args": [123]},
        "malformed-step",
    ],
)
def test_dvc_wrapper_argv_rejects_unsafe_unrecognized_disagreeing_or_partial(
    repo: Path, step_obj: Any
) -> None:
    writes = _seed_dvc_case(repo, DVC_WRAPPER_WITH_ARGV, step_obj)
    assert all("declared_steps" not in w for w in writes), f"unexpected join for {step_obj!r}"


@pytest.mark.parametrize(
    "step_obj",
    [
        {"argv": ["./run.sh"], "script_args": []},
        {"argv": ["ef/run.sh", "--force"], "script_args": []},
        {"argv": ["./ef/run.sh", "--force"], "script_args": []},
        {"argv": ["analysis/ef/run.sh"], "script_args": []},
        {"argv": ["./analysis/ef/run.sh", "--force"], "script_args": []},
        {"argv": ["./run.sh", "--force"], "script_args": []},
        {"argv": ["./run.sh", "-f"], "script_args": []},
        {"argv": ["bash", "./run.sh"], "script_args": []},
        {"argv": ["/usr/bin/bash", "analysis/ef/run.sh", "--force"], "script_args": []},
        {"argv": ["sh", "analysis/ef/run.sh", "-q"], "script_args": []},
        {"argv": ["zsh", "./run.sh", "-v"], "script_args": []},
        {"argv": ["./run.sh", "--force"], "script_args": ["--force"]},
        # Legacy/synthetic script_args-only records with no argv key
        {"script_args": []},
        {"script_args": ["--force"]},
    ],
)
def test_dvc_wrapper_argv_allows_verified_safe_invocations(
    repo: Path, step_obj: dict[str, Any]
) -> None:
    writes = _seed_dvc_case(repo, DVC_WRAPPER_WITH_ARGV, step_obj)
    (write,) = writes
    assert [s["event_id"] for s in write["declared_steps"]] == [EVENT]


def test_absolute_and_flag_prefixed_wrapper_paths_verified_strictly(repo: Path) -> None:
    """[P2-3] Absolute paths must resolve to script_rel inside the repo; flag-prefixed
    basenames under a shell (`bash -x.sh`) are rejected while `./-x.sh` is accepted."""
    # Absolute path to same wrapper joins; absolute path to another wrapper in repo does NOT.
    (repo / OUT).write_text("G\n", encoding="utf-8")
    write_store(repo, [observation(repo, "c1", created=[(OUT, sha("G\n"))], pre=1, post=2)])
    write_record(repo, [declared_step([], [entry(OUT, "G\n")])])

    wrapper_ran(
        repo,
        "c1",
        "analysis/ef/run.sh",
        DVC_WRAPPER_WITH_ARGV,
        extra_action={"step": {"argv": ["bash", str(repo / "analysis/other/run.sh"), "--force"], "script_args": []}},
    )
    assert all("declared_steps" not in w for w in li.query_path(li.load(repo), OUT)["writes"])

    wrapper_ran(
        repo,
        "c1",
        "analysis/ef/run.sh",
        DVC_WRAPPER_WITH_ARGV,
        extra_action={"step": {"argv": ["bash", str(repo / "analysis/ef/run.sh"), "--force"], "script_args": []}},
    )
    (write,) = li.query_path(li.load(repo), OUT)["writes"]
    assert [s["event_id"] for s in write["declared_steps"]] == [EVENT]

    # Flag-prefixed script basename `-x.sh`: `bash -x.sh` parses `-x.sh` as options -> reject!
    flag_wrapper = (
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        'dvc repro "$@" analysis/ef/dvc.yaml\n'
    )
    wrapper_ran(
        repo,
        "c1",
        "-x.sh",
        flag_wrapper,
        extra_action={"step": {"argv": ["bash", "-x.sh", "--force"], "script_args": []}},
    )
    assert all("declared_steps" not in w for w in li.query_path(li.load(repo), OUT)["writes"])

    # Explicit `./-x.sh` under bash does NOT start with `-` -> accepted.
    wrapper_ran(
        repo,
        "c1",
        "-x.sh",
        flag_wrapper,
        extra_action={"step": {"argv": ["bash", "./-x.sh", "--force"], "script_args": []}},
    )
    (write2,) = li.query_path(li.load(repo), OUT)["writes"]
    assert [s["event_id"] for s in write2["declared_steps"]] == [EVENT]


# ---------------------------------------------------------------------------
# Snakemake "$@" wrapper: symmetric fail-closed and safe matrix
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "step_obj",
    [
        {"argv": ["./run.sh", "--dry-run"], "script_args": []},
        {"argv": ["./run.sh", "-n"], "script_args": []},
        {"argv": ["./run.sh", "--touch"], "script_args": []},
        {"argv": ["./run.sh", "<v>"], "script_args": []},
        {"argv": ["bash", "./run.sh", "--dry-run"], "script_args": []},
        {"argv": ["bash", "-e", "./run.sh", "--dry-run"], "script_args": []},
        {"argv": ["./run.sh", "--dry-run"], "script_args": ["--force"]},
        {"argv": ["./run.sh"], "script_args": [], "partial": True},
        {"argv": ["./run.sh"], "script_args": [], "truncated": True},
        {"argv": ["./run.sh", {"inline": "sha256:abc"}], "script_args": []},
        {"argv": [], "script_args": []},
    ],
)
def test_snakemake_wrapper_argv_rejects_unsafe_or_unproven(
    repo: Path, step_obj: dict[str, Any]
) -> None:
    writes = _seed_snakemake_case(repo, SMK_WRAPPER_WITH_ARGV, step_obj)
    assert all("declared_steps" not in w for w in writes), f"unexpected join for {step_obj!r}"


@pytest.mark.parametrize(
    "step_obj",
    [
        {"argv": ["./run.sh"], "script_args": []},
        {"argv": ["./run.sh", "--force"], "script_args": []},
        {"argv": ["bash", "./run.sh", "-F"], "script_args": []},
        {"argv": ["./run.sh", "--force"], "script_args": ["--force"]},
        {"script_args": []},
        {"script_args": ["--force"]},
    ],
)
def test_snakemake_wrapper_argv_allows_verified_safe_invocations(
    repo: Path, step_obj: dict[str, Any]
) -> None:
    writes = _seed_snakemake_case(repo, SMK_WRAPPER_WITH_ARGV, step_obj)
    (write,) = writes
    assert [s["event_id"] for s in write["declared_steps"]] == [SMK_EVENT]


# ---------------------------------------------------------------------------
# Wrappers WITHOUT "$@" still join even when script_args is unknown (None)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "step_obj",
    [
        {},
        {"argv": ["./run.sh", "--dry"], "script_args": []},
        {"argv": ["bash", "-e", "./run.sh", "--dry"], "script_args": []},
        {"argv": ["./run.sh"], "script_args": [], "partial": True},
        {"argv": ["./run.sh"], "script_args": [], "truncated": True},
    ],
)
def test_dvc_wrapper_without_argv_pass_still_joins_when_args_unknown(
    repo: Path, step_obj: dict[str, Any]
) -> None:
    dvc_writes = _seed_dvc_case(repo, DVC_WRAPPER_NO_ARGV, step_obj)
    (dvc_write,) = dvc_writes
    assert [s["event_id"] for s in dvc_write["declared_steps"]] == [EVENT]


@pytest.mark.parametrize(
    "step_obj",
    [
        {},
        {"argv": ["./run.sh", "--dry-run"], "script_args": []},
        {"argv": ["bash", "-e", "./run.sh", "--dry-run"], "script_args": []},
        {"argv": ["./run.sh"], "script_args": [], "partial": True},
        {"argv": ["./run.sh"], "script_args": [], "truncated": True},
    ],
)
def test_snakemake_wrapper_without_argv_pass_still_joins_when_args_unknown(
    repo: Path, step_obj: dict[str, Any]
) -> None:
    smk_writes = _seed_snakemake_case(repo, SMK_WRAPPER_NO_ARGV, step_obj)
    (smk_write,) = smk_writes
    assert [s["event_id"] for s in smk_write["declared_steps"]] == [SMK_EVENT]


# ---------------------------------------------------------------------------
# End-to-end with real extract_data_lineage_event.py + real edl.commit_event
# ---------------------------------------------------------------------------


def _run_real_extractor_event(
    repo: Path,
    bash_cmd: str,
    *,
    commit_redacted: bool,
    cwd: Path | None = None,
) -> dict[str, Any]:
    res = subprocess.run(
        [
            sys.executable,
            str(EXTRACTOR),
            "--cwd",
            str(cwd or repo),
            "--ts",
            "2026-12-13T10:00:00Z",
            "--bash-cmd",
            bash_cmd,
            "--bash-exit",
            "0",
            "--repo-root",
            str(repo),
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    recs = [json.loads(line) for line in res.stdout.splitlines() if line.strip()]
    assert len(recs) == 1, f"expected 1 event for {bash_cmd!r}, got {len(recs)}"
    rec = recs[0]
    # Simulate the Pre-hook snapshot merge that attaches observation + pre-run proof
    # while preserving the extractor's real `call_isolation`, `script`, `script_sha256`, and `step`.
    rec["event_id"] = "e-c1"
    rec["host"] = "claude"
    rec["host_session_id"] = "s1"
    rec["repo_root"] = str(repo)
    rec["observation_id"] = "claude:c1"
    rec["script_sha256_origin"] = "pre-run-proven"
    if commit_redacted:
        rec = edl.commit_event(rec)
    return rec


@pytest.mark.parametrize(
    "bash_cmd, should_join",
    [
        ("analysis/ef/run.sh", True),
        ("analysis/ef/run.sh --force", True),
        ("bash analysis/ef/run.sh", True),
        ("bash analysis/ef/run.sh --force", True),
        ("cd analysis/ef && ./run.sh --force", True),
        ("env FOO=1 analysis/ef/run.sh --force", True),
        ("analysis/ef/run.sh --dry", False),
        ("analysis/ef/run.sh --single-item", False),
        ("bash analysis/ef/run.sh --dry", False),
        ("bash -e analysis/ef/run.sh --dry", False),
        ("env FOO=1 analysis/ef/run.sh --dry", False),
    ],
)
@pytest.mark.parametrize("commit_redacted", [False, True])
def test_end_to_end_real_extractor_step_shape(
    repo: Path, bash_cmd: str, should_join: bool, commit_redacted: bool
) -> None:
    """Real `extract_data_lineage_event.py` + `edl.commit_event` output (preserving
    real `call_isolation` and `step`) must enforce wrapper argv verification."""
    (repo / OUT).write_text("G\n", encoding="utf-8")
    (repo / "analysis/ef/run.sh").write_text(DVC_WRAPPER_WITH_ARGV, encoding="utf-8")
    write_store(repo, [observation(repo, "c1", created=[(OUT, sha("G\n"))], pre=1, post=2)])
    write_record(repo, [declared_step([], [entry(OUT, "G\n")])])

    rec = _run_real_extractor_event(repo, bash_cmd, commit_redacted=commit_redacted)
    assert rec.get("call_isolation") == "single-stage"
    write_manifest(repo, "m-c1", actions=[rec])

    writes = li.query_path(li.load(repo), OUT)["writes"]
    if should_join:
        (write,) = writes
        assert [s["event_id"] for s in write["declared_steps"]] == [EVENT]
    else:
        assert all("declared_steps" not in w for w in writes), (
            f"expected fail-closed for cmd={bash_cmd!r} redacted={commit_redacted} step={rec.get('step')!r}"
        )


@pytest.mark.parametrize(
    "wrapper_rel, cmd_kind, should_join",
    [
        ("analysis/my dir/run.sh", "rel_force", True),
        ("analysis/my dir/run.sh", "abs_bash_force", True),
        ("analysis/my dir/run.sh", "rel_dry", False),
        ("analysis/caf\u00e9/run.sh", "rel_force", True),
        ("analysis/caf\u00e9/run.sh", "rel_bash_force", True),
        ("analysis/caf\u00e9/run.sh", "rel_dry", False),
    ],
)
@pytest.mark.parametrize("commit_redacted", [False, True])
def test_committed_paths_with_spaces_and_non_ascii_verify_correctly(
    tmp_path: Path,
    wrapper_rel: str,
    cmd_kind: str,
    should_join: bool,
    commit_redacted: bool,
) -> None:
    """[P2-4] Committed `shlex.quote`-wrapped paths (spaces, non-ASCII, absolute or
    relative, direct or under bash) still join for safe flags and reject `--dry`."""
    root = tmp_path / "my project"
    (root / ".living" / "log" / "data-lineage").mkdir(parents=True)
    (root / ".mycelium").mkdir()
    (root / "analysis/ef/outputs").mkdir(parents=True)
    (root / OUT).write_text("G\n", encoding="utf-8")

    wrapper_path = root / wrapper_rel
    wrapper_path.parent.mkdir(parents=True, exist_ok=True)
    wrapper_path.write_text(DVC_WRAPPER_WITH_ARGV, encoding="utf-8")

    if cmd_kind == "rel_force":
        bash_cmd = f"{shlex.quote(wrapper_rel)} --force"
    elif cmd_kind == "rel_bash_force":
        bash_cmd = f"bash {shlex.quote(wrapper_rel)} --force"
    elif cmd_kind == "abs_bash_force":
        bash_cmd = f"bash {shlex.quote(str(wrapper_path))} --force"
    else:
        bash_cmd = f"{shlex.quote(wrapper_rel)} --dry"

    write_store(root, [observation(root, "c1", created=[(OUT, sha("G\n"))], pre=1, post=2)])
    write_record(root, [declared_step([], [entry(OUT, "G\n")])])
    rec = _run_real_extractor_event(root, bash_cmd, commit_redacted=commit_redacted)
    if commit_redacted:
        # Confirm commit_event actually shlex-quoted the path token in step["argv"].
        path_tok = rec["step"]["argv"][1] if rec["step"]["argv"][0] == "bash" else rec["step"]["argv"][0]
        assert path_tok.startswith("'") and path_tok.endswith("'")
    write_manifest(root, "m-c1", actions=[rec])

    writes = li.query_path(li.load(root), OUT)["writes"]
    if should_join:
        (write,) = writes
        assert [s["event_id"] for s in write["declared_steps"]] == [EVENT]
    else:
        assert all("declared_steps" not in w for w in writes)


def test_truncation_marker_and_real_4096_clip_boundary_mark_partial(repo: Path) -> None:
    """[P3] Directly verify `_event_ref` marks truncation markers as `script_step_partial`,
    and verify the real 4096-char clipping boundary before and after `commit_event`."""
    # 1. Isolated unit check of `_event_ref` truncation-marker guard (without `truncated: True`).
    ref = li._event_ref(
        {"step": {"argv": ["./run.sh", "a" * 32 + "\u2026[truncated]"], "script_args": []}},
        kind="action",
        manifest="m.json",
        session_id="s1",
        ident="e1",
        synthetic=False,
    )
    assert ref.get("script_step_partial") is True
    assert "script_argv" not in ref

    # 2. Real 4096-char clipping boundary via extractor (both raw and commit_event-redacted).
    (repo / OUT).write_text("G\n", encoding="utf-8")
    (repo / "analysis/ef/run.sh").write_text(DVC_WRAPPER_WITH_ARGV, encoding="utf-8")
    write_store(repo, [observation(repo, "c1", created=[(OUT, sha("G\n"))], pre=1, post=2)])
    write_record(repo, [declared_step([], [entry(OUT, "G\n")])])
    long_arg = "x" * 4097
    for commit_redacted in (False, True):
        rec = _run_real_extractor_event(
            repo,
            f"analysis/ef/run.sh {long_arg}",
            commit_redacted=commit_redacted,
        )
        assert rec["step"].get("truncated") is True
        ref_real = li._event_ref(
            rec,
            kind="action",
            manifest="m.json",
            session_id="s1",
            ident="e-c1",
            synthetic=False,
        )
        assert ref_real.get("script_step_partial") is True
        write_manifest(repo, "m-c1", actions=[rec])
        assert all("declared_steps" not in w for w in li.query_path(li.load(repo), OUT)["writes"])


def test_stale_v7_cache_is_invalidated_for_wrapper_argv_verification(repo: Path) -> None:
    """A cached index written by BUILDER_VERSION=7 (which omitted script_argv
    when script_args == []) must be invalidated and rebuilt."""
    assert li.BUILDER_VERSION >= 8
    writes = _seed_dvc_case(
        repo,
        DVC_WRAPPER_WITH_ARGV,
        {"argv": ["./run.sh", "--dry"], "script_args": []},
    )
    assert all("declared_steps" not in w for w in writes)

    # Simulate a stale v7 cache entry where script_argv was dropped.
    state_dir = repo / ".mycelium"
    cache_path = li.cache_file(repo, state_dir)
    assert cache_path.is_file()
    cached = json.loads(cache_path.read_text(encoding="utf-8"))
    cached["builder_version"] = 7
    for src in cached["sources"].values():
        for ev in src.get("contribution", {}).get("events", []):
            ev.pop("script_argv", None)
    cache_path.write_text(json.dumps(cached), encoding="utf-8")

    # Reloading must discard the v7 cache and still reject --dry.
    reloaded = li.load(repo)
    assert all("declared_steps" not in w for w in li.query_path(reloaded, OUT)["writes"])
