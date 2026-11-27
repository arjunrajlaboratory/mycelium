# Mycelium Threat Model

This file says what Mycelium defends and what it does not. Reviewers use it
to decide whether a finding matters. A finding outside it is declined; it
does not become a fix, a regression pattern, or an adversarial-matrix row.

Mycelium is a notebook and a set of lifecycle hooks that a researcher runs in
their own repository, with an agent working for them. It is not a sandbox,
an access-control layer, or an audit log that must hold up against the
person writing in it.

## 1. Who and what is trusted

- **The user**, and **the agent working for them**. Commands the agent writes
  may be unusual, but they are not written to deceive Mycelium.
- **The host** (Claude Code, Codex, Antigravity). A hook payload may be
  malformed, missing a field, or shaped differently in a new host version.
  It is not hostile.
- **Mycelium's own state, owned by the same user**: `.mycelium/` (the shared
  state directory, with each session's run directory inside it), `.living/`,
  and the global `~/.mycelium/knowledge/`. Assume these hold what Mycelium or
  the agent wrote, or an accidental corruption of it: truncated, partially
  written, stale, left by a crash, written by an older version, or changed
  by another session at the same moment. Do not assume someone swapped a
  file for a different kind of object on purpose.
- **The repository the user chose to work in**, including a `.living/` that
  collaborators committed. It has the trust the host's own "trust this
  folder" prompt gives it.

The user's working tree is trusted but not tidy. Expect what real research
projects contain: FIFOs, symlinks to shared storage, very large files,
unresponsive network mounts, hundreds of thousands of untracked files, and
names with spaces, quotes, a leading `-`, or bytes that are not UTF-8.
These are realistic inputs, and hooks must cope with them.

## 2. What Mycelium protects

This list is closed. Adding to it is a deliberate change to this file.

1. **No lost work.** Hooks and scripts never delete, truncate, or overwrite
   user data, user code, or notes the user or agent wrote. A machine update
   to a file that also holds authored text (`.living/` entries, session
   logs, guidance files, host settings) changes only Mycelium's own part,
   by atomic replacement, and a failed update leaves the original intact.
2. **No secrets in committed files.** Anything Mycelium itself writes to a
   path that gets committed (`.living/`, including the lineage manifests
   under `.living/log/data-lineage/`) passes the allowlist in
   `skills/core/scripts/lineage_redact.py`: a word is kept only on evidence
   that it is safe. Raw command text stays under `.mycelium/`, which
   initialization excludes from git. Repositories that use Mycelium may be
   public and a pushed secret cannot be recalled, so this property is not
   relaxed: any command text counts, however oddly shaped. It covers what
   Mycelium writes, not what a person or agent types into a note. Its
   accepted limits are under "Known limits of the allowlist" in
   `skills/core/references/data-lineage.md`.
3. **Hooks stay out of the way.** A hook never hangs, never crashes the
   host's turn, and never blocks, denies, or approves a tool call. Pre-tool
   hooks only observe. Post-tool hooks exit 0 when they fail and, where they
   can, leave a visible record of what they could not write. Stop is the
   only hook that can block. It blocks only the end of a turn, for a
   documented reason (work with no `.living/` update, or a finalization that
   failed and must be retried). Lock waits, reads, and scans are bounded.

## 3. The lineage contract

Lineage is not a fourth protected property. It is a design contract:

> A lineage record never asserts what was not established. What could not be
> determined is recorded as unknown or unresolved, with a reason a person
> can see. It is neither guessed nor dropped silently.

The detector does not have to understand every command. It has to be honest
about the ones it does not understand. A change to how lineage is captured
must keep section 2 and this contract, and owes nothing beyond them.

## 4. Out of scope

Each of these has been reported in past reviews. They are declined.

- **(a) A hostile local filesystem planted by the same user.** A symlink,
  hard link, or FIFO swapped into `.mycelium/` or `.living/`; a state file
  swapped for a link between a check and an open, or while a hook waited
  for a lock; a marker edited to point outside the repository. Anyone who
  can do this can already edit the notes, the data, and the hooks. An
  accidentally malformed state file, or one that another session changed,
  is different: it is in scope and the hook must fail safely on it.
- **(b) Command text written to fool the lineage detector.** For example
  `printf '; PY=python3'`, `hash -p` or a `PATH=` change before `cp`, an
  `exit` placed so that a zero status proves nothing, or
  `env -S 'echo prefix' python a.py`. The agent is trusted, and the record
  is kept for the user's benefit.
- **(c) Unusual but valid shell whose only consequence is a less precise
  record.** Rare quoting forms, option clusters, nested wrappers, runner
  modes nobody uses, `cp` flags outside the modelled set. Section 3 applies:
  record unknown or unresolved. "Handle it correctly" is not required.
- **(d) Other parties.** Another local account, root, malware, a compromised
  host, or a plugin bundle modified after installation.
- **(e) Authored content.** What the user or agent chooses to write in a
  note, commit message, or script.

## 5. Severity rule

A **realistic input** is one an agent or scientist would plausibly produce
in normal use, without trying to break Mycelium: something seen in a real
transcript (`tools/lineage_replay.py` replays them), or unsurprising in one.
A reviewer who claims P1 or P2 states the realistic input.

| Severity | Condition |
| --- | --- |
| **P1** | A realistic input leads to one of the three protected harms in section 2. For property 2, any command text is realistic. |
| **P2** | A realistic input makes Mycelium assert something false, or silently not do what its documentation says, with no protected harm. Or an unusual but innocent input leads to a protected harm. |
| **Note** | Imprecise or missing lineage on unusual input. Anything whose only effect is an unknown or unresolved record, a refusal, or a redundant reminder. Not a merge blocker. |
| **Declined** | Anything in section 4, whatever its consequence. |

When a P2 comes from unusual input, fix it by refusing that class of input
or recording it as unknown. Do not add a model of the one case.

## 6. How to use this file

- **Review prompts cite it.** Tell the reviewer to read `docs/threat-model.md`
  and report only P1 and P2 findings as section 5 defines them. The Codex
  recipe is in `docs/maintainer-runbook.md`, section 3.
- **Decline in one line**, for example: "Declined: outside
  `docs/threat-model.md` section 4(a), same-user state swap." A declined
  finding gets no code change, no test, no entry in
  `skills/develop/references/regression-patterns.md`, and no row in the
  adversarial matrix of `docs/cross-host-review-checklist.md`.
- **Change the model before the code.** If a declined class turns up in a
  real session, edit this file first, in its own change, and then fix it.

## 7. Existing behaviour stricter than this model

The code and review documents predate this file and defend against more
than it asks. Nothing below has been changed or removed; it is listed so the
maintainer can decide what to keep as defence in depth. Until then,
reviewers do not extend these defences or hold new code to them.

- **Symlinked state is refused outright.** State preparation
  (`skills/core/hooks/mycelium_hook_state.py`) turns session tracking off
  when `.living/` or `.mycelium/` is a symlink or contains one, and
  initialization and migration reject symlinks in managed targets. This
  also refuses a user who links `.living/` to shared storage on purpose.
- **State files are opened as if hostile.** `O_NOFOLLOW` and nonblocking
  opens of state files in the hook library, `io_observer.py`,
  `mycelium_locks.py`, `finalize_handoff.py`, `finalize_session_log.py`,
  `access_note.py`, and `extract_data_lineage.py`. The hook library's
  unrecorded-events channel also walks through directory descriptors and
  requires a single link (`st_nlink == 1`). Nonblocking opens of files in
  the user's working tree are in scope (section 1) and are not listed here.
- **Checklist items** (`docs/cross-host-review-checklist.md`): the symlink
  rejection item in section 3; in section 8, the items on symlink
  redirection, pointer refreshes rejecting links, state files that are
  "corrupt or attacker-controlled" (the corrupt half is in scope), and
  non-symlink crash-recovery sources. Matrix rows: "`.mycelium` or
  `.living` is a symlink outside the project", "The abandoned raw-lineage
  event path is a nonempty directory or other non-regular object", and
  "Active-log marker points outside `.living/log`".
- **Regression patterns** (`skills/develop/references/regression-patterns.md`):
  24 (runtime state assumed to be a regular file); in 45, the single-link
  and `O_NOFOLLOW` requirement that closes the #137 recurrence, and the
  first class of the #139 recurrence (`hash -p`, `PATH=`, `CDPATH`, a moved
  symlink, a FIFO swapped in after a stat), which is section 4(b) input.
  Its conclusion still holds: claim from an allowlist, stop at anything else.
