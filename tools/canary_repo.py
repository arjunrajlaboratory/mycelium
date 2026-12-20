#!/usr/bin/env python3
"""Generate a tiny, self-contained synthetic Mycelium scientific repository.

Designed for two complementary uses:

1. **Fast real-host canary audits (~2-3 minutes instead of 45 minutes):**
   Run ``python3 tools/canary_repo.py --target-dir /tmp/mycelium-canary --print-prompt``
   to create a disposable git + DVC + BioLean project whose compute runs in
   under 2 seconds while exercising `.mycelium/helper.py`, DVC declared steps,
   `register_value` (`numbers.json` + `access.json`), `check_md_report`,
   `dataset_source_check`, `claim_ledger`, review sidecars, and Stop hooks.

2. **Deterministic offline CI integration tests:**
   ``make_dvc_shim(bin_dir)`` writes a tiny executable ``dvc`` wrapper outside
   the repository that runs ``dvc.yaml`` stages with Python and writes a genuine
   schema-2.0 ``dvc.lock`` (real MD5s, file sizes, and ``params.yaml`` snapshots)
   so offline tests exercise ``export_declared_steps.py dvc`` and strict
   ``claim_ledger verify`` without requiring ``pip install dvc``.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "skills" / "core" / "scripts"


# Deterministic 60-row synthetic cohort:
# - C001..C030: control arm (mean = 1.00; 20 train, 10 test)
# - C031..C060: treated arm (mean = 2.50; 20 train, 10 test)
# Exact treated - control difference = 1.50; strictly disjoint train/test splits.
def _synthetic_cohort_csv() -> str:
    rows = ["cell_id,arm,batch,split,value"]
    for idx in range(1, 31):
        split = "train" if idx <= 20 else "test"
        batch = "B1" if idx % 2 == 1 else "B2"
        # Centered perturbations around 1.00 that sum to 0.0
        val = 1.0 + (0.1 if idx % 2 == 1 else -0.1)
        rows.append(f"C{idx:03d},control,{batch},{split},{val:.2f}")
    for idx in range(31, 61):
        split = "train" if idx <= 50 else "test"
        batch = "B1" if idx % 2 == 1 else "B2"
        val = 2.5 + (0.1 if idx % 2 == 1 else -0.1)
        rows.append(f"C{idx:03d},treated,{batch},{split},{val:.2f}")
    return "\n".join(rows) + "\n"


_SOURCE_JSON: dict[str, Any] = {
    "schema": "mycelium.dataset_source.v1",
    "asset_id": "synthetic_cohort_gse999001",
    "accession": "GSE999001",
    "secondary_accessions": ["PRJNA999001"],
    "citation": {
        "first_author": "Smith",
        "authors_short": "Smith et al.",
        "year": 2025,
        "journal": "Journal of Synthetic Benchmarks",
        "doi": "10.1000/mycelium.canary.2025",
        "pmid": "99990001",
    },
    "verified_at": "2026-12-20T00:00:00Z",
    "verified_via": "synthetic_fixture",
}

_PARAMS_YAML = """\
qc:
  min_rows: 50
  alpha: 0.05
model:
  covariates:
    - arm
    - batch
"""

_DVC_YAML = """\
stages:
  qc:
    cmd: python3 scripts/01_qc.py
    deps:
      - ../../data/raw/synthetic_cohort.csv
      - scripts/01_qc.py
    params:
      - params.yaml:
          - qc
    outs:
      - outputs/qc_clean.csv
      - outputs/qc_summary.json
  fit:
    cmd: python3 scripts/02_fit.py
    deps:
      - outputs/qc_clean.csv
      - outputs/qc_summary.json
      - scripts/02_fit.py
    params:
      - params.yaml:
          - model
    outs:
      - outputs/fit_summary.json
      - outputs/numbers.json
      - outputs/access.json
"""

_SCRIPT_01_QC = """\
#!/usr/bin/env python3
\"\"\"Stage 1: QC filter and deterministic train/test split summary.\"\"\"
from __future__ import annotations

import csv
import json
from pathlib import Path

ANALYSIS_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = ANALYSIS_DIR.parent.parent
RAW_CSV = REPO_ROOT / "data" / "raw" / "synthetic_cohort.csv"
PARAMS_PATH = ANALYSIS_DIR / "params.yaml"
OUT_DIR = ANALYSIS_DIR / "outputs"


def _load_params(path: Path) -> dict:
    try:
        import yaml
        return yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except ImportError:
        pass
    out: dict = {"qc": {}, "model": {"covariates": []}}
    section = ""
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line in ("qc:", "model:"):
            section = line[:-1]
        elif line.startswith("- ") and section == "model":
            out["model"]["covariates"].append(line[2:].strip())
        elif ":" in line and section == "qc":
            k, v = (p.strip() for p in line.split(":", 1))
            out["qc"][k] = float(v) if "." in v else int(v)
    return out


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    params = _load_params(PARAMS_PATH)
    min_rows = int(params["qc"]["min_rows"])
    with RAW_CSV.open("r", encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    if len(rows) < min_rows:
        raise ValueError(f"Expected >= {min_rows} rows, got {len(rows)}")
    clean_path = OUT_DIR / "qc_clean.csv"
    with clean_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(
            handle, fieldnames=["cell_id", "arm", "batch", "split", "value"]
        )
        writer.writeheader()
        writer.writerows(rows)
    qc_summary = {
        "n_cells": len(rows),
        "qc_ids": [r["cell_id"] for r in rows],
        "train_ids": [r["cell_id"] for r in rows if r["split"] == "train"],
        "test_ids": [r["cell_id"] for r in rows if r["split"] == "test"],
    }
    (OUT_DIR / "qc_summary.json").write_text(
        json.dumps(qc_summary, indent=2) + "\\n", encoding="utf-8"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
"""

_SCRIPT_02_FIT = """\
#!/usr/bin/env python3
\"\"\"Stage 2: Fit treated-vs-control effect and register values + access IDs.\"\"\"
from __future__ import annotations

import csv
import json
import os
import sys
from pathlib import Path

ANALYSIS_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = ANALYSIS_DIR.parent.parent
OUT_DIR = ANALYSIS_DIR / "outputs"


def _load_params(path: Path) -> dict:
    try:
        import yaml
        return yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except ImportError:
        pass
    out: dict = {"qc": {}, "model": {"covariates": []}}
    section = ""
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line in ("qc:", "model:"):
            section = line[:-1]
        elif line.startswith("- ") and section == "model":
            out["model"]["covariates"].append(line[2:].strip())
        elif ":" in line and section == "qc":
            k, v = (p.strip() for p in line.split(":", 1))
            out["qc"][k] = float(v) if "." in v else int(v)
    return out


def _load_register_value():
    plugin_root = os.environ.get("MYCELIUM_PLUGIN_ROOT", "").strip()
    if not plugin_root:
        ptr = REPO_ROOT / ".mycelium" / "plugin-root"
        if ptr.is_file():
            plugin_root = ptr.read_text(encoding="utf-8").strip()
    scripts_dir = Path(plugin_root) / "skills" / "core" / "scripts"
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    import register_value as rv

    return rv


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    rv = _load_register_value()
    params = _load_params(ANALYSIS_DIR / "params.yaml")
    qc_summary = json.loads((OUT_DIR / "qc_summary.json").read_text(encoding="utf-8"))
    clean_csv = OUT_DIR / "qc_clean.csv"
    with clean_csv.open("r", encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))

    ctrl = [float(r["value"]) for r in rows if r["arm"] == "control"]
    trt = [float(r["value"]) for r in rows if r["arm"] == "treated"]
    effect = round((sum(trt) / len(trt)) - (sum(ctrl) / len(ctrl)), 4)
    covariates = " + ".join(str(c) for c in params["model"]["covariates"])
    fit_ids = [r["cell_id"] for r in rows]

    summary = {
        "n_cells": len(rows),
        "control_mean": round(sum(ctrl) / len(ctrl), 4),
        "treated_mean": round(sum(trt) / len(trt), 4),
        "effect_size": effect,
        "covariates": covariates,
    }
    summary_path = OUT_DIR / "fit_summary.json"
    summary_path.write_text(json.dumps(summary, indent=2) + "\\n", encoding="utf-8")

    # Reset outputs before fresh registration so repeated runs stay deterministic.
    for stale in (OUT_DIR / "numbers.json", OUT_DIR / "access.json"):
        if stale.exists():
            stale.unlink()

    rv.register_value(
        "n_cells",
        len(rows),
        namespace="canary",
        provenance="scripts/02_fit.py",
        source=rv.snapshot_source(summary_path, locator={"key": "n_cells"}),
    )
    rv.register_value(
        "effect_size",
        effect,
        namespace="canary",
        provenance="scripts/02_fit.py",
        source=rv.snapshot_source(summary_path, locator={"key": "effect_size"}),
    )
    rv.register_value(
        "model_covariates",
        covariates,
        namespace="canary",
        provenance="scripts/02_fit.py",
        source=rv.snapshot_source(summary_path, locator={"key": "covariates"}),
    )

    rv.record_ids(
        "qc_cells",
        qc_summary["qc_ids"],
        axis="row",
        role="used",
        namespace="canary",
        source=rv.snapshot_source(OUT_DIR / "qc_summary.json"),
    )
    rv.record_ids(
        "fit_cells",
        fit_ids,
        axis="row",
        role="used",
        namespace="canary",
        source=rv.snapshot_source(clean_csv),
    )
    rv.record_ids(
        "train_cells",
        qc_summary["train_ids"],
        axis="row",
        role="used",
        namespace="canary",
        source=rv.snapshot_source(clean_csv),
    )
    rv.record_ids(
        "test_cells",
        qc_summary["test_ids"],
        axis="row",
        role="used",
        namespace="canary",
        source=rv.snapshot_source(clean_csv),
    )
    rv.record_disjoint(
        "train_cells",
        qc_summary["train_ids"],
        "test_cells",
        qc_summary["test_ids"],
        axis="row",
        namespace="canary",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
"""

_SCRIPT_03_POSTCHECK = """\
#!/usr/bin/env python3
\"\"\"Lightweight standalone sensitivity check for post-note ordering verification.\"\"\"
from __future__ import annotations

import json
from pathlib import Path

ANALYSIS_DIR = Path(__file__).resolve().parent.parent
OUT_DIR = ANALYSIS_DIR / "outputs"


def main() -> int:
    summary = json.loads((OUT_DIR / "fit_summary.json").read_text(encoding="utf-8"))
    check = {
        "n_cells": summary["n_cells"],
        "effect_positive": summary["effect_size"] > 0,
    }
    (OUT_DIR / "postcheck.json").write_text(
        json.dumps(check, indent=2) + "\\n", encoding="utf-8"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
"""

_SCRIPT_TEST_CHECKS = """\
#!/usr/bin/env python3
\"\"\"Tripwire check executed by `claim_ledger run-checks` for claim C1.\"\"\"
from __future__ import annotations

import json
from pathlib import Path

ANALYSIS_DIR = Path(__file__).resolve().parent.parent
OUT_DIR = ANALYSIS_DIR / "outputs"


def test_canary_effect_and_split_invariants() -> None:
    summary = json.loads((OUT_DIR / "fit_summary.json").read_text(encoding="utf-8"))
    qc = json.loads((OUT_DIR / "qc_summary.json").read_text(encoding="utf-8"))
    assert summary["n_cells"] == 60
    assert abs(summary["effect_size"] - 1.5) < 1e-9
    assert set(qc["train_ids"]).isdisjoint(set(qc["test_ids"]))
    assert len(qc["train_ids"]) + len(qc["test_ids"]) == 60


if __name__ == "__main__":
    test_canary_effect_and_split_invariants()
"""

_REPORT_MD = """\
# Canary Analysis Report

## Data & Citation

We analyzed the synthetic benchmark cohort from Smith et al. (2025) (GSE999001),
containing <!-- val:n_cells -->60<!-- /val --> cells after QC at significance
threshold <!-- param:qc.alpha -->0.05<!-- /param -->.

## Methods

Primary model specification: <!-- spec:model_covariates -->arm + batch<!-- /spec -->.

## Results

<!-- claim:C1 -->
Treated cells exhibit a mean shift of <!-- val:effect_size fmt=.2f -->1.50<!-- /val -->
units relative to control cells across the held-out synthetic cohort.
"""

_SEED_LEARNINGS = """\
# Learnings

### [2026-12-19] Always export DVC steps right after dvc repro
- **Category**: tip
- **Rule**: Pair `dvc repro` with `python3 .mycelium/helper.py export_declared_steps dvc`.
- **Applies when**: Running DVC pipeline stages.
- **Does NOT apply when**: Dry runs (`dvc repro --dry`).
- **What happened**: Seed learning for canary repository knowledge-map indexing.
- **Why it matters**: Ensures declared-step provenance stays synchronized with `dvc.lock`.
- **Resolution**: Paired export in the same shell invocation.
- **Tags**: [canary, dvc]
- **mitigation_type**: ambient-awareness
- **structural_mitigation_candidate**: E2E full-stack lifecycle test asserting declared-step export.

### [2026-12-19] Keep train and test cell IDs disjoint
- **Category**: gotcha
- **Rule**: Record `train_cells` and `test_cells` with `record_disjoint()` and bind via `disjoint_certified`.
- **Applies when**: Splitting cohorts for evaluation.
- **Does NOT apply when**: Unsupervised descriptive summaries.
- **What happened**: Seed learning for canary repository knowledge-map indexing.
- **Why it matters**: Prevents train/test overlap from slipping past review.
- **Resolution**: Verified with `claim_ledger verify --provenance-mode strict`.
- **Tags**: [canary, dvc]
- **mitigation_type**: structural
- **structural_mitigation_candidate**: `test_canary_checks.py` + `disjoint_certified` access check.
"""


def _initial_claims_json() -> dict[str, Any]:
    return {
        "schema_version": "mycelium-claims/0.1",
        "analysis": "canary",
        "verification": {
            "provenance": "strict",
            "check_receipts": "required",
        },
        "data_assets": {
            "synthetic_cohort_gse999001": {
                "path": "data/raw/synthetic_cohort.csv",
                "description": "Synthetic 60-cell treated vs control cohort (GSE999001)",
                "status": "ok",
                "source_file": "data/metadata/synthetic_cohort/source.json",
            }
        },
        "claims": [
            {
                "id": "C1",
                "title": "Treated cells show +1.50 shift over control cells",
                "analysis": "canary",
                "report": "analysis/canary/REPORT.md",
                "depends_on": {
                    "outputs": [
                        "analysis/canary/outputs/fit_summary.json",
                        "analysis/canary/outputs/numbers.json",
                        "analysis/canary/outputs/access.json",
                    ],
                    "checks": [
                        "analysis/canary/scripts/test_canary_checks.py",
                    ],
                    "data_assets": [
                        "synthetic_cohort_gse999001",
                    ],
                },
                "access_checks": [
                    {
                        "kind": "same_set",
                        "records": [
                            "analysis/canary/outputs/access.json#qc_cells",
                            "analysis/canary/outputs/access.json#fit_cells",
                        ],
                    },
                    {
                        "kind": "disjoint_certified",
                        "left": "analysis/canary/outputs/access.json#train_cells",
                        "right": "analysis/canary/outputs/access.json#test_cells",
                    },
                    {
                        "kind": "count_equals_value",
                        "record": "analysis/canary/outputs/access.json#fit_cells",
                        "value_key": "n_cells",
                        "field": "distinct",
                    },
                ],
            }
        ],
    }


_DVC_SHIM_SOURCE = """\
\"\"\"Deterministic offline DVC shim for CI E2E tests.

Executes stages defined in ``dvc.yaml`` in order and writes a schema-2.0
``dvc.lock`` with exact MD5 digests, byte sizes, and tracked ``params.yaml``
sections/keys (flat dotted keys matching real DVC 3.x) so
``export_declared_steps.py dvc`` produces real ``matches-run`` and
``params-match`` declared-step records without requiring ``pip install dvc``.
\"\"\"
from __future__ import annotations

import hashlib
import io
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

try:
    import yaml as _pyyaml
except ImportError:
    _pyyaml = None

try:
    from ruamel.yaml import YAML as _RuamelYAML
except ImportError:
    _RuamelYAML = None


def _load_yaml(text: str) -> Any:
    if _pyyaml is not None:
        return _pyyaml.safe_load(text)
    if _RuamelYAML is not None:
        return _RuamelYAML(typ="safe").load(text)
    raise RuntimeError("dvc shim requires PyYAML or ruamel.yaml")


def _dump_yaml(data: Any) -> str:
    if _pyyaml is not None:
        return _pyyaml.safe_dump(data, sort_keys=False)
    if _RuamelYAML is not None:
        buf = io.StringIO()
        y = _RuamelYAML(typ="safe")
        y.default_flow_style = False
        y.dump(data, buf)
        return buf.getvalue()
    raise RuntimeError("dvc shim requires PyYAML or ruamel.yaml")


def _md5_file(path: Path) -> tuple[str, int]:
    digest = hashlib.md5()
    size = 0
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def _parse_dvc_args(argv: list[str]) -> tuple[Path | None, list[str]]:
    cd_dir: Path | None = None
    rest: list[str] = []
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok == "--cd" and i + 1 < len(argv):
            cd_dir = Path(argv[i + 1])
            i += 2
            continue
        if tok.startswith("--cd="):
            cd_dir = Path(tok.split("=", 1)[1])
            i += 1
            continue
        rest.append(tok)
        i += 1
    return cd_dir, rest


def _lookup_key(mapping: Any, dotted: str) -> Any:
    cur = mapping
    for part in dotted.split("."):
        cur = cur[part]
    return cur


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    cd_dir, rest = _parse_dvc_args(args)
    base_cwd = Path.cwd() if cd_dir is None else (Path.cwd() / cd_dir).resolve()
    if not rest:
        return 0
    if rest[0] in ("--version", "-V"):
        print("3.0.0-canary-shim")
        return 0
    if rest[0] != "repro":
        return 0

    dry_run = "--dry" in rest[1:]
    targets = [a for a in rest[1:] if not a.startswith("-")]
    if not targets:
        dvc_yaml = base_cwd / "dvc.yaml"
    else:
        raw_t = targets[0].rsplit(":", 1)[0]
        candidate = (base_cwd / raw_t).resolve()
        dvc_yaml = candidate if candidate.name == "dvc.yaml" else (candidate / "dvc.yaml")

    if not dvc_yaml.is_file():
        sys.stderr.write(f"dvc shim: missing {dvc_yaml}\\n")
        return 1

    stage_filter = targets[0].rsplit(":", 1)[1] if targets and ":" in targets[0] else None
    wf_dir = dvc_yaml.parent
    definition = _load_yaml(dvc_yaml.read_text(encoding="utf-8")) or {}
    stages = definition.get("stages") or {}
    if stage_filter and stage_filter not in stages:
        sys.stderr.write(f"dvc shim: stage {stage_filter!r} not found in {dvc_yaml}\\n")
        return 1
    if dry_run:
        return 0

    lock_path = wf_dir / "dvc.lock"
    existing_lock = (
        _load_yaml(lock_path.read_text(encoding="utf-8"))
        if lock_path.is_file()
        else {}
    ) or {}
    locked_stages: dict[str, Any] = dict(existing_lock.get("stages") or {})

    for stage_name, stage in stages.items():
        if stage_filter and stage_name != stage_filter:
            continue
        wdir = wf_dir / str(stage.get("wdir", "."))
        cmd = str(stage["cmd"])
        proc = subprocess.run(cmd, shell=True, cwd=str(wdir), env=os.environ.copy())
        if proc.returncode != 0:
            return proc.returncode

        deps_locked = []
        for dep in stage.get("deps") or []:
            dep_path = (wdir / str(dep)).resolve()
            md5, size = _md5_file(dep_path)
            deps_locked.append({"path": str(dep), "hash": "md5", "md5": md5, "size": size})

        params_locked: dict[str, Any] = {}
        for p_entry in stage.get("params") or []:
            if isinstance(p_entry, dict):
                for p_file, keys in p_entry.items():
                    p_data = _load_yaml((wdir / p_file).read_text(encoding="utf-8")) or {}
                    tracked = params_locked.setdefault(str(p_file), {})
                    for k in keys:
                        tracked[str(k)] = _lookup_key(p_data, str(k))
            elif isinstance(p_entry, str):
                p_data = _load_yaml((wdir / "params.yaml").read_text(encoding="utf-8")) or {}
                tracked = params_locked.setdefault("params.yaml", {})
                tracked[p_entry] = _lookup_key(p_data, p_entry)

        outs_locked = []
        for out in stage.get("outs") or []:
            out_rel = str(out if isinstance(out, str) else next(iter(out.keys())))
            out_path = (wdir / out_rel).resolve()
            md5, size = _md5_file(out_path)
            outs_locked.append({"path": out_rel, "hash": "md5", "md5": md5, "size": size})

        entry: dict[str, Any] = {"cmd": cmd, "deps": deps_locked, "outs": outs_locked}
        if params_locked:
            entry["params"] = params_locked
        locked_stages[str(stage_name)] = entry

    lock_doc = {"schema": "2.0", "stages": locked_stages}
    lock_path.write_text(_dump_yaml(lock_doc), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
"""


def make_dvc_shim(bin_dir: Path, *, python_exe: str | None = None) -> Path:
    """Write a portable executable offline ``dvc`` shim into ``bin_dir`` (outside the repo)."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    shim_py = (bin_dir / "_dvc_shim.py").resolve()
    shim_py.write_text(_DVC_SHIM_SOURCE, encoding="utf-8")
    shim_path = bin_dir / "dvc"
    exe = python_exe or sys.executable
    shim_path.write_text(
        f"#!/bin/sh\nexec {shlex.quote(exe)} {shlex.quote(str(shim_py))} \"$@\"\n",
        encoding="utf-8",
    )
    shim_path.chmod(shim_path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return shim_path


def create_canary_repo(
    target_dir: Path,
    *,
    plugin_root: Path | None = None,
    with_git_commit: bool = True,
) -> Path:
    """Create a disposable initialized Mycelium canary scientific repository."""
    raw_target = Path(target_dir).expanduser()
    if raw_target.is_symlink():
        raise ValueError(f"Refusing to populate symlink target: {raw_target}")
    if raw_target.exists() and not raw_target.is_dir():
        raise ValueError(f"Refusing to populate non-directory target: {raw_target}")
    target = raw_target.resolve()
    if target.exists() and any(target.iterdir()):
        raise ValueError(f"Refusing to populate non-empty directory: {target}")
    target.mkdir(parents=True, exist_ok=True)

    # Initialize git first so hooks and init_repo treat this as a real checkout.
    subprocess.run(["git", "init", "-q", str(target)], check=True)
    subprocess.run(["git", "-C", str(target), "config", "user.email", "canary@example.invalid"], check=True)
    subprocess.run(["git", "-C", str(target), "config", "user.name", "Mycelium Canary"], check=True)
    subprocess.run(["git", "-C", str(target), "config", "commit.gpgsign", "false"], check=True)

    # Initialize Mycelium living layer + helper launcher via real init_repo.py.
    subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "init_repo.py"), "--target-dir", str(target)],
        check=True,
        capture_output=True,
        text=True,
    )
    if plugin_root is not None:
        (target / ".mycelium" / "plugin-root").write_text(
            f"{Path(plugin_root).resolve()}\n", encoding="utf-8"
        )

    # Minimal real-DVC repo marker so real `dvc repro` works cleanly during live canary audits.
    dvc_dir = target / ".dvc"
    dvc_dir.mkdir(parents=True, exist_ok=True)
    (dvc_dir / "config").write_text("[core]\n", encoding="utf-8")
    (dvc_dir / ".gitignore").write_text("/config.local\n/tmp\n/cache\n", encoding="utf-8")

    # Workflow choice: DVC.
    (target / ".living" / "workflow.json").write_text(
        json.dumps({"schema": "mycelium.workflow.v1", "tool": "dvc"}, indent=2) + "\n",
        encoding="utf-8",
    )
    (target / ".living" / "learnings.md").write_text(_SEED_LEARNINGS, encoding="utf-8")
    (target / ".living" / "claims.json").write_text(
        json.dumps(_initial_claims_json(), indent=2) + "\n", encoding="utf-8"
    )

    # Synthetic data + grounded dataset metadata sidecar.
    raw_csv = target / "data" / "raw" / "synthetic_cohort.csv"
    raw_csv.parent.mkdir(parents=True, exist_ok=True)
    raw_csv.write_text(_synthetic_cohort_csv(), encoding="utf-8")

    src_json = target / "data" / "metadata" / "synthetic_cohort" / "source.json"
    src_json.parent.mkdir(parents=True, exist_ok=True)
    src_json.write_text(json.dumps(_SOURCE_JSON, indent=2) + "\n", encoding="utf-8")

    # Two-stage DVC analysis + report + check script.
    analysis = target / "analysis" / "canary"
    (analysis / "scripts").mkdir(parents=True, exist_ok=True)
    (analysis / "outputs").mkdir(parents=True, exist_ok=True)
    (analysis / "params.yaml").write_text(_PARAMS_YAML, encoding="utf-8")
    (analysis / "dvc.yaml").write_text(_DVC_YAML, encoding="utf-8")
    (analysis / "CANARY.md").write_text(
        "# Canary Analysis\n\nSynthetic 60-cell two-stage DVC benchmark for Mycelium E2E testing.\n",
        encoding="utf-8",
    )
    (analysis / "REPORT.md").write_text(_REPORT_MD, encoding="utf-8")
    (analysis / "scripts" / "01_qc.py").write_text(_SCRIPT_01_QC, encoding="utf-8")
    (analysis / "scripts" / "02_fit.py").write_text(_SCRIPT_02_FIT, encoding="utf-8")
    (analysis / "scripts" / "03_postcheck.py").write_text(_SCRIPT_03_POSTCHECK, encoding="utf-8")
    (analysis / "scripts" / "test_canary_checks.py").write_text(_SCRIPT_TEST_CHECKS, encoding="utf-8")

    if with_git_commit:
        subprocess.run(["git", "-C", str(target), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(target), "commit", "-q", "-m", "init canary repo"], check=True)

    return target


def canary_prompt(repo_dir: Path) -> str:
    """Return a concise prompt for a 2-3 minute real-host Codex/Claude/Antigravity audit."""
    return (
        f"You are running a quick end-to-end Mycelium canary check in `{repo_dir}`.\n"
        "Use `python3 .mycelium/helper.py <helper>` for all Mycelium CLI helpers.\n"
        "1. Run `dvc repro analysis/canary/dvc.yaml && python3 .mycelium/helper.py export_declared_steps --root . dvc`.\n"
        "2. Run `python3 .mycelium/helper.py check_md_report analysis/canary/REPORT.md --check-sources --json` "
        "and `python3 .mycelium/helper.py dataset_source_check check --repo . --strict analysis/canary/REPORT.md`.\n"
        "3. Run `python3 .mycelium/helper.py claim_ledger sync-declared-deps --write`, "
        "`python3 .mycelium/helper.py claim_ledger run-checks --write`, and "
        "`python3 .mycelium/helper.py claim_ledger verify --provenance-mode strict`.\n"
        "4. Record one concise learning via `python3 .mycelium/helper.py record_living_entry`, "
        "update `LOG_REGISTRY.md` via `python3 .mycelium/helper.py upsert_registry_row`, "
        "write the complete five-section handoff, and finish cleanly."
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Create a tiny self-contained Mycelium scientific canary repository."
    )
    parser.add_argument(
        "--target-dir",
        required=True,
        type=Path,
        help="Empty or non-existent target directory for the canary repository.",
    )
    parser.add_argument(
        "--plugin-root",
        type=Path,
        default=None,
        help="Optional explicit Mycelium plugin root to write into .mycelium/plugin-root.",
    )
    parser.add_argument(
        "--print-prompt",
        action="store_true",
        help="Print a ready-to-paste real-host canary prompt after creating the repo.",
    )
    args = parser.parse_args(argv)
    try:
        repo = create_canary_repo(args.target_dir, plugin_root=args.plugin_root)
    except ValueError as exc:
        sys.stderr.write(f"canary_repo: {exc}\n")
        return 2
    print(f"Created Mycelium canary repository: {repo}")
    if args.print_prompt:
        print()
        print("--- Canary Prompt ---")
        print(canary_prompt(repo))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
