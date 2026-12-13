"""Platform-marked hook tests for compact observation manifests in Stop."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.platform


def test_data_lineage_stop_declared_note_gate_fires_on_compact_observations(
    tmp_path: Path,
) -> None:
    """mycelium-data-lineage-stop.sh grep gate still triggers declared_note on compact manifests."""
    repo = tmp_path / "repo"
    (repo / ".living" / "log").mkdir(parents=True)
    (repo / ".living" / "learnings.md").write_text("# Learnings\n", encoding="utf-8")
    (repo / "out").mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True
    )
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(repo), "add", ".living/learnings.md"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)
    (repo / ".living" / "workflow.json").write_text(
        json.dumps({"workflow": {"tool": "dvc"}}), encoding="utf-8"
    )
    hooks_dir = Path(__file__).parent.parent / "hooks"
    env = dict(os.environ)
    env["MYCELIUM_HOOK_HOST"] = "codex"
    start_res = subprocess.run(
        ["/bin/bash", str(hooks_dir / "mycelium-health.sh")],
        input=json.dumps({"cwd": str(repo), "session_id": "s1", "source": "startup"}),
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert start_res.returncode == 0, start_res.stderr
    (repo / ".mycelium" / "io" / "obs" / "codex").mkdir(parents=True, exist_ok=True)
    out_csv = repo / "out" / "result.csv"
    out_csv.write_bytes(b"x\n1\n")
    st = os.lstat(out_csv)
    sha = hashlib.sha256(b"x\n1\n").hexdigest()
    (repo / ".mycelium" / "io" / "obs" / "codex" / "s1.ndjson").write_text(
        json.dumps({
            "kind": "observation",
            "version": 1,
            "observation_id": "codex:c1",
            "host": "codex",
            "host_session_id": "s1",
            "status": "no-known-overlap",
            "observed_at": "2026-12-12T15:10:00Z",
            "changes": {
                "created": [{
                    "path": "out/result.csv",
                    "before": None,
                    "after": {
                        "sha256": sha,
                        "hash_status": "hashed",
                        "identity": {
                            "size": st.st_size,
                            "mtime_ns": st.st_mtime_ns,
                            "ctime_ns": st.st_ctime_ns,
                            "ino": st.st_ino,
                            "dev": st.st_dev,
                        },
                    },
                }],
                "modified": [],
                "deleted": [],
                "metadata_only": [],
                "rewritten": [],
                "rename_candidates": [],
                "counts": {"created": 1, "modified": 0, "deleted": 0},
                "capped": False,
            },
        }) + "\n",
        encoding="utf-8",
    )
    run_dirs = [p.parent for p in (repo / ".mycelium").rglob("active-session-log.tmp")]
    assert len(run_dirs) == 1
    run_dir = run_dirs[0]
    (run_dir / "mycelium-data-events.tmp").write_text(
        json.dumps({
            "ts": "2026-12-12T15:10:00Z",
            "kind": "data_command",
            "event_id": "e1",
            "bash_cmd": "echo x > out/result.csv",
            "observation_id": "codex:c1",
            "observation_session": "s1",
            "observation_status": "no-known-overlap",
        }) + "\n",
        encoding="utf-8",
    )
    hook = hooks_dir / "mycelium-data-lineage-stop.sh"
    res = subprocess.run(
        ["/bin/bash", str(hook)],
        input=json.dumps({"cwd": str(repo), "session_id": "s1"}),
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    note_file = run_dir / "declared-note.tmp"
    assert note_file.is_file()
    note_text = note_file.read_text(encoding="utf-8")
    assert "DECLARED STEPS NOTE:" in note_text
    assert "out/result.csv" in note_text
    # Confirm the written manifest itself uses compact observations
    manifests = list((repo / ".living" / "log" / "data-lineage").glob("*.json"))
    assert len(manifests) == 1
    manifest_raw = manifests[0].read_text(encoding="utf-8")
    assert '"created":[{' in manifest_raw
