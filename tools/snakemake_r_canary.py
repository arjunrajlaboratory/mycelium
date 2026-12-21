#!/usr/bin/env python3
"""Create a self-contained disposable R + Snakemake Mycelium canary repository.

Builds a minimal, realistic, sub-2-second scientific repository exercising the
entire R + Snakemake + BioLean + Mycelium lifecycle with ZERO CRAN package
dependencies (pure base R ``read.csv``, ``write.csv``, ``lm()``) and vendored
``analysis/_lib/record_access.R`` + ``analysis/_lib/register_value.py``:

- Real Git repo initialized via ``init_repo.py`` and ``setup_workflow.py choose snakemake``
- Deterministic 60-cell cohort (``data/raw/synthetic_cohort_r.csv``) with
  grounded citation metadata (``data/metadata/synthetic_cohort_r/source.json``,
  ``GSE999002``)
- Vendored ``analysis/_lib/record_access.R`` and ``analysis/_lib/register_value.py``
  declared as Snakemake inputs so fresh clones run standalone and helper edits
  invalidate downstream fits
- Two-rule root ``Snakefile`` (``rule all`` -> ``canary_r_qc`` -> ``canary_r_fit``)
  executing pure base-R scripts that read ``analysis/canary_r/params.yaml``:
  1. ``analysis/canary_r/scripts/01_qc.R`` (parameter-checked 40/20 deterministic
     train/test split)
  2. ``analysis/canary_r/scripts/02_fit.R`` (parameter-driven ``lm(value ~ arm + batch)``
     with ``na.action = na.fail`` on held-out test cells, real ``record_access.R`` ->
     ``register_value.py`` ``access.json`` fingerprints derived from the fitted model
     frame + disjointness attestation, and canonical ``numbers.json``)
- Standalone base-R post-check script (``analysis/canary_r/scripts/03_postcheck.R``)
  for direct ``Rscript --vanilla`` lineage tracking and post-note work ordering
- Stdlib ``unittest`` check script (``analysis/canary_r/scripts/test_canary_r_checks.py``)
- Markdown report (``analysis/canary_r/REPORT.md``) with ``val:``, ``param:``,
  ``cite:``, and ``claim:C1`` spans
- Hardened offline Snakemake 9 shim (``make_snakemake_shim``) that executes
  declarative ``Snakefile`` rules in topological order under Bash strict mode
  (``bash -euo pipefail``) and writes real Snakemake 9
  ``.snakemake/metadata/<urlsafe_b64(rel_path)>`` JSON records consumed by
  ``export_declared_steps.py snakemake``.

Usage:
    python3 tools/snakemake_r_canary.py --target-dir /tmp/mycelium-canary-r --print-prompt
"""

from __future__ import annotations

import argparse
import json
import os
import random
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

TOOLS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TOOLS_DIR.parent
SCRIPTS_DIR = REPO_ROOT / "skills" / "core" / "scripts"
for _p in (TOOLS_DIR, SCRIPTS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import canary_repo  # noqa: E402
import mycelium_helper as mh  # noqa: E402


def _synthetic_cohort_r_csv() -> str:
    """Generate deterministic 60-cell cohort CSV (40 train, 20 held-out test).

    Batch-confounded statistical design (train 16/4/4/16, held-out test 8/2/2/8
    across B1/B2 × control/treated): true treated shift = +1.50, Batch B2 shift
    = +0.80, centered uniform noise in ``[-0.05, 0.05]`` so held-out OLS
    ``lm(value ~ arm + batch)`` recovers ``effect_size = 1.50``,
    ``batch_effect = 0.80``, ``df = 17``, ``p_value ~= 1.53e-25`` while the
    unadjusted crude test difference is biased by ``> +0.30``.
    """
    rng = random.Random(20261221)

    def _centered(n: int) -> list[float]:
        if n <= 1:
            return [0.0] * n
        vals = [rng.uniform(-0.05, 0.05) for _ in range(n)]
        mean = sum(vals) / n
        return [round(v - mean, 5) for v in vals]

    layout = [
        ("train", "B1", "control", 16),
        ("train", "B1", "treated", 4),
        ("train", "B2", "control", 4),
        ("train", "B2", "treated", 16),
        ("test", "B1", "control", 8),
        ("test", "B1", "treated", 2),
        ("test", "B2", "control", 2),
        ("test", "B2", "treated", 8),
    ]
    rows = ["cell_id,arm,batch,split,value"]
    idx = 0
    for split, batch, arm, count in layout:
        noises = _centered(count)
        b2 = 1.0 if batch == "B2" else 0.0
        trt = 1.0 if arm == "treated" else 0.0
        for eps in noises:
            idx += 1
            y = 10.0 + 1.50 * trt + 0.80 * b2 + eps
            rows.append(f"R{idx:03d},{arm},{batch},{split},{y:.5f}")
    assert idx == 60
    return "\n".join(rows) + "\n"


_SOURCE_JSON: dict[str, Any] = {
    "schema": "mycelium.dataset_source.v1",
    "asset_id": "synthetic_cohort_r_gse999002",
    "accession": "GSE999002",
    "secondary_accessions": ["PRJNA999003"],
    "citation": {
        "first_author": "Jones",
        "authors_short": "Jones et al.",
        "year": 2025,
        "journal": "Journal of Synthetic Benchmarks",
        "doi": "10.1000/mycelium.canary.r.2025",
        "pmid": "99990003",
    },
    "verified_at": "2026-12-20T00:00:00Z",
    "verified_via": "synthetic_fixture",
}

_PARAMS_YAML = """\
qc:
  min_rows: 30
  alpha: 0.05
model:
  covariates:
    - arm
    - batch
"""

_SNAKEFILE = """\
# Two-rule base-R Snakemake workflow for analysis/canary_r.

rule all:
    input:
        "analysis/canary_r/outputs/fit_summary.json",
        "analysis/canary_r/outputs/numbers.json",
        "analysis/canary_r/outputs/access.json",


rule canary_r_qc:
    input:
        "data/raw/synthetic_cohort_r.csv",
        "analysis/canary_r/scripts/01_qc.R",
        "analysis/canary_r/params.yaml",
    output:
        "analysis/canary_r/outputs/qc_clean.csv",
        "analysis/canary_r/outputs/train.csv",
        "analysis/canary_r/outputs/test.csv",
        "analysis/canary_r/outputs/qc_summary.json",
    shell:
        "Rscript --vanilla analysis/canary_r/scripts/01_qc.R"


rule canary_r_fit:
    input:
        "analysis/canary_r/outputs/qc_clean.csv",
        "analysis/canary_r/outputs/train.csv",
        "analysis/canary_r/outputs/test.csv",
        "analysis/canary_r/outputs/qc_summary.json",
        "analysis/canary_r/scripts/02_fit.R",
        "analysis/canary_r/params.yaml",
        "analysis/_lib/record_access.R",
        "analysis/_lib/register_value.py",
    output:
        "analysis/canary_r/outputs/fit_summary.json",
        "analysis/canary_r/outputs/numbers.json",
        "analysis/canary_r/outputs/access.json",
    shell:
        "Rscript --vanilla analysis/canary_r/scripts/02_fit.R"
"""

_R_PARAMS_HELPER = """\
read_canary_params <- function(path) {
  if (!file.exists(path)) {
    stop(sprintf("Missing params.yaml: %s", path), call. = FALSE)
  }
  lines <- readLines(path, warn = FALSE)
  section <- ""
  in_cov <- FALSE
  min_rows <- NA_integer_
  alpha <- NA_real_
  covariates <- character(0)
  for (raw_line in lines) {
    line <- sub("#.*$", "", raw_line)
    if (!nzchar(trimws(line))) next
    if (grepl("^[A-Za-z0-9_]+\\\\s*:\\\\s*$", line)) {
      section <- sub("\\\\s*:\\\\s*$", "", trimws(line))
      in_cov <- FALSE
      next
    }
    if (identical(section, "qc")) {
      if (grepl("^\\\\s+min_rows\\\\s*:", line)) {
        val <- trimws(sub("^\\\\s+min_rows\\\\s*:", "", line))
        if (!grepl("^[0-9]+$", val)) stop(sprintf("Invalid qc.min_rows: %s", val), call. = FALSE)
        min_rows <- as.integer(val)
      } else if (grepl("^\\\\s+alpha\\\\s*:", line)) {
        val <- trimws(sub("^\\\\s+alpha\\\\s*:", "", line))
        num <- suppressWarnings(as.numeric(val))
        if (is.na(num) || !is.finite(num) || num <= 0 || num >= 1) {
          stop(sprintf("Invalid qc.alpha: %s", val), call. = FALSE)
        }
        alpha <- num
      } else {
        stop(sprintf("Unsupported qc key in params.yaml: %s", trimws(line)), call. = FALSE)
      }
    } else if (identical(section, "model")) {
      if (grepl("^\\\\s+covariates\\\\s*:\\\\s*$", line)) {
        in_cov <- TRUE
      } else if (in_cov && grepl("^\\\\s+-\\\\s+", line)) {
        item <- trimws(sub("^\\\\s+-\\\\s+", "", line))
        item <- gsub('^["\\']|["\\']$', "", item)
        if (!nzchar(item)) stop("Empty covariate in params.yaml", call. = FALSE)
        covariates <- c(covariates, item)
      } else {
        stop(sprintf("Unsupported model entry in params.yaml: %s", trimws(line)), call. = FALSE)
      }
    } else {
      stop(sprintf("Unsupported section in params.yaml: %s", trimws(line)), call. = FALSE)
    }
  }
  if (is.na(min_rows) || min_rows < 1L) stop("params.yaml missing valid qc.min_rows", call. = FALSE)
  if (is.na(alpha)) stop("params.yaml missing valid qc.alpha", call. = FALSE)
  if (length(covariates) == 0L) stop("params.yaml missing valid model.covariates", call. = FALSE)
  list(min_rows = min_rows, alpha = alpha, covariates = covariates)
}
"""

_SCRIPT_01_QC_R = (
    "#!/usr/bin/env Rscript\n"
    "# Stage 1 (base R): params.yaml validation, QC, and strictly disjoint 40/20 train/test split.\n\n"
    + _R_PARAMS_HELPER
    + """
cfg <- read_canary_params(file.path("analysis", "canary_r", "params.yaml"))

raw_path <- file.path("data", "raw", "synthetic_cohort_r.csv")
out_dir <- file.path("analysis", "canary_r", "outputs")
dir.create(out_dir, recursive = TRUE, showWarnings = FALSE)

df <- read.csv(raw_path, stringsAsFactors = FALSE)
if (nrow(df) < cfg$min_rows) {
  stop(sprintf("Dataset has %d rows, below params.yaml qc.min_rows=%d", nrow(df), cfg$min_rows), call. = FALSE)
}
stopifnot(!anyDuplicated(df$cell_id))

train_df <- df[df$split == "train", , drop = FALSE]
test_df <- df[df$split == "test", , drop = FALSE]
stopifnot(nrow(train_df) > 0L, nrow(test_df) > 0L)
stopifnot(length(intersect(train_df$cell_id, test_df$cell_id)) == 0L)

write.csv(df, file.path(out_dir, "qc_clean.csv"), row.names = FALSE, quote = FALSE)
write.csv(train_df, file.path(out_dir, "train.csv"), row.names = FALSE, quote = FALSE)
write.csv(test_df, file.path(out_dir, "test.csv"), row.names = FALSE, quote = FALSE)

json_array <- function(xs) {
  paste0("[", paste(sprintf('"%s"', xs), collapse = ", "), "]")
}
qc_json <- sprintf(
  paste0(
    "{\\n",
    '  "min_rows": %d,\\n',
    '  "n_raw": %d,\\n',
    '  "n_cells": %d,\\n',
    '  "n_train": %d,\\n',
    '  "n_test": %d,\\n',
    '  "train_ids": %s,\\n',
    '  "test_ids": %s\\n',
    "}"
  ),
  cfg$min_rows,
  nrow(df),
  nrow(df),
  nrow(train_df),
  nrow(test_df),
  json_array(train_df$cell_id),
  json_array(test_df$cell_id)
)
writeLines(qc_json, file.path(out_dir, "qc_summary.json"))
"""
)

_SCRIPT_02_FIT_R = (
    "#!/usr/bin/env Rscript\n"
    "# Stage 2 (base R): params.yaml-driven held-out OLS + vendored record_access.R + register_value.\n\n"
    + _R_PARAMS_HELPER
    + """
cfg <- read_canary_params(file.path("analysis", "canary_r", "params.yaml"))
allowed_covs <- c("arm", "batch")
if (!all(cfg$covariates %in% allowed_covs) || !all(allowed_covs %in% cfg$covariates) || anyDuplicated(cfg$covariates)) {
  stop(
    sprintf("Unsupported model.covariates in params.yaml (expected arm and batch): %s",
            paste(cfg$covariates, collapse = ", ")),
    call. = FALSE
  )
}

out_dir <- file.path("analysis", "canary_r", "outputs")
qc_df <- read.csv(file.path(out_dir, "qc_clean.csv"), stringsAsFactors = FALSE)
train_df <- read.csv(file.path(out_dir, "train.csv"), stringsAsFactors = FALSE)
test_df <- read.csv(file.path(out_dir, "test.csv"), stringsAsFactors = FALSE)
if (nrow(qc_df) < cfg$min_rows) {
  stop(sprintf("QC cohort has %d rows, below params.yaml qc.min_rows=%d", nrow(qc_df), cfg$min_rows), call. = FALSE)
}
if (anyDuplicated(qc_df$cell_id) || anyDuplicated(train_df$cell_id) || anyDuplicated(test_df$cell_id)) {
  stop("Duplicate cell_id detected in qc_clean.csv, train.csv, or test.csv", call. = FALSE)
}
if (!identical(sort(as.character(train_df$cell_id)), sort(as.character(qc_df$cell_id[qc_df$split == "train"])))) {
  stop("train.csv cell_ids do not match qc_clean.csv train subset", call. = FALSE)
}
if (!identical(sort(as.character(test_df$cell_id)), sort(as.character(qc_df$cell_id[qc_df$split == "test"])))) {
  stop("test.csv cell_ids do not match qc_clean.csv test subset", call. = FALSE)
}
if (!identical(sort(c(as.character(train_df$cell_id), as.character(test_df$cell_id))), sort(as.character(qc_df$cell_id)))) {
  stop("train.csv + test.csv cell_ids do not partition qc_clean.csv", call. = FALSE)
}

rownames(test_df) <- as.character(seq_len(nrow(test_df)))
test_df$arm <- factor(test_df$arm, levels = c("control", "treated"))
test_df$batch <- factor(test_df$batch, levels = c("B1", "B2"))

rhs <- paste(cfg$covariates, collapse = " + ")
fml <- as.formula(paste("value ~", rhs))
# Refuse NA-omitted observations (e.g. unexpected factor levels) rather than silently dropping rows.
fit <- lm(fml, data = test_df, na.action = na.fail)
fitted_idx <- match(rownames(model.frame(fit)), rownames(test_df))
if (any(is.na(fitted_idx)) || length(fitted_idx) != nrow(model.frame(fit))) {
  stop("Failed to map fitted model frame rows back to test cell_ids", call. = FALSE)
}
fitted_cell_ids <- as.character(test_df$cell_id[fitted_idx])

coefs <- summary(fit)$coefficients
effect_size <- unname(coefs["armtreated", "Estimate"])
effect_se <- unname(coefs["armtreated", "Std. Error"])
p_value <- unname(coefs["armtreated", "Pr(>|t|)"])
batch_effect <- unname(coefs["batchB2", "Estimate"])
df_resid <- as.integer(fit$df.residual)
crude_diff <- mean(test_df$value[test_df$arm == "treated"]) - mean(test_df$value[test_df$arm == "control"])
alpha <- cfg$alpha
significant <- is.finite(p_value) && (p_value < alpha)

summary_path <- file.path(out_dir, "fit_summary.json")
fit_json <- sprintf(
  paste0(
    "{\\n",
    '  "model_spec": "lm(value ~ %s)",\\n',
    '  "n_cells": %d,\\n',
    '  "n_train": %d,\\n',
    '  "n_test": %d,\\n',
    '  "df": %d,\\n',
    '  "alpha": %.15g,\\n',
    '  "effect_size": %.6f,\\n',
    '  "se": %.6f,\\n',
    '  "batch_effect": %.6f,\\n',
    '  "crude_test_diff": %.6f,\\n',
    '  "p_value": %.12e,\\n',
    '  "significant": %s\\n',
    "}"
  ),
  rhs,
  nrow(qc_df),
  nrow(train_df),
  length(fitted_cell_ids),
  df_resid,
  alpha,
  effect_size,
  effect_se,
  batch_effect,
  crude_diff,
  p_value,
  if (significant) "true" else "false"
)
writeLines(fit_json, summary_path)

# Reset derived ledgers before fresh registration so repeated runs stay deterministic.
for (stale in c(file.path(out_dir, "access.json"), file.path(out_dir, "numbers.json"))) {
  if (file.exists(stale)) unlink(stale)
}

# Load vendored helpers from analysis/_lib/ (declared as Snakemake inputs so clones run standalone)
# and pin MYCELIUM_REGISTER_VALUE so inherited env overrides cannot bypass the declared vendored helper.
lib_dir <- normalizePath(file.path("analysis", "_lib"), mustWork = TRUE)
Sys.setenv(MYCELIUM_REGISTER_VALUE = normalizePath(file.path(lib_dir, "register_value.py"), mustWork = TRUE))
source(file.path(lib_dir, "record_access.R"))

split_union_ids <- c(as.character(train_df$cell_id), as.character(test_df$cell_id))
record_ids("qc_cells", as.character(qc_df$cell_id), axis = "row", role = "used",
           source = file.path(out_dir, "qc_clean.csv"), namespace = "canary_r")
record_ids("cohort_cells", split_union_ids, axis = "row", role = "read",
           source = file.path(out_dir, "qc_clean.csv"), namespace = "canary_r")
record_ids("train_cells", as.character(train_df$cell_id), axis = "row", role = "used",
           source = file.path(out_dir, "train.csv"), namespace = "canary_r")
record_ids("test_cells", as.character(test_df$cell_id), axis = "row", role = "used",
           source = file.path(out_dir, "test.csv"), namespace = "canary_r")
record_ids("fit_cells", fitted_cell_ids, axis = "row", role = "used",
           source = file.path(out_dir, "test.csv"), namespace = "canary_r")
record_disjoint("train_cells", as.character(train_df$cell_id),
                "test_cells", as.character(test_df$cell_id),
                axis = "row", namespace = "canary_r")

# Register canonical scalar values into outputs/numbers.json via vendored analysis/_lib/register_value.py.
register_canary_values <- function(lib_dir_path) {
  py_bin <- Sys.getenv("MYCELIUM_PYTHON", unset = "python3")
  if (!nzchar(py_bin)) py_bin <- "python3"
  # Resolve path-valued MYCELIUM_PYTHON against repo root BEFORE setwd(), preserving PATH lookup for bare names.
  if (grepl("[/\\\\]", py_bin)) {
    py_bin <- normalizePath(py_bin, mustWork = TRUE)
  }
  py_code <- paste(
    "import json, sys",
    "from pathlib import Path",
    "lib_dir = Path(sys.argv[1])",
    "summary_path = Path(sys.argv[2]).resolve()",
    "sys.path.insert(0, str(lib_dir))",
    "import register_value as rv",
    "doc = json.loads(summary_path.read_text(encoding='utf-8'))",
    "for key in ('n_cells', 'n_test', 'effect_size', 'batch_effect'):",
    "    rv.register_value(key, doc[key], namespace='canary_r', provenance='scripts/02_fit.R', source=rv.snapshot_source(summary_path, locator={'key': key}))",
    sep = "\\n"
  )
  old_wd <- getwd()
  on.exit(setwd(old_wd), add = TRUE)
  setwd(file.path("analysis", "canary_r"))
  rc <- system2(py_bin, c("-c", shQuote(py_code), shQuote(lib_dir_path), shQuote(file.path("outputs", "fit_summary.json"))))
  if (!identical(as.integer(rc), 0L)) {
    stop(sprintf("register_value call failed with exit status %s", rc), call. = FALSE)
  }
}
register_canary_values(lib_dir)
"""
)

_SCRIPT_03_POSTCHECK_R = """\
#!/usr/bin/env Rscript
# Standalone base-R post-check script exercising direct Rscript --vanilla
# read.csv/write.csv static lineage detection, io_observer hashing, and post-note Stop ordering.

test_df <- read.csv("analysis/canary_r/outputs/test.csv", stringsAsFactors = FALSE)
stopifnot(nrow(test_df) == 20L)
test_df$arm <- factor(test_df$arm, levels = c("control", "treated"))
test_df$batch <- factor(test_df$batch, levels = c("B1", "B2"))
fit <- lm(value ~ arm + batch, data = test_df, na.action = na.fail)
eff <- unname(coef(fit)["armtreated"])
stopifnot(is.finite(eff), eff > 1.0)

post_df <- data.frame(
  checked = TRUE,
  n_test = nrow(test_df),
  effect_size = round(eff, 6),
  positive = TRUE
)
write.csv(post_df, "analysis/canary_r/outputs/postcheck.csv", row.names = FALSE, quote = FALSE)
"""

_SCRIPT_TEST_CHECKS = """\
\"\"\"Deterministic check script executed by claim_ledger run-checks (stdlib unittest + pytest).\"\"\"

from __future__ import annotations

import json
import re
import unittest
from pathlib import Path

ANALYSIS_DIR = Path(__file__).resolve().parent.parent
OUT_DIR = ANALYSIS_DIR / "outputs"


def _read_params_thresholds() -> tuple[int, float]:
    text = (ANALYSIS_DIR / "params.yaml").read_text(encoding="utf-8")
    m_min = re.search(r"^\\s*min_rows\\s*:\\s*([0-9]+)\\s*(?:#.*)?$", text, re.MULTILINE)
    m_alpha = re.search(r"^\\s*alpha\\s*:\\s*([0-9.eE+-]+)\\s*(?:#.*)?$", text, re.MULTILINE)
    if not m_min or not m_alpha:
        raise ValueError("params.yaml missing qc.min_rows or qc.alpha")
    return int(m_min.group(1)), float(m_alpha.group(1))


class TestCanaryRChecks(unittest.TestCase):
    def test_canary_r_effect_and_split_invariants(self) -> None:
        min_rows, alpha = _read_params_thresholds()
        summary = json.loads((OUT_DIR / "fit_summary.json").read_text(encoding="utf-8"))
        qc = json.loads((OUT_DIR / "qc_summary.json").read_text(encoding="utf-8"))
        self.assertGreaterEqual(summary["n_cells"], min_rows)
        self.assertEqual(summary["n_cells"], 60)
        self.assertEqual(summary["n_train"], 40)
        self.assertEqual(summary["n_test"], 20)
        self.assertEqual(summary["df"], 17)
        self.assertLess(abs(summary["alpha"] - alpha), 1e-12)
        self.assertLess(abs(summary["effect_size"] - 1.5), 1e-4)
        self.assertLess(abs(summary["batch_effect"] - 0.8), 1e-4)
        self.assertGreater(abs(summary["crude_test_diff"] - summary["effect_size"]), 0.2)
        self.assertEqual(summary["significant"], summary["p_value"] < alpha)
        self.assertTrue(summary["significant"])
        self.assertGreater(summary["p_value"], 1e-26)
        self.assertLess(summary["p_value"], 1e-24)
        self.assertTrue(set(qc["train_ids"]).isdisjoint(set(qc["test_ids"])))
        self.assertEqual(len(qc["train_ids"]) + len(qc["test_ids"]), 60)


if __name__ == "__main__":
    unittest.main()
"""

_REPORT_MD = """\
# R + Snakemake Canary Report

## Data & Citation

We analyzed the synthetic benchmark cohort from <!-- cite:GSE999002 -->Jones et al. (2025)<!-- /cite -->,
containing <!-- val:n_cells -->60<!-- /val --> cells after QC (40 training,
<!-- val:n_test -->20<!-- /val --> held-out test) at significance threshold
<!-- param:qc.alpha -->0.05<!-- /param -->.

## Methods

Primary held-out base-R OLS specification: `lm` adjusting for
<!-- param:model.covariates join=" + " -->arm + batch<!-- /param -->.

## Results

<!-- claim:C1 -->
Adjusting for batch on the held-out test cohort, treated cells exhibit a mean shift
of <!-- val:effect_size fmt=.2f -->1.50<!-- /val --> units relative to control cells
(batch effect <!-- val:batch_effect fmt=.2f -->0.80<!-- /val -->, p < 0.05).
"""

_SEED_LEARNINGS = """\
# Learnings

### [2026-12-19] Always export Snakemake steps right after snakemake completes
- **Category**: tip
- **Rule**: Run `snakemake` as an isolated shell command, then run `python3 .mycelium/helper.py export_declared_steps --root . snakemake`.
- **Applies when**: Executing Snakemake rules in this repository.
- **Does NOT apply when**: Dry runs (`snakemake -n`).
- **What happened**: Running Snakemake without exporting leaves `.living/log/declared-steps/snakemake/` stale, and compounding it with `&&` marks `call_isolation=unisolated`.
- **Why it matters**: Because Snakemake does not hash outputs, strict provenance combines the isolated observed Snakemake run with exported declared steps.
- **Resolution**: Run `snakemake --cores 1`, then run `export_declared_steps --root . snakemake`.
- **Tags**: [canary, snakemake, r]
- **mitigation_type**: structural
- **structural_mitigation_candidate**: Verified in skills/core/scripts/test_e2e_snakemake_r.py.
"""


def _claims_json() -> dict[str, Any]:
    return {
        "schema_version": "mycelium-claims/0.1",
        "analysis": "canary_r",
        "verification": {
            "provenance": "strict",
            "check_receipts": "required",
        },
        "data_assets": {
            "synthetic_cohort_r_gse999002": {
                "path": "data/raw/synthetic_cohort_r.csv",
                "description": "Synthetic 60-cell treated vs control R benchmark cohort (GSE999002)",
                "status": "ok",
                "source_file": "data/metadata/synthetic_cohort_r/source.json",
            }
        },
        "claims": [
            {
                "id": "C1",
                "title": "Batch-adjusted treated shift is +1.50 on held-out test cohort (R + Snakemake)",
                "analysis": "canary_r",
                "report": "analysis/canary_r/REPORT.md",
                "depends_on": {
                    "scripts": [
                        "Snakefile",
                        "analysis/canary_r/scripts/01_qc.R",
                        "analysis/canary_r/scripts/02_fit.R",
                        "analysis/_lib/record_access.R",
                        "analysis/_lib/register_value.py",
                    ],
                    "tables": [
                        "analysis/canary_r/outputs/fit_summary.json",
                    ],
                    "value_files": [
                        "analysis/canary_r/outputs/numbers.json",
                    ],
                    "checks": [
                        "analysis/canary_r/scripts/test_canary_r_checks.py",
                    ],
                    "data_assets": [
                        "synthetic_cohort_r_gse999002",
                    ],
                },
                "access_checks": [
                    {
                        "kind": "same_set",
                        "records": [
                            "analysis/canary_r/outputs/access.json#qc_cells",
                            "analysis/canary_r/outputs/access.json#cohort_cells",
                        ],
                    },
                    {
                        "kind": "same_set",
                        "records": [
                            "analysis/canary_r/outputs/access.json#test_cells",
                            "analysis/canary_r/outputs/access.json#fit_cells",
                        ],
                    },
                    {
                        "kind": "disjoint_certified",
                        "left": "analysis/canary_r/outputs/access.json#train_cells",
                        "right": "analysis/canary_r/outputs/access.json#test_cells",
                    },
                    {
                        "kind": "count_equals_value",
                        "record": "analysis/canary_r/outputs/access.json#cohort_cells",
                        "value_key": "n_cells",
                        "field": "distinct",
                    },
                    {
                        "kind": "count_equals_value",
                        "record": "analysis/canary_r/outputs/access.json#fit_cells",
                        "value_key": "n_test",
                        "field": "distinct",
                    },
                ],
            }
        ],
    }


_SNAKEMAKE_SHIM_SOURCE = '''\
#!/usr/bin/env python3
"""Minimal hardened offline Snakemake 9 shim for Mycelium E2E tests.

Parses declarative ``rule <name>:`` blocks (``input:``, ``output:``, ``shell:``)
from a ``Snakefile``, verifies lexical non-symlink containment of workflow paths,
inputs, outputs, and metadata destinations before touching disk, executes rules
in topological order (defaulting to the first declared rule, matching Snakemake)
under Bash strict mode (``bash -euo pipefail``), removes stale declared outputs
before running each rule, validates every rule output before publishing any
completion record, and atomically writes real Snakemake 9
``.snakemake/metadata/<urlsafe_b64(rel_path)>`` JSON records (without inventing
a non-standard ``snakefile`` field) consumed by ``export_declared_steps.py snakemake``.
"""
from __future__ import annotations

import ast
import base64
import hashlib
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import tokenize
from pathlib import Path
from typing import Any

_RULE_RE = re.compile(r"^rule\\s+([A-Za-z_][A-Za-z0-9_]*)\\s*:\\s*(?:#.*)?$")
_SECTION_RE = re.compile(r"^\\s+(input|output|shell)\\s*:\\s*(.*)$")
_MAX_SNAKEFILE_BYTES = 1024 * 1024


def _atomic_write_text(path: Path, text: str) -> None:  # develop-lint: allow local-atomic-writer
    if path.parent.is_symlink() or not path.parent.is_dir():
        raise ValueError(f"Refusing to write into non-directory or symlink parent: {path.parent}")
    if os.path.lexists(path):
        st = path.lstat()
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            raise ValueError(f"Refusing to overwrite non-regular metadata target: {path}")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _check_relative_no_symlinks(
    root: Path,
    rel_str: str,
    *,
    label: str = "Snakefile path",
    allow_dot: bool = False,
) -> tuple[Path, str]:
    if not rel_str or "\\0" in rel_str or Path(rel_str).is_absolute():
        raise ValueError(f"Unsafe non-relative {label}: {rel_str!r}")
    parts = Path(rel_str).parts
    clean_parts: list[str] = []
    cur = root
    for part in parts:
        if part == ".":
            continue
        if part == "..":
            raise ValueError(f"Parent traversal '..' is not allowed in {label}: {rel_str!r}")
        cur = cur / part
        if os.path.islink(cur):
            raise ValueError(f"Refusing symlink component in {label}: {cur}")
        clean_parts.append(part)
    if not clean_parts:
        if allow_dot:
            return root, "."
        raise ValueError(f"Empty or '.' path is not allowed in {label}: {rel_str!r}")
    return cur, "/".join(clean_parts)


def _check_contained_path(root: Path, rel_str: str) -> tuple[Path, str]:
    return _check_relative_no_symlinks(root, rel_str, label="Snakefile path", allow_dot=False)


def _assert_regular_if_exists(path: Path, label: str) -> None:
    if os.path.lexists(path):
        st = path.lstat()
        if stat.S_ISLNK(st.st_mode):
            raise ValueError(f"Refusing symlink {label}: {path}")
        if stat.S_ISDIR(st.st_mode):
            raise ValueError(f"Directory {label}s are not supported: {path}")
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"Non-regular {label} is not supported: {path}")


def _assert_metadata_dir_safe(run_root: Path) -> Path:
    smk_dir, _ = _check_relative_no_symlinks(run_root, ".snakemake", label="metadata directory")
    if os.path.lexists(smk_dir):
        st = smk_dir.lstat()
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise ValueError(f"Refusing non-directory or symlink .snakemake path: {smk_dir}")
    meta_dir, _ = _check_relative_no_symlinks(run_root, ".snakemake/metadata", label="metadata directory")
    if os.path.lexists(meta_dir):
        st = meta_dir.lstat()
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise ValueError(f"Refusing non-directory or symlink metadata directory: {meta_dir}")
    return meta_dir


def _meta_path_for_output(run_root: Path, out_rel: str) -> Path:
    _assert_metadata_dir_safe(run_root)
    b64 = base64.urlsafe_b64encode(out_rel.encode("utf-8")).decode("ascii")
    if len(b64) > 255:
        raise ValueError(f"Output path too long for flat metadata filename: {out_rel!r}")
    meta_path, _ = _check_relative_no_symlinks(
        run_root,
        f".snakemake/metadata/{b64}",
        label="metadata destination",
    )
    _assert_regular_if_exists(meta_path, "metadata file")
    return meta_path


def _read_text_regular_nofollow(path: Path, max_bytes: int = _MAX_SNAKEFILE_BYTES) -> str:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(str(path), flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"Expected regular file: {path}")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ValueError(f"File exceeds size limit ({max_bytes} bytes): {path}")
            chunks.append(chunk)
        return b"".join(chunks).decode("utf-8")
    finally:
        os.close(fd)


def _parse_string_literal(raw: str) -> tuple[str, bool]:
    try:
        tokens = [
            tok
            for tok in tokenize.generate_tokens(io.StringIO(raw).readline)
            if tok.type
            not in (
                tokenize.COMMENT,
                tokenize.NL,
                tokenize.NEWLINE,
                tokenize.ENDMARKER,
                tokenize.INDENT,
                tokenize.DEDENT,
            )
        ]
    except (tokenize.TokenError, IndentationError, SyntaxError) as exc:
        raise ValueError(f"Unsupported or malformed Snakefile literal: {raw!r}") from exc
    if not tokens:
        raise ValueError(f"Empty Snakefile literal: {raw!r}")
    has_trailing_comma = False
    if tokens[-1].type == tokenize.OP and tokens[-1].string == ",":
        has_trailing_comma = True
        tokens = tokens[:-1]
    if len(tokens) != 1 or tokens[0].type != tokenize.STRING:
        raise ValueError(f"Expected single string literal in Snakefile, got: {raw!r}")
    try:
        val = ast.literal_eval(tokens[0].string)
    except (ValueError, SyntaxError, RecursionError) as exc:
        raise ValueError(f"Malformed string literal in Snakefile: {raw!r}") from exc
    if not isinstance(val, str):
        raise ValueError(f"Expected string literal in Snakefile, got {type(val).__name__}")
    return val, has_trailing_comma


def _validate_shell_literal(rname: str, lit: str) -> None:
    if "{" in lit or "}" in lit:
        raise ValueError(
            f"Unsupported Snakemake shell formatting expression in rule {rname!r}: {lit!r}"
        )


def _parse_snakefile(text: str) -> dict[str, dict[str, Any]]:
    rules: dict[str, dict[str, Any]] = {}
    cur_name: str | None = None
    cur_sec: str | None = None
    cur_sec_indent = 0
    sec_ended_without_comma = False
    for lineno, raw_line in enumerate(text.splitlines(), 1):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" \\t"))
        m_rule = _RULE_RE.match(raw_line)
        if m_rule:
            cur_name = m_rule.group(1)
            if cur_name in rules:
                raise ValueError(f"Duplicate rule {cur_name!r} at line {lineno}")
            rules[cur_name] = {"input": [], "output": [], "shell": None}
            cur_sec = None
            cur_sec_indent = 0
            sec_ended_without_comma = False
            continue
        if cur_name is None:
            raise ValueError(f"Unexpected top-level statement at line {lineno}: {raw_line!r}")
        m_sec = _SECTION_RE.match(raw_line)
        if m_sec:
            if rules[cur_name]["shell"] is not None:
                raise ValueError(
                    f"Unexpected directive {m_sec.group(1)!r} after shell block in rule {cur_name!r} at line {lineno}"
                )
            cur_sec = m_sec.group(1)
            cur_sec_indent = indent
            sec_ended_without_comma = False
            rest = m_sec.group(2).strip()
            if rest and not rest.startswith("#"):
                lit, has_comma = _parse_string_literal(rest)
                if cur_sec == "shell":
                    if has_comma:
                        raise ValueError(f"Unexpected trailing comma in shell block of rule {cur_name!r}")
                    _validate_shell_literal(cur_name, lit)
                    rules[cur_name]["shell"] = lit
                else:
                    rules[cur_name][cur_sec].append(lit)
                    sec_ended_without_comma = not has_comma
            continue
        if cur_sec is None:
            raise ValueError(f"Unexpected line inside rule {cur_name!r} at line {lineno}: {raw_line!r}")
        if indent <= cur_sec_indent:
            raise ValueError(
                f"Insufficient indentation inside {cur_sec}: block of rule {cur_name!r} at line {lineno}: {raw_line!r}"
            )
        lit, has_comma = _parse_string_literal(stripped)
        if cur_sec == "shell":
            if has_comma:
                raise ValueError(f"Unexpected trailing comma in shell block of rule {cur_name!r}")
            if rules[cur_name]["shell"] is not None:
                raise ValueError(f"Multiple shell blocks in rule {cur_name!r}")
            _validate_shell_literal(cur_name, lit)
            rules[cur_name]["shell"] = lit
        else:
            if sec_ended_without_comma:
                raise ValueError(
                    f"Missing comma separator between string literals in rule {cur_name!r} {cur_sec} at line {lineno}"
                )
            rules[cur_name][cur_sec].append(lit)
            sec_ended_without_comma = not has_comma
    if not rules:
        raise ValueError("Snakefile contains no rules")
    for rname, spec in rules.items():
        if spec["output"] and spec["shell"] is None:
            raise ValueError(f"Rule {rname!r} declares output without a shell command")
    return rules


def _sha256_regular(path: Path) -> str:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(str(path), flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"Expected regular file for hashing: {path}")
        h = hashlib.sha256()
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            h.update(chunk)
        return h.hexdigest()
    finally:
        os.close(fd)


def _find_strict_bash() -> str:
    for candidate in ("/opt/homebrew/bin/bash", "/usr/local/bin/bash", "/bin/bash"):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    found = shutil.which("bash")
    if found:
        return found
    raise ValueError("bash executable not found for Snakemake strict shell execution")


def _validate_cores_value(val: str, flag: str) -> None:
    if val == "all":
        return
    if val.isascii() and val.isdigit() and int(val) >= 1:
        return
    raise ValueError(f"Invalid value {val!r} for {flag} (expected positive integer or 'all')")


def _parse_argv(argv: list[str]) -> tuple[str | None, str | None, list[str], bool, bool]:
    snakefile: str | None = None
    directory: str | None = None
    targets: list[str] = []
    dry_run = False
    show_version = False
    has_cores = False
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok == "--":
            targets.extend(argv[i + 1 :])
            break
        if tok in ("--version", "-v"):
            show_version = True
        elif tok in ("-n", "--dry-run"):
            dry_run = True
        elif tok in ("-s", "--snakefile"):
            i += 1
            if i >= len(argv) or not argv[i]:
                raise ValueError(f"Missing argument for {tok}")
            snakefile = argv[i]
        elif tok.startswith("--snakefile="):
            val = tok.split("=", 1)[1]
            if not val:
                raise ValueError("Empty value for --snakefile=")
            snakefile = val
        elif tok in ("-d", "--directory"):
            i += 1
            if i >= len(argv) or not argv[i]:
                raise ValueError(f"Missing argument for {tok}")
            directory = argv[i]
        elif tok.startswith("--directory="):
            val = tok.split("=", 1)[1]
            if not val:
                raise ValueError("Empty value for --directory=")
            directory = val
        elif tok in ("-c", "-j", "--cores", "--jobs"):
            i += 1
            if i >= len(argv):
                raise ValueError(f"Missing argument for {tok}")
            _validate_cores_value(argv[i], tok)
            has_cores = True
        elif tok.startswith("--cores="):
            _validate_cores_value(tok.split("=", 1)[1], "--cores")
            has_cores = True
        elif tok.startswith("--jobs="):
            _validate_cores_value(tok.split("=", 1)[1], "--jobs")
            has_cores = True
        elif tok.startswith(("-c", "-j")) and len(tok) > 2:
            _validate_cores_value(tok[2:], tok[:2])
            has_cores = True
        elif tok in ("--forceall", "-F", "--quiet", "-q"):
            pass
        elif tok.startswith("-"):
            raise ValueError(f"Unsupported snakemake shim flag: {tok}")
        else:
            targets.append(tok)
        i += 1
    if show_version and (len(argv) != 1):
        raise ValueError("--version/-v cannot be combined with other arguments")
    if not show_version and not dry_run and not has_cores:
        raise ValueError("Missing required --cores / --jobs option for Snakemake execution")
    return snakefile, directory, targets, dry_run, show_version


def main(argv: list[str]) -> int:
    try:
        sf_arg, dir_arg, targets, dry_run, show_version = _parse_argv(argv)
    except ValueError as exc:
        sys.stderr.write(f"snakemake-shim: {exc}\\n")
        return 2

    if show_version:
        print("9.0.0-canary-shim")
        return 0

    launch_cwd = Path.cwd().resolve()
    try:
        if dir_arg is not None:
            run_root, _ = _check_relative_no_symlinks(
                launch_cwd, dir_arg, label="--directory", allow_dot=True
            )
            if not os.path.lexists(run_root):
                raise ValueError(f"Directory not found: {run_root}")
            dir_st = run_root.lstat()
            if stat.S_ISLNK(dir_st.st_mode) or not stat.S_ISDIR(dir_st.st_mode):
                raise ValueError(f"Invalid --directory target: {run_root}")
        else:
            run_root = launch_cwd

        sf_path, _ = _check_relative_no_symlinks(
            launch_cwd, sf_arg or "Snakefile", label="Snakefile", allow_dot=False
        )
        sf_text = _read_text_regular_nofollow(sf_path)
        rules = _parse_snakefile(sf_text)
        bash_exe = _find_strict_bash()
    except (OSError, ValueError) as exc:
        sys.stderr.write(f"snakemake-shim: {exc}\\n")
        return 1

    # Preflight EVERY rule path and .snakemake/metadata containment BEFORE touching disk.
    producer_of: dict[str, str] = {}
    norm_rules: dict[str, dict[str, Any]] = {}
    try:
        _assert_metadata_dir_safe(run_root)
        for rname, spec in rules.items():
            ins: list[tuple[Path, str]] = []
            seen_in: set[str] = set()
            for raw_in in spec["input"]:
                in_p, in_rel = _check_contained_path(run_root, raw_in)
                if in_rel not in seen_in:
                    seen_in.add(in_rel)
                    ins.append((in_p, in_rel))
            outs: list[tuple[Path, str]] = []
            for raw_out in spec["output"]:
                out_p, out_rel = _check_contained_path(run_root, raw_out)
                _assert_regular_if_exists(out_p, "output")
                _meta_path_for_output(run_root, out_rel)
                if out_rel in seen_in:
                    raise ValueError(f"Rule {rname!r} output aliases its own input: {out_rel}")
                if out_rel in producer_of:
                    raise ValueError(
                        f"Duplicate producer for output {out_rel}: {producer_of[out_rel]}, {rname}"
                    )
                producer_of[out_rel] = rname
                outs.append((out_p, out_rel))
            norm_rules[rname] = {"input": ins, "output": outs, "shell": spec["shell"]}
    except (OSError, ValueError) as exc:
        sys.stderr.write(f"snakemake-shim: {exc}\\n")
        return 1

    # Determine requested rules / output targets (default: first declared rule, matching Snakemake).
    requested_rules: list[str] = []
    if targets:
        for t in targets:
            if t in norm_rules:
                requested_rules.append(t)
            else:
                try:
                    _, t_rel = _check_contained_path(run_root, t)
                except ValueError as exc:
                    sys.stderr.write(f"snakemake-shim: {exc}\\n")
                    return 1
                if t_rel not in producer_of:
                    sys.stderr.write(f"snakemake-shim: unknown target {t!r}\\n")
                    return 1
                requested_rules.append(producer_of[t_rel])
    else:
        requested_rules.append(next(iter(norm_rules)))

    # Topological sort with cycle detection; record ALL reachable rules (including aggregate rules).
    order: list[str] = []
    reachable: list[str] = []
    state: dict[str, int] = {}

    def visit(rname: str) -> None:
        st = state.get(rname, 0)
        if st == 1:
            raise ValueError(f"Dependency cycle involving rule {rname!r}")
        if st == 2:
            return
        state[rname] = 1
        for _, in_rel in norm_rules[rname]["input"]:
            dep_rule = producer_of.get(in_rel)
            if dep_rule is not None:
                visit(dep_rule)
        state[rname] = 2
        reachable.append(rname)
        if norm_rules[rname]["shell"] is not None:
            order.append(rname)

    try:
        for req in requested_rules:
            visit(req)
        # Validate unproduced prerequisites of EVERY reachable rule (including shell-less aggregate rules)
        # BEFORE unlinking any output or running any command.
        for rname in reachable:
            for in_p, in_rel in norm_rules[rname]["input"]:
                if in_rel in producer_of:
                    continue
                _check_contained_path(run_root, in_rel)
                if not os.path.lexists(in_p):
                    raise ValueError(f"Missing input {in_rel} for rule {rname}")
                st = in_p.lstat()
                if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                    raise ValueError(f"Expected regular non-symlink input {in_rel} for rule {rname}")
    except (OSError, ValueError) as exc:
        sys.stderr.write(f"snakemake-shim: {exc}\\n")
        return 1

    if dry_run:
        return 0

    # Execute rules in topological order and emit real Snakemake 9 metadata records.
    try:
        meta_root = _assert_metadata_dir_safe(run_root)
        meta_root.mkdir(parents=True, exist_ok=True)
    except (OSError, ValueError) as exc:
        sys.stderr.write(f"snakemake-shim: {exc}\\n")
        return 1

    for rname in order:
        spec = norm_rules[rname]
        # Preflight inputs, outputs, filesystem aliases, and metadata destinations BEFORE unlinking anything.
        input_checksums: dict[str, str] = {}
        in_rels: list[str] = []
        input_inodes: dict[tuple[int, int], str] = {}
        seen_out_inodes: dict[tuple[int, int], str] = {}
        rule_meta_paths: list[tuple[Path, str, Path]] = []
        try:
            _assert_metadata_dir_safe(run_root)
            for in_p, in_rel in spec["input"]:
                _check_contained_path(run_root, in_rel)
                if not os.path.lexists(in_p):
                    raise ValueError(f"Missing input {in_rel} for rule {rname}")
                in_st = in_p.lstat()
                if stat.S_ISLNK(in_st.st_mode) or not stat.S_ISREG(in_st.st_mode):
                    raise ValueError(f"Expected regular non-symlink input {in_rel} for rule {rname}")
                input_inodes[(in_st.st_dev, in_st.st_ino)] = in_rel
                input_checksums[in_rel] = f"sha256:{_sha256_regular(in_p)}"
                in_rels.append(in_rel)
            for out_p, out_rel in spec["output"]:
                _check_contained_path(run_root, out_rel)
                _assert_regular_if_exists(out_p, "output")
                if os.path.lexists(out_p):
                    out_st = out_p.lstat()
                    out_key = (out_st.st_dev, out_st.st_ino)
                    if out_key in input_inodes:
                        raise ValueError(
                            f"Rule {rname!r} output {out_rel!r} aliases input {input_inodes[out_key]!r}"
                        )
                    if out_key in seen_out_inodes:
                        raise ValueError(
                            f"Rule {rname!r} output {out_rel!r} aliases output {seen_out_inodes[out_key]!r}"
                        )
                    seen_out_inodes[out_key] = out_rel
                meta_p = _meta_path_for_output(run_root, out_rel)
                rule_meta_paths.append((out_p, out_rel, meta_p))
        except (OSError, ValueError) as exc:
            sys.stderr.write(f"snakemake-shim: {exc}\\n")
            return 1

        # Remove stale declared outputs and stale metadata, then ensure output parent dirs exist
        # (matching real Snakemake behavior) before running the rule.
        try:
            for out_p, out_rel, meta_p in rule_meta_paths:
                if os.path.lexists(out_p):
                    out_p.unlink()
                if os.path.lexists(meta_p):
                    meta_p.unlink()
                out_parent = out_p.parent
                if out_parent != run_root:
                    _check_contained_path(run_root, out_parent.relative_to(run_root).as_posix())
                    if os.path.lexists(out_parent):
                        pst = out_parent.lstat()
                        if stat.S_ISLNK(pst.st_mode) or not stat.S_ISDIR(pst.st_mode):
                            raise ValueError(f"Output parent is not a regular directory: {out_parent}")
                    out_parent.mkdir(parents=True, exist_ok=True)
        except (OSError, ValueError) as exc:
            sys.stderr.write(f"snakemake-shim: {exc}\\n")
            return 1

        starttime = time.time()
        shell_cmd = str(spec["shell"])
        proc = subprocess.run(
            [bash_exe, "-euo", "pipefail", "-c", shell_cmd],
            cwd=str(run_root),
            check=False,
        )
        if proc.returncode != 0:
            sys.stderr.write(f"snakemake-shim: rule {rname} failed with exit code {proc.returncode}\\n")
            return proc.returncode

        # Validate EVERY rule output and metadata destination BEFORE publishing ANY completion metadata.
        out_rels = sorted(out_rel for _, out_rel in spec["output"])
        job_hash_hex = hashlib.sha256(
            json.dumps(
                {"rule": rname, "input": sorted(in_rels), "output": out_rels, "shell": shell_cmd},
                sort_keys=True,
            ).encode("utf-8")
        ).hexdigest()[:12]
        job_hash = int(job_hash_hex, 16)

        pending_writes: list[tuple[Path, str]] = []
        try:
            _assert_metadata_dir_safe(run_root)
            for out_p, out_rel in spec["output"]:
                _check_contained_path(run_root, out_rel)
                if not os.path.lexists(out_p):
                    raise ValueError(f"Rule {rname} did not produce declared output {out_rel}")
                st = out_p.lstat()
                if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                    raise ValueError(f"Rule {rname} produced non-regular output {out_rel}")
                meta_p = _meta_path_for_output(run_root, out_rel)
                record = {
                    "rule": rname,
                    "input": sorted(in_rels),
                    "log": [],
                    "params": [],
                    "shellcmd": shell_cmd,
                    "code": shell_cmd,
                    "record_format_version": 6,
                    "conda_env": None,
                    "container_img_url": None,
                    "software_stack_hash": "d41d8cd98f00b204e9800998ecf8427e",
                    "job_hash": job_hash,
                    "starttime": starttime,
                    "endtime": st.st_mtime,
                    "incomplete": False,
                    "external_jobid": None,
                    "input_checksums": input_checksums,
                }
                pending_writes.append((meta_p, json.dumps(record, indent=2) + "\\n"))
        except (OSError, ValueError) as exc:
            sys.stderr.write(f"snakemake-shim: {exc}\\n")
            return 1

        written_meta: list[Path] = []
        try:
            for meta_p, payload in pending_writes:
                _assert_metadata_dir_safe(run_root)
                _atomic_write_text(meta_p, payload)
                written_meta.append(meta_p)
        except (OSError, ValueError) as exc:
            for stale_meta in written_meta:
                try:
                    stale_meta.unlink()
                except OSError:
                    pass
            sys.stderr.write(f"snakemake-shim: {exc}\\n")
            return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
'''


def make_snakemake_shim(shim_bin: Path, *, python_exe: str | None = None) -> Path:
    """Install the hardened offline Snakemake 9 shim executable into ``shim_bin / 'snakemake'``.

    Refuses symlinked ``shim_bin`` or pre-existing shim targets and pins the
    interpreter via a ``/bin/sh`` wrapper matching ``canary_repo.make_dvc_shim``.
    """
    raw_bin = Path(shim_bin).expanduser()
    if raw_bin.is_symlink():
        raise ValueError(f"Refusing to install snakemake shim in symlink directory: {raw_bin}")
    if raw_bin.exists() and not raw_bin.is_dir():
        raise ValueError(f"Refusing to install snakemake shim at non-directory path: {raw_bin}")
    raw_bin.mkdir(parents=True, exist_ok=True)
    resolved_bin = raw_bin.resolve()

    shim_py = resolved_bin / "_snakemake_shim.py"
    shim_path = resolved_bin / "snakemake"
    for p in (shim_py, shim_path):
        if p.is_symlink() or p.exists():
            raise ValueError(f"Refusing to overwrite existing snakemake shim path: {p}")

    canary_repo._write_exclusive_file(shim_py, _SNAKEMAKE_SHIM_SOURCE, mode=0o644)
    exe = python_exe or sys.executable
    canary_repo._write_exclusive_file(
        shim_path,
        f"#!/bin/sh\nexec {shlex.quote(exe)} {shlex.quote(str(shim_py))} \"$@\"\n",
        mode=0o755,
    )
    return shim_path


def _preflight_plugin_root(plugin_root: Path) -> None:
    if not plugin_root.is_dir() or not mh.is_mycelium_plugin_root(plugin_root):
        raise ValueError(f"Invalid Mycelium plugin root: {plugin_root}")
    for rel in (
        "skills/core/scripts/init_repo.py",
        "skills/core/scripts/setup_workflow.py",
        "skills/core/scripts/register_value.py",
        "skills/core/scripts/record_access.R",
        "skills/core/scripts/mycelium_helper.py",
    ):
        cur = plugin_root
        parts = Path(rel).parts
        for idx, part in enumerate(parts):
            cur = cur / part
            if os.path.islink(cur):
                raise ValueError(f"Plugin root {plugin_root} has symlink component for {rel}: {cur}")
            if idx < len(parts) - 1:
                if not cur.is_dir():
                    raise ValueError(f"Plugin root {plugin_root} is missing directory {cur}")
            else:
                if not os.path.lexists(cur) or not stat.S_ISREG(cur.lstat().st_mode):
                    raise ValueError(f"Plugin root {plugin_root} is missing required regular file {rel}")


def _run_checked(argv: list[str], *, cwd: Path | None = None, env: dict[str, str], step: str) -> None:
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
        raise RuntimeError(f"snakemake_r_canary setup step {step!r} failed (rc={proc.returncode}): {detail}")


def _prune_python_bytecode(root: Path) -> None:
    """Remove any copied Python bytecode caches so generated repos never track host .pyc paths."""
    for dirpath, dirnames, filenames in os.walk(root, topdown=False, followlinks=False):
        dp = Path(dirpath)
        for fname in filenames:
            if fname.endswith((".pyc", ".pyo", ".pyd")):
                p = dp / fname
                if not p.is_symlink():
                    p.unlink()
        if dp.name == "__pycache__" and not dp.is_symlink():
            shutil.rmtree(dp, ignore_errors=True)


def _snapshot_staged_tree(entry: Path) -> tuple[list[tuple[Path, tuple[int, int]]], list[Path]]:
    """Record exact (rel_path, (dev, ino)) of staged non-dir entries and staged dirs (bottom-up)."""
    files: list[tuple[Path, tuple[int, int]]] = []
    dirs: list[Path] = []
    st = entry.lstat()
    if stat.S_ISDIR(st.st_mode):
        for dirpath, _dirnames, filenames in os.walk(entry, topdown=False, followlinks=False):
            dp = Path(dirpath)
            rel_dp = dp.relative_to(entry)
            for fname in filenames:
                fp = dp / fname
                try:
                    fst = fp.lstat()
                except FileNotFoundError:
                    continue
                files.append((rel_dp / fname, (fst.st_dev, fst.st_ino)))
            dirs.append(rel_dp)
    else:
        files.append((Path("."), (st.st_dev, st.st_ino)))
    return files, dirs


def _publish_staged_into_existing_dir(stage_dir: Path, raw_target: Path, target: Path) -> None:
    """Publish staged entries into an existing empty directory while preserving its inode, mode,
    and any concurrent files added by another process if rollback is triggered."""
    if raw_target.is_symlink():
        raise ValueError(f"Target became a symlink during setup: {raw_target}")
    if not target.is_dir():
        raise ValueError(f"Target directory disappeared during setup: {target}")
    if any(target.iterdir()):
        raise ValueError(f"Target directory became non-empty during setup: {target}")

    entries = sorted(stage_dir.iterdir(), key=lambda p: p.name)
    snapshots = {entry.name: _snapshot_staged_tree(entry) for entry in entries}
    moved: list[tuple[Path, list[tuple[Path, tuple[int, int]]], list[Path]]] = []
    try:
        for entry in entries:
            dest = target / entry.name
            if os.path.lexists(dest):
                raise ValueError(f"Concurrent path appeared in target directory during setup: {dest}")
            os.rename(entry, dest)
            files, dirs = snapshots[entry.name]
            moved.append((dest, files, dirs))
    except BaseException:
        # Roll back ONLY files still proven by (dev, ino) to belong to this setup and empty dirs,
        # never recursively deleting concurrent additions written by another process.
        for dest, files, dirs in reversed(moved):
            for rel_f, expected_key in files:
                fp = dest if rel_f == Path(".") else (dest / rel_f)
                try:
                    if os.path.lexists(fp):
                        fst = fp.lstat()
                        if (fst.st_dev, fst.st_ino) == expected_key:
                            fp.unlink()
                except OSError:
                    pass
            for rel_d in dirs:
                dp = dest if rel_d == Path(".") else (dest / rel_d)
                try:
                    if os.path.lexists(dp) and not dp.is_symlink() and dp.is_dir():
                        dp.rmdir()
                except OSError:
                    pass
        raise
    stage_dir.rmdir()


def create_snakemake_r_canary_repo(
    target_dir: Path,
    *,
    plugin_root: Path | None = None,
    with_git_commit: bool = True,
) -> Path:
    """Create a disposable initialized R + Snakemake Mycelium canary repository."""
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
    _preflight_plugin_root(resolved_plugin)
    plugin_scripts = resolved_plugin / "skills" / "core" / "scripts"
    target.parent.mkdir(parents=True, exist_ok=True)
    stage_dir = Path(tempfile.mkdtemp(prefix=".mycelium-canary-r-stage-", dir=str(target.parent))).resolve()

    try:
        with tempfile.TemporaryDirectory(prefix="mycelium-canary-r-home-") as tmp_home:
            git_env = canary_repo._isolated_git_env(Path(tmp_home).resolve())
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
                ("maintenance.auto", "false"),
                ("gc.auto", "0"),
            ):
                _run_checked(["git", "-C", str(stage_dir), "config", key, val], env=git_env, step=f"git config {key}")

            _run_checked(
                [sys.executable, str(plugin_scripts / "init_repo.py"), "--target-dir", str(stage_dir)],
                env=git_env,
                step="init_repo",
            )
            (stage_dir / ".mycelium" / "plugin-root").write_text(f"{resolved_plugin}\n", encoding="utf-8")

            root_ig = stage_dir / ".gitignore"
            existing_ig = root_ig.read_text(encoding="utf-8") if root_ig.is_file() else ""
            existing_lines = set(existing_ig.splitlines())
            additions = [
                pat
                for pat in (".claude/settings.local.json", ".snakemake/", "__pycache__/", "*.py[cod]")
                if pat not in existing_lines
            ]
            if additions:
                sep = "" if not existing_ig or existing_ig.endswith("\n") else "\n"
                root_ig.write_text(existing_ig + sep + "\n".join(additions) + "\n", encoding="utf-8")

            _run_checked(
                [
                    sys.executable,
                    str(plugin_scripts / "setup_workflow.py"),
                    "--target-dir",
                    str(stage_dir),
                    "choose",
                    "snakemake",
                ],
                env=git_env,
                step="setup_workflow choose snakemake",
            )

            # Seed living knowledge and claim ledger.
            (stage_dir / ".living" / "learnings.md").write_text(_SEED_LEARNINGS, encoding="utf-8")
            (stage_dir / ".living" / "claims.json").write_text(
                json.dumps(_claims_json(), indent=2) + "\n", encoding="utf-8"
            )

            # Synthetic 60-cell dataset + grounded metadata sidecar.
            raw_csv = stage_dir / "data" / "raw" / "synthetic_cohort_r.csv"
            raw_csv.parent.mkdir(parents=True, exist_ok=True)
            raw_csv.write_text(_synthetic_cohort_r_csv(), encoding="utf-8")
            src_json = stage_dir / "data" / "metadata" / "synthetic_cohort_r" / "source.json"
            src_json.parent.mkdir(parents=True, exist_ok=True)
            src_json.write_text(json.dumps(_SOURCE_JSON, indent=2) + "\n", encoding="utf-8")

            # Vendor the candidate's actual registration helpers into analysis/_lib/ (declared in Snakefile).
            lib_dir = stage_dir / "analysis" / "_lib"
            lib_dir.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(plugin_scripts / "record_access.R", lib_dir / "record_access.R")
            shutil.copyfile(plugin_scripts / "register_value.py", lib_dir / "register_value.py")

            # Root Snakefile + base-R analysis directory.
            (stage_dir / "Snakefile").write_text(_SNAKEFILE, encoding="utf-8")
            analysis = stage_dir / "analysis" / "canary_r"
            (analysis / "scripts").mkdir(parents=True, exist_ok=True)
            (analysis / "outputs").mkdir(parents=True, exist_ok=True)
            (analysis / "outputs" / ".gitignore").write_text(
                "/*.lock\n"
                "/qc_clean.csv\n"
                "/train.csv\n"
                "/test.csv\n"
                "/qc_summary.json\n"
                "/fit_summary.json\n"
                "/numbers.json\n"
                "/access.json\n"
                "/postcheck.csv\n",
                encoding="utf-8",
            )
            (analysis / "params.yaml").write_text(_PARAMS_YAML, encoding="utf-8")
            (analysis / "README.md").write_text(
                "# R + Snakemake Canary Analysis\n\n"
                "60-cell base-R OLS benchmark orchestrated by a two-rule Snakefile.\n",
                encoding="utf-8",
            )
            (analysis / "REPORT.md").write_text(_REPORT_MD, encoding="utf-8")
            (analysis / "scripts" / "01_qc.R").write_text(_SCRIPT_01_QC_R, encoding="utf-8")
            (analysis / "scripts" / "02_fit.R").write_text(_SCRIPT_02_FIT_R, encoding="utf-8")
            (analysis / "scripts" / "03_postcheck.R").write_text(_SCRIPT_03_POSTCHECK_R, encoding="utf-8")
            (analysis / "scripts" / "test_canary_r_checks.py").write_text(_SCRIPT_TEST_CHECKS, encoding="utf-8")

            _prune_python_bytecode(stage_dir)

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
                        "-c",
                        "maintenance.auto=false",
                        "-c",
                        "gc.auto=0",
                        "commit",
                        "-q",
                        "-m",
                        "init R + Snakemake canary repo",
                    ],
                    env=git_env,
                    step="git commit",
                )

            if existed_before:
                _publish_staged_into_existing_dir(stage_dir, raw_target, target)
            else:
                if os.path.lexists(target):
                    raise ValueError(f"Target path appeared during setup: {target}")
                try:
                    os.rename(stage_dir, target)
                except OSError as exc:
                    raise ValueError(f"Failed to publish canary repo to {target}: {exc}") from exc
    except BaseException:
        if os.path.lexists(stage_dir):
            shutil.rmtree(stage_dir, ignore_errors=True)
        raise

    return target


def canary_r_prompt(repo_dir: Path) -> str:
    """Return a ready-to-paste real-host BioLean smoke prompt for the R + Snakemake canary."""
    resolved_repo = Path(repo_dir).resolve()
    cache_dir_q = shlex.quote(str(resolved_repo / ".snakemake" / "cache"))
    return (
        f"You are running a full Mycelium + BioLean R/Snakemake smoke test in `{resolved_repo}`.\n"
        "Use `python3 .mycelium/helper.py <helper>` for all Mycelium CLI helpers.\n"
        "Turn 1 (execute workflow, checks, sealed review, and flush lineage on Stop):\n"
        f"1. Run `XDG_CACHE_HOME={cache_dir_q} snakemake --cores 1` as an isolated single command "
        "(using the literal cache path avoids sandbox cache errors and keeps call isolation clean), "
        "then run `python3 .mycelium/helper.py export_declared_steps --root . snakemake`.\n"
        "2. Verify `check_md_report analysis/canary_r/REPORT.md --check-sources`, "
        "`dataset_source_check check --repo . --strict analysis/canary_r/REPORT.md`, and "
        "`claim_ledger sync-declared-deps --write` -> `run-checks --write` -> "
        "`verify --provenance-mode advisory --check-mode required` (strict provenance requires "
        "the Stop hook to flush the session lineage manifest for Snakemake's `at-export` outputs).\n"
        "3. Run `claim_ledger plan-review --analysis-dir analysis/canary_r --write`, write a clean "
        "review + sidecar and seal it with `validate_review_report --seal-sidecar <review-path>`, "
        "then run `Rscript --vanilla analysis/canary_r/scripts/03_postcheck.R`.\n"
        "4. Record a brief learning via `python3 .mycelium/helper.py record_living_entry`, update "
        "`LOG_REGISTRY.md` via `upsert_registry_row`, write the five-section handoff, and finish Turn 1.\n"
        "Turn 2 / post-Stop check (once Stop has flushed `.living/log/data-lineage/`):\n"
        "5. Run `claim_ledger verify --provenance-mode strict --check-mode required`, "
        "`claim_ledger ingest-review --require-sidecar --full --clear C1 --write <review-path>`, "
        "and `claim_ledger gate-crystallize C1`."
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Create a tiny self-contained R + Snakemake Mycelium canary repository."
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
        help="Print a ready-to-paste real-host BioLean smoke prompt after creating the repo.",
    )
    args = parser.parse_args(argv)
    try:
        repo = create_snakemake_r_canary_repo(args.target_dir, plugin_root=args.plugin_root)
    except (ValueError, RuntimeError) as exc:
        sys.stderr.write(f"snakemake_r_canary: {exc}\n")
        return 2
    print(f"Created Mycelium R + Snakemake canary repository: {repo}")
    if args.print_prompt:
        print()
        print("--- Canary Prompt (snakemake-r) ---")
        print(canary_r_prompt(repo))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
