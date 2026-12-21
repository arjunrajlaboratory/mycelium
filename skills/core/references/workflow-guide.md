# Declared Workflows (Snakemake or DVC)

Each repository records once how it tracks analysis steps, in
`.living/workflow.json`. `python3 skills/core/scripts/setup_workflow.py status`
exits 2 while undecided: ask the user, and record the answer with
`setup_workflow.py choose snakemake`, `choose dvc`, or `choose none`. If the
status output says the repository already has files for one tool, propose
that tool; if it has files for both, say so and let the user pick. `none`
is a normal answer for a small or exploratory project.
Exit 0 means the repository has chosen: do not ask again unless the user
wants to change it. Run the script from the repository root, or pass
`--target-dir <repository root>` before `status` or `choose`. Commit
`.living/workflow.json` after recording, so collaborators are not asked
again.

With `none`, skip the rest of this guide.

Before the first run through the tool in a repository that has no
`Snakefile` or `dvc.yaml` yet, ask the user first: say that you will
install the tool if it is missing, create its workflow files, and, for DVC,
run `dvc init`. Do not ask again if they chose the tool in this
conversation after hearing that.

## The rule

When a workflow tool is chosen, **every kept result comes from a declared
step, and the step is run through the tool.**

- **A kept result** is a file under `analysis/<name>/outputs/` or
  `data/processed/` that a report, a registered value, or a later step uses.
- **Exempt:** looking at a file, a quick one-liner, scratch work, and
  anything in a temporary directory. Do not write a step for these.
- **Declare every input:** the data files, the script itself, and any
  config file. Declaring the script makes a code change mark the step stale.
  That includes helpers the script imports: keep the copy of
  `register_value.py` in `analysis/_lib/` and list it as an input. A step
  that loads it from the plugin folder fails on a fresh clone.
- **Declare every output.** Each output file has exactly one step that
  writes it.
- **One step per analysis writes `outputs/numbers.json`.** Both tools refuse
  two steps that declare the same output, and both delete a step's declared
  outputs before running it, so a second step that appends to the file
  would silently lose the first step's values. Put every `register_value`
  call of an analysis in one step and declare `numbers.json` as that step's
  output. In a one-step analysis that is the step itself. With several
  steps, add a final `register` step that reads the earlier outputs.
- **The same holds for `outputs/access.json`**, which may have a different
  writer from `numbers.json`. `record_ids` needs the ids a filter kept and
  dropped, which a later step cannot work out from the filtered table, so
  the step that filters calls it and declares `access.json`. When filters
  live in more than one step, each may write a kept/dropped table that a
  final `register` step reads, provided the ids are ones the committed
  output tables already show, such as gene names. If the ids are sensitive
  (patient or sample identifiers, cell barcodes), ask the user how to pass
  them along: `access.json` exists so that only counts and fingerprints
  are kept.
- **Converting an analysis that already has outputs.** Check first that
  the steps recreate everything in the existing files (above all
  `numbers.json` and `access.json`) and that the current copies are
  committed or saved; otherwise ask the user. DVC deletes a declared
  output before the first run. Snakemake does the opposite and keeps
  existing outputs that are newer than their inputs without running the
  rule, so force the first run (`snakemake --cores 1 --forceall <targets>`)
  and check the outputs were rewritten. In `numbers.json` and
  `access.json`, expect only timestamps and run details to differ.
- **Ignore the helper's lock files.** `register_value` leaves
  `numbers.json.lock` and `access.json.lock` beside the outputs. Add
  `analysis/*/outputs/*.lock` to `.gitignore`; do not declare or commit
  them.
- **Scripts create the folder they write to**, for example
  `Path(out).parent.mkdir(parents=True, exist_ok=True)`. Git does not keep
  an empty `outputs/` folder, so a step that relies on one fails on a fresh
  clone under DVC.
- **Run through the tool**, not `python3 script.py`. The tool reruns only
  what is out of date, so rerunning everything is cheap.
- **Workflow files use paths relative to the repository root, and the tool
  is run from the root.** Pass paths to scripts as arguments, as the
  examples do, so a script does not depend on the directory it runs in.
  This differs from the analysis-directory paths in
  `analysis-conventions.md`; for an existing analysis whose scripts assume
  that directory, ask the user before converting it.
- **`run.sh` calls the tool from the root.** Replace
  `cd "$(dirname "$0")"` with `cd "$(dirname "$0")/../.."`, then run the
  command given below for the chosen tool.
- **Every run is exported to Mycelium's record.** `export_declared_steps.py`
  translates the tool's own record into
  `.living/log/declared-steps/` (one file per `dvc.yaml` or Snakemake
  rule), which the lineage index
  reads (see "What Mycelium records"). For direct shell runs, invoke it
  through the verified repository launcher:
  `python3 .mycelium/helper.py export_declared_steps snakemake` (or `dvc`).
  Inside Snakemake's `onsuccess:` handler and single-purpose `run.sh`
  workflow wrappers, keep the `.mycelium/plugin-root` form shown below so
  `lineage_index` verifies the wrapper trailer. Do not copy the script into
  the project: a copy goes stale, and running a project copy counts as an
  analysis run.
  Commit the record with the results it describes; never edit it by hand.
  It holds paths, hashes and sizes, never command text.

A declaration is a claim, not a check: neither tool notices a script that
reads a file its step does not list. List what the script opens.

## Snakemake

Install it in the project environment and record it in
`ENVIRONMENTS_INSTALLATIONS.md`. Add `.snakemake/` to the repository's
`.gitignore`; Snakemake does not.

One rule file per analysis, included from the repository's main Snakefile.
If one already exists (at the root or as `workflow/Snakefile`), add the
`include:` line and the targets to it, keeping its name and place; a second
Snakefile at the root would hide the existing one. An `include:` path is
relative to the file that contains it, so from `workflow/Snakefile` write
`../analysis/<name>/workflow.smk`. Otherwise create a root `Snakefile`:

```python
# Snakefile
include: "analysis/expression-fit/workflow.smk"

rule all:
    default_target: True
    input: "analysis/expression-fit/outputs/summary.json"

onsuccess:
    if not workflow.touch:
        shell("python3 \"$(cat .mycelium/plugin-root)/skills/core/scripts/export_declared_steps.py\" snakemake"
              " || echo 'Mycelium: declared steps were not exported'")
```

```python
# analysis/expression-fit/workflow.smk
rule expression_fit_prepare:
    input:
        data="data/raw/counts.csv",
        script="analysis/expression-fit/scripts/prepare.py",
    output: "analysis/expression-fit/outputs/clean.csv"
    shell: "python3 {input.script} {input.data} {output}"

rule expression_fit_fit:
    input:
        data="analysis/expression-fit/outputs/clean.csv",
        script="analysis/expression-fit/scripts/fit.py",
    output: "analysis/expression-fit/outputs/summary.json"
    shell: "python3 {input.script} {input.data} {output}"
```

- The `onsuccess:` handler exports the run after every successful
  `snakemake`. Keep one handler, in the main Snakefile; if it already has
  one, add the `shell(...)` line to it. From `workflow/Snakefile` the path
  is the same, since Snakemake runs it from the root. The `|| echo` keeps a
  clone without Mycelium from failing the run; if you see that message,
  export by hand with the same command.
- Never mark results current with `snakemake --touch` (or `dvc commit` for
  DVC). Both rewrite the tool's record as if the steps ran on today's
  inputs, and Mycelium's record would then credit them with runs that
  never happened. The handler above skips the export during `--touch`, but
  the next real run would export it. If it happened, rerun the affected
  steps (`snakemake --cores 1 --forcerun <rules>`) before exporting.
- Prefix rule names with the analysis name; rule names are global.
- Add each analysis's final outputs to `rule all`. A second analysis whose
  rule file is included but whose outputs are not listed there is not run
  by a bare `snakemake`.
- Run with `snakemake --cores 1 <target>`, or `snakemake --cores 1` for
  `all`. Snakemake refuses to run without `--cores`.
  In `run.sh`, name the analysis's own final outputs as targets.
- `snakemake -n` lists what is out of date and why, without running it.
- In a sandbox that only allows writes inside the repository (Codex's
  default), Snakemake fails at startup because it keeps a cache in the
  user's cache folder. Prefix its commands with a **literal** absolute
  path, e.g. `XDG_CACHE_HOME=/abs/path/to/repo/.snakemake/cache snakemake --cores 1`,
  from the repository root. Avoid shell expansion like `"$PWD/.snakemake/cache"`
  when using strict claim provenance: `$` expansion classifies the call as
  `unisolated` and prevents Tier-2 output hash certification.
- **Strict claim provenance with Snakemake:** Because Snakemake does not
  hash outputs (`at-export`) and Snakemake 9 metadata omits the Snakefile
  path (`workflow_file: null`), follow three rules when claims use
  `"provenance": "strict"`:
  1. Run `snakemake` as an isolated single shell command (do not compound it
     with `&& python3 .mycelium/helper.py export_declared_steps ...`; export
     in the next call or via the `onsuccess:` handler).
  2. List `"Snakefile"` (or the entry Snakefile) explicitly under
     `depends_on.scripts` in `.living/claims.json`, since
     `sync-declared-deps` cannot infer it from `workflow_file: null`.
  3. Mid-session, run `claim_ledger verify --provenance-mode advisory`;
     run strict `verify --provenance-mode strict`, `ingest-review --clear`,
     and `gate-crystallize` after `Stop` flushes the session lineage
     manifest to `.living/log/data-lineage/`.
- **R scripts (`Rscript --vanilla` and `record_access.R`):** Invoke R
  scripts in rules and direct checks with `Rscript --vanilla` so startup
  files (`.Rprofile`) cannot alter results and Mycelium can certify
  `pre-run-proven` script hashes with `single-stage` isolation. When using
  `record_access.R`, vendor both `record_access.R` and `register_value.py`
  into `analysis/_lib/` and list both as rule inputs.
- The exporter reads Snakemake's default record in `.snakemake/metadata/`.
  With `--persistence-backend` set to anything else, or a run moved with
  `--directory` or `workdir:`, it finds nothing and says so: tell the user
  the run is not in Mycelium's record.
- `snakemake --detailed-summary <target>` lists the outputs behind that
  target with their rule and inputs. It reads `.snakemake/`, which is not
  committed, so on a fresh clone it shows no inputs until the steps run.

## DVC

Install it in the project environment and record it in
`ENVIRONMENTS_INSTALLATIONS.md`. Run `dvc init` once (`dvc init --subdir`
when the Mycelium repository is a subfolder of a larger git repository). It
expects a git repository; if there is none, ask the user before running
`git init`. It
stages its own files (`.dvc/config`, `.dvc/.gitignore`, `.dvcignore`) in
git; tell the user before committing them.

One `dvc.yaml` per analysis:

```yaml
# analysis/expression-fit/dvc.yaml
stages:
  prepare:
    wdir: ../..
    cmd: python3 analysis/expression-fit/scripts/prepare.py data/raw/counts.csv analysis/expression-fit/outputs/clean.csv
    deps:
      - data/raw/counts.csv
      - analysis/expression-fit/scripts/prepare.py
    outs:
      - analysis/expression-fit/outputs/clean.csv:
          cache: false
  fit:
    wdir: ../..
    cmd: python3 analysis/expression-fit/scripts/fit.py analysis/expression-fit/outputs/clean.csv analysis/expression-fit/outputs/summary.json
    deps:
      - analysis/expression-fit/outputs/clean.csv
      - analysis/expression-fit/scripts/fit.py
    outs:
      - analysis/expression-fit/outputs/summary.json:
          cache: false
```

- `wdir: ../..` makes every path relative to the repository root.
- `cache: false` leaves each output as an ordinary file where the script
  wrote it. Leave it off only if the user wants DVC to store the data.
- DVC does not create output folders (Snakemake does). The script must
  create the folder it writes to, as the rule above says.
- Run with `dvc repro analysis/expression-fit/dvc.yaml`, or `dvc repro -P`
  for every pipeline, and export in the same command:
  `dvc repro analysis/expression-fit/dvc.yaml && python3 .mycelium/helper.py export_declared_steps dvc`.
  Inside a single-purpose `run.sh` wrapper, use
  `dvc repro analysis/expression-fit/dvc.yaml && python3 "$(cat .mycelium/plugin-root)/skills/core/scripts/export_declared_steps.py" dvc`
  so `lineage_index` recognizes the wrapper trailer. A bare `dvc repro` fails
  when there is no root `dvc.yaml`.
- The exporter reads `dvc.yaml` and `dvc.lock` with the YAML parser DVC
  installs, so run it with the Python DVC is installed in. If it stops with
  "no YAML parser", DVC lives in another environment (pipx, Homebrew): use
  that environment's Python, or tell the user.
- `dvc status` lists what is out of date and why.
- In a sandbox that only allows writes inside the repository (Codex's and
  Antigravity's default), DVC fails at startup with
  `sqlite3.OperationalError: unable to open database file` because it keeps a
  state cache outside the workspace. On macOS, DVC ignores `XDG_CACHE_HOME` and
  falls back to `/Library/Caches/dvc` unless `DVC_SITE_CACHE_DIR` or
  `core.site_cache_dir` is set. Prefix `dvc init` with
  `DVC_SITE_CACHE_DIR="$PWD/.dvc/tmp/site-cache"`, then run
  `dvc config --local core.site_cache_dir "$PWD/.dvc/tmp/site-cache"` once
  from the repository root. `--local` writes to the gitignored
  `.dvc/config.local` so the setting stays out of the committed `.dvc/config`.
  Where the sandbox also protects `.git`, `dvc init` still ends with a
  permission error after creating its files: it could not stage them. Stage
  them when you commit.
- Experiments that run outside the workspace (`dvc exp run --temp`,
  `--run-all`, `--queue` with `dvc queue start`) leave `dvc.lock` as it
  was, and Mycelium does not see queued runs at all. Exporting then would
  record the previous run: apply the experiment you keep (`dvc exp apply`)
  and export after that.
- After changing a stage's `wdir`, rerun it before exporting: `dvc.lock`
  does not record `wdir`, so an old lock is read against the new folder.
- Do not use `dvc commit` to accept changed files without a rerun: it
  rewrites `dvc.lock` as if the stage had run on them, and the export
  would credit the stage with that run.
- A parameter file (`params.yaml`) gets no hash in the record, since one
  file serves several stages: `params-match` says every value the stage
  tracked is still in it, `params-changed` that one is not.
- Do not edit `dvc.lock` by hand, including to tidy whitespace. DVC wraps
  long commands there and leaves trailing spaces; if a whitespace check
  rejects the file, exclude `dvc.lock` from the check.

## What Mycelium records

After each run, `.living/log/declared-steps/` holds one record per
`dvc.yaml` (under `dvc/`) or Snakemake rule (under `snakemake/`). Each
lists the steps the tool ran, the analysis each belongs to, and each input
and output with its sha256 and a `hash_status`:

- `matches-run`: the tool recorded this same content for the run (DVC's
  md5 in `dvc.lock`, Snakemake's input checksum). It is as good as the
  tool's own record: DVC hashes a stage's files after its command ends, so
  an input edited while the stage ran would match too.
- `at-export`: the tool kept no hash to compare (Snakemake outputs, large
  Snakemake inputs, DVC parameter files), so the hash is the file when it
  was exported. A Snakemake output must still have the mtime Snakemake
  recorded for it, and an input must be older than its job.
- `changed-since-run`: the file changed after the run (for Snakemake, it
  is newer than its job); rerun the step.
- `missing`, `directory`, `linked` (a symbolic link on the path, such as a
  data folder linked to shared storage: never read), `external`,
  `outside-repository`, `unresolved`: no hash.

Records are never removed by an export. A step stays when its files are
gone from this checkout, since it may be a collaborator's; its files are
then `missing` (or `changed-since-run`), and it is vouched for again if
they come back as they were. A `dvc.yaml` that is not in this checkout (a
sparse checkout, a removed pipeline) keeps its record, and the export says
so; so does a stage missing from `dvc.lock`. A record git tracks but this
checkout left out is not recreated, so a commit cannot replace it. To
retire a record for good (a stage renamed or moved, which the export warns
about), delete its file and export again.

If two clones change the same record, git reports a merge conflict in it,
and exports refuse to run until it is settled. Settle it with
`python3 .mycelium/helper.py export_declared_steps resolve <record>...`,
which keeps every step either side recorded, then `git add` the record and
export again. Never delete a conflicted record, or keep only one side: the
other clone's steps would be lost.

The lineage index reads these records beside its other sources:
`python3 .mycelium/helper.py lineage_index query --path <file>`
names the declared step that wrote a file (joined to the observed write of
the same bytes, or a `declared` write when no observation saw it, such as
a cluster job) and the steps that read it. Answer "where did this come
from" from that, and from the tool itself (`snakemake --detailed-summary`,
or `dvc.lock` and `dvc dag`).

Each `snakemake` or `dvc repro` call is also recorded as one event naming
its Snakefile or `dvc.yaml`, with the files it changed, and opens the
post-action reminder. After a DVC run that did not export, the reminder
also gives the export command. Running the exporter on its own opens
nothing.

When Stop accepts, it may add a `DECLARED STEPS NOTE` naming files this
session's commands wrote that no declared step lists, with those bytes.
Usually each is one of three things: the output of a declared run not yet
exported (export it), a kept result made outside the workflow (produce it
through a rule or stage, run it, and export), or scratch, including a
rule's `log:` or `benchmark:` file, which the records do not list (add it
to `.gitignore`). The note is advice and never blocks. It skips ignored
files, the tools' own files (`dvc.yaml`, `dvc.lock`, `*.dvc`, Snakefiles,
`*.smk`, `.snakemake/`, `.dvc/`), environment lockfiles such as `uv.lock`
and `pixi.lock`, and Mycelium's, and anything it cannot
judge: a write seen alongside another command, a moved file, a file changed
since it was written, or a declared record it cannot read or that this
checkout leaves out. A file is named once at the same content.
