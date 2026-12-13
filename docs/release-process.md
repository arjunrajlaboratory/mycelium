# Mycelium Release Process

The release gate (issue #67) is one documented entry point that validates a
cross-host release candidate from one immutable tree. It never mutates the
repository and refuses a dirty or untracked working tree outright — release
from a clean disposable clone or worktree.

## Running the gate

```bash
python3 tools/release_gate.py --version X.Y.Z \
  --installed-root ~/.claude/plugins/cache/mycelium/mycelium/X.Y.Z \
  --claude-audit-evidence ../audits/claude-lifecycle.md \
  --codex-audit-evidence ../audits/codex-lifecycle.md \
  --antigravity-cli-audit-evidence ../audits/agy-lifecycle.md \
  --antigravity-app-audit-evidence ../audits/antigravity-app-lifecycle.md \
  --output ../release-evidence.md
```

`agy` must be on `PATH` (see step 5 below).

The evidence summary (and audit evidence you collect) live outside the
candidate tree: an in-repository `--output` path is rejected up front, since
the gate certifies the tree immutable and must not dirty it.

What it enforces, in order (fail-fast):

1. **Clean tree** — `git status --porcelain` must be empty; there is no
   `--force` or dirty-tree bypass.
2. **Version agreement** — `.claude-plugin/plugin.json`,
   `.claude-plugin/marketplace.json` (`metadata.version`), and the base of
   `.codex-plugin/plugin.json` must all equal `--version`; an optional Codex
   suffix must be exactly one well-formed `+codex.<token>` cachebuster.
3. **Dated changelog** — `CHANGELOG.md` must contain a
   `## [X.Y.Z] - YYYY-MM-DD` section.
4. **Host audits** — natural-dispatch lifecycle audits
   (`$mycelium:lifecycle-audit`) are a required release step on every
   supported host, each with its own evidence file:
   - Claude Code and Codex (`--claude-audit-evidence`,
     `--codex-audit-evidence`).
   - The Antigravity CLI (`--antigravity-cli-audit-evidence`). `agy` runs
     headless, so the releasing agent runs this audit itself, following
     `skills/lifecycle-audit/references/antigravity-cli.md`. Record
     `agy --version`: the CLI auto-updates (`agy update` updates it by hand).
     The evidence must include that reference's approval A/B (its
     "Approvals" section): the gate refuses agy evidence without the printed
     lines `approval A/B PASS` and `hook check PASS`, or with a failed run's
     `approval A/B NOT PASSED` or `hook check FAIL`. The A/B shows, headless,
     that Mycelium's PreToolUse hook grants and blocks nothing in `agy`'s
     permission engine.
   - The Antigravity App (`--antigravity-app-audit-evidence`). The App needs
     a maintainer at its window, so it runs when the App updates, and when a
     change touches the Antigravity PreToolUse wrapper or helper or how
     `tools/antigravity.py` generates `hooks.json`. That run covers what the
     agy A/B cannot see: the App's Request Review dialogs, "Always Allow"
     grants and App-side settings. In other releases,
     `--waive-antigravity-app-audit "reason"` records the waiver, and the
     reason must name the App version last audited as `App X.Y.Z` (for example "App 2.39.0
     last audited; agy approval A/B passed"), so a newer App shows up as
     needing a run. The CLI audit does not certify the App.

   `--waive-host-audits "reason"` waives every host at once and cannot be
   combined with any evidence or with `--waive-antigravity-app-audit`. Each
   host's evidence must be a different file (the same file under another
   path, including a hard link, is refused), and every waiver needs a
   non-blank reason. The choice is recorded in the evidence summary.

5. **Antigravity bundle** — builds the Antigravity Marketplace archive
   (`tools/antigravity.py bundle`) in a temporary directory, exactly as the
   release workflow will after the tag, and runs `agy plugin validate
   --strict` on it, by the absolute path of the `agy` found on `PATH`. A
   missing `agy` fails the gate before anything is built; pass
   `--waive-antigravity-bundle-validation "reason"` only where the CLI
   cannot be installed (the archive is still built), and say so in the
   release notes.
6. **Validation ladder** — the full Python/shell/manifest/diff gate from the
   cross-host review checklist, plus a fresh-init + `validate_structure.py`
   smoke in a temporary repository. Use `--skip-knowledge-map` only when the
   separately provisioned knowledge-map dependencies are unavailable, and
   say so in the release notes.
7. **Installed-artifact identity** — with `--installed-root`, every packaged
   file (`skills/`, `hooks/`, `.claude-plugin/`, `.codex-plugin/`) must be
   hash-identical between the candidate and the installed plugin, so a host
   smoke can never silently exercise a stale artifact. Without the flag the
   summary records the step as SKIPPED.

Steps 4 and 5 need nothing from the test suites, so they run before them:
a missing audit flag, a blank waiver or a missing `agy` fails in seconds,
not after the full ladder.

The gate prints (and with `--output` writes) a release-evidence summary
identifying the exact commit, semantic version, cachebuster, every check
result, host-audit status, and the intended tag — suitable for a PR comment
or release notes.

## Tagging

The summary's next steps restate the canonical sequence, filled in with the
gated commit and version:

1. Before merge: verify `claude plugin tag --dry-run` resolves
   `mycelium--vX.Y.Z`.
2. After merge, from a clean clone and after `git fetch`, tag the gated commit
   explicitly (a bare `git tag` tags whatever the local checkout is on):
   `git tag -a mycelium--vX.Y.Z -m "Mycelium X.Y.Z" <sha> && git push origin
   mycelium--vX.Y.Z`.
3. Publish the GitHub release for the tag (see
   [`maintainer-runbook.md`](maintainer-runbook.md#6-releasing)).

## Antigravity Marketplace release & Partner submission

Publishing a GitHub Release for a `mycelium--vX.Y.Z` tag (via `gh release create`)
automatically runs
[`.github/workflows/release-antigravity.yml`](../.github/workflows/release-antigravity.yml),
which checks out that tag, verifies tag/manifest version agreement, and attaches
three assets to the published GitHub Release without touching
`.claude-plugin/marketplace.json` or `.codex-plugin/plugin.json`:

- `mycelium-X.Y.Z.zip` — deterministic, portable unified Antigravity plugin
  bundle (IDE + App + CLI via `--host auto` and runtime Python 3.11+ discovery,
  square `assets/logo.png`, rich `plugin.json`, no Codex `hooks/hooks.json`,
  and every `SKILL.md` body under Antigravity's 24,000-byte limit).
- `mycelium-X.Y.Z.zip.sha256` — SHA-256 checksum for the archive.
- `antigravity-marketplace.json` — Antigravity Marketplace catalog entry with
  `source: {url, sha256}` pointing at the release `.zip`.

The gate's Antigravity bundle step builds and validates this archive before
tagging. To repeat it by hand:

```bash
python3 tools/antigravity.py bundle \
  --output /tmp/mycelium-X.Y.Z.zip \
  --url "https://github.com/arjunrajlaboratory/mycelium/releases/download/mycelium--vX.Y.Z/mycelium-X.Y.Z.zip" \
  --marketplace-out /tmp/antigravity-marketplace.json
agy plugin validate --strict /tmp/mycelium-X.Y.Z.zip
```

Once the release is live, validate the published catalog URL directly:

```bash
agy plugin validate --strict \
  "https://github.com/arjunrajlaboratory/mycelium/releases/download/mycelium--vX.Y.Z/antigravity-marketplace.json"
```

### Submitting to the official Antigravity Partner Marketplace

The generated bundle satisfies Google's Antigravity Marketplace pre-publish
checklist (`$schema`, `name`, `displayName`, `description`, `version`, square
512×512 `assets/logo.png`, 3 `suggestedPrompts`, `author`, `homepage`,
`repository`, `license`, `keywords`, `README.md`, `0755` helper scripts under
`scripts/`, and zero errors/warnings under `agy plugin validate --strict`). To
list Mycelium under `antigravity-plugins-partners`, submit the published
release bundle / repository through the official
[Antigravity Marketplace partner intake form](https://forms.gle/2EX5RFYPoJe1UgxR9).

Lessons from past releases (stale plugin caches, flaky gates, macOS CI queue
cancellations) are in [`maintainer-runbook.md`](maintainer-runbook.md#6-releasing).

## CI platform coverage

Pull requests run the required `validate` job on `ubuntu-latest` and the
platform-sensitive subset (`validate-macos`) on `macos-latest` — lifecycle
shell suites, Python compatibility tests, and the fresh-init smoke — because
BSD/GNU differences in `date`, `stat`, `sed`, `mktemp`, and shell behavior
have produced real regressions (issue #66). Two-platform CI evidence plus
the release gate constitute the release baseline recorded in
`docs/cross-host-review-checklist.md`.
