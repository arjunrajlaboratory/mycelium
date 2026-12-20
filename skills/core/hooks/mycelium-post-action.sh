#!/usr/bin/env bash
# mycelium-post-action.sh — PostToolUse hook (Bash)
# Detects analysis/data/algorithm work, appends the run to the session log,
# and once per work cycle tells the agent what to record in .living/ before
# the turn ends (facts and a completion criterion; the core skill's
# "Post-Action Hook Protocol" section is the full description). Claude's
# failed runs (PostToolUseFailure) belong to the data tracker; this hook is
# not registered for them and ignores one if it is delivered anyway.
#
# Debounced: fires once per work cycle. Resets when .living/ is updated.
#
# Install: Add to .claude/settings.local.json under "PostToolUse" hooks
#   with matcher "Bash"
# Input: JSON on stdin with {tool_name, tool_input: {command}, ...}
# Output: JSON with structured additionalContext directive when triggered

set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$HERE/mycelium-hook-lib.sh"

INPUT=$(cat)

mycelium_payload_preload INPUT 'get:tool_input.command' 'get:cwd' 'opt:session_id' 'exit:' \
  'opt:hook_event_name' 'opt:tool_use_id' 'get:tool_input.run_in_background' 'opt:error' \
  'get:tool_response.backgroundTaskId'
if mycelium_python_stalled; then exit 0; fi

# A failed Claude call touches no session state here: no log line, no work,
# no reopened transaction, so it can never make Stop ask for a .living/
# update that a failed run did not ask for before (a stale or hand-made
# registration could still deliver one).
_EVENT=$(mycelium_json_get_optional_string 'hook_event_name' INPUT) || _EVENT=""
if [[ "$_EVENT" == "PostToolUseFailure" ]]; then
  exit 0
fi

# Extract the command that was run
COMMAND=$(mycelium_json_get 'tool_input.command' INPUT)
if [[ -z "$COMMAND" ]]; then
  exit 0
fi

# --- Detection: is this a proven significant code execution? ---

# Share the data-lineage parser's command-position and control-flow checks so
# skipped compound branches and interpreter text used as arguments cannot open
# a false bookkeeping cycle.
SESSION_CWD=$(mycelium_json_get 'cwd' INPUT)
if [[ -z "$SESSION_CWD" || ! -d "$SESSION_CWD" ]]; then
  SESSION_CWD=$(pwd)
fi
# Read each host's exit evidence via the shared helper (see
# mycelium_post_tool_bash_exit in mycelium-hook-lib.sh).
mycelium_post_tool_bash_exit INPUT
BASH_EXIT="$MYCELIUM_BASH_EXIT"
DETECTOR="${MYCELIUM_EXECUTION_HELPER:-$HERE/../scripts/extract_data_lineage_event.py}"
if [[ ! -f "$DETECTOR" ]]; then
  exit 0
fi
DETECT_ARGS=(
  --cwd "$SESSION_CWD"
  --ts "$(date +%Y-%m-%dT%H:%M:%S%z)"
  --bash-cmd "$COMMAND"
  --check-post-action
  --log-command
)
if [[ "$BASH_EXIT" =~ ^-?[0-9]+$ ]]; then
  DETECT_ARGS+=(--bash-exit "$BASH_EXIT")
fi
# On a pass the detector prints the run's label for the session log: the
# repo-relative paths of the scripts it verified, never arguments (the log is
# committed). The label is ASCII; its formatting never changes the verdict.
if ! LOG_COMMAND=$(python3 "$DETECTOR" "${DETECT_ARGS[@]}" 2>/dev/null); then
  exit 0
fi
LOG_COMMAND="${LOG_COMMAND//$'\n'/ }"
# Bash 3.2 and 5 differ on a quoted quote in a replacement; a variable is portable.
_LOG_QUOTE="'"
LOG_COMMAND="${LOG_COMMAND//\`/$_LOG_QUOTE}"

# --- Repo and .living/ checks ---

# The session's directory, not the hook process's: a host may run hooks in
# the main checkout while the session works in a linked worktree (issue #144).
HOST_SESSION_ID=$(mycelium_json_get_optional_string 'session_id' INPUT) \
  || HOST_SESSION_ID=""
REPO_ROOT=$(mycelium_session_repo_root "$SESSION_CWD" "$HOST_SESSION_ID")
if [[ -z "$REPO_ROOT" ]]; then
  exit 0
fi
# The detector above already proved this command is analysis, so a live host
# session whose earlier turn's Stop closed its transaction reopens it. Also
# verify .mycelium/helper.py in the same state batch (zero extra Python starts).
mycelium_prepare_locked_post_tool_state "$REPO_ROOT" "$INPUT" reopen check-helper || exit 0
trap mycelium_release_session_lock EXIT

LIVING_DIR="$REPO_ROOT/.living"
if [[ ! -d "$LIVING_DIR" ]]; then
  exit 0
fi

# --- Build combined directive ---

ACTIVE_LOG_FILE="$STATE_DIR/active-session-log.tmp"
LOG_PATH=""
LIVING_DIRECTIVE=""

# Part 1: the hook records every proven analysis run in the session log
# itself (no debounce): the time, the redacted command and the exit status,
# which it already knows. Asking the agent for them after every command cost
# a reminder per command; the agent now adds only a one-line note of what the
# runs showed, asked once per cycle in the protocol below. SessionStart stores
# the log path on line 1 of the marker; the locked state call above read and
# validated it. These lines live under .living/log/, which Stop's ".living/
# updated" check and changed-file counts both exclude, so they never stand in
# for the agent's own entries.
if [[ -f "$ACTIVE_LOG_FILE" && "$MYCELIUM_MARKER_STATE" == valid ]]; then
  LOG_PATH="$MYCELIUM_MARKER_LOG"
fi
if [[ -n "$LOG_PATH" && -f "$LOG_PATH" && ! -L "$LOG_PATH" ]]; then
  _LOG_EXIT="$BASH_EXIT"
  if [[ "$MYCELIUM_BACKGROUND_LAUNCH" == 1 ]]; then
    _LOG_EXIT="pending (background job)"
  elif [[ ! "$_LOG_EXIT" =~ ^-?[0-9]+$ ]]; then
    _LOG_EXIT="unknown"
  fi
  printf '\n### %s — ran `%s`\n- Exit: %s\n' \
    "$(date +%H:%M)" "${LOG_COMMAND:-analysis command}" "$_LOG_EXIT" \
    >> "$LOG_PATH" 2>/dev/null || true
fi

# Single-quote a template whose <placeholders> the agent fills in place.
mycelium_single_quoted() { local quote="'" escaped="'\\''"; printf "'%s'" "${1//$quote/$escaped}"; }

# The registry row is keyed by the session ID in the active log's front
# matter. Name it exactly: an agent left to infer an ID writes a second row
# for the same session. Without a resolvable ID, Stop owns the row entirely.
REGISTRY_FACT="Registry: do not edit .living/log/LOG_REGISTRY.md; Stop writes this session's LOG_REGISTRY.md row."
if [[ -n "${LOG_PATH:-}" && -f "$LOG_PATH" ]]; then
  _REGISTRY_SESSION_ID=$({ grep -m1 '^session_id:' "$LOG_PATH" || true; } | sed 's/^session_id: *//')
  if [[ "$_REGISTRY_SESSION_ID" =~ ^[A-Za-z0-9._-]+$ ]]; then
    _REGISTRY_LOG=$(basename "$LOG_PATH")
    _REGISTRY_PROJECT=$({ grep -m1 '^project:' "$LOG_PATH" || true; } | sed 's/^project: *//' | mycelium_registry_cell)
    _REGISTRY_DATE=$(date +%Y-%m-%d)
    _REGISTRY_FILE="$(dirname "$LOG_PATH")/LOG_REGISTRY.md"
    _REGISTRY_ROW=$(mycelium_single_quoted "| ${_REGISTRY_DATE} | ${_REGISTRY_SESSION_ID} | ${_REGISTRY_PROJECT} |  |  |  | <summary> | <key outputs> | active | <tags> | [log](${_REGISTRY_LOG}) |")
    _REGISTRY_COMMAND="python3 $(mycelium_helper_cmd upsert_registry_row "${HERE}/../scripts/upsert_registry_row.py") $(mycelium_shell_word "$_REGISTRY_FILE") ${_REGISTRY_SESSION_ID} ${_REGISTRY_ROW}"
    REGISTRY_FACT="Registry: this session's LOG_REGISTRY.md row is Session ID \`${_REGISTRY_SESSION_ID}\`, Log [log](${_REGISTRY_LOG}); never use another ID. Record a 1-sentence past-tense Summary, semicolon-separated Key Outputs, and Tags with exactly: ${_REGISTRY_COMMAND}. Stop fills the factual columns. Cells are single-quoted: write no | and no apostrophe in them (rephrase, e.g. did not)."
  fi
fi

# Part 2: the protocol, once per work cycle.
REMINDER_FILE="$STATE_DIR/mycelium-reminded.tmp"
mkdir -p "$STATE_DIR"

SESSION_CHANGES_HELPER="${MYCELIUM_SESSION_CHANGES_HELPER:-$HERE/../scripts/session_file_changes.py}"
# The cycle's first analysis run shows the protocol, also when an edit
# opened the cycle before it (the usual edit-then-run flow). Later runs in
# the same cycle do not; a new cycle (after a .living/ update) clears the mark.
# As with an edit containing its own reflection, don't snapshot past notes
# written inside the matched non-overlapping foreground Bash call itself.
CALL_ID=$(mycelium_json_get_optional_string 'tool_use_id' INPUT) || CALL_ID=""
if [[ "${MYCELIUM_BACKGROUND_LAUNCH:-0}" != 1 ]] \
  && [[ -n "$HOST_SESSION_ID" && -n "$CALL_ID" && -f "$SESSION_CHANGES_HELPER" ]] \
  && python3 "$SESSION_CHANGES_HELPER" notes-during-bash --repo-root "$REPO_ROOT" \
    --state-dir "${MYCELIUM_SHARED_STATE_DIR:-$REPO_ROOT/.mycelium}" \
    --session-dir "$SESSION_CWD" \
    --baseline "$STATE_DIR/living-reminder-baseline.json" \
    --session-baseline "$STATE_DIR/session-file-baseline.json" \
    --identity "$(mycelium_hook_host)" "$HOST_SESSION_ID" "$CALL_ID" >/dev/null 2>&1; then
  mycelium_note_recovered_work || true
else
  mycelium_refresh_work_cycle "$REPO_ROOT" "$SESSION_CHANGES_HELPER" "$SESSION_CWD" || true
fi
# The mark is written only after the protocol was emitted (below), still
# under the session lock, so a lost first emission is retried next run.
SHOULD_REMIND=false
if ! mycelium_protocol_shown; then
  SHOULD_REMIND=true
fi

if [[ "$SHOULD_REMIND" == true ]]; then
  # The global store the Python tools write to (MYCELIUM_GLOBAL_KNOWLEDGE_DIR,
  # MYCELIUM_KNOWLEDGE_DIR, or ~/.mycelium/knowledge), shell-quoted.
  KNOWLEDGE_TARGET=$(mycelium_shell_word "$(mycelium_knowledge_dir)")
  # The checked writer: it validates fields and refuses paths, private URLs and
  # project names before anything reaches the shared global store.
  RECORD_HELPER=$(mycelium_helper_cmd record_living_entry "${HERE}/../scripts/record_living_entry.py")
  # When this session began, which the agent cannot know: the owned log's
  # started: field, as Stop reads it (session-start-ts.tmp can be stale or
  # garbled). Without a valid, non-future start there is no cutoff to give.
  GIT_LOG_HINT=""
  if [[ -n "$LOG_PATH" && -f "$LOG_PATH" ]]; then
    _FM_STARTED=$({ grep -m1 '^started:' "$LOG_PATH" 2>/dev/null || true; } \
      | sed 's/^started:[[:space:]]*//; s/[[:space:]]*$//')
    _SESSION_START=""
    if [[ "$_FM_STARTED" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}[+-][0-9]{4}$ ]]; then
      _SESSION_START=$(date -j -f "%Y-%m-%dT%H:%M:%S%z" "$_FM_STARTED" +%s 2>/dev/null \
        || date -d "$_FM_STARTED" +%s 2>/dev/null || true)
    fi
    if [[ "$_SESSION_START" =~ ^[0-9]{1,12}$ ]] && (( 10#$_SESSION_START <= $(date +%s) + 300 )); then
      GIT_LOG_HINT=" git log --since=@${_SESSION_START} lists this session's commits."
    fi
  fi
  if [[ -n "$LOG_PATH" ]]; then
    LOG_FACT="Session log: Mycelium appends each analysis run's time, command and exit status to ${LOG_PATH}. Add a one-line note of what the runs showed under the latest entries. The log is append-only: append to it; never rewrite it (Stop needs its header)."
  else
    LOG_FACT="Session log: this session has no active log; Stop records the session."
  fi
  # Facts and one completion criterion; the order and timing are the agent's.
  # The core skill's "Post-Action Hook Protocol" section is the one full
  # description; keep the two consistent.
  LIVING_DIRECTIVE="MYCELIUM POST-ACTION PROTOCOL: the last command ran analysis, data-processing or algorithm code. Before this turn ends, .living/ should hold what this work taught (learnings, decisions, findings) and the handoff should cover the session: the next session starts from these files, and Stop checks that .living/ changed. When to write them is up to you; once the results are known is usually the right time. The core skill's \"Post-Action Hook Protocol\" section is the full description; below are the facts from this session.${MYCELIUM_NL}${MYCELIUM_NL}Where entries go:${MYCELIUM_NL}- How the tool, pipeline or code behaves (a gotcha, edge case, failure) → .living/learnings.md${MYCELIUM_NL}- What the data or analysis showed about the domain (a result, a confirmed or refuted hypothesis; not tooling) → .living/findings/{topic}.md, reusing a topic from the meta-project's .living/findings/INDEX.md when one fits, with a row in .living/findings/FINDINGS_REGISTRY.md${MYCELIUM_NL}- A non-obvious design choice → .living/decisions.md, with the fields in skills/core/templates/decision-log-entry.md; one that replaces an earlier entry names it in **Supersedes**: by date and exact heading title, and the earlier entry stays as it is${MYCELIUM_NL}- New or changed outputs → their manifest (ANALYSIS_MANIFEST.md, DATA_MANIFEST.md or ALGORITHM_MANIFEST.md) and the folder's UPPER_SNAKE_CASE.md${MYCELIUM_NL}- Future work → todo/, with its registry row through upsert_table_row.py${MYCELIUM_NL}Conventions and convention feedback can wait until three or more learnings share a theme; the skill section covers them.${MYCELIUM_NL}${MYCELIUM_NL}Writer: python3 ${RECORD_HELPER} learning, decision or finding (--help lists the fields) validates an entry and appends it under a lock. An entry written by hand follows its template. Format: ### [YYYY-MM-DD] Title, because the parser reads only that heading level. A learning then carries Category/Rule/Applies when/Does NOT apply when/What happened/Why it matters/Resolution/Tags/mitigation_type/structural_mitigation_candidate (skills/core/templates/learning-entry.md); harden skips a learning without its mitigation fields. A learning's mitigation_type follows the rule in skills/core/templates/learning-entry.md: structural only when a shipped test, assertion, type constraint, frozenset or schema validation enforces it; otherwise convention when a .living/conventions.md entry covers it; otherwise ambient-awareness. structural_mitigation_candidate names the test or check that would catch it.${MYCELIUM_NL}${MYCELIUM_NL}Knowledge promotion: a learning that applies beyond this project (an API quirk, a debugging or testing pattern, an environment gotcha; not this project's implementation) also goes to the global store through the same script's global subcommand, never by appending to ${KNOWLEDGE_TARGET}/{domain}.md yourself: global --global-dir ${KNOWLEDGE_TARGET} --domain {domain} --title <the learnings.md title, copied verbatim> --what <the pattern> --evidence <what showed it, generically> --when-useful <trigger condition> --promoted-by 'inline by mycelium'. Copy the title verbatim: the daily knowledge audit matches promoted learnings to their source by title, ignoring only case and punctuation, so a reworded title is offered for promotion again. The script refuses a path, URL or project name; generalize and rerun. Domains: python-patterns, debugging-patterns, external-apis, data-pipelines, testing-patterns, git-workflows, environment-setup, figure-standards, scientific-analysis, llm-patterns, writing-conventions, publishing-workflows, spatial-biology, data-formats. If no domain fits, skip promotion.${MYCELIUM_NL}${MYCELIUM_NL}${LOG_FACT}${MYCELIUM_NL}${MYCELIUM_NL}${REGISTRY_FACT}${MYCELIUM_NL}${MYCELIUM_NL}Handoff: update .mycelium/last-session.md with a cumulative five-section summary of the whole session under exactly these headings, in this order, each with content: \`## What was worked on\`, \`## Key decisions made\`, \`## Blockers & surprises\`, \`## Current state\`, \`## Next steps\`. Each section needs at least one line of prose or a bullet besides its subheadings; write \`- None.\` when there is nothing to report. The \`### Locked decisions\` subsection (under \`## Key decisions made\`) and the \`### Dead ends — do not redo\` subsection (under \`## Blockers & surprises\`) are optional; Stop accepts a handoff without them. \`## Current state\` describes the project, not Stop status. Use these headings; a handoff that does not match a supported heading schema is replaced by a generic fallback at Stop.${GIT_LOG_HINT}${MYCELIUM_NL}${MYCELIUM_NL}If you are a subagent: record learnings, decisions and findings only; the agent that started you does the rest."
fi

# Identified roots author their private handoff; accepted Stop publishes that
# complete file to the shared resume pointer under the global lifecycle lock.
# Bash 3.2 keeps the backslash of an escaped slash in a replacement; plain
# variables are portable.
_SHARED_HANDOFF=".mycelium/last-session.md"
_PRIVATE_HANDOFF="${STATE_DIR}/last-session.md"
LIVING_DIRECTIVE="${LIVING_DIRECTIVE//$_SHARED_HANDOFF/$_PRIVATE_HANDOFF}"
if [[ -n "$LIVING_DIRECTIVE" ]]; then
  LIVING_DIRECTIVE="${LIVING_DIRECTIVE}${MYCELIUM_NL}${MYCELIUM_NL}CONCURRENT WRITER SAFETY: Mutate LOG_REGISTRY.md only with python3 $(mycelium_helper_cmd upsert_registry_row "${HERE}/../scripts/upsert_registry_row.py"). Mutate FINDINGS_REGISTRY.md and TODO_REGISTRY.md only with python3 $(mycelium_helper_cmd upsert_table_row "${HERE}/../scripts/upsert_table_row.py"). Do not use an unlocked read/edit/write sequence for a shared table."
fi

# Part 3: workflow-tool choice (debounced once per unresolved state per root
# session). The choice otherwise lives only in the analyze skill and
# MYCELIUM.md, which a session can skip. It is independent of the work-cycle
# reminder above (so an edit opening a cycle never consumes it), and once
# emitted for RC 2 (undecided) or RC 3 (unreadable) it is recorded under
# $STATE_DIR/workflow-prompted.tmp only after emission succeeds. Transitions
# observed on an analysis run (0 chosen, 2 <-> 3), compaction/resume/clear,
# abandoned cleanup, fresh sessions, and accepted Stop clear it (non-analysis
# commands such as setup_workflow.py exit early before locking).
# Classify the recorded choice with bash builtins only (hooks pin their Python
# launches): 0 chosen, 2 undecided, 3 unreadable. This mirrors
# setup_workflow.py's load() loosely; the agent runs the real status check.
WORKFLOW_DIRECTIVE=""
SHOULD_MARK_WORKFLOW=false
WORKFLOW_HELPER="$HERE/../scripts/setup_workflow.py"
WORKFLOW_FILE="$LIVING_DIR/workflow.json"
WORKFLOW_TOOL_RE='"tool"[[:space:]]*:[[:space:]]*"(snakemake|dvc|none)"'
WORKFLOW_CONFLICT_RE=$'(^|\n)(<<<<<<<|=======|>>>>>>>)'
if [[ -L "$WORKFLOW_FILE" ]]; then
  WORKFLOW_RC=3
elif [[ ! -e "$WORKFLOW_FILE" ]]; then
  WORKFLOW_RC=2
elif [[ ! -f "$WORKFLOW_FILE" || ! -r "$WORKFLOW_FILE" ]]; then
  WORKFLOW_RC=3
else
  WORKFLOW_JSON=""
  IFS= read -r -d '' WORKFLOW_JSON < "$WORKFLOW_FILE" || true
  if [[ "$WORKFLOW_JSON" =~ $WORKFLOW_TOOL_RE && ! "$WORKFLOW_JSON" =~ $WORKFLOW_CONFLICT_RE ]]; then
    WORKFLOW_RC=0
  else
    WORKFLOW_RC=3
  fi
fi
if [[ "$WORKFLOW_RC" == 0 ]]; then
  mycelium_clear_workflow_prompted
elif [[ -f "$WORKFLOW_HELPER" ]] && ! mycelium_workflow_prompted_for "$WORKFLOW_RC"; then
  WORKFLOW_STATUS_CMD="python3 $(mycelium_helper_cmd setup_workflow "$WORKFLOW_HELPER") --target-dir $(mycelium_shell_word "$REPO_ROOT") status"
  if [[ "$WORKFLOW_RC" == 2 ]]; then
    WORKFLOW_DIRECTIVE="WORKFLOW TOOL (read before the protocol below): This repository has not chosen how to track analysis steps. Run ${WORKFLOW_STATUS_CMD} and ask the user what it says to ask (Snakemake, DVC, or neither) before keeping any result. Until they answer, treat what this command wrote as provisional: do not cite it in findings, registered values, or reports. If they choose Snakemake or DVC, rerun the analysis through a declared step before keeping its outputs. A quick look that keeps nothing needs no choice. A subagent does not ask the user: it reports this to the agent that started it."
    SHOULD_MARK_WORKFLOW=true
  elif [[ "$WORKFLOW_RC" == 3 ]]; then
    WORKFLOW_DIRECTIVE="WORKFLOW TOOL (read before the protocol below): .living/workflow.json does not hold a readable workflow choice. Run ${WORKFLOW_STATUS_CMD}, tell the user what it reports, and repair the file with them before keeping any result. Until then, treat what this command wrote as provisional; if the repaired choice is Snakemake or DVC, rerun the analysis through a declared step before keeping its outputs. A subagent does not ask the user: it reports this to the agent that started it."
    SHOULD_MARK_WORKFLOW=true
  fi
fi

# Part 4: a DVC run in a repository that chose a tool goes into the
# declared-step record. Snakemake exports from its own onsuccess handler; DVC
# has none, so a run whose command did not export is followed by this line.
# DVC may be called by path (a venv's bin/dvc), quoted or not.
# It is advice, matched on the command text: the detector above proved some
# analysis ran, not which. Experiments run outside the workspace (`--temp`,
# `--run-all`, `--queue`) get no export line: the workspace lock still
# describes the previous run until one is applied.
EXPORT_DIRECTIVE=""
EXPORT_HELPER="$HERE/../scripts/export_declared_steps.py"
DVC_Q="[\"']"
DVC_WORD="(${DVC_Q}([^\"']*/)?dvc${DVC_Q}|([^[:space:];&|()<>\"']*/)?dvc)"
DVC_RUN_RE='(^|[^[:alnum:]_./-])'"$DVC_WORD"'([[:space:]]+(--cd[[:space:]]+[^[:space:]]+|-[^[:space:]]+))*[[:space:]]+(repro|exp([[:space:]]+-[^[:space:]]+)*[[:space:]]+run|experiments([[:space:]]+-[^[:space:]]+)*[[:space:]]+run|stage([[:space:]]+-[^[:space:]]+)*[[:space:]]+add)([[:space:];&|()]|$)'
DVC_ELSEWHERE_RE='(^|[[:space:]])--(temp|run-all|queue)([[:space:]=]|$)'
_EXPORT_Q_DQ='"(([^"\\]|\\.)*/)?(helper|mycelium_helper)\.py"'
_EXPORT_Q_SQ="'(([^']|'\"'\"'|'\\\\'')*/)?(helper|mycelium_helper)\\.py'"
_EXPORT_Q_ANSIC="\\\$'(([^'\\\\]|\\\\.)*/)?(helper|mycelium_helper)\\.py'"
_EXPORT_Q_BARE='(([^[:space:];&|()"'\''\\]|\\.)*/)?(helper|mycelium_helper)\.py'
_EXPORT_ROOT_VAL='"([^"\\]|\\.)+"|'\''([^'\'']|'\''"'\''"'\''|'\''\\'\'''\'')+'\''|\$'\''([^'\''\\]|\\.)+'\''|([^[:space:];&|()"'\''\\]|\\.)+'
EXPORT_LAUNCHER_RE='(^|[;&|][[:space:]]*)([^[:space:];&|()]*[/])?python3?[[:space:]]+('"${_EXPORT_Q_DQ}|${_EXPORT_Q_SQ}|${_EXPORT_Q_ANSIC}|${_EXPORT_Q_BARE}"')[[:space:]]+["'\'']?export[_-]declared[_-]steps(\.py)?["'\'']?[[:space:]]+(--root([[:space:]]+('"${_EXPORT_ROOT_VAL}"')|=('"${_EXPORT_ROOT_VAL}"'))[[:space:]]+)?dvc([[:space:]]+[0-9]*[<>][^[:space:];&|()]*)*([[:space:]]*([;&|]|$))'
if [[ "$WORKFLOW_RC" == 0 && -f "$EXPORT_HELPER" && "$COMMAND" =~ $DVC_RUN_RE \
  && ! "$COMMAND" =~ $DVC_ELSEWHERE_RE \
  && "$COMMAND" != *export_declared_steps.py* \
  && ! "$COMMAND" =~ $EXPORT_LAUNCHER_RE ]]; then
  EXPORT_DIRECTIVE="DECLARED STEPS: Export this DVC run to Mycelium's record before keeping its results: python3 $(mycelium_helper_cmd export_declared_steps "$EXPORT_HELPER") --root $(mycelium_shell_word "$REPO_ROOT") dvc (with the Python DVC is installed in). Then commit .living/log/declared-steps/ with the results. Next time run the exporter in the same command as dvc repro, as the workflow guide shows."
fi

# Assemble and emit single JSON
COMBINED=""
for _part in "$WORKFLOW_DIRECTIVE" "$EXPORT_DIRECTIVE" "$LIVING_DIRECTIVE"; do
  if [[ -n "$_part" ]]; then
    if [[ -n "$COMBINED" ]]; then
      COMBINED="${COMBINED}${MYCELIUM_NL}${MYCELIUM_NL}---${MYCELIUM_NL}${MYCELIUM_NL}${_part}"
    else
      COMBINED="$_part"
    fi
  fi
done
if [[ -z "$COMBINED" ]]; then
  exit 0
fi

_EMIT_STATUS=0
mycelium_emit_context "PostToolUse" "$COMBINED" || _EMIT_STATUS=$?
if (( _EMIT_STATUS == 0 )) && [[ -n "$LIVING_DIRECTIVE" && "$SHOULD_REMIND" == true ]]; then
  mycelium_mark_protocol_shown || true
fi
if (( _EMIT_STATUS == 0 )) && [[ -n "$WORKFLOW_DIRECTIVE" && "$SHOULD_MARK_WORKFLOW" == true ]]; then
  mycelium_mark_workflow_prompted "$WORKFLOW_RC" || true
fi
exit "$_EMIT_STATUS"
