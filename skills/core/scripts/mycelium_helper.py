#!/usr/bin/env python3
"""Standardized, allowlisted dispatcher and repo-local launcher for Mycelium helpers.

Instead of wrapping bundled scripts in fragile multi-variable shell preambles
(`P=$(cat .mycelium/plugin-root); S="$P/skills/core/scripts"; export PATH=...;
python3 "$S/..."`), agents and users invoke:

    python3 .mycelium/helper.py <helper> [args...]

The repo-local `.mycelium/helper.py` shim has deterministic, fixed bytes whose
SHA-256 is verified by `extract_data_lineage_event.py` alongside
`.mycelium/plugin-root` and a literal allowlisted `<helper>` name. Tampered,
symlinked, dynamic, or unlisted invocations fail closed as ordinary scripts.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import sys
import tempfile
from pathlib import Path

LAUNCHER_SHIM_VERSION = "mycelium-helper-shim:v1"
LAUNCHER_MANAGED_PREFIX = b"# mycelium-helper-shim:v"
LAUNCHER_MAX_BYTES = 16 * 1024
PLUGIN_ROOT_MAX_BYTES = 4096
PLUGIN_MANIFEST_MAX_BYTES = 64 * 1024
_PLUGIN_MANIFEST_RELPATHS = (
    ".claude-plugin/plugin.json",
    ".codex-plugin/plugin.json",
)
_HELPER_TOKEN_RX = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*(?:\.py)?$")

# Explicit allowlist of agent/user-facing bundled Mycelium CLI helpers under
# `skills/core/scripts/`. Never includes tests, conftest, or this dispatcher.
ALLOWED_HELPERS: dict[str, str] = {
    "active_recall": "active_recall.py",
    "adaptive_health": "adaptive_health.py",
    "check_html_report": "check_html_report.py",
    "check_linter_versions": "check_linter_versions.py",
    "check_md_report": "check_md_report.py",
    "check_report_values": "check_report_values.py",
    "claim_ledger": "claim_ledger.py",
    "crystallize_findings": "crystallize_findings.py",
    "data_contract_check": "data_contract_check.py",
    "dataset_source_check": "dataset_source_check.py",
    "detect_recurrence": "detect_recurrence.py",
    "export_declared_steps": "export_declared_steps.py",
    "federated_recall": "federated_recall.py",
    "finalize_handoff": "finalize_handoff.py",
    "finalize_session_log": "finalize_session_log.py",
    "generate_index": "generate_index.py",
    "hardening_queue": "hardening_queue.py",
    "init_knowledge": "init_knowledge.py",
    "init_repo": "init_repo.py",
    "install_convention": "install_convention.py",
    "knowledge_audit": "knowledge_audit.py",
    "lineage_index": "lineage_index.py",
    "migrate_existing_repos": "migrate_existing_repos.py",
    "recall_attribution": "recall_attribution.py",
    "recall_lessons": "recall_lessons.py",
    "record_living_entry": "record_living_entry.py",
    "register_value": "register_value.py",
    "render_report_values_tex": "render_report_values_tex.py",
    "review_copy": "review_copy.py",
    "setup_claude_science": "setup_claude_science.py",
    "setup_linters": "setup_linters.py",
    "setup_workflow": "setup_workflow.py",
    "sync_html_report": "sync_html_report.py",
    "upsert_registry_row": "upsert_registry_row.py",
    "upsert_table_row": "upsert_table_row.py",
    "validate_review_report": "validate_review_report.py",
    "validate_structure": "validate_structure.py",
}

LAUNCHER_META_FLAGS = frozenset({"--list", "--help", "-h"})

# Deterministic repo-local launcher installed at `.mycelium/helper.py`.
# Keep stdlib-only, concise, and verified byte-for-byte via LAUNCHER_SHIM_SHA256.
LAUNCHER_SHIM_SOURCE = f'''#!/usr/bin/env python3
# {LAUNCHER_SHIM_VERSION}
"""Repository-local launcher for bundled Mycelium helpers.

Managed by Mycelium (`init_repo.py` / `SessionStart`). Do not edit manually:
hooks verify this file's SHA-256 against the installed Mycelium bundle.
"""

from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path

_MAX_POINTER = 4096
_MAX_MANIFEST = 65536


def _read_regular_nofollow(path: Path, limit: int) -> bytes:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > limit:
            raise OSError(f"unsafe file: {{path}}")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 8192)
            if not chunk:
                break
            total += len(chunk)
            if total > limit:
                raise OSError(f"oversized file: {{path}}")
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _is_mycelium_root(root: Path) -> bool:
    for rel in (".claude-plugin/plugin.json", ".codex-plugin/plugin.json"):
        manifest = root / rel
        try:
            data = json.loads(_read_regular_nofollow(manifest, _MAX_MANIFEST).decode("utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and data.get("name") == "mycelium":
            return True
    return False


def main() -> int:
    here = Path(__file__)
    if here.is_symlink():
        sys.stderr.write("mycelium helper: refusing symlinked launcher\\n")
        return 2
    state_dir = here.parent
    if state_dir.is_symlink() or state_dir.name != ".mycelium":
        sys.stderr.write("mycelium helper: refusing unexpected state directory\\n")
        return 2
    pointer = state_dir / "plugin-root"
    try:
        raw = _read_regular_nofollow(pointer, _MAX_POINTER).decode("utf-8")
    except (OSError, ValueError) as exc:
        sys.stderr.write(f"mycelium helper: cannot read {{pointer}}: {{exc}}\\n")
        return 2
    stripped = raw.rstrip("\\n")
    if not stripped or "\\n" in stripped or "\\r" in stripped or "\\0" in stripped:
        sys.stderr.write("mycelium helper: malformed .mycelium/plugin-root\\n")
        return 2
    plugin_root = Path(stripped)
    if not plugin_root.is_absolute() or not _is_mycelium_root(plugin_root):
        sys.stderr.write("mycelium helper: plugin-root is not a verified Mycelium install\\n")
        return 2
    dispatcher = plugin_root / "skills" / "core" / "scripts" / "mycelium_helper.py"
    try:
        st = os.lstat(dispatcher)
    except OSError:
        sys.stderr.write(f"mycelium helper: missing dispatcher {{dispatcher}}\\n")
        return 2
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        sys.stderr.write("mycelium helper: refusing unsafe dispatcher\\n")
        return 2
    os.execv(sys.executable, [sys.executable, str(dispatcher), *sys.argv[1:]])
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
'''

LAUNCHER_SHIM_BYTES = LAUNCHER_SHIM_SOURCE.encode("utf-8")
LAUNCHER_SHIM_SHA256 = hashlib.sha256(LAUNCHER_SHIM_BYTES).hexdigest()


def normalize_helper_name(raw: str) -> str | None:
    """Normalize `<name>`, `<name-with-hyphens>`, or `<name>.py` to an allowlist key."""
    if not isinstance(raw, str) or not _HELPER_TOKEN_RX.fullmatch(raw):
        return None
    stem = raw[:-3] if raw.endswith(".py") else raw
    key = stem.replace("-", "_")
    return key if key in ALLOWED_HELPERS else None


def _read_regular_nofollow(path: Path, limit: int) -> bytes | None:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > limit:
            return None
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 8192)
            if not chunk:
                break
            total += len(chunk)
            if total > limit:
                return None
            chunks.append(chunk)
        return b"".join(chunks)
    except OSError:
        return None
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def is_mycelium_plugin_root(root: Path) -> bool:
    """True when ``root`` holds a non-symlink regular Claude or Codex plugin
    manifest naming ``mycelium`` — matching `.mycelium/helper.py`'s runtime check.

    Opens the manifest directory with ``O_NOFOLLOW | O_DIRECTORY`` and reads
    ``plugin.json`` via ``dir_fd`` to prevent lstat-to-open symlink races.
    """
    try:
        if ".." in root.parts:
            return False
    except ValueError:
        return False
    dir_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_DIRECTORY", 0)
    leaf_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    for rel in _PLUGIN_MANIFEST_RELPATHS:
        dir_name, file_name = rel.split("/", 1)
        dir_fd = -1
        file_fd = -1
        try:
            dir_fd = os.open(root / dir_name, dir_flags)
            if not stat.S_ISDIR(os.fstat(dir_fd).st_mode):
                continue
            file_fd = os.open(file_name, leaf_flags, dir_fd=dir_fd)
            st = os.fstat(file_fd)
            if not stat.S_ISREG(st.st_mode) or st.st_size > PLUGIN_MANIFEST_MAX_BYTES:
                continue
            chunks: list[bytes] = []
            total = 0
            oversized = False
            while True:
                chunk = os.read(file_fd, 8192)
                if not chunk:
                    break
                total += len(chunk)
                if total > PLUGIN_MANIFEST_MAX_BYTES:
                    oversized = True
                    break
                chunks.append(chunk)
            if oversized:
                continue
            data = json.loads(b"".join(chunks).decode("utf-8"))
        except (OSError, ValueError, RecursionError):
            continue
        finally:
            if file_fd >= 0:
                try:
                    os.close(file_fd)
                except OSError:
                    pass
            if dir_fd >= 0:
                try:
                    os.close(dir_fd)
                except OSError:
                    pass
        if isinstance(data, dict) and data.get("name") == "mycelium":
            return True
    return False


def is_safe_helper_target(plugin_root: Path, helper_token: str) -> bool:
    """True when ``helper_token`` is allowlisted and its bundled script under
    ``plugin_root/skills/core/scripts/`` is a regular, non-symlink file."""
    key = normalize_helper_name(helper_token)
    if key is None:
        return False
    target = plugin_root / "skills" / "core" / "scripts" / ALLOWED_HELPERS[key]
    try:
        tgt_st = os.lstat(target)
    except OSError:
        return False
    return not stat.S_ISLNK(tgt_st.st_mode) and stat.S_ISREG(tgt_st.st_mode)


def verify_helper_launcher(
    launcher_path: Path, *, helper_token: str | None = None
) -> tuple[bool, Path | None]:
    """Verify `.mycelium/helper.py` bytes (exact SHA-256), `.mycelium/plugin-root`,
    and non-symlink dispatcher/target regular files.

    Returns ``(True, plugin_root)`` only when:
    - ``launcher_path`` is `<dir>/.mycelium/helper.py`,
    - neither `.mycelium` nor `.mycelium/helper.py` is a symlink,
    - `.mycelium/helper.py` matches ``LAUNCHER_SHIM_SHA256`` byte-for-byte,
    - `.mycelium/plugin-root` is a non-symlink regular file containing one
      absolute path, and
    - `<plugin_root>/skills/core/scripts/mycelium_helper.py` (and the
      allowlisted target script when ``helper_token`` is a helper name) are
      non-symlink regular files.

    Callers must still validate that ``plugin_root`` is a verified Mycelium
    plugin root and that the invoked helper operand is a literal allowlisted name.
    """
    launcher_abs = Path(os.path.abspath(launcher_path))
    if launcher_abs.name != "helper.py":
        return False, None
    state_dir = launcher_abs.parent
    if state_dir.name != ".mycelium":
        return False, None
    try:
        sd_st = os.lstat(state_dir)
        if stat.S_ISLNK(sd_st.st_mode) or not stat.S_ISDIR(sd_st.st_mode):
            return False, None
        raw_st = os.lstat(launcher_path)
        abs_st = os.lstat(launcher_abs)
        if (
            stat.S_ISLNK(raw_st.st_mode)
            or stat.S_ISLNK(abs_st.st_mode)
            or not stat.S_ISREG(abs_st.st_mode)
            or (raw_st.st_dev, raw_st.st_ino) != (abs_st.st_dev, abs_st.st_ino)
        ):
            return False, None
    except OSError:
        return False, None
    raw_shim = _read_regular_nofollow(launcher_abs, LAUNCHER_MAX_BYTES)
    if raw_shim is None or hashlib.sha256(raw_shim).hexdigest() != LAUNCHER_SHIM_SHA256:
        return False, None
    raw_ptr = _read_regular_nofollow(state_dir / "plugin-root", PLUGIN_ROOT_MAX_BYTES)
    if raw_ptr is None:
        return False, None
    try:
        ptr_text = raw_ptr.decode("utf-8")
    except UnicodeDecodeError:
        return False, None
    stripped = ptr_text.rstrip("\n")
    if not stripped or "\n" in stripped or "\r" in stripped or "\0" in stripped:
        return False, None
    plugin_root = Path(stripped)
    if not plugin_root.is_absolute() or ".." in plugin_root.parts:
        return False, None
    scripts_dir = plugin_root / "skills" / "core" / "scripts"
    dispatcher = scripts_dir / "mycelium_helper.py"
    try:
        for dir_path in (
            plugin_root,
            plugin_root / "skills",
            plugin_root / "skills" / "core",
            scripts_dir,
        ):
            d_st = os.lstat(dir_path)
            if stat.S_ISLNK(d_st.st_mode) or not stat.S_ISDIR(d_st.st_mode):
                return False, None
        disp_st = os.lstat(dispatcher)
        if stat.S_ISLNK(disp_st.st_mode) or not stat.S_ISREG(disp_st.st_mode):
            return False, None
        if helper_token is not None and helper_token not in LAUNCHER_META_FLAGS:
            if not is_safe_helper_target(plugin_root, helper_token):
                return False, None
    except OSError:
        return False, None
    return True, plugin_root


def is_managed_launcher_bytes(raw: bytes) -> bool:
    """True when ``raw`` carries the Mycelium-managed helper launcher header."""
    lines = raw.splitlines()
    return (
        len(lines) >= 2
        and lines[0] == b"#!/usr/bin/env python3"
        and lines[1].startswith(LAUNCHER_MANAGED_PREFIX)
    )


def ensure_writable_helper_launcher(repo_root: Path) -> bool:
    """Validate `.mycelium/helper.py` ownership and safety without writing.

    Returns ``False`` when `.mycelium/helper.py` already matches
    ``LAUNCHER_SHIM_BYTES`` exactly (no-op), ``True`` when it is absent or an
    older Mycelium-managed shim that needs refresh, and raises ``ValueError``
    on symlinks, non-regular files, unreadable/oversized files, or a
    user-authored file that does not carry the Mycelium launcher header.
    """
    state_dir = repo_root / ".mycelium"
    if os.path.lexists(state_dir):
        sd_st = os.lstat(state_dir)
        if stat.S_ISLNK(sd_st.st_mode) or not stat.S_ISDIR(sd_st.st_mode):
            raise ValueError(f"Refusing unsafe state directory: {state_dir}")
    launcher = state_dir / "helper.py"
    if not os.path.lexists(launcher):
        return True
    st = os.lstat(launcher)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise ValueError(f"Refusing unsafe helper launcher path (symlink or non-regular): {launcher}")
    existing = _read_regular_nofollow(launcher, LAUNCHER_MAX_BYTES)
    if existing is None:
        raise ValueError(f"Refusing to overwrite unreadable or oversized {launcher}")
    if existing == LAUNCHER_SHIM_BYTES:
        return False
    if not is_managed_launcher_bytes(existing):
        raise ValueError(
            f"Refusing to overwrite non-Mycelium file at {launcher} "
            "(missing Mycelium helper launcher header)"
        )
    return True


def write_helper_launcher(repo_root: Path) -> bool:
    """Atomically install or refresh `<repo_root>/.mycelium/helper.py`.

    Returns ``True`` when created or refreshed, ``False`` only when the
    existing launcher already matches ``LAUNCHER_SHIM_BYTES`` byte-for-byte.
    Raises ``ValueError`` on symlinks, non-regular files, unreadable/oversized
    files, or pre-existing user-authored scripts, and propagates ``OSError``
    on filesystem failures. Preserves existing file permissions when refreshing
    a managed launcher.
    """
    needs_write = ensure_writable_helper_launcher(repo_root)
    if not needs_write:
        return False
    state_dir = repo_root / ".mycelium"
    if not os.path.lexists(state_dir):
        state_dir.mkdir(parents=True, exist_ok=True)
    launcher = state_dir / "helper.py"
    mode = 0o644
    if os.path.lexists(launcher):
        st = os.lstat(launcher)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            raise ValueError(f"Refusing unsafe helper launcher path (symlink or non-regular): {launcher}")
        mode = stat.S_IMODE(st.st_mode)
    fd, temp = tempfile.mkstemp(prefix=".helper.py.tmp.", dir=state_dir)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(LAUNCHER_SHIM_BYTES)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp, mode)
        os.replace(temp, launcher)
    except BaseException:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise
    return True


def _print_help() -> None:
    print("Usage: python3 .mycelium/helper.py <helper> [args...]")
    print("       python3 .mycelium/helper.py --list")
    print()
    print("Run a bundled Mycelium helper without shell variable preambles.")
    print("Helper names accept underscores, hyphens, or an optional .py suffix.")


def _print_list() -> None:
    for name in sorted(ALLOWED_HELPERS):
        print(name)


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ("--help", "-h"):
        _print_help()
        return 0 if args else 2
    if args[0] == "--list":
        _print_list()
        return 0
    if args[0] == "--install-launcher":
        if len(args) != 2 or not args[1]:
            sys.stderr.write("Usage: mycelium_helper.py --install-launcher <repo-root>\n")
            return 2
        try:
            write_helper_launcher(Path(args[1]))
        except (OSError, ValueError) as exc:
            sys.stderr.write(f"mycelium_helper: {exc}\n")
            return 2
        return 0

    key = normalize_helper_name(args[0])
    if key is None:
        sys.stderr.write(
            f"mycelium_helper: unknown or disallowed helper {args[0]!r} "
            "(run with --list to see available helpers)\n"
        )
        return 2
    scripts_dir = Path(__file__).resolve().parent
    target = scripts_dir / ALLOWED_HELPERS[key]
    try:
        st = os.lstat(target)
    except OSError:
        sys.stderr.write(f"mycelium_helper: bundled helper not found: {target}\n")
        return 2
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        sys.stderr.write(f"mycelium_helper: refusing unsafe helper target: {target}\n")
        return 2
    os.execv(sys.executable, [sys.executable, str(target), *args[1:]])
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
