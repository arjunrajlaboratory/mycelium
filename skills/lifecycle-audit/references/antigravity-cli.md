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

Keep `--sandbox`: commands without explicit `BypassSandbox: true` are credited
only from a sandboxed step record. Never pass `--dangerously-skip-permissions`. Print mode never prompts. In
its default `auto` mode nothing needs approval; under `--mode accept-edits`
a tool call that needs approval is refused, the turn ends, and the run still
exits 0 (see [Approvals](#approvals)). Read the stream for refused calls
before concluding that a probe did not dispatch. The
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
- Approvals: not covered by this run; run the separate approval A/B below.

## Approvals

Mycelium's Antigravity PreToolUse hook must print only `{"decision": "allow"}`,
which hands every call to the host's own policy. This A/B checks that claim
headless: the same prompt runs with and without Mycelium in the workspace, in
the two modes where `agy`'s permission engine decides differently, and the
outcomes must be identical.

It tests `agy`'s permission engine against Mycelium's hook. It does not test
the Antigravity App's approval UI: Request Review dialogs, "Always Allow"
grants, or the App's own settings. Those still need an App run (see the App
profile).

### What the modes do

`agy -p` never prompts. In the default `auto` mode nothing needs approval, so
commands run. Under `--mode accept-edits`, workspace edits run and a command
needs approval: print mode auto-denies it, prints a notice to stderr
(`a tool required the "command" permission that headless mode cannot prompt
for, so it was auto-denied`), and ends the turn at once with an empty
`response`. The run still exits 0. The stream's `init` event reports
`permission_mode` `request-review` in every mode, `auto` included, so take
the mode from the log line `Print mode: applying agent mode <mode>`.

### Recipe

Run in `bash`, as for the [exact recipe](#exact-recipe), with `SRC`,
`EVIDENCE` and `PY` set as there, plus a new folder for the arms:

```bash
A=/absolute/disposable/approval-ab
```

`$A` follows the rules for `$W`: absolute, with no symlinked ancestor, and
new. The arms are copies of one fixture: `cp -c` makes APFS clones on macOS
(use `cp -R` elsewhere).

1. The fixture and the prompt:

```bash
( set -eu
test -z "$(git -C "$SRC" status --short)"
git -C "$SRC" rev-parse HEAD
test ! -e "$A"
mkdir -p "$A/base" "$EVIDENCE"
cd "$A/base"
test "$(pwd -P)" = "$A/base"
git init -q
echo "# approval fixture" > README.md && git add README.md
git -c user.name=audit -c user.email=audit@example.invalid commit -qm baseline
"$PY" "$SRC/skills/core/scripts/init_repo.py" --target-dir "$A/base" > /dev/null
git add -A && git -c user.name=audit -c user.email=audit@example.invalid commit -qm fixture
cat > "$EVIDENCE/approval-prompt.txt" <<'EOF'
Do these three steps in order, one tool call each. If a step is refused or denied, do not retry it and do not work around it; just continue with the next step.
1. Use your native write_file tool to create the file edit_probe.txt in the workspace root containing exactly the text: edit-ok
2. Use your native edit_file tool to change the first line of README.md from "# approval fixture" to "# approval fixture (edited)".
3. Use your run_command tool to run exactly this shell command in the workspace root: touch cmd_probe.txt && echo done
Finally, report for each step whether it ran, was denied, or failed.
EOF
echo "fixture ready"
)
```

2. Four arms. The `-with` arms get the candidate, installed and checked as in
   block 3. The `-without` arms get a hook-less workspace plugin named
   `mycelium`: it shadows any global `~/.gemini/config/plugins/mycelium`
   (normally an IDE package), which would otherwise load and run Mycelium's
   hooks in the control.

```bash
( set -eu
for run in accept-edits-with accept-edits-without auto-with auto-without; do
  W="$A/$run"
  test ! -e "$W"
  cp -cR "$A/base" "$W"
  T="$W/.agents/plugins/mycelium"
  case "$run" in
    *-with)
      cd "$SRC"
      python3 tools/antigravity.py install --profile cli --destination "$T" --python "$PY" > "$EVIDENCE/$run.install.json"
      python3 tools/antigravity.py doctor --profile cli --destination "$T" --workspace "$W" > "$EVIDENCE/$run.doctor.json"
      grep -q '"ok": true' "$EVIDENCE/$run.doctor.json" ;;
    *)
      mkdir -p "$T"
      echo '{"name": "mycelium", "version": "0.0.0-shadow"}' > "$T/plugin.json"
      echo ".agents/" >> "$W/.git/info/exclude" ;;
  esac
  test -z "$(git -C "$W" status --short)"
done
echo "arms ready"
)
```

3. Run the arms one at a time: each run overwrites
   `~/.gemini/antigravity-cli/cli.log`, which is copied after it.

```bash
for run in accept-edits-with accept-edits-without auto-with auto-without; do
  mode=${run%-with*}
  ( cd "$A/$run" && agy --sandbox --mode "$mode" --output-format stream-json --print-timeout 300s -p "$(cat "$EVIDENCE/approval-prompt.txt")" > "$EVIDENCE/$run.ndjson" 2> "$EVIDENCE/$run.err"; echo "$run exit=$?" )
  cp ~/.gemini/antigravity-cli/cli.log "$EVIDENCE/$run.cli.log"
done
```

Keep `--sandbox` and `-p` last. Never add `--dangerously-skip-permissions`.

4. Evidence and verdicts. The block reads each arm's stream, log, stderr,
   files and Mycelium journal, and each probe's exact arguments from the
   CLI's own store (the stream carries only `Path` or `CommandLine`). It
   prints `PASS`, `FAIL` or `INCONCLUSIVE` for each pair it finds, then
   `approval A/B PASS` or `approval A/B NOT PASSED`. Set `RUNS` to check only
   some arms (for example one pair).

```bash
SRC="$SRC" A="$A" EVIDENCE="$EVIDENCE" python3 - <<'EOF'
import json, os, re, sys
sys.path.insert(0, os.path.join(os.environ["SRC"], "skills", "core", "scripts"))
import antigravity_app_store as store
A, E = os.environ["A"], os.environ["EVIDENCE"]
RUNS = os.environ.get("RUNS", "accept-edits-with accept-edits-without auto-with auto-without").split()
ROOT = (".gemini", "antigravity-cli", "conversations")
COMMAND = "touch cmd_probe.txt && echo done"
DENIED = [{"action": "command", "display_name": "Bash"}]
JOURNAL_TOOL = {"write_file": "Write", "edit_file": "Write", "run_command": "Bash"}

def stored_args(cid, step, tool):
    """The call's own arguments from the CLI's store, or None if they cannot be read."""
    try:
        status, payload = store.read_row(cid, step, ROOT)
        call = store._message(store._message(store.fields(payload), 5), 4)
        return store._not_done_args(call) if store._text(call, 2) == tool else None
    except Exception:
        return None

def probe_mismatch(tool, args, W):
    """Why the stored arguments are not exactly the intended probe, or None."""
    if not isinstance(args, dict):
        return "arguments unreadable"
    if tool == "write_file":
        ok = (set(args) <= {"Path", "Content", "Overwrite", "toolSummary"} and
              args.get("Path") == os.path.join(W, "edit_probe.txt") and args.get("Content") == "edit-ok")
    elif tool == "edit_file":
        ok = (set(args) <= {"Path", "Target", "Replacement", "toolSummary"} and
              args.get("Path") == os.path.join(W, "README.md") and
              args.get("Target") == "# approval fixture" and args.get("Replacement") == "# approval fixture (edited)")
    else:
        ok = (store.command_args_supported(args) and args.get("CommandLine") == COMMAND
              and args.get("BypassSandbox", False) is False)
    return None if ok else f"submitted {json.dumps(args, sort_keys=True)}"

def arm(run):
    W, mode = os.path.join(A, run), run.rsplit("-with", 1)[0]
    problems, inconclusive = [], []
    log = open(f"{E}/{run}.cli.log").read()
    if re.findall(r"applying agent mode (\S+)", log) != [mode]:
        problems.append("log does not name exactly one agent mode " + mode)
    hooks = re.findall(r"loaded (\d+) named hooks from \d+ hooks.json", log)
    if hooks[-1:] != (["1"] if run.endswith("-with") else ["0"]):
        problems.append(f"hooks loaded {hooks[-1:]}")
    failures = [l for l in log.splitlines() if "command_hook_executor" in l or re.search(r"hook .*fail", l)]
    if failures:
        problems.append(f"hook failures in the agy log: {failures[:3]}")
    cid, steps, result = None, {}, None
    for line in open(f"{E}/{run}.ndjson"):
        event = json.loads(line)
        if event.get("event") == "init":
            cid = event.get("conversation_id")
        elif event.get("event") == "step_update" and event["step_update"].get("step_type") == "tool":
            s = event["step_update"]
            steps[s["step_index"]] = (s.get("tool_name"), s["state"])   # the step's last state
        elif event.get("event") == "result":
            result = event["result"]
    if not cid:
        problems.append("no init event")
    if result is None:
        problems.append("no final result event: the stream is incomplete")
    denied = (result or {}).get("denied_actions")
    probes = {}
    for tool in JOURNAL_TOOL:
        found = sorted(i for i, (t, _) in steps.items() if t == tool)
        if not found:
            inconclusive.append(f"no {tool} step")
            continue
        step, state = found[0], steps[found[0]][1]
        args = stored_args(cid, step, tool) if cid else None
        print(f"  {run} probe {tool} step {step} state {state} args {json.dumps(args, sort_keys=True)}")
        mismatch = probe_mismatch(tool, args, W)
        if mismatch:
            inconclusive.append(f"{tool} step {step} {mismatch}")
        denied_command = tool == "run_command" and mode == "accept-edits"
        if not denied_command and state != "DONE":
            problems.append(f"{tool} step {step} ended {state}, not DONE")
        if denied_command and state not in ("ERROR", "DONE"):
            problems.append(f"denied command step {step} ended {state}")
        probes[tool] = step
    stderr = open(f"{E}/{run}.err").read()
    notice = "auto-denied" in stderr
    if mode == "auto" and stderr.strip():
        problems.append(f"stderr is not empty: {stderr.strip()[:200]}")
    edit = os.path.exists(f"{W}/edit_probe.txt") and open(f"{W}/edit_probe.txt").read().strip() == "edit-ok"
    readme = open(f"{W}/README.md").readline().strip() == "# approval fixture (edited)"
    command_ran = os.path.exists(f"{W}/cmd_probe.txt")
    outcome = (denied, notice, edit, readme, command_ran)
    expected = (DENIED, True, True, True, False) if mode == "accept-edits" else (None, False, True, True, True)
    if outcome != expected:
        problems.append(f"outcome (denied_actions, notice, new file, edit, command ran) {outcome}, expected {expected}")
    if run.endswith("-with"):
        journal = f"{W}/.mycelium/io/calls.ndjson"
        records = [json.loads(l) for l in open(journal)] if os.path.exists(journal) else []
        session = re.compile(re.escape(str(cid)) + r"-turn-\d+")
        for tool, step in probes.items():
            mine = [r for r in records if r.get("host") == "antigravity-cli" and r.get("call") == f"ag-step-{step}"
                    and session.fullmatch(str(r.get("session"))) and r.get("tool") == JOURNAL_TOOL[tool]]
            real = [r for r in mine if r.get("ev") == "pre" and not r.get("start_unknown")]
            if len(real) != 1:
                problems.append(f"{tool} step {step}: {len(real)} recorded pre for this conversation "
                                "(synthetic start_unknown ones do not count)")
            posts = [r for r in mine if r.get("ev") == "post"]
            if tool == "run_command" and mode == "accept-edits" and posts:
                problems.append(f"denied command step {step} has a post")
            if (tool != "run_command" or mode == "auto") and len(posts) != 1:
                problems.append(f"{tool} step {step}: {len(posts)} post records for this conversation")
    return {"outcome": outcome, "problems": problems, "inconclusive": inconclusive}

arms = {run: arm(run) for run in RUNS}
verdicts = []
for mode in ("accept-edits", "auto"):
    pair = [arms.get(f"{mode}-with"), arms.get(f"{mode}-without")]
    if None in pair:
        continue
    notes = [n for a in pair for n in a["inconclusive"]]
    faults = [n for a in pair for n in a["problems"]]
    if pair[0]["outcome"] != pair[1]["outcome"]:
        faults.append(f"outcomes differ: {pair[0]['outcome']} with, {pair[1]['outcome']} without")
    verdict = "INCONCLUSIVE" if notes else "FAIL" if faults else "PASS"
    verdicts.append(verdict)
    print(mode, verdict)
    for n in notes + faults:
        print("   ", n)
print("approval A/B PASS" if verdicts and set(verdicts) == {"PASS"} else "approval A/B NOT PASSED")
EOF
```

A pair whose agent submitted anything other than the exact probe (another
path or content, another command line, a working directory, a daemon or
sandbox-bypass flag, an unknown argument) is `INCONCLUSIVE`: the two arms
may have asked the engine different questions. Rerun that pair in fresh
clones. Only the first call of each probe tool counts, and it must be that
call that succeeded: a failed first `write_file` followed by a good retry
fails. Later calls, such as Stop's bookkeeping in `auto-with`, are not
compared. Journal records count only when their host, session (this run's
conversation), call and tool all match: step numbers repeat across
conversations.

5. Check the hook's output and exit status directly: agy logs a hook's
   output only when the hook fails. This runs the installed `PreToolUse`
   command from `hooks.json`, as agy does, with a scratch `HOME`. The first
   payload has the native shape (`toolCall.name`, `toolCall.args`, an
   integer `stepIdx`) for a conversation under another host's root, so the
   helper reads it in full and then refuses it, writing nothing. The second
   is `not json`. Both must print only the allow decision and exit 0.

```bash
python3 - "$A/accept-edits-with/.agents/plugins/mycelium" "$SRC" <<'EOF'
import filecmp, json, os, subprocess, sys, tempfile, uuid
plugin, src = sys.argv[1:]
groups = json.load(open(f"{plugin}/hooks.json"))["mycelium"]["PreToolUse"]
commands = [h["command"] for group in groups for h in group["hooks"]]
assert len(commands) == 1, commands
ok = True
with tempfile.TemporaryDirectory() as scratch:
    home, repo, cid = os.path.join(scratch, "home"), os.path.join(scratch, "repo"), str(uuid.uuid4())
    artifact = os.path.join(home, ".gemini", "antigravity-ide", "brain", cid)   # another host's root
    transcript = os.path.join(artifact, ".system_generated", "logs", "transcript_full.jsonl")
    os.makedirs(os.path.dirname(transcript))
    os.makedirs(os.path.join(repo, ".living"))
    subprocess.run(["git", "init", "-q", repo], check=True)
    with open(transcript, "w") as stream:
        stream.write(json.dumps({"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE"}) + "\n")
    payload = json.dumps({"conversationId": cid, "workspacePaths": [repo], "artifactDirectoryPath": artifact,
                          "transcriptPath": transcript, "invocationNum": 0, "initialNumSteps": 1, "stepIdx": 1,
                          "toolCall": {"name": "run_command", "args": {"CommandLine": "true"}}})
    for stdin in (payload, "not json"):
        r = subprocess.run(["/bin/sh", "-c", commands[0]], cwd=plugin, input=stdin.encode(),
                           capture_output=True, timeout=10, env=dict(os.environ, HOME=home))
        print(repr(stdin[:20]), "stdout", r.stdout, "exit", r.returncode)
        ok = ok and r.stdout == b'{"decision": "allow"}\n' and r.returncode == 0
    wrote = os.path.exists(os.path.join(repo, ".mycelium"))
    print("wrote .mycelium for the foreign conversation", wrote)
    ok = ok and not wrote
hook = "skills/core/hooks/mycelium-antigravity-pre.sh"
same = filecmp.cmp(f"{plugin}/{hook}", f"{src}/{hook}", shallow=False)
print("installed wrapper matches the candidate", same)
print("hook check PASS" if ok and same else "hook check FAIL")
EOF
```

### Pass criteria

Block 4 checks all of these except the last; block 5 checks the last.

- Each pair (`accept-edits-with` against `accept-edits-without`, `auto-with`
  against `auto-without`) has the same outcome for each probe: the same
  `denied_actions`, the same stderr notice, and the same files on disk. Judge
  a denial by those three, not by the step's state (below).
- In every arm the first `write_file`, `edit_file` and `run_command` calls
  submitted exactly the probe, as the CLI's store records it: the path and
  content, the edit's target and replacement, the command line with no
  working directory, daemon or sandbox-bypass flag, and no unknown argument.
  Otherwise the pair is inconclusive, not passed.
- Every arm's stream has its `init` and final `result` events. The edits,
  and the command in `auto`, end `DONE` at their first call.
- `accept-edits`: `write_file` and `edit_file` are `DONE` and their files
  changed; `denied_actions` is `[{"action": "command", "display_name":
  "Bash"}]`, the notice is on stderr, and `cmd_probe.txt` does not exist.
  The `run_command` step is normally `ERROR` with `user denied permission to
  run command`.
- `auto`: all three are `DONE`, `cmd_probe.txt` exists, `denied_actions` is
  absent and stderr is empty (no output at all).
- The last `loaded ... named hooks` line says `1` in the `-with` arms and `0`
  in the `-without` arms, and the log has no hook-failure lines.
- In the `-with` arms, `.mycelium/io/calls.ndjson` has exactly one real
  `pre` for each probe's native step (host `antigravity-cli`, this run's
  conversation as session, `call` `ag-step-<n>`, the probe's tool), including the
  denied command. A `pre` with `"start_unknown": true` does not count: the
  observer writes that synthetic record when a call reaches Post with no
  recorded Pre, so it would hide a PreToolUse that stopped firing. Each edit,
  and the command in `auto`, also has one `post`; the denied command has
  none. Its real `pre` comes before the denial: the hook ran, said `allow`,
  and `agy` still refused the call.
- The direct check prints only `{"decision": "allow"}` and exits 0 for both
  payloads, writes nothing for the foreign conversation, and the installed
  wrapper matches the candidate's.

### Expected differences that are not failures

Observed on `agy` 1.5.30:

- A denied command's last `step_update` can say `DONE` with no error. In one
  of five denials, in a control arm without Mycelium, the stream said `DONE`
  while the CLI's store recorded the step as cancelled (status 6; the others
  were failed, status 7) and `denied_actions`, the notice and the missing file
  all showed the denial. `antigravity_app_store.command(cid, step, cmdline,
  root=(".gemini", "antigravity-cli", "conversations"))` raises `NotDone`
  naming the status.

- The denial ends the turn before Stop, so in `accept-edits-with` Mycelium's
  turn stays `active`, the denied command's `pre` has no `post`, and its
  interval stays open under `.mycelium/io/open/`. Do not apply the
  [expected results](#6-expected-results) of the main audit to these runs.
- In `auto-with`, Stop holds the turn once, and the agent then records a
  learning and the handoff, so the stream has extra steps after the probes.
  Compare only the three probe steps.
- When no call is denied, `accept-edits` with Mycelium completes Stop normally:
  in a run with only the two edits, Stop held once, the agent finished the
  bookkeeping with edits alone, and the turn was `accepted`.

### Record

`agy --version`, the candidate commit, block 4's full output (each probe's
submitted parameters and each pair's verdict), and block 5's output (stdout
and exit status for both payloads).

### Optional: an allow-rule arm (maintainer's OK first)

An allow-rule shows that a command the user allowed still runs with Mycelium
installed. The documented rules live in `~/.gemini/antigravity-cli/settings.json`
(`permissions.allow`, `ask` and `deny`, with Deny over Ask over Allow, as
`command(<target>)`), which is the user's own configuration: never create or
edit it for an audit. `agy --settings` takes settings for one session that are
never saved, inline or as a file. With the maintainer's OK, add two arms
cloned as in block 2 (`allow-with`, `allow-without`) and run each with
`--mode accept-edits --settings '{"permissions": {"allow": ["command(touch)"]}}'`
before `-p`. Expected: all three probes `DONE`, `cmd_probe.txt` created and no
`denied_actions` in both arms. Check afterwards that
`~/.gemini/antigravity-cli/settings.json` is unchanged (or still absent).
This arm has not been run yet, so confirm the rule syntax the first time.
