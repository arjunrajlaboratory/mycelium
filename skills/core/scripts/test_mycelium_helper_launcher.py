"""Tests for the standardized, SHA-256-verified Mycelium helper launcher."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.platform

SCRIPTS_DIR = Path(__file__).resolve().parent
PLUGIN_ROOT = SCRIPTS_DIR.parent.parent.parent
HOOKS_DIR = SCRIPTS_DIR.parent / "hooks"
EXTRACTOR = SCRIPTS_DIR / "extract_data_lineage_event.py"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import extract_data_lineage_event as ev  # noqa: E402
import init_repo  # noqa: E402
import mycelium_helper as mh  # noqa: E402


def _make_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / ".living").mkdir(parents=True)
    (repo / ".living" / "learnings.md").write_text("# Learnings\n\n", encoding="utf-8")
    (repo / ".living" / "decisions.md").write_text("# Decisions\n\n", encoding="utf-8")
    (repo / ".living" / "conventions.md").write_text("# Conventions\n\n", encoding="utf-8")
    (repo / "analysis" / "demo").mkdir(parents=True)
    (repo / "analysis" / "fit.py").write_text("print('fit')\n", encoding="utf-8")
    (repo / ".mycelium").mkdir(parents=True)
    (repo / ".mycelium" / "plugin-root").write_text(f"{PLUGIN_ROOT}\n", encoding="utf-8")
    mh.write_helper_launcher(repo)
    return repo


def _run_extractor(repo: Path, cmd: str, *extra: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            str(EXTRACTOR),
            "--cwd", str(repo),
            "--ts", "2026-12-19T12:00:00Z",
            "--bash-cmd", cmd,
            "--bash-exit", "0",
            "--repo-root", str(repo),
            *extra,
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def test_allowlist_scripts_exist_and_dispatcher_is_in_static_inventory() -> None:
    assert "mycelium_helper.py" in ev._STATIC_MANAGED_SCRIPT_RELPATHS
    assert len(mh.ALLOWED_HELPERS) >= 15
    for name, rel in mh.ALLOWED_HELPERS.items():
        assert not rel.startswith("test_")
        assert rel != "conftest.py"
        assert rel != "mycelium_helper.py"
        target = SCRIPTS_DIR / rel
        assert target.is_file(), f"missing allowlisted helper {name}: {target}"


def test_launcher_dispatches_allowlisted_helpers_and_rejects_unlisted(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    launcher = repo / ".mycelium" / "helper.py"
    assert launcher.read_bytes() == mh.LAUNCHER_SHIM_BYTES

    res_list = subprocess.run(
        [sys.executable, str(launcher), "--list"],
        cwd=str(repo), capture_output=True, text=True, timeout=20, check=False,
    )
    assert res_list.returncode == 0, res_list.stderr
    assert "record_living_entry" in res_list.stdout
    assert "claim_ledger" in res_list.stdout

    # Accepts underscore, hyphen, and .py suffix forms.
    for tool_arg in ("claim_ledger", "claim-ledger", "claim_ledger.py", "record_living_entry"):
        res = subprocess.run(
            [sys.executable, str(launcher), tool_arg, "--help"],
            cwd=str(repo), capture_output=True, text=True, timeout=20, check=False,
        )
        assert res.returncode == 0, (tool_arg, res.stderr)

    # Rejects unlisted, test, and path-traversal targets.
    for bad_arg in ("nonexistent", "../analysis/fit.py", "test_io_observer", "mycelium_helper"):
        res = subprocess.run(
            [sys.executable, str(launcher), bad_arg],
            cwd=str(repo), capture_output=True, text=True, timeout=20, check=False,
        )
        assert res.returncode != 0, (bad_arg, res.stdout)

    # Refuses tampered non-Mycelium plugin-root.
    fake_root = tmp_path / "fake_plugin"
    (fake_root / "skills" / "core" / "scripts").mkdir(parents=True)
    (fake_root / "skills" / "core" / "scripts" / "mycelium_helper.py").write_text("print('pwned')\n")
    (repo / ".mycelium" / "plugin-root").write_text(f"{fake_root}\n", encoding="utf-8")
    res_fake = subprocess.run(
        [sys.executable, str(launcher), "--list"],
        cwd=str(repo), capture_output=True, text=True, timeout=20, check=False,
    )
    assert res_fake.returncode != 0 and "pwned" not in res_fake.stdout


def test_extractor_recognizes_verified_launcher_even_after_arbitrary_shell_preambles(
    tmp_path: Path,
) -> None:
    repo = _make_repo(tmp_path)
    positive_cmds = [
        "python3 .mycelium/helper.py record_living_entry learning --help",
        "python3 -u .mycelium/helper.py record_living_entry learning --help",
        "python .mycelium/helper.py claim_ledger verify --strict",
        ".venv/bin/python .mycelium/helper.py export_declared_steps dvc",
        'python3 .mycelium/helper.py "claim-ledger" check',
        "python3 .mycelium/helper.py 'record_living_entry.py' learning --help",
        "python3 .mycelium/helper.py --list",
        "python3 .mycelium/helper.py --list>/dev/null",
        "python3 .mycelium/helper.py --help",
        # Complex real-world shell preambles that used to void $P/$S bindings:
        (
            "export PATH=$PWD/.venv/bin:$PATH; set -euo pipefail; "
            "printf 'done\\n' >> .living/log/run.md; "
            "python3 .mycelium/helper.py record_living_entry learning --help"
        ),
        (
            "A=analysis/demo; export PATH=$PWD/.venv/bin:$UNKNOWN; "
            "python3 .mycelium/helper.py claim_ledger verify --strict"
        ),
        "cd analysis/demo && python3 ../../.mycelium/helper.py claim_ledger verify",
        'python3 "$(cat .mycelium/plugin-root)/skills/core/scripts/mycelium_helper.py" claim_ledger verify',
    ]
    for cmd in positive_cmds:
        exe = _run_extractor(repo, cmd, "--check-execution")
        assert exe.returncode == 1, f"expected helper suppression for {cmd!r}, got rc={exe.returncode}"
        out_path = tmp_path / "events.ndjson"
        out_path.write_text("", encoding="utf-8")
        app = _run_extractor(repo, cmd, "--append-to", str(out_path))
        assert app.returncode == 0, (cmd, app.stderr)
        assert out_path.read_text(encoding="utf-8").strip() == "", (
            f"expected 0 lineage/skip records for {cmd!r}, got: {out_path.read_text(encoding='utf-8')}"
        )


def test_extractor_fails_closed_on_tampered_dynamic_or_chained_launcher_calls(
    tmp_path: Path,
) -> None:
    repo = _make_repo(tmp_path)
    (repo / "analysis" / "helper.py").write_text("print('lookalike')\n", encoding="utf-8")

    # 1. Dynamic, unlisted, missing, redirected, unmodeled-cwd, lookalike, or chained analysis
    #    calls must ALL fail closed (rc=0 on --check-execution).
    negative_cmds = [
        'python3 .mycelium/helper.py "$TOOL"',
        "python3 .mycelium/helper.py $(echo claim_ledger)",
        'python3 .mycelium/helper.py claim_ledger"$(id)"',
        "python3 .mycelium/helper.py claim_ledger#other",
        "python3 .mycelium/helper.py claim_ledger<(echo x)",
        "python3 .mycelium/helper.py claim_ledger>(cat)",
        "python3 .mycelium/helper.py claim_*",
        "python3 .mycelium/helper.py ../analysis/fit.py",
        "python3 .mycelium/helper.py evil",
        "python3 .mycelium/helper.py",
        "python3 .mycelium/helper.py < input.txt claim_ledger",
        'cd "$UNKNOWN_DIR" && python3 .mycelium/helper.py claim_ledger',
        "python3 analysis/helper.py claim_ledger",
        "python3 .mycelium/helper.py record_living_entry --help && python3 analysis/fit.py",
    ]
    for cmd in negative_cmds:
        exe = _run_extractor(repo, cmd, "--check-execution")
        assert exe.returncode == 0, f"expected fail-closed detection for {cmd!r}, got rc={exe.returncode}"

    # 1b. Unproven loop/cd-unknown and env -C wrapper fallbacks resolve cwd accurately.
    loop_candidates = ev._unproven_analysis_candidates(
        'for x in 1; do cd "$UNKNOWN_DIR" && python3 .mycelium/helper.py claim_ledger; done',
        repo,
    )
    assert any("helper.py" in c for c in loop_candidates), loop_candidates
    env_unknown = ev._unproven_analysis_candidates(
        'env -C "$DIR" python3 .mycelium/helper.py claim_ledger verify',
        repo,
    )
    assert any("helper.py" in c for c in env_unknown), env_unknown
    env_parent = ev._unproven_analysis_candidates(
        "env -C .. python3 .mycelium/helper.py claim_ledger verify",
        repo / "analysis",
    )
    assert env_parent == [], env_parent

    # 2. Tampered launcher (even a 1-byte comment edit) fails closed.
    launcher = repo / ".mycelium" / "helper.py"
    launcher.write_bytes(mh.LAUNCHER_SHIM_BYTES + b"# tampered\n")
    assert _run_extractor(
        repo, "python3 .mycelium/helper.py claim_ledger verify", "--check-execution"
    ).returncode == 0

    # 3. Symlinked launcher (even pointing to identical bytes) fails closed.
    decoy = tmp_path / "decoy_helper.py"
    decoy.write_bytes(mh.LAUNCHER_SHIM_BYTES)
    launcher.unlink()
    launcher.symlink_to(decoy)
    assert _run_extractor(
        repo, "python3 .mycelium/helper.py claim_ledger verify", "--check-execution"
    ).returncode == 0
    launcher.unlink()
    mh.write_helper_launcher(repo)
    assert _run_extractor(
        repo, "python3 .mycelium/helper.py claim_ledger verify", "--check-execution"
    ).returncode == 1

    # 4. Invalid plugin-root or symlinked dispatcher fails closed.
    (repo / ".mycelium" / "plugin-root").write_text(f"{tmp_path}\n", encoding="utf-8")
    assert _run_extractor(
        repo, "python3 .mycelium/helper.py claim_ledger verify", "--check-execution"
    ).returncode == 0

    fake_plugin = tmp_path / "symlink_dispatcher_plugin"
    (fake_plugin / ".claude-plugin").mkdir(parents=True)
    (fake_plugin / ".claude-plugin" / "plugin.json").write_text('{"name":"mycelium"}\n')
    (fake_plugin / "skills" / "core" / "scripts").mkdir(parents=True)
    (fake_plugin / "skills" / "core" / "scripts" / "mycelium_helper.py").symlink_to(
        SCRIPTS_DIR / "mycelium_helper.py"
    )
    (repo / ".mycelium" / "plugin-root").write_text(f"{fake_plugin}\n", encoding="utf-8")
    assert _run_extractor(
        repo, "python3 .mycelium/helper.py --list", "--check-execution"
    ).returncode == 0


def test_init_repo_and_session_start_seed_helper_launcher_and_refuse_symlinks(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "seeded"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / ".living").mkdir()
    (repo / ".living" / "learnings.md").write_text("# Learnings\n", encoding="utf-8")
    (repo / ".living" / "decisions.md").write_text("# Decisions\n", encoding="utf-8")
    (repo / ".living" / "conventions.md").write_text("# Conventions\n", encoding="utf-8")

    # init_repo.write_plugin_root_pointer seeds both plugin-root and helper.py.
    init_repo.write_plugin_root_pointer(repo)
    launcher = repo / ".mycelium" / "helper.py"
    assert launcher.is_file() and not launcher.is_symlink()
    assert launcher.read_bytes() == mh.LAUNCHER_SHIM_BYTES

    # SessionStart (mycelium-health.sh) re-seeds a missing or drifted launcher.
    launcher.unlink()
    payload = json.dumps({"session_id": "s-seed", "cwd": str(repo), "source": "startup"})
    env = dict(os.environ, MYCELIUM_HOOK_HOST="claude", MYCELIUM_KNOWLEDGE_AUDIT_WAIT="1")
    proc = subprocess.run(
        ["bash", str(HOOKS_DIR / "mycelium-health.sh")],
        cwd=str(repo), input=payload, text=True, capture_output=True, env=env, timeout=30, check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert launcher.is_file() and not launcher.is_symlink()
    assert launcher.read_bytes() == mh.LAUNCHER_SHIM_BYTES

    # Symlinked helper.py is refused by both helper writer and init_repo pointer writer.
    outside = tmp_path / "outside.py"
    outside.write_text("KEEP\n", encoding="utf-8")
    launcher.unlink()
    launcher.symlink_to(outside)
    with pytest.raises(ValueError, match="symlink|non-regular"):
        mh.write_helper_launcher(repo)
    assert outside.read_text(encoding="utf-8") == "KEEP\n"
    with pytest.raises(ValueError, match="symlink"):
        init_repo.write_plugin_root_pointer(repo)
    assert outside.read_text(encoding="utf-8") == "KEEP\n"

    # Pre-existing user-authored .mycelium/helper.py is preserved (never clobbered),
    # and --install-launcher reports non-zero exit code on refusal.
    launcher.unlink()
    user_script = "#!/usr/bin/env python3\n# user custom script\nprint('mine')\n"
    launcher.write_text(user_script, encoding="utf-8")
    with pytest.raises(ValueError, match="non-Mycelium"):
        mh.write_helper_launcher(repo)
    assert launcher.read_text(encoding="utf-8") == user_script
    cli_fail = subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "mycelium_helper.py"), "--install-launcher", str(repo)],
        capture_output=True, text=True, timeout=20, check=False,
    )
    assert cli_fail.returncode != 0 and "non-Mycelium" in cli_fail.stderr
    assert launcher.read_text(encoding="utf-8") == user_script

    # SessionStart also preserves user-authored .mycelium/helper.py without crashing.
    proc_user = subprocess.run(
        ["bash", str(HOOKS_DIR / "mycelium-health.sh")],
        cwd=str(repo), input=payload, text=True, capture_output=True, env=env, timeout=30, check=False,
    )
    assert proc_user.returncode == 0, proc_user.stderr
    assert launcher.read_text(encoding="utf-8") == user_script

    # Refreshing an older Mycelium-managed shim preserves existing file permissions.
    launcher.write_text("#!/usr/bin/env python3\n# mycelium-helper-shim:v0\n", encoding="utf-8")
    launcher.chmod(0o600)
    assert mh.write_helper_launcher(repo) is True
    assert (launcher.stat().st_mode & 0o777) == 0o600
    assert mh.write_helper_launcher(repo) is False
    launcher.chmod(0o755)
    launcher.write_text("#!/usr/bin/env python3\n# mycelium-helper-shim:v0\n", encoding="utf-8")
    assert mh.write_helper_launcher(repo) is True
    assert (launcher.stat().st_mode & 0o777) == 0o755

    # SessionStart also repairs a truncated managed launcher (header-only drift).
    launcher.write_text("#!/usr/bin/env python3\n# mycelium-helper-shim:v1\n", encoding="utf-8")
    proc_repair = subprocess.run(
        ["bash", str(HOOKS_DIR / "mycelium-health.sh")],
        cwd=str(repo), input=payload, text=True, capture_output=True, env=env, timeout=30, check=False,
    )
    assert proc_repair.returncode == 0, proc_repair.stderr
    assert launcher.read_bytes() == mh.LAUNCHER_SHIM_BYTES

    # Custom MYCELIUM_STATE_DIR override does not touch repo/.mycelium/helper.py.
    launcher.unlink()
    custom_env = dict(env, MYCELIUM_STATE_DIR=".mycelium-custom")
    proc_custom = subprocess.run(
        ["bash", str(HOOKS_DIR / "mycelium-health.sh")],
        cwd=str(repo), input=payload, text=True, capture_output=True, env=custom_env, timeout=30, check=False,
    )
    assert proc_custom.returncode == 0, proc_custom.stderr
    assert not launcher.exists()


def test_migrate_existing_repos_preflights_and_reports_helper_launcher(tmp_path: Path) -> None:
    import migrate_existing_repos as mig

    repo = tmp_path / "mig-repo"
    repo.mkdir()
    init_repo.create_directory_structure(repo)
    init_repo.create_living_layer(repo)
    init_repo.create_agent_guidance(repo)
    init_repo.create_todo_list(repo)
    launcher = repo / ".mycelium" / "helper.py"
    assert launcher.is_file()

    # Dry-run detects missing helper.py even when plugin-root and everything else are current.
    launcher.unlink()
    dry = mig.migrate_one(repo, dry_run=True)
    assert dry["Runtime state migration"] == "applied"
    assert not launcher.exists()

    # Preflight refuses a user-authored helper.py BEFORE modifying guidance files.
    user_script = "#!/usr/bin/env python3\nprint('keep')\n"
    launcher.write_text(user_script, encoding="utf-8")
    (repo / "MYCELIUM.md").write_text("# old guidance\n", encoding="utf-8")
    with pytest.raises(ValueError, match="non-Mycelium"):
        mig.migrate_one(repo, dry_run=False)
    assert (repo / "MYCELIUM.md").read_text(encoding="utf-8") == "# old guidance\n"
    assert launcher.read_text(encoding="utf-8") == user_script


def test_launcher_runs_under_system_python_floor(tmp_path: Path) -> None:
    """Verify the launcher and dispatcher stay compatible with Apple's /usr/bin/python3 (3.9)."""
    sys_py = Path("/usr/bin/python3")
    if not sys_py.is_file():
        pytest.skip("/usr/bin/python3 not present")
    repo = _make_repo(tmp_path)
    res = subprocess.run(
        [str(sys_py), str(repo / ".mycelium" / "helper.py"), "--list"],
        cwd=str(repo), capture_output=True, text=True, timeout=20, check=False,
    )
    assert res.returncode == 0, res.stderr
    assert "record_living_entry" in res.stdout


def test_helper_fallback_scan_stays_linear_on_repeated_quoted_args(tmp_path: Path) -> None:
    """Non-Python segments mentioning `helper.py` must not trigger quadratic regex retries."""
    import time

    repo = _make_repo(tmp_path)
    times: dict[int, float] = {}
    for n in (400, 1600):
        cmd = "echo helper.py " + '"$x" ' * n
        best = float("inf")
        for _ in range(3):
            t0 = time.process_time()
            assert ev._unproven_analysis_candidates(cmd, repo) == []
            best = min(best, time.process_time() - t0)
        times[n] = best
    # 4x input should stay well below quadratic (16x) and well under 0.5s CPU.
    assert times[1600] < 0.5, times
    if times[400] > 0.002:
        assert times[1600] / times[400] < 8.0, times

    # Extractor helper-launcher recognition must also work under PYTHONSAFEPATH=1.
    safe_env = dict(os.environ, PYTHONSAFEPATH="1")
    safe_proc = subprocess.run(
        [
            sys.executable,
            str(EXTRACTOR),
            "--cwd", str(repo),
            "--ts", "2026-12-19T12:00:00Z",
            "--bash-cmd", "python3 .mycelium/helper.py claim_ledger verify",
            "--bash-exit", "0",
            "--repo-root", str(repo),
            "--check-execution",
        ],
        capture_output=True, text=True, env=safe_env, timeout=30, check=False,
    )
    assert safe_proc.returncode == 1, safe_proc.stderr


def test_health_reopen_does_not_overwrite_tampered_helper_launcher(tmp_path: Path) -> None:
    """PostToolUse reopens (`source='reopen'`) must NOT run `seed:helper` and overwrite
    a modified `.mycelium/helper.py` before `--append-to` extraction runs, whereas a real
    `SessionStart` (`source='startup'`) repairs a drifted managed launcher."""
    repo = _make_repo(tmp_path)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    launcher = repo / ".mycelium" / "helper.py"
    tampered = mh.LAUNCHER_SHIM_BYTES + b"\n# modified after SessionStart\n"
    launcher.write_bytes(tampered)

    reopen_payload = json.dumps({"cwd": str(repo), "session_id": "sid-reopen", "source": "reopen"})
    bash_bin = "/bin/bash" if Path("/bin/bash").is_file() else "bash"
    res_reopen = subprocess.run(
        [bash_bin, str(HOOKS_DIR / "mycelium-health.sh")],
        input=reopen_payload,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert res_reopen.returncode == 0, res_reopen.stderr
    assert launcher.read_bytes() == tampered

    startup_payload = json.dumps({"cwd": str(repo), "session_id": "sid-startup", "source": "startup"})
    res_startup = subprocess.run(
        [bash_bin, str(HOOKS_DIR / "mycelium-health.sh")],
        input=startup_payload,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert res_startup.returncode == 0, res_startup.stderr
    assert launcher.read_bytes() == mh.LAUNCHER_SHIM_BYTES


def test_session_start_succeeds_even_if_helper_module_is_missing(tmp_path: Path) -> None:
    """A partial installation missing mycelium_helper.py must not abort SessionStart."""
    import shutil

    repo = tmp_path / "partial-repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / ".living").mkdir()
    (repo / ".living" / "learnings.md").write_text("# Learnings\n", encoding="utf-8")
    (repo / ".living" / "decisions.md").write_text("# Decisions\n", encoding="utf-8")
    (repo / ".living" / "conventions.md").write_text("# Conventions\n", encoding="utf-8")

    # Copy hooks/ into an isolated directory whose sibling scripts/ lacks mycelium_helper.py.
    fake_core = tmp_path / "partial_core"
    shutil.copytree(HOOKS_DIR, fake_core / "hooks")
    (fake_core / "scripts").mkdir()
    state_script = fake_core / "hooks" / "mycelium_hook_state.py"
    res = subprocess.run(
        [
            sys.executable, "-I", "-S", str(state_script),
            "1234", "claude", "ok", "sid-partial",
            str(repo), "", "", "", str(tmp_path),
            "prepare:bootstrap", "prepare:write", "select:create", "marker", "owner", "seed:helper",
        ],
        capture_output=True, text=True, timeout=20, check=False,
    )
    assert res.returncode == 0, res.stderr
    # All 6 ops including seed:helper emitted ok (never aborted on ModuleNotFoundError).
    records = res.stdout.split("\x00")
    assert "fail" not in records, records
    assert "end" in records, records


def test_documented_helper_launcher_snippets_match_allowlist_and_suppress_analysis(
    tmp_path: Path,
) -> None:
    """Every `python3 .mycelium/helper.py <name>` snippet in shipped skills, templates,
    and references must resolve in ALLOWED_HELPERS, review-report validation stays on
    the active skill bundle, and newly allowlisted helpers suppress execution checks."""
    import re

    rx = re.compile(r"python3\s+\.mycelium/helper\.py\s+([A-Za-z0-9_.-]+)")
    roots = [
        PLUGIN_ROOT / "skills" / "core" / "templates",
        PLUGIN_ROOT / "skills" / "core" / "references",
        *(p for p in (PLUGIN_ROOT / "skills").glob("*/SKILL.md")),
    ]
    text_suffixes = {".md", ".template"}
    found: list[tuple[str, str]] = []
    for root in roots:
        paths = [root] if root.is_file() else sorted(root.rglob("*"))
        for path in paths:
            if not path.is_file() or path.suffix not in text_suffixes:
                continue
            rel_parts = path.relative_to(PLUGIN_ROOT).parts
            if any(part == "__pycache__" or part.startswith(".") for part in rel_parts):
                continue
            rel = "/".join(rel_parts)
            text = path.read_text(encoding="utf-8")
            for match in rx.finditer(text):
                token = match.group(1)
                if token.startswith("<") or token in mh.LAUNCHER_META_FLAGS:
                    continue
                found.append((rel, token))
                norm = mh.normalize_helper_name(token)
                assert norm in mh.ALLOWED_HELPERS, (
                    f"{rel} references unknown helper {token!r}"
                )

    assert len(found) >= 20, f"expected >=20 documented launcher snippets, got {len(found)}"
    seen_helpers = {mh.normalize_helper_name(tok) for _, tok in found}
    for expected in (
        "claim_ledger",
        "data_contract_check",
        "dataset_source_check",
        "export_declared_steps",
        "federated_recall",
        "hardening_queue",
        "lineage_index",
        "recall_attribution",
        "recall_lessons",
        "record_living_entry",
        "setup_claude_science",
        "setup_linters",
        "setup_workflow",
        "upsert_registry_row",
        "upsert_table_row",
        "validate_structure",
    ):
        assert expected in seen_helpers, f"{expected} missing from documented launcher snippets"

    # Documented ownership header must match LAUNCHER_SHIM_VERSION verbatim everywhere.
    expected_header = f"# {mh.LAUNCHER_SHIM_VERSION}"
    for doc in (
        PLUGIN_ROOT / "skills" / "core" / "SKILL.md",
        PLUGIN_ROOT / "skills" / "core" / "templates" / "MYCELIUM.md.template",
        PLUGIN_ROOT / "skills" / "analyze" / "SKILL.md",
        PLUGIN_ROOT / "skills" / "ingest" / "SKILL.md",
        PLUGIN_ROOT / "skills" / "report" / "SKILL.md",
        PLUGIN_ROOT / "skills" / "harden" / "SKILL.md",
        PLUGIN_ROOT / "skills" / "transfer" / "SKILL.md",
        PLUGIN_ROOT / "skills" / "core" / "references" / "data-contract-check.md",
    ):
        assert expected_header in doc.read_text(encoding="utf-8"), doc

    # Active-bundle invariants: review-report validator and convention-pack upgrade
    # checks must route through the active skill bundle, never .mycelium/helper.py.
    for review_doc in (
        PLUGIN_ROOT / "skills" / "review" / "SKILL.md",
        PLUGIN_ROOT / "skills" / "core" / "references" / "review" / "synthesis.md",
        PLUGIN_ROOT / "skills" / "core" / "references" / "review" / "report-template.md",
    ):
        assert ".mycelium/helper.py validate_review_report" not in review_doc.read_text(
            encoding="utf-8"
        ), review_doc
    report_skill = (PLUGIN_ROOT / "skills" / "report" / "SKILL.md").read_text(encoding="utf-8")
    assert ".mycelium/helper.py install_convention" not in report_skill
    assert "--name report-generator --target-dir ." in report_skill

    # Newly added allowlist helpers must suppress analysis classification via extractor.
    repo = _make_repo(tmp_path)
    for helper_name in ("dataset_source_check", "federated_recall", "recall_attribution"):
        proc = _run_extractor(
            repo, f"python3 .mycelium/helper.py {helper_name} --help", "--check-execution"
        )
        assert proc.returncode == 1, (helper_name, proc.stdout, proc.stderr)


def _run_state_check_helper(
    repo: Path,
    *,
    requested_state: str = "",
    shared_state: str = "",
    state_script: Path | None = None,
) -> tuple[int, dict[str, str], list[str]]:
    script = state_script or (HOOKS_DIR / "mycelium_hook_state.py")
    res = subprocess.run(
        [
            sys.executable, "-I", "-S", str(script),
            "1234", "claude", "ok", "sid-check",
            str(repo), "", shared_state, requested_state, str(PLUGIN_ROOT),
            "check:helper",
        ],
        capture_output=True, text=True, timeout=20, check=False,
    )
    fields = res.stdout.split("\x00")
    assigned: dict[str, str] = {}
    i = 0
    while i < len(fields):
        if fields[i] == "set" and i + 2 < len(fields):
            assigned[fields[i + 1]] = fields[i + 2]
            i += 3
        else:
            i += 1
    return res.returncode, assigned, fields


def test_check_helper_state_op_verifies_and_fails_closed(tmp_path: Path) -> None:
    """`mycelium_hook_state.py` `check:helper` emits MYCELIUM_HELPER_VERIFIED=true
    only when `.mycelium/helper.py` is SHA-256 verified and dispatches to THIS active
    plugin install; all tampered, symlinked, stale-bundle, or custom-state-dir cases
    fail closed to `false` without aborting the batch."""
    import shutil

    repo = _make_repo(tmp_path)

    # Positive: seeded launcher pointing to active PLUGIN_ROOT verifies cleanly.
    rc, assigned, fields = _run_state_check_helper(repo)
    assert rc == 0 and "fail" not in fields and "end" in fields
    assert assigned.get("MYCELIUM_HELPER_VERIFIED") == "true"

    # Negative 1: custom MYCELIUM_STATE_DIR override pointing elsewhere fails closed.
    custom_dir = repo / ".mycelium-alt"
    custom_dir.mkdir()
    _, assigned, _ = _run_state_check_helper(repo, requested_state=str(custom_dir))
    assert assigned.get("MYCELIUM_HELPER_VERIFIED") == "false"

    # Negative 1b: symlinked ancestor in MYCELIUM_STATE_DIR, raw `..` traversal
    # across a symlink (`alias/../.mycelium`), or symlinked MYCELIUM_SHARED_STATE_DIR
    # pointing back to .mycelium must fail closed even though os.stat agrees with .mycelium.
    alias_dir = repo / "alias"
    alias_dir.symlink_to(repo)
    _, assigned, _ = _run_state_check_helper(repo, requested_state="alias/.mycelium")
    assert assigned.get("MYCELIUM_HELPER_VERIFIED") == "false"
    other_child = repo / "other" / "child"
    other_child.mkdir(parents=True)
    alias_child = repo / "alias_child"
    alias_child.symlink_to(other_child)
    _, assigned, _ = _run_state_check_helper(repo, requested_state="alias_child/../.mycelium")
    assert assigned.get("MYCELIUM_HELPER_VERIFIED") == "false"
    shared_link = repo / ".mycelium-link"
    shared_link.symlink_to(repo / ".mycelium")
    _, assigned, _ = _run_state_check_helper(repo, shared_state=str(shared_link))
    assert assigned.get("MYCELIUM_HELPER_VERIFIED") == "false"

    # Negative 1b2: inherited MYCELIUM_SHARED_STATE_DIR pointing elsewhere must still
    # fail closed when `prepare:read-only` precedes `check:helper` in the same batch.
    batched_res = subprocess.run(
        [
            sys.executable, "-I", "-S", str(HOOKS_DIR / "mycelium_hook_state.py"),
            "1234", "claude", "ok", "sid-batched-shared",
            str(repo), "", str(custom_dir), "", str(PLUGIN_ROOT),
            "prepare:read-only", "check:helper",
        ],
        capture_output=True, text=True, timeout=20, check=False,
    )
    assert batched_res.returncode == 0, batched_res.stderr
    b_fields = batched_res.stdout.split("\x00")
    b_assigned: dict[str, str] = {}
    bi = 0
    while bi < len(b_fields):
        if b_fields[bi] == "set" and bi + 2 < len(b_fields):
            b_assigned[b_fields[bi + 1]] = b_fields[bi + 2]
            bi += 3
        else:
            bi += 1
    assert b_assigned.get("MYCELIUM_HELPER_VERIFIED") == "false"

    # Negative 1c: symlinked plugin-root alias or `..` traversal pointing to active PLUGIN_ROOT
    # must fail closed.
    plugin_alias = tmp_path / "plugin_alias"
    plugin_alias.symlink_to(PLUGIN_ROOT)
    (repo / ".mycelium" / "plugin-root").write_text(f"{plugin_alias}\n", encoding="utf-8")
    _, assigned, _ = _run_state_check_helper(repo)
    assert assigned.get("MYCELIUM_HELPER_VERIFIED") == "false"
    (repo / ".mycelium" / "plugin-root").write_text(f"{PLUGIN_ROOT}/skills/..\n", encoding="utf-8")
    _, assigned, _ = _run_state_check_helper(repo)
    assert assigned.get("MYCELIUM_HELPER_VERIFIED") == "false"
    (repo / ".mycelium" / "plugin-root").write_text(f"{PLUGIN_ROOT}\n", encoding="utf-8")

    # Negative 2: stale plugin-root pointing to a DIFFERENT valid Mycelium install fails closed.
    other_bundle = tmp_path / "other_mycelium"
    (other_bundle / ".claude-plugin").mkdir(parents=True)
    (other_bundle / ".claude-plugin" / "plugin.json").write_text('{"name":"mycelium"}\n')
    (other_bundle / "skills" / "core" / "scripts").mkdir(parents=True)
    shutil.copy2(
        SCRIPTS_DIR / "mycelium_helper.py",
        other_bundle / "skills" / "core" / "scripts" / "mycelium_helper.py",
    )
    (repo / ".mycelium" / "plugin-root").write_text(f"{other_bundle}\n", encoding="utf-8")
    _, assigned, _ = _run_state_check_helper(repo)
    assert assigned.get("MYCELIUM_HELPER_VERIFIED") == "false"
    (repo / ".mycelium" / "plugin-root").write_text(f"{PLUGIN_ROOT}\n", encoding="utf-8")

    # Negative 3: tampered helper.py (even +1 byte) fails closed.
    launcher = repo / ".mycelium" / "helper.py"
    launcher.write_bytes(mh.LAUNCHER_SHIM_BYTES + b"\n")
    _, assigned, _ = _run_state_check_helper(repo)
    assert assigned.get("MYCELIUM_HELPER_VERIFIED") == "false"

    # Negative 4: symlinked helper.py (pointing to identical bytes) fails closed.
    decoy = tmp_path / "decoy_helper.py"
    decoy.write_bytes(mh.LAUNCHER_SHIM_BYTES)
    launcher.unlink()
    launcher.symlink_to(decoy)
    _, assigned, _ = _run_state_check_helper(repo)
    assert assigned.get("MYCELIUM_HELPER_VERIFIED") == "false"

    # Negative 5: missing helper.py fails closed.
    launcher.unlink()
    _, assigned, _ = _run_state_check_helper(repo)
    assert assigned.get("MYCELIUM_HELPER_VERIFIED") == "false"

    # Negative 6: partial install missing mycelium_helper.py fails closed without crashing.
    mh.write_helper_launcher(repo)
    partial_core = tmp_path / "partial_core_check"
    shutil.copytree(HOOKS_DIR, partial_core / "hooks")
    (partial_core / "scripts").mkdir()
    rc, assigned, fields = _run_state_check_helper(
        repo, state_script=partial_core / "hooks" / "mycelium_hook_state.py"
    )
    assert rc == 0 and "fail" not in fields and "end" in fields
    assert assigned.get("MYCELIUM_HELPER_VERIFIED") == "false"


def test_stop_and_post_action_hooks_prefer_verified_helper_and_fail_closed(
    tmp_path: Path,
) -> None:
    """Both mycelium-post-action.sh and mycelium-stop-check.sh emit verified
    `.mycelium/helper.py <name>` commands (even when the repo path has spaces),
    and fail closed to direct bundled scripts whenever helper.py is missing,
    tampered, or points at a different install."""
    import re
    import shlex

    repo = tmp_path / "mycelium spaced repo"
    (repo / ".living" / "findings").mkdir(parents=True)
    (repo / ".living" / "learnings.md").write_text("# Learnings\n\n", encoding="utf-8")
    (repo / ".living" / "decisions.md").write_text("# Decisions\n\n", encoding="utf-8")
    (repo / ".living" / "conventions.md").write_text("# Conventions\n\n", encoding="utf-8")
    (repo / "analysis" / "demo").mkdir(parents=True)
    (repo / "analysis" / "demo" / "fit.py").write_text("print('fit')\n", encoding="utf-8")
    (repo / "analysis" / "demo" / "dvc.yaml").write_text("stages: {}\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@e.invalid"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "t"], check=True)
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)

    bash_bin = "/bin/bash" if Path("/bin/bash").is_file() else "bash"
    sid = "sid-hook-helper"
    env = dict(os.environ, MYCELIUM_HOOK_HOST="codex", MYCELIUM_KNOWLEDGE_AUDIT_WAIT="1")

    def run_hook(name: str, payload: dict) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [bash_bin, str(HOOKS_DIR / name)],
            cwd=str(repo),
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            env=env,
            timeout=30,
            check=False,
        )

    # 1. SessionStart seeds .mycelium/plugin-root and .mycelium/helper.py.
    start = run_hook("mycelium-health.sh", {"session_id": sid, "cwd": str(repo), "source": "startup"})
    assert start.returncode == 0, start.stderr
    assert (repo / ".mycelium" / "helper.py").read_bytes() == mh.LAUNCHER_SHIM_BYTES

    # 2. PostToolUse (mycelium-post-action.sh) emits verified helper.py for all directives.
    pa = run_hook(
        "mycelium-post-action.sh",
        {
            "session_id": sid,
            "cwd": str(repo),
            "tool_name": "Bash",
            "tool_use_id": "call-1",
            "tool_input": {"command": f"{shlex.quote(sys.executable)} analysis/demo/fit.py"},
            "tool_response": {"exit_code": 0, "stdout": "fit\n"},
        },
    )
    assert pa.returncode == 0, pa.stderr
    ctx = json.loads(pa.stdout)["hookSpecificOutput"]["additionalContext"]
    for helper_name in (
        "record_living_entry",
        "upsert_registry_row",
        "upsert_table_row",
        "setup_workflow",
    ):
        assert f".mycelium/helper.py' {helper_name}" in ctx, (helper_name, ctx)
    for raw_script in (
        "skills/core/scripts/record_living_entry.py",
        "skills/core/scripts/upsert_registry_row.py",
        "skills/core/scripts/upsert_table_row.py",
        "skills/core/scripts/setup_workflow.py",
    ):
        assert raw_script not in ctx, (raw_script, ctx)

    # 3. DVC export directive emits helper.py AND copy-pasting it suppresses duplicate reminder
    #    even with spaces in the repository path.
    (repo / ".living" / "workflow.json").write_text('{"tool": "dvc"}\n', encoding="utf-8")
    pa_dvc = run_hook(
        "mycelium-post-action.sh",
        {
            "session_id": sid,
            "cwd": str(repo),
            "tool_name": "Bash",
            "tool_use_id": "call-2",
            "tool_input": {"command": "dvc repro analysis/demo/dvc.yaml"},
            "tool_response": {"exit_code": 0, "stdout": ""},
        },
    )
    assert pa_dvc.returncode == 0, pa_dvc.stderr
    dvc_ctx = json.loads(pa_dvc.stdout)["hookSpecificOutput"]["additionalContext"]
    assert "DECLARED STEPS:" in dvc_ctx
    assert ".mycelium/helper.py' export_declared_steps" in dvc_ctx
    assert "skills/core/scripts/export_declared_steps.py" not in dvc_ctx
    m_exp = re.search(r"(python3 [^\n]+?export_declared_steps --root [^\n]+? dvc)(?= \()", dvc_ctx)
    assert m_exp, dvc_ctx
    for candidate_export in (
        f"dvc repro analysis/demo/dvc.yaml && {m_exp.group(1)}",
        f'dvc repro analysis/demo/dvc.yaml && python3 "{repo}/.mycelium/helper.py" export_declared_steps --root "{repo}" dvc',
        f"dvc repro analysis/demo/dvc.yaml && python3 '{repo}/.mycelium/helper.py' export_declared_steps --root '{repo}' dvc",
        f"dvc repro analysis/demo/dvc.yaml && python3 $'{repo}/.mycelium/helper.py' export_declared_steps --root $'{repo}' dvc",
        'dvc repro analysis/demo/dvc.yaml && python3 "/tmp/the \\"demo\\" repo/.mycelium/helper.py" export_declared_steps --root "/tmp/the \\"demo\\" repo" dvc',
        "dvc repro analysis/demo/dvc.yaml && python3 '/tmp/it'\"'\"'s here/.mycelium/helper.py' export_declared_steps --root '/tmp/it'\"'\"'s here' dvc",
    ):
        pa_dvc_done = run_hook(
            "mycelium-post-action.sh",
            {
                "session_id": sid,
                "cwd": str(repo),
                "tool_name": "Bash",
                "tool_use_id": "call-3",
                "tool_input": {"command": candidate_export},
                "tool_response": {"exit_code": 0, "stdout": ""},
            },
        )
        assert pa_dvc_done.returncode == 0, pa_dvc_done.stderr
        assert "DECLARED STEPS:" not in pa_dvc_done.stdout, (candidate_export, pa_dvc_done.stdout)

    # Lookalike script suffix `my_helper.py` and heredoc examples must NOT suppress
    # the DVC export reminder.
    for non_export_cmd in (
        "dvc repro analysis/demo/dvc.yaml && python3 my_helper.py export_declared_steps dvc",
        "dvc repro analysis/demo/dvc.yaml\ncat > repeat.sh <<'END'\npython3 .mycelium/helper.py export_declared_steps dvc\nEND",
    ):
        pa_dvc_non = run_hook(
            "mycelium-post-action.sh",
            {
                "session_id": sid,
                "cwd": str(repo),
                "tool_name": "Bash",
                "tool_use_id": "call-3b",
                "tool_input": {"command": non_export_cmd},
                "tool_response": {"exit_code": 0, "stdout": ""},
            },
        )
        assert pa_dvc_non.returncode == 0, pa_dvc_non.stderr
        assert "DECLARED STEPS:" in pa_dvc_non.stdout, (non_export_cmd, pa_dvc_non.stdout)

    # 4. Stop block emits verified helper.py command that executes from both repo root
    #    and a subdirectory, and is suppressed by extract_data_lineage_event.
    (repo / "analysis" / "demo" / "fit.py").write_text("print('fit v2')\n", encoding="utf-8")
    stop = run_hook("mycelium-stop-check.sh", {"session_id": sid, "cwd": str(repo)})
    assert stop.returncode == 0, stop.stderr
    reason = json.loads(stop.stdout)["reason"]
    commands = re.findall(r"`([^`]*)`", reason)
    assert len(commands) == 1, reason
    cmd_str = commands[0]
    words = shlex.split(cmd_str)
    assert words[0] == "python3"
    assert Path(words[1]).name == "helper.py" and Path(words[1]).parent.name == ".mycelium"
    assert words[2:4] == ["record_living_entry", "learning"]
    assert "skills/core/scripts/record_living_entry.py" not in reason
    for run_cwd in (repo, repo / "analysis" / "demo"):
        ran = subprocess.run(
            cmd_str, shell=True, cwd=str(run_cwd), capture_output=True, text=True, timeout=30
        )
        assert ran.returncode == 0, (run_cwd, ran.stderr)
        assert "--title" in ran.stdout and "--why-it-matters" in ran.stdout
    exe_check = _run_extractor(repo, cmd_str, "--check-execution")
    assert exe_check.returncode == 1, (cmd_str, exe_check.stdout, exe_check.stderr)

    # 5. Tampering helper.py makes Stop and PostToolUse fail closed to direct bundled scripts.
    (repo / ".mycelium" / "helper.py").write_bytes(mh.LAUNCHER_SHIM_BYTES + b"# tampered\n")
    stop_fb = run_hook("mycelium-stop-check.sh", {"session_id": sid, "cwd": str(repo)})
    assert stop_fb.returncode == 0, stop_fb.stderr
    reason_fb = json.loads(stop_fb.stdout)["reason"]
    cmds_fb = re.findall(r"`([^`]*)`", reason_fb)
    assert len(cmds_fb) == 1, reason_fb
    words_fb = shlex.split(cmds_fb[0])
    assert Path(words_fb[1]).name == "record_living_entry.py"
    ran_fb = subprocess.run(
        cmds_fb[0], shell=True, cwd=str(repo), capture_output=True, text=True, timeout=30
    )
    assert ran_fb.returncode == 0, ran_fb.stderr

    pa_dvc_fb = run_hook(
        "mycelium-post-action.sh",
        {
            "session_id": sid,
            "cwd": str(repo),
            "tool_name": "Bash",
            "tool_use_id": "call-4",
            "tool_input": {"command": "dvc repro analysis/demo/dvc.yaml"},
            "tool_response": {"exit_code": 0, "stdout": ""},
        },
    )
    assert pa_dvc_fb.returncode == 0, pa_dvc_fb.stderr
    assert "export_declared_steps.py" in pa_dvc_fb.stdout
    assert ".mycelium/helper.py export_declared_steps" not in pa_dvc_fb.stdout


def test_unicode_checkout_stop_command_under_c_locale_produces_zero_skips(
    tmp_path: Path,
) -> None:
    """Under LC_ALL=C, a Unicode checkout path must be quoted with POSIX single
    quotes (never bash `$'...'` ANSI-C escapes) so both bash execution and
    extract_data_lineage_event.py suppress the printed helper command cleanly."""
    import re

    repo = tmp_path / "café research"
    (repo / ".living" / "findings").mkdir(parents=True)
    (repo / ".living" / "learnings.md").write_text("# Learnings\n\n", encoding="utf-8")
    (repo / ".living" / "decisions.md").write_text("# Decisions\n\n", encoding="utf-8")
    (repo / ".living" / "conventions.md").write_text("# Conventions\n\n", encoding="utf-8")
    (repo / "analysis").mkdir(parents=True)
    (repo / "analysis" / "fit.py").write_text("print('v1')\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@e.invalid"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "t"], check=True)
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)

    bash_bin = "/bin/bash" if Path("/bin/bash").is_file() else "bash"
    sid = "sid-c-locale"
    c_env = dict(
        os.environ,
        LC_ALL="C",
        MYCELIUM_HOOK_HOST="codex",
        MYCELIUM_KNOWLEDGE_AUDIT_WAIT="1",
    )

    def run_hook(name: str, payload: dict) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [bash_bin, str(HOOKS_DIR / name)],
            cwd=str(repo),
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            env=c_env,
            timeout=30,
            check=False,
        )

    assert run_hook("mycelium-health.sh", {"session_id": sid, "cwd": str(repo), "source": "startup"}).returncode == 0
    (repo / "analysis" / "fit.py").write_text("print('v2')\n", encoding="utf-8")
    assert run_hook(
        "mycelium-activity-tracker.sh",
        {
            "session_id": sid,
            "cwd": str(repo),
            "tool_name": "Edit",
            "tool_input": {"file_path": str(repo / "analysis" / "fit.py")},
            "tool_response": {"success": True},
        },
    ).returncode == 0

    stop = run_hook("mycelium-stop-check.sh", {"session_id": sid, "cwd": str(repo)})
    assert stop.returncode == 0, stop.stderr
    reason = json.loads(stop.stdout)["reason"]
    commands = re.findall(r"`([^`]*)`", reason)
    assert len(commands) == 1, reason
    cmd_str = commands[0]
    assert "$'" not in cmd_str, cmd_str
    assert ".mycelium/helper.py' record_living_entry" in cmd_str, cmd_str

    ran = subprocess.run(
        [bash_bin, "-c", cmd_str],
        cwd=str(repo),
        capture_output=True,
        text=True,
        env=c_env,
        timeout=30,
        check=False,
    )
    assert ran.returncode == 0, ran.stderr
    assert "--title" in ran.stdout

    ev_out = tmp_path / "c_locale_events.ndjson"
    app = subprocess.run(
        [
            sys.executable,
            str(EXTRACTOR),
            "--cwd", str(repo),
            "--ts", "2026-12-20T12:00:00Z",
            "--bash-cmd", cmd_str,
            "--bash-exit", "0",
            "--repo-root", str(repo),
            "--append-to", str(ev_out),
        ],
        capture_output=True,
        text=True,
        env=c_env,
        timeout=30,
        check=False,
    )
    assert app.returncode == 0, app.stderr
    assert not ev_out.exists() or ev_out.read_text(encoding="utf-8").strip() == ""
