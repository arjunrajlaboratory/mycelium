"""The ".living/ not updated" Stop block says what satisfies it.

In two live Codex turns the agent read mycelium-stop-check.sh to work out
what would satisfy Stop, never used record_living_entry.py, and appended
paragraphs inside an existing learning of an append-only log.
"""

from __future__ import annotations

import re
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_combined_living_patch_stop import _patch, _repo, _start, _stop  # noqa: E402

pytestmark = pytest.mark.platform


def test_block_names_what_satisfies_it(tmp_path):
    """A live Codex agent read this hook's source to learn what Stop wanted,
    then extended an existing learning in place. The block itself names the
    files Stop checks and a recorder command that runs exactly as printed."""
    repo = _repo(tmp_path)
    sid = "howto"
    _start(repo, sid)
    _patch(repo, sid, {"analysis/qc/run_qc.py": "print('v2')"})
    reason = _stop(repo, sid)["reason"]
    assert "but .living/ not updated" in reason
    for name in (".living/learnings.md", "decisions.md", "conventions.md", "findings/"):
        assert name in reason
    commands = re.findall(r"`([^`]*)`", reason)
    assert len(commands) == 1, reason
    words = shlex.split(commands[0])
    assert words[0] == "python3"
    assert Path(words[1]).name == "helper.py" and Path(words[1]).parent.name == ".mycelium"
    assert Path(words[1]).is_file()
    assert words[2:] == ["record_living_entry", "learning", "--living-dir", str(repo / ".living"), "--help"]
    # Run as printed: the shell would run the same words (no pipeline, no
    # unquoted metacharacters), and it lists a learning's fields.
    shown = subprocess.run(commands[0], shell=True, cwd=repo, capture_output=True,
                           text=True, check=False, timeout=60)
    assert shown.returncode == 0, shown.stderr
    assert "--title" in shown.stdout and "--why-it-matters" in shown.stdout
    # The prose names the other entry types as subcommands of the same tool.
    assert "the decision and finding subcommands work the same way" in reason
    for other in ("decision", "finding"):
        alt = subprocess.run([*words[:3], other, *words[4:]], cwd=repo, capture_output=True,
                             text=True, check=False, timeout=60)
        assert alt.returncode == 0, alt.stderr
    assert "Add a new entry for this work rather than rewriting an existing one" in reason
    # The post-action protocol (CRYSTALLIZE) and the harden skill update
    # fields of existing entries; the block must not forbid that.
    assert "never edit" not in reason
    assert "Source: citations or mitigation_type" in reason
    assert "last-session.md" in reason
