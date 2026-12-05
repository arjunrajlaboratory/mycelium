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
  (`.mycelium/` by default), `.living/`, and the global
  `~/.mycelium/knowledge/`. Assume these hold what Mycelium or the agent
  wrote, or an accidental corruption of it: truncated, partially written,
  stale, left by a crash, written by an older version, or changed by
  another session at the same moment. Do not assume someone swapped a file
  for a different kind of object on purpose.
- **The repository the user chose to work in**, including a `.living/` that
  collaborators committed. It has the trust the host's own "trust this
  folder" prompt gives it. Content that collaborators commit to the
  repository is trusted, because it arrives through reviewed pull requests.
  The trust rests on that review. Sections 4(a) and 4(e) follow from this
  bullet, so a finding that turns on hostile collaborator content is
  declined.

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
   Stop's handling of the session handoff is the designed exception. It
   replaces a handoff it cannot accept with a generated one, and removes
   old Stop-status lines from one it keeps, as section 4 of
   `docs/cross-host-review-checklist.md` specifies. The replaced original
   is not kept.
2. **No secrets in committed files.** Free text captured from a tool call,
   such as a command line, reaches a committed lineage manifest
   (`.living/log/data-lineage/`) only through the allowlist in
   `skills/core/scripts/lineage_redact.py`, which keeps a word only when
   one of its rules vouches for it and masks the rest. The raw command
   text is queued in the state directory, where Mycelium writes, if none
   exists, a `.gitignore` that ignores everything in the directory except
   itself. Repositories that use Mycelium may be public and a pushed
   secret cannot be recalled, so this property is not relaxed: command
   text of any shape counts, however odd or contrived. Paths are
   structured data, not free text, and manifests publish them under their
   own rules, which the same reference documents. For example, an input or
   output path is masked when its record has no hash, no observed change,
   and no size. A session log lists the files that changed. The property
   covers what Mycelium writes, not what a person or agent types into a
   note. For command text, the accepted limits are what the Redaction
   section of `skills/core/references/data-lineage.md` documents as kept.
   Read that section as a whole: its detailed rules take precedence over
   its "Known limits of the allowlist" summary. A case it documents as
   kept is not a finding. Widening what that section keeps is a change to
   this property, and is made in this file first (section 6).
3. **Hooks stay out of the way.** A hook must not hang, crash the host's
   turn, or block or deny a tool call. Pre-tool hooks only observe;
   Antigravity's answers `allow`, which leaves the decision to the host's
   own policy. A post-tool hook runs after the call and cannot affect it;
   when one fails, it leaves a visible note of the gap where it can. Stop
   is the only hook that can block. It blocks only the end of a turn and
   says why: for example work with no `.living/` update, a handoff that
   needs rewriting, or lifecycle state it could not lock, read, or
   finalize. Waits on locks, reads, and scans need a bound that fits
   inside the host's own hook timeout.

## 3. The lineage contract

Lineage is not a fourth protected property. It is a design contract:

> A lineage record never asserts what was not established. When Mycelium
> detects an analysis run or a data command and cannot determine part of
> it, it records that part as unknown or unresolved, with a reason a person
> can see. It does not guess, and it does not silently drop a command it
> detected.

The detector does not have to understand every command. It has to be honest
about the ones it does not understand. The contract holds for every input
that section 4 does not decline. A call that gets no record asserts
nothing. `skills/core/references/data-lineage.md` documents what is
detected, what is knowingly left out, and the cases where a detected
command cannot be recorded, such as a state directory that fails its
safety checks.

A redesign of lineage capture must keep section 2 and this contract. How
much it detects beyond that is a design choice, made by changing the
documents that describe it.

## 4. Declined, or at most a note

Every finding of a kind listed here is rated by the table in section 5,
read from the top. Unless a higher row applies, kinds (a), (b), (d) and (e)
are out of scope and declined, and kind (c) is in scope but only a note.
Kinds (a) to (c) have each come up in past reviews.

- **(a) A hostile local filesystem, planted by the same user or committed
  to the repository.** A symlink, hard link, or FIFO swapped into
  `.mycelium/` or `.living/`; a state file swapped for a link between a
  check and an open, or while a hook waited for a lock; a marker edited to
  point outside the repository. Anyone who can do this can already edit
  the notes and the data directly. An accidentally malformed state file,
  or one that another session changed, is different: it is in scope and the
  hook must fail safely on it.
- **(b) Command text built to defeat Mycelium.** Text that has no purpose
  in an analysis except to make the detector claim something false or a
  hook misbehave, for example `printf '; PY=python3'`, `hash -p` before a
  `cp`, or `env -S 'echo prefix' python a.py`. The agent is trusted, and
  the record is kept for the user's benefit. Ordinary members of the same
  class (an `exit` guard, an exported `PATH`) are realistic input, and
  section 3 holds for them. Secrets are the exception: property 2 covers
  command text of any shape.
- **(c) Unusual but valid shell whose only consequence is a less precise
  record.** Rare quoting forms, option clusters, nested wrappers, runner
  modes nobody uses, `cp` flags outside the modelled set. Section 3 applies:
  record unknown or unresolved. "Handle it correctly" is not required. A
  form that turns up in real transcripts is realistic input, not this kind.
- **(d) Other parties.** Another local account, root, malware, a compromised
  host, or a plugin bundle modified after installation.
- **(e) Authored content.** What the user, the agent, or a collaborator
  (section 1) chooses to say in a note, commit message, or script. How
  Mycelium handles the file that holds it is still in scope.

## 5. Severity rule

A **realistic input** is one an agent or scientist would plausibly produce
in normal use, without trying to break Mycelium: something seen in a real
transcript (`tools/lineage_replay.py` replays them), or unsurprising in one.
State left by a crash or a concurrent session, and a malformed host
payload, are realistic too (section 1). An **unusual but innocent** input
is valid and has a purpose of its own, but is rare. A reviewer who claims
P1 or P2 from an input names it and says which of the two it is. For a
regression, the reviewer names the defence or convention instead. The
secrets case needs only the shape of the command, with a placeholder for
the secret; a real credential never goes in a review comment.

| Severity | Condition |
| --- | --- |
| **P1** | A realistic input leads to one of the three protected harms in section 2. Or command text of any shape puts a secret in a committed file, beyond the accepted limits property 2 cites. |
| **P2** | A realistic input makes Mycelium assert something false, or fail to do what its documentation says, with no protected harm. Or an unusual but innocent input leads to a protected harm or breaks the lineage contract in section 3: a false claim, or a detected command dropped silently. Or a change regresses a defence, or new code ignores a convention, that section 7 keeps in force. |
| **Note** | An unusual but innocent input whose only effect is lineage that is less precise, unresolved, or not detected (section 4(c)), or a redundant reminder. Not a merge blocker. |
| **Declined** | Anything else in section 4(a), (b), (d) or (e), whatever its consequence. |

Read the table from the top: the first row that applies is the rating. So
contrived command text that leaks a secret is P1, and a regression of an
existing defence against a section 4(a) case is P2, although both involve
section 4 input. A finding that fits no row is a note. When a P2 comes from
unusual input and is not a regression, fix it by refusing that class of
input or recording it as unknown. Do not add a model of the one case.

The checklist's "no unresolved P1 or P2" counts P1 and P2 as defined here,
and a declined finding is resolved. A label that a reviewer such as Codex
assigns on its own scale is rated again by this table. A note is recorded
in one line in the pull request and accepted there by the maintainer, which
is what the merge gate's "lower-priority risk" item asks for. When the only
failing case of a checklist item is declined or a note, that line is the
explanation the gate asks for. A gap listed in section 8 is pre-existing:
it counts as unresolved only for a change that touches it or makes it
worse. It does not block an unrelated change, and it does not block a
release.

## 6. How to use this file

- **Review prompts cite it.** Tell the reviewer to read `docs/threat-model.md`,
  report P1 and P2 findings as section 5 defines them, and list notes in
  one line each. The Codex recipe is in `docs/maintainer-runbook.md`,
  section 3.
- **Decline in one line**, for example: "Declined: outside
  `docs/threat-model.md` section 4(a), same-user state swap." A declined
  finding gets no code change, no test, no entry in
  `skills/develop/references/regression-patterns.md`, and no row in the
  adversarial matrix of `docs/cross-host-review-checklist.md`. A note is
  recorded and accepted as section 5 says. It needs no fix, and it adds no
  pattern or row. This holds in every review workflow, including a reply
  drafted with the `codex-review` skill.
- **Change the model before the code.** To start defending a class this
  file declines, edit this file first, in its own change.

## 7. Existing behaviour stricter than this model

The code and review documents predate this file and defend against more
than it asks. Nothing below has been changed or removed, and all of it
stays in force. Every existing checklist item, matrix row, and regression
pattern still applies, whether or not it is named below. New code follows
the same conventions (step 4 of the `develop` skill). A regression of
either is rated P2 unless a higher row applies (section 5). What this file
changes is that a newly reported case of a section 4 kind is rated by
section 5, and one that is declined adds no new defence, pattern, or row.
The maintainer decides later what to keep as defence in depth. The list
names the main places and is not complete.

- **Symlinked state is refused outright.** State preparation
  (`skills/core/hooks/mycelium_hook_state.py`) turns session tracking off
  when `.living/` or the state directory is a symlink, or when its scan
  finds one inside, and initialization and migration reject symlinks in
  managed targets. `README.md` describes this as protection against a
  repository-controlled path. It also refuses a user who links `.living/`
  to shared storage on purpose.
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
  and `O_NOFOLLOW` requirement that closes the #137 recurrence, and
  contrived command forms such as `hash -p` in the first class of the #139
  recurrence. Its conclusion still holds: claim from an allowlist, stop at
  anything else.

## 8. Known gaps against this model

Checking this file against the code found places that do not yet meet
section 2. They are listed here, not fixed, and not rated in this change.
This is what review of this file turned up, not an audit.

A listed gap blocks a change only when the change touches that gap or makes
it worse. A change unrelated to a gap is not blocked by it, and a release
is not blocked merely because this list is not empty. A reviewer who meets
a listed gap during other work does not report it again: it is already
tracked here.

- **Property 1.** `install_convention.py` and `init_knowledge.py` rewrite a
  guidance or memory file in place instead of renaming a replacement over
  it. Reinstalling a convention pack deletes the installed copy, local
  edits included, before copying the new one. The handoff clean-up removes
  any line that matches its Stop-status pattern, and ordinary prose can
  match it ("Attempting to stop the optimizer from diverging"). Stop
  removes the session log of a turn with no recorded work without checking
  it for text the agent added.
- **Property 2.** Stop writes files under `.living/log/` that do not pass
  the allowlist, and initialization does not exclude them from git: the
  lineage status file (`.living/log/.data-lineage-status-<sid>.json`, which
  keeps the last 500 characters of extractor output) and the helper error
  files (`.living/log/.*.err`). The state directory's `.gitignore` is
  written only when none exists, so one that ignores less is left as it is,
  and state preparation ignores a failure to write it.
- **Property 3.** Some lock waits have no deadline (`flock(LOCK_EX)` in the
  lineage event writer and the unowned-skip queue), `git status` runs with
  no timeout, each state preparation walks `.living/` and the state
  directory with no bound on their size, and the lineage event recorder
  (`extract_data_lineage_event.py`) reads a detected script with a plain
  read, so a FIFO at that path blocks it.
