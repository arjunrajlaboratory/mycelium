"""Package identity must cover execution metadata and generation inputs."""
import json
from pathlib import Path
import shutil
import stat
import sys

import pytest

import antigravity as package

HOOK = 'skills/core/hooks/mycelium-data-lineage-stop.sh'


def snapshot(root):
    return {str(p.relative_to(root)): (p.read_bytes(), stat.S_IMODE(p.stat().st_mode))
            for p in root.rglob('*') if p.is_file()}


def test_doctor_and_normal_install_reject_permission_drift(tmp_path):
    target = tmp_path / 'plugins/mycelium'
    package.install(target)
    (target / HOOK).chmod(0o644)
    before = snapshot(target)
    report = package.doctor(target)
    assert not report['ok']
    assert report['mode_changed'] == [HOOK]
    with pytest.raises(ValueError, match='modified package'):
        package.install(target)
    assert snapshot(target) == before


def test_explicit_permission_repair_preserves_backup_and_is_idempotent(tmp_path):
    target = tmp_path / 'plugins/mycelium'
    neighbor = tmp_path / 'plugins/other'
    neighbor.mkdir(parents=True)
    (neighbor / 'custom.txt').write_text('owner data')
    package.install(target)
    expected = snapshot(target)
    (target / HOOK).chmod(0o644)
    damaged = snapshot(target)
    dry = package.install(target, repair_permissions=True, dry_run=True)
    assert dry['dry_run'] and snapshot(target) == damaged
    report = package.install(target, repair_permissions=True)
    assert report['ok']
    assert snapshot(target) == expected
    assert snapshot(Path(report['backup'])) == damaged
    assert (neighbor / 'custom.txt').read_text() == 'owner data'
    assert 'backup' not in package.install(target, repair_permissions=True)
    assert snapshot(target) == expected


@pytest.mark.parametrize('damage', ['changed', 'extra', 'linked', 'malformed-modes'])
def test_permission_repair_never_bypasses_content_or_manifest_checks(tmp_path, damage):
    target = tmp_path / 'plugins/mycelium'
    package.install(target)
    (target / HOOK).chmod(0o644)
    if damage == 'changed':
        (target / HOOK).write_text('owner amendment\n')
    elif damage == 'extra':
        (target / 'user.txt').write_text('owner data')
    elif damage == 'linked':
        outside = tmp_path / 'outside.txt'
        outside.write_text('owner data')
        (target / 'link.txt').symlink_to(outside)
    else:
        receipt = target / package.OWNERSHIP
        manifest = json.loads(receipt.read_text())
        manifest['modes'] = {HOOK: True}
        receipt.write_text(json.dumps(manifest))
    before = snapshot(target)
    with pytest.raises(ValueError):
        package.install(target, repair_permissions=True)
    assert snapshot(target) == before


def test_legacy_manifest_requires_explicit_upgrade_and_preserves_backup(tmp_path):
    target = tmp_path / 'plugins/mycelium'
    package.install(target)
    receipt = target / package.OWNERSHIP
    manifest = json.loads(receipt.read_text())
    manifest['schema'] = 1
    manifest.pop('modes', None)
    receipt.write_text(json.dumps(manifest))
    before = snapshot(target)
    assert not package.doctor(target)['ok']
    with pytest.raises(ValueError):
        package.install(target)
    assert snapshot(target) == before
    report = package.install(target, repair_permissions=True)
    assert report['ok']
    assert json.loads(receipt.read_text())['schema'] == 2
    assert snapshot(Path(report['backup'])) == before


def manifest(source=package.SOURCE, python=Path(sys.executable)):
    return json.loads(package.candidate_files(source, python)[package.OWNERSHIP][0])


def test_development_identity_covers_effective_host_guidance(monkeypatch):
    before = manifest()
    monkeypatch.setattr(package, 'HOST_GUIDANCE', package.HOST_GUIDANCE + '\nAdditional native guidance.\n')
    after = manifest()
    assert before['files']['skills/core/SKILL.md'] != after['files']['skills/core/SKILL.md']
    assert before['version'] == after['version']
    assert before['source_commit'] == after['source_commit']
    assert before['source_digest'] != after['source_digest']


def test_source_identity_covers_generator_bytes_and_permissions(tmp_path):
    source = tmp_path / 'source'
    for tree in (*package.TREES, 'skillpacks', 'todo'):
        shutil.copytree(package.SOURCE / tree, source / tree,
                        ignore=shutil.ignore_patterns('__pycache__', '.pytest_cache'))
    (source / 'tools').mkdir()
    for name in ('LICENSE', 'README.md', 'CHANGELOG.md', 'tools/antigravity.py'):
        shutil.copy2(package.SOURCE / name, source / name)
    before = manifest(source)
    generator = source / 'tools/antigravity.py'
    generator.write_text(generator.read_text() + '\n# Build recipe changed.\n')
    recipe = manifest(source)
    assert before['source_digest'] != recipe['source_digest']
    hook = source / HOOK
    hook.chmod(stat.S_IMODE(hook.stat().st_mode) ^ 0o100)
    modes = manifest(source)
    assert modes['source_digest'] != recipe['source_digest']
    assert modes['modes'][HOOK] != recipe['modes'][HOOK]


def test_source_identity_does_not_depend_on_selected_python_path():
    first = manifest(python=Path('/first/venv/bin/python3'))
    second = manifest(python=Path('/second/venv/bin/python3'))
    assert first['files']['hooks.json'] != second['files']['hooks.json']
    assert first['source_digest'] == second['source_digest']


def test_workspace_readiness_keeps_a_trailing_space_in_the_git_root(tmp_path):
    """Regression: strip() on the Git root reported a neighbor `proj` for `proj `."""
    import subprocess
    spaced, neighbor = tmp_path / 'proj ', tmp_path / 'proj'
    for repo in (spaced, neighbor):
        repo.mkdir()
        subprocess.run(['git', 'init', '-q', str(repo)], check=True)
    (neighbor / '.living').mkdir()
    report = package.workspace_readiness(spaced)
    assert not report['lifecycle_opt_in']


def test_workspace_readiness_names_a_symlink_that_blocks_lifecycle_start(tmp_path):
    """Issue #145: a stray symlink under .mycelium/ made every native turn
    unresolved; doctor now reports it before a session hits the Stop loop."""
    import subprocess
    repo = tmp_path / 'proj'
    repo.mkdir()
    subprocess.run(['git', 'init', '-q', str(repo)], check=True)
    (repo / '.living').mkdir()
    assert package.workspace_readiness(repo)['ok']
    scratch = repo / '.mycelium' / 'run' / 'scratch'
    scratch.mkdir(parents=True)
    (scratch / 'node_modules').symlink_to(tmp_path)
    report = package.workspace_readiness(repo)
    assert not report['ok'] and report['lifecycle_opt_in']
    assert 'symlink found at .mycelium/run/scratch/node_modules' in report['reason']


def _opted_in(tmp_path):
    import subprocess
    repo = tmp_path / 'proj'
    repo.mkdir()
    subprocess.run(['git', 'init', '-q', str(repo)], check=True)
    (repo / '.living').mkdir()
    return repo


def test_workspace_readiness_reports_a_symlinked_living_instead_of_raising(tmp_path):
    repo = tmp_path / 'proj'
    repo.mkdir()
    import subprocess
    subprocess.run(['git', 'init', '-q', str(repo)], check=True)
    (tmp_path / 'notes').mkdir()
    (repo / '.living').symlink_to(tmp_path / 'notes', target_is_directory=True)
    report = package.workspace_readiness(repo)
    assert not report['ok'] and '.living is a symlink or not a directory' in report['reason']


def test_workspace_readiness_reports_a_state_path_that_is_a_file(tmp_path):
    repo = _opted_in(tmp_path)
    (repo / '.mycelium').write_text('not a directory\n')
    report = package.workspace_readiness(repo)
    assert not report['ok'] and '.mycelium could not be verified as a plain directory' in report['reason']


def test_workspace_readiness_checks_the_state_directory_the_adapter_uses(tmp_path, monkeypatch):
    """The adapter only uses <root>/.mycelium and refuses an override, so
    doctor checks that tree and warns about an inherited override."""
    repo = _opted_in(tmp_path)
    (repo / 'sub' / 'state').mkdir(parents=True)
    (repo / 'sub' / 'state' / 'link').symlink_to(tmp_path)
    monkeypatch.setenv('MYCELIUM_STATE_DIR', 'sub/state')
    report = package.workspace_readiness(repo)
    assert report['ok'] and 'MYCELIUM_STATE_DIR' in report['warnings'][0]
    monkeypatch.setenv('MYCELIUM_STATE_DIR', '.mycelium')  # accepted by the adapter
    assert 'warnings' not in package.workspace_readiness(repo)
    (repo / '.mycelium').mkdir()
    (repo / '.mycelium' / 'link').symlink_to(tmp_path)
    report = package.workspace_readiness(repo)
    assert not report['ok'] and 'symlink found at .mycelium/link' in report['reason']


def test_workspace_readiness_reports_a_check_that_cannot_run(tmp_path, monkeypatch):
    """A slow, failing or missing diagnostic is a readable reason, never a traceback."""
    import subprocess
    repo = _opted_in(tmp_path)
    monkeypatch.setattr(package, 'HOOK_STATE', tmp_path / 'missing.py')
    assert 'unavailable' in package.workspace_readiness(repo)['reason']
    monkeypatch.undo()
    real = subprocess.run

    def slow(command, *args, **kwargs):
        if str(command[-1]).startswith('prepare:'):
            raise subprocess.TimeoutExpired(command, 60)
        return real(command, *args, **kwargs)

    monkeypatch.setattr(package.subprocess, 'run', slow)
    report = package.workspace_readiness(repo)
    assert not report['ok'] and report['reason'].startswith('Could not check lifecycle state (TimeoutExpired)')


@pytest.mark.parametrize('path, kind, expected', [
    ('.mycelium/plugin-root', 'dir', '.mycelium/plugin-root is not a regular file'),
    ('.mycelium/.gitignore', 'dir', '.mycelium/.gitignore is not a regular file'),
    ('.mycelium/run/antigravity-ide', 'file', '.mycelium/run/antigravity-ide is not a directory'),
    ('.mycelium/locks', 'file', '.mycelium/locks is not a directory'),
    ('.mycelium/antigravity-ide', 'file', '.mycelium/antigravity-ide is not a directory'),
])
def test_workspace_readiness_reports_refusals_startup_makes_when_writing(tmp_path, path, kind, expected):
    """doctor's dry run covers the write-time refusals, not only read-only ones."""
    repo = _opted_in(tmp_path)
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.mkdir() if kind == 'dir' else target.write_text('x\n')
    report = package.workspace_readiness(repo)
    assert not report['ok'] and expected in report['reason']


@pytest.mark.parametrize('kind', ['dangling', 'file'])
def test_workspace_readiness_reports_every_living_the_adapter_rejects(tmp_path, kind, monkeypatch):
    """roots_for rejects any .living link (dangling too) and a .living file,
    failing every native event, so doctor must not call it "no opt-in"."""
    import subprocess
    import importlib.util
    scripts = package.SOURCE_ROOT / 'skills/core/scripts'
    # The hook imports its siblings by bare name, as it does when run as a
    # script; give it that path here rather than relying on an earlier test
    # having left them in sys.modules.
    monkeypatch.syspath_prepend(str(scripts))
    spec = importlib.util.spec_from_file_location(
        'antigravity_hooks_for_doctor', scripts / 'antigravity_hooks.py')
    hooks = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hooks)
    repo = tmp_path / 'proj'
    repo.mkdir()
    subprocess.run(['git', 'init', '-q', str(repo)], check=True)
    if kind == 'dangling':
        (repo / '.living').symlink_to(tmp_path / 'missing')
    else:
        (repo / '.living').write_text('x\n')
    report = package.workspace_readiness(repo)
    assert not report['ok'] and 'rejects every native event' in report['reason']
    with pytest.raises(ValueError, match='Unsafe Mycelium opt-in directory'):
        hooks.roots_for({'workspacePaths': [str(repo)]})


def test_workspace_readiness_survives_a_very_deep_state_tree(tmp_path, monkeypatch):
    """The diagnostic walk is iterative: depth cannot exhaust recursion."""
    repo = _opted_in(tmp_path)
    deep = repo / '.mycelium'
    deep.mkdir()
    import os
    monkeypatch.chdir(deep)  # restored after the test
    for _ in range(1100):
        os.mkdir('d')
        os.chdir('d')
    os.symlink('/', 'link')
    monkeypatch.chdir(tmp_path)
    report = package.workspace_readiness(repo)
    # The tree is refused at any depth. Naming the link needs its full path,
    # which fits Linux's PATH_MAX (4096) but not macOS's (1024): there the
    # walk cannot open the deepest directories and says so instead.
    link = os.path.join(str(deep), *(['d'] * 1100), 'link')
    path_max = os.pathconf(str(tmp_path), 'PC_PATH_MAX')
    assert not report['ok']
    if len(os.fsencode(link)) < path_max:
        assert report['reason'].startswith('symlink found at .mycelium/d/d/')
    else:
        assert report['reason'].startswith(
            '.mycelium contains a symlink Mycelium could not name')


def test_workspace_readiness_creates_no_state(tmp_path):
    repo = _opted_in(tmp_path)
    assert package.workspace_readiness(repo)['ok']
    assert not (repo / '.mycelium').exists()
