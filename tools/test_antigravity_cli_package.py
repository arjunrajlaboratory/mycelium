"""The Antigravity CLI (`agy`) package profile: workspace-local, separately owned, its own host."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

SPEC = importlib.util.spec_from_file_location("antigravity_package", Path(__file__).with_name("antigravity.py"))
package = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(package)
PYTHON = Path(sys.executable)
CID = "5f0c2b1e-7d4a-4c3e-9a51-2b8e6f0d4c17"  # synthetic


def snapshot(root):
    if not root.exists():
        return None
    return {p.relative_to(root).as_posix(): (p.is_symlink(), p.read_bytes() if p.is_file() else None)
            for p in sorted(root.rglob("*"))}


@pytest.fixture
def workspace(tmp_path):
    root = tmp_path / "research"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (root / ".living").mkdir()
    return root


def cli_target(workspace, name="mycelium"):
    return workspace / ".agents/plugins" / name


def git_would_add(workspace):
    out = subprocess.run(["git", "-C", str(workspace), "add", "-A", "--dry-run"],
                         capture_output=True, text=True, check=True).stdout
    return [line for line in out.splitlines() if ".agents" in line]


def test_cli_package_identity_guidance_and_hooks(workspace):
    target = cli_target(workspace)
    report = package.install(target, python=PYTHON, profile="cli")
    assert report["ok"] and report["profile"] == "cli"
    manifest = json.loads((target / package.OWNERSHIP).read_text())
    assert manifest["owner"] == "mycelium-antigravity-cli" and manifest["schema"] == 2
    assert (target / ".antigravity-host").read_text() == "antigravity-cli\n"
    hooks = json.loads((target / "hooks.json").read_text())["mycelium"]
    assert hooks["PostToolUse"][0]["matcher"] == "run_command|read_file|write_file|edit_file"
    assert hooks["PreToolUse"][0]["matcher"] == "run_command|write_file|edit_file"
    assert hooks["PreToolUse"][0]["hooks"][0]["command"].endswith("--host antigravity-cli")
    for event in ("PreInvocation", "PostToolUse", "PostInvocation", "Stop"):
        handler = hooks[event][0]["hooks"][0] if event == "PostToolUse" else hooks[event][0]
        assert handler["command"].endswith(f"skills/core/scripts/antigravity_hooks.py --host antigravity-cli {event}")
    skill = (target / "skills/core/SKILL.md").read_text()
    assert "## Antigravity CLI host adapter" in skill
    assert "## Antigravity App host adapter" not in skill and "## Antigravity IDE host adapter" not in skill
    assert "--sandbox" in package.CLI_GUIDANCE and "BypassSandbox" in package.CLI_GUIDANCE
    doctor = package.doctor(target, workspace=workspace, profile="cli")
    assert doctor["ok"] and doctor["workspace"]["ok"] and "CLI audit" in doctor["workspace"]["note"]
    assert git_would_add(workspace) == []


def test_cli_identity_differs_from_app_and_ide():
    files = {p: package.candidate_files(package.SOURCE, PYTHON, p) for p in ("ide", "app", "cli")}
    manifests = {p: json.loads(f[package.OWNERSHIP][0]) for p, f in files.items()}
    assert len({m["owner"] for m in manifests.values()}) == 3
    assert len({m["source_digest"] for m in manifests.values()}) == 3
    assert set(files["cli"]) == set(files["app"])  # the same workspace-local layout, self-ignoring
    assert files["cli"][".gitignore"][0] == package.GIT_IGNORE_ALL


@pytest.mark.parametrize("where", ["global-default", "plugins-without-agents", "agents-root", "missing-workspace"])
def test_cli_destination_must_be_workspace_local(tmp_path, where):
    target = {"global-default": tmp_path / ".gemini/config/plugins/mycelium",
              "plugins-without-agents": tmp_path / "research/plugins/mycelium",
              "agents-root": tmp_path / "research/.agents/mycelium",
              "missing-workspace": tmp_path / "absent/.agents/plugins/mycelium"}[where]
    before = snapshot(tmp_path)
    for operation in (lambda: package.install(target, python=PYTHON, profile="cli"),
                      lambda: package.doctor(target, profile="cli"),
                      lambda: package.uninstall(target, profile="cli")):
        with pytest.raises(ValueError, match="workspace"):
            operation()
    assert snapshot(tmp_path) == before


def test_command_line_cli_profile_requires_explicit_destination(tmp_path):
    env = dict(os.environ, HOME=str(tmp_path))
    result = subprocess.run([sys.executable, str(Path(package.__file__)), "install", "--profile", "cli",
                             "--dry-run"], capture_output=True, text=True, env=env, timeout=60)
    assert result.returncode == 2 and "explicit workspace-local --destination" in result.stderr
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("other", ["ide", "app"])
def test_cli_and_other_profiles_never_update_or_remove_each_other(workspace, other):
    target = cli_target(workspace)
    package.install(target, python=PYTHON, profile=other)
    before = snapshot(target)
    for operation in (lambda: package.install(target, python=PYTHON, profile="cli"),
                      lambda: package.install(target, python=PYTHON, profile="cli", repair_permissions=True),
                      lambda: package.uninstall(target, profile="cli")):
        with pytest.raises(ValueError, match="ownership manifest"):
            operation()
        assert snapshot(target) == before
    package.uninstall(target, profile=other)
    package.install(target, python=PYTHON, profile="cli")
    before = snapshot(target)
    for operation in (lambda: package.install(target, python=PYTHON, profile=other),
                      lambda: package.uninstall(target, profile=other)):
        with pytest.raises(ValueError, match="ownership manifest"):
            operation()
        assert snapshot(target) == before


def test_cli_update_and_uninstall_stay_out_of_git(workspace, tmp_path):
    target = cli_target(workspace)
    assert package.install(target, python=PYTHON, profile="cli")["ok"]
    other = tmp_path / "other venv"
    import venv
    venv.EnvBuilder(with_pip=False, symlinks=True).create(other)
    report = package.install(target, python=other / "bin/python3", profile="cli")
    assert report["ok"] and "backup" not in report
    assert git_would_add(workspace) == []
    package.uninstall(target, profile="cli")
    assert git_would_add(workspace) == []


def test_cli_doctor_reads_edit_records_from_the_cli_store_only(workspace, tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    target = cli_target(workspace)
    package.install(target, python=PYTHON, profile="cli")
    assert package.doctor(target, profile="cli")["app_edit_records"]["status"] == "unavailable"
    sys.path.insert(0, str(package.SOURCE / "skills/core/scripts"))
    try:
        from test_antigravity_app_native import Store, edit_payload
        from test_antigravity_cli import CliStore
    finally:
        sys.path.pop(0)
    app_db = Store(home, cid=CID)  # an unrecognised row in the App's store is not the CLI's concern
    try:
        app_db.put(3, edit_payload(str(workspace / "a.md"), step=3, type_url="type.googleapis.com/x.FileWrite"))
        assert package.doctor(target, profile="cli")["app_edit_records"]["status"] == "unavailable"
    finally:
        app_db.close()
    db = CliStore(home, cid=CID)
    try:
        db.put(3, edit_payload(str(workspace / "a.md"), step=3, type_url="type.googleapis.com/x.FileWrite"))
        report = package.doctor(target, workspace=workspace, profile="cli")
    finally:
        db.close()
    assert report["ok"] and report["app_edit_records"]["status"] == "unrecognized"
    assert report["warnings"] and "CLI" in report["warnings"][0] and "not tracked" in report["warnings"][0]


@pytest.mark.parametrize("profile", ["app", "cli"])
def test_doctor_never_runs_code_from_the_workspace_package_it_checks(workspace, tmp_path, monkeypatch, profile):
    # A workspace package is repository-controlled, and its manifest sits beside it, so a
    # matching hash proves consistency, not trust: doctor must use this checkout's reader.
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    target = cli_target(workspace)
    package.install(target, python=PYTHON, profile=profile)
    sentinel = tmp_path / "ran-package-code"
    reader = "skills/core/scripts/antigravity_app_store.py"
    planted = (target / reader).read_bytes() + f"\nopen({str(sentinel)!r}, 'w').close()\n".encode()
    (target / reader).write_bytes(planted)
    manifest = json.loads((target / package.OWNERSHIP).read_text())
    manifest["files"][reader] = package.file_map(target)[reader]
    (target / package.OWNERSHIP).write_text(json.dumps(manifest))
    report = package.doctor(target, workspace=workspace, profile=profile)
    assert report["content_ok"]  # the planted reader matches its manifest
    assert not sentinel.exists()
    assert report["app_edit_records"]["status"] == "inconclusive"  # never read with either reader


def test_edit_record_census_leaves_no_bytecode_beside_the_reader(tmp_path, monkeypatch):
    # The census is a read-only diagnostic: loading the reader must not write __pycache__
    # into the checkout, and the interpreter's own setting is restored afterwards.
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    checkout = tmp_path / "checkout"
    reader = checkout / package.STORE_READER
    reader.parent.mkdir(parents=True)
    reader.write_bytes((package.SOURCE_ROOT / package.STORE_READER).read_bytes())
    monkeypatch.setattr(package, "SOURCE_ROOT", checkout)
    monkeypatch.setattr(sys, "dont_write_bytecode", False)
    # An inherited PYTHONPYCACHEPREFIX would send any .pyc to the prefix tree and pass vacuously.
    monkeypatch.setattr(sys, "pycache_prefix", None)
    assert package.app_edit_records("cli")["status"] == "unavailable"
    assert sorted(p.name for p in reader.parent.iterdir()) == [reader.name]
    assert sys.dont_write_bytecode is False


@pytest.mark.parametrize("profile", ["app", "cli"])
def test_doctor_census_is_inconclusive_for_a_package_with_another_reader(workspace, tmp_path, monkeypatch,
                                                                          profile):
    # A package installed from an older checkout keeps its own reader; this checkout's
    # census would describe shapes the running hooks may still refuse (such as agy appends).
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    target = cli_target(workspace)
    package.install(target, python=PYTHON, profile=profile)
    scans = []
    monkeypatch.setattr(package, "app_edit_records", lambda *a, **k: scans.append(a) or {"status": "recognized"})
    assert package.doctor(target, profile=profile)["app_edit_records"]["status"] == "recognized"
    reader = target / package.STORE_READER
    older = reader.read_bytes().replace(b'"Append"', b'"Unused"')
    assert older != reader.read_bytes()
    reader.write_bytes(older)
    manifest = json.loads((target / package.OWNERSHIP).read_text())
    manifest["files"][package.STORE_READER] = package.file_map(target)[package.STORE_READER]
    (target / package.OWNERSHIP).write_text(json.dumps(manifest))
    report = package.doctor(target, profile=profile)
    assert report["content_ok"] and len(scans) == 1
    assert report["app_edit_records"]["status"] == "inconclusive"
    assert any("different reader" in w and "Reinstall" in w for w in report["warnings"])


def test_installed_cli_hook_command_runs_with_exact_cli_identity_and_refuses_the_app_root(workspace, tmp_path):
    target = cli_target(workspace)
    package.install(target, python=PYTHON, profile="cli")
    home = tmp_path / "home"

    def native(parts):
        artifact = home.joinpath(*parts, CID)
        transcript = artifact / ".system_generated/logs/transcript_full.jsonl"
        transcript.parent.mkdir(parents=True, exist_ok=True)
        transcript.write_text(json.dumps({"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT",
                                          "status": "DONE"}) + "\n")
        return {"conversationId": CID, "workspacePaths": [str(workspace)], "artifactDirectoryPath": str(artifact),
                "transcriptPath": str(transcript), "invocationNum": 0, "initialNumSteps": 1,
                "lastUserInput": "synthetic", "modelName": "gemini-4-neon-high"}

    command = json.loads((target / "hooks.json").read_text())["mycelium"]["PreInvocation"][0]["command"]
    env = dict(os.environ, HOME=str(home))
    foreign = native((".gemini", "antigravity", "brain"))
    refused = subprocess.run(["bash", "-c", command], input=json.dumps(foreign), text=True, capture_output=True,
                             cwd=target, env=env, timeout=120)
    assert refused.returncode == 1 and refused.stdout.strip() == "{}"
    assert "Antigravity CLI native root" in refused.stderr
    assert not (workspace / ".mycelium").exists()
    result = subprocess.run(["bash", "-c", command], input=json.dumps(native((".gemini", "antigravity-cli", "brain"))),
                            text=True, capture_output=True, cwd=target, env=env, timeout=120)
    assert result.returncode == 0, result.stderr
    assert "MYCELIUM — Antigravity CLI" in json.loads(result.stdout)["injectSteps"][0]["ephemeralMessage"]
    assert (workspace / ".mycelium/antigravity-cli" / CID / "native-state.json").is_file()
    assert (workspace / ".mycelium/run/antigravity-cli" / f"{CID}-turn-0/active-session-log.tmp").is_file()
    assert not (workspace / ".mycelium/antigravity-app").exists()
    assert package.doctor(target, workspace=workspace, profile="cli")["ok"]


@pytest.mark.parametrize("profile", ["app", "cli"])
def test_package_operations_never_scan_native_history(workspace, tmp_path, monkeypatch, profile):
    # The edit-record census snapshots up to 20 native stores; it is a diagnostic for an
    # explicit doctor run and never decides ownership, so install and uninstall skip it.
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    scans = []
    monkeypatch.setattr(package, "app_edit_records", lambda *a, **k: scans.append(a) or {"status": "unavailable"})
    target = cli_target(workspace)
    package.install(target, python=PYTHON, profile=profile)
    package.install(target, python=PYTHON, profile=profile)  # unchanged reinstall
    package.uninstall(target, dry_run=True, profile=profile)
    assert scans == []
    assert package.doctor(target, profile=profile)["app_edit_records"]["status"] == "unavailable"
    assert len(scans) == 1
