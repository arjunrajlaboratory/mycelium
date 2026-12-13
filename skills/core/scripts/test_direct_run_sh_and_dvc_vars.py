"""Regression tests for expanding direct shell-script invocations (`$D/run.sh`,
`"$D/run.sh"`, `"${D}/run.sh"`, `"$RUN"`) and DVC workflow targets / `--cd`
(`dvc repro "$D/dvc.yaml"`, `dvc repro "$D/dvc.yaml:stage"`, `dvc repro "$D"`,
`dvc exp run "$D/dvc.yaml"`, `dvc --cd "$D" repro`) through literal variables,
plus preserving tracked variables across unrelated `P=$(cat ...)` assignments
and explicit-name `export` statements.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import export_declared_steps as eds  # noqa: E402
import extract_data_lineage as lineage_stop  # noqa: E402
import extract_data_lineage_event as ev  # noqa: E402
import io_observer  # noqa: E402
import lineage_index as li  # noqa: E402
import mycelium_guards as mg  # noqa: E402

EXTRACTOR = HERE / "extract_data_lineage_event.py"

RUN_SH_BODY = (
    "#!/usr/bin/env bash\n"
    "set -euo pipefail\n"
    'cd "$(dirname "$0")/../.."\n'
    'dvc repro "$@" analysis/early-response/dvc.yaml\n'
)
DVC_YAML_BODY = (
    "stages:\n"
    "  prepare:\n"
    "    cmd: python3 prepare.py\n"
    "    deps:\n"
    "      - ../../data/in.csv\n"
    "    outs:\n"
    "      - outputs/clean.csv\n"
)


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    for rel in (
        "analysis/early-response/outputs",
        "analysis/immune-convergence/outputs",
        "analysis/hnf1b-tissues/outputs",
        "analysis/no-dvc-here",
        "sub dir",
        "sub",
        "x=y",
        "b",
        "data",
        ".mycelium",
        ".living/log/data-lineage",
    ):
        (root / rel).mkdir(parents=True, exist_ok=True)
    (root / "analysis/early-response/run.sh").write_text(RUN_SH_BODY, encoding="utf-8")
    (root / "analysis/early-response/run.bash").write_text(RUN_SH_BODY, encoding="utf-8")
    (root / "analysis/early-response/run.py").write_text("print('er')\n", encoding="utf-8")
    (root / "analysis/early-response/notes.txt").write_text("note\n", encoding="utf-8")
    (root / "analysis/early-response/dvc.yaml").write_text(DVC_YAML_BODY, encoding="utf-8")
    (root / "analysis/immune-convergence/run.sh").write_text(RUN_SH_BODY, encoding="utf-8")
    (root / "analysis/hnf1b-tissues/dvc.yaml").write_text(DVC_YAML_BODY, encoding="utf-8")
    (root / "sub dir/run.sh").write_text(RUN_SH_BODY, encoding="utf-8")
    (root / "sub dir/dvc.yaml").write_text(DVC_YAML_BODY, encoding="utf-8")
    (root / "x=y/run.sh").write_text(RUN_SH_BODY, encoding="utf-8")
    (root / "b/run.py").write_text("print('should not run')\n", encoding="utf-8")
    (root / "run.sh").write_text(RUN_SH_BODY, encoding="utf-8")
    (root / "data/in.csv").write_text("a,b\n1,2\n", encoding="utf-8")
    (root / ".mycelium/plugin-root").write_text(f"{HERE.parents[2]}\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    return root


def _run_extractor(
    repo: Path,
    command: str,
    *extra: str,
    cwd: Path | None = None,
) -> subprocess.CompletedProcess:
    return subprocess.run(
        [
            sys.executable,
            str(EXTRACTOR),
            "--cwd",
            str(cwd or repo),
            "--ts",
            "2026-12-13T10:00:00Z",
            "--bash-cmd",
            command,
            "--bash-exit",
            "0",
            "--repo-root",
            str(repo),
            *extra,
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )


def _extract_events(repo: Path, command: str, *extra: str, cwd: Path | None = None) -> list[dict]:
    res = _run_extractor(repo, command, *extra, cwd=cwd)
    assert res.returncode == 0, res.stderr
    return [json.loads(line) for line in res.stdout.splitlines() if line.strip()]


# ---------------------------------------------------------------------------
# Issue 1: Direct shell-script invocation via variable in command position
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "command, expected_rel",
    [
        (
            'P=$(cat .mycelium/plugin-root); S="$P/skills/core/scripts"; '
            "D=analysis/immune-convergence; R=data/raw/immune_convergence; "
            "$D/run.sh --single-item >/tmp/ic-run 2>&1; head -18 /tmp/ic-run",
            "analysis/immune-convergence/run.sh",
        ),
        (
            "D=analysis/early-response; sed -n '1,5p' \"$D/dvc.yaml\"; "
            '"$D/run.sh" --single-item --force >/tmp/er-log 2>&1',
            "analysis/early-response/run.sh",
        ),
        (
            'D=analysis/early-response; P=$(cat .mycelium/plugin-root); '
            '"$D/run.sh" --single-item --force',
            "analysis/early-response/run.sh",
        ),
        (
            'D=analysis/early-response; P=$(cat .mycelium/plugin-root); '
            'S="$P/skills/core/scripts"; "$D/run.sh" --single-item',
            "analysis/early-response/run.sh",
        ),
        (
            'D=analysis/early-response; "${D}/run.sh" --single-item',
            "analysis/early-response/run.sh",
        ),
        (
            'D=analysis/early-response; "$D"/run.sh --single-item',
            "analysis/early-response/run.sh",
        ),
        (
            "D=analysis/early-response; ${D}/run.sh --single-item",
            "analysis/early-response/run.sh",
        ),
        (
            'RUN=analysis/early-response/run.sh; "$RUN" --single-item',
            "analysis/early-response/run.sh",
        ),
        (
            "RUN=analysis/early-response/run.sh; $RUN --single-item",
            "analysis/early-response/run.sh",
        ),
        (
            'RUN=analysis/early-response/run.sh; "${RUN}"',
            "analysis/early-response/run.sh",
        ),
        (
            'D=analysis/early-response; FOO=1 "$D/run.sh" --force',
            "analysis/early-response/run.sh",
        ),
        (
            'D=analysis/early-response; FOO=1 BAR="$PWD/x" "$D/run.sh" --force',
            "analysis/early-response/run.sh",
        ),
        (
            'D="sub dir"; "$D/run.sh" --single-item',
            "sub dir/run.sh",
        ),
        (
            "D=analysis/early-response; "
            'export DVC_NO_ANALYTICS=1 DVC_SITE_CACHE_DIR="$PWD/.dvc/tmp/site-cache"; '
            '"$D/run.sh" --force',
            "analysis/early-response/run.sh",
        ),
        (
            'D=analysis/early-response && P=$(cat .mycelium/plugin-root) && "$D/run.sh"',
            "analysis/early-response/run.sh",
        ),
        (
            'cd analysis && D=early-response && "$D/run.sh"',
            "analysis/early-response/run.sh",
        ),
        (
            'D=analysis/immune-convergence; D=analysis/early-response; "$D/run.sh"',
            "analysis/early-response/run.sh",
        ),
        (
            'D=analysis/early-response; P=$(echo 1); "$D/run.sh"',
            "analysis/early-response/run.sh",
        ),
    ],
)
def test_direct_shell_script_variable_expands_and_detects(
    repo: Path, command: str, expected_rel: str
) -> None:
    expanded = ev._expand_script_variables(command, repo)
    assert expanded != command, f"failed to expand: {command}"
    records = _extract_events(repo, command)
    assert len(records) == 1, f"expected 1 event for {command!r}, got {records}"
    assert mg.same_file(records[0]["script"], repo / expected_rel) is True
    assert records[0]["script_sha256"] == _sha(RUN_SH_BODY)
    assert records[0]["bash_cmd"] == command


def test_direct_shell_script_bash_suffix_expands_and_detects(repo: Path) -> None:
    cmd = 'D=analysis/early-response; "$D/run.bash" --force'
    assert ev._expand_script_variables(cmd, repo) == (
        "D=analysis/early-response; analysis/early-response/run.bash --force"
    )
    records = _extract_events(repo, cmd)
    assert len(records) == 1
    assert mg.same_file(records[0]["script"], repo / "analysis/early-response/run.bash") is True
    assert records[0]["script_sha256"] == _sha(RUN_SH_BODY)
    post = _run_extractor(repo, cmd, "--check-post-action", "--log-command")
    assert post.returncode == 0, post.stderr
    assert post.stdout.strip() == "analysis/early-response/run.bash"


def test_direct_shell_script_path_with_equals_does_not_become_assignment(repo: Path) -> None:
    cmd = 'D=x=y; "$D/run.sh" python b/run.py'
    expanded = ev._expand_script_variables(cmd, repo)
    assert expanded == "D=x=y; ./x=y/run.sh python b/run.py"
    records = _extract_events(repo, cmd)
    assert len(records) == 1
    assert mg.same_file(records[0]["script"], repo / "x=y/run.sh") is True
    assert all(not str(r.get("script", "")).endswith("b/run.py") for r in records)


def test_direct_shell_script_two_invocations_in_one_command(repo: Path) -> None:
    cmd = 'D=analysis/early-response; "$D/run.sh"; D=analysis/immune-convergence; "$D/run.sh"'
    records = _extract_events(repo, cmd)
    assert len(records) == 2
    assert mg.same_file(records[0]["script"], repo / "analysis/early-response/run.sh") is True
    assert mg.same_file(records[1]["script"], repo / "analysis/immune-convergence/run.sh") is True


# ---------------------------------------------------------------------------
# Issue 2: DVC workflow target & `--cd` via variable
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "command, expected_rel",
    [
        (
            "D=analysis/hnf1b-tissues; P=$(cat .mycelium/plugin-root); "
            'export DVC_NO_ANALYTICS=1 DVC_SITE_CACHE_DIR="$PWD/.dvc/tmp/site-cache" '
            "PYTHONDONTWRITEBYTECODE=1 PYTHONHASHSEED=0; "
            '.venv/dvc/bin/dvc repro --force "$D/dvc.yaml"',
            "analysis/hnf1b-tissues/dvc.yaml",
        ),
        (
            'D=analysis/hnf1b-tissues; dvc repro "$D/dvc.yaml"',
            "analysis/hnf1b-tissues/dvc.yaml",
        ),
        (
            "D=analysis/hnf1b-tissues; dvc repro $D/dvc.yaml",
            "analysis/hnf1b-tissues/dvc.yaml",
        ),
        (
            'D=analysis/hnf1b-tissues; dvc repro "${D}/dvc.yaml"',
            "analysis/hnf1b-tissues/dvc.yaml",
        ),
        (
            'D=analysis/hnf1b-tissues; dvc repro "$D"/dvc.yaml',
            "analysis/hnf1b-tissues/dvc.yaml",
        ),
        (
            'D=analysis/hnf1b-tissues; dvc repro -f -s "$D/dvc.yaml"',
            "analysis/hnf1b-tissues/dvc.yaml",
        ),
        (
            'D=analysis/hnf1b-tissues; dvc repro --single-item --force -- "$D/dvc.yaml"',
            "analysis/hnf1b-tissues/dvc.yaml",
        ),
        (
            'D=analysis/hnf1b-tissues; dvc repro "$D/dvc.yaml:prepare"',
            "analysis/hnf1b-tissues/dvc.yaml",
        ),
        (
            'D=analysis/hnf1b-tissues; dvc repro "$D"',
            "analysis/hnf1b-tissues/dvc.yaml",
        ),
        (
            'D=analysis/hnf1b-tissues; dvc repro "$D:prepare"',
            "analysis/hnf1b-tissues/dvc.yaml",
        ),
        (
            'F=analysis/hnf1b-tissues/dvc.yaml; dvc repro "$F:prepare"',
            "analysis/hnf1b-tissues/dvc.yaml",
        ),
        (
            'D=analysis/hnf1b-tissues; dvc exp run --force "$D/dvc.yaml"',
            "analysis/hnf1b-tissues/dvc.yaml",
        ),
        (
            'D=analysis/hnf1b-tissues; dvc exp run -n exp1 "$D/dvc.yaml:prepare"',
            "analysis/hnf1b-tissues/dvc.yaml",
        ),
        (
            'D=analysis/hnf1b-tissues; dvc experiments run "$D/dvc.yaml"',
            "analysis/hnf1b-tissues/dvc.yaml",
        ),
        (
            'D=analysis/hnf1b-tissues; dvc --cd "$D" repro',
            "analysis/hnf1b-tissues/dvc.yaml",
        ),
        (
            'D=analysis/hnf1b-tissues; dvc --cd="$D" repro',
            "analysis/hnf1b-tissues/dvc.yaml",
        ),
        (
            'D=analysis/hnf1b-tissues; dvc --cd "$D" exp run --force',
            "analysis/hnf1b-tissues/dvc.yaml",
        ),
        (
            'D=hnf1b-tissues; dvc --cd analysis repro "$D/dvc.yaml"',
            "analysis/hnf1b-tissues/dvc.yaml",
        ),
        (
            'D=analysis/hnf1b-tissues; DVC_SITE_CACHE_DIR="$PWD/.dvc/tmp/site-cache" '
            'dvc repro --force "$D/dvc.yaml"',
            "analysis/hnf1b-tissues/dvc.yaml",
        ),
        (
            'D=analysis/hnf1b-tissues; uv run dvc repro --force "$D/dvc.yaml"',
            "analysis/hnf1b-tissues/dvc.yaml",
        ),
        (
            'D="sub dir"; dvc repro "$D/dvc.yaml"',
            "sub dir/dvc.yaml",
        ),
        (
            'D=analysis/hnf1b-tissues; dvc exp run -m "note * {ok}" "$D/dvc.yaml"',
            "analysis/hnf1b-tissues/dvc.yaml",
        ),
        (
            'D=analysis/hnf1b-tissues; P=$(echo 1); dvc repro "$D/dvc.yaml"',
            "analysis/hnf1b-tissues/dvc.yaml",
        ),
        (
            'D=analysis/hnf1b-tissues; dvc repro "$D/dvc.yaml"; echo "$(echo "$D")"',
            "analysis/hnf1b-tissues/dvc.yaml",
        ),
    ],
)
def test_dvc_target_and_cd_variable_expands_and_detects(
    repo: Path, command: str, expected_rel: str
) -> None:
    expanded = ev._expand_script_variables(command, repo)
    assert expanded != command, f"failed to expand: {command}"
    records = _extract_events(repo, command)
    assert len(records) == 1, f"expected 1 event for {command!r}, got {records}"
    assert records[0]["script"] is not None
    assert mg.same_file(records[0]["script"], repo / expected_rel) is True
    assert records[0]["script_sha256"] == _sha(DVC_YAML_BODY)
    assert records[0]["bash_cmd"] == command


# ---------------------------------------------------------------------------
# Negative / adversarial cases (Risk Families A, B, C)
# ---------------------------------------------------------------------------

MUST_NOT_EXPAND = [
    # Non-command position for direct shell script
    'D=analysis/early-response; echo "$D/run.sh"',
    "D=analysis/early-response; ls $D/run.sh",
    'D=analysis/early-response; cat "$D/run.sh"',
    'D=analysis/early-response; rm "$D/run.sh"',
    'D=analysis/early-response; sed -n "1p" "$D/run.sh"',
    'D=analysis/hnf1b-tissues; echo dvc repro "$D/dvc.yaml"',
    # Quoting, splitting, globbing
    "D=analysis/early-response; '$D/run.sh'",
    'D="sub dir"; $D/run.sh',
    'D="analysis/*"; $D/run.sh',
    'D="sub dir"; dvc repro $D/dvc.yaml',
    "D=analysis/hnf1b-tissues; dvc repro '$D/dvc.yaml'",
    # Missing file, wrong suffix, bare filename without `/`
    'D=analysis/early-response; "$D/missing.sh"',
    'D=analysis/early-response; "$D/notes.txt"',
    'RUN=run.sh; "$RUN"',
    'D=analysis/no-dvc-here; dvc repro "$D/dvc.yaml"',
    'D=analysis/no-dvc-here; dvc repro "$D"',
    'D=analysis/no-dvc-here; dvc --cd "$D" repro',
    # Earlier computed command must void values before our command
    'D=analysis/early-response; E=eval; "$E" "D=other"; "$D/run.sh"',
    'D=analysis/early-response; "$E" foo; "$D/run.sh"',
    'D=analysis/early-response; FOO=1 "$E" foo; "$D/run.sh"',
    # Prefix reassignment of the variable itself
    'D=analysis/early-response; D=other "$D/run.sh"',
    'D=analysis/early-response; FOO=1 D=other "$D/run.sh"',
    # Voiding rules: unset, export reassign/computed/splitting, && scoping, eval, source, cwd
    'D=analysis/early-response; unset D; "$D/run.sh"',
    'D=analysis/early-response; export D="$PWD/other"; "$D/run.sh"',
    'D=analysis/early-response; export X=1 D="other"; "$D/run.sh"',
    'D=analysis/early-response; export "$NAME"=x; "$D/run.sh"',
    'D=analysis/early-response; export $NAME=x; "$D/run.sh"',
    'D=analysis/early-response; export "D"=other; "$D/run.sh"',
    'D=analysis/early-response; export X=$Y; "$D/run.sh"',
    'D=analysis/early-response; export X=$(echo "1 D=other"); "$D/run.sh"',
    'D=analysis/early-response; export X=*.txt; "$D/run.sh"',
    'D=analysis/early-response; export X={a,b}; "$D/run.sh"',
    'D=analysis/early-response && false; "$D/run.sh"',
    'D=analysis/early-response; eval "D=other"; "$D/run.sh"',
    'D=analysis/early-response; source ./env.sh; "$D/run.sh"',
    'D=analysis/early-response; cd $WHERE; "$D/run.sh"',
    'D=analysis/early-response; cd sub; "$D/run.sh"',
    # DVC non-executing modes, option values, glob/multi-pipeline, argv-shifting expansion
    'D=analysis/hnf1b-tissues; dvc repro --dry "$D/dvc.yaml"',
    'D=analysis/hnf1b-tissues; dvc repro --dr "$D/dvc.yaml"',
    'D=analysis/hnf1b-tissues; dvc exp run --queue "$D/dvc.yaml"',
    'D=analysis/hnf1b-tissues; dvc repro -m "$D/dvc.yaml"',
    'D=analysis/hnf1b-tissues; dvc exp run -m "$D/dvc.yaml"',
    'D=analysis/hnf1b-tissues; dvc exp run --message "$D/dvc.yaml"',
    'D=analysis/hnf1b-tissues; dvc exp run --name "$D"',
    'D=analysis/hnf1b-tissues; dvc repro --glob "$D"',
    'D=analysis/hnf1b-tissues; dvc repro -P "$D/dvc.yaml"',
    'D=analysis/hnf1b-tissues; dvc repro -R "$D"',
    'D=analysis/hnf1b-tissues; dvc repro $FLAGS "$D/dvc.yaml"',
    'D=analysis/hnf1b-tissues; dvc status "$D/dvc.yaml"',
    'D=analysis/hnf1b-tissues; dvc repro --cd "$D"',
    # Adversarial review round 1: &>/&>> redirections, shell prefixes, DVC
    # brace/glob args, and prefix assignments whose value ends in /dvc.
    'D=analysis/early-response; E=eval; &>/dev/null "$E" "D=evil"; "$D/run.sh"',
    'D=analysis/early-response; export &>/dev/null "D"=evil; "$D/run.sh"',
    'D=analysis/early-response; export &>>/dev/null "$NAME"=evil; "$D/run.sh"',
    'D=analysis/hnf1b-tissues; dvc repro "$D/dvc.yaml" &>/dev/null --dry',
    'D=analysis/early-response; E=eval; ! "$E" "D=evil"; "$D/run.sh"',
    'D=analysis/early-response; E=eval; time "$E" "D=evil"; "$D/run.sh"',
    'D=analysis/early-response; E=eval; time -p "$E" "D=evil"; "$D/run.sh"',
    'D=analysis/early-response; E=eval; noglob "$E" "D=evil"; "$D/run.sh"',
    'D=analysis/early-response; E=eval; nocorrect "$E" "D=evil"; "$D/run.sh"',
    'D=analysis/early-response; E=eval; ! FOO=1 "$E" "D=evil"; "$D/run.sh"',
    'D=analysis/hnf1b-tissues; dvc exp run -m {a,--dry} "$D/dvc.yaml"',
    'D=analysis/hnf1b-tissues; dvc exp run -n exp{1,--dry} "$D/dvc.yaml"',
    'D=analysis/hnf1b-tissues; dvc exp run -m * "$D/dvc.yaml"',
    'D=analysis/hnf1b-tissues; X=foo/dvc repro "$D/dvc.yaml"',
    # Codex review round 2: truncated safe_limit, append-assignment prefix
    # before computed command, and early exit/return.
    (
        'D=analysis/hnf1b-tissues; FLAGS="trial --queue"; '
        'dvc exp run "$D/dvc.yaml" --message="$(echo "$D")" --name=$FLAGS'
    ),
    'D=analysis/early-response; E=eval; X=1 Y+=1 "$E" "D=other"; "$D/run.sh"',
    'D=analysis/early-response; E=eval; X=1 Y+=1 "$E" "D=other"; python "$D/run.py"',
    'RUN=analysis/early-response/run.sh\ntest -f data/missing.csv || exit 0\n"$RUN"',
    'RUN=analysis/early-response/run.sh; return 0; "$RUN"',
]


@pytest.mark.parametrize("command", MUST_NOT_EXPAND)
def test_adversarial_and_negative_cases_never_expand(repo: Path, command: str) -> None:
    assert ev._expand_script_variables(command, repo) == command


def test_export_reassignment_to_other_literal_uses_new_value(repo: Path) -> None:
    cmd = 'D=analysis/early-response; export D="analysis/immune-convergence"; "$D/run.sh"'
    expanded = ev._expand_script_variables(cmd, repo)
    assert expanded.endswith("analysis/immune-convergence/run.sh")


# ---------------------------------------------------------------------------
# End-to-end: --check-post-action --log-command, config_files, Pre snapshot,
# zero unreadable_script skips, and lineage_index declared-step join
# ---------------------------------------------------------------------------


def test_check_post_action_log_command_labels(repo: Path) -> None:
    cmd_run = (
        'D=analysis/early-response; P=$(cat .mycelium/plugin-root); '
        '"$D/run.sh" --single-item --force'
    )
    res_run = _run_extractor(repo, cmd_run, "--check-post-action", "--log-command")
    assert res_run.returncode == 0, res_run.stderr
    assert res_run.stdout.strip() == "analysis/early-response/run.sh"

    cmd_dvc = (
        "D=analysis/hnf1b-tissues; P=$(cat .mycelium/plugin-root); "
        'export DVC_NO_ANALYTICS=1 DVC_SITE_CACHE_DIR="$PWD/.dvc/tmp/site-cache" '
        "PYTHONDONTWRITEBYTECODE=1 PYTHONHASHSEED=0; "
        '.venv/dvc/bin/dvc repro --force "$D/dvc.yaml"'
    )
    res_dvc = _run_extractor(repo, cmd_dvc, "--check-post-action", "--log-command")
    assert res_dvc.returncode == 0, res_dvc.stderr
    assert res_dvc.stdout.strip() == "analysis/hnf1b-tissues/dvc.yaml"


def _write_declared_step(repo: Path, workflow_rel: str, out_rel: str, out_content: str) -> str:
    step_id = f"dvc:{workflow_rel}:prepare"
    step_rec = {
        "step_id": step_id,
        "tool": "dvc",
        "step": "prepare",
        "workflow_file": workflow_rel,
        "inputs": [
            {
                "path": "data/in.csv",
                "sha256": _sha("a,b\n1,2\n"),
                "size_bytes": len("a,b\n1,2\n"),
                "hash_status": "matches-run",
            }
        ],
        "outputs": [
            {
                "path": out_rel,
                "sha256": _sha(out_content),
                "size_bytes": len(out_content),
                "hash_status": "matches-run",
            }
        ],
    }
    rec_path = repo / eds.record_path("dvc", workflow_rel)
    rec_path.parent.mkdir(parents=True, exist_ok=True)
    rec_path.write_text(eds._render("dvc", workflow_rel, [step_rec]), encoding="utf-8")
    return f"declared:{step_id}"


def _observe_call(
    repo: Path, session: str, call_id: str, cmd: str, out_rel: str, out_body: str
) -> tuple[Path, str]:
    state_dir = repo / ".mycelium"
    assert (
        io_observer.main(
            [
                "pre",
                "--state-dir",
                str(state_dir),
                "--host",
                "codex",
                "--session",
                session,
                "--call-id",
                call_id,
                "--tool",
                "Bash",
                "--repo-root",
                str(repo),
                "--snapshot",
            ]
        )
        == 0
    )
    # Advance the Pre snapshot clock past io_observer.is_racy's fine (10ms) and
    # coarse (2s) windows so pre-existing scripts created in the fixture are
    # deterministically pre-run-proven on both Linux and macOS CI filesystems.
    snap_path = io_observer.snapshot_path(state_dir, "codex", session, call_id)
    loaded = io_observer.read_snapshot(snap_path)
    assert loaded is not None
    snap, meta = loaded
    meta["taken_ns"] = int(meta.get("taken_ns") or 0) + 5_000_000_000
    io_observer.write_snapshot(snap_path, snap, meta, io_root=state_dir / "io")
    (repo / out_rel).write_text(out_body, encoding="utf-8")
    post_res = subprocess.run(
        [
            sys.executable,
            str(HERE / "io_observer.py"),
            "post",
            "--state-dir",
            str(state_dir),
            "--host",
            "codex",
            "--session",
            session,
            "--call-id",
            call_id,
            "--tool",
            "Bash",
            "--repo-root",
            str(repo),
            "--outcome",
            "success",
            "--bash-exit",
            "0",
            "--bash-cmd",
            cmd,
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return state_dir, post_res.stdout.strip()


def test_end_to_end_dvc_variable_target_hashes_config_and_joins_lineage_index(
    repo: Path,
) -> None:
    cmd = (
        "D=analysis/hnf1b-tissues; P=$(cat .mycelium/plugin-root); "
        'export DVC_NO_ANALYTICS=1 DVC_SITE_CACHE_DIR="$PWD/.dvc/tmp/site-cache" '
        "PYTHONDONTWRITEBYTECODE=1 PYTHONHASHSEED=0; "
        '.venv/dvc/bin/dvc repro --force "$D/dvc.yaml"'
    )
    out_rel = "analysis/hnf1b-tissues/outputs/clean.csv"
    out_body = "x,y\n1,2\n"
    state_dir, obs_json = _observe_call(repo, "sess-dvc", "c-dvc", cmd, out_rel, out_body)

    events_tmp = repo / ".mycelium" / "events.tmp"
    res = _run_extractor(
        repo,
        cmd,
        "--host",
        "codex",
        "--host-session-id",
        "sess-dvc",
        "--observation-json",
        obs_json,
        "--append-to",
        str(events_tmp),
    )
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == "", f"unexpected unreadable skip output: {res.stdout}"

    events = [json.loads(line) for line in events_tmp.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(events) == 1
    event = events[0]
    assert mg.same_file(event["script"], repo / "analysis/hnf1b-tissues/dvc.yaml") is True
    assert event["script_sha256"] == _sha(DVC_YAML_BODY)
    configs = (event.get("step") or {}).get("config_files") or []
    dvc_configs = [c for c in configs if c.get("rel_path") == "analysis/hnf1b-tissues/dvc.yaml"]
    assert len(dvc_configs) == 1, configs
    assert dvc_configs[0]["sha256"] == _sha(DVC_YAML_BODY)
    assert dvc_configs[0].get("hash_status") != "unresolved"

    # Consolidate manifest and verify lineage_index joins the DVC declared step!
    manifest = lineage_stop.extract(events_tmp, "sess-dvc", str(repo), state_dir)
    lineage_stop.write_manifest_atomic(
        repo / ".living" / "log" / "data-lineage" / "sess-dvc.json", manifest
    )
    expected_declared_id = _write_declared_step(
        repo, "analysis/hnf1b-tissues/dvc.yaml", out_rel, out_body
    )

    result = li.query_path(li.load(repo), out_rel)
    observed_writes = [w for w in result["writes"] if w["evidence"] == "observed"]
    assert len(observed_writes) == 1
    assert [s["event_id"] for s in observed_writes[0].get("declared_steps", [])] == [
        expected_declared_id
    ]


def test_end_to_end_direct_run_sh_pre_run_proven_no_unreadable_skip(repo: Path) -> None:
    cmd = (
        'D=analysis/early-response; P=$(cat .mycelium/plugin-root); '
        '"$D/run.sh" --single-item --force'
    )
    out_rel = "analysis/early-response/outputs/clean.csv"
    out_body = "k,v\n3,4\n"
    state_dir, obs_json = _observe_call(repo, "sess-run", "c-run", cmd, out_rel, out_body)

    events_tmp = repo / ".mycelium" / "events.tmp"
    res = _run_extractor(
        repo,
        cmd,
        "--host",
        "codex",
        "--host-session-id",
        "sess-run",
        "--observation-json",
        obs_json,
        "--append-to",
        str(events_tmp),
    )
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == "", f"unexpected unreadable skip output: {res.stdout}"

    events = [json.loads(line) for line in events_tmp.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(events) == 1
    event = events[0]
    assert mg.same_file(event["script"], repo / "analysis/early-response/run.sh") is True
    assert event["script_sha256"] == _sha(RUN_SH_BODY)
    assert event["script_sha256_origin"] == "pre-run-proven"
    # Multi-stage / `$`-containing raw commands remain `unisolated` for claim verification.
    assert event["call_isolation"] == "unisolated"

    manifest = lineage_stop.extract(events_tmp, "sess-run", str(repo), state_dir)
    lineage_stop.write_manifest_atomic(
        repo / ".living" / "log" / "data-lineage" / "sess-run.json", manifest
    )
    result = li.query_path(li.load(repo), out_rel)
    observed_writes = [w for w in result["writes"] if w["evidence"] == "observed"]
    assert len(observed_writes) == 1
    assert [e["event_id"] for e in observed_writes[0]["events"]] == [event["event_id"]]


def test_dvc_run_on_one_workflow_never_credits_other_workflow_declared_step(
    repo: Path,
) -> None:
    cmd = (
        "D=analysis/hnf1b-tissues; "
        '.venv/dvc/bin/dvc repro --force "$D/dvc.yaml" && '
        "cp data/in.csv analysis/early-response/outputs/clean.csv"
    )
    copied_out = "analysis/early-response/outputs/clean.csv"
    copied_body = "a,b\n1,2\n"
    state_dir, obs_json = _observe_call(
        repo, "sess-two-wf", "c-two-wf", cmd, copied_out, copied_body
    )

    events_tmp = repo / ".mycelium" / "events.tmp"
    res = _run_extractor(
        repo,
        cmd,
        "--host",
        "codex",
        "--host-session-id",
        "sess-two-wf",
        "--observation-json",
        obs_json,
        "--append-to",
        str(events_tmp),
    )
    assert res.returncode == 0, res.stderr

    manifest = lineage_stop.extract(events_tmp, "sess-two-wf", str(repo), state_dir)
    lineage_stop.write_manifest_atomic(
        repo / ".living" / "log" / "data-lineage" / "sess-two-wf.json", manifest
    )
    _write_declared_step(
        repo, "analysis/early-response/dvc.yaml", copied_out, copied_body
    )

    result = li.query_path(li.load(repo), copied_out)
    observed_writes = [w for w in result["writes"] if w["evidence"] == "observed"]
    assert len(observed_writes) == 1
    assert observed_writes[0].get("declared_steps") in (None, [])


def test_long_commands_with_direct_run_sh_and_dvc_stay_linear(repo: Path) -> None:
    prefix = "D=analysis/early-response; " + 'X=1; echo "$X" \'q\'; ' * 3000
    t0 = time.process_time()
    out_sh = ev._expand_script_variables(prefix + '"$D/run.sh" --force', repo)
    assert out_sh.endswith("analysis/early-response/run.sh --force")
    out_dvc = ev._expand_script_variables(
        "D=analysis/hnf1b-tissues; " + 'X=1; echo "$X" \'q\'; ' * 3000 + 'dvc repro --force "$D/dvc.yaml"',
        repo,
    )
    assert out_dvc.endswith("dvc repro --force analysis/hnf1b-tissues/dvc.yaml")
    # ReDoS guard: long unquoted export RHS ending in `$PATH` must reject in O(N).
    long_path_export = (
        "D=analysis/early-response; "
        f"export PATH={'/usr/local/bin:' * 10}$PATH; "
        '"$D/run.sh"'
    )
    t_redos = time.process_time()
    assert ev._expand_script_variables(long_path_export, repo) == long_path_export
    assert time.process_time() - t_redos < 0.5
    # Repeated `export` tokens in one command must stay O(N) on both success and failure.
    many_exports = "D=analysis/early-response; " + "export " * 2000 + 'A=1; "$D/run.sh"'
    t_exp = time.process_time()
    assert ev._expand_script_variables(many_exports, repo).endswith(
        "analysis/early-response/run.sh"
    )
    assert time.process_time() - t_exp < 0.5
    many_exports_fail = (
        "D=analysis/early-response; "
        + "export " * 800
        + 'X=1 \\\n Y=2; "$D/run.sh"'
    )
    t_exp_fail = time.process_time()
    assert ev._expand_script_variables(many_exports_fail, repo) == many_exports_fail
    assert time.process_time() - t_exp_fail < 0.5
    # Repeated `dvc` tokens in arguments to `echo` must stay O(N).
    many_dvc_args = (
        "D=analysis/hnf1b-tissues; echo " + "dvc " * 800 + '"$D/dvc.yaml"'
    )
    t_dvc_echo = time.process_time()
    assert ev._expand_script_variables(many_dvc_args, repo) == many_dvc_args
    assert time.process_time() - t_dvc_echo < 0.5
    assert time.process_time() - t0 < 5.0
