"""Second review round on the active-recall fixes.

- The shell opt-out walk always ends, even for a relative payload cwd.
- The shell short-circuits only on an exact `{"active_recall": false}`; any other
  content is left to the Python router.
- A quoted `|`, `;` or `&&` is a word, so the redirect after it is still seen.
- An opted-out repository is read-only on every hook path (compaction included).
- install-hooks and uninstall-hooks check the choice file before any write.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import active_recall as ar  # noqa: E402
from mycelium_locks import LockError  # noqa: E402
from test_active_recall import RECALL_HOOK, _make_sample_repo, _run_hook  # noqa: E402

pytestmark = pytest.mark.platform

PROMPT = "Fix quantile_norm_zero_safe bug in analysis/spatial/score_neighborhood.py"


@pytest.fixture()
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("MYCELIUM_ACTIVE_RECALL", raising=False)
    monkeypatch.setenv("MYCELIUM_FEDERATED_RECALL", "0")
    monkeypatch.setenv("MYCELIUM_GLOBAL_RECALL", "0")
    return _make_sample_repo(tmp_path)


def _choice(repo: Path) -> Path:
    return repo / ".living" / "active-recall.json"


def _tree(root: Path) -> dict[str, str]:
    out = {}
    for p in sorted(root.rglob("*")):
        if p.is_file() and not p.is_symlink() and "locks" not in p.parts:
            out[p.relative_to(root).as_posix()] = p.read_bytes().hex()
    return out


# --- 1. relative cwd ---------------------------------------------------------------


@pytest.mark.parametrize("opted_out", [False, True])
def test_relative_payload_cwd_never_hangs(repo: Path, opted_out: bool) -> None:
    (repo / "skills").mkdir()
    # Recall is off by default; the repository opts in or out in its choice file.
    _choice(repo).write_text(f'{{"active_recall": {str(not opted_out).lower()}}}\n', encoding="utf-8")
    payload = {"hook_event_name": "UserPromptSubmit", "session_id": "s-rel", "cwd": "skills", "prompt": PROMPT}
    proc = subprocess.run(["bash", str(RECALL_HOOK)], input=json.dumps(payload), text=True,
                          capture_output=True, cwd=repo, timeout=20, check=False)
    assert proc.returncode == 0
    assert ("L-1" in proc.stdout) is (not opted_out)


# --- 2. the shell defers anything but an exact false -----------------------------


@pytest.mark.parametrize(
    ("content", "on"),
    [
        ('{"active_reca\\u006cl": true}\n', True),   # valid JSON, enabled; no literal key text
        ('{"active_recall": true}\n', True),
        ('{"active_recall" :\n   true }\n', True),
        ('{ "active_recall" : false }\n', False),
        ('{"active_recall": false, "note": "x"}\n', False),  # Python decides
        ("{broken", False),
    ],
)
def test_shell_defers_to_python_except_on_an_exact_false(repo: Path, content: str, on: bool) -> None:
    _choice(repo).write_text(content, encoding="utf-8")
    proc = _run_hook({"hook_event_name": "UserPromptSubmit", "session_id": "s-j", "cwd": str(repo),
                      "prompt": PROMPT}, repo)
    assert proc.returncode == 0
    assert ("L-1" in proc.stdout) is on
    assert ar.repo_opted_out(repo) is (not on)


# --- 3. quoted operators are words --------------------------------------------------


@pytest.mark.parametrize(
    ("step", "snapshotted"),
    [
        ("printf '%s\\n' '|' > config.txt", ["config.txt"]),
        ('echo "a;b" > config.txt', ["config.txt"]),
        ("echo 'x && y' > config.txt", ["config.txt"]),
        ("echo x\\|y > config.txt", ["config.txt"]),
        ("echo '>' x > config.txt", ["config.txt"]),
        ("python3 run.py '|' > out.txt", []),
        ("echo hi | python3 run.py > out.txt", []),
    ],
)
def test_quoted_operators_are_words(repo: Path, step: str, snapshotted: list) -> None:
    assert sorted(ar.bash_snapshot_paths(step, repo, repo)) == sorted(snapshotted)


# --- 4. opted out is read-only ---------------------------------------------------------


def _seed_state(repo: Path, sid: str) -> None:
    assert "L-1" in _run_hook({"hook_event_name": "UserPromptSubmit", "session_id": sid, "cwd": str(repo),
                               "prompt": PROMPT}, repo).stdout
    (repo / ".mycelium" / ".pending-recovery").write_text(json.dumps({sid: int(time.time())}) + "\n",
                                                          encoding="utf-8")


def test_compaction_reset_is_read_only_when_opted_out(repo: Path) -> None:
    sid = "s-cmp"
    _seed_state(repo, sid)
    _choice(repo).write_text('{"active_recall": false}\n', encoding="utf-8")
    before = _tree(repo / ".mycelium")
    for session in (sid, ""):
        res = ar.reset_session_for_compaction(repo, session)
        assert res["status"] == "noop" and res.get("reason") == "opted_out"
    assert _tree(repo / ".mycelium") == before


def test_router_is_read_only_when_opted_out(repo: Path) -> None:
    sid = "s-ro"
    _seed_state(repo, sid)
    _choice(repo).write_text('{"active_recall": false}\n', encoding="utf-8")
    before = _tree(repo / ".mycelium")
    for payload in (
        {"hook_event_name": "UserPromptSubmit", "prompt": PROMPT},
        {"hook_event_name": "PreToolUse", "tool_name": "Edit",
         "tool_input": {"file_path": str(repo / "analysis" / "spatial" / "score_neighborhood.py")}},
        {"hook_event_name": "PostToolUseFailure", "tool_name": "Bash", "tool_input": {"command": "python3 x.py"},
         "error": "Exit code 1\nValueError: Input contains NaN weights"},
        {"hook_event_name": "Stop", "stop_hook_active": False},
    ):
        res = ar.run_active_recall({"session_id": sid, "cwd": str(repo), **payload})
        assert res["status"] == "disabled_by_repo"
    assert _tree(repo / ".mycelium") == before  # the sentinel is left to uninstall-hooks


def test_uninstall_hooks_still_clears_the_sentinel(repo: Path) -> None:
    _seed_state(repo, "s-un")
    ar.install_hooks(repo)
    ar.uninstall_hooks(repo)
    assert not (repo / ".mycelium" / ".pending-recovery").exists()


# --- 5. the choice file is checked before any write -------------------------------------


@pytest.mark.parametrize("kind", ["symlink", "directory"])
@pytest.mark.parametrize("command", ["install", "uninstall"])
def test_bad_choice_file_refuses_before_any_write(repo: Path, tmp_path: Path, kind: str, command: str) -> None:
    ar.install_hooks(repo)
    settings = repo / ".claude" / "settings.local.json"
    if command == "install":
        settings.write_text('{"hooks": {}}\n', encoding="utf-8")  # install would add five
    before = settings.read_bytes()
    # The first install recorded the opt-in (recall is off by default); replace it.
    _choice(repo).unlink()
    if kind == "symlink":
        outside = tmp_path / "outside.json"
        outside.write_text('{"active_recall": false}\n', encoding="utf-8")
        _choice(repo).symlink_to(outside)
    else:
        _choice(repo).mkdir()
    with pytest.raises(LockError):
        (ar.install_hooks if command == "install" else ar.uninstall_hooks)(repo)
    assert settings.read_bytes() == before
    if kind == "symlink":
        assert (tmp_path / "outside.json").read_text(encoding="utf-8") == '{"active_recall": false}\n'


@pytest.mark.parametrize("command", ["install", "uninstall"])
def test_unwritable_living_leaves_settings_untouched(repo: Path, command: str) -> None:
    """`.claude` writable, `.living` read-only: the choice write fails, so the
    settings must not change (no half-done install or uninstall)."""
    import os

    ar.install_hooks(repo)
    settings = repo / ".claude" / "settings.local.json"
    if command == "install":
        _choice(repo).write_text('{"active_recall": false}\n', encoding="utf-8")  # install must clear it
        settings.write_text('{"hooks": {}}\n', encoding="utf-8")
    before = settings.read_bytes()
    choice_before = _choice(repo).read_bytes() if _choice(repo).exists() else None
    living = repo / ".living"
    os.chmod(living, 0o555)
    try:
        if os.access(living, os.W_OK):
            pytest.skip("running with privileges that ignore directory modes")
        with pytest.raises((OSError, LockError)):
            (ar.install_hooks if command == "install" else ar.uninstall_hooks)(repo)
    finally:
        os.chmod(living, 0o755)
    assert settings.read_bytes() == before
    assert (_choice(repo).read_bytes() if _choice(repo).exists() else None) == choice_before


def test_choice_is_rolled_back_when_the_settings_write_fails(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ar.install_hooks(repo)
    settings = repo / ".claude" / "settings.local.json"
    before = settings.read_bytes()
    choice_before = _choice(repo).read_bytes()  # install-hooks recorded the opt-in
    assert json.loads(choice_before) == {"active_recall": True}
    real_write = ar.atomic_write_text

    def failing_write(path, *args, **kwargs):
        if Path(path).name == "settings.local.json":
            raise OSError("disk full")
        return real_write(path, *args, **kwargs)

    monkeypatch.setattr(ar, "atomic_write_text", failing_write)
    with pytest.raises(OSError):
        ar.uninstall_hooks(repo)
    # No opt-out recorded for an uninstall that did not happen: the opt-in stays.
    assert _choice(repo).read_bytes() == choice_before
    assert settings.read_bytes() == before


# --- the choice file is read at most 4 KB ----------------------------------------------


def test_oversized_choice_file_is_read_no_further(
    repo: Path, capsys: pytest.CaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    big = 256 * 1024 * 1024
    choice_path = _choice(repo)
    with choice_path.open("wb") as fh:  # sparse: cheap to make, slow to read whole
        fh.seek(big)
        fh.write(b'{"active_recall": true}\n')

    # Measure exact bytes read from the choice file rather than relying on I/O timing.
    orig_open = Path.open
    target_resolved = choice_path.resolve()
    bytes_read_calls: list[int] = []

    class _CountingFile:
        def __init__(self, wrapped) -> None:
            self._wrapped = wrapped
            self.bytes_read = 0

        def read(self, size: int = -1):
            data = self._wrapped.read(size)
            self.bytes_read += len(data)
            return data

        def read1(self, size: int = -1):
            data = self._wrapped.read1(size)
            self.bytes_read += len(data)
            return data

        def readline(self, size: int = -1):
            data = self._wrapped.readline(size)
            self.bytes_read += len(data)
            return data

        def readlines(self, hint: int = -1):
            lines = self._wrapped.readlines(hint)
            self.bytes_read += sum(len(line) for line in lines)
            return lines

        def readinto(self, buf):
            n = self._wrapped.readinto(buf)
            if n:
                self.bytes_read += n
            return n

        def __iter__(self):
            for line in self._wrapped:
                self.bytes_read += len(line)
                yield line

        def __enter__(self):
            self._wrapped.__enter__()
            return self

        def __exit__(self, *exc):
            bytes_read_calls.append(self.bytes_read)
            return self._wrapped.__exit__(*exc)

        def __getattr__(self, name: str):
            return getattr(self._wrapped, name)

    def _counting_open(self: Path, *args, **kwargs):
        fh = orig_open(self, *args, **kwargs)
        try:
            if self.resolve() == target_resolved:
                return _CountingFile(fh)
        except OSError:
            pass
        return fh

    monkeypatch.setattr(Path, "open", _counting_open)
    assert ar.repo_opted_out(repo) is True  # malformed: off
    assert ar.repo_opted_out(repo, warn=True) is True
    assert "larger than 4096 bytes" in capsys.readouterr().err
    assert len(bytes_read_calls) == 2
    assert all(0 < n <= ar.ACTIVE_RECALL_SETTINGS_MAX_BYTES + 1 for n in bytes_read_calls), (
        f"expected bounded reads <= {ar.ACTIVE_RECALL_SETTINGS_MAX_BYTES + 1} bytes, got {bytes_read_calls}"
    )

    # Verify the shell hook's independent choice-file read bound on BOTH:
    # (1) a 512 MiB sparse file (catches unbounded shell pipelines like `tr`/`grep`),
    # (2) a 64 MiB non-NUL ASCII file with a no-op python3 stub isolating the shell
    #     fast-path (catches dropping `-n 4097` from `read -r -d ''`, which would
    #     otherwise stop at the first NUL byte of a sparse hole).
    import os
    import resource

    def _measure_shell_hook(size_bytes: int) -> tuple[float, float]:
        with choice_path.open("wb") as fh:
            fh.seek(size_bytes)
            fh.write(b'{"active_recall": true}\n')
        r0 = resource.getrusage(resource.RUSAGE_CHILDREN)
        c0 = r0.ru_utime + r0.ru_stime
        t0 = time.monotonic()
        proc = _run_hook({"hook_event_name": "UserPromptSubmit", "session_id": "s-big",
                          "cwd": str(repo), "prompt": PROMPT}, repo)
        wall = time.monotonic() - t0
        r1 = resource.getrusage(resource.RUSAGE_CHILDREN)
        child_cpu = (r1.ru_utime + r1.ru_stime) - c0
        assert proc.returncode == 0 and "L-1" not in proc.stdout
        return child_cpu, wall

    pairs = [
        (_measure_shell_hook(8 * 1024), _measure_shell_hook(512 * 1024 * 1024))
        for _ in range(2)
    ]
    small_cpu = min(s[0] for s, _ in pairs)
    big_cpu = min(lg[0] for _, lg in pairs)
    big_wall = min(lg[1] for _, lg in pairs)
    assert big_wall < 15.0, (small_cpu, big_cpu, big_wall)
    assert big_cpu < max(small_cpu * 8.0, 1.0), (
        f"shell hook CPU grew with sparse choice-file size: 8KiB={small_cpu:.3f}s, 512MiB={big_cpu:.3f}s"
    )

    stub_bin = repo.parent / "_stub_py_bin"
    stub_bin.mkdir(exist_ok=True)
    py_stub = stub_bin / "python3"
    py_stub.write_text("#!/bin/sh\necho STUB_PY_RAN\nexit 0\n", encoding="utf-8")
    py_stub.chmod(0o755)
    shell_env = dict(os.environ, PATH=f"{stub_bin}:{os.environ.get('PATH', '')}")
    # Omit `cwd` from the payload so the hook inspects `$PWD` directly (even if
    # tmp_path contains non-ASCII characters that json.dumps escapes as \uXXXX).
    payload_str = json.dumps({
        "hook_event_name": "UserPromptSubmit", "session_id": "s-nonnul",
        "prompt": PROMPT,
    })

    # Positive control: exact opt-out short-circuits in shell without invoking python3.
    choice_path.write_bytes(b'{"active_recall": false}\n')
    ctrl = subprocess.run(
        ["bash", str(RECALL_HOOK)], input=payload_str, text=True,
        capture_output=True, cwd=repo, env=shell_env, timeout=15, check=False,
    )
    assert ctrl.returncode == 0 and "STUB_PY_RAN" not in ctrl.stdout, ctrl.stdout

    def _measure_shell_non_nul(size_bytes: int) -> tuple[float, float]:
        choice_path.write_bytes(b" " * size_bytes + b'{"active_recall": true}\n')
        r0 = resource.getrusage(resource.RUSAGE_CHILDREN)
        c0 = r0.ru_utime + r0.ru_stime
        t0 = time.monotonic()
        proc = subprocess.run(
            ["bash", str(RECALL_HOOK)], input=payload_str, text=True,
            capture_output=True, cwd=repo, env=shell_env, timeout=15, check=False,
        )
        wall = time.monotonic() - t0
        r1 = resource.getrusage(resource.RUSAGE_CHILDREN)
        child_cpu = (r1.ru_utime + r1.ru_stime) - c0
        assert proc.returncode == 0 and "STUB_PY_RAN" in proc.stdout and "L-1" not in proc.stdout
        return child_cpu, wall

    try:
        nn_pairs = [
            (_measure_shell_non_nul(8 * 1024), _measure_shell_non_nul(64 * 1024 * 1024))
            for _ in range(2)
        ]
    finally:
        choice_path.write_bytes(b'{"active_recall": false}\n')
    nn_small = min(s[0] for s, _ in nn_pairs)
    nn_big = min(lg[0] for _, lg in nn_pairs)
    nn_wall = min(lg[1] for _, lg in nn_pairs)
    assert nn_wall < 15.0, (nn_small, nn_big, nn_wall)
    assert nn_big < max(nn_small * 10.0, 0.15), (
        f"shell hook CPU grew with non-NUL choice-file size: 8KiB={nn_small:.4f}s, 64MiB={nn_big:.4f}s"
    )
