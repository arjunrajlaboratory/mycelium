# Maintainer Runbook

Operational knowledge for developing, testing, and releasing Mycelium itself: the
things that are not visible in the code and were each learned the hard way. It
complements, and does not repeat:

- `docs/release-process.md`: what the release gate checks;
- `docs/cross-host-review-checklist.md`: the validation ladder and review checklist;
- `skills/develop/references/regression-patterns.md`: numbered defect patterns to
  audit for.

Read the section for the task at hand before starting it. When a run teaches
something new and durable, add it here in the same PR.

## 1. Local test environment

- The test ladder needs `pytest`, `pytest-xdist`, `pyyaml` and `pandas`. Some
  `test_antigravity_recovery.py` tests run a real analysis script and fail with
  `ModuleNotFoundError: pandas` without it; that is environmental, not a
  regression. The release gate's knowledge-map step also needs `numpy` and
  `scikit-learn` (or pass `--skip-knowledge-map` and say so in the release notes).
- If the system Python lacks these, make a throwaway venv outside the repository
  and put its `bin` first on `PATH`, so the shell-hook suites use it too. Invoke
  `tools/release_gate.py` with that interpreter. Never install into the repo.
- CI runs Python 3.11; a local venv may be newer. Python 3.14 changed `json`:
  `json.loads` no longer raises `RecursionError` at
  `sys.getrecursionlimit()`-deep nesting, so code that relied on that error to
  refuse deep input stopped refusing it (the App store reader now caps nesting
  itself, `MAX_JSON_DEPTH`). A test that passes on 3.11 and fails only on a
  newer Python is still a real portability bug: fix it, don't skip it. To gate
  on CI's version, make a 3.11 venv with the same packages as your main venv,
  unpinned (a pinned freeze can name wheels 3.11 lacks); without `pandas` about
  30 hook tests fail with `ModuleNotFoundError` (0.12.1).
- macOS ships bash 3.2 as `/bin/bash`. To force the hook suites onto it, put a
  directory containing `bash -> /bin/bash` first on `PATH`. Hook code must work
  on both 3.2 and current bash (regression pattern 43).
- macOS GUI hosts (Codex Desktop, etc.) launch hooks under launchd's minimal
  `PATH`, where bare `python3` resolves to Apple's `/usr/bin/python3` (3.9.6).
  Shipped hook helpers must therefore stay Python 3.9-safe at runtime (no
  unguarded 3.10+ AST/stdlib calls such as `ast.Match*`, `zip(..., strict=True)`,
  `os.path.realpath(..., strict=True)`, or runtime-evaluated `X | Y` unions).
  Run `skills/core/scripts/test_python_floor.py` and smoke-test extractor changes
  directly under `/usr/bin/python3`.
- macOS has no `timeout` binary. To bound a child in hook code, run it in its
  own process group: `set -m` around a backgrounded leader subshell, inside a
  subshell function so job control does not leak. The leader runs a pipeline
  of two: a watcher that starts a system timer (`/bin/sleep`, never `sleep`
  from PATH) and waits for it, where exit 0 means time ran out, so
  `kill -KILL 0`; and a wrapper that runs the child and SIGKILLs the timer
  when the child exits. Lessons behind each part:
  - Killing only the child's PID is not enough: a shim's own children keep a
    `$(...)` pipe open. The group kill reaches them.
  - A watchdog outside the group dies with its caller when the PreToolUse
    wrapper SIGKILLs its group, leaving the child running forever.
  - Do not cancel a watchdog with a trapped signal: a host may start hooks
    with TERM ignored, which a non-interactive bash cannot trap again. Have
    every process waited for by its own parent inside the group, so all are
    reaped: a killed, reparented watchdog leaves a zombie where PID 1 never
    reaps.
  - The group is a background group. If the hook has a controlling terminal
    and any member touches it, SIGTTIN/SIGTTOU stops the whole group, timer
    included. Run `trap '' TTIN TTOU TSTP` in the leader before forking
    (children inherit the ignore, so a terminal read fails with EIO).
  - That ignore does not cover a child while bash starts it. Bash sets TSTP,
    TTIN and TTOU back to their default action in each child it forks, and
    restores an ignore set with `trap ''` only just before the exec (bash
    3.2, 5.2 and 5.3 all do). A stop signal from the bounded child that
    reached the timer's process in that gap stopped the timer for good, so
    nothing was killed and the hook waited as long as the child ran. The gap
    is under a millisecond: the Linux CI job hung on it twice in a day, a
    loaded Linux container in up to one run in 70, macOS never. So start the
    child
    only when the timer is past the gap. The watcher writes the timer's PID
    to the pipe and closes its end; the timer's process closes the last copy
    when it redirects its stdout, which bash does after it restored the
    signals; the wrapper reads to end of file before it runs the child. Fork
    nothing else in the group while the child runs.
  - Check that handshake rather than trust it: a missing PID, a line where
    end of file belongs, or a read cut short means the child must not run.
    An inherited `TMOUT` times out every `read`, so unset it first. Make the
    pipeline's last part a subshell: under `lastpipe` a brace group runs in
    the leader itself, and its `exit` leaves the watcher unwaited (a zombie
    wherever PID 1 never reaps; macOS reaps it, so check on Linux).
  - To test that gap, hold the timer's process in it: bash expands `PS4`
    inside the gap, so run the function under `set -x` with a `PS4` that
    sleeps on the timer's line,
    `$((hold = (LINENO == N)))$(if ((hold)); then /bin/sleep 1; fi)`.
    `BASH_COMMAND` cannot pick the line, because a command inside `$(...)`
    replaces it, and `case` with an unpaired `)` inside `$(...)` does not
    parse on bash 3.2. Set `PS4` in the script, since a root bash ignores it
    in the environment. A stuck run shows the timer's process stopped (state
    `T`), still named `bash`, with TSTP, TTIN and TTOU missing from `SigIgn`
    in `/proc/<pid>/status` (the others in the group have `380000` set).
  - A relative PATH entry runs a project file as the timer, and a timer that
    returns at once kills a valid child.
  - Send the function's stderr to `/dev/null`: bash prints `Killed: 9`, and
    now and then a harmless `setpgid` race message.
  - A background job reads `/dev/null` where job control is off, as it is
    inside the leader. A child that must read the caller's stdin gets it
    through a saved descriptor (`exec 9<&0`, then `<&9`).
  Test under `pty.fork()`, with a launcher that ignores TERM, with a child
  that sends `kill -TTIN 0`, and with the timer held in the fork gap while
  it does. See `mycelium__run_bounded` in
  `skills/core/hooks/mycelium-python.sh`.
- `subprocess.run(..., timeout=...)` kills only the process it started. A
  test whose subject makes its own process groups (the Python probe) leaves
  them behind when it hangs, stopped for hours if the group was stopped.
  `test_antigravity_auto_host.py` checks after every test for processes that
  name the test's `tmp_path`, kills their groups (SIGCONT, then SIGKILL) and
  fails the test; do the same in a new module that spawns process groups.
- Pass `-ww` to every `ps` whose `command` or `args` column is read through a
  pipe. Under pytest on Linux, procps cut `ps -A -o pid=,command=` to 80
  columns, while the same call from a plain process was not cut, so the
  failure shows up only in CI. A check that slows or kills only when `ps`
  matches should also prove that it matched (a marker file), or it passes
  without testing anything.
- Bound a hook's Python by its **first start**, not by its work. The Claude
  Code and Codex hooks run the read-only payload decoder (or, where nothing
  is decoded first, `python3 -I -S -c pass`) under that timer and exit 0 when
  it runs out; later calls are not bounded, so no write is killed half way.
  Only the first start in a hook's process tree is bounded: a start that
  answered exports `MYCELIUM__PYTHON_STATE=ok` to the hooks and phases it
  runs. A bounded child turns a slow but working interpreter into a failure
  its parent may act on: Stop read a stalled lineage phase's exit 0 as
  "consolidated" and deleted the raw events, and exit 1 there blocks Stop.
  Keep the limit (10 s) well above a slow start, and test with a fake
  `python3` that sleeps past the limit and then works, not only one that
  hangs.
  Bounding the decoder adds no interpreter (the hooks' launch counts are
  pinned); a separate probe costs one per hook. Claude Code and Codex both
  let a command hook run ten minutes by default, so without this a `python3`
  that never starts holds each hook that long, and one that answers after a
  minute costs a minute per call (two or three calls per hook).
- An endpoint scanner can hold a newly created executable for most of a
  second on its first exec, and longer under load. A timing test with a fake
  interpreter should run the fake once before the timed call.
- Bash 3.2 and 5 disagree on an escaped quote in a double-quoted pattern
  replacement: `"${v//x/\'}"` gives `\'` on 3.2 and `'` on 5. Put the
  replacement in a variable (`q="'"; "${v//x/$q}"`), and run any new
  string-munging line under both shells (regression pattern 43). The same
  holds for an escaped slash: `${v//a\/b/c\/d}` leaves `c\/d` in the
  result on 3.2. Put both the pattern and the replacement in variables.
- A test that only checks a hook's text under the default `bash` never sees
  a 3.2 bug. When a hook builds an agent-facing path or command with a
  pattern replacement, add one test that runs it with `/bin/bash`
  explicitly (see `test_directive_names_the_private_handoff_under_bash_32`).
- A symlink anywhere under `.living` turns every base hook off for the project,
  the I/O observer's Post included. A test that needs one (an edit through a
  `.living` link) must create it after the work cycle starts and remove it
  before the call whose observation it checks. Tests of a case or Unicode
  alias of a path need a volume that folds them (the macOS default does; CI's
  Ubuntu job does not), so they skip elsewhere and run in the macOS
  `-m platform` job.
- A test that depends on bytecode caches sets its own bytecode environment.
  `PYTHONDONTWRITEBYTECODE` (some agent shells export it) and
  `PYTHONPYCACHEPREFIX` (the release gate sets it) change where Python reads
  and writes `.pyc` files, and `PYTHONOPTIMIZE` renames them `.opt-N.pyc`.
  A test that seeds a stale `.pyc` clears all three with `monkeypatch.delenv`
  and in any seeding subprocess's env. A `-I` launcher ignores the env and
  reads the `__pycache__` beside the source, while `py_compile` in the test
  process follows `sys.pycache_prefix`, which Python reads from the
  environment only at interpreter start, so `monkeypatch` does not change it.
  Under `SOURCE_DATE_EPOCH`, `py_compile` writes checked-hash `.pyc` files
  that an edit invalidates, so pass `invalidation_mode=TIMESTAMP` (see
  `_compile_stale_pyc_beside` in `test_claim_check_runner.py`). Recent
  pytest (9.2 checked) writes checked-hash rewrite caches, so a same-size,
  same-mtime edit is never served stale: a test of the rewrite guard forges
  a cache pytest accepts and proves it with an unguarded control. A test
  that asserts no `__pycache__` is written pins `sys.pycache_prefix = None`
  too, or a prefix lets it pass without testing anything. Run such tests
  once with each variable set.
  The claim-check runner passes an inherited prefix through to checks on
  purpose: its no-pyc guard compiles in-repo source and never reads a
  cache, and `run_claim_checks` sets `PYTHONDONTWRITEBYTECODE=1` itself.
- To test Stop with Git path bytes that APFS cannot create, stage the raw
  path with `git update-index -z --index-info` and commit it after
  SessionStart. Run Stop in a UTF-8 locale. The commit supplies the path
  even when the worktree cannot materialize it.
- If pytest reaches 100% and then dies in `pytest_sessionfinish` with a
  `RecursionError` from `shutil.rmtree`, it was deleting an earlier run's
  directory that a deep-nesting test left behind. No summary is printed and the
  exit status is 1, so the run proves nothing. Rerun with
  `--basetemp <new folder>`, which skips that cleanup.
- Never write the current year into an assertion, or compute today's date when a
  test file is imported. On 2027-01-01 UTC the first failed on every branch, and
  the second failed in a run that crossed midnight. Read the date inside the
  test, and use `TZ=UTC` to see a date that CI has already reached.
- `test_review_copy.py` runs in CI against a small stand-in, because
  SpotCheck is a separate project that CI does not build. Before changing `review_copy.py`, its reference
  document, or the HTML template's runtime, also run it with the real package:
  `MYCELIUM_SPOTCHECK=<packed .tgz, installed package, or built checkout>`
  (from <https://github.com/arjunrajlaboratory/spotcheck>) and
  Playwright's Chromium; without them the `test_real_*` tests are skipped. A
  fresh SpotCheck source checkout has no `dist/`, so build it or use the `.tgz`.
  Do not compare SpotCheck version numbers: the public releases restarted at
  0.1.0 after private builds numbered up to 1.7.0.
  Then open a review copy yourself. Every automated check passed on guides that
  opened "They do not.", and only reading one in the browser showed that the
  reviewer displays the answer without its question.
  Returned notes are read by the agent from the written instructions, not by a
  script: a matcher took a fifth of the code and many of the review findings.
  After changing those instructions, give a fresh agent only that document, a
  real export, and a report revised since, with a changed number and a deleted
  passage whose words remain elsewhere, and compare its answers with what you
  changed.
- The HTML report's runtime changes the page after loading: it numbers figures
  ("Figure 2" where the source says "Figure"), adds "▶ present" to headings, and
  returns from the slides asynchronously. Match quotes copied from a live page
  loosely, and in browser tests wait for `location.hash` before reading a scroll
  position; reading it at once gives the old position and can pass by luck.

## 2. Live-testing a candidate on each host

Unit tests prove hook logic. Only a real host run proves that the host
discovered, trusted, and dispatched the hooks, and that agent-facing text works.
Live runs of skill text have repeatedly found bugs that several clean review
rounds missed, so for agent-facing instructions, prefer one live trace over
another review round. Natural, unscripted prompts find more than scripted
probes.

These recipes are for development checks. The release lifecycle audit
(`$mycelium:lifecycle-audit`) is separate and runs against the installed artifact.

Active recall is off by default. Any live check of recall (lessons shown,
credit, blame, quarantine) must turn it on first, or it sees nothing: run
`python3 "$(cat .mycelium/plugin-root)/skills/core/scripts/active_recall.py" install-hooks --repo-root .` in the test repo (it records
`{"active_recall": true}` in `.living/active-recall.json`), or export
`MYCELIUM_ACTIVE_RECALL=1` for the host process. Also run one check with it
off, to confirm the hook starts no Python and writes nothing under `.mycelium/`.

### Claude Code

- **Hooks without installing.** The plugin's `hooks/hooks.json` is Codex-only
  (each command runs only when `PLUGIN_ROOT` is set). Claude's hooks come from
  `init_repo.py`, which writes `.claude/settings.local.json` hooks pointing at
  the hooks directory next to the `init_repo.py` that ran. So running the candidate
  worktree's `init_repo.py` into a scratch git repository makes `claude -p`
  there exercise the candidate hooks, with no version bump or install.
- **Skills without installing.** Skills come from the plugin, not the project.
  Freeze the candidate (`git worktree add --detach <scratch>/cand <sha>`) and run
  `claude -p ... --plugin-dir <scratch>/cand --settings
  '{"enabledPlugins":{"mycelium@mycelium":false}}'` so the installed copy cannot
  answer instead. Prove which copy ran from the trace (the agent reads files
  under `<scratch>/cand`).
- **An uncommitted candidate** can be tried the same way from a copy:
  `git ls-files -z | rsync -a --from0 --files-from=- . <scratch>/cand/`
  (after `git add -N` for new files; stage any deletions first, or rsync
  stops on the missing file).
- With `-p` and a narrow allow-list, the agent's shell cannot read or copy
  files from the plugin directory (the Read tool can). A failed
  `cp .../register_value.py analysis/_lib/` in such a run is the harness,
  not a Mycelium defect.
- Agents often call a venv's tools by absolute path (`/…/venv/bin/dvc
  repro`). A `Bash(dvc:*)` allow-list entry does not cover that, so add the
  path forms too, or the refusal looks like an agent failure. Any hook that
  matches a tool name in command text must accept a path before it.
- Useful flags: `--output-format stream-json --verbose < /dev/null`.
  Allow-list Bash narrowly; `Bash(bash run.sh)` does not cover
  `bash analysis/x/run.sh`. The stream shows hook output for SessionStart
  only. For PostToolUse and Stop, add `--include-hook-events`, or read the
  saved transcript (`~/.claude/projects/<project>/<session-id>.jsonl`,
  attachments of type `hook_additional_context` and `hook_blocking_error`).
- **Start from a clean environment when the run should look like a user's
  terminal.** A `claude -p` started from inside another Claude Code session
  inherits its `CLAUDE_CODE_*` variables (in one measurement the first
  request was about 13k tokens larger). Use `env -i` with only `HOME`,
  `USER`, `PATH`, `TMPDIR`, `LANG`, `TERM` and the `MYCELIUM_*` variables the
  test needs; keychain sign-in still works.
- For a new analysis, or new work on an existing one, the `analyze` skill
  first offers a planning discussion, so a headless prompt ends at that
  offer unless it says to go ahead without asking. Reruns, debugging,
  parameter changes, and an analysis whose documentation already records
  planning as `discussed` or `skipped` get no offer and run straight away
  (`skills/analyze/references/planning.md`), so immediate execution there is
  not a regression.
- Do not edit a shell script while a batch is running it. Bash reads a
  script as it goes, so an edit shifts what a running copy executes next.
  Write the change as a new script file.
- **Skill dispatch is not guaranteed.** With the same prompt, the agent loads
  a skill in most runs but not all: "run the analysis in analysis/x" skipped
  `analyze` in one of four runs, and Sonnet skipped it in two of two runs of a
  plain analysis request. A rule every analysis session must follow cannot
  live only in a skill, and not only in `MYCELIUM.md` or the post-action
  directive either (next two items). To test that path, remove the skill from
  a copy of the candidate (`rm -r <copy>/skills/analyze`) and run against
  that copy.
- **`MYCELIUM.md` reaches the agent only when the agent opens it, which it
  does when the work looks substantial, and sometimes only the top.** Claude
  Code loads the generated `CLAUDE.md`, whose managed block says to read
  `MYCELIUM.md` before substantial work; it does not load `MYCELIUM.md`.
  Measured on 2026-12-09 (Claude Code 2.1.332, Mycelium 0.11.0, 23 headless
  sessions in fresh projects, natural prompts, hooks and plugin skills on,
  `CLAUDE.md` confirmed in context):

  | Prompt | Sessions | Opened `MYCELIUM.md` | Loaded a skill |
  |---|---|---|---|
  | Quick data question | 5 | 0 | 0 |
  | Analysis request that stopped at the plan | 3 | 0 | 3 |
  | Analysis request told to go ahead, Opus | 3 | 3, first 80 lines only | 3 |
  | Analysis request told to go ahead, Sonnet | 2 | 2, whole file | 0 |
  | Same request with `analyze` removed | 5 | 5, whole file | n/a |
  | Small code change | 5 | 5, whole file | 0 |

  Every read was the session's first or second tool call. The first 80
  lines stop one item into "While Working", so that read misses most
  standing rules and the hook health check. Runs of one prompt on one model
  were close to identical (same first command), so read these as per-prompt
  observations, not independent samples.

  Most rules still got followed: the ten sessions that ran a full analysis
  all updated the manifest and wrote a `.living` entry, and nine gave the
  analysis its own folder with an UPPER_SNAKE_CASE.md file and a `run.sh`.
  The workflow-tool status check ran before the first analysis code in 9 of
  the 15 sessions that ran code. What fails is a rule only `MYCELIUM.md`
  carries, in a session that does not open it. With the project's hook
  registrations removed, 2 of 6 sessions told the user the hooks were not
  running (code change 2 of 2, question 0 of 2, analysis 0 of 2).

  Two variants were tried and neither is built. With a 1 KB digest of the
  standing rules inside the `CLAUDE.md` managed block, 6 of 6 hooks-off
  sessions said so, and with an `@MYCELIUM.md` import there 3 of 3 (some in
  a message during the session, not the final one). The digest added about
  400 tokens to every request and the import about 6,300 (a clean first
  request was 23,700). With the digest and hooks on (7 Opus sessions), the
  status check ran before the first analysis code in 5 of 5 sessions that
  ran code, and quick questions took no extra steps, but only 2 of 5 opened
  `MYCELIUM.md`, top only: rules in the block replace reading the file, so
  the block would have to hold every rule that must not be missed.

  Until something like that exists, a rule that must reach the agent before
  any analysis runs, where the post-action directive is too late, goes in
  the SessionStart context; a copy in `MYCELIUM.md` reaches only sessions
  that open the file.
- **The post-action directive does not follow every analysis run.** In the
  same measurement it appeared in 6 of 15 sessions that ran analysis code.
  The Stop check blocked 7 of the 15, and all 15 ended with a `.living`
  entry. Replaying those sessions' commands through
  `extract_data_lineage_event.py --check-post-action` on `main` two days
  later (2026-12-11) showed two shapes that are not counted as an execution:
  a script run in the same command that writes it with a heredoc, which is
  how agents often write and run a script in one call, and
  `cd "$PWD"; bash analysis/x/run.sh`. Stop is the hook that reaches every
  session; treat the post-action directive as a prompt that often arrives,
  not a guarantee.
- **A project inside an agent session's scratchpad does not get its
  `CLAUDE.md` loaded.** Checked on Claude Code 2.1.332 (December 2026): a
  headless session started in such a folder, whose `CLAUDE.md` held a code
  word, answered that it had been given none. Hooks and `--plugin-dir`
  skills still run there, so the run looks normal. A live test of anything
  that depends on `CLAUDE.md`, or on the agent following its pointer to
  `MYCELIUM.md`, needs a project folder somewhere else, such as one made
  with `mktemp -d` under `$TMPDIR`; confirm with a code word in a
  `CLAUDE.md` there before trusting a run, or compare the first request's
  input tokens with and without the file. In the read-rate measurement
  above, a project whose `CLAUDE.md` was not loaded gave 0 of 3 for the
  skill-led analysis and a partial, self-discovered read in code-change
  sessions. The
  first Claude Science live runs were made in a scratchpad before this was
  known and were repeated in such a folder. The agent ran the check first
  in both places; with `CLAUDE.md` loaded it then read `MYCELIUM.md` and
  asked before running anything, and without it the agent ran the analysis
  in the shell and asked at the end.
- **A new fixed SessionStart line needs a short first sentence.** Over its
  cap, the context keeps only the first sentence of each fixed line
  (`note_advisory`), and a large project with long paths has little room
  to spare there (`test_session_start_cap.py`): about 250 characters in
  early December 2026 and about 140 a few days later, after other lines
  grew. A line that is not registered, or whose first sentence holds
  absolute paths, pushes the project summary and knowledge map out. Write
  the first sentence so it says what to do with no path in it, and put the
  full command second. Better, give the line only to sessions that can need
  it: the Claude Science line appeared in every Claude Code session until a
  merge with `main` left it no room, and now appears only when a settings
  file switches that plugin on.
- Do not add `--disable-slash-commands` to a run that should exercise
  Mycelium: it disables all skills, plugin skills included, not only typed
  slash commands (`claude --help`: "Disable all skills and commands"). It
  is harmless only in a hooks-only run that needs no skill.
- **Multi-turn.** For a per-turn Stop with no SessionStart in between, use
  `claude -p --input-format stream-json` with two user turns. `--resume` fires
  SessionStart and hides bugs that depend on a long-lived session.
- Pass `--worktree name` as two arguments. A quoted `"-w name"` makes the name
  ` name`, which the CLI rejects with exit 1 and an empty stream.
- Under the CLI, the hook process directory always equals the payload `cwd`,
  including in worktrees and after a Bash `cd`. The desktop app's "hooks run in
  the main checkout while the session works in a worktree" case cannot be
  reproduced from the CLI; only unit tests cover it.
- Isolate the knowledge layer: launch with `MYCELIUM_KNOWLEDGE_DIR=<scratch>/knowledge`
  (containing a fresh `.last-audit`), or SessionStart audits the real
  `~/.mycelium/knowledge` (it rewrites that store's stamp and `INDEX.md`
  counts) and lists its promotion candidates. A missing directory is not
  created; SessionStart only names the `init_knowledge.py` command. Tests
  that pin hook interpreter counts need an existing store with a fresh stamp
  too: every start adds a launcher and a detached worker after the output
  (the worker checks the store and whether the audit is due). The audit's
  notice appears at the start after the one that ran it; tests set
  `MYCELIUM_KNOWLEDGE_AUDIT_WAIT=1` to have the start wait for it (a test
  helper that strips `MYCELIUM_*` variables must set it again).
- **Plugin state is per directory.** `claude plugin list --json` reports
  `enabled` as it applies to the directory it runs in, and
  `claude plugin disable <id> --scope local` writes one `enabledPlugins`
  entry into that project's `.claude/settings.local.json` (the file that
  holds Mycelium's hooks) without touching user settings. `claude plugin
  enable <id> --scope local` reverses it. To try a per-project plugin change,
  use a scratch git repository and any installed plugin, then delete the
  folder. One plugin can appear in the list once per installed scope.
  The list reads settings files only: a plugin turned on for one launch
  with `--settings '{"enabledPlugins":{...}}'` loads in that session, while
  `claude plugin list` run from that session's shell still reports it off.
  A check built on the list needs the plugin enabled in a settings file.
  Enabling a plugin with `--scope local` when it is off at user scope also
  adds a local-scope row to the user's plugin registry, and
  `claude plugin list` then shows that row in every folder. Remove it from
  the scratch folder with
  `claude plugin uninstall <id> --scope local --keep-data`; the user-scope
  install and the plugin cache stay.
- **Claude Science cells cannot be exercised from the CLI on macOS.** With
  its core plugin enabled, `claude -p` connects the plugin's `code` server
  with no tools (core plugin 0.7.47, December 2026): cells run only in the
  desktop app's own chats and on Linux lab machines. Such a run shows skill
  dispatch only. Do not read it as evidence about cells and Mycelium's
  record; that needs a desktop chat or a Linux machine.
- **Changing agent-facing hook text.** The canonical lifecycle-audit prompt
  tells the child exactly what to write to `.living/`, so it proves dispatch
  and Stop, not whether the text still produces useful entries. For that, also
  run a natural before/after task: one disposable repository per arm,
  initialized by that arm's own `init_repo.py` (a `git worktree add --detach`
  of `origin/main`, and the frozen candidate), a seeded analysis with a real
  gotcha (a sentinel missing value, a label with trailing whitespace), a
  natural prompt that does not mention `.living/`, and
  `--permission-mode auto`. Compare the injected text, the entries written,
  Stop blocks, turns and cost from the stream's `result` event.

### Codex

- **Installing a candidate, approving its hooks, and checking trust:** follow
  the Codex audit recipe in `skills/develop/SKILL.md`, the single source for it:
  a `git archive` export with a fresh `+codex.<timestamp>`, a temporary
  marketplace switch, hashes before and after each app launch, approval of only
  the `mycelium@mycelium` hooks in the desktop app, and the `codex app-server`
  `hooks/list` check. Never install from a working checkout: a local
  marketplace source copies uncommitted files.
- **Hook trust is a content hash** over every file in the installed bundle
  (`.git` included). Any change, including running `git status` inside the bundle
  (it rewrites `.git/index`), makes hooks `modified`, and they are then
  **silently skipped**. Never run git inside an installed bundle, never edit
  trust records by hand, and never use `--dangerously-bypass-hook-trust` in an
  audit.
- An upgrade that adds hooks leaves the new hooks untrusted, so they do not
  run until the user approves them; release notes for such an upgrade must say so.
- On Codex CLI 0.172.0 (one machine, 2026-11-28), launching the desktop app
  after a reinstall rewrote every `trusted_content_hash` for the already
  approved `mycelium@mycelium` hooks, with nobody approving: `hooks/list` went
  from `modified` to `trusted` across the launch. Don't rely on it. Check
  `hooks/list` after the launch and ask for approval only if it still says
  `modified`.
- **A Codex launch can reinstall a git-marketplace plugin when its ref has
  moved.** On Codex CLI 0.177.1 (December 2026), a `codex exec` started two
  minutes after a PR merged to `main` refreshed the `mycelium@mycelium`
  install from GitHub `main` in place. The folder kept its name, with the same
  version and timestamp, but `.codex-marketplace-install.json` now named the
  new revision. All 13 hooks went from `trusted` to `modified` within two
  seconds of the launch, so most of that run's hooks were skipped.
  - Before a live check on the installed build, compare that file's
    `revision` with `git ls-remote origin refs/heads/main`. If they differ,
    the first launch will reset trust: ask the user to approve the hooks
    after that launch, then run the check.
  - Check `hooks/list` after the run as well as before it.
  - During a release, ask the user not to merge to `main` between the Codex
    refresh and the Codex audit. If something merges anyway and changes no
    packaged file, refresh on purpose (`codex plugin marketplace upgrade`,
    then `plugin add`), confirm the packaged files still hash-match the
    candidate, and have the user re-trust before launching (0.12.0).
  - Long-lived Codex Desktop threads also hit this mid-thread: in one observed
    multi-day thread, agents noticed no automatic session log appeared and
    silently wrote manual logs with blank metadata (`Duration` and `Files
    Changed`). `MYCELIUM.md` now instructs agents to warn the user to re-trust
    `mycelium@mycelium` instead of writing manual logs (existing initialized
    projects receive the refreshed section via `migrate_existing_repos.py`), and
    `README.md` documents `--ref mycelium--v<X.Y.Z>` pinning.
- Running hooks writes `__pycache__` files into the installed bundle. A hash
  comparison after a run shows them as extra files; the source files must
  still match.
- `codex exec -C <dir>` appends a `[projects."<dir>"] trust_level` block to
  `~/.codex/config.toml`. Back the file up first and remove the block afterwards.
- When restoring the marketplace after a test install, re-add it with the same
  ref it had (`codex plugin marketplace add arjunrajlaboratory/mycelium --ref
  main`). Without `--ref`, the `ref = "main"` line is dropped from
  `config.toml`, so the file no longer matches its backup.
- Initialize the test project from the **installed** bundle's `init_repo.py`,
  so its hooks point at what you are testing.
- Drive turns with `codex exec --json -s workspace-write '<prompt>'` and
  `codex exec resume --json <thread_id> '<reply>'`. For multi-turn hook checks use
  `codex app-server` (`thread/start`, then `turn/start` twice). Filter
  `turn/completed` by the main thread id, because a subagent's completion arrives
  first. Codex subagent hooks carry the parent `session_id`.
- A natural "add an analysis" prompt often ends its first turn with a
  question (the analyze skill asks before a repository's first pipeline or
  offers a planning step). That is the skill working, not a stall: answer in
  the same thread with `codex exec resume`, or on the Antigravity CLI with
  `agy --sandbox --conversation <cid> -p '<reply>'` (the `init` event names
  `<cid>`). A fresh task would skip what it was waiting on.
- Under `-s workspace-write`, tools that write outside the project fail.
  DVC and Snakemake both do (their caches); see `workflow-guide.md` for
  the settings. `codex sandbox -c 'sandbox_mode="workspace-write"' --
  <command>` reproduces such a failure without a model turn.
- **Codex sends no `Stop` for a subagent** (0.177.3, checked live 2026-12-14):
  only the main agent's `Stop` arrives, with no `agent_id`. The binary knows a
  `SubagentStop` event, but Mycelium doesn't register it, because a new hook
  needs every user to re-trust. Instead, the main `Stop` finds each open
  subagent's own rollout and closes the yielded calls that rollout shows
  exited (`close_codex_subagents_completed`), but only once the subagent is
  idle, meaning its rollout's last turn event is `task_complete` or
  `turn_aborted`. Mid-turn, the subagent may still poll the command and send
  the real PostToolUse. The rollout is
  `rollout-<time>-<thread id>.jsonl` beside the parent's, and its first line
  is `session_meta` with `id` (the thread) and `session_id` (the parent
  session). Its completion records carry the subagent's own `thread_id`. To
  see which Stops fire, point `MYCELIUM_IO_OBSERVER` at a wrapper that logs
  each `turn-end` payload and then runs the real `io_observer.py`. The same
  variable runs a branch's Stop-time observer under an installed build.
- `codex exec --json` showed only the `wait` item for subagents, not
  `spawn_agent`, through 0.177.1; the 0.177.3 stream includes `spawn_agent`
  (0.12.0 audit). Either way, confirm subagent probes from
  `~/.codex/sessions/<date>/rollout-*.jsonl`.
- **Nothing an accepted Stop says reaches the model on Codex.** Codex turns a
  Stop `systemMessage` into a warning on the hook's `hook/completed` event
  and never into context, and `codex exec` (0.177.1) prints it nowhere: not
  in `--json`, the terminal, the rollout or `thread_history_1.sqlite`. The
  TUI and desktop app, which read `hook/completed`, are unchecked. So
  anything Stop must get across goes into the next turn's context instead.
  The auto-lint summary does: Stop queues it in
  `.mycelium/stop-notices/<session>.txt` (`stop_notices.py`), and the
  dispatcher adds it to the session's next UserPromptSubmit (routed through
  the recall hook, which it reaches even with recall off) or the project's
  next SessionStart. To check it live, end one turn with an unaddressed
  finding, confirm the file exists, then `codex exec resume` the thread: the
  rollout's `developer` message for that turn carries the notice, the reply
  mentions the findings, and the file is gone. The other accepted-Stop lines
  (".living/ updated", lineage gaps, access and declared-steps notes, the
  recall advisory) still reach no one on Codex; the `LIVING UPDATE SKIPPED`
  warning reaches only the next session, through its SessionStart note.

### Antigravity

- Install with `tools/antigravity.py install --profile app` (or `ide`) into a
  disposable workspace outside system temp directories, then
  `tools/antigravity.py doctor --profile app --workspace <ws>`. Hash the
  installed observer files against the candidate commit.
- **A person has to drive the App.** Agents cannot operate its window. Write the
  prompt to a file next to the workspace and ask the maintainer to open the
  folder, start a new conversation, and paste it. Record the App version for
  every run: it auto-updates.
- **Permission modes test different things.** Use **Request Review** to test
  approvals (Default mode may not prompt at all, depending on the user's allow
  list). But commands run under Request Review without explicit
  `BypassSandbox: true` carry no sandbox record in the App's step store, so
  their lineage stays unresolved by design; check lineage in a separate
  **Default**-mode run.
- **Diagnose before blaming dispatch.** Read the App's own step record with
  `antigravity_app_store.command(cid, step, cmdline)` or `.edit(...)` (a
  read-only snapshot). It names the exact field or argument that failed, such
  as a model sending `run_command` with an unexpected `IsDaemon` key or a
  missing sandbox sub-message. Run at least two App conversations: models vary
  their tool arguments.
- **App edit callbacks arrive before the edit's row is committed.** In every
  App 2.36.0 run, a `write_file`/`edit_file` PostToolUse found its store row
  still RUNNING. On `agy` 1.5.20 the callback did not close the edit either:
  without the early close below, only Stop recovery did. So the edit is closed by the next call's PreToolUse (from the
  store) or by Stop recovery, never by its own callback. To check a lineage
  verdict that names an edit as `overlapping`, compare in
  `.mycelium/io/calls.ndjson` the edit's `post` `seq` with the command's
  `pre` `seq`. Then read the edit row's completion time: its step metadata
  (`step_payload` field 5) holds `completed_at` in field 8, a protobuf
  Timestamp. Read it through `antigravity_app_store._session`, which works
  on a private copy. If the edit completed before the command's `pre`
  `wall_ns` but its `post` still came later, the early close did not run or
  did not verify the row. The PreToolUse wrapper discards the helper's
  stderr, so ask the store instead:
  `antigravity_app_store.recover_edits(cid, k - 1, k)` names the reason in
  `rejected` (for an `agy` run, pass `root=(".gemini", "antigravity-cli",
  "conversations")`). If it verifies now, the row was probably not yet
  committed when the command's PreToolUse read it.
- **The `agy` CLI is its own host, not an App stand-in.** It has its own
  profile (`--profile cli`, host `antigravity-cli`, data root
  `~/.gemini/antigravity-cli`). A CLI audit certifies the CLI only; it never
  replaces an App audit. `agy -p` never prompts, so it cannot test the App's
  approval UI; it can test `agy`'s own permission engine against Mycelium's
  hook (the approval A/B in the CLI's section below).

### Antigravity CLI (`agy`)

- **Use `agy` headless as the default live check** for hook, lineage, and
  native-store changes. The App and the CLI share the hook adapter and the
  store format, and `agy` reproduces the App's timing. On `agy` 1.5.20 an
  edit's interval stayed open until Stop recovery, 37–200 s after the row's
  `completed_at`, which gave the same `shared` write-then-run verdict as App
  2.36.0. With the early close, the candidate run closed every edit at the
  next call's PreToolUse. An agent can run
  the check end to end, with no one at a window. Run a candidate and its base
  commit as an A/B pair. Drive a second turn with `--conversation <cid> -p
  ...`, taking the ID from the first run's `init` event. Run the App after an
  App update, when the Antigravity PreToolUse hook changes (the release process
  then calls for App evidence, not a waiver), and for anything `agy -p` cannot show:
  the App's approval UI (Request Review dialogs, "Always Allow" grants), its
  permission-mode settings, and the rest of its UI. A change to the
  PreToolUse handler still needs the App approval check that the review
  checklist requires before it ships; run the headless approval A/B first.

- **Edits credited by Stop recovery arrive after every command of the turn.**
  On `agy` an edit's activity often reaches Mycelium only at Stop, so lifecycle
  code must not read arrival order as step order: a recovered edit once
  started a fresh work cycle after a decision the agent had already recorded,
  and Stop said ".living/ not updated" while listing `decisions.md`. The
  activity tracker's batch mode now never restarts a cycle. To check a live
  `state` poll, compare when an edit's step joins the `edits` list with its
  step index.

- **Agents can run it headless.** Install with `tools/antigravity.py install
  --profile cli --destination <ws>/.agents/plugins/mycelium` into a disposable
  workspace, run `doctor --profile cli --destination
  <ws>/.agents/plugins/mycelium --workspace <ws>`, then launch from `<ws>`:
  `agy --sandbox --output-format stream-json --print-timeout 600s -p "$(cat
  "$EVIDENCE/prompt.txt")" > "$EVIDENCE/run.ndjson" 2> "$EVIDENCE/run.err"`,
  with `$EVIDENCE` outside `<ws>` so the capture's own writes are not counted
  as session changes. `-p` must come last: `agy -p --output-format ...` takes
  the flag as the prompt.
  The copy-paste commands, from the disposable repository through the
  evidence checks and expected results, are the "Exact recipe" in
  `skills/lifecycle-audit/references/antigravity-cli.md`; keep them current
  when the audit changes.
- **Copy-paste recipes must fail safe in macOS zsh.** Interactive zsh treats
  a trailing `# comment` as arguments (`interactivecomments` is off by
  default), so `VAR=value  # note` leaves `VAR` unset. Keep comments out of
  doc blocks a user pastes, or say to run them in `bash`. Wrap any block that
  writes files in `( set -eu; ... )` with explicit checks (`test ! -e "$W"`),
  and never follow that subshell with `&&` or `||`: bash ignores `set -e`
  inside a command whose status is tested. Test the failure paths, not only
  the clean run (`zsh -f -i < block.sh` reproduces a paste).
- **Keep the sandbox on.** Commands without explicit `BypassSandbox: true` are
  credited only from a sandboxed step record. The CLI's settings may already
  enable it, so that runs without the flag leave sandboxed records too, but
  pass `--sandbox` anyway so the recipe does not depend on those settings.
  Never pass `--dangerously-skip-permissions`.
- **Print mode refuses silently.** A tool call needing approval is
  soft-denied, and the run still exits 0. Read the `stream-json` events
  (`step_update` carries each step's tool, arguments and state) before
  blaming dispatch. Which calls need approval depends on the mode: in the
  default `auto` mode commands run; under `--mode accept-edits` edits run and
  a command is auto-denied, with a notice on stderr and `denied_actions` in
  the final `result`, and the turn ends there, before Stop. The `init`
  event's `permission_mode` reads `request-review` in every mode; the log's
  `Print mode: applying agent mode <mode>` names the real one.
- **Headless approval A/B.** The "Approvals" section of
  `skills/lifecycle-audit/references/antigravity-cli.md` runs one prompt (a
  new file, an edit, an unapproved `touch`) under `accept-edits` and `auto`,
  each with the candidate installed and with a hook-less workspace plugin
  named `mycelium` in its place. The shadow is needed because a global
  `~/.gemini/config/plugins/mycelium` would otherwise run in the control.
  Outcomes must match pairwise, and so must the submitted calls: a pair
  whose agent rewrote a probe is inconclusive. Mycelium's PreToolUse fires
  before `agy`'s permission check (the denied command has a `pre` record and
  no `post`), so the run shows that its `allow` grants nothing. Count only
  real `pre` records: the observer writes a synthetic one with
  `start_unknown` when a call reaches Post without a Pre. It covers `agy`'s permission
  engine, not the App's approval UI. Judge a denial by `denied_actions`, the
  stderr notice and the missing side effect: on 1.5.30 a denied step's last
  `step_update` once said `DONE` (the store said cancelled) in the control.
  Rules for allowing commands live in `~/.gemini/antigravity-cli/settings.json`,
  the user's own file: never edit it for an audit. `agy --settings` takes
  settings for one session, never saved; an allow-rule arm with it needs the
  maintainer's OK.
- **Hook failures are in the run's log**, not the stream:
  `~/.gemini/antigravity-cli/cli.log` for the latest run, kept as
  `~/.gemini/antigravity-cli/log/cli-<timestamp>.log`. Look for
  `hooks_manager.go] loaded N named hooks`, `command_hook_executor` and
  `hook ... failed` lines.
- **Same-named plugins shadow.** `agy` loads global plugins from
  `~/.gemini/config/plugins` (the IDE profile's default destination) as well
  as the workspace's. A workspace package named `mycelium` replaces a global
  `mycelium` (1.5.16 then loads one hooks file, not two). Without one, a global
  Mycelium package for another profile (normally the IDE's) refuses every CLI event (`outside the exact Antigravity
  ... native root`) and logs it: expected noise, not a CLI-package failure.
  `agy plugin list` shows only global plugins.
- **The stream's `init` tool list is not the model's tool names.** On 1.5.16
  it lists `view_file`, `write_to_file` and others, while the hooks and
  `step_update` events carry `read_file`, `write_file` and `edit_file`. Match
  on the hook names.
- **Read the CLI's own step record** with
  `antigravity_app_store.command(cid, step, cmdline, root=(".gemini",
  "antigravity-cli", "conversations"))` (or `.edit(...)`). The `init` event
  of the stream names the conversation ID.
- **`write_file` has an `Append` argument.** The final-commit `agy` audit
  found it; the App's own store held the same shape all along, unnoticed
  because no App audit had appended. The record is a FileEdit of kind
  OVERWRITE whose path field is `Path`, and `Content` is only the appended
  text, so the reader accepts exactly `{Path, Content, Append: true}` without
  a content digest and refuses every other `Append` combination. Before
  calling a shape host-specific, run the census over the other host's real
  store (`edit_shape_report()` for the App, `root=` the CLI's for `agy`). A new host
  argument shows up first as `doctor`'s "unrecognised keys" census reason:
  capture the real row, then extend the reader for that exact shape.
- **Transcript command records are `GENERIC`, not `RUN_COMMAND`.** On `agy`
  1.5.22 and in recent App transcripts every command step is a `GENERIC`
  record with only `content, created_at, source, status, step_index, type`;
  its exit status is the host's `Command exited with code N.` line after the
  timestamp lines, and the program's output follows `Command output:`. The
  command and cwd are not in the record, so recall takes them from the
  adapter's own per-step record (`recall_commands` in `native-state.json`),
  filled from the verified native step. Unit fixtures with typed
  `RUN_COMMAND` records and an integer `exit_code` (the IDE 2.5.5 capture)
  do not exercise this shape; build fixtures that copy the real one.
  Edit steps are `GENERIC` too, with only the host's summary after the
  timestamps (`Made N replacement in <path> starting at line N (+N/-N
  lines).` for `edit_file`, `Created file.` for a new `write_file`). That
  text proves nothing: recall gets an edit only when the adapter has
  verified it in the native step store (or the IDE's finished edit call).
  The adapter notes it in `recall_edits` in `native-state.json` and forwards
  it in step order with the failures and passes. A pass resolves only a
  failure from an earlier step. Recall keys its pending records by command and
  cwd, not by step. So when a later failure of the same run has already
  reached recall, an older async pass is closed without being offered. To check credit live, look
  for `verified_crash_resolved` in the session's
  `active-recall-events.jsonl`. A `recovered_without_change` after a
  fail, edit, pass sequence means the edit never reached recall, or reached
  it too late. Two things to check:
  - **When the edit entered `recall_edits`.** Poll `native-state.json` and
    compare that moment with `active_recall_pass_step`. The edit's callback
    usually finds its row RUNNING. The PreToolUse early close does not write
    native state, so the adapter sweeps the store for committed edits before
    a PreInvocation forwards a failure or a re-run. An edit noted only at
    Stop means that sweep missed it.
  - **The step times.** An edit counts for a re-run in the same invocation
    only if its row's `completed_at` (step metadata field 8) is earlier than
    the re-run row's field 32. Field 32 is the time the host started the
    call: in a batch the host runs in order, it is the previous call's
    `completed_at` plus about 2 ms. `recall_edits` and `recall_commands`
    store these as `completed_ns` and `started_ns`. Known limit: the time
    check runs only against the re-run that follows the edit. An edit always
    reaches recall ahead of a failure that comes after it in step order. If an
    unrelated command B fails between them, the edit can still count for A's
    re-run even when that re-run started before the edit finished.
  - **Async runs.** A command's own result is tracked by its step, in
    `active_recall_result_floor` and `active_recall_result_steps`, not by the
    mark. So a command that fails after a later edit has reached recall still
    has its failure looked up. An async re-run that passes after a later edit
    has reached recall is closed without being offered: no credit. The floor
    is fixed from the state before the first result cursor moves. If it were
    set from the moved cursor, the first offered failure would close every
    earlier command still running.
- **Probing a new `agy` version:** a throwaway workspace plugin at
  `<ws>/.agents/plugins/<name>/` (a `plugin.json` plus a `hooks.json` keyed by
  the plugin name, run with the plugin directory as cwd) that appends each
  payload to a file shows which events fire and their fields. Then decode the
  steps with the reader above.
- **Injected reminders are acknowledged from the host's transcript.** The
  adapter re-sends a queued post-action reminder at every PreInvocation
  until the host's own transcript shows it delivered. The proof is a
  `SYSTEM_SDK` record carrying its `[Mycelium reminder <token>]`. The IDE
  and older Apps record the injected message as `EPHEMERAL_MESSAGE`. App
  2.36 and `agy` 1.5.25 record it as `SYSTEM_MESSAGE`. Before both were
  accepted (`INJECTED_RECORD_TYPES`), live runs got the whole 11–14 KB
  block about seven times per turn. After a host update, count which
  `(source, type)` records carry the token in a few recent transcripts. A
  reminder injected more than once means the acknowledgement no longer
  matches. Model records that quote a token never count.
  The auto-lint Stop summary is queued the same way, at an accepted Stop,
  as `stop_notices` with tokens `<cid>-turn-<n>-lint-<root hash>` (one per
  root: a shared token let one root's delivery acknowledge another's
  notice). Unlike post-action reminders it has no retry count, so the next
  turn's Stop drops it whether or not it was acknowledged. To check it live,
  run a turn that leaves a finding open, then a second turn with
  `--conversation <cid>`: the token should appear in one or two
  `SYSTEM_SDK` records of the second turn and in none after it, and the
  agent's reply should mention the findings.
- **Step status values.** The `status` column of a step row uses the
  hosts' `CortexStepStatus` enum. Both App 2.36.0 and `agy` 1.5.25 embed
  the same one: UNSPECIFIED 0, PENDING 1, RUNNING 2, DONE 3, INVALID 4,
  CLEARED 5, CANCELED 6, ERROR 7, GENERATING 8, WAITING 9, QUEUED 11 and
  INTERRUPTED 12. Only DONE rows carry a readable typed result.
  - **CLEARED** is the App trimming a long conversation's history. It is a
    contiguous run of the oldest steps (idx 0 up to a boundary, DONE after
    it), whose responses keep only a stub with no typed result. It looks
    like "every step is status 5" if you print only the first rows of a big
    store.
  - **ERROR** rows carry an error message in step field 31.
  - **CANCELED** rows (seen on `run_command`) have neither a typed result
    nor field 31.

  The reader handles them as follows (`DONE_STATUSES`, `PENDING_STATUSES`,
  `IN_PROGRESS_STATUSES`, `KNOWN_STATUSES` in `antigravity_app_store.py`):
  - DONE is read as finished.
  - Only RUNNING is `Pending`, so Stop waits for it. It is the only
    in-progress value ever seen on a tool row at Stop.
  - PENDING, GENERATING, WAITING and QUEUED are unverified ("in progress,
    not observed at Stop"), so the command is recorded as unresolved and
    Stop is not held. A row waiting for an approval that never comes, or
    left queued, may never move, and holding Stop for it would only burn
    the retries. If a host update shows one of them routinely moving on to
    DONE at Stop, add it to `PENDING_STATUSES`, with a test.
  - Everything else is unverified, with the reason named.

  `doctor`'s `app_edit_records` reports `statuses` and `unknown_statuses`.
  `statuses` counts, by value, only the edit and command calls the reader
  verifies (`CENSUS_TOOLS`: `write_file`, `edit_file`, `run_command`; generic
  step type and format, non-NULL status). A row's call name is matched as its
  encoded field (tag `0x12`, the length, the name) in the first 512 bytes. In
  App 2.36.0 and `agy` 1.5.25 rows it sits at bytes 48 to 56, and it always
  agreed with the decoded name. So a new status on another tool, such as
  `read_file`, raises no warning. `doctor` warns on `unknown_statuses`,
  because such edits and commands would go untracked.

  After an App or `agy` update, re-check the enum:
  1. Run `doctor`.
  2. Extract the enum from the binary's embedded descriptor. Search the
     `language_server` binary (App: inside the app bundle's
     `Contents/Resources/bin`) for `CORTEX_STEP_STATUS_` and parse the
     serialized `EnumDescriptorProto` around it. The names alone do not
     give the numbers.
  3. Do a structure-only census of a few stores. For each status, record
     whether rows have field 140.2.6 (the typed result), field 31 and
     metadata field 8 (`completed_at`). Never copy step content.
- **Diagnostics run this checkout's code, never the inspected package's.**
  An App or CLI package and its ownership manifest both live in the user's
  repository, so a matching hash proves consistency, not trust. `doctor`
  reads native records with the checkout's `antigravity_app_store.py`, as its
  lifecycle-state check already did. That edit-record census copies recent
  native stores, so only an explicit `doctor` runs it; `install` and
  `uninstall` ownership checks skip it. Because the census uses the
  checkout's reader, it runs only when the installed reader is byte-identical
  to it; otherwise it reports `inconclusive` rather than describing shapes
  the installed hooks may still refuse.

### Targeted probes for paths a natural run rarely reaches

A natural audit prompt doesn't reach some fixed paths, so a release can ship
them untested live (0.12.1 left #259, #262/#264 and #270 that way). When a
release changes one of these paths, run its probe after the natural audit, in
a disposable copy of the audit project. Record in the audit evidence which
probes ran and what they showed. Each recipe below was checked live on
2026-12-14.

- **SessionStart budget short forms (#259; any host; checked on Claude Code
  2.1.346).** The compact handoff directive appears only when the context goes
  over `MYCELIUM_SESSION_START_MAX_CHARS` (default 6000), and a small audit
  project doesn't reach that. Take the project's full context length from an
  earlier run's SessionStart `hook_response`, then launch with the variable set
  about 100 characters lower. A cap above the full length shortens nothing: a
  2909-character context passed a 3000 cap untouched. Pass when:
  - the `SESSION HANDOFF PATH:` line ends `[details omitted to fit the
    SessionStart budget]` and still names `- None.` and the fallback;
  - a turn that edits a file ends with Stop accepting the agent's own handoff,
    not the generic fallback.
- **Codex yielded calls closed at Stop (#262; Codex 0.177.3).** Prompt it with:
  `Make exactly two shell tool calls, then stop. Call 1: exec_command with cmd
  "sleep 3; echo first" and yield_time_ms 500. It will return early with a
  session id while still running: do NOT poll it, never call write_stdin.
  Call 2: exec_command with cmd "sleep 6; echo second". Then reply done.`
  Pass when `.mycelium/io/calls.ndjson` shows call 1 with a Pre record, no
  Post, and an `expire` with `reason: "host-completed"`;
  `.mycelium/io/pre/codex/<session>/<call>.unresolved` says
  `"published": true`; the session's observations file
  (`.mycelium/io/obs/codex/<session>.ndjson`) has `codex:<call>` with
  `reason: "call-unresolved"`; and the call's open marker under
  `.mycelium/io/open/codex/<session>/` is gone. An `expire` alone can mean
  publication failed and is waiting for a retry.
  Run `codex exec` with `</dev/null`: with stdin left open it waits on
  `Reading additional input from stdin...` and the turn never starts.
- **Codex subagent yielded calls (#264, #275).** Needs #275 in the build
  under test: without it, this probe fails. Give the same prompt to a
  `spawn_agent` subagent. Codex 0.177.3 sends no `Stop` for the subagent, so
  the main agent's `Stop` closes the call from the subagent's own rollout
  (#275; before it, the call stayed open). Pass when the subagent's call 1 has
  an `expire` with `reason: "host-completed"` and its `agent` id, and
  `.mycelium/io/open/codex/<session>/` is empty. To see which Stops fire,
  point `MYCELIUM_IO_OBSERVER` at a wrapper that logs each `turn-end` payload
  and then runs the real `io_observer.py`.
- **Antigravity App 2.36+ argument forms (#270; checked on agy 1.5.30).** agy
  sends all three forms when asked. In a disposable copy of the agy audit
  project, first create `notes.md` with the lines `alpha line`, `beta line`
  and `gamma line`, then prompt:
  `three tool calls in order: 1) in notes.md change "alpha" to "ALPHA" and
  "gamma" to "GAMMA" with ONE edit_file call whose arguments are Path plus an
  Edits list holding both replacements; 2) run "wc -l notes.md" with
  NotificationTimeoutSeconds set to 60; 3) run "echo outside > bypass.txt" with
  BypassSandbox set to true.` Pass when:
  - `edit_shape_report(root=profile_spec("cli")["store_root"],
    conversation=<cid>)` from the checkout, where `<cid>` is the probe's
    `conversation_id` from the stream's `init` event, reports
    `conversations: [<cid>]` and counts at least 1 for `edit_file_batch`,
    `run_command_notification_timeout` and `run_command_bypass_sandbox`.
    Name the conversation: `doctor` sums the 20 newest stores, and the newest
    by file time need not be the probe's, so an earlier audit could supply
    the counts. `unavailable` or `inconclusive` proves nothing, which is not
    a pass. The counts show the forms the host sent, not that each was
    verified; the next check covers that;
  - that conversation's `native-state.json` turn has `status: accepted`, both
    commands in `app_bindings`, empty `unresolved_commands`, and durable
    credit for the batch edit: `"<step>:mycelium-activity-tracker.sh":
    "done"` in `actions`, or the step credited in `edit_recovery`. Don't rely
    on the absence of a "does not recognise" note: an accepted Stop clears
    `context`.

  In an App audit, read the same counts the same way, for the audit's own
  conversation. There, 0 means no completed, supported call with that form
  was among the rows sampled (the newest 200 per tool), so treat the form as
  not exercised. It doesn't prove the App never sent it.

## 3. Reviews

- Run an independent fresh-context reviewer alongside Codex for hook changes.
  Codex-clean has missed real regressions.
- `codex review --base <ref>` takes no custom prompt. For a targeted pass, run
  `codex exec -s read-only "<instructions; run git diff origin/main...HEAD>" <
  /dev/null` next to `codex review -c sandbox_mode='"read-only"' --base
  origin/main < /dev/null`. Use `origin/main`: a local `main` is often stale.
- Reviews of trust and emulation code find progressively narrower issues forever.
  Stop with "P1 findings reachable with realistic inputs", and state the design
  contract in the prompt (for example "refusing exotic input is intended").
- When rounds stop converging, change the design rather than adding another
  heuristic: an exact-grammar reader that refuses everything else, an allowlist
  instead of a blocklist, positive proof instead of gap-by-default, warn-only
  instead of blocking. The develop skill's step 8 makes this a rule with a
  trigger (two rounds in the same family and module, or a finding caused by
  the previous fix). A survey on 2026-12-11 of about 900 review findings and
  maintainer-session defects found most review effort spent on branches where
  this lesson was known but applied late: one provenance branch ran 26 rounds
  at about three findings per round without reaching zero.
- Keep each round's reproducers in the module's corpus under
  `skills/core/scripts/testdata/corpora/` and run `tools/corpus_flip_check.py`
  before asking for the next round. It lists every answer the fix changed,
  which catches the fixes that cause the next round's findings. A per-input
  timeout records a hang as an answer, so a regular expression that backtracks
  shows up too.
- **Live-testing changes to `/mycelium:review` itself.** Run
  `claude -p "/mycelium:review <scope> --no-tripwires" --plugin-dir <frozen
  candidate> --settings '{"enabledPlugins":{"mycelium@mycelium":false}}'
  --output-format stream-json --verbose` in a disposable repository whose
  `.mycelium/plugin-root` points at the same frozen candidate, so every
  helper the run resolves through it, not only the report validator, comes
  from the candidate. The final `result` event carries
  `total_cost_usd`, `duration_api_ms` and per-model `modelUsage`; the main
  thread's `Agent` tool calls show each specialist's `model` (absent means it
  inherited the primary). For regression runs on an earlier benchmark repo,
  APFS-clone it (`cp -c -R`) and remove the earlier review's own outputs
  first: its report, its session logs, and any learnings entry its Step 6
  wrote. Score a synthetic fixture with planted defects and sound controls
  before the expensive real-repo runs. Run it with `--permission-mode auto`,
  not `--allowedTools "Bash(python3:*)"`: prefix rules do not match the
  compound commands specialists write (`cd … && python3 …`, loops, variable
  assignments), headless `-p` refuses the rest, and `results-and-claims`
  then silently loses its recomputations. Check the `result` event's
  `permission_denials` is empty before scoring a run. A full seven-specialist
  run on a real analysis costs several dollars; check the org's spend
  headroom before launching several in parallel.
- A reviewer that fuzzes shell parsing against real shells must bound what it
  runs: no generated function definitions or recursion, a few shells in
  parallel, a timeout that kills the process group, and a cap on executed
  commands. An unbounded fuzzer once filled the per-user process table. Decide
  with the Python function first and run only the interesting commands.
- For a check where a miss is worse than a false positive, ask the reviewer to
  compare against the previous version (`git show HEAD:<file>`) and to rank
  "was True, now False" above everything else.
- When rewriting a test (for example to remove flakiness), run a mutation check:
  reintroduce the original bug and confirm the new test still fails.
- **Codex on GitHub** (`chatgpt-codex-connector[bot]`) reviews on PR open, on
  draft-ready, or on an `@codex review` comment, usually within 2–6 minutes.
  When polling, a 👀 reaction only means "reviewing". "Done" is a new review or
  new inline comments, a 👍 on the trigger comment, a "Didn't find any major
  issues" comment for the head SHA, or the in-place summary comment showing
  Completed **with the new head SHA**.

## 4. Debugging recipes

- **Lock races.** CPU spinners do not reproduce directory-lock races (the retry
  budget is attempt-counted). Extract `git archive HEAD` to a scratch copy, add
  trace probes on every failure, reap, and release path of the copy's hook lib,
  and run many separate `pytest <nodeid>` processes in parallel (xdist dedups
  identical node IDs). Probes must fire only on the failing branch.
- **Replacing Python with bash in a hook.** Keep a frozen copy of the old code as
  a test oracle and fuzz both across bash 3.2 and current bash (regression
  pattern 43 lists the traps).
- **Stop asks twice after recording notes in a wrapper.** Reproduce with a real
  Bash Pre, a wrapper that performs work and updates `.living/`, and both Post
  hooks (in either order). Pre records bounded reflection hashes in a disposable
  per-call sidecar under `.mycelium/io/notes/` (never inline in `calls.ndjson`),
  and `notes-during-bash` rejects all overlapping calls (including same-session
  overlaps). Note that Pre/Post snapshots prove only that a note changed during
  the call, not intra-command order; run the bundled note writer in its own
  step when strict ordering is required.
- **Invoking bundled Mycelium helpers without fragile shell preambles.** Use
  `python3 .mycelium/helper.py <helper> [args...]` (seeded by `init_repo.py`
  and `SessionStart`). `extract_data_lineage_event.py` recognizes it by exact
  SHA-256 of `.mycelium/helper.py`, verified `.mycelium/plugin-root`, non-symlink
  dispatcher/target files, and a literal allowlisted `<helper>` name — even
  after arbitrary `export PATH=...` / `set -eu` / `printf` preambles. Any
  tampered, symlinked, dynamic, or unlisted call fails closed.
- **Silent lineage gaps.** Replay real tool calls from a transcript
  (`~/.claude/projects/<proj>/**/*.jsonl`, or `zstd -dc` Codex rollouts) against
  the historical commit's hooks in a throwaway clone; `tools/lineage_replay.py`
  automates the detector side.
- **Dirty files nobody remembers.** Agents dogfooding Mycelium in other projects
  have patched a source checkout in place. Search both
  `~/.claude/projects/*/*.jsonl` and `~/.codex/sessions/**/*.jsonl` for
  distinctive strings from the diff. Treat such changes as unreviewed.
- **Migration smoke tests** (`migrate_existing_repos.py --repo <tmp>`) update
  every `~/.claude/projects/*/memory/MEMORY.md` unless you pass `--skip-memory`.
  Always pass it for disposable repos, and dry-run first.
- **What Claude Code tells hooks about a refused call.** A real `claude -p`
  run with a narrow allow-list (2.1.332) shows `PreToolUse`, then nothing for
  that call: no Post, no `PostToolUseFailure`, no `PermissionDenied`, which
  fires only for auto-mode classifier denials. A refused ask also fires
  `PermissionRequest`, but with no `tool_use_id`. Only the transcript
  (`transcript_path`) records the outcome. The refusal is a `type: user` line
  with one `is_error` tool_result for the id and `permissionDecision.decision:
  "reject"`. A call that ran is recorded with `accept`, even when it failed.
  To see this, register a logging hook for every event in a scratch repo's
  `.claude/settings.local.json`. Pass `--permission-mode default` too: a
  session otherwise inherits the user's default mode, such as `auto`, and the
  call may simply run.
- **Slow work at SessionStart.** Anything that reads beyond the repository
  (the global knowledge audit walks other projects and takes the store's
  lock) must not run inside the health hook's locks (it held up Stop and the
  tool hooks of a session that had started) and must not be waited on at
  all: a deadline checked between operations does not bound a stalled read
  or `fsync` on a network home, and the agy adapter kills a slow startup
  hook's process group and never retries the startup. That includes a
  `stat` or a one-line read of the global store: the hook does none.
  Launch the work after the context is emitted, with `start_new_session`
  and no descriptor shared with the host, bound it with a hard alarm,
  leave its stamp unwritten on timeout or failure, and show its result at
  the next start.
- **An offer counts as made only once it was emitted.** The SessionStart
  budgeter can shorten or drop an advisory after the notice was built, so
  any "already offered" state is recorded after `mycelium_emit_context`,
  and only when the final context carries the offer. The budgeter cuts the
  longest advisory to its first sentence (it splits at the first `. `), so
  make that sentence the whole offer or instruction (what, whether it is
  optional, where or with which command); then a cut one still works, and
  recording it does not hide anything. Keep `. ` (as in "e.g. ") out of
  that sentence before its end. Its
  last resort keeps the head of the context and can clip even that, so
  count a notice as shown by its opening, or a tight cap repeats the same
  clipped line at every start. Prefer
  no offered-state at all (a daily repeat) when that is good enough.
- **Hand data to an agent's command by id, not as shell text in prose.**
  A hook that builds a command line from titles or paths (learning titles
  hold backticks, `$(...)`, quotes, a leading `--`, a final full stop)
  cannot make them safe by quoting: the sentence's own punctuation, a
  budget cut inside a quoted title, or argparse all change what is
  written, and each fix invites the next review finding. Write the data to
  a private file and have the command take an id (as the daily audit's
  `--candidate` does); the agent then only adds its own text. Name the
  target store in that file too, or an override in one process becomes the
  default in another.
- **Byte limits on hook text cut on character boundaries.** `head -c` can
  split a UTF-8 character; the context then reaches `python3` argv, which
  decodes the stray byte as a lone surrogate, and a strict JSON decoder
  rejects the whole SessionStart payload. Test hook output with long
  non-ASCII input and encode it strictly (`context.encode("utf-8")`).
- **Check what an automatic agent step really does before demoting it.**
  Turning a hook's "do this in a background subagent" into an optional
  offer can quietly end the behaviour: an offer the agent may skip is
  mostly skipped. Before such a change, look at the evidence that the step
  ran (for the knowledge audit, the store's `.audit-log.md`, which showed
  daily promotions) and dry-run the new code on a copy of the real store.
  Narrow the instruction instead (do the deterministic part in code, hand
  the agent the list and the command) unless the user decides otherwise.
- **A new hook registration is not an upgrade.** A plugin update does not
  rewrite an existing repository's `.claude/settings.local.json`, so a
  behaviour that needs a new Claude registration never reaches existing
  projects. Put it under a registration that already exists, and check
  that the new path cannot create Stop work (`work` in the session state)
  where `main` did not, including when the session lock is missed.
- **A log line is never a reason to drop an event.** The session log's
  label is printed after the detector's verdict, as ASCII bytes, behind a
  fallback: a `…` printed through a `C`-locale or `ascii` stdout made the
  detector exit 70, and the hook then skipped the run altogether. Test any
  agent- or log-facing text with `PYTHONIOENCODING=ascii LC_ALL=C`. (An
  ascii stdout still loses a non-ASCII *command* in the payload decoder,
  before any detector runs; that is older and separate.)
- **Does this command open the post-action reminder?** Ask the detector
  directly, as the hook does:
  `python3 skills/core/scripts/extract_data_lineage_event.py --cwd <project> --ts 2026-01-01T00:00:00+0000 --bash-cmd '<command>' --check-post-action --bash-exit 0`.
  Exit 0 opens the reminder, 1 does not; 2 is an argument error, not an
  answer. `is_analysis()` alone is only a coarse pre-filter (it says yes to
  `echo snakemake`), so never test it as the decision.
- **The protocol is shown once per work cycle, not once per cycle start.**
  An Edit/Write hook opens the work cycle too, so tying the protocol to
  "this run opened the cycle" hid it in the usual edit-then-run flow (live
  Claude Code runs never saw it). `post-action-protocol-shown.tmp` records
  that this cycle's first analysis run showed it; every cycle start clears
  it, and Stop never reads it. When checking a live run for the protocol,
  edit a file before the first analysis command.
  A SessionStart with source `compact`, `resume` or `clear` (Claude and
  Codex; the Antigravity adapter always sends `startup`) clears only this
  marker, so the next run shows the protocol again in the same cycle.
- **A Mycelium helper copied into a project is analysis.** The detector
  trusts only helpers inside a verified plugin tree, or reached through the
  documented `"$(cat .mycelium/plugin-root)/…"` form. The same file copied
  into `analysis/_lib/` and run as a script opens the reminder and is
  recorded as an analysis event. Guidance that tells agents to run a helper
  by hand must use the pointer form; vendoring suits only code that analysis
  scripts import (`register_value.py`).
- **Stop loops.** A Stop block that only the agent can clear by writing
  something loops forever when the user has told the agent not to write it,
  and the hosts do not stop it: `stop_hook_active` is set on every retry, and
  one Codex run took 28 ".living/ not updated" blocks in two minutes. Any
  such block needs a bound. For `.living/` it is a plain count, kept in
  `living-block-repeat.tmp` in the session's run directory: the fourth
  Stop of a transaction accepts whatever changed in between (judging
  progress by file content took three review rounds and still had holes).
  A `.living/` update, an accepted Stop, a new work cycle or an abandoned
  transaction resets it (every removal nonfatal: a directory there must not
  stop a recovery half-way under `set -e`); a counter whose bytes are not
  exactly a digit 0..3 and a newline is reset (check the size is 2 bytes
  and read with a trailing sentinel: command substitution drops NULs and
  strips extra newlines); a counter that cannot be kept fails closed except
  on a `stop_hook_active` retry. Only the plain reflection block counts, and
  only when Stop verified the change set against the session baseline.
  `living_skip_notice.py` words the warning (why,
  consequence, what to do) in Python so names are cut by characters: never
  cut text by bytes in the shell under `LC_ALL=C`. The skip lands in the log
  footer and in one pending note, `.mycelium/living-update-skipped.json`
  (the latest skip and a count of earlier ones). SessionStart shows it first,
  shortened to its budget (a one-line compact notice when the full one does
  not fit), and removes it only after the context was written, and only if
  no newer skip replaced it meanwhile: a note dequeued before the emit is
  lost when the host does not read the output. Known limits: two concurrent
  SessionStarts can both read the note before either acknowledges it, so
  both show it (the digest check only keeps the second from removing a newer
  note); and after a session moves from a checkout whose changes could not be compared, the cap can still release, and the warning then lists only the changes this checkout saw. Antigravity shows the user nothing when a turn ends, so there the
  next turn's PreInvocation carries it. `codex exec` (0.172.0) does not show
  a Stop `systemMessage` either, in `--json` or the terminal, so there the
  user learns of a skip only from the next session's agent; the TUI and
  app are unchecked (they need trusted hooks). Antigravity's adapter also
  re-sends the SessionStart context at every PreInvocation of the turn, so
  the notice repeats once per model call in that one turn. To reproduce live, tell the agent
  "edit X, do not touch `.living/`" and count the blocks.
- **Worktree guards.** Some agent setups refuse shell commands that run `git`
  against another directory, or heredocs that mention git. Put the steps in a
  scratch script and run that.

## 5. Merging

- `main` requires an approving review and is squash-merged; agents cannot
  approve their own PRs, so the maintainer merges.
- **Stacked PRs.** Merging branch N into N+1 is not enough with squash merges.
  After each squash merge, merge `origin/main` into the next branch and
  propagate up the stack. Simulate `git merge --squash` of each PR onto a scratch
  copy of `main` before handing over a merge order.
- Merges happen while agents work. Before amending or force-pushing a PR
  branch, check `gh pr view <n> --json state`; if it merged, put the follow-up on
  a new branch from `origin/main`.
- A PR branched before a version bump silently files its `[Unreleased]`
  CHANGELOG entry under the newly dated version when merged. Trial-merge with
  `main` and check the entry's section before calling it ready.

## 6. Releasing

Follow `docs/release-process.md`. Lessons from past releases:

- **Before bumping**, check that the previous version's tag exists
  (`git ls-remote --tags origin`). A bump merged without its tag lets later PRs
  land changelog entries under an already-dated version.
- **Check the CHANGELOG covers every merged PR** since the previous tag
  (`git log --oneline mycelium--vX.Y.Z..main`) before dating it. For 0.12.1,
  16 of 22 merged PRs had no entry, and the bump PR had to backfill them.
- **Never reuse a version number after content changes.** The Claude Code plugin
  cache is keyed on the version string: `claude plugin marketplace update` does
  not refresh content, so an unchanged version keeps serving a stale artifact
  while reporting the right label. Hash the installed tree against the source
  (the gate's `--installed-root` check). Refresh with `claude plugin marketplace
  update` then `claude plugin update mycelium@mycelium --scope user`, or remove
  the version directory and reinstall.
- **Run the gate from a fresh clone** of the merged bump commit, not a working
  checkout. Delete any `.pytest_cache` left by earlier test runs in that clone.
  The gate is fail-fast and a flake costs a full rerun: check machine load
  (`uptime`) before starting, since subprocess timeouts under heavy load have
  failed it. The gate runs its pytest steps without `PYTHONPYCACHEPREFIX`
  (which it sets for its other steps) or `PYTHONDONTWRITEBYTECODE` (which
  some agent shells export). The tests no longer depend on that (see §1),
  but it keeps the suite running the way a developer runs it. The bytecode
  those steps leave in the candidate is gitignored `__pycache__/`, which the
  clean-tree check does not count.
- **Antigravity is a release host.** The gate needs a headless `agy`
  lifecycle audit with its approval A/B, which the releasing agent runs
  itself, and an Antigravity App audit, which the maintainer drives when the
  App updates or the Antigravity PreToolUse hook changes. Otherwise record
  `--waive-antigravity-app-audit` with a reason naming the App version last
  audited. 0.12.0 waived the App because App 2.39.0's approval behaviour
  looked unreliable; the agy A/B now carries the per-release approval check. It also validates the Marketplace
  bundle with `agy plugin validate --strict`, so `agy` must be installed.
  Update it with `agy update` before the audit and record `agy --version`.
- **Probe what the natural audits missed.** Before the gate, list the PRs
  since the last tag that changed a path the host audits did not exercise.
  Run the matching targeted probe from §2, or say in the release notes that
  the path was not checked live.
- **Tag explicitly by SHA**, annotated, from the clean clone:
  `git tag -a mycelium--vX.Y.Z -m "Mycelium X.Y.Z" <sha>` after `git fetch`.
  A bare `git tag` tags whatever the local checkout happens to be on. Tags are
  prefixed `mycelium--`, not `v`.
- **Publish a GitHub release for every version** right after tagging. Body: that
  version's `## [X.Y.Z]` CHANGELOG section from the tagged tree, plus a short
  "Release verification" list. `gh release create mycelium--vX.Y.Z --verify-tag
  --latest --title "mycelium X.Y.Z" --notes-file <body>`. Check with
  `gh release list` (`gh release view --json isLatest` is not a valid field).
- **macOS CI.** Jobs that sit queued about 15 minutes for a `macos-latest` runner
  are cancelled with no steps run: a runner shortage, not a test failure. Rerun
  them. macOS also has a 1024-byte `PATH_MAX` that Linux tests never hit.
- **Flaky tests** have fallen into four patterns: wall-clock bounds,
  lock-contention assumptions, clock-second races, and APFS filename limits.
  Fix the pattern, then mutation-check the rewritten test. The macOS shards
  have run pure-Python code 7–9x slower than a laptop, wall-clock, because
  `-n auto` puts it beside workers that spawn shells. For a cost guard, time
  CPU (`time.process_time()`), keep any absolute bound far above that (it only
  has to catch the old algorithm), and check complexity by a timing ratio:
  run size N and 4N alternately, keep the best of three for each, and give
  them disjoint data so the work a linear algorithm does grows exactly 4x
  (`test_detect_recurrence_cost_grows_linearly`).
