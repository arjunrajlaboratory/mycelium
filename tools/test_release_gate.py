"""Tests for the release gate (issue #67). Pure logic only — the validation
ladder is exercised through a stub runner, never by running real suites."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPT = Path(__file__).with_name("release_gate.py")
SPEC = importlib.util.spec_from_file_location("release_gate", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
gate = importlib.util.module_from_spec(SPEC)
sys.modules["release_gate"] = gate
SPEC.loader.exec_module(gate)


def _repo(tmp_path: Path, version: str = "0.7.0",
          codex_version: str | None = None,
          marketplace_version: str | None = None,
          changelog: str | None = None) -> Path:
    repo = tmp_path / "repo"
    (repo / ".claude-plugin").mkdir(parents=True)
    (repo / ".codex-plugin").mkdir(parents=True)
    (repo / ".claude-plugin" / "plugin.json").write_text(
        json.dumps({"name": "mycelium", "version": version})
    )
    (repo / ".claude-plugin" / "marketplace.json").write_text(
        json.dumps(
            {"name": "mycelium",
             "metadata": {"version": marketplace_version or version}}
        )
    )
    (repo / ".codex-plugin" / "plugin.json").write_text(
        json.dumps({"name": "mycelium",
                    "version": codex_version or version})
    )
    (repo / "CHANGELOG.md").write_text(
        changelog
        if changelog is not None
        else f"# Changelog\n\n## [{version}] - 2026-08-08\n\n- entry\n"
    )
    return repo


def _result(returncode: int = 0, stdout: str = "", stderr: str = ""):
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


# ---------- version agreement ----------


def test_versions_agree_without_cachebuster(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    assert gate.check_versions(repo, "0.7.0") is None


def test_versions_accept_valid_codex_cachebuster(tmp_path: Path) -> None:
    repo = _repo(tmp_path, codex_version="0.7.0+codex.20260808a")
    assert gate.check_versions(repo, "0.7.0") == "codex.20260808a"


@pytest.mark.parametrize(
    "codex_version",
    ["0.7.0+codex.", "0.7.0+build.1", "0.7.0+", "0.7.1+codex.x", "0.7.1"],
)
def test_versions_reject_divergent_or_malformed_codex(
    tmp_path: Path, codex_version: str
) -> None:
    repo = _repo(tmp_path, codex_version=codex_version)
    with pytest.raises(gate.GateFailure):
        gate.check_versions(repo, "0.7.0")


def test_versions_reject_marketplace_drift(tmp_path: Path) -> None:
    repo = _repo(tmp_path, marketplace_version="0.6.0")
    with pytest.raises(gate.GateFailure, match="marketplace"):
        gate.check_versions(repo, "0.7.0")


def test_versions_reject_claude_manifest_drift(tmp_path: Path) -> None:
    repo = _repo(tmp_path, version="0.6.0")
    (repo / ".claude-plugin" / "marketplace.json").write_text(
        json.dumps({"metadata": {"version": "0.7.0"}})
    )
    (repo / ".codex-plugin" / "plugin.json").write_text(
        json.dumps({"version": "0.7.0"})
    )
    with pytest.raises(gate.GateFailure, match="plugin.json"):
        gate.check_versions(repo, "0.7.0")


def test_versions_reject_non_semver_input(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    with pytest.raises(gate.GateFailure, match="semantic version"):
        gate.check_versions(repo, "v0.7")


# ---------- changelog ----------


def test_changelog_requires_dated_section(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    assert gate.check_changelog(repo, "0.7.0") == "2026-08-08"


@pytest.mark.parametrize(
    "changelog",
    [
        "# Changelog\n\n## [Unreleased]\n",
        "# Changelog\n\n## [0.7.0]\n",
        "# Changelog\n\n## [0.7.0] - soon\n",
    ],
)
def test_changelog_rejects_missing_or_undated_section(
    tmp_path: Path, changelog: str
) -> None:
    repo = _repo(tmp_path, changelog=changelog)
    with pytest.raises(gate.GateFailure, match="CHANGELOG"):
        gate.check_changelog(repo, "0.7.0")


# ---------- clean tree ----------


def test_dirty_tree_is_a_hard_failure(tmp_path: Path) -> None:
    repo = _repo(tmp_path)

    def runner(command, cwd):
        return _result(stdout="?? notes.md\n")

    with pytest.raises(gate.GateFailure, match="disposable clone"):
        gate.check_clean_tree(repo, runner)


# ---------- ladder ----------


def test_ladder_fails_fast_on_first_failing_command(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    report = gate.GateReport(version="0.7.0")
    calls: list[str] = []

    def runner(command, cwd):
        calls.append(" ".join(command))
        if len(calls) == 2:
            return _result(returncode=1, stderr="boom")
        return _result()

    with pytest.raises(gate.GateFailure, match="boom"):
        gate.run_ladder(repo, runner, False, report)
    assert len(calls) == 2  # nothing after the failure ran


def test_ladder_skips_knowledge_map_only_when_asked(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    with_km = gate.ladder_commands(repo, skip_knowledge_map=False)
    without_km = gate.ladder_commands(repo, skip_knowledge_map=True)
    rendered = ["knowledge_map" in " ".join(c) for c in with_km]
    assert any(
        "pytest" in " ".join(c) and "knowledge_map" in " ".join(c)
        and "--ignore" not in " ".join(c)
        for c in with_km
    )
    assert len(without_km) == len(with_km) - 1
    assert rendered  # sanity: commands rendered


# ---------- installed artifact comparison ----------


def _packaged_repo(tmp_path: Path) -> tuple[Path, Path]:
    repo = _repo(tmp_path)
    (repo / "skills" / "core").mkdir(parents=True)
    (repo / "skills" / "core" / "SKILL.md").write_text("skill\n")
    (repo / "hooks").mkdir()
    (repo / "hooks" / "hooks.json").write_text("{}\n")
    dispatcher = repo / "hooks" / "dispatch.sh"
    dispatcher.write_text("#!/bin/bash\n")
    dispatcher.chmod(0o755)
    install = tmp_path / "install"
    for relative in (
        "skills/core/SKILL.md",
        "hooks/hooks.json",
        "hooks/dispatch.sh",
        ".claude-plugin/plugin.json",
        ".claude-plugin/marketplace.json",
        ".codex-plugin/plugin.json",
    ):
        target = install / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((repo / relative).read_bytes())
        target.chmod((repo / relative).stat().st_mode & 0o777)
    return repo, install


def test_lost_executable_bit_in_install_fails(tmp_path: Path) -> None:
    """PR #72 round-5 P1: same bytes but a lost exec bit means every hook
    dispatch fails with permission denied — the gate must catch it."""
    repo, install = _packaged_repo(tmp_path)
    (install / "hooks" / "dispatch.sh").chmod(0o644)
    with pytest.raises(gate.GateFailure, match="mode mismatch"):
        gate.compare_installed(repo, install, gate.GateReport(version="0.7.0"))


def test_symlinked_installed_file_fails(tmp_path: Path) -> None:
    repo, install = _packaged_repo(tmp_path)
    real = install / "hooks" / "hooks.real"
    (install / "hooks" / "hooks.json").rename(real)
    (install / "hooks" / "hooks.json").symlink_to(real)
    with pytest.raises(gate.GateFailure, match="symlink in install"):
        gate.compare_installed(repo, install, gate.GateReport(version="0.7.0"))


def test_matching_installed_artifact_passes(tmp_path: Path) -> None:
    repo, install = _packaged_repo(tmp_path)
    report = gate.GateReport(version="0.7.0")
    gate.compare_installed(repo, install, report)
    assert any("installed-artifact" in name for name, _ in report.checks)


def test_stale_installed_artifact_fails(tmp_path: Path) -> None:
    repo, install = _packaged_repo(tmp_path)
    (install / "skills" / "core" / "SKILL.md").write_text("older content\n")
    with pytest.raises(gate.GateFailure, match="hash mismatch"):
        gate.compare_installed(repo, install, gate.GateReport(version="0.7.0"))


def test_missing_installed_file_fails(tmp_path: Path) -> None:
    repo, install = _packaged_repo(tmp_path)
    (install / "hooks" / "hooks.json").unlink()
    with pytest.raises(gate.GateFailure, match="missing in install"):
        gate.compare_installed(repo, install, gate.GateReport(version="0.7.0"))


def test_stale_extra_installed_file_fails(tmp_path: Path) -> None:
    """PR #72 P2: a reused install carrying a file removed from the
    candidate must fail — host smokes could execute the obsolete content."""
    repo, install = _packaged_repo(tmp_path)
    (install / "skills" / "core" / "obsolete_helper.py").write_text("old\n")
    with pytest.raises(gate.GateFailure, match="stale extra"):
        gate.compare_installed(repo, install, gate.GateReport(version="0.7.0"))


def test_generated_caches_are_exempt_on_both_sides(tmp_path: Path) -> None:
    """A leftover .pytest_cache (from a manual pytest run) is generated
    junk on either side of the comparison, like __pycache__ — it must not
    fail an otherwise identical artifact."""
    repo, install = _packaged_repo(tmp_path)
    source_cache = repo / "skills" / "core" / ".pytest_cache" / "v" / "cache"
    source_cache.mkdir(parents=True)
    (source_cache / "nodeids").write_text("[]\n")
    install_cache = install / "skills" / ".pytest_cache"
    install_cache.mkdir(parents=True)
    (install_cache / "CACHEDIR.TAG").write_text("tag\n")
    (install / "skills" / "core" / "stale.pyc").write_bytes(b"\x00")
    report = gate.GateReport(version="0.7.0")
    gate.compare_installed(repo, install, report)
    assert any("installed-artifact" in name for name, _ in report.checks)


def test_install_root_under_cache_named_ancestor_still_compares(
    tmp_path: Path,
) -> None:
    """PR #73 P2: cache membership must be computed from artifact-relative
    paths — an installed root living under a `.pytest_cache`-named ancestor
    must not exempt every installed file from the reverse comparison."""
    repo, install = _packaged_repo(tmp_path)
    nested_root = tmp_path / ".pytest_cache" / "install"
    nested_root.parent.mkdir()
    install.rename(nested_root)
    (nested_root / "skills" / "core" / "obsolete_helper.py").write_text("old\n")
    with pytest.raises(gate.GateFailure, match="stale extra"):
        gate.compare_installed(repo, nested_root, gate.GateReport(version="0.7.0"))


def test_pycache_in_install_is_tolerated(tmp_path: Path) -> None:
    repo, install = _packaged_repo(tmp_path)
    pycache = install / "skills" / "core" / "__pycache__"
    pycache.mkdir()
    (pycache / "mod.cpython-311.pyc").write_bytes(b"\x00")
    report = gate.GateReport(version="0.7.0")
    gate.compare_installed(repo, install, report)
    assert any("installed-artifact" in name for name, _ in report.checks)


# ---------- host audits ----------


def _audit_args(**overrides):
    base = {
        "claude_audit_evidence": None,
        "codex_audit_evidence": None,
        "antigravity_cli_audit_evidence": None,
        "antigravity_app_audit_evidence": None,
        "waive_antigravity_app_audit": None,
        "waive_host_audits": None,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def test_host_audits_required_without_waiver() -> None:
    with pytest.raises(gate.GateFailure, match="required release step"):
        gate.resolve_host_audits(_audit_args(), gate.GateReport(version="0.7.0"))


def test_waiver_is_recorded(tmp_path: Path) -> None:
    report = gate.GateReport(version="0.7.0")
    gate.resolve_host_audits(
        _audit_args(waive_host_audits="hosts audited in PR #70"), report
    )
    assert report.host_audit.startswith("WAIVED")


def test_waiver_and_evidence_are_mutually_exclusive(tmp_path: Path) -> None:
    evidence = tmp_path / "claude.md"
    evidence.write_text("evidence\n")
    with pytest.raises(gate.GateFailure, match="pass it alone"):
        gate.resolve_host_audits(
            _audit_args(
                waive_host_audits="x", claude_audit_evidence=str(evidence)
            ),
            gate.GateReport(version="0.7.0"),
        )


# What a passing agy approval A/B prints (antigravity-cli.md, Approvals).
AGY_EVIDENCE = (
    "agy 1.5.30\naccept-edits PASS\nauto PASS\napproval A/B PASS\n"
    "installed wrapper matches the candidate True\nhook check PASS\n"
)


def _evidence(tmp_path: Path, *names: str) -> dict[str, str]:
    paths = {}
    for name in names:
        path = tmp_path / f"{name}.md"
        path.write_text(AGY_EVIDENCE if name == "antigravity_cli" else "evidence\n")
        paths[f"{name}_audit_evidence"] = str(path)
    return paths


def test_antigravity_cli_audit_is_required(tmp_path: Path) -> None:
    args = _audit_args(
        **_evidence(tmp_path, "claude", "codex", "antigravity_app")
    )
    with pytest.raises(gate.GateFailure,
                       match="--antigravity-cli-audit-evidence"):
        gate.resolve_host_audits(args, gate.GateReport(version="0.7.0"))


def test_antigravity_app_audit_needs_evidence_or_its_own_waiver(
    tmp_path: Path,
) -> None:
    evidence = _evidence(tmp_path, "claude", "codex", "antigravity_cli")
    with pytest.raises(gate.GateFailure,
                       match="--antigravity-app-audit-evidence"):
        gate.resolve_host_audits(
            _audit_args(**evidence), gate.GateReport(version="0.7.0")
        )

    report = gate.GateReport(version="0.7.0")
    gate.resolve_host_audits(
        _audit_args(**evidence,
                    waive_antigravity_app_audit="App 2.38.1 unchanged since 0.11.0"),
        report,
    )
    assert "Antigravity CLI: " in report.host_audit
    assert "Antigravity App: WAIVED: App 2.38.1 unchanged since 0.11.0" in report.host_audit


def test_all_four_host_audits_are_recorded(tmp_path: Path) -> None:
    evidence = _evidence(
        tmp_path, "claude", "codex", "antigravity_cli", "antigravity_app"
    )
    report = gate.GateReport(version="0.7.0")
    gate.resolve_host_audits(_audit_args(**evidence), report)
    for label in ("Claude: ", "Codex: ", "Antigravity CLI: ",
                  "Antigravity App: "):
        assert label in report.host_audit
    assert "WAIVED" not in report.host_audit


def test_app_evidence_and_app_waiver_are_mutually_exclusive(
    tmp_path: Path,
) -> None:
    evidence = _evidence(
        tmp_path, "claude", "codex", "antigravity_cli", "antigravity_app"
    )
    with pytest.raises(gate.GateFailure, match="not both"):
        gate.resolve_host_audits(
            _audit_args(**evidence, waive_antigravity_app_audit="x"),
            gate.GateReport(version="0.7.0"),
        )


def test_global_waiver_excludes_antigravity_evidence(tmp_path: Path) -> None:
    with pytest.raises(gate.GateFailure, match="pass it alone"):
        gate.resolve_host_audits(
            _audit_args(**_evidence(tmp_path, "antigravity_cli"),
                        waive_host_audits="x"),
            gate.GateReport(version="0.7.0"),
        )


def test_empty_antigravity_evidence_fails(tmp_path: Path) -> None:
    evidence = _evidence(
        tmp_path, "claude", "codex", "antigravity_cli", "antigravity_app"
    )
    Path(evidence["antigravity_cli_audit_evidence"]).write_text("")
    with pytest.raises(gate.GateFailure, match="Antigravity CLI .*missing or empty"):
        gate.resolve_host_audits(
            _audit_args(**evidence), gate.GateReport(version="0.7.0")
        )


@pytest.mark.parametrize("content, message", [
    ("evidence\n", "lacks 'approval A/B PASS' and 'hook check PASS'"),
    ("approval A/B PASS\n", "lacks 'hook check PASS'"),
    ("hook check PASS\n", "lacks 'approval A/B PASS'"),
    # A verdict quoted mid-line (e.g. in prose) is not the printed verdict.
    ("note: approval A/B PASS and hook check PASS expected\n", "lacks"),
])
def test_agy_evidence_needs_the_approval_verdicts(
    tmp_path: Path, content: str, message: str,
) -> None:
    evidence = _evidence(
        tmp_path, "claude", "codex", "antigravity_cli", "antigravity_app"
    )
    Path(evidence["antigravity_cli_audit_evidence"]).write_text(content)
    with pytest.raises(gate.GateFailure, match=re.escape(message)):
        gate.resolve_host_audits(
            _audit_args(**evidence), gate.GateReport(version="0.7.0")
        )


@pytest.mark.parametrize("failure", [
    "approval A/B NOT PASSED", "hook check FAIL",
])
def test_agy_evidence_with_a_failed_run_is_refused(
    tmp_path: Path, failure: str,
) -> None:
    # A failed run pasted beside a later passing one still needs a clean rerun.
    evidence = _evidence(
        tmp_path, "claude", "codex", "antigravity_cli", "antigravity_app"
    )
    Path(evidence["antigravity_cli_audit_evidence"]).write_text(
        AGY_EVIDENCE + f"  {failure}\n"
    )
    with pytest.raises(gate.GateFailure, match=re.escape(repr(failure))):
        gate.resolve_host_audits(
            _audit_args(**evidence), gate.GateReport(version="0.7.0")
        )


@pytest.mark.parametrize("reason", [
    "App unchanged",
    # Versions of something other than the App do not count.
    "App unchanged; agy 1.5.30 approval A/B passed",
    "App unchanged since Mycelium 0.11.0",
    # A partial version cannot show a patch-level App update.
    "App 2.39 last audited",
    "App 2.39.x unchanged",
])
def test_app_waiver_must_name_the_app_version(
    tmp_path: Path, reason: str,
) -> None:
    evidence = _evidence(tmp_path, "claude", "codex", "antigravity_cli")
    with pytest.raises(gate.GateFailure, match="App version last audited"):
        gate.resolve_host_audits(
            _audit_args(**evidence, waive_antigravity_app_audit=reason),
            gate.GateReport(version="0.7.0"),
        )


def test_app_waiver_naming_the_app_version_is_accepted(tmp_path: Path) -> None:
    evidence = _evidence(tmp_path, "claude", "codex", "antigravity_cli")
    report = gate.GateReport(version="0.7.0")
    gate.resolve_host_audits(
        _audit_args(**evidence, waive_antigravity_app_audit=(
            "App 2.39.0 last audited; agy approval A/B passed")),
        report,
    )
    assert "WAIVED: App 2.39.0 last audited" in report.host_audit


# ---------- Antigravity bundle ----------


def _bundle_runner(calls, *, build_rc=0, validate_rc=0):
    def runner(command, cwd):
        calls.append((list(command), Path(cwd)))
        if Path(command[0]).name == "agy":
            return _result(validate_rc, stdout="validator output")
        return _result(build_rc, stderr="build output")
    return runner


def test_bundle_is_built_outside_the_candidate_and_validated(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    calls: list = []
    report = gate.GateReport(version="0.7.0")
    gate.validate_antigravity_bundle(
        repo, "0.7.0", _bundle_runner(calls), report, which=lambda _: "/x/agy"
    )
    (build, build_cwd), (validate, validate_cwd) = calls
    assert build[1:3] == [str(repo / "tools" / "antigravity.py"), "bundle"]
    archive = Path(build[build.index("--output") + 1])
    assert archive.name == "mycelium-0.7.0.zip"
    assert repo not in archive.parents
    assert "mycelium--v0.7.0/mycelium-0.7.0.zip" in build[build.index("--url") + 1]
    # Run by the absolute path found up front, not looked up again from tmp.
    assert validate == [str(Path("/x/agy").resolve()), "plugin", "validate",
                        "--strict", str(archive)]
    # agy runs in the temporary directory, never inside the candidate.
    assert validate_cwd == archive.parent
    assert report.checks[-1][0] == "antigravity-bundle"
    assert report.checks[-1][1].startswith("PASS")


def test_bundle_build_failure_fails_the_gate(tmp_path: Path) -> None:
    calls: list = []
    with pytest.raises(gate.GateFailure, match="bundle build failed"):
        gate.validate_antigravity_bundle(
            _repo(tmp_path), "0.7.0", _bundle_runner(calls, build_rc=1),
            gate.GateReport(version="0.7.0"), which=lambda _: "/x/agy",
        )
    assert len(calls) == 1


def test_bundle_rejected_by_agy_fails_the_gate(tmp_path: Path) -> None:
    with pytest.raises(gate.GateFailure, match="rejected the bundle"):
        gate.validate_antigravity_bundle(
            _repo(tmp_path), "0.7.0", _bundle_runner([], validate_rc=1),
            gate.GateReport(version="0.7.0"), which=lambda _: "/x/agy",
        )


def test_missing_agy_fails_unless_waived(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    with pytest.raises(gate.GateFailure, match="not on PATH"):
        gate.validate_antigravity_bundle(
            repo, "0.7.0", _bundle_runner([]),
            gate.GateReport(version="0.7.0"), which=lambda _: None,
        )
    calls: list = []
    report = gate.GateReport(version="0.7.0")
    gate.validate_antigravity_bundle(
        repo, "0.7.0", _bundle_runner(calls), report,
        waiver="no agy on this runner", which=lambda _: None,
    )
    # The bundle is still built; only agy's validation is waived.
    assert len(calls) == 1
    assert "WAIVED: no agy on this runner" in report.checks[-1][1]


def test_runner_allows_bytecode_even_if_the_shell_forbids_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")
    result = gate.default_runner(
        [sys.executable, "-c",
         "import os, sys; print(sys.dont_write_bytecode, "
         "os.environ.get('PYTHONPYCACHEPREFIX'))"],
        tmp_path,
    )
    assert result.returncode == 0, result.stderr
    # One split: a TMPDIR with spaces puts spaces in the prefix.
    assert result.stdout.rstrip("\n").split(" ", 1) == [
        "False", gate._BYTECODE_PREFIX
    ]


def test_pytest_ladder_steps_get_ordinary_bytecode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Tests that check pytest's own .pyc files fail under a cache prefix."""
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")
    monkeypatch.setenv("PYTHONPYCACHEPREFIX", str(tmp_path / "shell-prefix"))
    commands = gate.ladder_commands(_repo(tmp_path), skip_knowledge_map=False)
    pytest_steps = [c for c in commands if gate._runs_pytest(c)]
    assert len(pytest_steps) == 3
    for command in pytest_steps:
        env = gate.command_env(command)
        assert "PYTHONPYCACHEPREFIX" not in env
        assert "PYTHONDONTWRITEBYTECODE" not in env
    for command in commands:
        if command[0] == sys.executable and not gate._runs_pytest(command):
            assert gate.command_env(command)["PYTHONPYCACHEPREFIX"] == (
                gate._BYTECODE_PREFIX
            )


def test_pytest_writes_assertion_rewrite_bytecode_under_the_gate_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PYTHONPYCACHEPREFIX", str(tmp_path / "shell-prefix"))
    (tmp_path / "test_probe.py").write_text("def test_probe():\n    pass\n")
    command = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
               str(tmp_path / "test_probe.py")]
    result = gate.default_runner(command, tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert list((tmp_path / "__pycache__").glob("test_probe*pytest*.pyc"))


def test_empty_audit_evidence_fails(tmp_path: Path) -> None:
    claude = tmp_path / "claude.md"
    claude.write_text("evidence\n")
    codex = tmp_path / "codex.md"
    codex.write_text("")
    with pytest.raises(gate.GateFailure, match="missing or empty"):
        gate.resolve_host_audits(
            _audit_args(
                claude_audit_evidence=str(claude),
                codex_audit_evidence=str(codex),
                **_evidence(tmp_path, "antigravity_cli"),
                waive_antigravity_app_audit="App 2.39.0 unit test",
            ),
            gate.GateReport(version="0.7.0"),
        )


def test_ladder_pytest_commands_disable_the_cache_provider(
    tmp_path: Path,
) -> None:
    """PR #72 round-5 P2: no ladder command may write caches into the tree."""
    for command in gate.ladder_commands(_repo(tmp_path), skip_knowledge_map=False):
        if "pytest" in " ".join(command):
            assert "no:cacheprovider" in command


def test_compatibility_suite_runs_in_parallel_only_when_xdist_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def suite(commands: list[list[str]]) -> list[str]:
        return next(c for c in commands if "--ignore=skills/core/scripts/knowledge_map" in c)

    repo = _repo(tmp_path)
    real_find_spec = gate.importlib.util.find_spec
    monkeypatch.setattr(
        gate.importlib.util, "find_spec",
        lambda name: object() if name == "xdist" else real_find_spec(name),
    )
    with_xdist = gate.ladder_commands(repo, skip_knowledge_map=True)
    command = suite(with_xdist)
    start = command.index("-p", command.index("no:cacheprovider"))
    assert command[start:start + 6] == [
        "-p", "xdist", "-n", "auto", "--dist", "worksteal"
    ]
    # Only the hook-heavy suite is spread out; the small suites stay serial.
    others = [c for c in with_xdist if "pytest" in " ".join(c) and c is not suite(with_xdist)]
    assert all("-n" not in c for c in others)

    monkeypatch.setattr(
        gate.importlib.util, "find_spec",
        lambda name: None if name == "xdist" else real_find_spec(name),
    )
    without_xdist = gate.ladder_commands(repo, skip_knowledge_map=True)
    assert "-n" not in suite(without_xdist)


def test_parallel_flags_work_with_plugin_autoload_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("xdist")
    (tmp_path / "test_probe.py").write_text("def test_probe():\n    pass\n")
    env = {**os.environ, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
         *gate.parallel_pytest_args(), str(tmp_path)],
        capture_output=True, text=True, env=env, cwd=tmp_path,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_bytecode_prefix_is_outside_any_candidate() -> None:
    prefix = Path(gate._BYTECODE_PREFIX)
    assert prefix.is_dir()
    assert Path(__file__).resolve().parent.parent not in prefix.resolve().parents


def test_run_gate_reproves_cleanliness_after_the_ladder(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    calls: list[list[str]] = []

    def runner(command, cwd):
        calls.append(list(command))
        if command[:2] == ["git", "rev-parse"]:
            return _result(stdout="abc1234\n")
        return _result()

    args = SimpleNamespace(
        version="0.7.0",
        installed_root=None,
        claude_audit_evidence=None,
        codex_audit_evidence=None,
        antigravity_cli_audit_evidence=None,
        antigravity_app_audit_evidence=None,
        waive_antigravity_app_audit=None,
        waive_host_audits="unit test",
        waive_antigravity_bundle_validation="unit test",
        skip_knowledge_map=True,
        output=None,
    )
    report = gate.run_gate(args, repo, runner)
    names = [name for name, _ in report.checks]
    assert "immutability" in names
    # The bundle is checked, and before the ladder: it needs nothing from it.
    assert names.index("antigravity-bundle") < names.index("ladder")
    assert names.index("ladder") < names.index("immutability")
    assert report.host_audit == "WAIVED: unit test"
    status_calls = [c for c in calls if c[:3] == ["git", "status", "--porcelain"]]
    assert len(status_calls) == 2


def test_ladder_never_embeds_the_interpreter_in_shell_strings(
    tmp_path: Path,
) -> None:
    """PR #72 round-4 P2: a spaced interpreter path must survive — pass it
    as an argv element, never inside a `bash -c` string."""
    import sys as _sys

    for command in gate.ladder_commands(_repo(tmp_path), skip_knowledge_map=True):
        if command[:2] == ["bash", "-c"]:
            assert _sys.executable not in command[2]


# ---------- output location ----------


def test_output_inside_the_candidate_is_rejected(tmp_path: Path) -> None:
    """PR #72 round-2 P2: the gate must never dirty the tree it certified."""
    repo = _repo(tmp_path)
    with pytest.raises(gate.GateFailure, match="outside the candidate"):
        gate.check_output_location(repo, repo / "release-evidence.md")
    with pytest.raises(gate.GateFailure, match="outside the candidate"):
        gate.check_output_location(repo, repo / "docs" / "evidence.md")


def test_output_outside_the_candidate_is_accepted(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    gate.check_output_location(repo, tmp_path / "release-evidence.md")
    gate.check_output_location(repo, None)


# ---------- summary ----------


def test_summary_identifies_release_facts() -> None:
    report = gate.GateReport(version="0.7.0")
    report.commit = "abc1234"
    report.cachebuster = "codex.20260808a"
    report.host_audit = "WAIVED: reason"
    report.tag = "mycelium--v0.7.0"
    report.record("versions", "PASS")
    summary = gate.render_summary(report)
    assert "`0.7.0`" in summary
    assert "`codex.20260808a`" in summary
    assert "`abc1234`" in summary
    assert "mycelium--v0.7.0" in summary
    assert "claude plugin tag --dry-run" in summary
    # The tag names the gated commit explicitly: a bare `git tag` tags
    # whatever the local checkout is on.
    assert 'git tag -a mycelium--v0.7.0 -m "Mycelium 0.7.0" abc1234' in summary
    assert "git tag mycelium--v0.7.0 " not in summary


# ---------- review fixes: fail early, distinct evidence, real reasons ----------


def _gate_args(**overrides):
    base = dict(
        version="0.7.0",
        installed_root=None,
        claude_audit_evidence=None,
        codex_audit_evidence=None,
        antigravity_cli_audit_evidence=None,
        antigravity_app_audit_evidence=None,
        waive_antigravity_app_audit=None,
        waive_host_audits=None,
        waive_antigravity_bundle_validation="unit test",
        skip_knowledge_map=True,
        output=None,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def _recording_runner(calls):
    def runner(command, cwd):
        calls.append(list(command))
        if command[:2] == ["git", "rev-parse"]:
            return _result(stdout="abc1234\n")
        return _result()
    return runner


def test_missing_audit_evidence_fails_before_any_suite_runs(
    tmp_path: Path,
) -> None:
    calls: list = []
    with pytest.raises(gate.GateFailure, match="required release step"):
        gate.run_gate(_gate_args(), _repo(tmp_path), _recording_runner(calls))
    assert not any("pytest" in " ".join(c) for c in calls)
    assert not any(c[:1] == ["bash"] for c in calls)


def test_missing_agy_fails_before_any_suite_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gate.shutil, "which", lambda _: None)
    validate = gate.validate_antigravity_bundle
    monkeypatch.setattr(
        gate, "validate_antigravity_bundle",
        lambda *a, **k: validate(*a, **{**k, "which": lambda _: None}),
    )
    calls: list = []
    with pytest.raises(gate.GateFailure, match="not on PATH"):
        gate.run_gate(
            _gate_args(waive_host_audits="unit test",
                       waive_antigravity_bundle_validation=None),
            _repo(tmp_path), _recording_runner(calls),
        )
    assert not any("pytest" in " ".join(c) for c in calls)
    # Nothing was even built: `agy` is looked for first.
    assert not any("antigravity.py" in " ".join(c) for c in calls)


@pytest.mark.parametrize("flag", [
    "waive_host_audits", "waive_antigravity_app_audit",
])
def test_blank_audit_waiver_is_refused(tmp_path: Path, flag: str) -> None:
    evidence = _evidence(tmp_path, "claude", "codex", "antigravity_cli")
    args = _audit_args(**({} if flag == "waive_host_audits" else evidence),
                       **{flag: "   "})
    with pytest.raises(gate.GateFailure, match="needs a reason"):
        gate.resolve_host_audits(args, gate.GateReport(version="0.7.0"))


def test_blank_bundle_waiver_is_refused(tmp_path: Path) -> None:
    calls: list = []
    with pytest.raises(gate.GateFailure, match="needs a reason"):
        gate.validate_antigravity_bundle(
            _repo(tmp_path), "0.7.0", _bundle_runner(calls),
            gate.GateReport(version="0.7.0"), waiver=" \t",
            which=lambda _: None,
        )
    assert calls == []


def test_blank_waiver_reason_is_refused_on_the_command_line() -> None:
    args = gate.parse_args(["--version", "0.7.0", "--waive-host-audits", " "])
    report_args = SimpleNamespace(
        claude_audit_evidence=None, codex_audit_evidence=None,
        antigravity_cli_audit_evidence=None,
        antigravity_app_audit_evidence=None,
        waive_antigravity_app_audit=None,
        waive_host_audits=args.waive_host_audits,
    )
    with pytest.raises(gate.GateFailure, match="needs a reason"):
        gate.resolve_host_audits(report_args, gate.GateReport(version="0.7.0"))


def test_one_file_cannot_be_evidence_for_two_hosts(tmp_path: Path) -> None:
    evidence = _evidence(tmp_path, "claude", "codex", "antigravity_cli")
    with pytest.raises(gate.GateFailure, match="same file"):
        gate.resolve_host_audits(
            _audit_args(**evidence, antigravity_app_audit_evidence=evidence[
                "antigravity_cli_audit_evidence"]),
            gate.GateReport(version="0.7.0"),
        )


def test_evidence_aliases_are_the_same_file(tmp_path: Path) -> None:
    evidence = _evidence(tmp_path, "claude", "codex", "antigravity_cli")
    hard = tmp_path / "hard-link.md"
    os.link(evidence["codex_audit_evidence"], hard)
    soft = tmp_path / "sub" / ".." / "claude.md"
    (tmp_path / "sub").mkdir()
    for alias, flag in ((hard, "antigravity_app_audit_evidence"),
                        (soft, "antigravity_app_audit_evidence")):
        with pytest.raises(gate.GateFailure, match="same file"):
            gate.resolve_host_audits(
                _audit_args(**{**evidence, flag: str(alias)}),
                gate.GateReport(version="0.7.0"),
            )


def test_global_waiver_with_app_waiver_names_the_conflict() -> None:
    with pytest.raises(gate.GateFailure, match="already waives"):
        gate.resolve_host_audits(
            _audit_args(waive_host_audits="x", waive_antigravity_app_audit="y"),
            gate.GateReport(version="0.7.0"),
        )
