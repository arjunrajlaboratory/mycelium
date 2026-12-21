#!/usr/bin/env python3
"""Create a self-contained disposable R + Snakemake Mycelium canary repository.

Builds a minimal, realistic, sub-2-second scientific repository exercising the
entire R + Snakemake + BioLean + Mycelium lifecycle with ZERO CRAN package
dependencies (pure base R ``read.csv``, ``write.csv``, ``lm()``) and Mycelium's
real bundled ``skills/core/scripts/record_access.R`` OS-pipe bridge:

- Real Git repo initialized via ``init_repo.py`` and ``setup_workflow.py choose snakemake``
- Deterministic 60-cell cohort (``data/raw/synthetic_cohort_r.csv``) with
  grounded citation metadata (``data/metadata/synthetic_cohort_r/source.json``,
  ``GSE999002``)
- Two-rule root ``Snakefile`` (``canary_r_qc`` -> ``canary_r_fit`` + ``rule all``)
  executing pure base-R scripts:
  1. ``analysis/canary_r/scripts/01_qc.R`` (40/20 deterministic train/test split)
  2. ``analysis/canary_r/scripts/02_fit.R`` (``lm(value ~ arm + batch)`` on held-out
     test cells, real ``record_access.R`` -> ``register_value.py`` ``access.json``
     fingerprints + disjointness attestation, and canonical ``numbers.json``)
- Standalone base-R post-check script (``analysis/canary_r/scripts/03_postcheck.R``)
  for direct ``Rscript`` lineage tracking and post-note work ordering
- Stdlib ``unittest`` check script (``analysis/canary_r/scripts/test_canary_r_checks.py``)
- Markdown report (``analysis/canary_r/REPORT.md``) with ``val:``, ``param:``,
  ``cite:``, and ``claim:C1`` spans
- Hardened offline Snakemake 9 shim (``make_snakemake_shim``) that executes
  declarative ``Snakefile`` rules in topological order and writes real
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
import shutil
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

    Identical batch-confounded statistical design to ``canary_repo.py``:
    true treated shift = +1.50, Batch B2 shift = +0.80, centered noise so
    held-out OLS ``lm(value ~ arm + batch)`` recovers ``effect_size = 1.50``,
    ``batch_effect = 0.80``, ``df = 17``, ``p_value ~= 7.64e-23`` while the
    unadjusted crude test difference is biased by > +0.30.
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
        "Rscript analysis/canary_r/scripts/01_qc.R"


rule canary_r_fit:
    input:
        "analysis/canary_r/outputs/qc_clean.csv",
        "analysis/canary_r/outputs/train.csv",
        "analysis/canary_r/outputs/test.csv",
        "analysis/canary_r/outputs/qc_summary.json",
        "analysis/canary_r/scripts/02_fit.R",
        "analysis/canary_r/params.yaml",
    output:
        "analysis/canary_r/outputs/fit_summary.json",
        "analysis/canary_r/outputs/numbers.json",
        "analysis/canary_r/outputs/access.json",
    shell:
        "Rscript analysis/canary_r/scripts/02_fit.R"
"""

_SCRIPT_01_QC_R = """\
#!/usr/bin/env Rscript
# Stage 1 (base R): QC validation and strictly disjoint 40/20 train/test split.

raw_path <- file.path("data", "raw", "synthetic_cohort_r.csv")
out_dir <- file.path("analysis", "canary_r", "outputs")
dir.create(out_dir, recursive = TRUE, showWarnings = FALSE)

df <- read.csv(raw_path, stringsAsFactors = FALSE)
stopifnot(nrow(df) == 60L)
stopifnot(!anyDuplicated(df$cell_id))

train_df <- df[df$split == "train", , drop = FALSE]
test_df <- df[df$split == "test", , drop = FALSE]
stopifnot(nrow(train_df) == 40L, nrow(test_df) == 20L)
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
    '  "n_raw": %d,\\n',
    '  "n_cells": %d,\\n',
    '  "n_train": %d,\\n',
    '  "n_test": %d,\\n',
    '  "train_ids": %s,\\n',
    '  "test_ids": %s\\n',
    "}"
  ),
  nrow(df),
  nrow(df),
  nrow(train_df),
  nrow(test_df),
  json_array(train_df$cell_id),
  json_array(test_df$cell_id)
)
writeLines(qc_json, file.path(out_dir, "qc_summary.json"))
"""

_SCRIPT_02_FIT_R = """\
#!/usr/bin/env Rscript
# Stage 2 (base R): batch-adjusted held-out OLS + real record_access.R + register_value.

out_dir <- file.path("analysis", "canary_r", "outputs")
qc_df <- read.csv(file.path(out_dir, "qc_clean.csv"), stringsAsFactors = FALSE)
train_df <- read.csv(file.path(out_dir, "train.csv"), stringsAsFactors = FALSE)
test_df <- read.csv(file.path(out_dir, "test.csv"), stringsAsFactors = FALSE)

test_df$arm <- factor(test_df$arm, levels = c("control", "treated"))
test_df$batch <- factor(test_df$batch, levels = c("B1", "B2"))

fit <- lm(value ~ arm + batch, data = test_df)
coefs <- summary(fit)$coefficients
effect_size <- unname(coefs["armtreated", "Estimate"])
effect_se <- unname(coefs["armtreated", "Std. Error"])
p_value <- unname(coefs["armtreated", "Pr(>|t|)"])
batch_effect <- unname(coefs["batchB2", "Estimate"])
df_resid <- as.integer(fit$df.residual)
crude_diff <- mean(test_df$value[test_df$arm == "treated"]) - mean(test_df$value[test_df$arm == "control"])
alpha <- 0.05
significant <- is.finite(p_value) && (p_value < alpha)

summary_path <- file.path(out_dir, "fit_summary.json")
fit_json <- sprintf(
  paste0(
    "{\\n",
    '  "model_spec": "lm(value ~ arm + batch)",\\n',
    '  "n_cells": %d,\\n',
    '  "n_train": %d,\\n',
    '  "n_test": %d,\\n',
    '  "df": %d,\\n',
    '  "alpha": %.2f,\\n',
    '  "effect_size": %.6f,\\n',
    '  "se": %.6f,\\n',
    '  "batch_effect": %.6f,\\n',
    '  "crude_test_diff": %.6f,\\n',
    '  "p_value": %.12e,\\n',
    '  "significant": %s\\n',
    "}"
  ),
  nrow(qc_df),
  nrow(train_df),
  nrow(test_df),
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

# Resolve bundled Mycelium scripts from .mycelium/plugin-root and exercise REAL record_access.R.
plugin_root <- trimws(readLines(file.path(".mycelium", "plugin-root"), warn = FALSE)[1])
source(file.path(plugin_root, "skills", "core", "scripts", "record_access.R"))

record_ids("qc_cells", as.character(qc_df$cell_id), axis = "row", role = "used",
           source = file.path(out_dir, "qc_clean.csv"), namespace = "canary_r")
record_ids("cohort_cells", as.character(qc_df$cell_id), axis = "row", role = "read",
           source = file.path(out_dir, "qc_clean.csv"), namespace = "canary_r")
record_ids("train_cells", as.character(train_df$cell_id), axis = "row", role = "used",
           source = file.path(out_dir, "train.csv"), namespace = "canary_r")
record_ids("test_cells", as.character(test_df$cell_id), axis = "row", role = "used",
           source = file.path(out_dir, "test.csv"), namespace = "canary_r")
record_ids("fit_cells", as.character(test_df$cell_id), axis = "row", role = "used",
           source = file.path(out_dir, "test.csv"), namespace = "canary_r")
record_disjoint("train_cells", as.character(train_df$cell_id),
                "test_cells", as.character(test_df$cell_id),
                axis = "row", namespace = "canary_r")

# Register canonical scalar values into outputs/numbers.json via Mycelium's register_value.py.
py_bin <- Sys.getenv("MYCELIUM_PYTHON", "python3")
py_code <- paste(
  "import json, sys",
  "from pathlib import Path",
  "plugin_root = Path(sys.argv[1])",
  "summary_path = Path(sys.argv[2]).resolve()",
  "sys.path.insert(0, str(plugin_root / 'skills' / 'core' / 'scripts'))",
  "import register_value as rv",
  "doc = json.loads(summary_path.read_text(encoding='utf-8'))",
  "for key in ('n_cells', 'n_test', 'effect_size', 'batch_effect'):",
  "    rv.register_value(key, doc[key], namespace='canary_r', provenance='scripts/02_fit.R', source=rv.snapshot_source(summary_path, locator={'key': key}))",
  sep = "\\n"
)
old_wd <- getwd()
setwd(file.path("analysis", "canary_r"))
on.exit(setwd(old_wd), add = TRUE)
rc <- system2(py_bin, c("-c", shQuote(py_code), shQuote(plugin_root), shQuote(file.path("outputs", "fit_summary.json"))))
if (!identical(as.integer(rc), 0L)) {
  stop(sprintf("register_value call failed with exit status %s", rc), call. = FALSE)
}
"""

_SCRIPT_03_POSTCHECK_R = """\
#!/usr/bin/env Rscript
# Standalone base-R post-check script exercising direct Rscript read.csv/write.csv
# static lineage detection, io_observer hashing, and post-note Stop ordering.

test_df <- read.csv("analysis/canary_r/outputs/test.csv", stringsAsFactors = FALSE)
stopifnot(nrow(test_df) == 20L)
test_df$arm <- factor(test_df$arm, levels = c("control", "treated"))
test_df$batch <- factor(test_df$batch, levels = c("B1", "B2"))
fit <- lm(value ~ arm + batch, data = test_df)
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
import unittest
from pathlib import Path

OUT_DIR = Path(__file__).resolve().parent.parent / "outputs"


class TestCanaryRChecks(unittest.TestCase):
    def test_canary_r_effect_and_split_invariants(self) -> None:
        summary = json.loads((OUT_DIR / "fit_summary.json").read_text(encoding="utf-8"))
        qc = json.loads((OUT_DIR / "qc_summary.json").read_text(encoding="utf-8"))
        self.assertEqual(summary["n_cells"], 60)
        self.assertEqual(summary["n_train"], 40)
        self.assertEqual(summary["n_test"], 20)
        self.assertEqual(summary["df"], 17)
        self.assertLess(abs(summary["effect_size"] - 1.5), 1e-4)
        self.assertLess(abs(summary["batch_effect"] - 0.8), 1e-4)
        self.assertGreater(abs(summary["crude_test_diff"] - summary["effect_size"]), 0.2)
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
                        "analysis/canary_r/scripts/01_qc.R",
                        "analysis/canary_r/scripts/02_fit.R",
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
from a ``Snakefile``, verifies lexical non-symlink containment of all inputs,
outputs, and metadata paths before execution, executes rules in topological order,
removes stale declared outputs before running each rule, and atomically writes
Snakemake 9 ``.snakemake/metadata/<urlsafe_b64(rel_path)>`` JSON records consumed
by ``export_declared_steps.py snakemake``.
"""
from __future__ import annotations

import ast
import base64
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

_RULE_RE = re.compile(r"^rule\\s+([A-Za-z_][A-Za-z0-9_]*)\\s*:\\s*$")
_SECTION_RE = re.compile(r"^\\s+(input|output|shell)\\s*:\\s*(.*)$")


def _atomic_write_text(path: Path, text: str) -> None:  # develop-lint: allow local-atomic-writer
    if path.is_symlink():
        raise ValueError(f"Refusing to overwrite symlink: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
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


def _check_contained_path(root: Path, rel_str: str) -> tuple[Path, str]:
    if not rel_str or "\\0" in rel_str or Path(rel_str).is_absolute():
        raise ValueError(f"Unsafe non-relative path in Snakefile: {rel_str!r}")
    norm = Path(os.path.normpath(os.path.join(str(root), rel_str)))
    try:
        rel = norm.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"Path escapes workflow root {root}: {rel_str!r}") from exc
    cur = root
    for part in rel.parts:
        cur = cur / part
        if os.path.islink(cur):
            raise ValueError(f"Refusing symlink component: {cur}")
    return cur, rel.as_posix()


def _parse_string_literal(raw: str) -> str:
    cleaned = raw.strip().rstrip(",").strip()
    val = ast.literal_eval(cleaned)
    if not isinstance(val, str):
        raise ValueError(f"Expected string literal in Snakefile, got {type(val).__name__}")
    return val


def _parse_snakefile(text: str) -> dict[str, dict[str, Any]]:
    rules: dict[str, dict[str, Any]] = {}
    cur_name: str | None = None
    cur_sec: str | None = None
    for lineno, raw_line in enumerate(text.splitlines(), 1):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        m_rule = _RULE_RE.match(raw_line)
        if m_rule:
            cur_name = m_rule.group(1)
            if cur_name in rules:
                raise ValueError(f"Duplicate rule {cur_name!r} at line {lineno}")
            rules[cur_name] = {"input": [], "output": [], "shell": None}
            cur_sec = None
            continue
        if cur_name is None:
            raise ValueError(f"Unexpected top-level statement at line {lineno}: {raw_line!r}")
        m_sec = _SECTION_RE.match(raw_line)
        if m_sec:
            cur_sec = m_sec.group(1)
            rest = m_sec.group(2).strip()
            if rest:
                lit = _parse_string_literal(rest)
                if cur_sec == "shell":
                    rules[cur_name]["shell"] = lit
                else:
                    rules[cur_name][cur_sec].append(lit)
            continue
        if cur_sec is None:
            raise ValueError(f"Unexpected line inside rule {cur_name!r} at line {lineno}: {raw_line!r}")
        lit = _parse_string_literal(stripped)
        if cur_sec == "shell":
            if rules[cur_name]["shell"] is not None:
                raise ValueError(f"Multiple shell blocks in rule {cur_name!r}")
            rules[cur_name]["shell"] = lit
        else:
            rules[cur_name][cur_sec].append(lit)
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


def _parse_argv(argv: list[str]) -> tuple[str | None, str | None, list[str]]:
    snakefile: str | None = None
    directory: str | None = None
    targets: list[str] = []
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok in ("-s", "--snakefile"):
            i += 1
            if i >= len(argv):
                raise ValueError(f"Missing argument for {tok}")
            snakefile = argv[i]
        elif tok.startswith("--snakefile="):
            snakefile = tok.split("=", 1)[1]
        elif tok in ("-d", "--directory"):
            i += 1
            if i >= len(argv):
                raise ValueError(f"Missing argument for {tok}")
            directory = argv[i]
        elif tok.startswith("--directory="):
            directory = tok.split("=", 1)[1]
        elif tok in ("-c", "-j", "--cores", "--jobs"):
            i += 1
            if i >= len(argv):
                raise ValueError(f"Missing argument for {tok}")
        elif tok.startswith(("--cores=", "--jobs=", "-c", "-j")):
            pass
        elif tok in ("--forceall", "-F", "--quiet", "-q"):
            pass
        elif tok.startswith("-"):
            raise ValueError(f"Unsupported snakemake shim flag: {tok}")
        else:
            targets.append(tok)
        i += 1
    return snakefile, directory, targets


def main(argv: list[str]) -> int:
    try:
        sf_arg, dir_arg, targets = _parse_argv(argv)
    except ValueError as exc:
        sys.stderr.write(f"snakemake-shim: {exc}\\n")
        return 2

    launch_cwd = Path.cwd().resolve()
    sf_path = (launch_cwd / (sf_arg or "Snakefile")).resolve()
    if sf_path.is_symlink() or not sf_path.is_file():
        sys.stderr.write(f"snakemake-shim: Snakefile not found: {sf_path}\\n")
        return 1
    run_root = (launch_cwd / dir_arg).resolve() if dir_arg else launch_cwd
    if run_root.is_symlink() or not run_root.is_dir():
        sys.stderr.write(f"snakemake-shim: invalid directory: {run_root}\\n")
        return 1

    try:
        sf_rel = sf_path.relative_to(run_root).as_posix()
    except ValueError:
        sf_rel = str(sf_path)

    try:
        rules = _parse_snakefile(sf_path.read_text(encoding="utf-8"))
    except ValueError as exc:
        sys.stderr.write(f"snakemake-shim: {exc}\\n")
        return 1

    # Preflight EVERY rule path and .snakemake/metadata containment BEFORE touching disk.
    producer_of: dict[str, str] = {}
    norm_rules: dict[str, dict[str, Any]] = {}
    try:
        _check_contained_path(run_root, ".snakemake/metadata")
        for rname, spec in rules.items():
            ins: list[tuple[Path, str]] = [_check_contained_path(run_root, p) for p in spec["input"]]
            outs: list[tuple[Path, str]] = [_check_contained_path(run_root, p) for p in spec["output"]]
            for out_p, out_rel in outs:
                if out_p.exists() and out_p.is_dir():
                    raise ValueError(f"Directory outputs are not supported: {out_rel}")
                if out_rel in producer_of:
                    raise ValueError(f"Duplicate producer for output {out_rel}: {producer_of[out_rel]}, {rname}")
                producer_of[out_rel] = rname
            norm_rules[rname] = {"input": ins, "output": outs, "shell": spec["shell"]}
    except ValueError as exc:
        sys.stderr.write(f"snakemake-shim: {exc}\\n")
        return 1

    # Determine requested rules / output targets.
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
    elif "all" in norm_rules:
        requested_rules.append("all")
    else:
        requested_rules.extend(norm_rules.keys())

    # Topological sort with cycle detection.
    order: list[str] = []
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
        if norm_rules[rname]["shell"] is not None:
            order.append(rname)

    try:
        for req in requested_rules:
            visit(req)
    except ValueError as exc:
        sys.stderr.write(f"snakemake-shim: {exc}\\n")
        return 1

    # Execute rules in topological order and emit real Snakemake 9 metadata records.
    meta_root = run_root / ".snakemake" / "metadata"
    meta_root.mkdir(parents=True, exist_ok=True)

    for rname in order:
        spec = norm_rules[rname]
        # Verify all inputs exist as regular non-symlink files and hash them before execution.
        input_checksums: dict[str, str] = {}
        in_rels: list[str] = []
        for in_p, in_rel in spec["input"]:
            try:
                _check_contained_path(run_root, in_rel)
                if not in_p.is_file():
                    raise ValueError(f"Missing input {in_rel} for rule {rname}")
                input_checksums[in_rel] = f"sha256:{_sha256_regular(in_p)}"
                in_rels.append(in_rel)
            except (OSError, ValueError) as exc:
                sys.stderr.write(f"snakemake-shim: {exc}\\n")
                return 1

        # Remove stale declared outputs and stale metadata before running the rule.
        for out_p, out_rel in spec["output"]:
            try:
                _check_contained_path(run_root, out_rel)
                if out_p.exists():
                    out_p.unlink()
            except (OSError, ValueError) as exc:
                sys.stderr.write(f"snakemake-shim: {exc}\\n")
                return 1
            b64 = base64.urlsafe_b64encode(out_rel.encode("utf-8")).decode("ascii")
            old_meta = meta_root / b64
            if old_meta.is_file() and not old_meta.is_symlink():
                old_meta.unlink()

        starttime = time.time()
        shell_cmd = str(spec["shell"])
        proc = subprocess.run(["/bin/sh", "-c", shell_cmd], cwd=str(run_root), check=False)
        if proc.returncode != 0:
            sys.stderr.write(f"snakemake-shim: rule {rname} failed with exit code {proc.returncode}\\n")
            return proc.returncode

        # Verify outputs exist as regular non-symlink files and write Snakemake 9 metadata JSON.
        out_rels = sorted(out_rel for _, out_rel in spec["output"])
        job_hash_hex = hashlib.sha256(
            json.dumps({"rule": rname, "input": sorted(in_rels), "output": out_rels, "shell": shell_cmd}, sort_keys=True)
            .encode("utf-8")
        ).hexdigest()[:12]
        job_hash = int(job_hash_hex, 16)

        for out_p, out_rel in spec["output"]:
            try:
                _check_contained_path(run_root, out_rel)
                st = out_p.lstat()
                if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                    raise ValueError(f"Rule {rname} produced non-regular output {out_rel}")
            except (OSError, ValueError) as exc:
                sys.stderr.write(f"snakemake-shim: {exc}\\n")
                return 1
            record = {
                "rule": rname,
                "input": sorted(in_rels),
                "log": [],
                "params": [],
                "shellcmd": shell_cmd,
                "code": shell_cmd,
                "snakefile": sf_rel,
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
            b64 = base64.urlsafe_b64encode(out_rel.encode("utf-8")).decode("ascii")
            _atomic_write_text(meta_root / b64, json.dumps(record, indent=2) + "\\n")

    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
'''


def make_snakemake_shim(shim_bin: Path) -> Path:
    """Install the hardened offline Snakemake 9 shim executable into ``shim_bin / 'snakemake'``."""
    shim_bin = Path(shim_bin)
    shim_bin.mkdir(parents=True, exist_ok=True)
    shim_path = shim_bin / "snakemake"
    if shim_path.is_symlink() or shim_path.exists():
        raise ValueError(f"Refusing to overwrite existing snakemake shim path: {shim_path}")
    canary_repo._write_exclusive_file(shim_path, _SNAKEMAKE_SHIM_SOURCE, mode=0o755)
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
        p = plugin_root / rel
        if p.is_symlink() or not p.is_file():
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
            ):
                _run_checked(["git", "-C", str(stage_dir), "config", key, val], env=git_env, step=f"git config {key}")

            _run_checked(
                [sys.executable, str(SCRIPTS_DIR / "init_repo.py"), "--target-dir", str(stage_dir)],
                env=git_env,
                step="init_repo",
            )
            (stage_dir / ".mycelium" / "plugin-root").write_text(f"{resolved_plugin}\n", encoding="utf-8")

            root_ig = stage_dir / ".gitignore"
            existing_ig = root_ig.read_text(encoding="utf-8") if root_ig.is_file() else ""
            existing_lines = set(existing_ig.splitlines())
            additions = [
                pat
                for pat in (".claude/settings.local.json", ".snakemake/")
                if pat not in existing_lines
            ]
            if additions:
                sep = "" if not existing_ig or existing_ig.endswith("\n") else "\n"
                root_ig.write_text(existing_ig + sep + "\n".join(additions) + "\n", encoding="utf-8")

            _run_checked(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "setup_workflow.py"),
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

            # Root Snakefile + base-R analysis directory.
            (stage_dir / "Snakefile").write_text(_SNAKEFILE, encoding="utf-8")
            analysis = stage_dir / "analysis" / "canary_r"
            (analysis / "scripts").mkdir(parents=True, exist_ok=True)
            (analysis / "outputs").mkdir(parents=True, exist_ok=True)
            (analysis / "outputs" / ".gitignore").write_text(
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
                        "commit",
                        "-q",
                        "-m",
                        "init R + Snakemake canary repo",
                    ],
                    env=git_env,
                    step="git commit",
                )

            if existed_before:
                try:
                    target.rmdir()
                except OSError as exc:
                    raise ValueError(f"Target directory became non-empty during setup: {target}") from exc
            elif target.exists():
                raise ValueError(f"Target path appeared during setup: {target}")
            os.rename(stage_dir, target)
    except Exception:
        if stage_dir.exists():
            shutil.rmtree(stage_dir, ignore_errors=True)
        raise

    return target


def canary_r_prompt(repo_dir: Path) -> str:
    """Return a ready-to-paste real-host BioLean smoke prompt for the R + Snakemake canary."""
    return (
        f"You are running a full Mycelium + BioLean R/Snakemake smoke test in `{repo_dir}`.\n"
        "Use `python3 .mycelium/helper.py <helper>` for all Mycelium CLI helpers.\n"
        "1. Run `snakemake --cores 1` as an isolated command, then run "
        "`python3 .mycelium/helper.py export_declared_steps --root . snakemake`.\n"
        "2. Verify `check_md_report analysis/canary_r/REPORT.md --check-sources`, "
        "`dataset_source_check check --repo . --strict analysis/canary_r/REPORT.md`, and "
        "`claim_ledger sync-declared-deps --write` -> `run-checks --write` -> "
        "`verify --provenance-mode advisory --check-mode required` (strict mode upgrades to "
        "`verified` once Stop flushes the session lineage manifest).\n"
        "3. Run `Rscript analysis/canary_r/scripts/03_postcheck.R`, then complete a clean review + "
        "sidecar seal + `ingest-review --clear C1 --write` + `gate-crystallize C1`.\n"
        "4. Record a brief learning via `python3 .mycelium/helper.py record_living_entry`, update "
        "`LOG_REGISTRY.md`, write the five-section handoff, and finish cleanly."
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
