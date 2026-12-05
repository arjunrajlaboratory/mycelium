"""The ".living/ not updated" Stop block says what satisfies it.

In two live Codex turns the agent read mycelium-stop-check.sh to work out
what would satisfy Stop, never used record_living_entry.py, and appended
paragraphs inside an existing learning of an append-only log.
"""

from __future__ import annotations

import shlex
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_combined_living_patch_stop import _patch, _repo, _start, _stop  # noqa: E402

pytestmark = pytest.mark.platform


def test_block_names_what_satisfies_it(tmp_path):
    """A live Codex agent read this hook's source to learn what Stop wanted,
    then extended an existing learning in place. The block itself names the
    files Stop checks and the exact recorder command."""
    repo = _repo(tmp_path)
    sid = "howto"
    _start(repo, sid)
    _patch(repo, sid, {"analysis/qc/run_qc.py": "print('v2')"})
    reason = _stop(repo, sid)["reason"]
    assert "but .living/ not updated" in reason
    for name in (".living/learnings.md", "decisions.md", "conventions.md", "findings/"):
        assert name in reason
    command = reason.split("python3 ", 1)[1].split(" (--help", 1)[0]
    words = shlex.split(command.replace("learning|decision|finding", "learning"))
    assert Path(words[0]).name == "record_living_entry.py" and Path(words[0]).is_file()
    assert words[1:] == ["learning", "--living-dir", str(repo / ".living")]
    assert "never edit or extend an existing one in place" in reason
    assert "last-session.md" in reason
