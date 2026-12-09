# Initialize Mycelium in Antigravity IDE, App or CLI

Use this sequence when the user has requested initialization in a Git project
that does not yet contain `.living/`. If the project already has files, follow
the core skill's existing-repo step first: audit the current structure, propose
the plan, and ask the user to confirm before running anything below. If
`.living/` already exists, follow the core skill's maintenance or migration
instructions instead of rerunning initialization or deleting the living layer.

## Resolve the three paths

Use the native workspace path and the installed core skill's location:

- `MYCELIUM_WORKSPACE`: the absolute Git root of the user's intended project.
  Confirm the native command's working directory and Git root once. If they
  do not identify the intended project, resolve that mismatch before writing.
- `MYCELIUM_PLUGIN_ROOT`: the installed package root, three parent directories
  above `skills/core/SKILL.md`. Use the package that supplied this skill; it may
  be workspace-local or global. Do not search another checkout for scripts.
- `MYCELIUM_PYTHON`: for a local `tools/antigravity.py` install, the `python`
  value in that package's `.mycelium-install.json` (keeping the selected
  launcher's spelling, including a virtual environment). For a Marketplace or
  portable bundle install (which has no `.mycelium-install.json`), resolve it
  with `/bin/bash "$MYCELIUM_PLUGIN_ROOT/scripts/mycelium-python.sh"` (or honor
  an explicit `MYCELIUM_PYTHON` environment variable). A different shell
  `python3` may load different packages.

Read the project's relevant existing guidance. Set these three shell variables
to the resolved absolute paths in a native `run_command` call, then run the
following sequence in that same call. It stops on the first failed step.

```bash
set -e
: "${MYCELIUM_WORKSPACE:?Set the absolute intended Git root}"
: "${MYCELIUM_PLUGIN_ROOT:?Set the installed Mycelium package root}"
: "${MYCELIUM_PYTHON:?Use python from the installed ownership manifest}"
"$MYCELIUM_PYTHON" "$MYCELIUM_PLUGIN_ROOT/skills/core/scripts/init_repo.py" \
  --target-dir "$MYCELIUM_WORKSPACE"
"$MYCELIUM_PYTHON" "$MYCELIUM_PLUGIN_ROOT/skills/core/scripts/generate_index.py" \
  --living-dir "$MYCELIUM_WORKSPACE/.living" --summary-heuristic
"$MYCELIUM_PYTHON" "$MYCELIUM_PLUGIN_ROOT/skills/core/scripts/validate_structure.py" \
  --target-dir "$MYCELIUM_WORKSPACE"
```

The initializer creates the standard directories and manifests, living layer,
portable guidance, core convention packs, skillpacks directory and existing-host
compatibility hooks. Do not manually recreate those outputs or reinstall the
same packs. The native Antigravity IDE, App or CLI plugin already supplies its hooks;
initialization does not need another entry in the user's `.agents/hooks.json`.
Preserve unrelated `.agents/hooks.json` entries, `.vscode/settings.json`, and
user-authored guidance. Inspect a relevant error if a command fails; routine
setup does not require reading the hook implementation or its test suite.

## Finish the requested setup

Check the command results and initialized files before reporting success. Record
any convention the user requested, generate the knowledge index again if that
changes its inputs, and complete the normal session protocol if a native
transaction started. The core skill's global knowledge bootstrap applies if
needed; domain choices and optional external skillpack clones follow their
normal authorization and can be listed as deferred choices after base setup.
Then settle the scientific linters (the core skill's step 4a): ask the user,
recommending yes, and record the answer with
`"$MYCELIUM_PYTHON" "$MYCELIUM_PLUGIN_ROOT/skills/core/scripts/setup_linters.py" --target-dir "$MYCELIUM_WORKSPACE" enable`
(or `disable`).
Then settle the workflow tool (the core skill's step 4b). Run
`"$MYCELIUM_PYTHON" "$MYCELIUM_PLUGIN_ROOT/skills/core/scripts/setup_workflow.py" --target-dir "$MYCELIUM_WORKSPACE" status`.
Exit 0 means it is already chosen. On exit 2, ask the user (proposing a tool
the output says is already in use) and record the answer with the same
command ending in `choose snakemake`, `choose dvc`, or `choose none`. Set the
three variables again in that shell call; they do not carry over.
Do not invoke external coding agents to generate the index or initialize the
project. An offline setup pass does not prove native skill selection, automatic
hook dispatch or session completion.
