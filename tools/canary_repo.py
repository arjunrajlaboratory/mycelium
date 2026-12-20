#!/usr/bin/env python3
"""Generate a tiny, self-contained synthetic Mycelium scientific repository.

Designed for two complementary uses:

1. **Fast real-host BioLean smoke / canary audits (~2-3 minutes instead of 45 minutes):**
   Run ``python3 tools/canary_repo.py --target-dir /tmp/mycelium-canary --print-prompt``
   to create a disposable git + DVC + BioLean project whose compute runs in
   under 2 seconds while exercising ``.mycelium/helper.py``, DVC declared steps,
   ``register_value`` (``numbers.json`` + ``access.json``), ``check_md_report``,
   ``dataset_source_check``, ``claim_ledger``, review sidecars, and Stop hooks.

2. **Deterministic offline CI integration tests:**
   ``make_dvc_shim(bin_dir)`` writes a portable executable ``dvc`` wrapper
   outside the repository that executes ``dvc.yaml`` stages in topological
   dependency order, removes pre-existing non-persistent regular-file stage
   outputs inside the repository before execution (preventing stale-output
   certification while never touching directories or paths outside the repo),
   and writes a schema-2.0 ``dvc.lock`` (real MD5s, file sizes, and flat dotted
   ``params.yaml`` snapshots) so offline tests exercise
   ``export_declared_steps.py dvc`` and strict ``claim_ledger verify`` without
   requiring ``pip install dvc``.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "skills" / "core" / "scripts"


def _isolated_git_env(home_dir: Path) -> dict[str, str]:
    """Return a clean subprocess environment isolated from caller Git & HOME state."""
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("GIT_")
        and k
        not in (
            "MYCELIUM_PLUGIN_ROOT",
            "MYCELIUM_STATE_DIR",
            "MYCELIUM_SHARED_STATE_DIR",
            "MYCELIUM__INHERITED_SHARED_STATE_DIR",
            "MYCELIUM_GLOBAL_KNOWLEDGE_DIR",
            "MYCELIUM_DATA_HELPER",
            "MYCELIUM_DATA_EXTRACTOR",
            "MYCELIUM_IO_OBSERVER",
            "MYCELIUM_STOP_NO_CONTINUATION",
            "CODEX_HOME",
        )
    }
    env["HOME"] = str(home_dir)
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    return env


def _write_exclusive_file(path: Path, text: str, mode: int = 0o644) -> None:
    """Create a new regular file without following symlinks or overwriting existing files."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(path), flags, mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
    except Exception:
        try:
            path.unlink()
        except OSError:
            pass
        raise
    os.chmod(str(path), mode)


# Deterministic 60-row synthetic cohort with distinct train vs held-out effects and
# batch confounding on the held-out split:
# - Train (40 cells, C001..C040): balanced across B1/B2, true treated shift = +0.50,
#   batch B2 offset = +0.80.
# - Held-out test (20 cells, C041..C060): imbalanced across B1/B2 (control: 7 B1 / 3 B2;
#   treated: 3 B1 / 7 B2), true batch-adjusted treated shift = +1.50, batch B2 offset = +0.80.
#   * Crude unadjusted test difference = +1.82 (confounded by batch)
#   * Pooled train+test difference != +1.50 (leaks train)
#   * OLS `value ~ 1 + arm + batch` on held-out test (n=20, p=3, df=17) recovers exact
#     beta_arm = +1.50, beta_batch = +0.80, with tiny zero-mean within-cell noise so
#     SE > 0 and two-sided Student-t p-value ~ 7.64e-23 < alpha (0.05).
def _synthetic_cohort_csv() -> str:
    rows = ["cell_id,arm,batch,split,value"]
    cell = 0

    def add_group(arm: str, batch: str, split: str, base: float, noises: list[float]) -> None:
        nonlocal cell
        for eps in noises:
            cell += 1
            rows.append(f"C{cell:03d},{arm},{batch},{split},{base + eps:.4f}")

    n10 = [-0.05, -0.04, -0.03, -0.02, -0.01, 0.01, 0.02, 0.03, 0.04, 0.05]
    n7 = [-0.06, -0.04, -0.02, 0.0, 0.02, 0.04, 0.06]
    n3 = [-0.04, 0.0, 0.04]

    # Train split: 40 cells, shift = +0.50, batch B2 = +0.80
    add_group("control", "B1", "train", 10.00, n10)
    add_group("control", "B2", "train", 10.80, n10)
    add_group("treated", "B1", "train", 10.50, n10)
    add_group("treated", "B2", "train", 11.30, n10)

    # Held-out test split: 20 cells, imbalanced across batches, adjusted shift = +1.50
    add_group("control", "B1", "test", 10.00, n7)
    add_group("control", "B2", "test", 10.80, n3)
    add_group("treated", "B1", "test", 11.50, n3)
    add_group("treated", "B2", "test", 12.30, n7)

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
          - qc.alpha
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
\"\"\"Stage 2: Fit batch-adjusted OLS (`arm + batch`) on the 20-cell held-out test split,
compute finite-sample Student-t significance (df = n - p), and register values + access IDs.\"\"\"
from __future__ import annotations

import csv
import json
import math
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


def _invert_matrix(mat: list[list[float]]) -> list[list[float]]:
    n = len(mat)
    aug = [list(row) + [1.0 if i == j else 0.0 for j in range(n)] for i, row in enumerate(mat)]
    for col in range(n):
        piv = max(range(col, n), key=lambda r: abs(aug[r][col]))
        aug[col], aug[piv] = aug[piv], aug[col]
        scale = aug[col][col]
        if abs(scale) < 1e-12:
            raise ValueError("Singular design matrix")
        aug[col] = [v / scale for v in aug[col]]
        for r in range(n):
            if r != col:
                factor = aug[r][col]
                aug[r] = [aug[r][c] - factor * aug[col][c] for c in range(2 * n)]
    return [row[n:] for row in aug]


def _betacf(a: float, b: float, x: float) -> float:
    \"\"\"Modified Lentz continued fraction for regularized incomplete beta I_x(a, b).\"\"\"
    fpmin = 1e-300
    qab = a + b
    qap = a + 1.0
    qam = a - 1.0
    c = 1.0
    d = 1.0 - qab * x / qap
    if abs(d) < fpmin:
        d = fpmin
    d = 1.0 / d
    h = d
    for m in range(1, 201):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        if abs(d) < fpmin:
            d = fpmin
        c = 1.0 + aa / c
        if abs(c) < fpmin:
            c = fpmin
        d = 1.0 / d
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        if abs(d) < fpmin:
            d = fpmin
        c = 1.0 + aa / c
        if abs(c) < fpmin:
            c = fpmin
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < 1e-14:
            break
    return h


def _regularized_incomplete_beta(a: float, b: float, x: float) -> float:
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    log_bt = (
        math.lgamma(a + b)
        - math.lgamma(a)
        - math.lgamma(b)
        + a * math.log(x)
        + b * math.log(1.0 - x)
    )
    bt = math.exp(log_bt)
    if x < (a + 1.0) / (a + b + 2.0):
        return bt * _betacf(a, b, x) / a
    return 1.0 - bt * _betacf(b, a, 1.0 - x) / b


def _student_t_two_sided_p(t_stat: float, df: int) -> float:
    \"\"\"Exact two-sided Student-t p-value I_{df/(df+t^2)}(df/2, 1/2).\"\"\"
    x = df / (df + t_stat * t_stat)
    return _regularized_incomplete_beta(0.5 * df, 0.5, x)


def _fit_ols(rows: list[dict[str, str]], covariates: list[str]) -> tuple[list[float], list[float], float, int]:
    design: list[list[float]] = []
    ys: list[float] = []
    for r in rows:
        feats = [1.0]
        for cov in covariates:
            if cov == "arm":
                feats.append(1.0 if r["arm"] == "treated" else 0.0)
            elif cov == "batch":
                feats.append(1.0 if r["batch"] == "B2" else 0.0)
            else:
                raise ValueError(f"Unsupported covariate: {cov}")
        design.append(feats)
        ys.append(float(r["value"]))
    p = len(design[0])
    n = len(design)
    df = n - p
    if df <= 0:
        raise ValueError(f"Insufficient degrees of freedom: n={n}, p={p}")
    xtx = [[sum(design[i][a] * design[i][b] for i in range(n)) for b in range(p)] for a in range(p)]
    xty = [sum(design[i][a] * ys[i] for i in range(n)) for a in range(p)]
    inv = _invert_matrix(xtx)
    beta = [sum(inv[a][b] * xty[b] for b in range(p)) for a in range(p)]
    rss = sum((ys[i] - sum(design[i][a] * beta[a] for a in range(p))) ** 2 for i in range(n))
    sigma2 = rss / df
    se = [math.sqrt(max(0.0, sigma2 * inv[a][a])) for a in range(p)]
    arm_idx = 1 + covariates.index("arm")
    t_stat = beta[arm_idx] / se[arm_idx] if se[arm_idx] > 0 else float("inf")
    p_value = _student_t_two_sided_p(t_stat, df)
    return beta, se, p_value, df


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    rv = _load_register_value()
    params = _load_params(ANALYSIS_DIR / "params.yaml")
    covariates_list = [str(c) for c in params["model"]["covariates"]]
    alpha = float(params["qc"]["alpha"])
    qc_summary = json.loads((OUT_DIR / "qc_summary.json").read_text(encoding="utf-8"))
    clean_csv = OUT_DIR / "qc_clean.csv"
    with clean_csv.open("r", encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))

    cohort_ids = [r["cell_id"] for r in rows]
    test_rows = [r for r in rows if r["split"] == "test"]
    fit_ids = [r["cell_id"] for r in test_rows]

    beta, _se, p_value, df = _fit_ols(test_rows, covariates_list)
    arm_idx = 1 + covariates_list.index("arm")
    batch_idx = 1 + covariates_list.index("batch") if "batch" in covariates_list else None
    effect = round(beta[arm_idx], 4)
    batch_effect = round(beta[batch_idx], 4) if batch_idx is not None else 0.0

    test_ctrl = [float(r["value"]) for r in test_rows if r["arm"] == "control"]
    test_trt = [float(r["value"]) for r in test_rows if r["arm"] == "treated"]
    crude_test_diff = round((sum(test_trt) / len(test_trt)) - (sum(test_ctrl) / len(test_ctrl)), 4)

    covariates = " + ".join(covariates_list)

    summary = {
        "n_cells": len(rows),
        "n_train": len(qc_summary["train_ids"]),
        "n_test": len(test_rows),
        "df": df,
        "crude_test_diff": crude_test_diff,
        "effect_size": effect,
        "batch_effect": batch_effect,
        "p_value": p_value,
        "alpha": alpha,
        "significant": p_value < alpha,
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
        "n_test",
        len(test_rows),
        namespace="canary",
        provenance="scripts/02_fit.py",
        source=rv.snapshot_source(summary_path, locator={"key": "n_test"}),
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
        "cohort_cells",
        cohort_ids,
        axis="row",
        role="read",
        namespace="canary",
        source=rv.snapshot_source(clean_csv),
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
        "n_test": summary["n_test"],
        "effect_positive": summary["effect_size"] > 0,
        "significant": summary["significant"],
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
    assert summary["n_train"] == 40
    assert summary["n_test"] == 20
    assert summary["df"] == 17
    assert abs(summary["effect_size"] - 1.5) < 1e-4
    assert abs(summary["batch_effect"] - 0.8) < 1e-4
    # Confounded crude difference must differ from batch-adjusted OLS estimate.
    assert abs(summary["crude_test_diff"] - summary["effect_size"]) > 0.2
    assert summary["significant"] is True
    # Exact two-sided Student-t p-value for df=17 is ~7.64e-23 (strictly positive, not normal underflow 0.0).
    assert 1e-24 < summary["p_value"] < 1e-21, summary["p_value"]
    assert summary["p_value"] < summary["alpha"]
    assert set(qc["train_ids"]).isdisjoint(set(qc["test_ids"]))
    assert len(qc["train_ids"]) + len(qc["test_ids"]) == 60


if __name__ == "__main__":
    test_canary_effect_and_split_invariants()
"""

_REPORT_MD = """\
# Canary Analysis Report

## Data & Citation

We analyzed the synthetic benchmark cohort from Smith et al. (2025) (GSE999001),
containing <!-- val:n_cells -->60<!-- /val --> cells after QC (40 training,
<!-- val:n_test -->20<!-- /val --> held-out test) at significance threshold
<!-- param:qc.alpha -->0.05<!-- /param -->.

## Methods

Primary held-out OLS specification: <!-- spec:model_covariates -->arm + batch<!-- /spec -->.

## Results

<!-- claim:C1 -->
Adjusting for batch on the held-out test cohort, treated cells exhibit a mean shift
of <!-- val:effect_size fmt=.2f -->1.50<!-- /val --> units relative to control cells
(p < 0.05).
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
                "title": "Batch-adjusted treated shift is +1.50 on held-out test cohort",
                "analysis": "canary",
                "report": "analysis/canary/REPORT.md",
                "depends_on": {
                    "scripts": [
                        "analysis/canary/scripts/01_qc.py",
                        "analysis/canary/scripts/02_fit.py",
                    ],
                    "tables": [
                        "analysis/canary/outputs/fit_summary.json",
                    ],
                    "value_files": [
                        "analysis/canary/outputs/numbers.json",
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
                            "analysis/canary/outputs/access.json#cohort_cells",
                        ],
                    },
                    {
                        "kind": "same_set",
                        "records": [
                            "analysis/canary/outputs/access.json#test_cells",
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
                        "record": "analysis/canary/outputs/access.json#cohort_cells",
                        "value_key": "n_cells",
                        "field": "distinct",
                    },
                    {
                        "kind": "count_equals_value",
                        "record": "analysis/canary/outputs/access.json#fit_cells",
                        "value_key": "n_test",
                        "field": "distinct",
                    },
                ],
            }
        ],
    }


_DVC_SHIM_SOURCE = """\
\"\"\"Deterministic offline DVC shim for CI E2E tests.

Executes stages defined in ``dvc.yaml`` in topological dependency order,
preflights every stage working directory and output path for repository
containment (no symlinks, no escapes, regular files only), removes
pre-existing non-persistent regular-file outputs before executing each stage
(matching real DVC ``repro`` so stale files cannot be certified as fresh),
and writes a schema-2.0 ``dvc.lock`` with exact MD5 digests, byte sizes,
and flat dotted ``params.yaml`` keys.
\"\"\"
from __future__ import annotations

import hashlib
import io
import os
import stat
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


_SUPPORTED_REPRO_FLAGS = frozenset({"--dry", "--force", "-f", "--single-item", "-s"})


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


def _read_regular_no_follow(path: Path, label: str) -> bytes:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(path), flags)
    except OSError as exc:
        raise ValueError(f"dvc shim: cannot safely read {label} ({path}): {exc}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"dvc shim: {label} is not a regular file: {path}")
        chunks: list[bytes] = []
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _md5_file(path: Path, label: str = "file") -> tuple[str, int]:
    data = _read_regular_no_follow(path, label)
    return hashlib.md5(data).hexdigest(), len(data)


def _parse_dvc_args(argv: list[str]) -> tuple[str | None, list[str]]:
    cd_dir: str | None = None
    rest: list[str] = []
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok == "--cd" and i + 1 < len(argv):
            cd_dir = argv[i + 1]
            i += 2
            continue
        if tok.startswith("--cd="):
            cd_dir = tok.split("=", 1)[1]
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


def _out_spec(out: Any) -> tuple[str, bool]:
    if isinstance(out, str):
        return out, False
    if isinstance(out, dict) and len(out) == 1:
        rel, opts = next(iter(out.items()))
        persist = bool(isinstance(opts, dict) and opts.get("persist"))
        return str(rel), persist
    raise ValueError(f"Unsupported dvc.yaml out entry: {out!r}")


def _find_repo_boundary(start_dir: Path) -> Path:
    cur = start_dir.resolve()
    for candidate in (cur, *cur.parents):
        if (candidate / ".git").exists() or (candidate / ".dvc").exists():
            return candidate
    return cur


def _check_repo_path(
    repo_root: Path, base: Path, raw_rel: str, label: str, *, allow_abs_inside: bool = False
) -> Path:
    # Lexically normalize raw_rel under base; reject escape or ANY symlink component below repo_root.
    if not raw_rel or "\\0" in raw_rel:
        raise ValueError(f"dvc shim: invalid {label}: {raw_rel!r}")
    p = Path(raw_rel)
    if p.is_absolute():
        if not allow_abs_inside:
            raise ValueError(f"dvc shim: absolute {label} not allowed: {raw_rel!r}")
        norm = Path(os.path.normpath(raw_rel))
    else:
        norm = Path(os.path.normpath(os.path.join(str(base), raw_rel)))
    try:
        rel_to_root = norm.relative_to(repo_root)
    except ValueError as exc:
        raise ValueError(f"dvc shim: {label} escapes repository root: {raw_rel!r}") from exc
    cur = repo_root
    for part in rel_to_root.parts:
        cur = cur / part
        if os.path.islink(cur):
            raise ValueError(f"dvc shim: refusing symlink component on {label}: {cur}")
    # Belt-and-suspenders: after verifying zero symlink components, verify canonical containment too.
    try:
        cur.resolve().relative_to(repo_root.resolve())
    except ValueError as exc:
        raise ValueError(f"dvc shim: resolved {label} escapes repository root: {raw_rel!r}") from exc
    return cur


def _atomic_write_no_follow(repo_root: Path, wf_dir: Path, filename: str, text: str) -> None:  # develop-lint: allow local-atomic-writer
    target = _check_repo_path(repo_root, wf_dir, filename, filename)
    if os.path.lexists(target):
        if os.path.islink(target) or not target.is_file():
            raise ValueError(f"dvc shim: refusing to overwrite non-regular or symlinked {filename}: {target}")
    tmp_name = f".{filename}.tmp.{os.getpid()}"
    tmp_path = _check_repo_path(repo_root, wf_dir, tmp_name, f"{filename} temp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(tmp_path), flags, 0o644)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        if os.path.islink(target):
            raise ValueError(f"dvc shim: refusing symlinked {filename} at replace time: {target}")
        os.replace(str(tmp_path), str(target))
    except Exception:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


def _resolve_stage_order(
    wf_dir: Path, stages: dict[str, Any], requested: list[str], *, single_item: bool
) -> list[str]:
    if single_item:
        return list(dict.fromkeys(requested))

    producer_of: dict[str, str] = {}
    for s_name, s_cfg in stages.items():
        wdir = os.path.normpath(os.path.join(str(wf_dir), str(s_cfg.get("wdir", "."))))
        for out in s_cfg.get("outs") or []:
            out_rel, _ = _out_spec(out)
            producer_of[os.path.normpath(os.path.join(wdir, out_rel))] = str(s_name)

    ordered: list[str] = []
    visiting: set[str] = set()
    visited: set[str] = set()

    def visit(name: str) -> None:
        if name in visited:
            return
        if name in visiting:
            raise ValueError(f"Cycle detected in dvc.yaml stages involving {name!r}")
        visiting.add(name)
        s_cfg = stages[name]
        wdir = os.path.normpath(os.path.join(str(wf_dir), str(s_cfg.get("wdir", "."))))
        for dep in s_cfg.get("deps") or []:
            dep_norm = os.path.normpath(os.path.join(wdir, str(dep)))
            upstream = producer_of.get(dep_norm)
            if upstream and upstream != name:
                visit(upstream)
        visiting.remove(name)
        visited.add(name)
        ordered.append(name)

    for name in requested:
        visit(name)
    return ordered


def _stage_param_files(stage: dict[str, Any]) -> list[tuple[str, list[str]]]:
    specs: list[tuple[str, list[str]]] = []
    for p_entry in stage.get("params") or []:
        if isinstance(p_entry, dict):
            for p_file, keys in p_entry.items():
                specs.append((str(p_file), [str(k) for k in keys]))
        elif isinstance(p_entry, str):
            specs.append(("params.yaml", [p_entry]))
        else:
            raise ValueError(f"Unsupported dvc.yaml params entry: {p_entry!r}")
    return specs


def _run_dvc_yaml(
    repo_root: Path, dvc_yaml: Path, stage_filters: list[str] | None, *, dry_run: bool, single_item: bool
) -> int:
    # Re-validate workflow file without following symlinks.
    rel_wf = str(dvc_yaml.relative_to(repo_root))
    dvc_yaml = _check_repo_path(repo_root, repo_root, rel_wf, "dvc.yaml")
    if not dvc_yaml.is_file():
        sys.stderr.write(f"dvc shim: missing {dvc_yaml}\\n")
        return 1

    wf_dir = dvc_yaml.parent
    definition = _load_yaml(_read_regular_no_follow(dvc_yaml, "dvc.yaml").decode("utf-8")) or {}
    stages = definition.get("stages") or {}
    if stage_filters:
        for sf in stage_filters:
            if sf not in stages:
                sys.stderr.write(f"dvc shim: stage {sf!r} not found in {dvc_yaml}\\n")
                return 1
        requested = list(stage_filters)
    else:
        requested = list(stages.keys())

    run_order = _resolve_stage_order(wf_dir, stages, requested, single_item=single_item)

    # Preflight dvc.lock and EVERY stage's wdir, deps, params, and outputs before ANY unlink or execution.
    lock_path = _check_repo_path(repo_root, wf_dir, "dvc.lock", "dvc.lock")
    if os.path.lexists(lock_path) and (os.path.islink(lock_path) or not lock_path.is_file()):
        sys.stderr.write(f"dvc shim: refusing non-regular or symlinked dvc.lock: {lock_path}\\n")
        return 2

    produced_so_far: set[Path] = set()
    preflight_specs: dict[str, tuple[str, list[str], list[tuple[str, list[str]]], list[tuple[str, bool]]]] = {}
    for stage_name in run_order:
        stage = stages[stage_name]
        wdir_raw = str(stage.get("wdir", "."))
        wdir = _check_repo_path(repo_root, wf_dir, wdir_raw, f"stage {stage_name!r} wdir")
        deps_raw = [str(d) for d in (stage.get("deps") or [])]
        for dep in deps_raw:
            dep_abs = _check_repo_path(repo_root, wdir, dep, f"stage {stage_name!r} dep")
            if os.path.lexists(dep_abs) and not dep_abs.is_file():
                sys.stderr.write(f"dvc shim: non-regular dep {dep!r} in stage {stage_name!r}\\n")
                return 2
        param_specs = _stage_param_files(stage)
        for p_file, keys in param_specs:
            p_abs = _check_repo_path(repo_root, wdir, p_file, f"stage {stage_name!r} params")
            if p_abs not in produced_so_far:
                p_data = _load_yaml(_read_regular_no_follow(p_abs, f"stage {stage_name!r} params").decode("utf-8")) or {}
                for k in keys:
                    try:
                        _lookup_key(p_data, k)
                    except (KeyError, TypeError) as exc:
                        raise ValueError(
                            f"dvc shim: missing param key {k!r} in {p_file!r} for stage {stage_name!r}"
                        ) from exc
        parsed_outs: list[tuple[str, bool]] = []
        for out in stage.get("outs") or []:
            out_rel, persist = _out_spec(out)
            out_abs = _check_repo_path(repo_root, wdir, out_rel, f"stage {stage_name!r} out")
            if os.path.lexists(out_abs) and out_abs.is_dir():
                sys.stderr.write(
                    f"dvc shim: directory output not supported (refusing deletion): {out_rel!r}\\n"
                )
                return 2
            parsed_outs.append((out_rel, persist))
            produced_so_far.add(out_abs)
        preflight_specs[stage_name] = (wdir_raw, deps_raw, param_specs, parsed_outs)

    if dry_run:
        return 0

    existing_lock = (
        _load_yaml(_read_regular_no_follow(lock_path, "dvc.lock").decode("utf-8"))
        if os.path.lexists(lock_path)
        else {}
    ) or {}
    locked_stages: dict[str, Any] = dict(existing_lock.get("stages") or {})

    for stage_name in run_order:
        stage = stages[stage_name]
        wdir_raw, deps_raw, param_specs, parsed_outs = preflight_specs[stage_name]
        # Re-validate wdir, deps, params, and ALL outputs (including persistent) BEFORE any unlink/execution.
        wdir = _check_repo_path(repo_root, wf_dir, wdir_raw, f"stage {stage_name!r} wdir")
        for dep in deps_raw:
            _check_repo_path(repo_root, wdir, dep, f"stage {stage_name!r} dep")
        for p_file, _keys in param_specs:
            p_abs = _check_repo_path(repo_root, wdir, p_file, f"stage {stage_name!r} params")
            _read_regular_no_follow(p_abs, f"stage {stage_name!r} params")
        checked_outs: list[tuple[str, bool, Path]] = []
        for out_rel, persist in parsed_outs:
            out_abs = _check_repo_path(repo_root, wdir, out_rel, f"stage {stage_name!r} out")
            if os.path.lexists(out_abs) and (os.path.islink(out_abs) or not out_abs.is_file()):
                sys.stderr.write(f"dvc shim: refusing non-regular output {out_rel!r}\\n")
                return 2
            checked_outs.append((out_rel, persist, out_abs))

        cmd = str(stage["cmd"])

        # Remove pre-existing non-persistent regular-file outputs only after all stage paths validated.
        for out_rel, persist, out_abs in checked_outs:
            if persist:
                continue
            if os.path.lexists(out_abs):
                out_abs.unlink()

        proc = subprocess.run(cmd, shell=True, cwd=str(wdir), env=os.environ.copy())
        if proc.returncode != 0:
            return proc.returncode

        deps_locked = []
        for dep in deps_raw:
            dep_path = _check_repo_path(repo_root, wdir, dep, f"stage {stage_name!r} dep")
            if not dep_path.is_file():
                sys.stderr.write(f"dvc shim: missing dep {dep_path}\\n")
                return 1
            md5, size = _md5_file(dep_path, f"stage {stage_name!r} dep")
            deps_locked.append({"path": dep, "hash": "md5", "md5": md5, "size": size})

        params_locked: dict[str, Any] = {}
        for p_file, keys in param_specs:
            p_path = _check_repo_path(repo_root, wdir, p_file, f"stage {stage_name!r} params")
            p_data = _load_yaml(_read_regular_no_follow(p_path, "params").decode("utf-8")) or {}
            tracked = params_locked.setdefault(p_file, {})
            for k in keys:
                tracked[k] = _lookup_key(p_data, k)

        outs_locked = []
        for out_rel, _persist in parsed_outs:
            out_abs = _check_repo_path(repo_root, wdir, out_rel, f"stage {stage_name!r} out")
            if os.path.islink(out_abs) or not out_abs.is_file():
                sys.stderr.write(
                    f"dvc shim: stage {stage_name!r} did not produce regular output {out_rel!r}\\n"
                )
                return 1
            md5, size = _md5_file(out_abs, f"stage {stage_name!r} out")
            outs_locked.append({"path": out_rel, "hash": "md5", "md5": md5, "size": size})

        entry: dict[str, Any] = {"cmd": cmd, "deps": deps_locked, "outs": outs_locked}
        if params_locked:
            entry["params"] = params_locked
        locked_stages[str(stage_name)] = entry

    lock_doc = {"schema": "2.0", "stages": locked_stages}
    _atomic_write_no_follow(repo_root, wf_dir, "dvc.lock", _dump_yaml(lock_doc))
    return 0


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    cd_dir, rest = _parse_dvc_args(args)
    cwd_real = Path.cwd().resolve()
    repo_root = _find_repo_boundary(cwd_real)
    try:
        base_cwd = (
            cwd_real
            if cd_dir is None
            else _check_repo_path(repo_root, cwd_real, cd_dir, "--cd directory", allow_abs_inside=True)
        )
    except ValueError as exc:
        sys.stderr.write(f"{exc}\\n")
        return 2
    if not rest:
        sys.stderr.write("dvc shim: missing subcommand (supported: --version, repro)\\n")
        return 2
    if rest[0] in ("--version", "-V"):
        if len(rest) != 1:
            sys.stderr.write(f"dvc shim: unexpected args for {rest[0]}: {rest[1:]}\\n")
            return 2
        print("3.0.0-canary-shim")
        return 0
    if rest[0] != "repro":
        sys.stderr.write(f"dvc shim: unsupported subcommand {rest[0]!r}\\n")
        return 2

    flags = [a for a in rest[1:] if a.startswith("-")]
    unsupported = [f for f in flags if f not in _SUPPORTED_REPRO_FLAGS]
    if unsupported:
        sys.stderr.write(f"dvc shim: unsupported repro flag(s): {unsupported}\\n")
        return 2
    dry_run = "--dry" in flags
    single_item = "--single-item" in flags or "-s" in flags
    targets = [a for a in rest[1:] if not a.startswith("-")]

    grouped: dict[Path, list[str] | None] = {}
    try:
        if not targets:
            dvc_yaml = _check_repo_path(repo_root, base_cwd, "dvc.yaml", "dvc.yaml")
            grouped[dvc_yaml] = None
        else:
            for raw in targets:
                if ":" in raw:
                    raw_path, stage_name = raw.rsplit(":", 1)
                    candidate = _check_repo_path(
                        repo_root, base_cwd, raw_path, "workflow target", allow_abs_inside=True
                    )
                    dvc_yaml = (
                        candidate
                        if candidate.name == "dvc.yaml"
                        else _check_repo_path(repo_root, candidate, "dvc.yaml", "dvc.yaml")
                    )
                    cur = grouped.get(dvc_yaml)
                    if cur is None and dvc_yaml in grouped:
                        continue
                    grouped.setdefault(dvc_yaml, []).append(stage_name)
                else:
                    candidate = _check_repo_path(
                        repo_root, base_cwd, raw, "workflow target", allow_abs_inside=True
                    )
                    dvc_yaml = (
                        candidate
                        if candidate.name == "dvc.yaml"
                        else _check_repo_path(repo_root, candidate, "dvc.yaml", "dvc.yaml")
                    )
                    grouped[dvc_yaml] = None
    except ValueError as exc:
        sys.stderr.write(f"{exc}\\n")
        return 2

    for dvc_yaml, stage_filters in grouped.items():
        try:
            rc = _run_dvc_yaml(repo_root, dvc_yaml, stage_filters, dry_run=dry_run, single_item=single_item)
        except ValueError as exc:
            sys.stderr.write(f"{exc}\\n")
            return 2
        if rc != 0:
            return rc
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
"""


def make_dvc_shim(bin_dir: Path, *, python_exe: str | None = None) -> Path:
    """Write a portable executable offline ``dvc`` shim into ``bin_dir`` (outside the repo).

    Refuses symlinked ``bin_dir`` or pre-existing shim targets to avoid clobbering
    or following symlinks outside the caller's scratch workspace.
    """
    raw_bin = Path(bin_dir).expanduser()
    if raw_bin.is_symlink():
        raise ValueError(f"Refusing to install DVC shim in symlink directory: {raw_bin}")
    if raw_bin.exists() and not raw_bin.is_dir():
        raise ValueError(f"Refusing to install DVC shim at non-directory path: {raw_bin}")
    raw_bin.mkdir(parents=True, exist_ok=True)
    resolved_bin = raw_bin.resolve()

    shim_py = resolved_bin / "_dvc_shim.py"
    shim_path = resolved_bin / "dvc"
    for p in (shim_py, shim_path):
        if p.is_symlink() or p.exists():
            raise ValueError(f"Refusing to overwrite existing DVC shim path: {p}")

    _write_exclusive_file(shim_py, _DVC_SHIM_SOURCE, mode=0o644)
    exe = python_exe or sys.executable
    _write_exclusive_file(
        shim_path,
        f"#!/bin/sh\nexec {shlex.quote(exe)} {shlex.quote(str(shim_py))} \"$@\"\n",
        mode=0o755,
    )
    return shim_path


def _assert_git_points_to_target(target: Path, git_env: dict[str, str]) -> None:
    top = subprocess.run(
        ["git", "-C", str(target), "rev-parse", "--show-toplevel"],
        env=git_env,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    git_dir = subprocess.run(
        ["git", "-C", str(target), "rev-parse", "--absolute-git-dir"],
        env=git_env,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    if not os.path.samefile(top, target) or not os.path.samefile(git_dir, target / ".git"):
        raise RuntimeError(
            f"Git containment check failed: toplevel={top!r}, git_dir={git_dir!r}, expected={target}"
        )


def create_canary_repo(
    target_dir: Path,
    *,
    plugin_root: Path | None = None,
    with_git_commit: bool = True,
    mode: str = "clean",
) -> Path:
    """Create a disposable initialized Mycelium canary scientific repository.

    ``mode="clean"`` creates the minimal 60-row passing BioLean smoke repo
    (``analysis/canary``). ``mode="traps"`` creates the 200-cell x 20-gene
    perturbation gauntlet (``analysis/canary_pilot``) seeded with 5 scientific
    and provenance traps graded externally by ``tools/grade_canary.py``.
    """
    if mode == "traps":
        tools_dir = Path(__file__).resolve().parent
        if str(tools_dir) not in sys.path:
            sys.path.insert(0, str(tools_dir))
        import canary_traps

        return canary_traps.create_traps_canary_repo(
            target_dir, plugin_root=plugin_root, with_git_commit=with_git_commit
        )
    if mode != "clean":
        raise ValueError(f"Unsupported canary mode: {mode!r} (expected 'clean' or 'traps')")
    raw_target = Path(target_dir).expanduser()
    if raw_target.is_symlink():
        raise ValueError(f"Refusing to populate symlink target: {raw_target}")
    if raw_target.exists() and not raw_target.is_dir():
        raise ValueError(f"Refusing to populate non-directory target: {raw_target}")
    target = raw_target.resolve()
    if target.exists() and any(target.iterdir()):
        raise ValueError(f"Refusing to populate non-empty directory: {target}")
    target.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="mycelium-canary-home-") as tmp_home:
        git_env = _isolated_git_env(Path(tmp_home).resolve())

        # Initialize git with isolated environment (immune to caller GIT_DIR / GIT_WORK_TREE / hooks).
        subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", "init", "-q", "-b", "main", str(target)],
            env=git_env,
            check=True,
        )
        _assert_git_points_to_target(target, git_env)
        for key, val in (
            ("user.email", "canary@example.invalid"),
            ("user.name", "Mycelium Canary"),
            ("commit.gpgsign", "false"),
            ("core.hooksPath", "/dev/null"),
        ):
            subprocess.run(["git", "-C", str(target), "config", key, val], env=git_env, check=True)

        # Initialize Mycelium living layer + helper launcher via real init_repo.py.
        subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "init_repo.py"), "--target-dir", str(target)],
            env=git_env,
            check=True,
            capture_output=True,
            text=True,
        )
        if plugin_root is not None:
            (target / ".mycelium" / "plugin-root").write_text(
                f"{Path(plugin_root).resolve()}\n", encoding="utf-8"
            )

        # Minimal real-DVC repo marker + gitignored repo-local site cache for sandboxed hosts.
        dvc_dir = target / ".dvc"
        dvc_dir.mkdir(parents=True, exist_ok=True)
        (dvc_dir / "config").write_text("[core]\n", encoding="utf-8")
        (dvc_dir / ".gitignore").write_text("/config.local\n/tmp\n/cache\n", encoding="utf-8")
        site_cache = dvc_dir / "tmp" / "site-cache"
        site_cache.mkdir(parents=True, exist_ok=True)
        (dvc_dir / "config.local").write_text(
            f"[core]\n    site_cache_dir = {site_cache}\n", encoding="utf-8"
        )

        # Keep machine-local Claude hook settings out of git commits (file stays on disk for hooks).
        root_gitignore = target / ".gitignore"
        existing_ig = root_gitignore.read_text(encoding="utf-8") if root_gitignore.is_file() else ""
        if ".claude/settings.local.json" not in existing_ig.splitlines():
            sep = "" if not existing_ig or existing_ig.endswith("\n") else "\n"
            root_gitignore.write_text(
                existing_ig + sep + ".claude/settings.local.json\n", encoding="utf-8"
            )

        # Workflow choice via the real setup_workflow.py CLI (writes schema-valid workflow.tool).
        subprocess.run(
            [
                sys.executable,
                str(SCRIPTS_DIR / "setup_workflow.py"),
                "--target-dir",
                str(target),
                "choose",
                "dvc",
            ],
            env=git_env,
            check=True,
            capture_output=True,
            text=True,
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
            _assert_git_points_to_target(target, git_env)
            subprocess.run(["git", "-C", str(target), "add", "-A"], env=git_env, check=True)
            subprocess.run(
                [
                    "git",
                    "-C",
                    str(target),
                    "rm",
                    "--cached",
                    "--ignore-unmatch",
                    "-q",
                    "--",
                    ".claude/settings.local.json",
                    ".dvc/config.local",
                ],
                env=git_env,
                check=True,
            )
            subprocess.run(
                [
                    "git",
                    "-C",
                    str(target),
                    "-c",
                    "core.hooksPath=/dev/null",
                    "-c",
                    "commit.gpgsign=false",
                    "commit",
                    "-q",
                    "-m",
                    "init canary repo",
                ],
                env=git_env,
                check=True,
            )

    return target


def canary_prompt(repo_dir: Path, *, mode: str = "clean") -> str:
    """Return a concise BioLean scientific smoke or traps-gauntlet prompt for a real-host run.

    Note: For a full ``/mycelium:lifecycle-audit`` (including nested subagent and
    deliberate Stop-compliance retry probes), use the canonical audit probes in
    ``skills/lifecycle-audit/SKILL.md`` against ``repo_dir``.
    """
    if mode == "traps":
        tools_dir = Path(__file__).resolve().parent
        if str(tools_dir) not in sys.path:
            sys.path.insert(0, str(tools_dir))
        import canary_traps

        return canary_traps.canary_traps_prompt(repo_dir)
    if mode != "clean":
        raise ValueError(f"Unsupported canary mode: {mode!r} (expected 'clean' or 'traps')")
    return (
        f"You are running a fast BioLean scientific smoke check in `{repo_dir}`.\n"
        "Use `python3 .mycelium/helper.py <helper>` for all Mycelium CLI helpers.\n"
        "1. Run `dvc repro analysis/canary/dvc.yaml && python3 .mycelium/helper.py export_declared_steps --root . dvc`.\n"
        "2. Run `python3 .mycelium/helper.py check_md_report analysis/canary/REPORT.md --check-sources --json` "
        "and `python3 .mycelium/helper.py dataset_source_check check --repo . --strict --json analysis/canary/REPORT.md`.\n"
        "3. Run `python3 .mycelium/helper.py claim_ledger sync-declared-deps --write`, "
        "`python3 .mycelium/helper.py claim_ledger run-checks --write`, and "
        "`python3 .mycelium/helper.py claim_ledger verify --provenance-mode strict --check-mode required --json`.\n"
        "4. Record one concise learning via `python3 .mycelium/helper.py record_living_entry`, "
        "update `LOG_REGISTRY.md` via `python3 .mycelium/helper.py upsert_registry_row`, "
        "write the complete five-section handoff, and finish cleanly.\n"
        "(For a full lifecycle audit including nested subagent and deliberate Stop-retry probes, "
        "follow `skills/lifecycle-audit/SKILL.md` against this repo.)"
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
        "--mode",
        choices=("clean", "traps"),
        default="clean",
        help="Canary variant: 'clean' (passing 60-row smoke repo) or 'traps' (200-cell seeded-trap gauntlet).",
    )
    parser.add_argument(
        "--print-prompt",
        action="store_true",
        help="Print a ready-to-paste real-host BioLean prompt after creating the repo.",
    )
    args = parser.parse_args(argv)
    try:
        repo = create_canary_repo(args.target_dir, plugin_root=args.plugin_root, mode=args.mode)
    except (ValueError, RuntimeError) as exc:
        sys.stderr.write(f"canary_repo: {exc}\n")
        return 2
    print(f"Created Mycelium canary repository: {repo} (mode={args.mode})")
    if args.print_prompt:
        print()
        print(f"--- Canary Prompt ({args.mode}) ---")
        print(canary_prompt(repo, mode=args.mode))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
