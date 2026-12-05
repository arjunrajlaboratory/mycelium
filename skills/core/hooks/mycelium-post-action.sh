#!/usr/bin/env bash
# mycelium-post-action.sh — Claude Code PostToolUse hook (Bash matcher)
# Detects analysis/data/algorithm work and directs Claude to execute
# the mycelium post-action protocol (manifest + .living/ updates).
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

mycelium_payload_preload INPUT 'get:tool_input.command' 'get:cwd' 'opt:session_id' 'exit:'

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
BASH_EXIT=$(mycelium_bash_exit INPUT)
if [[ -z "$BASH_EXIT" && "$(mycelium_hook_host)" == "claude" ]]; then
  BASH_EXIT=0
fi
DETECTOR="${MYCELIUM_EXECUTION_HELPER:-$HERE/../scripts/extract_data_lineage_event.py}"
if [[ ! -f "$DETECTOR" ]]; then
  exit 0
fi
DETECT_ARGS=(
  --cwd "$SESSION_CWD"
  --ts "$(date +%Y-%m-%dT%H:%M:%S%z)"
  --bash-cmd "$COMMAND"
  --check-post-action
)
if [[ "$BASH_EXIT" =~ ^-?[0-9]+$ ]]; then
  DETECT_ARGS+=(--bash-exit "$BASH_EXIT")
fi
if ! python3 "$DETECTOR" "${DETECT_ARGS[@]}" >/dev/null 2>&1; then
  exit 0
fi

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
# session whose earlier turn's Stop closed its transaction reopens it.
mycelium_prepare_locked_post_tool_state "$REPO_ROOT" "$INPUT" reopen || exit 0
trap mycelium_release_session_lock EXIT

LIVING_DIR="$REPO_ROOT/.living"
if [[ ! -d "$LIVING_DIR" ]]; then
  exit 0
fi

# --- Build combined directive ---

ACTIVE_LOG_FILE="$STATE_DIR/active-session-log.tmp"
LOG_DIRECTIVE=""
LIVING_DIRECTIVE=""

# Part 1: Log append (always fires, no debounce)
if [ -f "$ACTIVE_LOG_FILE" ]; then
  # SessionStart stores the log path on line 1 and the owning session's
  # timestamp on line 2. Only the path belongs in the agent directive. The
  # locked state call above already read and validated the marker.
  if [[ "$MYCELIUM_MARKER_STATE" == valid ]]; then
    LOG_PATH="$MYCELIUM_MARKER_LOG"
    LOG_DIRECTIVE="SESSION LOG UPDATE: Append a 2-3 line timestamped entry to ${LOG_PATH} describing what you just did, the result, and any notable outputs. This log is append-only: append to it; never rewrite it (Stop needs its header). Format: ### HH:MM — <action title> followed by bullet points with Command, Result, and Output fields as applicable."
  fi
fi

# Render a value as one shell word for a command the agent will run: paths and
# front-matter text are data, never syntax (quotes, backticks, $(...)).
mycelium_shell_word() { printf '%q' "$1"; }
# Single-quote a template whose <placeholders> the agent fills in place.
mycelium_single_quoted() { local quote="'" escaped="'\\''"; printf "'%s'" "${1//$quote/$escaped}"; }

# The registry row is keyed by the session ID in the active log's front
# matter. Name it exactly: an agent left to infer an ID writes a second row
# for the same session. Without a resolvable ID, Stop owns the row entirely.
REGISTRY_STEP="8. LOG REGISTRY: Do not edit .living/log/LOG_REGISTRY.md; Stop writes this session's LOG_REGISTRY.md row."
if [[ -n "${LOG_PATH:-}" && -f "$LOG_PATH" ]]; then
  _REGISTRY_SESSION_ID=$({ grep -m1 '^session_id:' "$LOG_PATH" || true; } | sed 's/^session_id: *//')
  if [[ "$_REGISTRY_SESSION_ID" =~ ^[A-Za-z0-9._-]+$ ]]; then
    _REGISTRY_LOG=$(basename "$LOG_PATH")
    _REGISTRY_PROJECT=$({ grep -m1 '^project:' "$LOG_PATH" || true; } | sed 's/^project: *//' | mycelium_registry_cell)
    _REGISTRY_DATE=$(date +%Y-%m-%d)
    _REGISTRY_FILE="$(dirname "$LOG_PATH")/LOG_REGISTRY.md"
    _REGISTRY_ROW=$(mycelium_single_quoted "| ${_REGISTRY_DATE} | ${_REGISTRY_SESSION_ID} | ${_REGISTRY_PROJECT} |  |  |  | <summary> | <key outputs> | active | <tags> | [log](${_REGISTRY_LOG}) |")
    _REGISTRY_COMMAND="python3 $(mycelium_shell_word "${HERE}/../scripts/upsert_registry_row.py") $(mycelium_shell_word "$_REGISTRY_FILE") ${_REGISTRY_SESSION_ID} ${_REGISTRY_ROW}"
    REGISTRY_STEP="8. LOG REGISTRY: This session's row is Session ID \`${_REGISTRY_SESSION_ID}\`, Log [log](${_REGISTRY_LOG}); never use another ID. Record a 1-sentence past-tense Summary, semicolon-separated Key Outputs, and Tags with exactly: ${_REGISTRY_COMMAND}. Stop fills the factual columns. Cells are single-quoted: write no | and no apostrophe in them (rephrase, e.g. did not)."
  fi
fi

# Part 2: .living/ update reminder (debounced — existing behavior)
REMINDER_FILE="$STATE_DIR/mycelium-reminded.tmp"
mkdir -p "$STATE_DIR"

SESSION_CHANGES_HELPER="${MYCELIUM_SESSION_CHANGES_HELPER:-$HERE/../scripts/session_file_changes.py}"
# The cycle's first analysis run shows the protocol, also when an edit
# opened the cycle before it (the usual edit-then-run flow). Later runs in
# the same cycle do not; a new cycle (after a .living/ update) clears the mark.
mycelium_refresh_work_cycle "$REPO_ROOT" "$SESSION_CHANGES_HELPER" "$SESSION_CWD" || true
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
  RECORD_HELPER=$(mycelium_shell_word "${HERE}/../scripts/record_living_entry.py")
  LIVING_DIRECTIVE="MYCELIUM POST-ACTION PROTOCOL — MANDATORY: You just executed analysis/data processing/algorithm code. Complete the following steps before continuing.${MYCELIUM_NL}${MYCELIUM_NL}--- TIER 1 (ALL contexts — main + subagents) ---${MYCELIUM_NL}${MYCELIUM_NL}4. LEARNINGS: Append to .living/learnings.md if anything unexpected was learned (gotcha, edge case, failure, insight). Prefer python3 ${RECORD_HELPER} learning (--help lists its fields). Format: ### [YYYY-MM-DD] Title, then Category/Rule/Applies when/Does NOT apply when/What happened/Why it matters/Resolution/Tags/mitigation_type/structural_mitigation_candidate fields (as in skills/core/templates/learning-entry.md). Derive mitigation_type by the rule in skills/core/templates/learning-entry.md: structural if a shipped test, assertion, type constraint, frozenset, or schema validation enforces it; otherwise convention if a .living/conventions.md entry covers it; otherwise ambient-awareness. A candidate that has not shipped does not count; structural_mitigation_candidate names the concrete test or check that would catch it.${MYCELIUM_NL}   KNOWLEDGE PROMOTION: If the learning is transferable (a pattern that applies beyond this project — async patterns, API quirks, debugging insights, test patterns, env setup, etc. — NOT project-specific implementation), ALSO record it with that script's global subcommand, never by appending to ${KNOWLEDGE_TARGET}/{domain}.md yourself: global --global-dir ${KNOWLEDGE_TARGET} --domain {domain} --title <the EXACT learnings.md title, so the daily audit skips it> --what <the pattern> --evidence <what showed it, generically> --when-useful <trigger condition> --promoted-by 'inline by mycelium'. If it refuses a path, URL or project name, generalize and rerun. Domains: python-patterns, debugging-patterns, external-apis, data-pipelines, testing-patterns, git-workflows, environment-setup, figure-standards, scientific-analysis, llm-patterns, writing-conventions, publishing-workflows, spatial-biology, data-formats. If no domain fits, skip promotion.${MYCELIUM_NL}5. DECISIONS: Append to .living/decisions.md if any non-obvious design choice was made, with the fields in skills/core/templates/decision-log-entry.md (or the same script's decision subcommand). If it replaces an earlier entry, name that entry in **Supersedes**: by date and exact heading title; never edit the earlier entry.${MYCELIUM_NL}6. FINDINGS: If this work produced a scientific finding (empirical observation, validated/invalidated hypothesis, quantitative result, or domain methodology discovery — NOT tooling), crystallize it to .living/findings/{topic}.md. Walk up from repo root to find meta-project .living/findings/INDEX.md for existing topics. Route to existing topic or create new. Use the same script's finding subcommand, or the templates in skills/core/templates/findings-entry.md and findings-topic.md. Upsert row in .living/findings/FINDINGS_REGISTRY.md.${MYCELIUM_NL}${MYCELIUM_NL}Routing rule:${MYCELIUM_NL}- How the tool/pipeline/code works → .living/learnings.md${MYCELIUM_NL}- What the data/analysis revealed about the domain → .living/findings/{topic}.md${MYCELIUM_NL}- A design choice about implementation → .living/decisions.md${MYCELIUM_NL}${MYCELIUM_NL}Do Tier 1 NOW. If you are a subagent, stop here after Tier 1.${MYCELIUM_NL}${MYCELIUM_NL}--- TIER 2 (Main context only — skip if you are a subagent) ---${MYCELIUM_NL}${MYCELIUM_NL}1. OUTPUTS: Save outputs to the appropriate directory (analysis/[name]/outputs/, data/processed/, or algorithms/[name]/).${MYCELIUM_NL}2. MANIFESTS: Add or update the entry in the relevant manifest (ANALYSIS_MANIFEST.md, DATA_MANIFEST.md, or ALGORITHM_MANIFEST.md).${MYCELIUM_NL}3. DOCUMENTATION: Update the subfolder documentation file (UPPER_SNAKE_CASE.md in the affected directory).${MYCELIUM_NL}7. CRYSTALLIZE: Read .living/learnings.md (tail -50). If 3+ entries share tags or themes, check .living/conventions.md for an existing convention on that topic. If one exists, append new Source: citations. If none exists, add a new convention with Source: citations linking to the originating learnings. Then, for each newly cited learning: Derive mitigation_type by the rule in skills/core/templates/learning-entry.md: structural if a shipped test, assertion, type constraint, frozenset, or schema validation enforces it; otherwise convention if a .living/conventions.md entry covers it; otherwise ambient-awareness. Do not create near-duplicates.${MYCELIUM_NL}${REGISTRY_STEP}${MYCELIUM_NL}9. CONVENTION FEEDBACK: If any installed convention pack practices were relevant to this work, note in .living/conventions.md whether they were helpful or had gaps.${MYCELIUM_NL}10. SESSION SUMMARY: Update .mycelium/last-session.md with a cumulative five-section summary under exactly these headings, in this order, each with content: \`## What was worked on\`, \`## Key decisions made\` (ending with a ### Locked decisions subsection), \`## Blockers & surprises\` (ending with a ### Dead ends — do not redo subsection), \`## Current state\`, \`## Next steps\`. Each section needs at least one line of prose or a bullet besides its subheadings; write \`- None.\` when there is nothing to report. \`## Current state\` describes the project, not Stop status. Use these headings; a handoff that does not match a supported heading schema is replaced by a generic fallback at Stop. Run git log --since=<session-start> to ground in facts."
fi

# Identified roots author their private handoff; accepted Stop publishes that
# complete file to the shared resume pointer under the global lifecycle lock.
LIVING_DIRECTIVE="${LIVING_DIRECTIVE//.mycelium\/last-session.md/${STATE_DIR}\/last-session.md}"
if [[ -n "$LIVING_DIRECTIVE" ]]; then
  LIVING_DIRECTIVE="${LIVING_DIRECTIVE}${MYCELIUM_NL}${MYCELIUM_NL}CONCURRENT WRITER SAFETY: Mutate LOG_REGISTRY.md only with python3 $(mycelium_shell_word "${HERE}/../scripts/upsert_registry_row.py"). Mutate FINDINGS_REGISTRY.md and TODO_REGISTRY.md only with python3 $(mycelium_shell_word "${HERE}/../scripts/upsert_table_row.py"). Do not use an unlocked read/edit/write sequence for a shared table."
fi

# Part 3: workflow-tool choice (no debounce). The choice otherwise lives only
# in the analyze skill and MYCELIUM.md, which a session can skip. It is not
# tied to the once-per-cycle reminder above: an edit can start that cycle
# silently, and a scratch run would otherwise use it up.
# Classify the recorded choice with bash builtins only (hooks pin their Python
# launches): 0 chosen, 2 undecided, 3 unreadable. This mirrors
# setup_workflow.py's load() loosely; the agent runs the real status check.
WORKFLOW_DIRECTIVE=""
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
if [[ -f "$WORKFLOW_HELPER" ]]; then
  WORKFLOW_STATUS_CMD="python3 $(mycelium_shell_word "$WORKFLOW_HELPER") --target-dir $(mycelium_shell_word "$REPO_ROOT") status"
  if [[ "$WORKFLOW_RC" == 2 ]]; then
    WORKFLOW_DIRECTIVE="WORKFLOW TOOL (read before the steps below): This repository has not chosen how to track analysis steps. Run ${WORKFLOW_STATUS_CMD} and ask the user what it says to ask (Snakemake, DVC, or neither) before keeping any result. Until they answer, treat what this command wrote as provisional: do not cite it in findings, registered values, or reports. If they choose Snakemake or DVC, rerun the analysis through a declared step before keeping its outputs. A quick look that keeps nothing needs no choice. A subagent does not ask the user: it reports this to the agent that started it."
  elif [[ "$WORKFLOW_RC" == 3 ]]; then
    WORKFLOW_DIRECTIVE="WORKFLOW TOOL (read before the steps below): .living/workflow.json does not hold a readable workflow choice. Run ${WORKFLOW_STATUS_CMD}, tell the user what it reports, and repair the file with them before keeping any result. Until then, treat what this command wrote as provisional; if the repaired choice is Snakemake or DVC, rerun the analysis through a declared step before keeping its outputs. A subagent does not ask the user: it reports this to the agent that started it."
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
DVC_RUN_RE='(^|[^[:alnum:]_./-])'"$DVC_WORD"'([[:space:]]+(--cd[[:space:]]+[^[:space:]]+|-[^[:space:]]+))*[[:space:]]+(repro|exp([[:space:]]+-[^[:space:]]+)*[[:space:]]+run|experiments([[:space:]]+-[^[:space:]]+)*[[:space:]]+run|stage([[:space:]]+-[^[:space:]]+)*[[:space:]]+add)([[:space:]]|$)'
DVC_ELSEWHERE_RE='(^|[[:space:]])--(temp|run-all|queue)([[:space:]=]|$)'
if [[ "$WORKFLOW_RC" == 0 && -f "$EXPORT_HELPER" && "$COMMAND" =~ $DVC_RUN_RE \
  && ! "$COMMAND" =~ $DVC_ELSEWHERE_RE && "$COMMAND" != *export_declared_steps.py* ]]; then
  EXPORT_DIRECTIVE="DECLARED STEPS: Export this DVC run to Mycelium's record before keeping its results: python3 $(mycelium_shell_word "$EXPORT_HELPER") --root $(mycelium_shell_word "$REPO_ROOT") dvc (with the Python DVC is installed in). Then commit .living/log/declared-steps/ with the results. Next time run the exporter in the same command as dvc repro, as the workflow guide shows."
fi

# Assemble and emit single JSON
COMBINED=""
# The session-log line stays first: hosts and tests read it as the opening line.
for _part in "$LOG_DIRECTIVE" "$WORKFLOW_DIRECTIVE" "$EXPORT_DIRECTIVE" "$LIVING_DIRECTIVE"; do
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
exit "$_EMIT_STATUS"
