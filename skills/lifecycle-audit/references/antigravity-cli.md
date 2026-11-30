# Antigravity CLI audit profile

Use the installed Antigravity CLI (`agy`), its selected model and native tools,
with its sandbox on. The CLI is a separate target from the Antigravity IDE and
App; an IDE, App, Claude Code or Codex audit does not certify it, and a CLI
audit does not certify the App. Unlike the IDE and App, the CLI runs headless,
so an agent can launch and capture the whole audit without a person at a
window. Follow the IDE profile (`antigravity-ide.md`) for preparation, freezing
and evidence retention, and the App profile (`antigravity-app.md`) for the
native tools and step-record evidence, with the CLI differences below.

## Install

Install with `tools/antigravity.py install --profile cli --destination
/absolute/root/.agents/plugins/mycelium --python /absolute/python3` and check it
with `doctor --profile cli --destination ... --workspace /absolute/root`. The
CLI package is workspace-local and separately owned (`mycelium-antigravity-cli`).
Record `agy --version`: the CLI auto-updates. `agy plugin list` shows only
global plugins, not the workspace package; confirm loading from the run's own
log instead (below).

A workspace package named `mycelium` takes the place of a global
`~/.gemini/config/plugins/mycelium` (the IDE profile's default destination),
so only the candidate runs: the run's log reports `loaded 1 named hooks from 1
hooks.json file(s)` when nothing else is installed. Another package, under
another name, also receives every event; a Mycelium IDE or App package refuses
CLI conversations before touching state and logs `outside the exact
Antigravity ... native root`. Note any such package in the audit.

## Launch

Run from the workspace root, capturing the full event stream to an evidence
directory outside the workspace. Capture files inside it would grow during the
run, so Stop and the I/O observer could count the launcher's own writes as
session or probe changes:

```bash
agy --sandbox --output-format stream-json --print-timeout 600s -p "$(cat "$EVIDENCE/prompt.txt")" \
  > "$EVIDENCE/run.ndjson" 2> "$EVIDENCE/run.err"
```

`$EVIDENCE` is an absolute path outside the workspace.

Put `-p` last: `agy -p --output-format ...` takes `--output-format` as the
prompt. Each run writes `~/.gemini/antigravity-cli/cli.log`, kept afterwards as
`~/.gemini/antigravity-cli/log/cli-<timestamp>.log`; it records hook loading
and every hook failure, which the event stream does not show.

Keep `--sandbox`: commands are credited only from a sandboxed step record.
Never pass `--dangerously-skip-permissions`. Print mode never prompts:
a tool call that needs approval is refused, and the run still exits 0. Read the
stream for refused calls before concluding that a probe did not dispatch. The
stream's `init` event names the conversation ID; its `step_update` events give
each step's index, tool, arguments and state.

## Native tools and evidence

The CLI's tools, arguments and step records have the App's shape. Use the App
profile's tool substitutions (`read_file`, `run_command`, `write_file`,
`edit_file`) and its evidence rules unchanged. The adapter reads the CLI's own
store, `~/.gemini/antigravity-cli/conversations/<conversation>.db`, never the
App's. To diagnose a probe, read that record with
`antigravity_app_store.command(cid, step, cmdline, root=(".gemini",
"antigravity-cli", "conversations"))` or `.edit(..., root=...)`.

After natural Stop, inspect `.mycelium/antigravity-cli/<conversation>/native-state.json`
and `.mycelium/run/antigravity-cli/<conversation>-turn-<step>/accepted-stop.json`
with the App profile's requirements (one accepted transaction, empty
`unresolved_commands`, `unverified_provenance` and `app_pending`, one
`app_bindings` entry per credited command). The I/O observation is
`antigravity-cli:ag-step-<step>` in
`.mycelium/io/obs/antigravity-cli/<conversation>-turn-<step>.ndjson`.

## Approvals

The App profile's approval checks need a person and an interactive prompt.
Print mode has none, so a headless CLI audit does not cover them. Record that
row as not applicable for `agy -p`. Check approvals separately in an
interactive `agy` session before claiming that the observer leaves CLI
approvals unchanged.
