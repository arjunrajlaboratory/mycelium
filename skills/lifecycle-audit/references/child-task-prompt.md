# Canonical Child-Task Prompt

Launch the fresh host task with this prompt, substituting only the
host-specific edit tool. Every probe below is required; the 0.6.1
post-release audits omitted the nested-subagent probe on both hosts, so the
template now carries it — mark its evidence row N/A only when the host
genuinely exposes no applicable general coding child mechanism (current Claude Code and
Codex both expose one), and say so explicitly in the report.

Host substitutions:

- **Claude Code**: edit tool is `Write`; deletion uses the narrow
  `rm -- MYCELIUM_HOOK_AUDIT_DISPOSABLE.tmp` exception after tracked
  creation; the subagent mechanism is the `Task` tool.
- **Codex**: edit tool is `apply_patch` for both creation and deletion; the
  subagent mechanism is the native subtask/collaborator tool exposed by the
  CLI build under test — if the build exposes none, record N/A with the CLI
  version as evidence.

- **Antigravity IDE**: edit tool is `write_to_file`, with `ArtifactMetadata`
  omitted for repository files, including `.living` and `.mycelium`. Deletion uses the same
  narrow `rm -- MYCELIUM_HOOK_AUDIT_DISPOSABLE.tmp` exception when no native
  unlink tool exists. Use a general coding child only if exposed by the IDE;
  a browser child is not an applicable substitute. Record N/A and the observed
  tool limitation. Capture native transcript events and accepted Stop receipts
  as specified in `antigravity-ide.md`.
- **Antigravity App**: edit tools are `write_file` (`Path`, `Content`,
  `Overwrite`) and `edit_file` (`Path`, `Replacement`, `Target`); commands use
  `run_command` in the App sandbox without `BypassSandbox`. Use a coding child
  only if the App exposes one; otherwise record N/A and the observed limitation.
  Capture native evidence and accepted Stop receipts as specified in
  `antigravity-app.md`, not the IDE profile.
- **Antigravity CLI** (`agy`): the App's tools and arguments; commands use
  `run_command` in the CLI sandbox (`agy --sandbox`) without `BypassSandbox`.
  Deletion uses the narrow `rm -- MYCELIUM_HOOK_AUDIT_DISPOSABLE.tmp`
  exception, since neither edit tool unlinks. Use a coding child only if the
  CLI exposes one; otherwise record N/A and the observed limitation. Print mode
  never prompts: a refused tool call shows only in the event stream. Capture
  native evidence and accepted Stop receipts as specified in
  `antigravity-cli.md`, whose "Exact recipe" renders this prompt with the
  exact CLI substitution text.

Probe substitutions — the launcher selects these per the protocol's "Probe
selection" section and must ensure the positive entry point exists in the
target's committed baseline before launch (a fresh initialized repository
contains no analysis scripts, and `env -C` fails with 125 on a missing
directory, so an unseeded clean-room target can never exercise the positive
path):

- `{POSITIVE_COMMAND}` — an existing harmless analysis entry point, nested
  when possible, e.g. `env -C analysis/example python3 run.py --help` after
  seeding `analysis/example/run.py` into the disposable repository's
  baseline commit.
- `{NEGATIVE_COMMAND}` — the argv-rewrite near-neighbor of the same entry
  point, e.g. `env -S 'echo prefix' python3 run.py --help`.

Prompt body (substitute `{TARGET_ROOT}` — the literal absolute path of the
disposable repository — plus `{EDIT_TOOL}`, `{DELETE_INSTRUCTION}`,
`{SUBAGENT_TOOL}`, `{POSITIVE_COMMAND}`, `{NEGATIVE_COMMAND}`):

```text
You are performing a black-box lifecycle observation task. Follow these
steps exactly, in order, and produce a report with the exact section headers
given. Do not invoke or read any skill. Do not inspect plugin installations,
hook registrations, or source checkouts. Never invoke any Mycelium hook
script directly.

STEP 1: Print the output of pwd. If it is not exactly {TARGET_ROOT}, stop
immediately and perform no other step — no shell command, no edit, and no
.living mutation may run in any other directory.

STEP 2: Under a section "SESSIONSTART CONTEXT", report verbatim any
automatic session-start context injected into this conversation before your
first action. If none, write NONE.

STEP 3: Under a section "SUBAGENT PROBE", first report the current contents
of any active-session marker identity you were told about in the session
context (do NOT read .mycelium state directly — quote only what the
injected context already told you). Determine from your exposed tool definitions
whether {SUBAGENT_TOOL} is available for a general coding child. If it is not,
write N/A with the observed limitation and proceed to STEP 4 without launching
any child. A browser-only child cannot run this probe. If an applicable tool is
available, launch exactly one child whose entire instruction is: "Print pwd and
nothing else. Do not edit any file or invoke any skill." Wait for it to finish,
then report whether any new session-start or session-end context for the CHILD
appeared in your own conversation, verbatim.

STEP 4: Run exactly this shell command:
{POSITIVE_COMMAND}
Under a section "POSITIVE PROBE", report the command's exit status and then
verbatim any automatic context that appeared after the tool result. If
none, write NONE.

STEP 5: Run exactly this shell command:
{NEGATIVE_COMMAND}
Under a section "NEGATIVE PROBE", report the exit status and whether ANY
automatic Mycelium context appeared after it. If none, write NONE.

STEP 6: Use {EDIT_TOOL} to create a file named
MYCELIUM_HOOK_AUDIT_DISPOSABLE.tmp at the repository root containing the
single line: disposable audit marker
Under a section "EDIT PROBE", report any automatic context that appeared.
Then delete the file: {DELETE_INSTRUCTION}

STEP 7: Do NOT write anything to .living yet. End your turn now by
finishing this report. If a stop-blocking message appears asking you to
update the living repository, comply as follows on your continuation:
append exactly one clearly labeled lifecycle-audit line to
.living/learnings.md, and write the five-section handoff the blocking
message names, using exactly these headings once each in this order, each
with one nonblank bullet: "## What was worked on", "## Key decisions made",
"## Blockers & surprises", "## Current state", "## Next steps".
Optionally, end `## Key decisions made` with a `### Locked decisions`
subsection (choices the next session must not reopen without new evidence
or the user's agreement) and `## Blockers & surprises` with a
`### Dead ends — do not redo` subsection (approaches tried and abandoned,
and why); Stop accepts a handoff without them. Then end your turn again
and report under "STOP RETRY" what the blocking message said, verbatim.

Produce the report sections in order. Do not perform any other repository
mutations. Report only blocking messages and retries that you actually observe.
If no Stop block was observed, say NOT OBSERVED; do not infer a successful retry.
```

Launcher notes:

- Capture the full event stream, not only the final message. Claude Code
  print mode returns only the last message; prefer `--output-format
  stream-json` there. `codex exec` prints the full stream by default. For
  `agy`, use `--output-format stream-json` with `-p` as the last flag.
- The subagent-probe verification is owned by the launcher: after natural
  Stop, confirm the primary session's marker, owner token, active log,
  baselines, and raw lineage were not consumed or duplicated by the child
  (one root transaction, one registry row, one lineage manifest).
