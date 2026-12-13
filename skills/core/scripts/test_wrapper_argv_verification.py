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
from test_lineage_index import observation, sha, write_store  # noqa: E402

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
        {"argv": ["bash", "<v>"], "script_args": []},
        {"argv": ["analysis/ef/run.sh/", "--force"], "script_args": []},
        # Disagreement between script_args and argv -> must fail closed
        {"argv": ["./run.sh", "--dry"], "script_args": ["--force"]},
        {"argv": ["./run.sh", "--force"], "script_args": ["--dry"]},
        {"argv": ["./run.sh"], "script_args": ["--dry"]},
        {"argv": ["./run.sh"], "script_args": ["--force"]},
        # Partial, truncated, or malformed step fields -> must fail closed
        {"argv": ["./run.sh"], "script_args": [], "partial": True, "reason": "unparsed-prefix"},
        {"argv": ["./run.sh", "--force"], "script_args": [], "truncated": True},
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
        {"argv": ["analysis/ef/run.sh"], "script_args": []},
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
# End-to-end with real extract_data_lineage_event.py + _commit_step redaction
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bash_cmd, should_join",
    [
        ("analysis/ef/run.sh", True),
        ("analysis/ef/run.sh --force", True),
        ("bash analysis/ef/run.sh", True),
        ("bash analysis/ef/run.sh --force", True),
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
    """Real `extract_data_lineage_event.py` step output (both raw and
    allowlist-v1 commit-redacted) must enforce wrapper argv verification."""
    run_sh = repo / "analysis/ef/run.sh"
    run_sh.write_text(DVC_WRAPPER_WITH_ARGV, encoding="utf-8")
    res = subprocess.run(
        [
            sys.executable,
            str(EXTRACTOR),
            "--cwd",
            str(repo),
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
    assert len(recs) == 1
    step_obj = recs[0]["step"]
    if commit_redacted:
        step_obj = edl._commit_step(step_obj, {str(run_sh), "analysis/ef/run.sh"})

    writes = _seed_dvc_case(repo, DVC_WRAPPER_WITH_ARGV, step_obj)
    if should_join:
        (write,) = writes
        assert [s["event_id"] for s in write["declared_steps"]] == [EVENT]
    else:
        assert all("declared_steps" not in w for w in writes), (
            f"expected fail-closed for cmd={bash_cmd!r} redacted={commit_redacted} step={step_obj!r}"
        )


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
