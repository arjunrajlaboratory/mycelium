# Reduce shell interpretation in lineage and Stop checks

**Status** The immediate pre-architecture package ("Step 1") shipped on `main`
in PRs #297–#299 (`0.13.1`): the empirical audit
([`evidence-first-audit-2026-12-19.md`](evidence-first-audit-2026-12-19.md)),
the disposable `.mycelium/io/notes/` per-call note-hash sidecar (rejecting all
overlaps, including same-session), and the SHA-256-verified `.mycelium/helper.py`
launcher (`mycelium_helper.py`) are live. All four delivery steps below (1:
baseline and shadow comparison, 2: shared reconciliation, 3: one bounded bypass,
and 4: retiring redundant rules individually) remain proposed pending
post-Step-1 live session measurements. *(Historical starting point for the
original proposal: `codex/evidence-first-lineage`, commit `4185662`.)*

## Why this work matters

Two failures surfaced in a project that runs analysis, review and note taking
through shell wrappers.

1. A wrapper performed work and wrote a learning in one call. PostToolUse took a
   new baseline after the learning existed. Stop then asked for a learning again.
   The fix compares bounded note hashes from before and after the foreground call.
2. A shell preamble exported a variable or appended a literal log message. The
   extractor lost an unrelated binding for the bundled helper directory. It then
   reported an unreadable analysis script. Four sanitized replays produced seven
   warnings on 0.13.0 and zero after the fix. Those replays cover only these forms.

The immediate fixes preserve useful behavior, but each additional rule for shell
syntax expands the number of interactions we have to test. The next change should
make conclusions about files and workflow steps less dependent on how a command
was spelled. Measure success by the number of questions we can answer reliably
without interpreting shell syntax. A lower warning count alone is insufficient.

## Design

Use three sources in order of preference for the questions each can answer.

| Source | What it can establish | What remains uncertain |
| --- | --- | --- |
| 1. Structured records | A DVC or Snakemake declaration identifies intended dependencies. A matching output digest connects those bytes to a recorded step. A verified execution record can identify a run or cache restoration. | A matching lockfile alone cannot date a run or prove which files a process read. |
| 2. Direct observations | Pre and Post snapshots identify changes within the watched scope and stable hashes when available. A matching note change can satisfy the existing note policy. | A change during a call may have another writer. Unchanged bytes can hide a rewrite. Snapshots do not observe reads. |
| 3. Shell inference | The existing extractor can suggest scripts, arguments and candidate paths for uncovered questions. | A named path has no guaranteed direction. A shell guess cannot resolve conflicting hashes or certify a run. |

For example, suppose a wrapper runs a declared stage, writes an extra CSV and
records a learning. The declared output matches its recorded hash. The CSV is
an observed change with an unknown producer. The learning can satisfy Stop if
the call and note qualify. Keep the CSV visible as a gap even when Stop accepts
the learning. If the CSV is the only unresolved part of the call, retain the
legacy extractor for that call until it can be safely narrowed.

### Reuse the existing records

Read the [workflow design](declared-workflows.md), [observer design](lineage-observed-io.md),
[index design](provenance-index.md) and [claim verification rules](../claim-verification.md).
The implementation lives under `skills/core/scripts/` and `skills/core/hooks/`.

- Reuse `export_declared_steps.py` and the matching rules in `claim_declared_dag.py`.
  Reuse the path, digest and alias checks in `lineage_index.py`. Extract small
  shared functions if the index currently owns a rule needed at hook time.
- Keep `io_observer.py` responsible for call boundaries, scope, stable hashing,
  budgets and overlap. Pass a validated call context to consumers where feasible
  so that note recovery and lineage use the same interval.
- Reuse `extract_data_lineage.py` for joining observations and counting gaps.
  It already reconciles some `script-unreadable` warnings against clean observations
  and matching steps. Preserve its raw `skipped` records and existing exceptions.
- Keep `session_file_changes.py` and `mycelium-post-action.sh` responsible for
  work cycles. Keep claim access and verification decisions with their current
  owners. A quiet Stop supplies no additional evidence for a scientific claim.

### Build a small, deterministic decision function

Accept a normalized call, relevant declarations, available observations and optional
structured execution records. Return a per-artifact assessment plus unresolved
questions for the call. The function must work with an empty declaration set.
Use a derived view of existing records. Avoid another persistent ledger.

| Field | Contract |
| --- | --- |
| Identity | Scope by repository, host, host session, agent when present, and tool call or observation ID. Keep step and run IDs separate. Never join on a timestamp or basename alone. |
| Artifact | Repository-relative path, digest algorithm and value when known, hash status, and references to the original evidence. Preserve pre and post identities for deletion or replacement. |
| Declaration | Matching, absent, stale, conflicting or unknown. Require the existing verified path or alias and compatible exact digest for a match. |
| Execution | Ran, restored, skipped, failed or unknown. Attribute a specific step only with a validated record tying it to this invocation. Preserve partial writes after failure. |
| Observation | Changed, deleted, unchanged within scope or unknown. Carry completeness, overlap, scope and race information separately. |
| Decision | State which questions are answered, which need fallback, and why. Keep unresolved and conflicting evidence visible even when another question is settled. |

Deduplicate identical records. Retain contradictory records with an explicit
conflict. Use stable ordering. Replaying the same evidence must produce the same
result after the working tree changes. Never fill an absent historical hash from
today's file. Version any new serialized fields and test old readers and manifests.
Apply existing redaction and path restrictions before persistence. Do not persist
raw command strings, environments, note text or private absolute paths in new fields.

### Hook behavior

Capture inexpensive facts in Pre and Post. Declarations can arrive after Post.
Reconcile again at the existing session summary or index boundary when more
evidence is available. Keep Stop bounded to the session. No network, repository
index rebuild, workflow execution or unbounded journal scan in a hook.

Initially run the legacy extractor on every call it handles today. Run the new
decision function alongside it in an isolated replay. Record a proposed bypass,
its reason and every legacy fact that would have been lost. Only enable a bypass
when all required facts for the skipped operation are covered. Preserve existing
work detection, failure reporting, data-command tracking and claim checks.
When the parser only supports whole calls, any unresolved operation keeps the
whole call on the legacy path.

For the first bypass, prefer a single structured operation whose producer can
attest to the full operation and bind it to the host call. Verify the issuer,
repository, call identity, completion and scope. A receipt emitted by one helper
inside an arbitrary wrapper covers only that helper. Treat self-reported JSON,
a familiar filename, a command prefix and an empty diff as insufficient grounds
to exempt a wrapper. If no current producer can establish full coverage, report
that result and specify the missing producer contract before adding one.

Never execute a captured command to resolve variables. Keep fallback in
`extract_data_lineage_event.py`. Preserve uncertainty when it fails. Do not add a
growing list of harmless-looking shell fragments.

### Stop and note recovery

Use the existing work-cycle rules independently of lineage coverage. Compare
eligible notes across the matching foreground call before resetting the baseline.
A subsequent work call still requires a fresh note. Preserve existing treatment
of direct edits. Missing Pre, ambiguous concurrent writers including calls in
one session, foreign sessions, background work, truncated snapshots and unstable
hashes must not earn new automatic credit. Do not infer the order of operations
inside a wrapper from two snapshots. If ordering is required for a new rule,
require a sequenced record. Avoid making a new note mandatory for a read-only call.

## Delivery sequence and acceptance

1. **Baseline and shadow comparison.** Freeze sanitized fixtures and expected
   outcomes against `4185662`. Add the pure decision function and a replay report.
   Keep live hooks unchanged. Show results by host and workflow mode, including
   DVC, Snakemake and no workflow. Mark missing coverage explicitly.
2. **Shared reconciliation.** Route equivalent checks through the shared functions
   in separate commits. Compare Stop, manifests, index and claim verdicts.
   Document each intentional difference with a regression test.
3. **One bounded bypass.** Enable one verified class behind a reversible switch
   with legacy behavior as the default. Instrument actual heavyweight parser
   invocations. Demonstrate a nonempty supported class that avoids parsing,
   alongside near-miss examples that still parse. If this cannot be demonstrated,
   keep the bypass disabled and report the blocker.
4. **Retire redundant rules individually.** Remove a heuristic only after replay
   and cross-host tests show its remaining callers are covered. Document rollback
   and update the maintainer runbook. Leave changing defaults to a separate review.

Use generated fixtures in disposable repositories. Include these cases.

| Test | Required result |
| --- | --- |
| Review and note in one wrapper, followed by new work without a note | First cycle clears. The next cycle blocks. Duplicate Post delivery has no extra effect. |
| Four helper replays, lookalike helper and dynamic assignment | Fixed examples stay quiet. Unverified scripts keep their original scrutiny. |
| Exact output match, cached restore, no-op and stale lock | Distinguish a match from evidence of execution. Stale bytes stay unresolved. |
| Declared output plus undeclared write or deletion | Keep each artifact and preserve the unresolved change. |
| Two writers, reused IDs across sessions, late Post and missing Pre | No cross-credit. Late evidence reconciles once. |
| Hash cap, racing file, partial failure, malformed receipt and conflicting digests | Preserve uncertainty, failure and raw records. No new claim passes. |
| No workflow, old manifest and unavailable observer | Legacy fallback remains usable. No new setup requirement. |

Count distinct calls separately from skip records. Report total calls, eligible
calls, actual parser invocations, missing facts, unresolved outputs, false and
missed Stop blocks, and changed claim verdicts. Compare median and p95 hook time
on the same fixtures and machine with repeated runs. Investigate a p95 increase
over 10% before enabling the bypass. Require zero silently lost writes, false
claim approvals, missed required blocks or unexplained behavior changes. Review
every corpus difference. Include a rollback run that reads the same records.

## Starting checks

Follow the [develop skill](../../skills/develop/SKILL.md), [maintainer runbook](../maintainer-runbook.md)
and [cross-host checklist](../cross-host-review-checklist.md). From the repository
root in the development environment, start with these checks.

```sh
python -m pytest -q skills/core/scripts/test_io_observer.py \
  skills/core/scripts/test_post_action_helper_vars_and_debounce.py \
  skills/core/scripts/test_post_action_protocol_once_per_cycle.py \
  skills/core/scripts/test_extract_data_lineage_event.py
python tools/corpus_flip_check.py --base 4185662
python tools/develop_lint.py --base 4185662
```

Include the replay command, fixture provenance, result table, unresolved cases,
and exact tests run in the handoff. Distinguish simulated hook dispatch from
live host testing. Keep deployment and release outside this task.
