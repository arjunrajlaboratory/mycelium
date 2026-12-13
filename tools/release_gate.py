#!/usr/bin/env python3
"""Mycelium cross-host release gate (issue #67).

One documented entry point that validates and prepares a release candidate
for Claude Code, Codex and Antigravity from one immutable tree. It never mutates the
repository: a dirty or untracked working tree is a hard failure (release
from a clean disposable clone or worktree instead), version or changelog
drift fails before any test runs, the full validation ladder runs
fail-fast, and the final evidence summary identifies the exact commit,
semantic version, cachebuster, test results, artifact comparison, the
Antigravity bundle check, host-audit status, and intended tag.

Usage:
    python3 tools/release_gate.py --version 0.7.0 \
        [--installed-root ~/.claude/plugins/cache/mycelium/mycelium/0.7.0] \
        [--claude-audit-evidence PATH --codex-audit-evidence PATH \
         --antigravity-cli-audit-evidence PATH \
         (--antigravity-app-audit-evidence PATH \
          | --waive-antigravity-app-audit REASON) \
         | --waive-host-audits REASON] \
        [--waive-antigravity-bundle-validation REASON] \
        [--skip-knowledge-map] [--output ../release-evidence.md]

The evidence summary must be written outside the candidate tree; an
in-repository --output path is rejected before any check runs.

See docs/release-process.md for the maintainer workflow.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

CACHEBUSTER_RE = re.compile(r"codex\.[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*")
# Generated caches are exempt from the installed-artifact comparison on both
# sides: a leftover .pytest_cache from a manual pytest run (the gate's own
# ladder never creates one) or interpreter bytecode is not release content.
# Membership is judged on the artifact-RELATIVE path: a cache-named ancestor
# above the candidate or installed root must not exempt real content.
_GENERATED_CACHE_DIRS = {"__pycache__", ".pytest_cache"}


def _is_generated_cache_artifact(relative: Path) -> bool:
    return (
        bool(_GENERATED_CACHE_DIRS.intersection(relative.parts))
        or relative.suffix == ".pyc"
    )
SEMVER_RE = re.compile(r"\d+\.\d+\.\d+")
PACKAGED_DIRS = ("skills", "hooks", ".claude-plugin", ".codex-plugin")


@dataclass
class GateReport:
    version: str
    commit: str = ""
    cachebuster: str | None = None
    checks: list[tuple[str, str]] = field(default_factory=list)
    host_audit: str = ""
    tag: str = ""

    def record(self, name: str, detail: str) -> None:
        self.checks.append((name, detail))


class GateFailure(Exception):
    """A release-gate check failed; the message is actionable."""


_BYTECODE_PREFIX = tempfile.mkdtemp(prefix="mycelium-release-gate-pycache-")


def _runs_pytest(command: list[str]) -> bool:
    return any(
        command[i:i + 2] == ["-m", "pytest"] for i in range(len(command) - 1)
    )


def command_env(command: list[str]) -> dict[str, str]:
    """The environment a gate command runs in.

    Python bytecode is redirected to a temporary cache prefix, so compiling
    leaves no files in the candidate. The test suites are the exception:
    pytest runs get neither the prefix nor PYTHONDONTWRITEBYTECODE, which
    some agent shells export, so they run with Python's ordinary bytecode
    behaviour, as a developer runs them. (Tests that depend on bytecode set
    their own environment; in 0.12.0 the claim-check runner's stale-.pyc
    tests did not, and failed under the prefix.) The bytecode
    they write in the candidate is gitignored `__pycache__/`, which the clean
    and immutability checks do not count and the installed-artifact
    comparison exempts. Hook tests already wrote it there: they start
    Python with a stripped environment that never had the prefix.
    """
    env = dict(os.environ)
    env.pop("PYTHONDONTWRITEBYTECODE", None)
    if _runs_pytest(command):
        env.pop("PYTHONPYCACHEPREFIX", None)
    else:
        env["PYTHONPYCACHEPREFIX"] = _BYTECODE_PREFIX
    return env


def default_runner(command: list[str], cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        command, cwd=cwd, capture_output=True, text=True, check=False,
        env=command_env(command),
    )


def check_output_location(repo: Path, output: Path | None) -> None:
    """Refuse to write evidence into the tree the gate certifies immutable."""
    if output is None:
        return
    resolved = output.expanduser().resolve()
    repo_resolved = repo.resolve()
    if resolved == repo_resolved or repo_resolved in resolved.parents:
        raise GateFailure(
            f"--output {output} is inside the release candidate; the gate "
            "never mutates the tree it validates — write the evidence "
            "summary outside the candidate (e.g. ../release-evidence.md)"
        )


def check_clean_tree(repo: Path, runner) -> None:
    result = runner(["git", "status", "--porcelain"], repo)
    if result.returncode != 0:
        raise GateFailure("git status failed; run the gate inside the repository")
    if result.stdout.strip():
        raise GateFailure(
            "working tree is not clean — the gate never includes, deletes, or "
            "bypasses maintainer files; release from a clean disposable clone "
            "or worktree:\n" + result.stdout
        )


def check_versions(repo: Path, version: str) -> str | None:
    """Validate the three version locations; return the cachebuster, if any."""
    if not SEMVER_RE.fullmatch(version):
        raise GateFailure(f"--version {version!r} is not a semantic version")
    claude = json.loads((repo / ".claude-plugin" / "plugin.json").read_text())
    marketplace = json.loads(
        (repo / ".claude-plugin" / "marketplace.json").read_text()
    )
    codex = json.loads((repo / ".codex-plugin" / "plugin.json").read_text())

    if claude.get("version") != version:
        raise GateFailure(
            f".claude-plugin/plugin.json version {claude.get('version')!r} "
            f"!= {version!r}"
        )
    marketplace_version = marketplace.get("metadata", {}).get("version")
    if marketplace_version != version:
        raise GateFailure(
            f".claude-plugin/marketplace.json metadata.version "
            f"{marketplace_version!r} != {version!r}"
        )
    codex_version = codex.get("version", "")
    base, separator, cachebuster = codex_version.partition("+")
    if base != version:
        raise GateFailure(
            f".codex-plugin/plugin.json base version {base!r} != {version!r}"
        )
    if separator:
        if not CACHEBUSTER_RE.fullmatch(cachebuster):
            raise GateFailure(
                f"Codex cachebuster {cachebuster!r} is not a valid "
                "+codex.<token> suffix"
            )
        return cachebuster
    return None


def check_changelog(repo: Path, version: str) -> str:
    """Require a dated `## [version] - YYYY-MM-DD` section; return the date."""
    changelog = (repo / "CHANGELOG.md").read_text()
    match = re.search(
        rf"^## \[{re.escape(version)}\] - (\d{{4}}-\d{{2}}-\d{{2}})$",
        changelog,
        re.MULTILINE,
    )
    if match is None:
        raise GateFailure(
            f"CHANGELOG.md has no dated '## [{version}] - YYYY-MM-DD' section"
        )
    return match.group(1)


def parallel_pytest_args() -> list[str]:
    """Spread the hook-heavy compatibility suite across cores when possible.

    Most of its time is spent waiting on hook subprocesses, and every test
    works in its own temporary repository, so pytest-xdist can run them side
    by side. Without xdist the suite still runs, one test at a time.
    """
    if importlib.util.find_spec("xdist") is None:
        return []
    # Load the plugin explicitly: PYTEST_DISABLE_PLUGIN_AUTOLOAD would
    # otherwise leave -n and --dist unrecognized.
    return ["-p", "xdist", "-n", "auto", "--dist", "worksteal"]


def ladder_commands(repo: Path, skip_knowledge_map: bool) -> list[list[str]]:
    # pytest's cache provider is disabled so .pytest_cache is never created
    # inside the candidate; bytecode goes to the runner's temp cache prefix.
    commands = [
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
         *parallel_pytest_args(),
         "skills/core/scripts",
         "--ignore=skills/core/scripts/knowledge_map"],
    ]
    if not skip_knowledge_map:
        commands.append(
            [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
             "skills/core/scripts/knowledge_map"]
        )
    commands += [
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
         "tools"],
        ["bash", "skills/core/hooks/test_stop_hook.sh"],
        ["bash", "skills/core/hooks/test_hooks_stress.sh"],
        ["bash", "skills/core/tests/test_integration_stress.sh"],
        ["bash", "-c",
         "find hooks skills -type f -name '*.sh' -exec bash -n {} +"],
        [sys.executable, "-m", "compileall", "-q", "skills/core/scripts"],
        [sys.executable, "-m", "json.tool", ".claude-plugin/plugin.json"],
        [sys.executable, "-m", "json.tool", ".codex-plugin/plugin.json"],
        [sys.executable, "-m", "json.tool", "hooks/hooks.json"],
        ["git", "diff", "--check"],
    ]
    return commands


def run_ladder(repo: Path, runner, skip_knowledge_map: bool,
               report: GateReport) -> None:
    for command in ladder_commands(repo, skip_knowledge_map):
        result = runner(command, repo)
        rendered = " ".join(command)
        if result.returncode != 0:
            raise GateFailure(
                f"ladder command failed ({rendered}):\n"
                f"{result.stdout}\n{result.stderr}"
            )
        report.record("ladder", f"PASS `{rendered}`")


def run_fresh_init(repo: Path, runner, report: GateReport) -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        for command in (
            [sys.executable, "skills/core/scripts/init_repo.py",
             "--target-dir", tmpdir],
            [sys.executable, "skills/core/scripts/validate_structure.py",
             "--target-dir", tmpdir],
        ):
            result = runner(command, repo)
            if result.returncode != 0:
                raise GateFailure(
                    f"fresh-init smoke failed ({' '.join(command)}):\n"
                    f"{result.stdout}\n{result.stderr}"
                )
    report.record("fresh-init", "PASS init + validate_structure in a temp repo")


RELEASE_ASSET_URL = (
    "https://github.com/arjunrajlaboratory/mycelium/releases/download/"
    "mycelium--v{version}/mycelium-{version}.zip"
)


def _waiver_reason(flag: str, value: str | None) -> str | None:
    """A waiver must say why: a blank reason is refused, not treated as absent."""
    if value is not None and not value.strip():
        raise GateFailure(f"{flag} needs a reason; it was blank")
    return value


def validate_antigravity_bundle(repo: Path, version: str, runner,
                                report: GateReport,
                                waiver: str | None = None,
                                which=shutil.which) -> None:
    """Build the Antigravity Marketplace bundle and validate it with `agy`.

    The release workflow builds the same archive after the tag; this proves
    before tagging that it builds and that Antigravity's own strict validator
    accepts it. The archive and catalog go to a temporary directory, and
    `agy` runs there too, so nothing is written inside the candidate. `agy`
    is found before anything is built and run by its absolute path, so a
    relative PATH entry cannot point somewhere else from the temporary
    directory.
    """
    waiver = _waiver_reason("--waive-antigravity-bundle-validation", waiver)
    agy = None
    if not waiver:
        found = which("agy")
        if found is None:
            raise GateFailure(
                "`agy` is not on PATH, so the Antigravity bundle cannot be "
                "validated; install the Antigravity CLI, or pass "
                "--waive-antigravity-bundle-validation REASON"
            )
        agy = str(Path(found).resolve())
    with tempfile.TemporaryDirectory(prefix="mycelium-gate-bundle-") as tmpdir:
        tmp = Path(tmpdir)
        archive = tmp / f"mycelium-{version}.zip"
        command = [
            sys.executable, str(repo / "tools" / "antigravity.py"), "bundle",
            "--output", str(archive),
            "--url", RELEASE_ASSET_URL.format(version=version),
            "--marketplace-out", str(tmp / "antigravity-marketplace.json"),
        ]
        result = runner(command, repo)
        if result.returncode != 0:
            raise GateFailure(
                "Antigravity bundle build failed:\n"
                f"{result.stdout}\n{result.stderr}"
            )
        if waiver:
            report.record(
                "antigravity-bundle",
                f"PASS bundle built; `agy plugin validate --strict` WAIVED: "
                f"{waiver}",
            )
            return
        validate = [agy, "plugin", "validate", "--strict", str(archive)]
        result = runner(validate, tmp)
        if result.returncode != 0:
            raise GateFailure(
                "`agy plugin validate --strict` rejected the bundle:\n"
                f"{result.stdout}\n{result.stderr}"
            )
        report.record(
            "antigravity-bundle",
            f"PASS bundle built and `agy plugin validate --strict` accepted "
            f"mycelium-{version}.zip",
        )


def _file_digest(path: Path) -> str:
    digest = hashlib.sha256()
    digest.update(path.read_bytes())
    return digest.hexdigest()


def compare_installed(repo: Path, installed_root: Path,
                      report: GateReport) -> None:
    """Require the installed artifact to be byte-identical to the candidate."""
    if not installed_root.is_dir():
        raise GateFailure(
            f"--installed-root {installed_root} is not a directory; a stale "
            "or missing installed artifact makes host smoke results "
            "inconclusive"
        )
    mismatches: list[str] = []
    compared = 0
    source_files: set[Path] = set()
    for packaged in PACKAGED_DIRS:
        source_dir = repo / packaged
        for source_file in sorted(source_dir.rglob("*")):
            if not source_file.is_file() or _is_generated_cache_artifact(
                source_file.relative_to(repo)
            ):
                continue
            relative = source_file.relative_to(repo)
            source_files.add(relative)
            installed_file = installed_root / relative
            compared += 1
            if installed_file.is_symlink():
                mismatches.append(f"symlink in install: {relative}")
            elif not installed_file.is_file():
                mismatches.append(f"missing in install: {relative}")
            elif _file_digest(source_file) != _file_digest(installed_file):
                mismatches.append(f"hash mismatch: {relative}")
            elif (
                source_file.stat().st_mode & 0o111
                != installed_file.stat().st_mode & 0o111
            ):
                # Same bytes with a lost executable bit still breaks every
                # direct hook dispatch with permission denied.
                mismatches.append(f"mode mismatch (exec bits): {relative}")
    # The reverse direction matters too: a reused install may carry packaged
    # files the candidate no longer ships, and a host smoke could discover
    # or execute that obsolete content. Only generated artifacts are exempt.
    for packaged in PACKAGED_DIRS:
        installed_dir = installed_root / packaged
        if not installed_dir.is_dir():
            continue
        for installed_file in sorted(installed_dir.rglob("*")):
            if not installed_file.is_file():
                continue
            if _is_generated_cache_artifact(
                installed_file.relative_to(installed_root)
            ):
                continue
            relative = installed_file.relative_to(installed_root)
            if relative not in source_files:
                mismatches.append(f"stale extra in install: {relative}")
    if mismatches:
        raise GateFailure(
            "installed artifact does not match the candidate — reinstall "
            "before running host smokes:\n" + "\n".join(mismatches[:20])
        )
    report.record(
        "installed-artifact",
        f"PASS {compared} packaged files hash-identical at {installed_root}",
    )


def _require_evidence(label: str, path: str) -> None:
    evidence = Path(path)
    if not evidence.is_file() or evidence.stat().st_size == 0:
        raise GateFailure(f"{label} audit evidence {evidence} is missing or empty")


# The verdict lines the agy approval A/B prints (lifecycle-audit
# references/antigravity-cli.md, "Approvals"): evidence blocks 4 and 5.
AGY_APPROVAL_VERDICTS = ("approval A/B PASS", "hook check PASS")
AGY_APPROVAL_FAILURES = ("approval A/B NOT PASSED", "hook check FAIL")
# An App waiver names the App version last audited ("App 2.39.0"), so a new
# App version shows up as needing its own run. Another version in the reason
# (agy's, the plugin's) does not count.
_APP_VERSION = re.compile(r"\bApp v?\d+\.\d+(?:\.\d+)?\b")


def _require_agy_approvals(path: str) -> None:
    """The agy audit must include a passing approval A/B and hook check."""
    lines = {
        line.strip()
        for line in Path(path).read_text(encoding="utf-8", errors="replace").splitlines()
    }
    failed = [verdict for verdict in AGY_APPROVAL_FAILURES if verdict in lines]
    if failed:
        raise GateFailure(
            f"Antigravity CLI audit evidence {path} records "
            + " and ".join(repr(verdict) for verdict in failed)
            + "; rerun the approval A/B until it passes"
        )
    missing = [verdict for verdict in AGY_APPROVAL_VERDICTS if verdict not in lines]
    if missing:
        raise GateFailure(
            f"Antigravity CLI audit evidence {path} lacks "
            + " and ".join(repr(verdict) for verdict in missing)
            + ": include the approval A/B's block 4 and 5 output "
            "(lifecycle-audit references/antigravity-cli.md, Approvals)"
        )


def resolve_host_audits(args: argparse.Namespace, report: GateReport) -> None:
    """Require a natural-dispatch lifecycle audit on every supported host.

    Claude Code, Codex and the Antigravity CLI (`agy`, which runs headless)
    need evidence. The Antigravity App needs a person at its window, so it
    takes evidence or its own recorded waiver, which names the App version
    last audited. The agy evidence must show a passing approval A/B, the
    headless check that Mycelium's PreToolUse hook grants and blocks nothing.
    --waive-host-audits waives them all at once and excludes any evidence.
    """
    evidence_flags = (
        ("Claude", "--claude-audit-evidence", args.claude_audit_evidence),
        ("Codex", "--codex-audit-evidence", args.codex_audit_evidence),
        ("Antigravity CLI", "--antigravity-cli-audit-evidence",
         args.antigravity_cli_audit_evidence),
    )
    app_evidence = args.antigravity_app_audit_evidence
    app_waiver = _waiver_reason(
        "--waive-antigravity-app-audit", args.waive_antigravity_app_audit
    )
    all_waiver = _waiver_reason("--waive-host-audits", args.waive_host_audits)
    if all_waiver:
        if any(value for _, _, value in evidence_flags) or app_evidence:
            raise GateFailure(
                "--waive-host-audits waives every host: pass it alone, "
                "without audit evidence"
            )
        if app_waiver:
            raise GateFailure(
                "--waive-host-audits already waives the Antigravity App; "
                "drop --waive-antigravity-app-audit"
            )
        report.host_audit = f"WAIVED: {all_waiver}"
        return
    if app_evidence and app_waiver:
        raise GateFailure(
            "provide Antigravity App audit evidence or a waiver, not both"
        )
    if app_waiver and not _APP_VERSION.search(app_waiver):
        raise GateFailure(
            "--waive-antigravity-app-audit must name the Antigravity App "
            "version last audited as 'App X.Y.Z' (for example 'App 2.39.0 "
            "last audited; agy approval A/B passed')"
        )
    missing = [flag for _, flag, value in evidence_flags if value is None]
    if not app_evidence and not app_waiver:
        missing.append(
            "--antigravity-app-audit-evidence (or "
            "--waive-antigravity-app-audit REASON)"
        )
    if missing:
        raise GateFailure(
            "natural-dispatch host audits are a required release step: pass "
            + " and ".join(missing)
            + " (paths to lifecycle-audit evidence), or explicitly "
            "--waive-host-audits REASON"
        )
    given = [(label, value) for label, _, value in evidence_flags]
    if app_evidence:
        given.append(("Antigravity App", app_evidence))
    seen: dict[tuple[int, int], str] = {}
    for label, value in given:
        _require_evidence(label, value)
        stat = Path(value).stat()
        identity = (stat.st_dev, stat.st_ino)
        if identity in seen:
            # Each host's audit is its own run; one file cannot certify two.
            raise GateFailure(
                f"{label} and {seen[identity]} audit evidence are the same "
                f"file ({value}); each host needs its own evidence"
            )
        seen[identity] = label
    _require_agy_approvals(args.antigravity_cli_audit_evidence)
    if app_evidence:
        app = f"Antigravity App: {app_evidence}"
    else:
        app = f"Antigravity App: WAIVED: {app_waiver}"
    report.host_audit = "; ".join(
        [f"{label}: {value}" for label, _, value in evidence_flags] + [app]
    )


def render_summary(report: GateReport) -> str:
    lines = [
        "# Mycelium release gate evidence",
        "",
        f"- Version: `{report.version}`",
        f"- Codex cachebuster: `{report.cachebuster or '(none)'}`",
        f"- Source commit: `{report.commit}`",
        f"- Host audits: {report.host_audit}",
        f"- Intended tag: `{report.tag}`",
        "",
        "## Checks",
        "",
    ]
    lines += [f"- **{name}** — {detail}" for name, detail in report.checks]
    lines += [
        "",
        "## Next steps",
        "",
        f"1. Verify `claude plugin tag --dry-run` resolves `{report.tag}`.",
        # Name the gated commit: a bare `git tag` tags whatever the local
        # checkout happens to be on.
        f"2. After merge, from this clean clone: `git tag -a {report.tag} "
        f"-m \"Mycelium {report.version}\" {report.commit} && "
        f"git push origin {report.tag}`.",
        f"3. Publish the GitHub release: `gh release create {report.tag} "
        f"--verify-tag --latest --title \"mycelium {report.version}\" "
        f"--notes-file <notes>` (publishing the release triggers "
        f"`.github/workflows/release-antigravity.yml` to attach "
        f"`mycelium-{report.version}.zip`, `.sha256`, and "
        f"`antigravity-marketplace.json`).",
    ]
    return "\n".join(lines) + "\n"


def run_gate(args: argparse.Namespace, repo: Path, runner) -> GateReport:
    report = GateReport(version=args.version)
    report.tag = f"mycelium--v{args.version}"

    check_output_location(repo, args.output)
    check_clean_tree(repo, runner)
    report.record("clean-tree", "PASS working tree clean")

    report.cachebuster = check_versions(repo, args.version)
    report.record(
        "versions",
        "PASS plugin.json, marketplace.json, and Codex base agree on "
        f"{args.version}",
    )
    date = check_changelog(repo, args.version)
    report.record("changelog", f"PASS dated section [{args.version}] - {date}")

    commit = runner(["git", "rev-parse", "HEAD"], repo)
    if commit.returncode != 0:
        raise GateFailure("could not resolve HEAD commit")
    report.commit = commit.stdout.strip()

    # Cheap checks that need nothing from the ladder go first, so a missing
    # audit flag or a missing `agy` fails in seconds, not after the suites.
    resolve_host_audits(args, report)
    validate_antigravity_bundle(
        repo, args.version, runner, report,
        waiver=args.waive_antigravity_bundle_validation,
    )

    run_ladder(repo, runner, args.skip_knowledge_map, report)
    run_fresh_init(repo, runner, report)

    if args.installed_root:
        compare_installed(repo, Path(args.installed_root).expanduser(), report)
    else:
        report.record(
            "installed-artifact",
            "SKIPPED — pass --installed-root to prove the installed plugin "
            "matches this candidate before host smokes",
        )

    # The gate certifies the candidate immutable, so prove it: after every
    # ladder command and smoke, the tree must be exactly as clean as it
    # started.
    check_clean_tree(repo, runner)
    report.record("immutability", "PASS working tree unchanged after the ladder")
    return report


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", required=True)
    parser.add_argument("--installed-root", default=None)
    parser.add_argument("--claude-audit-evidence", default=None)
    parser.add_argument("--codex-audit-evidence", default=None)
    parser.add_argument("--antigravity-cli-audit-evidence", default=None)
    parser.add_argument("--antigravity-app-audit-evidence", default=None)
    parser.add_argument("--waive-antigravity-app-audit", default=None,
                        metavar="REASON")
    parser.add_argument("--waive-host-audits", default=None, metavar="REASON")
    parser.add_argument("--waive-antigravity-bundle-validation", default=None,
                        metavar="REASON")
    parser.add_argument("--skip-knowledge-map", action="store_true")
    parser.add_argument("--output", type=Path, default=None)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    repo = Path(__file__).resolve().parent.parent
    try:
        report = run_gate(args, repo, default_runner)
    except GateFailure as failure:
        print(f"RELEASE GATE FAILED: {failure}", file=sys.stderr)
        return 1
    summary = render_summary(report)
    if args.output:
        args.output.write_text(summary, encoding="utf-8")
    print(summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
