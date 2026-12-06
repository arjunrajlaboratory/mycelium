# Declared workflows: offering Snakemake or DVC at setup

Status: 2026-11-30. Phase 1 shipped in 0.11.0, except the two items marked
"deferred" in its table. Phase 2 is being implemented on
`feat/declared-workflows-phase2`, to the design below; phase 3's Stop
note is on `feat/declared-workflows-phase3`, and its other items are
proposals. The statements
about what each tool records were checked by running a two-step example
(plus one 3 MB input) in Snakemake 9.27.2 and DVC 3.67.1 on macOS; see
"What the trial showed". Cluster runs, Windows, and R were not tried.

## Summary

Mycelium learns what an analysis read and wrote by inferring it from the
command and the script. The mature tools do not infer: the step's inputs
and outputs are declared, and the tool runs the step. This proposal lets a
repository choose a declared workflow tool at setup, tells the agent how to
use it, and brings the tool's record into the provenance schema that
Warrant reads. A repository that chooses none keeps today's recorder (later
the plain splitter in `lineage-plain-recorder.md`).

Three phases:

1. **Offer and guidance.** Small: one script modelled on
   `setup_linters.py`, one reference guide, a few lines in three skills.
2. **Declared steps in the provenance record.** Moderate: a reader for each
   tool's record, two additive schema changes, a third source for the index.
3. **Checks and clean-up.** Optional, later.

## Why

- **The agent already knows the inputs and outputs.** It wrote the script.
  Declaring them costs it a few lines.
- **Projects already repeat steps.** In a replay of Codex sessions from ten
  projects, 623 distinct scripts account for 1,728 script runs.
- **Inference comes up empty.** The current detector finds an input for
  about a third of script runs. For a `snakemake` call it records the
  Snakefile as the script and cannot see the steps inside.
- **Warrant needs the record.** A declared step states its inputs and
  outputs outright, which is a stronger basis for a check than an
  inferred candidate.
- **The declaration is useful on day one.** The tool reruns only what is
  stale. One existing Mycelium project already has a small Snakefile.

## Phase 1: offer and guidance

### The setup question

Asked once per repository, during `/mycelium:core` initialisation, next to
the linter question (step 4a):

> How should this repository track analysis steps?
> - **Snakemake**: rules with declared inputs and outputs. Standard in
>   genomics; handles cluster runs.
> - **DVC**: stages with declared dependencies and outputs, recorded with
>   content hashes in a committed lock file. Lighter; tracking only.
> - **Neither**: Mycelium records what it can infer.

If the repository already has a `Snakefile` or `dvc.yaml`, propose that
tool. Otherwise present the three without pressing; "neither" is a normal
answer for a small or exploratory project.

The answer is stored in `.living/workflow.json` (committed, so
collaborators share it) by a new `setup_workflow.py` with the same
interface as `setup_linters.py`: `status` exits 2 when undecided, and
`choose snakemake|dvc|none` records the answer. Every error exits 3, so it
cannot be mistaken for "undecided". A repository set up before this
existed is asked the first time the `analyze` skill runs. Installing the
tool is left to the agent and recorded in `ENVIRONMENTS_INSTALLATIONS.md`.

### What the agent does differently

One rule, stated in the `analyze` skill and detailed in a new
`skills/core/references/workflow-guide.md`:

> When a workflow tool is chosen, every kept result comes from a declared
> step, and the step is run through the tool.

- **Kept result**: a file under `analysis/<name>/outputs/` or
  `data/processed/` that a report, a registered value, or a later step
  uses. Looking at a file, a quick one-liner, and scratch work are exempt.
- **Declare every input**: data files, the script itself, and config
  files. Declaring the script makes a code change mark the step stale.
- **Declare every output**, including `outputs/numbers.json` from
  `register_value` and `outputs/access.json`. Only one step per analysis
  may write each of those two files (see the guide).
- **Run through the tool**: `snakemake <target>` or `dvc repro <stage>`,
  not `python script.py`.
- **Layout**: one workflow file per analysis
  (`analysis/<name>/workflow.smk` included from a root `Snakefile`, or
  `analysis/<name>/dvc.yaml`). Exact layout to be confirmed against real
  runs in the guide.
- **DVC outputs are declared with `cache: false`** unless the user wants
  DVC to version the data. In the trial this left outputs as plain files
  and added no `.gitignore` entries.
- **DVC stages set `wdir` to the repository root**, so paths read the same
  as everywhere else in Mycelium, and are run with
  `dvc repro analysis/<name>/dvc.yaml` or `dvc repro -P`. A bare
  `dvc repro` fails when there is no root `dvc.yaml`.

### Files touched

| File | Change |
| --- | --- |
| `skills/core/scripts/setup_workflow.py` (new) | `status` / `choose`, writes `.living/workflow.json` |
| `skills/core/scripts/test_setup_workflow.py` (new) | mirrors `test_setup_linters.py` |
| `skills/core/references/workflow-guide.md` (new) | the rule above, one worked example per tool, what not to declare |
| `skills/core/SKILL.md` | init step 4b: the question |
| `skills/core/scripts/init_repo.py` | one more "next steps" line. (`init_repo.py` writes no root `.gitignore`, so the guide tells the agent to add `.snakemake/`.) |
| `skills/core/references/antigravity-init.md` | the same question for that host |
| `skills/analyze/SKILL.md` | check `setup_workflow.py status` once per session; the rule, pointing to the guide |
| `skills/report/SKILL.md` (deferred) | figures and tables a report uses come from declared steps when a tool is chosen |
| `skills/core/scripts/io_observer.py` | add `.dvc` to `EXCLUDED_DIR_NAMES` (`.snakemake` is already there), so a DVC cache is not walked |
| `skills/core/scripts/extract_data_lineage_event.py` (deferred) | recognise `dvc repro` as a run, as `snakemake` already is |
| `README.md`, `CHANGELOG.md` | one short section and an entry |

To check during implementation: that `validate_structure.py` accepts a root
`Snakefile`, `dvc.yaml`, `dvc.lock`, `.dvc/` and `.dvcignore`; that session
accounting at Stop does not count `.snakemake/` or `.dvc/` contents as
session work or spend its fingerprint budget on them; and which
doc-contract tests pin the skill text being edited.

Phase 1 changes no hook and no recorded field. It is safe to ship alone,
and is the "small additions to existing skills" part.

## Phase 2: declared steps in the provenance record

Warrant validates against `skills/core/references/provenance-schema.json`.
It should keep reading one schema whatever produced the record, so the
tool's record is translated into Mycelium's, not handed to Warrant as is.

### Where each tool keeps its record

- **DVC** writes a `dvc.lock` beside each `dvc.yaml`: for each stage, the
  command and every dependency and output with an md5 and a size,
  whatever the file's size. It is meant to be committed.
- **Snakemake** writes one JSON file per output under
  `.snakemake/metadata/` (file name is the base64 of the output path):
  rule, inputs, the shell command, start and end times, and sha256
  checksums of inputs. A 3 MB input got no checksum, and outputs are never
  hashed. The folder is not committed, and the format carries its own
  version number (`record_format_version: 6`). `snakemake
  --detailed-summary` prints the same edges as a table.

### What the trial showed

- **Both tools did the job.** Each ran the two steps, skipped them when
  nothing had changed, and reran exactly the affected steps after an edit
  to a script or to the raw data.
- **One step record from both is practical.** A 50-line prototype read
  `dvc.lock` and the Snakemake metadata into the same shape, hashing each
  file once for md5 and sha256. Where the tool's own hash matched, the
  entry is marked as the content the step used; an input edited after the
  run came out as `changed-since-run`.
- **Snakemake's `onsuccess:` handler ran** after a successful run, so an
  exporter can be triggered from the Snakefile.
- **Today's detector sees a Snakemake run as one event** with the
  Snakefile as its script and no inputs or outputs, and opens a
  bookkeeping cycle for it.
- **Today's detector does not see a DVC run at all**: `dvc repro` leaves
  no event and opens no bookkeeping cycle (a `run.sh` that calls it is
  seen as a wrapper run). Recognising `dvc repro` directly is deferred;
  until then the guide tells the agent to do the bookkeeping unprompted.
- **`dvc init` stages its own files in git** (`.dvc/config`,
  `.dvc/.gitignore`, `.dvcignore`). Snakemake does not ignore
  `.snakemake/` for you.
- **`dvc.lock` folds long commands across lines.** A line-by-line reader
  would break; it needs a real YAML parser.
- **The two tools together are a 230 MB install.**

### Design

Decided 2026-11-30, when phase 2 started.

1. **A step record per workflow file or rule, committed beside the
   manifests.** `export_declared_steps.py` writes one file per DVC
   `dvc.yaml` (`.living/log/declared-steps/dvc/<encoded path>.json`) and
   per Snakemake rule (`.../snakemake/<rule>.json`): tool, step name,
   workflow file, the step's analysis (the `analysis/<name>/` folder
   holding its outputs, else `_repository`), and each input and output
   with its sha256, size and how far that hash can be trusted (below). No
   command text or parameter values: the workflow file holds the
   declaration, and committed records keep commands only after redaction,
   which the exporter cannot do. The record lives under `.living/log/` and
   not in `outputs/`, so a DVC stage that declares a whole folder cannot
   delete it and the rule that every kept output comes from a declared
   step does not apply to it. A file is written only when its content
   changes, with no export time, so rerunning the exporter without a new
   run leaves git clean.

   *Why per workflow file or rule, not per analysis* (changed after three
   review rounds): with records per analysis, a step could move between
   files, so a failure part way, a sparse checkout, or a merge across
   checkouts could lose it, and every fix exposed another case. A step
   cannot leave its workflow file or rule, an export rewrites only its own
   tool's records, each from its own source, and nothing is ever removed.
2. **One exporter for both tools, run with the project's Python.**
   DVC: read each `dvc.yaml` and the `dvc.lock` beside it (the root and
   `analysis/*/`). Lock paths are relative to the stage's `wdir`, which
   only `dvc.yaml` records. The YAML parser is the one DVC itself installs
   (`ruamel.yaml`, else PyYAML); the index never parses YAML. Snakemake:
   read `.snakemake/metadata/`, one record per output; outputs of one job
   share `rule` and `job_hash` and become one step. Records marked
   `incomplete` (in the record or under `.snakemake/incomplete/`), and
   records whose output no longer exists, are skipped. Paths through a
   symbolic link, or outside the repository (an absolute `wdir`), are
   never read.
   The exporter runs from the plugin through `.mycelium/plugin-root`, never
   from a copy in the project: a copy goes stale, and the detector counts a
   project script as an analysis run (it trusts only the plugin's own
   helpers), so a by-hand export would reopen the post-action reminder. A
   clone without Mycelium skips the export. It writes nothing outside
   `.living/log/declared-steps/`.
3. **How far a hash is trusted** (`hash_status` of each file):
   - `matches-run`: the tool recorded this content for the run (DVC's md5,
     or Snakemake's input checksum, equals the file now), so the sha256 is
     the content the step used or wrote.
   - `changed-since-run`: the tool recorded different content.
   - `at-export`: the tool kept no hash to compare (Snakemake outputs,
     Snakemake inputs above its checksum size limit, DVC parameter files),
     so the sha256 is the file at export time. A Snakemake output must
     still have the mtime Snakemake recorded as its end time, and an input
     must be older than its job's start; otherwise it is
     `changed-since-run`, so a hand edit after the run is never credited
     to the rule.
   - `params-match` / `params-changed`: a DVC parameter file, never
     hashed, since one file serves several stages each tracking its own
     keys; whether every value the lock tracked is still in it.
   - `missing`, `directory` (a declared folder; not hashed), `linked`,
     `external`, `outside-repository`, `unresolved`, `unreadable`.

   `snakemake --touch` and `dvc commit` rewrite the tool's record without
   running anything, and the exporter cannot tell. The guide's `onsuccess:`
   handler skips `--touch` runs; the guide forbids both for marking results
   current and says to rerun if they were used.
   DVC 2 lock entries without `hash: md5` used a line-ending-normalised md5,
   which proves no exact bytes: such an entry is always `at-export`.
4. **Merging, so one checkout cannot erase another's record.** DVC's lock
   is committed, so a workflow's record is rewritten from it; a recorded
   stage the lock lacks (an older lock restored) is kept and checked
   against the files, and a workflow with no lock, or not in this checkout
   (a sparse checkout, a removed pipeline: the export warns), keeps its
   record. A record git tracks but the checkout left out is never
   recreated. Snakemake's
   metadata is local and covers only what ran in this checkout. Within a
   rule's record, a job is known by its set of outputs:
   - a recorded job is replaced only by this checkout's job with the same
     outputs, every one that exists still as that job left it
     (`matches-run` or `at-export`); a deleted `temp()` output keeps its
     place in the set, since Snakemake keeps its metadata. A local job that
     fails that never stands beside the recorded one;
   - otherwise the recorded job is kept, and its hashes are checked against
     the files (the same path checks as the tool's): a changed file is
     `changed-since-run`, a missing one `missing`, and the hash it vouched
     for moves to `recorded`, so a file put back as it was is vouched for
     again. It is never dropped, since its files may be a collaborator's;
     deleting the record file and exporting again retires it.

   Exports of one checkout take turns under a lock in `.mycelium/`. A
   Snakemake job with several outputs is named by its first output and a
   short hash of them all. A merge conflict in a record is settled by
   `export_declared_steps.py resolve`, which keeps every step either side
   recorded;
   a renamed or moved stage keeps its old step, with a warning, until its
   record is deleted.

5. **Triggering, off the hook path.** Snakemake: the `onsuccess:` handler
   in the main Snakefile calls the exporter, never failing the run if it
   is missing. DVC: the command that runs `dvc repro` (`run.sh`, or the
   agent) runs the exporter after it. Nothing is added to PostToolUse or
   Stop.
6. **The index reads step records as a third source**, beside manifests
   and observation stores. A declared input becomes a read with
   `source: "declared"`. A declared output whose sha256 matches an observed
   write at the same path is joined to it: the write keeps its observed
   evidence and gains the step (`declared_steps`, each keeping its own
   `declared_hash_origin`). A declared output with no matching observation
   becomes a write with `evidence: "declared"`, which, like an inferred
   write, never supersedes anything on its own. The join needs exactly
   one observed call with those bytes at that path, whose recorded event
   ran the tool on a workflow file, and is still a content match: an event
   query lists such writes as `matching_writes`, apart from the step's
   own. A matching `cp` never stands in for the step's run. Entries with no
   repository path (`unresolved`, `external`, `outside-repository`) are
   left out; a record folder behind a link is not followed.
7. **Warrant can read either.** The step record gets its own stable entry
   point in `provenance-schema.json` (`declared_steps`), and the index's
   query results carry the joined steps. Whether Warrant reads committed
   records or the index, it sees declared steps; manifests are unchanged.
8. **Additive schema changes only:** `declared` joins the `source` values
   of a file record; `declared_steps` is a new definition; `hash_origin`
   gains `declared-tool-verified` and `declared-at-export`; an index write
   may carry `declared_steps` and `evidence: "declared"`. No existing field
   changes meaning.
9. **`dvc repro` counts as an analysis run** for the post-action reminder,
   as `snakemake` already does (the phase 1 leftover), as do `dvc exp run`
   and `dvc stage add --run`. In a repository that chose a tool, a DVC run
   whose command did not export gets the export command in the reminder.
   `dvc queue start` is not detected: its runs happen later, in DVC's
   workers. A `wdir` changed without a rerun is read against the new
   folder, as DVC itself does; the guide says to rerun first.

Roughly: the exporter (300 to 400 lines with tests), the index source (100
to 200), the detector change, the schema and its documentation.

## Phase 3: checks and clean-up

- **Advisory at Stop**, warn-only like the access note: a kept output
  changed in this session and no declared step lists it. Implemented on
  `feat/declared-workflows-phase3` (`declared_note.py`). Scope, decided
  2026-12-04: any file a session's observed command created, modified or
  rewrote that git does not ignore, not only files under an `outputs/`
  folder, since a kept result can live anywhere and `.gitignore` is the
  project's own statement of what is scratch. A file counts as declared
  when a record lists its path with no hash (a folder, a linked or missing
  file), lists a folder above it, or vouches for the same bytes
  (`matches-run`, `at-export`, or the `recorded` hash of a
  `changed-since-run` entry), compared case-folded. Only observations the
  observer saw alone count, and a rename candidate drops its paths. The
  note says nothing when any record is unreadable or malformed, when git
  tracks a record the checkout leaves out, when the file's identity
  changed after it was observed, or when git cannot answer within its time
  limit. Known gap, accepted: Snakemake `log:` and `benchmark:` files are
  not in the records, so the note names them until they are ignored; the
  guide says so.
- **Staleness for reports**: `check_report_values.py --explain` can say
  which declared step produced a stale source and what to rerun.
- **Remove the runner models** (`snakemake` profiles, `sbatch` headers)
  from the detector, as `lineage-plain-recorder.md` already proposes. With
  step records they have no job left.

## Fallback

A repository that answers "neither", or work that is not a declared step,
is recorded as today. The plain splitter replaces the shell interpretation
there on its own schedule. Its inputs carry an `inferred-*` source, so a
reader can always tell a declared edge from an inferred one.

## Open questions

1. **What does Warrant read?** Settled by design point 7: the step record
   is its own schema entry point and also reaches the index, so either
   reader sees it.
2. **Should the offer recommend a tool?** Proposed: neutral, except when a
   workflow file already exists.
3. **Which tool for whom.** Snakemake fits the field and cluster work. DVC
   fits provenance better: its lock file is committed and already carries
   content hashes, so its exporter needs no run-time hook.
4. **Cluster jobs.** Outputs that appear after the Bash call returns are
   invisible to the observer. A step record still covers them, which is a
   reason to prefer declaration for cluster work, but the exporter must run
   when the jobs finish.
5. **Reading YAML.** Settled by design point 2: the exporter runs with
   the project's Python and DVC's own YAML parser.
6. **Small-input checksums in Snakemake.** For a large input the exporter
   can only hash the file as it is at export time, so it cannot tell
   whether the file changed between the run and the export. Running the
   exporter from `onsuccess:` keeps that gap short.
7. **Declared is not verified.** A script can read a file its rule does
   not list. Neither tool checks reads by default; neither does this.

## Suggested order

1. Done: both tools run on a two-step example (see "What the trial
   showed"). Still to try: an R step, a cluster run, and a real project.
2. Done: phase 1, shipped in 0.11.0, with live runs on Claude Code, Codex,
   and Opus 5.5 sessions.
3. Phase 2, both tools in one branch: the exporter, the index source, the
   schema, `dvc repro` recognition.
4. Phase 3 as needed.
