# Mycelium Threat Model

This file says what Mycelium defends and what it does not. Reviewers use it
to decide whether a finding matters. A finding it puts out of scope is
declined; it does not become a fix, a regression pattern, or an
adversarial-matrix row.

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
- **Mycelium's own state, owned by the same user**: the state directory
  (`.mycelium/`, or the directory inside the repository that
  `MYCELIUM_STATE_DIR` names, with each session's run directory inside it),
  `.living/`, and the global `~/.mycelium/knowledge/`. Assume these hold
  what Mycelium or the agent wrote, or an accidental corruption of it:
  truncated, partially written, stale, left by a crash, written by an older
  version, or changed by another session at the same moment. Do not assume
  someone swapped a file for a different kind of object on purpose.
- **The repository the user chose to work in**, including a `.living/` that
  collaborators committed. It has the trust the host's own "trust this
  folder" prompt gives it.

The user's working tree is trusted but not tidy. Expect what real research
projects contain: FIFOs, symlinks to shared storage, very large files,
unresponsive network mounts, hundreds of thousands of untracked files, and
names with spaces, quotes, a leading `-`, or bytes that are not UTF-8.
These are realistic inputs, and hooks must cope with them.

## 2. What Mycelium protects

This list is closed. Adding to it is a deliberate change to this file. The
three properties are requirements that reviewers hold a change to. They are
not a claim that all existing code meets them: section 8 lists known gaps.

1. **No lost work.** Hooks and scripts must not delete, truncate, or
   overwrite user data, user code, or notes the user or agent wrote. Many
   files hold authored text beside Mycelium's own (`.living/` entries,
   session logs, guidance files, host settings). An update to one changes
   only what the update is for, and a failed update leaves the original
   readable: write a replacement and rename it over the file, or append.
   One exception is designed. Stop replaces a session handoff that is
   missing, stale, or still incomplete after one blocked Stop with a
   generated one (`docs/cross-host-review-checklist.md`, section 4).
2. **No secrets in committed files.** Text captured from a tool call, such
   as a command line, reaches a committed lineage manifest
   (`.living/log/data-lineage/`) only through the allowlist in
   `skills/core/scripts/lineage_redact.py`, where a word is kept only on
   evidence that it is safe. Raw command text stays in the state directory,
   which Mycelium keeps out of git with a `.gitignore` it writes there.
   Repositories that use Mycelium may be public and a pushed secret cannot
   be recalled, so this property is not relaxed: command text of any shape
   counts, however odd or contrived. File names and paths are not treated
   as secrets; manifests and session logs record them as they are. The
   property covers what Mycelium writes, not what a person or agent types
   into a note. Its accepted limits are in the "Known limits of the
   allowlist" paragraph of `skills/core/references/data-lineage.md`.
3. **Hooks stay out of the way.** A hook must not hang, crash the host's
   turn, or block or deny a tool call. Pre-tool hooks only observe;
   Antigravity's answers `allow`, which leaves the decision to the host's
   own policy. A post-tool hook that fails loses a record, not the tool
   call, and leaves a visible note of the gap where it can. Stop is the
   only hook that can block. It blocks only the end of a turn, and says
   why: work with no `.living/` update, a handoff that needs rewriting,
   work it cannot yet account for (an event a hook could not record, or on
   Antigravity a command still running), or lifecycle state it could not
   lock, read, or finalize. Waits on locks, reads, and scans need a bound,
   because the registrations in `hooks/hooks.json` set no timeout.

## 3. The lineage contract

Lineage is not a fourth protected property. It is a design contract:

> A lineage record never asserts what was not established. When Mycelium
> detects an analysis run or a data command and cannot determine part of
> it, it records that part as unknown or unresolved, with a reason a person
> can see. It does not guess, and it does not silently drop a command it
> detected.

The detector does not have to understand every command. It has to be honest
about the ones it does not understand. A command it does not recognise as
analysis or data handling gets no record, which asserts nothing; the
accepted omissions are under "Limits" in
`skills/core/references/data-lineage.md`. A change to how lineage is
captured must keep section 2 and this contract, and owes nothing beyond
them.

## 4. Out of scope

A finding of kind (a), (b), (d) or (e) is declined. Kind (c) is at most a
note. Kinds (a) to (c) have each come up in past reviews.

- **(a) A hostile local filesystem planted by the same user.** A symlink,
  hard link, or FIFO swapped into `.mycelium/` or `.living/`; a state file
  swapped for a link between a check and an open, or while a hook waited
  for a lock; a marker edited to point outside the repository. Anyone who
  can do this can already edit the notes, the data, and the hooks. An
  accidentally malformed state file, or one that another session changed,
  is different: it is in scope and the hook must fail safely on it.
- **(b) Command text built to defeat the lineage detector.** Text that has
  no purpose in an analysis except to make the detector claim something
  false, for example `printf '; PY=python3'`, `hash -p` before a `cp`, or
  `env -S 'echo prefix' python a.py`. The agent is trusted, and the record
  is kept for the user's benefit. The ordinary forms of the same constructs
  (an `exit` guard, an exported `PATH`) are realistic input, and section 3
  holds for them. Secrets are the exception: property 2 covers command text
  of any shape.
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
An **unusual but innocent** input is valid and has a purpose of its own, but
is rare. A reviewer who claims P1 or P2 names the input and says which of
the two it is.

| Severity | Condition |
| --- | --- |
| **P1** | A realistic input leads to one of the three protected harms in section 2. Or command text of any shape puts a secret in a committed file. |
| **P2** | A realistic input makes Mycelium assert something false, or silently not do what its documentation says, with no protected harm. Or an unusual but innocent input leads to a protected harm or a false lineage claim. |
| **Note** | An unusual input whose only effect is lineage that is less precise, unresolved, or absent because the command was not recognised (section 4(c)); a refusal; or a redundant reminder. Not a merge blocker. |
| **Declined** | Anything in section 4(a), (b), (d) or (e), whatever its consequence, except the secrets case under P1. |

When a P2 comes from unusual input, fix it by refusing that class of input
or recording it as unknown. Do not add a model of the one case.

The merge gate's "no unresolved P1 or P2" counts P1 and P2 as defined here,
and a declined finding is resolved. A note is recorded in one line in the
pull request and accepted there, which is what the gate's "lower-priority
risk" item asks for.

## 6. How to use this file

- **Review prompts cite it.** Tell the reviewer to read `docs/threat-model.md`,
  report P1 and P2 findings as section 5 defines them, and list notes in
  one line each. The Codex recipe is in `docs/maintainer-runbook.md`,
  section 3.
- **Decline in one line**, for example: "Declined: outside
  `docs/threat-model.md` section 4(a), same-user state swap." A declined
  finding or a note gets no code change, no test, no entry in
  `skills/develop/references/regression-patterns.md`, and no row in the
  adversarial matrix of `docs/cross-host-review-checklist.md`.
- **Change the model before the code.** If a declined class turns up in a
  real session, edit this file first, in its own change, and then fix it.

## 7. Existing behaviour stricter than this model

The code and review documents predate this file and defend against more
than it asks. Nothing below has been changed or removed, and all of it
stays in force. The checklist items and matrix rows still apply, new code
that touches the same paths follows the same conventions, and a regression
is a failed checklist item. What this file changes is that a newly reported
case of kind 4(a) or 4(b) is declined: no new defence, pattern, or row. The
maintainer decides later what to keep as defence in depth. The list names
the main places and is not complete.

- **Symlinked state is refused outright.** State preparation
  (`skills/core/hooks/mycelium_hook_state.py`) turns session tracking off
  when `.living/` or `.mycelium/` is a symlink or contains one, and
  initialization and migration reject symlinks in managed targets.
  `README.md` describes this as protection against a repository-controlled
  path. It also refuses a user who links `.living/` to shared storage on
  purpose.
- **State files are opened as if hostile.** `O_NOFOLLOW` opens of state
  files, some of them also nonblocking, in the hook library,
  `io_observer.py`, `mycelium_locks.py`, `finalize_handoff.py`,
  `finalize_session_log.py`, `extract_data_lineage.py`, and others. The
  hook library's unrecorded-events channel also walks through directory
  descriptors and requires a single link (`st_nlink == 1`). Nonblocking
  opens of files in the user's working tree are in scope (section 1) and
  are not listed here.
- **Detector cases for section 4(b) input.** The `env -S` case (checklist
  section 5, its matrix row, and regression pattern 5) and quoted
  assignment text such as `printf '; PY=python3'`
  (`skills/core/references/data-lineage.md`, pinned by a test).
- **Checklist items** (`docs/cross-host-review-checklist.md`): the symlink
  rejection item in section 3; in section 8, the items on symlink
  redirection, pointer refreshes rejecting links, state files that are
  "corrupt or attacker-controlled", and non-symlink crash-recovery sources.
  Matrix rows: "`.mycelium` or `.living` is a symlink outside the project",
  "The abandoned raw-lineage event path is a nonempty directory or other
  non-regular object", and "Active-log marker points outside `.living/log`".
  Where one of these also covers accidental damage, such as a truncated or
  half-written file, that part is in scope.
- **Regression patterns** (`skills/develop/references/regression-patterns.md`):
  24 (runtime state assumed to be a regular file); in 45, the single-link
  and `O_NOFOLLOW` requirement that closes the #137 recurrence, and the
  contrived command forms in the first class of the #139 recurrence
  (`hash -p`, `PATH=`, `CDPATH`). Its conclusion still holds: claim from an
  allowlist, stop at anything else.

## 8. Known gaps against this model

Checking this file against the code found places that do not yet meet
section 2. They are listed here, not fixed, and none is rated: each needs
an input that leads to the harm before it is a finding.

- **Property 1.** `install_convention.py` and `init_knowledge.py` rewrite a
  guidance or memory file in place instead of renaming a replacement over
  it.
- **Property 2.** Stop writes files beside the manifests that do not pass
  the allowlist, and initialization does not exclude them from git: the
  lineage status file (`.living/log/.data-lineage-status-<sid>.json`, which
  keeps the last 500 characters of extractor output) and the helper error
  files (`.living/log/.*.err`).
- **Property 3.** Some lock waits have no deadline (`flock(LOCK_EX)` in the
  lineage event writer and the unowned-skip queue), `git status` runs with
  no timeout, and each state preparation walks `.living/` and `.mycelium/`
  in full.
