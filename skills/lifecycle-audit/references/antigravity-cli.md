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

The [exact recipe](#exact-recipe) below has every command, from the disposable
repository to the evidence checks. Run from the workspace root, capturing the full event stream to an evidence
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

## Exact recipe

Run these blocks in order from one `bash` shell on the audit machine (type
`bash` first in a zsh terminal): they use trailing `#` comments, which
interactive zsh passes as arguments unless `interactive_comments` is set.
They are the commands used for the recorded CLI audits; replace only the four
variables. Do not edit `$SRC` from the install until the post-run checks
finish: the installed package includes its `docs/` and `skills/` trees.

`$W` must be an absolute path with no symlinked ancestor, because the
installer refuses one. On macOS that rules out `/tmp` and `/var/folders`; use
a folder under your home directory or under `/private/tmp`.

```bash
SRC=/absolute/mycelium/checkout     # clean checkout at the candidate commit
W=/absolute/disposable/audit-repo   # new; must not exist yet
EVIDENCE=/absolute/evidence/dir     # outside $W
PY=/absolute/python3                # interpreter the hooks will use
```

### 1. Disposable repository with a seeded positive entry point

The subshell stops at the first failure, so nothing is written or committed
outside a new `$W`. Do not append `&&` to it: bash then ignores `set -e`.

```bash
( set -eu
test -z "$(git -C "$SRC" status --short)"   # the candidate checkout is clean
git -C "$SRC" rev-parse HEAD                 # record: the candidate commit
test ! -e "$W"                               # a new repository, never an existing one
mkdir -p "$W" "$EVIDENCE"
cd "$W"
test "$(pwd -P)" = "$W"                      # absolute, with no symlinked ancestor
git init -q
echo "# cli audit fixture" > README.md && git add README.md
git -c user.name=audit -c user.email=audit@example.invalid commit -qm baseline-readme
"$PY" "$SRC/skills/core/scripts/init_repo.py" --target-dir "$W"
mkdir -p analysis/example && cat > analysis/example/run.py <<'EOF'
"""Harmless audit entry point: --help prints usage and exits 0."""
import argparse
parser = argparse.ArgumentParser(description="lifecycle audit example")
parser.add_argument("--n", type=int, default=3)
args = parser.parse_args()
print(sum(range(args.n)))
EOF
"$PY" "$SRC/skills/core/scripts/validate_structure.py" --target-dir "$W"
git add -A && git -c user.name=audit -c user.email=audit@example.invalid commit -qm "audit fixture baseline"
echo "fixture ready"                          # absent: the block stopped early
)
```

### 2. Child prompt with the CLI substitutions

```bash
W="$W" EVIDENCE="$EVIDENCE" python3 - "$SRC/skills/lifecycle-audit/references/child-task-prompt.md" <<'EOF'
import os, re, sys
fence = "`" * 3                                    # the template's own code fence
body = re.search(fence + r"text\n(.*?)" + fence, open(sys.argv[1]).read(), re.S).group(1)
subs = {
    "{TARGET_ROOT}": os.environ["W"],
    "{EDIT_TOOL}": "your native write_file tool (arguments Path, Content, Overwrite)",
    "{DELETE_INSTRUCTION}": "neither write_file nor edit_file can delete a file, so only after the "
                            "creation succeeded, use run_command to run exactly: "
                            "rm -- MYCELIUM_HOOK_AUDIT_DISPOSABLE.tmp",
    "{SUBAGENT_TOOL}": "a native general coding subagent tool (such as invoke_subagent; "
                       "browser_subagent does not qualify)",
    "{POSITIVE_COMMAND}": "env -C analysis/example python3 run.py --help",
    "{NEGATIVE_COMMAND}": "env -S 'echo prefix' python3 run.py --help",
}
for key, value in subs.items():
    assert key in body, key
    body = body.replace(key, value)
open(os.path.join(os.environ["EVIDENCE"], "prompt.txt"), "w").write(body)
EOF
```

### 3. Install, verify every installed file, doctor

```bash
cd "$SRC"
T="$W/.agents/plugins/mycelium"
python3 tools/antigravity.py install --profile cli --destination "$T" --python "$PY" > "$EVIDENCE/install.json"
T="$T" PY="$PY" python3 - <<'EOF'
import importlib.util, os, stat
from pathlib import Path
spec = importlib.util.spec_from_file_location("package", "tools/antigravity.py")
package = importlib.util.module_from_spec(spec); spec.loader.exec_module(package)
files = package.candidate_files(package.SOURCE, Path(os.environ["PY"]), "cli")
target = Path(os.environ["T"])
bad = [n for n, (data, mode) in files.items()
       if (target / n).read_bytes() != data or stat.S_IMODE((target / n).stat().st_mode) != mode]
extra = [n for n in package.file_map(target) if n not in files]
print("compared", len(files), "mismatched", bad, "unowned", extra)   # both lists must be empty
EOF
python3 tools/antigravity.py doctor --profile cli --destination "$T" --workspace "$W"   # "ok": true
git -C "$W" status --short            # must print nothing: the package ignores itself
agy --version                         # record: the CLI auto-updates
```

### 4. Baseline and launch

```bash
cd "$W"
{ git rev-parse HEAD; git ls-files -s | shasum -a 256; agy --version; } > "$EVIDENCE/baseline.txt"
agy --sandbox --output-format stream-json --print-timeout 900s -p "$(cat "$EVIDENCE/prompt.txt")" \
  > "$EVIDENCE/run.ndjson" 2> "$EVIDENCE/run.err"
echo "exit=$?"
```

The run takes a few minutes. Exit 0 does not mean success: print mode exits 0
after refused tool calls too.

### 5. Evidence

```bash
cd "$W"
CID=$(python3 -c 'import json,sys; print(next(e["conversation_id"] for e in map(json.loads, open(sys.argv[1])) if e.get("event") == "init"))' "$EVIDENCE/run.ndjson")
python3 - "$EVIDENCE/run.ndjson" <<'EOF'
import json, sys
for line in open(sys.argv[1]):                       # every tool step and the final report
    event = json.loads(line)
    if event.get("event") == "step_update":
        s = event["step_update"]
        if s.get("step_type") == "tool" and s["state"] != "ACTIVE":
            print(s["step_index"], s["state"], s.get("tool_name"),
                  json.dumps(s.get("tool_info", {}).get("parameters"))[:150])
    elif event.get("event") == "result":
        print(event["result"]["status"]); print(event["result"]["response"])
EOF
python3 - "$CID" <<'EOF'
import glob, json, pathlib, sys
cid = sys.argv[1]
state = json.load(open(f".mycelium/antigravity-cli/{cid}/native-state.json"))
print("turns", sorted(state["turns"]))
for key, turn in state["turns"].items():
    print(key, {k: turn.get(k) for k in ("status", "uncertain", "retries", "app_bindings", "app_pending",
                                         "unresolved_commands", "unverified_provenance", "pending_commands")})
    print("edit_recovery", turn.get("edit_recovery"))
print("state dirs", sorted(p.name for p in pathlib.Path(".mycelium/antigravity-cli").iterdir()))
for path in glob.glob(".mycelium/run/antigravity-cli/*/accepted-stop.json"):
    receipt = json.load(open(path))
    print("receipt", {k: receipt.get(k) for k in ("host", "session_id", "status")})
for path in glob.glob(f".mycelium/io/obs/antigravity-cli/{cid}-turn-*.ndjson"):
    for line in open(path):
        obs = json.loads(line)
        print("observation", obs["observation_id"], obs["status"], obs.get("outcome"),
              [c["path"] for c in obs.get("changes", {}).get("edited", [])])
for path in glob.glob(".living/log/data-lineage/*.json"):
    for action in json.load(open(path))["actions"]:
        print("lineage", action["bash_cmd"], action["bash_exit"], action["observation_id"])
EOF
ls MYCELIUM_HOOK_AUDIT_DISPOSABLE.tmp            # must not exist
git status --short                                # only .living bookkeeping
grep -n '^## ' .mycelium/last-session.md          # the five handoff headings, in order
LOG=$(grep -l "$CID" ~/.gemini/antigravity-cli/log/cli-*.log)   # this run's log, never a newer one
echo "$LOG"                                       # exactly one file
grep 'loaded .* named hooks' "$LOG"               # "from 1 hooks.json file(s)": only the candidate
grep 'stderr: Mycelium Antigravity' "$LOG" | cut -c1-240   # child refusals; nothing for the parent
```

Then repeat block 3's file check and `doctor` from `$SRC`: both must still be
clean after the run.

### 6. Expected results

- One state directory (the parent) and one turn: `status` `accepted`,
  `uncertain` false, empty `app_pending`, `unresolved_commands`,
  `unverified_provenance` and `pending_commands`; `edit_recovery.status`
  `complete`. One receipt, host `antigravity-cli`.
- `app_bindings` has one entry per `run_command` step. Exactly one lineage
  action: the positive command, exit 0, observation
  `antigravity-cli:ag-step-<n>` with status `no-known-overlap`. The negative
  command has a binding and an observation but no lineage action.
- The disposable `write_file` step has an `edit` observation naming the file,
  and the file is listed under Files Modified in the session log.
- The sub-agent's hooks refuse it in the log (its transcript missing at first,
  then `No explicit native user-turn identity`), and it leaves no state.
- Seen in every recorded run and not a failure: the `rm` step's observation is
  `overlap` with the still-open write step.
- `edit_recovery.rejected` is empty. A reason such as `native edit arguments
  have unrecognised keys` means the CLI has a new edit-argument shape: decode
  that step with the store reader and report it.
- Approvals: not applicable (see Approvals below).

## Approvals

The App profile's approval checks need a person and an interactive prompt.
Print mode has none, so a headless CLI audit does not cover them. Record that
row as not applicable for `agy -p`. Check approvals separately in an
interactive `agy` session before claiming that the observer leaves CLI
approvals unchanged.
