---
name: codex-review
description: >
  Address Codex review comments on a pull request. Use when the user asks to
  respond to Codex, fix what Codex flagged, handle an @codex comment, or supplies
  a Codex review link. Generalize each comment into an error pattern, audit the
  whole branch for other instances, fix and test them, then draft a reply.
  Confirm before posting or re-triggering review. Do not use for a general code
  or scientific review without Codex feedback.
---

# Mycelium — Codex Review

Resolve bundled `skills/` paths relative to the Mycelium plugin root (two
directories above this `SKILL.md`). Resolve repository and `.living/` paths
relative to the user's working repository.

Handle Codex review comments on a pull request so that each review round actually
converges instead of looping. The point is in Step 3: when Codex flags one
instance of a mistake, the same mistake is usually elsewhere on the branch too.
Fixing only the flagged line invites Codex to surface the next instance on its
next pass, and you burn cycles fixing them one at a time. This skill fixes the
flagged instance **and** audits the whole branch for the same error pattern.

## Why this skill exists

Codex reviews a diff and flags concrete instances. It does not (and cannot
reliably) tell you "and here are the four other places you made the same
mistake." An LLM coding agent responding to that comment tends to fix exactly the
line cited and move on — which is locally correct but globally incomplete. The
result is a back-and-forth: round 1 flags `foo.py:40`, you fix it, round 2 flags
`bar.py:88` (same bug), and so on. Generalizing each comment into an error
pattern and sweeping the branch once collapses that loop.

## Protocol

### Step 0 — Locate the PR and establish comment scope

Resolve the pull request first:

- If the user gave a PR number or URL, use it.
- Otherwise infer it from the current branch:
  `gh pr view --json number,url,headRefName,baseRefName`. If there is no PR for
  the current branch, ask the user which PR they mean rather than guessing.

Then **auto-detect comment scope**:

- **If the user points you to a specific comment** (pastes its text, gives a
  comment URL, or describes one), target that single comment. You can fetch one
  comment by id with `gh api repos/{owner}/{repo}/pulls/comments/{comment_id}`.
- **Otherwise, fetch all open Codex comments on the PR** and handle them in one
  pass. Codex posts in more than one place, so check all three:
  - inline review comments: `gh api repos/{owner}/{repo}/pulls/{number}/comments`
  - PR-level review summaries: `gh api repos/{owner}/{repo}/pulls/{number}/reviews`
  - conversation comments: `gh api repos/{owner}/{repo}/issues/{number}/comments`

  Keep only the comments authored by Codex, and identify Codex by its **author
  login** — case-insensitively containing `codex` (the connector usually appears
  as `chatgpt-codex-connector[bot]`). Do **not** accept `.user.type == "Bot"`
  alone: other automation (Dependabot, github-actions, release bots) is also type
  `Bot`, so matching on type would pull unrelated bot comments in as "Codex
  findings" — fixing the wrong thing and, worse, becoming false evidence for the
  `@codex review` access gate in Step 5. Treat Bot type only as a secondary hint;
  if no login clearly matches Codex but there are bot comments, show the candidate
  authors to the user and confirm which (if any) is Codex rather than assuming.
  "Open" means not already resolved or already addressed: if the repo exposes
  review-thread resolution (GraphQL `reviewThreads { isResolved }`), skip resolved
  threads; otherwise skip any comment that already has a reply from you fixing it,
  and note which you skipped.

Record the PR's `{owner}/{repo}` and `{number}` — you will reuse them when
posting.

### Step 1 — Generalize each comment into an error pattern

For each Codex comment in scope, open the flagged code at its `file:line` and
read enough surrounding context to understand *why* it is wrong. Then name the
**underlying error pattern**, not just the literal line. Examples:

- "missing `None`/empty guard before indexing a lookup result"
- "exception swallowed with a bare `except: pass`"
- "hardcoded absolute path instead of a configurable one"
- "off-by-one on an inclusive range boundary"
- "mutable default argument"
- "f-string SQL / shell interpolation instead of parameterization"
- "reading a column by positional index instead of by name"

Write the pattern down (one line each). The pattern — not the line number — is
what you will hunt for in Step 3.

Also name the **input class** the comment belongs to when the flagged code
parses, classifies, or validates input: "shell commands with a line
continuation", "paths that reach the file through a symlink", "evidence that
is present but stale". Reviewers of parsers and checks tend to report the next
member of the same input class on every round; Step 3 handles the class, not
the single input.

### Step 1a — Check that the review is converging, before any edit

Before fixing anything, count this PR's Codex rounds (one per Codex review or
batch of comments on a new head commit) and group each round's comments by
error pattern and module. Stop patching and talk to the user when either holds:

- Two consecutive rounds flagged the same kind of pattern in the same module.
  The rounds are enumerating an input space one case at a time.
- A comment in this round is about a defect that the previous round's fix
  introduced.

In that case, do not add the next special case. Propose a design change
instead, such as: accept a narrower, explicitly stated input and refuse or
report everything else; require positive proof before passing rather than
passing unless a problem is found; use the real tool or parser instead of
imitating it; or make the check a warning rather than a block. Draft the
design contract into the next review request (for example "refusing unusual
input is intended") so the reviewer reports only realistic defects. In the
Mycelium source repository, this is step 8 of `$mycelium:develop`.

### Step 2 — Fix the flagged instance

Apply the smallest correct change that resolves the comment, consistent with the
surrounding code's style and conventions. Don't gold-plate; fix the cited issue.

### Step 3 — Audit the whole branch for the same pattern (the core of this skill)

For **each** error pattern from Step 1, search the entire branch — not just the
flagged file — for other instances, and fix them all now.

1. Scope the branch's own changes first against the PR's **base ref** — the
   `baseRefName` you captured in Step 0, not a hardcoded branch. A PR may target
   `develop`, `release`, or `master`, and a fresh checkout may only have the
   remote ref, so prefer the remote-tracking form: set `BASE=origin/<baseRefName>`
   (fall back to `<baseRefName>` if there is no remote), then run
   `git diff "$BASE...HEAD" --name-only` for the touched files and
   `git diff "$BASE...HEAD"` for the changes themselves. (On a local-only branch
   with no PR, diff against the repository's default branch — resolve it from
   `git remote show origin`, don't assume `main`.) The patterns Codex flags are
   usually concentrated in the code this branch added or changed.
2. Search for the pattern with `grep`/`rg`/`Glob` using a signature that matches
   the *generalized* mistake (e.g. for swallowed exceptions, search
   `except.*:\s*pass` and bare `except:`; for hardcoded paths, search for
   absolute-path string literals). Reason about each hit — do not blindly
   rewrite. Guard against false positives: a construct that looks similar but is
   actually correct in its context should be left alone (and is worth a one-line
   note).
3. If the pattern is clearly systemic (it predates the branch and appears in
   unchanged code too), fix the in-branch instances and flag the broader cleanup
   to the user as a separate follow-up rather than silently expanding the diff.
4. For each input class from Step 1, sweep the **neighbours**: list the other
   inputs of that class that reach the same code (for a line continuation:
   backslash-newline, backslash-CRLF, bare CR, inside quotes, inside a
   comment), add a positive or negative test for each, and fix what fails.
   This catches the next round's finding before Codex reports it.
5. Keep a tally per pattern: where you searched, how many other instances you
   found, and how many you fixed. You will report this in the reply so the audit
   scope is explicit.

### Step 4 — Verify

Run the project's relevant tests and linters for the files you touched (e.g.
`pytest <paths>`, the repo's lint command) and confirm the flagged fix and every
audited fix pass and don't break anything else. If the project has no test
covering the changed behavior and the change is non-trivial, say so — and, when
it makes sense, add a test (TDD) that would have caught the bug Codex flagged, so
the pattern can't silently return.

### Step 5 — Draft the reply, then post on confirmation

Draft a reply comment that summarizes, per Codex comment:

- **The targeted fix** — what you changed and why it resolves the comment.
- **The branch-wide audit** — the error pattern, what you searched, and how many
  other instances you found and fixed (or "no other instances found", which is
  itself useful signal). This is what tells Codex (and the human) that the whole
  class of mistake was handled, not just the one line.

**Gate the `@codex review` re-trigger on Codex access.** Appending `@codex
review` to a comment only does something if the user has Codex access on the
repo, so:

- If you found evidence that the Codex bot has **previously** reviewed or
  **already** commented on this PR (you have it from Step 0), the user has
  access — append `@codex review` to the reply so Codex re-reviews the branch
  automatically.
- If there is no such evidence, **do not** auto-append it. Tell the user "I can
  add `@codex review` to re-trigger Codex if you have access — want me to?" and
  let them decide.

Posting is an outward-facing action, so **show the drafted reply (and whether it
includes `@codex review`) and post only after the user confirms.** On
confirmation:

- general summary reply (where `@codex review` belongs, so Codex re-reviews the
  branch): `gh pr comment {number} --body "<reply>"`
- to reply on a specific inline thread instead:
  `gh api repos/{owner}/{repo}/pulls/{number}/comments -f body="<reply>" -F in_reply_to={comment_id}`

If the user chose draft-only, hand them the reply text and stop.

### Step 6 — Post-action hook

If the same error pattern has now shown up across more than one Codex round (or
more than one PR), log a short entry to `.living/learnings.md` per the core
Post-Action Hook Protocol (Derive `mitigation_type` by the rule in `skills/core/templates/learning-entry.md`: `structural` if a shipped test, assertion, type constraint, frozenset, or schema validation enforces it; otherwise `convention` if a `.living/conventions.md` entry covers it; otherwise `ambient-awareness`.) — e.g. "Codex has flagged swallowed exceptions on three
PRs; candidate for a lint rule / convention." Recurring patterns are exactly what
should crystallize into a convention so the mistake stops being made in the first
place. Otherwise no logging is needed.

## What this skill is NOT for

- A general analysis-aware code review with no Codex comment in play — use
  `/mycelium:review`.
- Writing new analysis code (`/mycelium:analyze`) or reports
  (`/mycelium:report`).
- Posting to GitHub without the user's confirmation — the reply is always shown
  and confirmed first.
- Force-fitting a fix when the Codex comment is wrong. Codex can be mistaken; if
  the flagged code is actually correct, say so in the reply with the reasoning
  rather than introducing a worse change to satisfy the bot.

## Cross-references inside this skill

- `../review/SKILL.md` — the general analysis-aware review skill; use it when
  there is no Codex comment to respond to.
- The mycelium core `Post-Action Hook Protocol` in `../core/SKILL.md` governs
  what to log to `.living/` when an audit surfaces a recurring pattern.
