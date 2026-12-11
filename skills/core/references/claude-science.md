# Claude Science and Mycelium

This applies to Claude Code only. Codex and Antigravity do not load Claude
Science, so there is nothing to check on those hosts.

Claude Science is a set of Claude Code plugins from Anthropic, hosted on
claude.ai for accounts that have it. It has two parts:

- **Domain plugins** (`sci-bio-*`, `sci-chem-*`, `sci-biochem-*`): skills for
  particular databases and methods. Mycelium leaves these alone.
- **The core plugin** (`claude-science@claudeai-claude-science`): its own
  analysis, report and export skills, and a `code` server that runs analysis
  in cells.

## Why the core plugin does not fit a Mycelium project

- **Opposite instructions about where analysis runs.** The core plugin tells
  the agent to do all research computing in its cells and none of it in the
  shell. Mycelium's `analyze` skill has the agent write scripts and run them
  through the shell, or through the repository's workflow tool.
- **Cells are outside Mycelium's record.** Mycelium's hooks are registered for
  shell commands and file edits. A cell runs through another tool, so it
  leaves no lineage event, opens no bookkeeping cycle, and is not counted by
  the Stop check.
- **A declared workflow makes it sharper.** In a repository that chose
  Snakemake or DVC, every kept result comes from a declared step run through
  that tool. A result made in a cell cannot satisfy that rule.
- **Shared folders.** The core plugin exports an analysis into
  `analysis/<name>/`, which is where Mycelium keeps its own analyses, and it
  has its own report drafts and checks beside Mycelium's `report` skill.

Mycelium therefore strongly recommends turning the core plugin off in a
Mycelium project. The advice is about the project, not the account: the
plugin stays installed and stays on in the user's other projects.

## The check

Run it from the repository root (or pass `--target-dir <repository root>`
before `status` or `choose`):

```bash
python3 skills/core/scripts/setup_claude_science.py status
```

- **Exit 0**: nothing to ask. The plugin is not enabled in this repository,
  the repository already recorded `keep`, the host is not Claude Code, or the
  plugin's state could not be read (the output says which).
- **Exit 2**: the core plugin is enabled here. Tell the user why that matters
  (the output has the reasons), ask what they want, and recommend off. If the
  output says the repository already records `off` but the plugin is enabled
  on this machine, a collaborator made that choice: still ask before changing
  this user's setup.

Record the answer:

- `setup_claude_science.py choose off` turns the plugin off for this
  repository only, then records the choice. Never run it without the user's
  yes. It runs
  `claude plugin disable claude-science@claudeai-claude-science --scope local`,
  which adds one `enabledPlugins` entry to the repository's
  `.claude/settings.local.json` and leaves the user's own settings alone. If
  the plugin is still enabled afterwards, or the command fails, nothing is
  recorded and the output says what to do.
- `setup_claude_science.py choose keep` records that the user wants it left
  on, and changes nothing on the host.

Then commit `.living/claude-science.json`, so collaborators are not asked
again. A session that is already running keeps the plugins it started with:
after `choose off`, tell the user the change applies from the next session.

To undo `off` later, run
`claude plugin enable claude-science@claudeai-claude-science --scope local`
from the repository root and record `choose keep`.

### Where the agent is told to run it

- **A Claude Code session in a repository where a settings file switches
  the plugin on.** The session-start hook adds one line: when anything in
  the session is named `claude-science` (a skill, agent type, tool or MCP
  server), or the agent cannot tell, it runs the check before any analysis.
  The hook reads the project's `.claude/settings.local.json`, its
  `.claude/settings.json` and the user's `settings.json` itself; the first
  of them that names the plugin decides. It does not ask the `claude` CLI,
  which would cost a process start at every session start. It adds no line
  when none of those files switches the plugin on, or when `keep` is
  recorded.
- **Project setup (the `core` skill) and the `analyze` skill.** Both run the
  check whether or not the plugin shows in the session.
- **The "While Working" list in the project's `MYCELIUM.md`.** Claude Code
  does not load that file by itself (`CLAUDE.md` points to it), so this
  reaches only a session that opens it. A project set up before the rule
  existed gets the line when it is migrated (`migrate_existing_repos.py`, or
  the `core` skill's migration). A rule that is already there, edited or
  not, is left as written.

The check reads plugin state from settings files, through
`claude plugin list`. A plugin turned on only for one launch, with the
`--settings` flag, loads in that session but is reported as not enabled, so
nothing is asked. A plugin switched on in managed settings is seen by the
check but not by the session-start hook, so the question then comes from
setup, the `analyze` skill or `MYCELIUM.md`.

## When the user keeps it

Mycelium's rules still hold in this repository:

- Results that are kept (anything under `analysis/<name>/outputs/` or
  `data/processed/` that a report, a registered value or a later step uses)
  come from scripts run through the shell or the workflow tool.
- Cells are for looking at data and trying things out. If cells produced
  something the user wants to keep, move the code into a script and run it.
- Say in the session handoff that cells were used, because nothing else in
  Mycelium's record will show it.

## What has been checked

Checked in December 2026 against core plugin 0.7.47 and Claude Code on macOS:

- Under Claude Code on macOS a session with the core plugin enabled lists
  the plugin and its `claude-science:reader` agent type, and connects its
  `code` server, which offers no tools. None of the plugin's skills appear
  in the session's skill list. Its own notice says cells run only in the
  Claude desktop app's chats (on a Mac with Apple silicon) and on Linux lab
  machines.
- In three headless runs with the core plugin loaded, the agent opened
  `mycelium:analyze` every time and ran the analysis in the shell.
- The real core plugin, enabled for one scratch project: `status` exited 2,
  `choose off` set it off in that project's `.claude/settings.local.json`
  with the hooks there unchanged, and the user's own settings and plugin
  list were the same before and after.
- Before the session-start line existed, a headless run in a project with
  the core plugin enabled loaded no Mycelium skill, never opened
  `MYCELIUM.md`, and never ran the check. That project sat in a folder
  where Claude Code does not load `CLAUDE.md`, so this run says nothing
  about how often an agent follows the pointer to `MYCELIUM.md`.
- With the session-start line, two headless runs in such a project each ran
  the check first, ran the analysis as a script through the shell, and ended
  by asking the user, recommending off. Neither recorded an answer or
  changed a setting. Two control runs, in a project where the plugin was
  not loaded, did not run the check and did not mention it.
- With the session-start line, in a project where Claude Code does load
  `CLAUDE.md` (confirmed with a code word in a `CLAUDE.md` beside it): two
  headless runs with the core plugin enabled each ran the check as their
  first action, then read `MYCELIUM.md`, and stopped before running any
  analysis to ask the user, recommending off. Neither recorded an answer or
  changed a setting. One control run, with the plugin not loaded, did not
  run the check or mention it, and completed the analysis.
- Those live runs were made when the session-start line was given to every
  Claude Code session. It is now given only when a settings file switches
  the plugin on, which each plugin-on project above did in its local
  settings file, so those sessions would get the same line. The control
  sessions would get none. The gate itself is covered by unit tests, not by
  a new live run.

Not checked:

- A session in which cells actually run inside a Mycelium project. The
  conflict above is read from the two tools' instructions and from which
  tools Mycelium's hooks match, not observed.
- Whether a per-project `off` reaches the desktop app's own chats.
- Whether the agent follows the session-start line when the core plugin's
  cells are available. The runs above are few, and none had cells.
- The other domain plugins.
