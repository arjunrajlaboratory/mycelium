"""Tests for portable Antigravity Marketplace bundle and marketplace.json."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import stat
import struct
import subprocess
import sys
import uuid
import venv
import zipfile

import pytest

SPEC = importlib.util.spec_from_file_location("antigravity_package", Path(__file__).with_name("antigravity.py"))
package = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(package)

ALLOWED_PLUGIN_JSON_KEYS = frozenset({
    "$schema",
    "name",
    "displayName",
    "version",
    "description",
    "disabled",
    "logo",
    "suggestedPrompts",
    "skills",
    "author",
    "homepage",
    "repository",
    "license",
    "keywords",
    "extensions",
})


def _extract_zip_with_modes(archive: Path, dest: Path) -> None:
    with zipfile.ZipFile(archive, "r") as zf:
        for info in zf.infolist():
            out = dest / info.filename
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(zf.read(info.filename))
            mode = (info.external_attr >> 16) & 0o7777
            if mode:
                out.chmod(mode)


def _make_workspace(tmp_path: Path) -> Path:
    repo = tmp_path / "workspace"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.invalid"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    living = repo / ".living"
    living.mkdir()
    for name in ("learnings.md", "decisions.md", "conventions.md"):
        (living / name).write_text(f"# {name}\n", encoding="utf-8")
    (living / "log").mkdir()
    (living / "log" / "LOG_REGISTRY.md").write_text(
        "# Log Registry\n\n| Session ID | Date | Branch | Duration | Files | Summary | Key Outputs | Tags | Log |\n"
        "|---|---|---|---|---|---|---|---|---|\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)
    return repo


def test_marketplace_bundle_is_deterministic_portable_and_schema_clean(tmp_path):
    zip_a = tmp_path / "a.zip"
    zip_b = tmp_path / "b.zip"
    res_a = package.bundle(zip_a)
    res_b = package.bundle(zip_b)

    assert res_a["sha256"] == res_b["sha256"]
    assert zip_a.read_bytes() == zip_b.read_bytes()
    assert res_a["sha256"] == hashlib.sha256(zip_a.read_bytes()).hexdigest()

    expected_version = json.loads((package.SOURCE / ".claude-plugin/plugin.json").read_text())["version"]
    assert res_a["version"] == expected_version

    with zipfile.ZipFile(zip_a, "r") as zf:
        names = set(zf.namelist())
        # Codex hooks/ and install-local files must not appear in Marketplace zip;
        # .antigravity-host stays present so generate_index/concept_labeler stay offline.
        assert not any(n == "hooks" or n.startswith("hooks/") for n in names)
        assert ".mycelium-install.json" not in names
        assert zf.read(".antigravity-host") == b"antigravity\n"
        assert ".gitignore" not in names
        assert "bin/python3" not in names

        # plugin.json satisfies official Antigravity schema with no extra keys.
        plugin_meta = json.loads(zf.read("plugin.json"))
        assert set(plugin_meta) <= ALLOWED_PLUGIN_JSON_KEYS
        assert plugin_meta["$schema"] == "https://antigravity.google/schemas/v1/plugin.json"
        assert plugin_meta["name"] == "mycelium"
        assert plugin_meta["displayName"] == "Mycelium"
        assert plugin_meta["version"] == expected_version
        assert plugin_meta["logo"] == "assets/logo.png"
        assert len(plugin_meta["suggestedPrompts"]) == 3
        assert plugin_meta["author"]["name"] == "Arjun Raj Laboratory"
        assert plugin_meta["homepage"].startswith("https://")
        assert plugin_meta["repository"].startswith("https://")

        # Bundled logo is a valid 1:1 square PNG >= 128x128.
        logo_bytes = zf.read("assets/logo.png")
        assert logo_bytes[:8] == b"\x89PNG\r\n\x1a\n"
        w, h = struct.unpack(">II", logo_bytes[16:24])
        assert w == h and w >= 128

        # Every packaged SKILL.md body stays under Antigravity's 24,000-byte load limit.
        skill_mds = [n for n in names if n.startswith("skills/") and n.endswith("/SKILL.md") and n.count("/") == 2]
        assert len(skill_mds) == 11
        for skill_name in skill_mds:
            text = zf.read(skill_name).decode("utf-8")
            _, _, body = text.split("---", 2)
            assert "## Antigravity host adapter" in body
            assert len(body.encode("utf-8")) < 24_000, (skill_name, len(body.encode("utf-8")))

        # Portable hooks.json has union matchers and zero machine-local paths.
        hooks_raw = zf.read("hooks.json").decode("utf-8")
        for forbidden in (str(package.SOURCE), str(Path.home()), sys.executable, "bin/python3"):
            assert forbidden not in hooks_raw
        hooks = json.loads(hooks_raw)["mycelium"]
        post_matcher = hooks["PostToolUse"][0]["matcher"]
        for tool in ("run_command", "read_file", "view_file", "write_file", "edit_file",
                     "write_to_file", "replace_file_content", "multi_replace_file_content"):
            assert tool in post_matcher.split("|")
        pre_matcher = hooks["PreToolUse"][0]["matcher"]
        for tool in ("run_command", "write_file", "edit_file",
                     "write_to_file", "replace_file_content", "multi_replace_file_content"):
            assert tool in pre_matcher.split("|")
        assert "./scripts/mycelium-antigravity-pre.sh" in hooks["PreToolUse"][0]["hooks"][0]["command"]
        for event in ("PreInvocation", "PostToolUse", "PostInvocation", "Stop"):
            handler = hooks[event][0]["hooks"][0] if event == "PostToolUse" else hooks[event][0]
            assert f"./scripts/mycelium-antigravity-hook.sh {event}" in handler["command"]

        # Portable scripts retain 0755 permissions inside the zip archive.
        for script_path in (
            "scripts/mycelium-python.sh",
            "scripts/mycelium-antigravity-hook.sh",
            "scripts/mycelium-antigravity-pre.sh",
            "scripts/shim/python3",
        ):
            info = zf.getinfo(script_path)
            mode = (info.external_attr >> 16) & 0o7777
            assert mode & 0o111 == 0o111, (script_path, oct(mode))


def test_marketplace_bundle_executes_hooks_across_surfaces_and_preserves_venv(tmp_path):
    archive = tmp_path / "mycelium.zip"
    package.bundle(archive)
    unpacked = tmp_path / "installed_plugin"
    _extract_zip_with_modes(archive, unpacked)

    selected = tmp_path / "selected venv"
    venv.EnvBuilder(with_pip=False, symlinks=True).create(selected)
    venv_py = selected / "bin" / "python3"
    site = subprocess.check_output(
        [str(venv_py), "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"], text=True
    ).strip()
    (Path(site) / "mycelium_marketplace_venv_marker.py").write_text("OK = True\n")

    # Verify scripts/shim/python3 preserves venv sys.prefix when MYCELIUM_RESOLVED_PYTHON is set.
    shim_out = subprocess.check_output(
        [str(unpacked / "scripts/shim/python3"), "-c",
         "import sys, mycelium_marketplace_venv_marker; print(sys.prefix)"],
        env={"PATH": "/usr/bin:/bin", "MYCELIUM_RESOLVED_PYTHON": str(venv_py)},
        text=True,
    ).strip()
    # Verify scripts/shim/python3 preserves venv sys.prefix and fails explicitly
    # (exit 127, no self-recursion) when MYCELIUM_RESOLVED_PYTHON vanishes.
    assert shim_out == str(selected)
    missing_shim = subprocess.run(
        [str(unpacked / "scripts/shim/python3"), "--version"],
        env={"PATH": f"{unpacked / 'scripts/shim'}:/usr/bin:/bin", "MYCELIUM_RESOLVED_PYTHON": str(tmp_path / "gone")},
        capture_output=True, text=True, timeout=5,
    )
    assert missing_shim.returncode == 127
    assert "missing or not executable" in missing_shim.stderr

    # Verify hook launcher works even when PATH lacks /usr/bin (no external `dirname`).
    min_path_res = subprocess.run(
        ["/bin/bash", str(unpacked / "scripts/mycelium-antigravity-hook.sh"), "PreInvocation"],
        cwd=unpacked, input="{}",
        env={"PATH": str(venv_py.parent), "HOME": str(tmp_path), "MYCELIUM_PYTHON": str(venv_py)},
        capture_output=True, text=True, timeout=10,
    )
    assert "dirname" not in min_path_res.stderr
    assert json.loads(min_path_res.stdout) == {}

    # Exercise actual hooks.json commands against IDE, App, and CLI payloads.
    home = tmp_path / "home"
    home.mkdir()
    repo = _make_workspace(tmp_path)
    hooks = json.loads((unpacked / "hooks.json").read_text())["mycelium"]
    pre_inv_cmd = hooks["PreInvocation"][0]["command"]
    pre_tool_cmd = hooks["PreToolUse"][0]["hooks"][0]["command"]

    for host_key, root_parts in (
        ("antigravity-ide", (".gemini", "antigravity-ide", "brain")),
        ("antigravity-app", (".gemini", "antigravity", "brain")),
        ("antigravity-cli", (".gemini", "antigravity-cli", "brain")),
    ):
        cid = str(uuid.uuid4())
        artifact = home.joinpath(*root_parts, cid)
        logs = artifact / ".system_generated" / "logs"
        logs.mkdir(parents=True)
        transcript = logs / "transcript_full.jsonl"
        transcript.write_text(
            json.dumps({"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "hi"}) + "\n"
        )
        payload = {
            "conversationId": cid,
            "workspacePaths": [str(repo)],
            "artifactDirectoryPath": str(artifact),
            "transcriptPath": str(transcript),
            "invocationNum": 0,
            "initialNumSteps": 1,
        }
        env = {"PATH": "/usr/bin:/bin", "HOME": str(home), "MYCELIUM_PYTHON": str(venv_py)}
        res = subprocess.run(
            pre_inv_cmd, shell=True, cwd=unpacked, input=json.dumps(payload),
            env=env, capture_output=True, text=True, timeout=15,
        )
        assert res.returncode == 0, res.stderr
        assert "injectSteps" in json.loads(res.stdout)
        assert (repo / ".mycelium" / host_key / cid / "native-state.json").is_file()

        pre_res = subprocess.run(
            pre_tool_cmd, shell=True, cwd=unpacked,
            input=json.dumps(dict(payload, stepIdx=2, toolCall={"name": "run_command", "args": {"CommandLine": "ls"}})),
            env=env, capture_output=True, text=True, timeout=10,
        )
        assert pre_res.returncode == 0
        assert pre_res.stdout == '{"decision": "allow"}\n'


def test_marketplace_manifest_generation_and_validation(tmp_path):
    archive = tmp_path / "mycelium.zip"
    mp_path = tmp_path / "antigravity-marketplace.json"
    url = "https://github.com/arjunrajlaboratory/mycelium/releases/download/mycelium--v0.11.0/mycelium-0.11.0.zip"
    result = package.bundle(archive, url=url, marketplace_out=mp_path)

    mp = json.loads(mp_path.read_text())
    assert mp["name"] == "mycelium"
    assert len(mp["plugins"]) == 1
    entry = mp["plugins"][0]
    assert entry["name"] == "mycelium"
    assert entry["version"] == result["version"]
    assert entry["source"] == {"url": url, "sha256": result["sha256"]}

    with pytest.raises(ValueError, match="https://"):
        package.marketplace_manifest(result["version"], "http://example.com/a.zip", result["sha256"])
    with pytest.raises(ValueError, match="sha256"):
        package.marketplace_manifest(result["version"], url, "not-a-sha")

    # Claude and Codex manifests must remain untouched.
    claude_mp = json.loads((package.SOURCE / ".claude-plugin/marketplace.json").read_text())
    assert claude_mp["plugins"][0]["source"] == "./"

    # Refuses to overwrite Claude/Codex plugin manifests or a symlinked output.
    for protected in (
        package.SOURCE / ".claude-plugin/marketplace.json",
        package.SOURCE / ".claude-plugin/plugin.json",
        package.SOURCE / ".codex-plugin/plugin.json",
    ):
        with pytest.raises(ValueError, match="Refusing to overwrite"):
            package.bundle(archive, url=url, marketplace_out=protected)
    symlink_zip = tmp_path / "link.zip"
    symlink_zip.symlink_to(archive)
    with pytest.raises(ValueError, match="symlinked output"):
        package.bundle(symlink_zip)


def test_bundle_allows_os_symlinked_temp_parent_like_macos_var(tmp_path):
    import tempfile
    with tempfile.TemporaryDirectory() as raw_tmp:
        archive = Path(raw_tmp) / "mycelium.zip"
        res = package.bundle(archive)
        assert res["ok"] is True and archive.is_file()


def test_bundle_preflights_catalog_args_and_rejects_symlinked_ancestors(tmp_path):
    existing_zip = tmp_path / "existing.zip"
    existing_zip.write_bytes(b"original-zip-bytes")
    mp_path = tmp_path / "marketplace.json"

    # Invalid URL must fail BEFORE replacing an existing archive.
    with pytest.raises(ValueError, match="https://"):
        package.bundle(existing_zip, url="http://example.com/a.zip", marketplace_out=mp_path)
    assert existing_zip.read_bytes() == b"original-zip-bytes"
    assert not mp_path.exists()

    # Overlapping --output and --marketplace-out (identical, nested, or case-alias
    # on macOS) must fail BEFORE mutating either.
    url = "https://github.com/arjunrajlaboratory/mycelium/releases/download/mycelium--v0.11.0/mycelium-0.11.0.zip"
    with pytest.raises(ValueError, match="distinct"):
        package.bundle(existing_zip, url=url, marketplace_out=existing_zip)
    assert existing_zip.read_bytes() == b"original-zip-bytes"
    with pytest.raises(ValueError, match="Non-directory output ancestor"):
        package.bundle(existing_zip, url=url, marketplace_out=existing_zip / "marketplace.json")
    assert existing_zip.read_bytes() == b"original-zip-bytes"
    fresh_zip = tmp_path / "fresh.zip"
    with pytest.raises(ValueError, match="distinct"):
        package.bundle(fresh_zip, url=url, marketplace_out=fresh_zip / "marketplace.json")
    assert not fresh_zip.exists()
    if sys.platform == "darwin":
        with pytest.raises(ValueError, match="distinct"):
            package.bundle(existing_zip, url=url, marketplace_out=tmp_path / "EXISTING.ZIP")
        assert existing_zip.read_bytes() == b"original-zip-bytes"

    # Directory output with --marketplace-out must fail BEFORE creating the directory.
    out_dir = tmp_path / "dir_bundle"
    with pytest.raises(ValueError, match=r"\.zip"):
        package.bundle(out_dir, url=url, marketplace_out=mp_path)
    assert not out_dir.exists()
    assert not mp_path.exists()

    # Existing directory at --marketplace-out or --output (.zip) must fail BEFORE mutating.
    existing_dir = tmp_path / "already_a_dir"
    existing_dir.mkdir()
    with pytest.raises(ValueError, match="existing directory"):
        package.bundle(existing_zip, url=url, marketplace_out=existing_dir)
    assert existing_zip.read_bytes() == b"original-zip-bytes"

    # Symlinked ancestor directory must be refused for both archive and catalog.
    outside = tmp_path / "outside"
    outside.mkdir()
    linked_parent = tmp_path / "dist"
    linked_parent.symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match="symlinked output"):
        package.bundle(linked_parent / "releases" / "mycelium.zip")
    with pytest.raises(ValueError, match="symlinked output"):
        package.bundle(tmp_path / "clean.zip", url=url, marketplace_out=linked_parent / "mp.json")
    assert list(outside.iterdir()) == []
    assert not (tmp_path / "clean.zip").exists()


def test_cli_bundle_rejects_dry_run_without_modifying_existing_archive(tmp_path):
    existing = tmp_path / "existing.zip"
    existing.write_bytes(b"keep-me")
    res = subprocess.run(
        [sys.executable, str(Path(package.__file__)), "bundle", "--output", str(existing), "--dry-run"],
        capture_output=True, text=True, timeout=15,
    )
    assert res.returncode == 2
    assert existing.read_bytes() == b"keep-me"


def test_bundle_normalizes_zip_modes_across_umasks(tmp_path):
    # Changing a non-executable file's group-write bit (0644 -> 0664) must not
    # change the deterministic archive bytes.
    files_a = {"README.md": (b"hello\n", 0o644), "scripts/run.sh": (b"#!/bin/sh\n", 0o755)}
    files_b = {"README.md": (b"hello\n", 0o664), "scripts/run.sh": (b"#!/bin/sh\n", 0o775)}
    za = tmp_path / "a.zip"
    zb = tmp_path / "b.zip"
    package._write_deterministic_zip(za, files_a)
    package._write_deterministic_zip(zb, files_b)
    assert za.read_bytes() == zb.read_bytes()
    with zipfile.ZipFile(za, "r") as zf:
        assert ((zf.getinfo("README.md").external_attr >> 16) & 0o7777) == 0o644
        assert ((zf.getinfo("scripts/run.sh").external_attr >> 16) & 0o7777) == 0o755


def test_cli_bundle_subcommand_and_agy_strict_validate(tmp_path):
    archive = tmp_path / "mycelium-release.zip"
    mp_path = tmp_path / "marketplace.json"
    url = "https://github.com/arjunrajlaboratory/mycelium/releases/download/mycelium--v0.11.0/mycelium-0.11.0.zip"
    res = subprocess.run(
        [sys.executable, str(Path(package.__file__)), "bundle",
         "--output", str(archive), "--url", url, "--marketplace-out", str(mp_path)],
        capture_output=True, text=True, timeout=30,
    )
    assert res.returncode == 0, res.stderr
    report = json.loads(res.stdout)
    assert report["ok"] is True
    assert Path(report["output"]).is_file()
    assert Path(report["marketplace"]).is_file()

    if shutil.which("agy"):
        val_zip = subprocess.run(
            ["agy", "plugin", "validate", "--strict", "--json", str(archive)],
            capture_output=True, text=True, timeout=30,
        )
        assert val_zip.returncode == 0, val_zip.stdout + val_zip.stderr
        parsed = json.loads(val_zip.stdout)
        assert parsed["findings"] == [], parsed["findings"]
        assert parsed["components"]["skills"] == 11
        assert parsed["components"]["hooks"] == 1

        unpacked = tmp_path / "unpacked"
        _extract_zip_with_modes(archive, unpacked)
        val_dir = subprocess.run(
            ["agy", "plugin", "validate", "--strict", "--json", str(unpacked)],
            capture_output=True, text=True, timeout=30,
        )
        assert val_dir.returncode == 0, val_dir.stdout + val_dir.stderr
        assert json.loads(val_dir.stdout)["findings"] == []
