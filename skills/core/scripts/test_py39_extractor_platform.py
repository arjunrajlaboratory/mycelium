"""Platform test exercising extract_data_lineage_event.py under macOS /usr/bin/python3 (< 3.10).

On macOS GUI hosts (Codex Desktop, etc.), launchd's minimal PATH resolves bare
``python3`` to Apple's ``/usr/bin/python3`` (3.9.6). Marked ``platform`` so the
macOS CI lane runs it directly against the system interpreter.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.platform


def test_extract_runs_under_system_python39_when_available(tmp_path: Path) -> None:
    """When macOS /usr/bin/python3 (< 3.10) is present, run the CLI directly under it."""
    sys_py = Path("/usr/bin/python3")
    if not sys_py.exists():
        pytest.skip("/usr/bin/python3 not present")
    ver = subprocess.run(
        [str(sys_py), "-c", "import sys; print(sys.version_info[0], sys.version_info[1])"],
        capture_output=True,
        text=True,
        check=False,
    )
    if ver.returncode != 0:
        pytest.skip("/usr/bin/python3 not runnable")
    major, minor = (int(tok) for tok in ver.stdout.strip().split()[:2])
    if (major, minor) >= (3, 10):
        pytest.skip(f"/usr/bin/python3 is {major}.{minor}, not < 3.10")

    root = Path(os.path.realpath(tmp_path))
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (root / "sub").mkdir()
    (root / "input.csv").write_text("x\n1\n")
    (root / "out.csv").write_text("x\n1\n")
    (root / "report.py").write_text(
        "import pandas as pd\n"
        "CFG = {'src': 'input.csv', 'dst': 'out.csv'}\n"
        "df = pd.read_csv(CFG['src'])\n"
        "df.to_csv(CFG['dst'])\n"
    )
    helper = Path(__file__).resolve().parent / "extract_data_lineage_event.py"

    # 1. File script invocation (including `cd ..` to exercise strict realpath path).
    r_file = subprocess.run(
        [
            str(sys_py),
            str(helper),
            "--cwd",
            str(root / "sub"),
            "--ts",
            "2026-12-13T00:00:00Z",
            "--bash-cmd",
            "cd .. && python3 report.py",
            "--repo-root",
            str(root),
            "--bash-exit",
            "0",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert r_file.returncode == 0, f"stderr: {r_file.stderr}"
    ev_file = json.loads(r_file.stdout.strip().splitlines()[0])
    assert [Path(r["path"]).name for r in ev_file["inputs"]] == ["input.csv"]
    assert [Path(r["path"]).name for r in ev_file["outputs"]] == ["out.csv"]

    # 2. Inline python3 -c invocation.
    r_inline = subprocess.run(
        [
            str(sys_py),
            str(helper),
            "--cwd",
            str(root),
            "--ts",
            "2026-12-13T00:00:00Z",
            "--bash-cmd",
            "python3 -c \"import pandas as pd; pd.read_csv('input.csv')\"",
            "--repo-root",
            str(root),
            "--bash-exit",
            "0",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert r_inline.returncode == 0, f"stderr: {r_inline.stderr}"
    ev_inline = json.loads(r_inline.stdout.strip().splitlines()[0])
    assert [Path(r["path"]).name for r in ev_inline["inputs"]] == ["input.csv"]
