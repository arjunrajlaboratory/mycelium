# Risk Families: the Design Gate

Most Mycelium defects fall into seven families. This was measured on
2026-12-11 over 228 Codex comments on GitHub pull requests, about 470 findings
from local Codex reviews, and about 190 defects recorded in maintainer
sessions. The regression patterns already described almost every one of them,
but they were applied only after a reviewer found a bug. That produced review
chains of 9 to 26 rounds, in which each round fixed the next nearby case of the
same family. This file moves the same knowledge to before the code is written.

Use it at step 2 of the develop workflow:

1. Name every family the change touches. A change can touch several; a
   lineage or provenance change usually touches A, B, and C together.
2. For each family, write the **design decisions** below into the plan or the
   PR description before writing code. Decisions left implicit are the ones
   reviewers find one input at a time.
3. Read the family's regression patterns (the index at the top of
   `regression-patterns.md`).
4. Use the family's **attack list** twice: to choose the paired positive and
   negative regression tests, and as the brief for the adversarial self-review
   before external review.
5. Reuse the **shared helpers** instead of writing another local copy.

When a family's stopping rule fires (develop step 8), come back here and
change the design decision rather than adding the next case.

## A. Imitated grammar

**Signals:** the change predicts what a shell, interpreter, launcher,
workflow runner (Snakemake, DVC, sbatch, Jupyter), or markup format (Markdown,
YAML, HTML, TOML) will do with an input, using code other than that tool.

This is the largest family. One branch of a provenance verifier took 26 review
rounds that never reached zero, because each round found another shell startup
file, environment variable, interpreter flag, or line-ending variant.

**Design decisions to write down:**

- **Who is the adversary?** Mycelium's default threat model is a cooperative
  agent that makes mistakes, not one that evades the ledger. Write down which
  inputs are out of scope (`BASH_ENV`, zsh `=cmd`, `.Rprofile`, crafted
  `sitecustomize`, and similar). Out-of-scope input yields an "unverified" or
  "unknown" result, never another special case. Put this sentence in the
  review prompt too, so reviewers stop reporting it.
- **The supported grammar, as a list.** Name the exact constructs the code
  understands. Everything else is refused or marked uncertain before any
  mutation or credit. Do not widen the accepted grammar to fix a finding
  unless the new construct is common in real agent commands.
- **Which way may it fail?** For credit, verification, and certification, an
  input that is not understood must not pass. For observation and warnings, it
  is reported as unknown. Decide this before coding and test it.
- **Can the real tool answer instead?** Prefer, in order: observing the effect
  (the I/O observer), asking the tool itself (its own lock file, dry-run, or
  API), parsing with the language's own parser (`ast`, `html.parser`,
  `tomllib`, `yaml.safe_load`), and only then a hand-written reader.
- **One reader per format.** Shell text goes through `read_shell` in
  `io_observer.py`; Markdown fences go through `markdown_fences.py`. A second
  reader for the same format needs a written reason and a shared contract
  test.

**Attack list:**

- quoting: single, double, ANSI-C `$'...'`, empty quotes, quotes that join
  words (`py"thon"3`)
- escapes and line ends: backslash-newline, backslash-CRLF, bare CR, NUL,
  non-UTF-8 bytes, Unicode line separators
- the construct inside a comment, a string, a heredoc body, or a fenced
  example, where it must be ignored
- structure: `&&` and `||` chains with failing steps, `;`, pipes, `&`,
  subshells, `{ ...; }` groups, heredocs, redirections with I/O numbers
  (`2>err`, `2>&1`)
- wrappers and launchers: `env` (with `-C`, `-S`, `-i`, assignments),
  `time`, `command`, `builtin`, `exec`, `nohup`, `uv run`, `conda run`,
  `sbatch --wrap`
- options: option values that look like operands, clustered flags, `--`, a
  lone `-`, `--help`, `--version`, dry-run, and syntax-check modes that never
  execute
- working directory: `cd -P`, `cd -`, `cd .`, `CDPATH`, `pushd`, `env -C`,
  `--chdir`, `--directory`, a `cd` that fails
- expansion: variables, globs, `$(...)`, backticks, tilde, brace expansion
- the second copy of a "first only" element; a nested comment; a quoted `>`;
  an attribute name that is a suffix of another (`width` and `stroke-width`)

**Shared helpers:** `io_observer.read_shell`, `markdown_fences.py`, the
language parsers above.

## B. Unproven pass

**Signals:** the change decides that something is verified, current, clean,
passed, safe, or allowed, or it swallows an error on the way to a decision.

In local Codex reviews, 175 findings let something pass that should not have,
including 57 of 101 P1 findings.

**Design decisions to write down:**

- **List every input to the decision.** For each one, state the result when it
  is absent, empty, partial, malformed, of the wrong type, stale, unreadable,
  or timed out. None of these may produce a pass. Use the three-way `Verdict`
  from `mycelium_guards.py`: `VERIFIED` needs positive proof; anything not
  proven is `UNVERIFIED`; contradicting proof is `FAILED`.
- **Bind proof to what it certifies.** Hash the bytes that actually ran, at
  the moment they ran, and record the run and version. A hash taken before or
  after use certifies different bytes.
- **"Checked and clean" differs from "not checked".** A skipped check, zero
  collected tests, an all-skipped test run, a warning-only linter run, or a
  tool that is not installed are not passes.
- **Exit status is evidence only for the stage it belongs to.** Use
  `set -o pipefail` or check each stage, and never let a fallback (`|| echo`)
  hide a failure after partial output.
- **An exemption is no wider than its evidence.** A waiver applies to the
  exact finding it was proven to cover.

**Attack list:** missing file; empty file; missing key; `null`; a list where a
string is expected; a 5,000-digit integer; zero tests collected; all tests
skipped; a check that times out; a file changed between hashing and use; a
missing or zero timestamp; clock skew; the checking tool not installed; an
unparseable version string; exit 0 with error text on stderr; a warning-only
run; a partial write; a pipeline whose first stage failed.

**Shared helpers:** `mycelium_guards.Verdict`.

## C. Path identity

**Signals:** the change compares paths, decides whether a file is inside a
folder, resolves a repository or worktree root, or keys state by a path.

**Design decisions to write down:**

- **What identity means here.** Two paths name the same file when
  `os.stat` agrees on device and inode (`mycelium_guards.same_file`), not when
  their text matches after `resolve()` or `realpath`. Text comparison misses
  macOS case aliases, Unicode normalization, and hard links.
- **Which root.** The repository comes from the host payload's `cwd` and
  `git rev-parse`, never from the hook process's own directory. Say what
  happens in a linked worktree, a nested subproject, and a session that
  changes checkout.
- **Links and special files.** Say whether a symlinked file, a symlinked
  ancestor, a FIFO, a directory, or a device at the path is followed, refused,
  or ignored, and check before reading or writing.

**Attack list:** symlinked file; symlinked ancestor; `..` after a symlink;
macOS case alias (`Data/x.csv` and `data/X.csv`); NFC and NFD spellings of
the same name; a hard link; a trailing space in a folder name; a linked
worktree versus the main checkout; a nested `.living` subproject; a path
outside the repository; the same file recorded as relative and absolute; a
FIFO or directory where a file is expected.

**Shared helpers:** `mycelium_guards.same_file`,
`mycelium_guards.is_within`, `mycelium_locks.path_has_symlink_component`,
`mycelium_locks.find_living_repo_root`. `tools/develop_lint.py` catches the
common text comparisons (`resolve()`, `realpath`, or `abspath` compared with
`==` or `startswith`) in added lines; it is a net, not a proof.

## D. State ordering

**Signals:** the change writes durable state, publishes a result, dequeues a
notice, takes or reaps a lock, or changes the Stop and SessionStart
transaction.

**Design decisions to write down:**

- **The transitions.** List each state and each event that moves it,
  including a blocked Stop, a retry, a host that resends an event, compaction,
  and a session that moves to another checkout.
- **Effect before record.** The side effect (write, display, settings change)
  succeeds before the state that announces it is published, dequeued, or
  marked done. Retry evidence stays until the transaction is accepted.
- **Ownership.** Who owns each lock and marker, how ownership is proved, and
  how a stale owner is told apart from a live one.

**Attack list:** a crash between every pair of writes; a retry after a blocked
Stop; two sessions in one folder at once; a stale lock whose owner is still
alive; a reaper racing a new owner; the same event delivered twice; a second
SessionStart after compaction; the session switching worktree mid-turn; a
lock that cannot be taken.

**Shared helpers:** `mycelium_locks.atomic_write_text`,
`mycelium_locks.durable_lock`, `mycelium_locks.durable_path_lock`. Do not add
another local atomic-write function; `tools/develop_lint.py` flags new ones.

## E. Drifted copies

**Signals:** the change edits an instruction, rule, file format, or contract
that is stated, written, or read in more than one place: a skill and a
command, a convention and its installed pack, a template and its validator, a
writer and its reader, a hook's emitted text and the skill that explains it.

**Design decisions to write down:**

- **The canonical location** for each rule, and how the other places refer to
  it rather than restate it.
- **Writer and reader share one parser or one contract test**, so they cannot
  disagree about the format.
- **Which copies the agent actually sees.** A rule that matters at runtime
  must be in the text the hook emits or the skill loads, not only in a
  document nobody reads at that moment.

**Attack list:** search the rule's key phrase across `skills/`, `commands/`,
`network/`, `hooks/`, templates, and `README.md`; check installed convention
packs; check the post-action directive and SessionStart text; run
`tools/develop_lint.py` on the branch.

## F. Host and platform

**Signals:** the change touches hook payloads, packaging, installation,
discovery, trust, the Python or shell version a script relies on, or a command
whose BSD, GNU, and uutils versions differ.

**Design decisions to write down:**

- **Which hosts and platforms the change reaches**, and the payload shape on
  each, from the fixtures in `skills/core/scripts/testdata`.
- **Version floors.** Shipped Python must run on the floor in
  `CONTRIBUTING.md` (3.10); CI runs 3.11. Hooks run under macOS `/bin/bash`
  3.2 as well as bash 4+. Name any `date`, `stat`, `sed`, `mktemp`, or `mkdir`
  behaviour relied on.
- **Installed-build identity** for any live check (patterns 1 and 34).

**Attack list:** run the new tests under Python 3.10 or 3.11 rather than the
newest local Python; run touched hooks under `/bin/bash` 3.2 on macOS; a
payload missing optional fields; Codex shell results without an exit status;
the Antigravity shared Stop deadline; a stale plugin cache.

## G. Unbounded work

**Signals:** the change adds a loop, a directory walk, a subprocess, a
regular expression over untrusted text, or a parse of nested data inside a
hook or any path that runs on every tool call.

**Design decisions to write down:**

- **One deadline, armed before the first I/O**, shared by every loop and
  subprocess in the hook (`mycelium_guards.Deadline`), and what the hook
  reports when it runs out.
- **Bounds by count as well as time** for walks, scans, and recursion.
- **Complexity:** no repository walk on a hot path; no work repeated per match
  that makes a scan quadratic.

**Attack list:** 100,000 files; a FIFO or a hung network mount on the path; a
deeply nested JSON document; YAML alias expansion; a regular expression fed
long runs of backslashes or quotes; a single 10 MB line.

**Shared helpers:** `mycelium_guards.Deadline`, `hook_budget.py` for output
size.
