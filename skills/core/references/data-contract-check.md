# Data contract check — test a plan's assumptions about its sample table

<!--
Adapted from the data-contract-check skill in mycelium-extra
(https://github.com/mdmanurung/mycelium-extra), Copyright (c) 2026 Mikhael
Manurung, MIT License. See issue #91.
-->

Before an analysis runs, write down what it assumes about its sample table,
check those assumptions against the file, and bring every failure to the user.
The checker decides what blocks; the contract only states the assumptions.
It reads the table and never writes.

This catches before a run what the review checklists catch after one: two
acquisitions of one participant counted as two units, a pairing that is missing
a timepoint, a contrast that is nested in batch.

## When to use it

Use it before any statistical test or model whose validity depends on the
sample table's structure: cohort sizes, unit of replication, pairing across
timepoints, or batch versus contrast. Skip it for exploratory plots and for
tables that hold no samples (expression matrices, layers, Seurat objects).

## 1. Write the contract

- If the dataset's `DATA_MANIFEST.md` entry names a `sample_ledger`, start
  from it: `--ledger <spec> --emit-contract analysis/<name>/data_contract.json`
  (see "From a sample ledger" below).
- Find the sample-level table the analysis will use (one row per sample,
  acquisition, or pseudobulk unit) from `data/DATA_MANIFEST.md`, the analysis
  documentation, or the loading code. Name columns by header, spelled as the
  table spells them.
- **Take each value from the plan or the repository, not from a first look at
  the data.** A contract fitted to the data checks nothing. State only the
  assumptions the analysis relies on.
- The unit column must hold resolved identity. The checker cannot follow a
  crosswalk: if one person carries two IDs (a repeat-donor map, for example),
  a unit check on the raw ID column undercounts repeats. Say so in the report,
  or use a column that already resolves identity.
- Save the contract as `analysis/<name>/data_contract.json` so it is recorded
  with the analysis and can be re-run when the data changes.

```json
{
  "schema": "mycelium.data_contract.v1",
  "table": "data/processed/<dataset>/sample_metadata.tsv",
  "filters": [{"column": "preferred_acquisition", "equals": "TRUE"}],
  "checks": [
    {"kind": "schema", "columns": ["participant", "cohort", "visit", "batch"]},
    {"kind": "unique", "columns": ["sample"]},
    {"kind": "nesting", "levels": ["site", "participant"]},
    {"kind": "cohort", "column": "cohort", "levels": ["A", "B"], "min_rows": 40, "no_missing": ["batch"]},
    {"kind": "unit_of_replication", "unit": "participant", "group": "cohort", "within": ["visit"], "min_units_per_group": 3},
    {"kind": "pairing", "unit": "participant", "within": "visit", "levels": ["0", "28"]},
    {"kind": "batch_confounding", "batch": "batch", "contrast": "cohort", "max_share": 0.7},
    {"kind": "batch_estimability", "batch": ["batch", "site"], "contrast": "cohort"}
  ]
}
```

### Tables

- `.csv` is read as comma-separated; `.tsv`, `.tab`, and `.txt` as
  tab-separated; `.h5ad` through its `obs` (with h5py, when it is importable;
  `X` and layers are never read). Any other format is a gap: export it to CSV
  or TSV.
- A header that names a column twice, a row with more fields than the header,
  or a line that cannot be parsed (an unclosed quote, for example) blocks: no
  check on that table can be trusted. (An R `write.table`
  export with row names writes one fewer header field than each row; re-export
  it with `row.names = FALSE`.) A short row's missing trailing fields count as
  missing values.
- Values compare as the strings a CSV export would hold. In an `.h5ad`,
  categories are compared as written, integers as `28`, floats as `28.0`, and
  booleans as `True`/`False`. A missing category, masked value, or NaN counts
  as missing. The index is a column named as the file names it (`_index`
  unless the index had a name). An `.h5ad` `obs` is usually one row per cell,
  so a unit check on it counts cells and `max_share` is a share of cells.

### Checks

- `filters` (`equals`, `in`, `not_in`; exactly one per filter) apply to every
  check. A check may add its own `filters`, `table`, and `label`. Filter values
  and levels are strings or numbers, compared as text (`"TRUE"`, not `true`).
  Rows with no value in a `not_in` filter's column pass it, and the run says
  how many.
- Only the keys listed here are accepted, plus free-text `note` and `reason`
  on the contract or any check (for example, the plan's reason for a
  `max_share`). A misspelled key, or a key given twice, is a malformed
  contract rather than a silently dropped assumption.
- Values that differ only in surrounding whitespace (`p1` and `p1 `) block:
  they would be counted as two units. The check's identity columns (`column`,
  `unit`, `group`, `within`, `batch`, `contrast`) are scanned on the rows its
  filters keep; filter columns are scanned on every row, since a variant
  spelling silently escapes the filter.
- `schema`: every column in `columns` exists.
- `unique`: every row has a value in `columns`, and no combination repeats
  (one row per sample).
- `nesting`: `levels` lists replication levels from coarse to fine. Each
  finer value sits under exactly one value of the level above it. A dish
  labelled "3" under two preparations blocks, because every later unit count
  would merge the two dishes. With `"local_labels": true`, labels are local
  to their parent and are qualified by it, so the nesting holds by
  construction.
- `unit_of_replication` also takes `"rows": "samples"` for a sample ledger.
  Several rows per unit are then expected, so only the units-per-group and
  units-across-groups rules apply. It also takes `unit_scope`, the parent
  columns that qualify a local unit label, so `derivation` 1 under line A
  and under line B count as two units. `batch_confounding` takes
  `batch_scope` the same way. Older checkers reject these keys, and the new
  kinds, with exit 1.
- `batch_estimability`: `batch` lists two or more batch columns that an
  analysis adjusts for together. It blocks when some contrast level cannot
  be estimated once all of them are in the model. Per-column checks can all
  pass while the batches jointly determine the group: controls at (date 1,
  run 1), treated at (date 2, run 1) and (date 1, run 2).
- `pairing` levels compare as text, as table values do, so a level listed
  twice (`["A", "A"]`, or `["28", 28]`) counts once. The minimum number of
  distinct sides is set only by `"min_levels": N` (a whole number, at least
  2): the check blocks when fewer than N distinct levels are listed or, with
  no list, present, since a pairing whose other side is missing pairs
  nothing. Ledger contracts set `"min_levels": 2`. Without `min_levels`, a
  pairing keeps the 0.9.7 behavior: the listed levels (or, with no list, the
  levels present) are the sides, so `"levels": ["baseline"]` with every unit
  seen at baseline passes, and so does a list that repeats one level
  (`["control", "control"]`): the distinct-level minimum applies only when
  `min_levels` is given. With
  `"exact_levels": true` (which needs `levels`), it also blocks when the table
  has a level not listed, or lacks a listed one. Ledger contracts set this when
  the pairing licenses units across groups.
- `batch_estimability` takes `batch_scopes`, a map from batch column to the
  parent columns that qualify its local labels. The parent columns of the
  batch columns a check uses (`batch_scope`, or the used `batch_scopes`
  entries) are part of the batch's identity, so a value spelled two ways
  (`site1` and `site1 `) warns. It warns rather than blocks in this release,
  so a contract that passed before still passes.
- `paired_batch` (**generated by `--ledger` only, and advisory in this
  release: it warns and never blocks**, including the spelling and no-rows
  findings that block other kinds, until it has been proven on real ledgers.
  A hand-written `--contract` may not use it (exit 1, unknown check kind),
  so v1 contracts stay portable across checker versions; it becomes a public
  kind when it becomes blocking): for a paired design, whether the
  contrasts between the `within` levels inside each `unit` survive the
  `batch` columns (one or more, adjusted for together). It builds one design
  and tests it exactly (sparse rational elimination, so no rounding):
  - rows with a known unit and `within` value;
  - a parameter for every observed (`group`, `within`) cell, which carries the
    group main effect and the group-by-within interaction, so a group that
    varies inside a unit (a donor's control and knockout lines) is modelled;
  - the unit absorbed by differencing each unit's rows against its first;
  - one indicator per batch level, scoped by `batch_scopes` apart from the
    raw `within` value, so a column that is both keeps its levels.

  Every observed `within` level is in the design. `levels` only chooses
  which contrasts are tested (each against the first listed level observed,
  within each group), since a visit outside the contrast can still identify
  a batch. To model without a visit, filter it out. A missing `group` is
  filled from the unit when the unit has one group. Otherwise the row keeps
  cells of its own (kept apart from any recorded label, `?` included), with a
  warning.

  A contrast is reported, as a warning, in two cases:
  - it is estimable from the pairs but not once rows missing a batch are
    dropped (each donor lacks the run for one visit, so no donor keeps both
    sides; `pairing`, counting all rows, passes);
  - it is estimable after the drop but not once batch is added: the pairs are
    split across batches in step with the within factor.

  Donor 1 with treated in run 1 and control in run 2, and donor 2 with
  treated in run 2 and control in run 3, is reported, where
  `batch_confounding` only warns that run 2 holds one level. Swapping the
  runs for donor 2, or running each pair in one run, passes. With `group`, a
  genotype-by-visit interaction confounded with batch is reported even when
  the visit effect alone is estimable from the other genotype. A contrast no
  unit observes on both sides is left to `pairing`. When `group` is constant
  within units, a batch that coincides with it is `batch_confounding`'s block
  (the unit absorbs the group, so this check does not see it).

  The finding is exact. With `max_share` (above 0, at most 1) it also warns
  when, for a contrast it can still estimate, one batch holds one side of
  the pairs split across batches for more than that share of the paired
  units. Eight donors with base in run 1 and week 4 in run 2, plus two with
  both visits in run 3, warn: the visit effect rests on two donors.
  Counterbalanced splits (half each way, a rotation through three runs) and
  randomized runs spread both sides out and pass. The check reports this as
  one warning per check, with the number of affected contrasts and at most
  five examples; column names and values in its messages are shortened to
  120 characters. Ledger contracts set
  `"max_share": 0.5`. It takes `unit_scope` and `batch_scopes` for local
  labels, and checks 1000 units with three visits and two batch columns in
  well under a second. All advisory checks in one run share one budget of
  work and about a second of wall-clock, row preparation included. A check
  that runs out (hundreds of runs crossed with hundreds of dates) reports
  that it was too large to check and concludes nothing. Checks reached after
  the budget is used up (a ledger with dozens of batch columns gets one per
  column) are skipped with a warning. Running out never raises and never
  changes the exit status.

  Known gaps, open while it is advisory:
  - a matched-pair design whose two sides are different groups (a case
    matched to a control, paired by `match` across `role`) produces no
    tested contrast, since each group has one role, so a cross-group
    contrast confounded with run is not reported;
  - a missing batch label that the nesting determines (a donor's baseline
    site left blank when the donor sits in one site) is not filled from the
    nesting path, so dropping those rows can report pairs as erased.
- For a crossover, make the group the treatment, not the sequence. With
  `group` set to the sequence (AB, BA), each sequence's treatment effect is
  aliased with period by design, so a period batch blocks; with the
  treatment as both group and `within`, AB/BA counterbalancing separates
  treatment from period and the check passes.
- `cohort`: the required `levels` of `column` are present; `min_rows` or exact
  `rows` holds; and the `no_missing` columns have no missing values. Rows with
  no `column` value are left out of the levels and counts, with a warning.
- `unit_of_replication`: at most one row per `unit` in each `group` × `within`
  cell, and at least `min_units_per_group` distinct units per group (default
  2). No unit appears in two groups unless `units_may_span_groups` is `true`
  (a crossover or paired contrast).
- `pairing`: every unit is observed at every `within` level (the listed
  `levels`, or every level present).
- `batch_confounding`: blocks when the contrast is fully nested in batch, or
  when the levels split into groups that share no batch (batch 1 holds A and
  B, batch 2 holds C and D), since every comparison across groups is then
  confounded with batch. Warns when some batches hold
  one level, or a level sits in one batch. With `max_share` (above 0, at most
  1, such as `0.7`) it also warns when a batch holds more than that share of
  one contrast level's rows; the plan sets `max_share` with its reason. Every
  run prints the batch-by-contrast table of row counts and shares.
- Missing values (`""`, `NA`, `N/A`, `#N/A`, `NaN`, `NULL`, `None`, `<NA>`; any case) in a
  check's key columns are left out of that check and reported as a warning.
  The population they belong to is not: a group whose rows all lack a unit
  counts as zero units, a unit whose rows all lack a `within` value is
  incomplete, and a contrast level seen only without a batch blocks, because
  its confounding cannot be checked.

## 2. Run it

From the project root (after confirming `.mycelium/helper.py` matches Mycelium's
intact `# mycelium-helper-shim:v1` shim; if it is missing, modified, or exits
with a launcher/dispatcher diagnostic on stderr, run the active skill bundle's
`skills/core/scripts/data_contract_check.py` directly):

```bash
python3 .mycelium/helper.py data_contract_check \
  --contract analysis/<name>/data_contract.json
```

The script ships with Mycelium as a managed utility, so running it opens no
post-action cycle and leaves no analysis lineage event. Because the command
names a data-like file, it may leave a minimal `data_command` record (see
`data-lineage.md`), which never claims an analysis ran.

### From a sample ledger

A dataset ingested with a sample ledger (`data/metadata/<dataset>/samples.tsv`
plus `samples.ledger.json`; see the ingest skill) gets its structural checks
from the ledger itself:

```bash
python3 .mycelium/helper.py data_contract_check \
  --ledger data/metadata/<dataset>/samples.ledger.json \
  --emit-contract analysis/<name>/data_contract.json
```

Ledger mode runs these checks:

- `schema`;
- `unique` sample ids;
- `nesting` of the replication levels;
- `unit_of_replication` with `rows: samples`;
- one `batch_confounding` per crossed batch column against the group;
- the declared `pairing`;
- with a pairing, one `paired_batch` per batch column, and one for all of
  them together when there are two or more, against the within-unit
  contrast (per group when `within` is not the group). These are advisory:
  they warn and never change the exit status. They run in ledger mode only:
  `--emit-contract` leaves them out of the emitted contract (its note says
  so), so readers that predate the kind can still replay it.

`--emit-contract` writes that contract so the analysis can extend it. Add
filters, and point the replication, pairing and batch checks at the
**modeled** table (dropping `rows` from the replication check), so rows the
model drops are counted. A ledger with complete pairs proves nothing about a
model table that lost one side. The table path is written relative to
`--root`, so the contract replays against the checkout it runs in. With two
or more batch columns, the emitted contract also has a `batch_estimability`
check for an analysis that adjusts for all of them. A ledger `pairing` may
list its expected `levels` (at least two distinct ones), so a missing side
blocks. `--emit-contract` refuses a destination that is the ledger spec or
its sample table (by path, symlink or hard link). The ledger, its table and
the destination are each resolved once, symlinks first, the way the OS
opens them (a table `latest/../samples.tsv` with `latest` a symlink names
the file beside the link's target, not beside the ledger), and that one
path is the one read, checked, guarded and written. It also refuses (exit 1,
nothing written) a destination that already exists, since that is usually
the analysis's extended contract; pass `--overwrite` to replace it (the
replacement keeps the existing file's permissions, so a 0600 contract stays
0600; a new file gets the usual umask-derived mode). Without
`--overwrite` the contract is published only if the name is still free at
that moment (a hard link, or on a filesystem without hard links an
exclusive create written in place, which a concurrent reader may see
partly written), so a file another process published in between is never
replaced. The
checks run first, then the validated contract is published in one step. It
is written even when the checks block or gap, because the analysis extends
it and the alerts are reported alongside, but never when the sample table
does not exist (the run exits 2 with nothing written). A batch column that is a replication level at or below the unit of
replication is a spec error (exit 1), because it is nested in the group by
construction. Calendar batches belong in `batch`, and nested preparation
instances belong in `nesting`.

The output has one line per check (`PASS`, `WARN`, `GAP`, or `BLOCK`, with the
rows it ran on). A `batch_confounding` check adds its batch-by-contrast table,
and each check's alerts follow. `--json` gives `{"checks": [...], "alerts":
[...]}`, with the table as `cross_table` on its check. `--root <dir>` resolves
relative table paths from another directory.

| Exit | Meaning |
| --- | --- |
| 0 | Clean, or warnings only |
| 2 | A blocking alert reported by `data_contract_check.py` itself (contract or ledger mode). A launcher/missing-dispatcher error on stderr from `.mycelium/helper.py` also exits 2 and is **not** a data alert: retry with the active bundle's `skills/core/scripts/data_contract_check.py`. |
| 3 | A gap, with nothing blocking |
| 1 | A malformed contract: bad JSON, unknown kind, missing key, or a wrongly typed value. Fix its syntax, never its assumptions. |

A missing table or column, or filters that leave no rows, is a failed
assumption and blocks. A table or column the checker cannot read (an `.h5ad`
without h5py, a file that is not HDF5, an `obs` encoding it does not recognise,
an unsupported format, text that is not valid UTF-8) is a gap: the check did not run, so it is neither a pass
nor a failure.

## 3. Act on the alerts

- **Blocking alert**: report it to the user with its expected, observed, and
  evidence lines, and what it means for the plan (for example: "20
  participants have two acquisitions at the same visit, so a row-level test
  would count them twice"). Do not start the analysis while a blocking alert
  stands.
- **Never loosen the contract to make it pass** (drop a check, change a
  threshold, add a filter, switch the unit column) without the user agreeing.
  That silent adjustment is the failure this check exists to catch. When the
  user agrees to a change, log it to `.living/decisions.md`, re-run, and cite
  both runs.
- **Warning**: list it at the end with its count; it does not stop the
  analysis. For a `max_share` warning, quote the batch-by-contrast table so the
  user sees how unbalanced the design is.
- **Gap**: say which checks did not run and why, and how to close the gap
  (install h5py where the check runs, or export `obs` to a TSV and name that
  table). A gap never counts as a pass; the assumptions it covers stay
  unverified.
- **Relaxations** (`units_may_span_groups`) are echoed next to their check.
  Use one only when the design calls for it (a crossover or paired contrast),
  and name it in the report.

## 4. Record

Report one line per check: the kind, the assumption, the status, and the
observed counts. Record the run in the analysis documentation file next to the
contract path, so a later re-run on new data can be compared with it.
