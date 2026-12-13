---
name: develop
description: >
  Develop, refactor, or review the Mycelium plugin itself across Claude Code and
  Codex. Use for shared skills, plugin manifests, lifecycle hooks, installers,
  migrations, session accounting, shell execution detection, data lineage, or
  cross-host compatibility changes in the Mycelium source repository. Apply
  branch-wide error-pattern review, TDD, compatibility checks, and real-host
  smoke testing. Do not use for maintaining an ordinary Mycelium-enabled
  project, performing scientific analysis, or responding to an existing Codex
  PR comment (use codex-review for that).
---

# Mycelium Development

Resolve paths in this skill relative to the Mycelium plugin root, two
directories above this `SKILL.md`. Resolve project paths relative to the source
checkout being changed.

Use this workflow to keep changes correct as a system on both supported hosts.
Most Mycelium defects fall into seven risk families, and the expensive ones
were found by reviewers one input at a time, after the code was written. This
workflow applies the known patterns before the code is written and stops
review loops that are not converging.

Before editing, read `references/risk-families.md`, the index at the top of
`references/regression-patterns.md`, and in full the patterns listed for each
family the change touches. Read the matching sections of
`../../docs/cross-host-review-checklist.md`. Read the whole checklist before
declaring the change ready: it is the release gate, and the regression
patterns explain why its most important checks exist.

## Workflow

### 1. Establish the release-candidate scope

- Record the branch, working-tree state, merge base, exact head, and PR base.
- Account for every local change. Preserve unrelated and untracked user files.
- Review `base...head`, not only the newest commit.
- Classify each affected behavior as shared, Claude-only, Codex-only, or
  packaging/discovery. Shared behavior must remain host-neutral.
- Write down the invariants the change must preserve before designing the fix.

### 2. Pass the design gate

Name every risk family the change touches (A imitated grammar, B unproven
pass, C path identity, D state ordering, E drifted copies, F host and
platform, G unbounded work). For each one, write the design decisions that
`references/risk-families.md` lists into the plan or PR description before
writing code. In particular:

- For A and B, name the adversary and what is out of scope, the exact
  supported input, and which way the code may fail. Input outside the
  supported grammar is refused or reported as unverified; it is never another
  special case.
- For B, state the result for every input when it is absent, partial,
  malformed, or stale. None of these may pass.
- For E, name the canonical location of each rule the change states.

Estimate the size of the fix. If the implementation grows a new subsystem to
fix a few-line defect (one fix grew about twenty helpers), stop and revisit
the design with the user before continuing.

### 3. Reproduce with a red test

- Add the smallest regression test that fails for the actual reason, then run it
  and capture the expected failure.
- Test the externally visible contract, not an implementation accident.
- For mutation workflows, assert the complete failure boundary: original bytes,
  permissions, unrelated configuration, and absence of earlier partial writes.
- For parser fixes, add paired positive and negative cases. Include quoting,
  wrapper, cwd, exit-status, or shell-structure neighbors that distinguish the
  intended behavior from a false positive. Take them from the family's attack
  list, not only from the reported input.
- For lifecycle fixes, test retry, cleanup, and concurrency where relevant—not
  only the happy path.
- For a pure classifier or parser function (a command, path, or document in;
  a decision out), add each reported input and each attack-list input to its
  corpus under `skills/core/scripts/testdata/corpora/`. The corpus outlives the
  branch, so every later change is checked against every earlier reviewer's
  input.

If a focused test cannot run because the environment lacks a dependency,
bootstrap it outside the repository or report the constraint. Do not claim a
red/green TDD cycle without observing both states.

### 4. Generalize the defect pattern

Name the underlying mistake in one sentence and the risk family it belongs to.
Then sweep in two directions:

- **Siblings:** the same mistake at other sites. Search every branch-touched
  module for the pattern, then unchanged code if the pattern may be systemic.
  Look for duplicated logic in particular (a second skip list, a second
  atomic writer, a second copy of a rule): fix every copy or merge them.
- **Neighbours:** other inputs that reach the same code. Run the family's
  attack list against the fixed function, not only the reported input.

Reason about each match; do not rewrite false positives. Fix all in-scope
instances in the same pass and record the search coverage.

If the finding exposes a new review category, add it to the cross-host checklist
and its adversarial matrix. A repeated error pattern belongs in
`references/regression-patterns.md` as well, listed under its family in the
index.

### 5. Implement the narrow cross-host fix

- Keep host payload decoding and emission at explicit boundaries.
- Preserve user-authored guidance, hooks, settings, and `.living` content.
- Preflight every source and destination before the first write in a multi-file
  operation.
- Reject linked or escaping managed paths before reading or writing them.
- Use atomic replacement for durable state and preserve existing permissions.
- Preserve active retry evidence until the transaction is actually accepted.
- Do not embed versioned cache paths or developer-machine paths in packaged
  configuration.
- Reuse the shared helpers that `references/risk-families.md` names
  (`mycelium_guards.py` for verdicts, file identity, and deadlines;
  `mycelium_locks.py` for locks and atomic writes; `io_observer.read_shell`
  and `markdown_fences.py` for parsing) instead of writing a local copy.
- When resolving a merge conflict, compare the merged behaviour with the
  default branch for each conflicted hunk. Conflict resolutions have silently
  reverted behaviour on the default branch.

Avoid opportunistic cleanup that expands the branch beyond the named defect
pattern.

### 6. Run the test ladder

Run from narrowest to broadest:

1. New regression tests.
2. The touched module's test file or hook harness.
3. `python3 tools/corpus_flip_check.py --base origin/main`. When anything
   under `skills/core/scripts` changed, it runs every corpus input through the
   base and candidate versions and lists each changed answer (a hang or a
   crash is an answer too). It exits 1 whenever an answer changed, including
   on purpose, so record each change and its reason in the PR. Every "was True, now
   False" change in a check where a miss is worse than a false alarm needs a
   stated reason; a fix that changes answers nobody reported is a regression
   until shown otherwise.
4. `python3 tools/develop_lint.py --base origin/main`, which flags text
   comparison of paths, new local atomic writers, and rule sentences copied
   between documents on the branch.
5. All Python compatibility tests under `skills/core/scripts`, excluding the
   separately provisioned knowledge-map tests when required.
6. `test_stop_hook.sh`, `test_hooks_stress.sh`, and
   `test_integration_stress.sh` for lifecycle changes.
7. Fresh initialization plus `validate_structure.py` in a temporary repository.
8. Manifest, skill metadata, executable-bit, JSON/YAML, diff, and documentation
   checks represented by CI.

Run the new and touched tests on the Python floor (3.10, or CI's 3.11), not
only the newest local Python, and run touched hooks under macOS `/bin/bash`
3.2 when the change is in shell. Local and CI platforms have disagreed often.

Run `git diff --check` and inspect the final diff after tests. A command sequence
whose last command passes does not prove earlier commands passed; retain each
exit status or use a fail-fast runner. Never judge a suite from output piped
through `tail` or `grep`; read pytest's own exit status. A test that fails
intermittently is a defect to root-cause, not a pre-existing condition to
ignore: a real lock livelock once hid behind a test dismissed as flaky. When
rewriting a test, reintroduce the original bug and confirm the new test still
fails.

### 7. Review adversarially before asking for external review

Before the first Codex or other external review, run one fresh-context
reviewer (a subagent) on `base...head`. Give it the design decisions from
step 2, the attack list of every touched family, and the corpus, and ask it
to find inputs that break the stated contract. Do not give it your own
conclusions. Fix what it finds the same way as an external finding (steps 3
and 4). This is cheaper than an external round and removes most first-round
findings.

### 8. Count review rounds and stop when they do not converge

Keep a table of review rounds: for each round, its findings by risk family
and module, and whether any finding was caused by the previous round's fix.
Stop patching and return to the design gate when any of these hold:

- Two consecutive rounds produce findings in the same family and module.
- A round finds a defect that the previous round's fix introduced.
- The fix has grown well beyond its estimated size.

Returning to the design gate means changing a design decision, not adding the
next case: narrow the supported grammar and refuse the rest, require positive
proof instead of accepting by default, use the real tool or an observed effect
instead of a prediction, or downgrade a blocking check to a warning. Tell the
user the loop was stopped and which decision changed. State the design
contract in the next review prompt (for example, "refusing exotic input is
intended"). After a redesign, stop requesting rounds once every remaining
finding is outside that contract; reviews of trust and emulation code find
narrower issues forever.

### 9. Exercise real hosts when the boundary changed

Use `$mycelium:lifecycle-audit` when changes touch plugin installation,
discovery, dispatch, lifecycle hooks, lineage, or host payloads. Unit tests that
invoke hook scripts directly do not prove automatic host dispatch, and live
runs have repeatedly found defects that several clean review rounds missed.

Verify the installed artifact is the exact candidate under test, and do it
**before** launching the host process. The Claude plugin cache is keyed on the
version string, so any content change under an unchanged version is served
stale and `claude plugin marketplace update` does not fix it — see
`references/regression-patterns.md` patterns 1 and 34 for the mechanism and the
refresh. Codex local development requires a cachebuster and reinstall into a new
task. Source and installed files must hash identically; report the file count
compared, not the version label. Run a Claude Code CLI smoke for shared or
Claude-facing changes. Keep environmental failures distinct from Mycelium
failures.

### 10. Close compatibility and documentation

- State whether existing Mycelium projects continue unchanged and whether an
  upgrade or migration is required.
- Update install, update, trust, restart, and migration instructions when their
  actual interface changes.
- Update the changelog for user-visible behavior.
- Re-run the complete gate on the exact final tree after documentation and skill
  changes.

Do not commit, push, post review replies, or retrigger external review unless the
user authorized those outward actions.

### 11. Release, in this order

`docs/release-process.md` documents the gate. The ordering below is what makes
its results mean anything, and every step has been got wrong at least once:

1. **Merge first.** The gate's installed-artifact check compares against a
   published, installed version, so a candidate that is not on the default
   branch cannot satisfy it. Confirm the merge actually reached the default
   branch — see pattern 35 before stacking anything.
2. **Refresh and hash-verify the install.** Pattern 1's refresh, then the hash
   comparison. Skipping this makes every later step certify the wrong tree.
3. **Host audits, after the refresh.** `$mycelium:lifecycle-audit` on every
   host. The gate requires evidence for Claude Code, Codex and the
   Antigravity CLI (`agy`, headless, so run it yourself, including its
   approval A/B), and for the Antigravity App (the maintainer drives it when
   the App updates or the Antigravity PreToolUse hook changes) or a recorded
   `--waive-antigravity-app-audit REASON` naming the App version last
   audited. `--waive-host-audits REASON`
   waives them all and rejects any evidence alongside it. The gate also
   validates the Antigravity bundle with `agy`, so install the CLI first.
4. **Run the gate from a clean disposable clone.** It refuses a dirty or
   untracked tree with no bypass.
5. **Tag last**, only after the gate passes, and tag the exact commit the gate
   certified rather than whatever the default branch has moved to.

Version bumps live in their own `release/X.Y.Z` change: three-way agreement
across `.claude-plugin/plugin.json`, `.claude-plugin/marketplace.json`
(`metadata.version`), and the base of `.codex-plugin/plugin.json`, plus a fresh
`+codex.<timestamp>` cachebuster and a dated changelog section. Fold any
`## [Unreleased]` entries into that section — the gate only checks the dated
section *exists*, so entries left under Unreleased ship as missing release notes.

Operational gotchas, all of which have cost a full cycle:

- `release_gate.py` runs the ladder via `sys.executable`. Invoke it with the
  interpreter that actually has `pytest`, or the ladder fails on an import.
- `codex exec` blocks reading stdin; redirect `< /dev/null` for a
  non-interactive audit.
- Codex plugin hooks need an interactive trust step (trust, then restart)
  after every install: Codex pins each approval to a hash of the whole
  installed bundle, so a new cachebuster, a reinstall of the same tree, or even
  a `git status` inside an installed bundle that carries `.git` (it rewrites
  `.git/index`) invalidates it. A `codex exec` against untrusted hooks shows
  zero dispatch, which is an environment result, not a hook defect.
- On Codex 0.169.0 (one machine, 2026-11-15), trusting in terminal `/hooks`
  wrote only `trusted_hash` to `~/.codex/config.toml`, with no
  `trusted_content_hash`; `/hooks` then showed every hook as active while
  Codex skipped them all. The complete entries were written while the Codex
  desktop app was running, so approve from the desktop app (Settings → Hooks →
  From Plugins → Trust all, or the composer chip with only the
  `mycelium@mycelium` hooks selected → Allow selected; never approve other
  pending hooks along with them). With a local marketplace source, launching the desktop app
  re-copies the plugin from that marketplace source, so any change in that
  folder since the approval replaces the installed candidate and needs
  approval again—verify the installed hash after launching it.
- Keep the maintainer's `[marketplaces.mycelium]` on the GitHub source
  (`codex plugin marketplace add arjunrajlaboratory/mycelium`), never the
  working checkout: a local source copies uncommitted files into the install
  on every desktop-app launch. To audit a candidate:
  1. Fully quit the desktop app, and back up `~/.codex/config.toml`.
  2. Extract a `git archive` export of the exact candidate commit and bump the
     `+codex.<timestamp>` cachebuster in its `.codex-plugin/plugin.json` (the
     cachebuster above still applies; the reinstall below does not replace
     it). Then run `codex plugin marketplace remove mycelium` and
     `codex plugin marketplace add <absolute-export-path>`.
  3. Run `codex plugin add mycelium@mycelium` and hash the installed copy
     against the export before launching anything. Launch the desktop app and
     hash again before approving (the launch may refresh the install). Trust
     only the `mycelium@mycelium` hooks, then quit and relaunch it, and hash a
     third time. Then confirm that `hooks/list` for the audit project contains
     all thirteen `mycelium@mycelium` hooks, each `trusted`.
  4. Afterwards, switch back with `codex plugin marketplace remove mycelium`
     and `codex plugin marketplace add arjunrajlaboratory/mycelium`, run
     `codex plugin add mycelium@mycelium` again, and follow the README's four
     approval steps. Confirm with `codex plugin list --json` and `hooks/list`.
     Don't restore the whole config backup, which would drop trust entries
     and other changes the desktop app made during the audit. Use it only to
     compare.
- A GitHub-source install is not a pure export. It carries the snapshot's
  `.git/`, and on 0.169.0 (2026-11-22) the first app-server or desktop-app
  start added `.codex-marketplace-install.json` (source, ref, revision). That
  first start voided any approval given before it, so trust only after it.
  When hashing such an install against a `git archive` of the tag, ignore
  both on the install side, and drop the root `SKILL.md` from the archive
  side, since Codex does not copy it.
- So check trust before an audit with the app-server, not `/hooks`: run
  `codex app-server`, send `initialize`, the `initialized` notification, then
  `hooks/list` with `{"cwds": [<project>]}`. Every `mycelium@mycelium` hook's
  `trustStatus` must be `trusted`; `modified` means a stale or incomplete
  approval. The request is read-only.
- `timeout` does not exist on macOS. A wrapper that silently fails to run makes
  "no output" look like "no dispatch".

## What "ready" means

Do not call a change ready, ask for merge, or say a PR is done until all of
these hold, and show the evidence rather than asserting it:

- The design decisions from step 2 are written in the PR description.
- Every test command in step 6 has its own observed exit status of zero, on
  the exact final tree. The flip check and the development lint are the
  exception: they may exit 1 when every changed answer and every finding is
  explained in the PR.
- The pull request's own CI is green on its head commit. Read the checks; do
  not infer them. A stacked PR whose base is not the default branch gets no CI
  from the workflow, so run the CI steps locally and say so.
- For changes that reach a host boundary, a live host run on a hash-verified
  install has passed (step 9), or the PR says plainly that it has not.
- The PR records the review-round table, and no P1 or P2 finding is
  unresolved, unless the stopping rule fired, the design changed, and each
  remaining finding is outside the design contract stated in the PR. This is
  the same rule as the merge gate in the cross-host checklist.

## Review output

Report findings by severity and risk family, with file and line evidence. When
no actionable findings remain, say so explicitly and list residual risks or
unexercised host boundaries. For fixes, include the design decisions, the red
test, the sibling and neighbour sweep, the corpus flip-check result, final
test evidence with exit statuses, real-host evidence, the review-round table,
and compatibility impact.
