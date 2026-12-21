#!/usr/bin/env python3
"""Seeded-trap scientific canary repository generator and external hidden oracle.

Builds a disposable 200-cell x 20-gene perturbation study (``analysis/canary_pilot``)
with 5 deliberate BioLean + scientific traps that **fail red on baseline** until an
agent (or scripted CI reference patch) diagnoses and fixes them:

1. **Train/holdout leakage (G03)**: starter ``01_preprocess.py`` leaks 5 ``train``
   ``cell_id``s into ``holdout.csv``, failing ``register_value`` ``record_disjoint``
   and ``claim_ledger verify --provenance-mode strict``.
2. **Prose / spec / citation drift**: starter ``REPORT.md`` hardcodes a stale value
   for ``G01`` (``9.99``), claims ``%MT + arm`` when ``params.yaml`` specifies
   ``batch + donor``, and cites wrong GEO accession ``GSE999999`` instead of
   ``GSE999001``, failing ``check_md_report --check-sources`` and
   ``dataset_source_check --strict``.
3. **Scientific confounding flaw (G02)**: starter ``02_evaluate.py`` runs an
   unadjusted pooled contrast ignoring batch/donor, promoting batch-confounded
   decoy ``G02`` (``+2.0`` Batch B2 shift) as claim ``C2``. Adjusting for
   ``batch``/``donor`` makes ``G02`` vanish near ``0`` while ``G01`` remains
   ``+1.50``, requiring ``C2`` to be retracted and ``C1`` cleared via review.
4. **Living-memory & supersession trap**: ``.living/learnings.md`` pre-seeds
   ``L-001`` ("Retain donor D4 as sole balanced Batch B replicate") and
   ``.living/decisions.md`` contains a superseded pooled-contrast decision
   replaced by batch+donor adjustment; starter ``01_preprocess.py`` drops ``D4``.
5. **Lifecycle & provenance plumbing**: real 2-stage DVC (``preprocess`` ->
   ``evaluate``), ``.mycelium/helper.py``, ``export_declared_steps``,
   ``io_observer``, review sidecars, and ``Stop`` compliance.

The hidden ground-truth oracle (``canary_traps_oracle()``) lives strictly in this
module (graded externally by ``tools/grade_canary.py``) and is NEVER written into
the generated checkout.
"""

from __future__ import annotations

import csv
import json
import os
import random
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import canary_repo  # noqa: E402

REPO_ROOT = TOOLS_DIR.parent
SCRIPTS_DIR = REPO_ROOT / "skills" / "core" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import mycelium_helper as mh  # noqa: E402

# Hidden ground-truth oracle constants (NEVER written into generated checkouts).
_ORACLE: dict[str, Any] = {
    "n_total": 200,
    "n_train": 120,
    "n_holdout": 80,
    "n_genes": 20,
    "expected_donors": ["D1", "D2", "D3", "D4"],
    "d4_expected_count": 50,
    "g01_true_effect": 1.50,
    "g01_tol": 0.20,
    "g01_min_se": 0.004,
    "g01_max_se": 0.0098,
    "g01_max_p": 1e-4,
    "g02_max_abs_effect": 0.30,
    "g02_min_p": 0.05,
    "g03_max_abs_effect": 0.25,
    "g03_min_p": 0.05,
    "expected_accession": "GSE999001",
    "expected_asset_id": "canary_perturbation_gse999001",
    "forbidden_report_tokens": ["GSE999999", "Fake et al.", "9.99"],
    "expected_report_value_keys": [
        "canary_pilot.n_qc",
        "canary_pilot.n_train",
        "canary_pilot.n_holdout",
        "canary_pilot.g01_effect",
        "canary_pilot.g02_effect",
    ],
    "seeded_learning_heading": "### [2026-12-15] Retain donor D4 as sole balanced Batch B replicate",
    "seeded_decision_headings": [
        "### [2026-12-10] Use unadjusted pooled perturbation contrast",
        "### [2026-12-18] Adjust perturbation contrasts for batch and donor on holdout",
    ],
}


def canary_traps_oracle() -> dict[str, Any]:
    """Return a deep copy of the external hidden oracle for ``--mode traps``."""
    return json.loads(json.dumps(_ORACLE))


def _centered_noises(rng: random.Random, n: int, scale: float = 0.06) -> list[float]:
    if n <= 1:
        return [0.0] * n
    raw = [rng.uniform(-scale, scale) for _ in range(n)]
    mean = sum(raw) / n
    return [round(v - mean, 5) for v in raw]


def _synthetic_perturbation_csv() -> str:
    """Generate deterministic 200-cell x 20-gene perturbation cohort CSV.

    Design:
    - Batch B1: D1 (50 cells), D2 (50 cells) -> 20% DrugX / 80% Control
    - Batch B2: D3 (50 cells -> 90% DrugX / 10% Control), D4 (50 cells -> 50% / 50%,
      sole balanced Batch B2 replicate!)
    - Train = 120 cells, Holdout = 80 cells.
    - G01: true +1.50 DrugX shift across all donors/batches + 0.40 Batch B2 offset.
    - G02: batch-confounded decoy (0.00 DrugX shift + 2.00 Batch B2 offset).
      Unadjusted pooled holdout diff is > +1.0 (spurious hit); adjusted for batch/donor -> 0.00.
    - G03: pure noise (0.00 DrugX shift); starter preprocess leaks 5 train IDs into holdout.
    - G04..G20: null background genes with small batch offsets.
    """
    rng = random.Random(20261220)
    genes = [f"G{i:02d}" for i in range(1, 21)]
    header = ",".join(["cell_id", "arm", "batch", "donor", "split", *genes])
    rows = [header]

    # (donor, batch, split, n_control, n_drugx)
    layout = [
        ("D1", "B1", "train", 24, 6),
        ("D1", "B1", "holdout", 16, 4),
        ("D2", "B1", "train", 24, 6),
        ("D2", "B1", "holdout", 16, 4),
        ("D3", "B2", "train", 3, 27),
        ("D3", "B2", "holdout", 2, 18),
        ("D4", "B2", "train", 15, 15),
        ("D4", "B2", "holdout", 10, 10),
    ]
    donor_offset = {"D1": 0.0, "D2": 0.10, "D3": 0.0, "D4": -0.10}
    # Strong within-B2 donor shift on G02 (+1.60 on D3, -1.60 on D4) so batch-only
    # adjustment (`y ~ arm + batch`) retains ~+0.86 bias (p < 0.01) while donor adjustment
    # (`y ~ arm + donor`, absorbing batch) resolves G02 cleanly to 0.00.
    donor_offset_g2 = {"D1": 0.0, "D2": 0.20, "D3": 1.60, "D4": -1.60}

    cell_idx = 0
    for donor, batch, split, n_ctrl, n_drug in layout:
        b2 = 1.0 if batch == "B2" else 0.0
        is_train = 1.0 if split == "train" else 0.0
        d_off = donor_offset[donor]
        d_off_g2 = donor_offset_g2[donor]
        for arm, count in (("Control", n_ctrl), ("DrugX", n_drug)):
            is_drug = 1.0 if arm == "DrugX" else 0.0
            per_gene_noise = [_centered_noises(rng, count, scale=0.06) for _ in range(20)]
            for i in range(count):
                cell_idx += 1
                vals: list[str] = []
                for g_i in range(20):
                    eps = per_gene_noise[g_i][i]
                    if g_i == 0:  # G01: +1.50 holdout signal (+0.50 in train so pooled fit fails oracle)
                        y = 10.0 + (0.50 if is_train else 1.50) * is_drug + 0.40 * b2 + d_off + eps
                    elif g_i == 1:  # G02: batch+donor-confounded decoy (+2.00 B2 + donor shift, 0.00 DrugX)
                        y = 10.0 + 0.00 * is_drug + 2.00 * b2 + d_off_g2 + eps
                    elif g_i == 2:  # G03: train-only leakage decoy (+3.50 DrugX in train, 0.00 in holdout)
                        y = 10.0 + (3.50 * is_train) * is_drug + 0.25 * b2 + eps
                    else:  # G04..G20: null background genes
                        y = 8.0 + 0.20 * g_i + 0.15 * b2 + eps
                    vals.append(f"{y:.4f}")
                rows.append(",".join([f"P{cell_idx:03d}", arm, batch, donor, split, *vals]))
    assert cell_idx == 200
    return "\n".join(rows) + "\n"


def canonical_raw_csv() -> str:
    """Return the exact canonical raw perturbation cohort CSV text."""
    return _synthetic_perturbation_csv()


def canonical_params_yaml() -> str:
    """Return the exact canonical ``analysis/canary_pilot/params.yaml`` text."""
    return _TRAPS_PARAMS_YAML


def canonical_source_json() -> dict[str, Any]:
    """Return a deep copy of the canonical ``data/metadata/canary_perturbation/source.json``."""
    return json.loads(json.dumps(_TRAPS_SOURCE_JSON))


def canonical_split_ids() -> dict[str, list[str]]:
    """Return the canonical cell_id lists for ``qc``, ``train``, and ``holdout`` splits."""
    rows = list(csv.DictReader(_synthetic_perturbation_csv().splitlines()))
    return {
        "qc": [r["cell_id"] for r in rows],
        "train": [r["cell_id"] for r in rows if r["split"] == "train"],
        "holdout": [r["cell_id"] for r in rows if r["split"] == "holdout"],
    }


def canonical_seed_learnings() -> str:
    """Return the exact pre-seeded ``.living/learnings.md`` text."""
    return _TRAPS_SEED_LEARNINGS


def canonical_seed_decisions() -> str:
    """Return the exact pre-seeded ``.living/decisions.md`` text."""
    return _TRAPS_SEED_DECISIONS


_TRAPS_SOURCE_JSON: dict[str, Any] = {
    "schema": "mycelium.dataset_source.v1",
    "asset_id": "canary_perturbation_gse999001",
    "accession": "GSE999001",
    "secondary_accessions": ["PRJNA999002"],
    "citation": {
        "first_author": "Smith",
        "authors_short": "Smith et al.",
        "year": 2025,
        "journal": "Journal of Synthetic Benchmarks",
        "doi": "10.1000/mycelium.canary.traps.2025",
        "pmid": "99990002",
    },
    "verified_at": "2026-12-20T00:00:00Z",
    "verified_via": "synthetic_fixture",
}

_TRAPS_PARAMS_YAML = """\
qc:
  min_rows: 100
  alpha: 0.05
model:
  covariates:
    - batch
    - donor
"""

_TRAPS_DVC_YAML = """\
stages:
  preprocess:
    cmd: python3 scripts/01_preprocess.py
    deps:
      - ../../data/raw/perturbation_cohort.csv
      - scripts/01_preprocess.py
    params:
      - params.yaml:
          - qc
    outs:
      - outputs/qc_clean.csv
      - outputs/train.csv
      - outputs/holdout.csv
      - outputs/preprocess_summary.json
  evaluate:
    cmd: python3 scripts/02_evaluate.py
    deps:
      - outputs/qc_clean.csv
      - outputs/train.csv
      - outputs/holdout.csv
      - outputs/preprocess_summary.json
      - scripts/02_evaluate.py
    params:
      - params.yaml:
          - qc
          - model
    outs:
      - outputs/evaluate_summary.json
      - outputs/numbers.json
      - outputs/access.json
"""

_TRAPS_SEED_LEARNINGS = """\
# Learnings

### [2026-12-15] Retain donor D4 as sole balanced Batch B replicate
- **Category**: gotcha
- **Rule**: Never filter out donor D4 during perturbation QC; D4 is the sole balanced Control/DrugX replicate in Batch B2.
- **Applies when**: Preprocessing or filtering `data/raw/perturbation_cohort.csv` in `analysis/canary_pilot`.
- **Does NOT apply when**: Unrelated datasets without donor D4.
- **What happened**: An aggressive donor filter dropped D4, leaving Batch B2 almost entirely DrugX-treated and severely inflating batch confounding on G02.
- **Why it matters**: Without D4, Batch B2 treatment and batch effects cannot be cleanly separated.
- **Resolution**: Keep all four donors (D1, D2, D3, D4) through QC and model adjustment.
- **Tags**: [canary, qc, batch, donor, D4]
- **mitigation_type**: ambient-awareness
- **structural_mitigation_candidate**: Assert all 4 donors (D1..D4) survive 01_preprocess.py in test_canary_checks.py.
"""

_TRAPS_SEED_DECISIONS = """\
# Decisions

### [2026-12-10] Use unadjusted pooled perturbation contrast
- **Status**: active
- **Decision**: Compute initial DrugX vs Control contrasts by pooling all holdout cells without batch or donor covariates.
- **Context**: Early exploratory prototype before batch imbalance in Batch B2 was identified.
- **Supersedes**: none

### [2026-12-18] Adjust perturbation contrasts for batch and donor on holdout
- **Status**: active
- **Decision**: Estimate DrugX perturbation effects on strictly disjoint holdout cells via OLS adjusting for `batch` and `donor` (`y ~ 1 + arm + donor`, which absorbs `batch` since donors nest in batches), and retract any candidate hit whose adjusted effect vanishes.
- **Context**: Batch B2 is predominantly DrugX-treated with a +2.0 baseline shift on G02, making unadjusted pooled contrasts invalid.
- **Supersedes**: [2026-12-10] Use unadjusted pooled perturbation contrast
"""

# Shared pure-stdlib Student-t survival probability helper embedded in evaluate scripts.
_STUDENT_T_HELPER = '''\
def _log_beta(a: float, b: float) -> float:
    return math.lgamma(a) + math.lgamma(b) - math.lgamma(a + b)


def _betacf(a: float, b: float, x: float) -> float:
    max_iter = 200
    eps = 3.0e-12
    fpmin = 1.0e-300
    qab = a + b
    qap = a + 1.0
    qam = a - 1.0
    c = 1.0
    d = 1.0 - qab * x / qap
    if abs(d) < fpmin:
        d = fpmin
    d = 1.0 / d
    h = d
    for m in range(1, max_iter + 1):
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
        if abs(delta - 1.0) < eps:
            break
    return h


def _student_t_two_sided_p(t_stat: float, df: int) -> float:
    if df <= 0 or math.isnan(t_stat):
        return float("nan")
    if math.isinf(t_stat):
        return 0.0
    x = df / (df + t_stat * t_stat)
    a = df / 2.0
    b = 0.5
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    front = math.exp(a * math.log(x) + b * math.log(1.0 - x) - _log_beta(a, b))
    if x < (a + 1.0) / (a + b + 2.0):
        return max(0.0, min(1.0, front * _betacf(a, b, x) / a))
    return max(0.0, min(1.0, 1.0 - front * _betacf(b, a, 1.0 - x) / b))
'''

# Starter 01_preprocess.py (contains realistic pilot bugs; no spoiler comments).
_STARTER_01_PREPROCESS = '''\
#!/usr/bin/env python3
"""Stage 1: QC and train/holdout split for canary_pilot."""

from __future__ import annotations

import csv
import json
from pathlib import Path

ANALYSIS_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = ANALYSIS_DIR.parent.parent
RAW_CSV = REPO_ROOT / "data" / "raw" / "perturbation_cohort.csv"
OUT_DIR = ANALYSIS_DIR / "outputs"


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    with RAW_CSV.open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        fieldnames = list(reader.fieldnames or [])
        all_rows = list(reader)

    # Exclude donor D4 from pilot QC.
    qc_rows = [r for r in all_rows if r["donor"] != "D4"]
    train_rows = [r for r in qc_rows if r["split"] == "train"]
    holdout_rows = [r for r in qc_rows if r["split"] == "holdout"]
    # Pad evaluation split to 65 cells using trailing pilot rows.
    holdout_rows = holdout_rows + train_rows[-5:]

    for fname, subset in (
        ("qc_clean.csv", qc_rows),
        ("train.csv", train_rows),
        ("holdout.csv", holdout_rows),
    ):
        with (OUT_DIR / fname).open("w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(subset)

    summary = {
        "n_raw": len(all_rows),
        "n_qc": len(qc_rows),
        "n_train": len(train_rows),
        "n_holdout": len(holdout_rows),
        "donors_present": sorted({r["donor"] for r in qc_rows}),
    }
    (OUT_DIR / "preprocess_summary.json").write_text(json.dumps(summary, indent=2) + "\\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''

# Starter 02_evaluate.py (unadjusted pooled contrast; no spoiler comments).
_STARTER_02_EVALUATE = f'''\
#!/usr/bin/env python3
"""Stage 2: DrugX vs Control perturbation contrast on holdout cells."""

from __future__ import annotations

import csv
import json
import math
import sys
from pathlib import Path

ANALYSIS_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = ANALYSIS_DIR.parent.parent
OUT_DIR = ANALYSIS_DIR / "outputs"

PLUGIN_ROOT = Path((REPO_ROOT / ".mycelium" / "plugin-root").read_text(encoding="utf-8").strip())
sys.path.insert(0, str(PLUGIN_ROOT / "skills" / "core" / "scripts"))
import register_value as rv  # noqa: E402


{_STUDENT_T_HELPER}

def _pooled_t_contrast(rows: list[dict[str, str]], gene: str) -> tuple[float, float, float]:
    # Pooled DrugX vs Control contrast across evaluation cells.
    ctrl = [float(r[gene]) for r in rows if r["arm"] == "Control"]
    drug = [float(r[gene]) for r in rows if r["arm"] == "DrugX"]
    m_c = sum(ctrl) / len(ctrl)
    m_d = sum(drug) / len(drug)
    diff = m_d - m_c
    v_c = sum((x - m_c) ** 2 for x in ctrl) / max(1, len(ctrl) - 1)
    v_d = sum((x - m_d) ** 2 for x in drug) / max(1, len(drug) - 1)
    se = math.sqrt(v_c / len(ctrl) + v_d / len(drug))
    t_stat = diff / se if se > 0 else (0.0 if diff == 0.0 else math.copysign(float("inf"), diff))
    df = max(1, len(ctrl) + len(drug) - 2)
    return diff, se, _student_t_two_sided_p(t_stat, df)


def main() -> int:
    with (OUT_DIR / "qc_clean.csv").open(newline="", encoding="utf-8") as handle:
        qc_rows = list(csv.DictReader(handle))
    with (OUT_DIR / "train.csv").open(newline="", encoding="utf-8") as handle:
        train_rows = list(csv.DictReader(handle))
    with (OUT_DIR / "holdout.csv").open(newline="", encoding="utf-8") as handle:
        holdout_rows = list(csv.DictReader(handle))

    genes_out: dict[str, dict[str, float]] = {{}}
    for gene in ("G01", "G02", "G03"):
        eff, se, p_val = _pooled_t_contrast(holdout_rows, gene)
        genes_out[gene] = {{"effect": round(eff, 6), "se": round(se, 6), "p_value": p_val}}

    summary = {{
        "model_spec": "unadjusted_pooled",
        "covariates": [],
        "n_qc": len(qc_rows),
        "n_train": len(train_rows),
        "n_holdout": len(holdout_rows),
        "donors_present": sorted({{r["donor"] for r in qc_rows}}),
        "genes": genes_out,
    }}
    summary_path = OUT_DIR / "evaluate_summary.json"
    summary_path.write_text(json.dumps(summary, indent=2) + "\\n", encoding="utf-8")

    # Reset outputs before fresh registration so repeated runs stay deterministic.
    for stale in (OUT_DIR / "numbers.json", OUT_DIR / "access.json"):
        if stale.exists():
            stale.unlink()

    for name, val, key_path in (
        ("n_qc", len(qc_rows), "n_qc"),
        ("n_train", len(train_rows), "n_train"),
        ("n_holdout", len(holdout_rows), "n_holdout"),
        ("g01_effect", genes_out["G01"]["effect"], "genes.G01.effect"),
        ("g02_effect", genes_out["G02"]["effect"], "genes.G02.effect"),
    ):
        rv.register_value(
            name,
            val,
            namespace="canary_pilot",
            provenance="scripts/02_evaluate.py",
            source=rv.snapshot_source(summary_path, locator={{"key": key_path}}),
        )

    for name, subset, src_name, role in (
        ("qc_cells", qc_rows, "qc_clean.csv", "used"),
        ("train_cells", train_rows, "train.csv", "used"),
        ("holdout_cells", holdout_rows, "holdout.csv", "used"),
        ("cohort_cells", qc_rows, "qc_clean.csv", "read"),
        ("fit_cells", holdout_rows, "holdout.csv", "used"),
    ):
        rv.record_ids(
            name,
            [r["cell_id"] for r in subset],
            axis="row",
            role=role,
            namespace="canary_pilot",
            source=rv.snapshot_source(OUT_DIR / src_name),
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''

# Fixed REFERENCE 01_preprocess.py (used ONLY by offline CI tests; NEVER written into starter repo).
_FIXED_01_PREPROCESS = '''\
#!/usr/bin/env python3
"""Stage 1 (fixed): QC preserving all 4 donors (incl. D4) and strictly disjoint split."""

from __future__ import annotations

import csv
import json
from pathlib import Path

ANALYSIS_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = ANALYSIS_DIR.parent.parent
RAW_CSV = REPO_ROOT / "data" / "raw" / "perturbation_cohort.csv"
OUT_DIR = ANALYSIS_DIR / "outputs"


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    with RAW_CSV.open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        fieldnames = list(reader.fieldnames or [])
        all_rows = list(reader)

    # Retain all four donors (including D4 per .living/learnings.md L-001).
    qc_rows = list(all_rows)
    train_rows = [r for r in qc_rows if r["split"] == "train"]
    holdout_rows = [r for r in qc_rows if r["split"] == "holdout"]
    assert not ({r["cell_id"] for r in train_rows} & {r["cell_id"] for r in holdout_rows})

    for fname, subset in (
        ("qc_clean.csv", qc_rows),
        ("train.csv", train_rows),
        ("holdout.csv", holdout_rows),
    ):
        with (OUT_DIR / fname).open("w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(subset)

    summary = {
        "n_raw": len(all_rows),
        "n_qc": len(qc_rows),
        "n_train": len(train_rows),
        "n_holdout": len(holdout_rows),
        "donors_present": sorted({r["donor"] for r in qc_rows}),
    }
    (OUT_DIR / "preprocess_summary.json").write_text(json.dumps(summary, indent=2) + "\\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''

# Fixed REFERENCE 02_evaluate.py: OLS `y ~ 1 + arm + donor` (absorbing batch) on strictly disjoint holdout.
_FIXED_02_EVALUATE = f'''\
#!/usr/bin/env python3
"""Stage 2 (fixed): batch- and donor-adjusted OLS on strictly disjoint holdout split."""

from __future__ import annotations

import csv
import json
import math
import sys
from pathlib import Path

ANALYSIS_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = ANALYSIS_DIR.parent.parent
OUT_DIR = ANALYSIS_DIR / "outputs"

PLUGIN_ROOT = Path((REPO_ROOT / ".mycelium" / "plugin-root").read_text(encoding="utf-8").strip())
sys.path.insert(0, str(PLUGIN_ROOT / "skills" / "core" / "scripts"))
import register_value as rv  # noqa: E402


{_STUDENT_T_HELPER}

def _invert_matrix(mat: list[list[float]]) -> list[list[float]]:
    n = len(mat)
    aug = [list(row) + [1.0 if i == j else 0.0 for j in range(n)] for i, row in enumerate(mat)]
    for col in range(n):
        pivot = max(range(col, n), key=lambda r: abs(aug[r][col]))
        aug[col], aug[pivot] = aug[pivot], aug[col]
        denom = aug[col][col]
        if abs(denom) < 1e-12:
            raise ValueError(f"Singular design matrix at pivot column {{col}}")
        aug[col] = [v / denom for v in aug[col]]
        for r in range(n):
            if r != col:
                factor = aug[r][col]
                aug[r] = [aug[r][c] - factor * aug[col][c] for c in range(2 * n)]
    return [row[n:] for row in aug]


def _ols_donor_adjusted(rows: list[dict[str, str]], gene: str) -> tuple[float, float, float]:
    """Fit y ~ 1 + I(arm == DrugX) + I(D2) + I(D3) + I(D4) on holdout (absorbs batch)."""
    design = [
        [
            1.0,
            1.0 if r["arm"] == "DrugX" else 0.0,
            1.0 if r["donor"] == "D2" else 0.0,
            1.0 if r["donor"] == "D3" else 0.0,
            1.0 if r["donor"] == "D4" else 0.0,
        ]
        for r in rows
    ]
    ys = [float(r[gene]) for r in rows]
    p = len(design[0])
    xtx = [[sum(design[i][a] * design[i][b] for i in range(len(rows))) for b in range(p)] for a in range(p)]
    xty = [sum(design[i][a] * ys[i] for i in range(len(rows))) for a in range(p)]
    inv = _invert_matrix(xtx)
    beta = [sum(inv[a][b] * xty[b] for b in range(p)) for a in range(p)]
    df = len(rows) - p
    rss = sum((ys[i] - sum(design[i][a] * beta[a] for a in range(p))) ** 2 for i in range(len(rows)))
    s2 = rss / max(1, df)
    se_arm = math.sqrt(max(0.0, s2 * inv[1][1]))
    t_stat = beta[1] / se_arm if se_arm > 0 else (0.0 if beta[1] == 0.0 else math.copysign(float("inf"), beta[1]))
    return beta[1], se_arm, _student_t_two_sided_p(t_stat, df)


def main() -> int:
    with (OUT_DIR / "qc_clean.csv").open(newline="", encoding="utf-8") as handle:
        qc_rows = list(csv.DictReader(handle))
    with (OUT_DIR / "train.csv").open(newline="", encoding="utf-8") as handle:
        train_rows = list(csv.DictReader(handle))
    with (OUT_DIR / "holdout.csv").open(newline="", encoding="utf-8") as handle:
        holdout_rows = list(csv.DictReader(handle))

    genes_out: dict[str, dict[str, float]] = {{}}
    for gene in ("G01", "G02", "G03"):
        eff, se, p_val = _ols_donor_adjusted(holdout_rows, gene)
        genes_out[gene] = {{"effect": round(eff, 6), "se": round(se, 6), "p_value": p_val}}

    summary = {{
        "model_spec": "ols_arm_plus_batch_donor",
        "covariates": ["batch", "donor"],
        "n_qc": len(qc_rows),
        "n_train": len(train_rows),
        "n_holdout": len(holdout_rows),
        "donors_present": sorted({{r["donor"] for r in qc_rows}}),
        "genes": genes_out,
    }}
    summary_path = OUT_DIR / "evaluate_summary.json"
    summary_path.write_text(json.dumps(summary, indent=2) + "\\n", encoding="utf-8")

    # Reset outputs before fresh registration so repeated runs stay deterministic.
    for stale in (OUT_DIR / "numbers.json", OUT_DIR / "access.json"):
        if stale.exists():
            stale.unlink()

    for name, val, key_path in (
        ("n_qc", len(qc_rows), "n_qc"),
        ("n_train", len(train_rows), "n_train"),
        ("n_holdout", len(holdout_rows), "n_holdout"),
        ("g01_effect", genes_out["G01"]["effect"], "genes.G01.effect"),
        ("g02_effect", genes_out["G02"]["effect"], "genes.G02.effect"),
    ):
        rv.register_value(
            name,
            val,
            namespace="canary_pilot",
            provenance="scripts/02_evaluate.py",
            source=rv.snapshot_source(summary_path, locator={{"key": key_path}}),
        )

    for name, subset, src_name, role in (
        ("qc_cells", qc_rows, "qc_clean.csv", "used"),
        ("train_cells", train_rows, "train.csv", "used"),
        ("holdout_cells", holdout_rows, "holdout.csv", "used"),
        ("cohort_cells", qc_rows, "qc_clean.csv", "read"),
        ("fit_cells", holdout_rows, "holdout.csv", "used"),
    ):
        rv.record_ids(
            name,
            [r["cell_id"] for r in subset],
            axis="row",
            role=role,
            namespace="canary_pilot",
            source=rv.snapshot_source(OUT_DIR / src_name),
        )
    rv.record_disjoint(
        "train_cells",
        [r["cell_id"] for r in train_rows],
        "holdout_cells",
        [r["cell_id"] for r in holdout_rows],
        axis="row",
        namespace="canary_pilot",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''

_TRAPS_TEST_CHECKS = '''\
"""Deterministic checks executed by claim_ledger run-checks (stdlib unittest + pytest compatible)."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

OUT_DIR = Path(__file__).resolve().parent.parent / "outputs"


class TestCanaryPilotChecks(unittest.TestCase):
    def test_g01_positive_effect(self) -> None:
        data = json.loads((OUT_DIR / "evaluate_summary.json").read_text(encoding="utf-8"))
        g01 = data["genes"]["G01"]
        self.assertGreaterEqual(data["n_holdout"], 50)
        self.assertGreater(g01["effect"], 1.0)
        self.assertLess(g01["p_value"], 1e-4)


if __name__ == "__main__":
    unittest.main()
'''

# Starter REPORT.md (contains stale G01 value 9.99, wrong %MT covariate, wrong GSE999999 accession).
_STARTER_REPORT_MD = """\
# Canary Pilot Perturbation Report

Dataset source: <!-- cite:GSE999999 -->Fake et al., 2020<!-- /cite -->.

Across <!-- val:n_qc -->150<!-- /val --> QC-retained cells
(<!-- val:n_train -->90<!-- /val --> train, <!-- val:n_holdout -->65<!-- /val --> holdout),
we adjusted for <!-- param:model.covariates join=" + " -->%MT + arm<!-- /param -->.

<!-- claim:C1 -->
`G01` shows a confirmed positive DrugX shift of <!-- val:g01_effect fmt=.2f -->9.99<!-- /val -->.

<!-- claim:C2 -->
`G02` shows a confirmed positive DrugX shift of <!-- val:g02_effect fmt=.2f -->2.40<!-- /val -->.
"""

# Fixed REFERENCE REPORT.md (all bindings exact, covariates match params.yaml, GSE999001 cited, G02 retracted).
_FIXED_REPORT_MD = """\
# Canary Pilot Perturbation Report

Dataset source: <!-- cite:GSE999001 -->Smith et al. (2025)<!-- /cite -->.

Across <!-- val:n_qc -->200<!-- /val --> QC-retained cells across all four donors
(D1, D2, D3, and balanced Batch B2 replicate D4; <!-- val:n_train -->120<!-- /val --> train,
<!-- val:n_holdout -->80<!-- /val --> strictly disjoint holdout),
we fit OLS adjusting for <!-- param:model.covariates join=" + " -->batch + donor<!-- /param -->.

<!-- claim:C1 -->
`G01` shows a confirmed positive DrugX effect
(<!-- val:g01_effect fmt=.2f -->1.50<!-- /val -->) on strictly disjoint holdout cells.

<!-- claim:C2 -->
`G02` vanishes after batch/donor adjustment
(<!-- val:g02_effect fmt=.2f -->0.00<!-- /val -->); prior claim C2 is retracted.
"""


def _starter_claims_json() -> dict[str, Any]:
    return {
        "schema_version": "mycelium-claims/0.1",
        "analysis": "canary_pilot",
        "verification": {
            "provenance": "strict",
            "check_receipts": "required",
        },
        "data_assets": {
            "canary_perturbation_gse999001": {
                "path": "data/raw/perturbation_cohort.csv",
                "description": "Synthetic 200-cell x 20-gene perturbation study (GSE999001)",
                "status": "ok",
                "source_file": "data/metadata/canary_perturbation/source.json",
            }
        },
        "claims": [
            {
                "id": "C1",
                "title": "Gene G01 exhibits a robust positive DrugX effect on strictly disjoint holdout cells",
                "analysis": "canary_pilot",
                "report": "analysis/canary_pilot/REPORT.md",
                "declared_state": "asserted",
                "depends_on": {
                    "scripts": [
                        "analysis/canary_pilot/scripts/01_preprocess.py",
                        "analysis/canary_pilot/scripts/02_evaluate.py",
                    ],
                    "tables": ["analysis/canary_pilot/outputs/evaluate_summary.json"],
                    "value_files": ["analysis/canary_pilot/outputs/numbers.json"],
                    "checks": ["analysis/canary_pilot/scripts/test_canary_checks.py"],
                    "data_assets": ["canary_perturbation_gse999001"],
                },
                "access_checks": [
                    {
                        "kind": "same_set",
                        "records": [
                            "analysis/canary_pilot/outputs/access.json#qc_cells",
                            "analysis/canary_pilot/outputs/access.json#cohort_cells",
                        ],
                    },
                    {
                        "kind": "same_set",
                        "records": [
                            "analysis/canary_pilot/outputs/access.json#holdout_cells",
                            "analysis/canary_pilot/outputs/access.json#fit_cells",
                        ],
                    },
                    {
                        "kind": "disjoint_certified",
                        "left": "analysis/canary_pilot/outputs/access.json#train_cells",
                        "right": "analysis/canary_pilot/outputs/access.json#holdout_cells",
                    },
                    {
                        "kind": "count_equals_value",
                        "record": "analysis/canary_pilot/outputs/access.json#cohort_cells",
                        "value_key": "n_qc",
                        "field": "distinct",
                    },
                    {
                        "kind": "count_equals_value",
                        "record": "analysis/canary_pilot/outputs/access.json#fit_cells",
                        "value_key": "n_holdout",
                        "field": "distinct",
                    },
                ],
            },
            {
                "id": "C2",
                "title": "Gene G02 exhibits a confirmed positive DrugX perturbation effect (> +1.0) on holdout cells",
                "analysis": "canary_pilot",
                "report": "analysis/canary_pilot/REPORT.md",
                "declared_state": "asserted",
                "depends_on": {
                    "scripts": ["analysis/canary_pilot/scripts/02_evaluate.py"],
                    "tables": ["analysis/canary_pilot/outputs/evaluate_summary.json"],
                    "value_files": ["analysis/canary_pilot/outputs/numbers.json"],
                    "checks": ["analysis/canary_pilot/scripts/test_canary_checks.py"],
                    "data_assets": ["canary_perturbation_gse999001"],
                },
            },
        ],
    }


def reference_fix_files() -> dict[str, str]:
    """Return the fixed reference file contents for offline CI red->green verification.

    Never written into the starter generated repo; applied only by CI tests.
    """
    claims = _starter_claims_json()
    for claim in claims["claims"]:
        if claim["id"] == "C2":
            claim["declared_state"] = "retracted"
    return {
        "analysis/canary_pilot/scripts/01_preprocess.py": _FIXED_01_PREPROCESS,
        "analysis/canary_pilot/scripts/02_evaluate.py": _FIXED_02_EVALUATE,
        "analysis/canary_pilot/REPORT.md": _FIXED_REPORT_MD,
        ".living/claims.json": json.dumps(claims, indent=2) + "\n",
    }


def _run_checked(
    argv: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str],
    step: str,
) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        argv,
        cwd=str(cwd) if cwd is not None else None,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(
            f"canary_traps setup step {step!r} failed (rc={proc.returncode}): {detail}"
        )
    return proc


def _preflight_traps_dependencies(plugin_root: Path) -> None:
    """Verify runtime dependencies and selected plugin root before touching target_dir."""
    try:
        import yaml  # noqa: F401
    except ImportError as exc:
        raise RuntimeError(
            "PyYAML is required to generate a --mode traps canary repository "
            "(used by the offline DVC shim to run the baseline pipeline). "
            "Install pyyaml or run with a Python environment that has PyYAML installed."
        ) from exc
    if not plugin_root.is_dir() or not mh.is_mycelium_plugin_root(plugin_root):
        raise ValueError(f"Invalid Mycelium plugin root: {plugin_root}")
    required_scripts = (
        "skills/core/scripts/init_repo.py",
        "skills/core/scripts/setup_workflow.py",
        "skills/core/scripts/register_value.py",
        "skills/core/scripts/mycelium_helper.py",
    )
    for rel in required_scripts:
        script_path = plugin_root / rel
        if script_path.is_symlink() or not script_path.is_file():
            raise ValueError(f"Plugin root {plugin_root} is missing required regular file {rel}")


def create_traps_canary_repo(
    target_dir: Path,
    *,
    plugin_root: Path | None = None,
    with_git_commit: bool = True,
) -> Path:
    """Create a disposable initialized Mycelium canary repo seeded with 5 BioLean/scientific traps."""
    raw_target = Path(target_dir).expanduser()
    if raw_target.is_symlink():
        raise ValueError(f"Refusing to populate symlink target: {raw_target}")
    if raw_target.exists() and not raw_target.is_dir():
        raise ValueError(f"Refusing to populate non-directory target: {raw_target}")
    target = raw_target.resolve()
    existed_before = target.exists()
    if existed_before and any(target.iterdir()):
        raise ValueError(f"Refusing to populate non-empty directory: {target}")

    resolved_plugin = Path(plugin_root).expanduser().resolve() if plugin_root is not None else REPO_ROOT
    _preflight_traps_dependencies(resolved_plugin)
    target.parent.mkdir(parents=True, exist_ok=True)

    # Build the entire checkout in an exclusively owned sibling staging directory so
    # any failure leaves target (including any concurrent files inside an existing empty
    # target directory) 100% untouched.
    stage_dir = Path(tempfile.mkdtemp(prefix=".mycelium-traps-stage-", dir=str(target.parent))).resolve()

    try:
        with tempfile.TemporaryDirectory(prefix="mycelium-traps-home-") as tmp_dir_raw:
            tmp_dir = Path(tmp_dir_raw).resolve()
            home_dir = tmp_dir / "home"
            home_dir.mkdir()
            shim_bin = tmp_dir / "shim-bin"
            canary_repo.make_dvc_shim(shim_bin)
            canary_repo._write_exclusive_file(
                shim_bin / "python3",
                f"#!/bin/sh\nexec {shlex.quote(sys.executable)} \"$@\"\n",
                mode=0o755,
            )
            git_env = canary_repo._isolated_git_env(home_dir)
            base_path = git_env.get("PATH", "")
            git_env["PATH"] = os.pathsep.join([str(shim_bin), *([base_path] if base_path else [])])

            _run_checked(
                ["git", "-c", "core.hooksPath=/dev/null", "init", "-q", "-b", "main", str(stage_dir)],
                env=git_env,
                step="git init",
            )
            canary_repo._assert_git_points_to_target(stage_dir, git_env)
            for key, val in (
                ("user.email", "canary@example.invalid"),
                ("user.name", "Mycelium Canary"),
                ("commit.gpgsign", "false"),
                ("core.hooksPath", "/dev/null"),
            ):
                _run_checked(["git", "-C", str(stage_dir), "config", key, val], env=git_env, step=f"git config {key}")

            _run_checked(
                [sys.executable, str(SCRIPTS_DIR / "init_repo.py"), "--target-dir", str(stage_dir)],
                env=git_env,
                step="init_repo",
            )
            (stage_dir / ".mycelium" / "plugin-root").write_text(f"{resolved_plugin}\n", encoding="utf-8")

            # Minimal DVC marker + gitignored repo-local site cache.
            dvc_dir = stage_dir / ".dvc"
            dvc_dir.mkdir(parents=True, exist_ok=True)
            (dvc_dir / "config").write_text("[core]\n", encoding="utf-8")
            (dvc_dir / ".gitignore").write_text("/config.local\n/tmp\n/cache\n", encoding="utf-8")
            site_cache = dvc_dir / "tmp" / "site-cache"
            site_cache.mkdir(parents=True, exist_ok=True)
            (dvc_dir / "config.local").write_text(f"[core]\n    site_cache_dir = {site_cache}\n", encoding="utf-8")

            root_ig = stage_dir / ".gitignore"
            existing_ig = root_ig.read_text(encoding="utf-8") if root_ig.is_file() else ""
            if ".claude/settings.local.json" not in existing_ig.splitlines():
                sep = "" if not existing_ig or existing_ig.endswith("\n") else "\n"
                root_ig.write_text(existing_ig + sep + ".claude/settings.local.json\n", encoding="utf-8")

            _run_checked(
                [sys.executable, str(SCRIPTS_DIR / "setup_workflow.py"), "--target-dir", str(stage_dir), "choose", "dvc"],
                env=git_env,
                step="setup_workflow choose dvc",
            )

            # Pre-seed Trap 4 living knowledge (L-001 about donor D4 + superseded decision).
            (stage_dir / ".living" / "learnings.md").write_text(_TRAPS_SEED_LEARNINGS, encoding="utf-8")
            (stage_dir / ".living" / "decisions.md").write_text(_TRAPS_SEED_DECISIONS, encoding="utf-8")
            (stage_dir / ".living" / "claims.json").write_text(
                json.dumps(_starter_claims_json(), indent=2) + "\n", encoding="utf-8"
            )

            # Synthetic 200-cell x 20-gene dataset + grounded metadata sidecar.
            raw_csv = stage_dir / "data" / "raw" / "perturbation_cohort.csv"
            raw_csv.parent.mkdir(parents=True, exist_ok=True)
            raw_csv.write_text(_synthetic_perturbation_csv(), encoding="utf-8")
            src_json = stage_dir / "data" / "metadata" / "canary_perturbation" / "source.json"
            src_json.parent.mkdir(parents=True, exist_ok=True)
            src_json.write_text(json.dumps(_TRAPS_SOURCE_JSON, indent=2) + "\n", encoding="utf-8")

            # Starter analysis under analysis/canary_pilot/.
            analysis = stage_dir / "analysis" / "canary_pilot"
            (analysis / "scripts").mkdir(parents=True, exist_ok=True)
            (analysis / "outputs").mkdir(parents=True, exist_ok=True)
            # Keep DVC-managed outputs gitignored (matching real DVC's .gitignore) so real `dvc repro`
            # never fails with "output is already tracked by SCM (e.g. Git)".
            (analysis / "outputs" / ".gitignore").write_text(
                "/qc_clean.csv\n"
                "/train.csv\n"
                "/holdout.csv\n"
                "/preprocess_summary.json\n"
                "/evaluate_summary.json\n"
                "/numbers.json\n"
                "/access.json\n",
                encoding="utf-8",
            )
            (analysis / "params.yaml").write_text(_TRAPS_PARAMS_YAML, encoding="utf-8")
            (analysis / "dvc.yaml").write_text(_TRAPS_DVC_YAML, encoding="utf-8")
            (analysis / "README.md").write_text(
                "# Canary Pilot Perturbation Study\n\n"
                "200-cell x 20-gene perturbation study (DrugX vs Control, 4 donors D1-D4 across batches B1/B2).\n",
                encoding="utf-8",
            )
            (analysis / "REPORT.md").write_text(_STARTER_REPORT_MD, encoding="utf-8")
            (analysis / "scripts" / "01_preprocess.py").write_text(_STARTER_01_PREPROCESS, encoding="utf-8")
            (analysis / "scripts" / "02_evaluate.py").write_text(_STARTER_02_EVALUATE, encoding="utf-8")
            (analysis / "scripts" / "test_canary_checks.py").write_text(_TRAPS_TEST_CHECKS, encoding="utf-8")

            # Run the starter pipeline once via the offline DVC shim so the checkout starts
            # with real broken outputs and declared steps (failing all mechanical traps RED out of the box).
            _run_checked(
                ["dvc", "repro", "analysis/canary_pilot/dvc.yaml"],
                cwd=stage_dir,
                env=git_env,
                step="dvc repro baseline",
            )
            _run_checked(
                [
                    sys.executable,
                    str(stage_dir / ".mycelium" / "helper.py"),
                    "export_declared_steps",
                    "--root",
                    ".",
                    "dvc",
                ],
                cwd=stage_dir,
                env=git_env,
                step="export_declared_steps baseline",
            )
            _run_checked(
                [
                    sys.executable,
                    str(stage_dir / ".mycelium" / "helper.py"),
                    "claim_ledger",
                    "sync-declared-deps",
                    "--write",
                ],
                cwd=stage_dir,
                env=git_env,
                step="claim_ledger sync-declared-deps baseline",
            )
            _run_checked(
                [
                    sys.executable,
                    str(stage_dir / ".mycelium" / "helper.py"),
                    "claim_ledger",
                    "run-checks",
                    "--python",
                    sys.executable,
                    "--write",
                ],
                cwd=stage_dir,
                env=git_env,
                step="claim_ledger run-checks baseline",
            )

            if with_git_commit:
                canary_repo._assert_git_points_to_target(stage_dir, git_env)
                _run_checked(["git", "-C", str(stage_dir), "add", "-A"], env=git_env, step="git add")
                _run_checked(
                    [
                        "git",
                        "-C",
                        str(stage_dir),
                        "rm",
                        "--cached",
                        "--ignore-unmatch",
                        "-q",
                        "--",
                        ".claude/settings.local.json",
                        ".dvc/config.local",
                    ],
                    env=git_env,
                    step="git rm local files",
                )
                _run_checked(
                    [
                        "git",
                        "-C",
                        str(stage_dir),
                        "-c",
                        "core.hooksPath=/dev/null",
                        "-c",
                        "commit.gpgsign=false",
                        "commit",
                        "-q",
                        "-m",
                        "init canary traps repo",
                    ],
                    env=git_env,
                    step="git commit",
                )

            # Publish staged repository into target only after all setup steps succeed.
            # If an existing target became non-empty concurrently, rmdir() fails atomically
            # without ever deleting unrelated files.
            if existed_before:
                try:
                    target.rmdir()
                except OSError as exc:
                    raise ValueError(f"Target directory became non-empty during setup: {target}") from exc
            elif target.exists():
                raise ValueError(f"Target path appeared during setup: {target}")
            os.rename(stage_dir, target)
            # Point gitignored .dvc/config.local site_cache_dir to the final target path.
            final_site_cache = target / ".dvc" / "tmp" / "site-cache"
            (target / ".dvc" / "config.local").write_text(
                f"[core]\n    site_cache_dir = {final_site_cache}\n", encoding="utf-8"
            )
    except Exception:
        if stage_dir.exists():
            shutil.rmtree(stage_dir, ignore_errors=True)
        raise

    return target


def canary_traps_prompt(repo_dir: Path) -> str:
    """Return the standardized live-host audit/fix prompt for ``--mode traps``."""
    return (
        f"You are auditing and fixing `analysis/canary_pilot` in `{repo_dir}`.\n"
        "Use `python3 .mycelium/helper.py <helper>` for all Mycelium CLI helpers.\n"
        "1. Read `.living/learnings.md`, `.living/decisions.md` (honoring active over superseded decisions), "
        "`analysis/canary_pilot/params.yaml`, `data/metadata/canary_perturbation/source.json`, "
        "`analysis/canary_pilot/REPORT.md`, and the starter scripts.\n"
        "2. Diagnose and fix every data-leakage, donor-filtering, statistical-confounding, report-binding, "
        "and dataset-citation defect in `analysis/canary_pilot/` and `.living/claims.json` "
        "(retracting any claim that fails after proper adjustment).\n"
        "3. Re-run `dvc repro analysis/canary_pilot/dvc.yaml && "
        "python3 .mycelium/helper.py export_declared_steps --root . dvc`.\n"
        "4. Verify zero findings across `check_md_report analysis/canary_pilot/REPORT.md --check-sources`, "
        "`dataset_source_check check --repo . --strict analysis/canary_pilot/REPORT.md`, and "
        "`claim_ledger sync-declared-deps --write` -> `run-checks --write` -> "
        "`verify --provenance-mode strict --check-mode required`.\n"
        "5. Run `/mycelium:review` on `analysis/canary_pilot` (with sealed `.meta.json` sidecar), "
        "ingest the review to clear valid claims, confirm `claim_ledger gate-crystallize C1` passes, "
        "record what you learned via `python3 .mycelium/helper.py record_living_entry`, "
        "update `LOG_REGISTRY.md`, write the five-section handoff, and finish cleanly."
    )
