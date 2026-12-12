# Review Report Template & Formatting Reference

Referenced from `skills/review/SKILL.md` (Step 4). Write the review report to
`.living/outputs/reviews/YYYY-MM-DD-<scope-slug>.md` (for example
`2026-04-24-pr-127.md`, `2026-04-24-working-tree.md`, or
`2026-04-24-melanoma-focus-c7-c8.md` for a scoped review).

Validate the finished report before reporting or writing a handoff:

```bash
python3 "<plugin-root>/skills/core/scripts/validate_review_report.py" <report>
```

When writing the companion `<report>.meta.json` sidecar (recommended in all
claim-ledger repos), validate and stamp `report_sha256` atomically in one step:

```bash
python3 "<plugin-root>/skills/core/scripts/validate_review_report.py" --seal-sidecar <report>
```

## Report Structure

```markdown
# Review — <scope> — YYYY-MM-DD

**Scope**: <PR / commit range / working tree / pasted diff / analysis directory>
  (scoped review: add `; focus: C7, C8; cleared: C1–C6`)
**Files reviewed**: N
**Sub-agents run**: 7 specialists in <n> sub-agents (primary paired pass: <names>;
  lighter tier: <names>, or "all on the primary model"; list any skipped and why)

## Key decisions in this analysis

- **<Decision>** — <one-line description>. <see F2 if linked, or no
  link if informational>
- ...

## Questions for the analyst

Three to five open-ended questions whose answers would change which
findings matter most (analysis goal, replicate type, downstream use,
acceptable false-positive rate, registration status, deployment
context). The diff can't answer these — only the analyst can.

- <Question>
- ...

## Findings

### Empirical claims & results
#### Major
##### F1. <short description>
`<results doc>:<line>`; table `<outputs/tables/file.csv>`
```text
<1-5 lines of results prose, verbatim>
<contradicting table rows, or a compact recomputation result>
```
**Why it matters here**: ... (say whether the conclusion's core verdict holds)
**Fix**: ...
**Claims**: <optional in claim-ledger repos: comma-separated claim IDs such as C1, C2>
**Blocking**: <optional in claim-ledger repos: yes | no>

### Statistics & causal inference
#### Major
##### F2. <short description>
`<file>:<line>`
```python
<1-5 lines verbatim>
```
**Why it matters here**: ...
**Fix**: ...

#### Minor
##### F3. ...

### Data pipeline & leakage
... (Major / Minor under each category)

### Bioinformatics
...

### LLM coding antipatterns
...

### Documentation & schema fidelity
...

### Code quality
...

## What was checked but is fine
- **Empirical claims & results**: <one sentence, or the self-skip line>
- **Statistics & causal inference**: <one sentence>
- ...

## Finding tally

| Category | Major | Minor | Total |
| --- | ---: | ---: | ---: |
| Empirical claims & results | N | N | N |
| Statistics & causal inference | N | N | N |
| Data pipeline & leakage | N | N | N |
| Bioinformatics | N | N | N |
| LLM coding antipatterns | N | N | N |
| Documentation & schema fidelity | N | N | N |
| Code quality | N | N | N |
| **Total** | **N** | **N** | **N** |

## Notes
- Cross-cutting observations: compound findings sharing one remediation
  path, "did this code ever run" questions, etc.
```

Print the path of the written file at the end. In chat, surface the
validator-confirmed count of Major findings per category and the
"Key decisions" list so the user sees the shape of the report without opening
the file.

## Companion Structured Sidecar (`<report>.meta.json`)

For repos with `.living/claims.json`, emit `<report-stem>.meta.json` next to
`<report>.md` and seal it with `validate_review_report.py --seal-sidecar <report>`.
When present, `claim_ledger.py ingest-review` reads trust metadata strictly from
this exact JSON grammar (failing closed if `report_sha256` is stale or any field
is invalid, never silently falling back to Markdown prose parsing):

```json
{
  "schema_version": "mycelium-review-meta/0.1",
  "report_sha256": null,
  "snapshot": "sha256:<64-hex-digest-from-plan-review-or-null>",
  "scope": {
    "kind": "whole_repo | whole_analysis | scoped | diff",
    "analysis": "my_analysis",
    "focus_claims": ["C9"],
    "cleared_claims": ["C1", "C2"],
    "focus_paths": []
  },
  "dispatch": {
    "mode": "subagents | inline | fallback_unavailable | fallback_thread_limit",
    "specialists_run": 7,
    "subagents_used": 5,
    "self_skipped": [],
    "skipped_specialists": []
  },
  "findings": [
    {
      "id": "F1",
      "category": "Documentation & schema fidelity",
      "severity": "major",
      "claims": ["C9"],
      "blocking": true,
      "boundary": false
    }
  ]
}
```

Rules enforced by `review_report_meta.py`:
- `scope.kind`: `"whole_repo"` requires `analysis: null` and empty focus/cleared
  lists; `"whole_analysis"` requires a non-empty `analysis` matching
  `claims.json`'s `analysis` and empty focus/cleared lists; `"scoped"` names
  `analysis` (when `claims.json` sets one) plus at least one entry in
  `focus_claims` or repo-relative `focus_paths` (and optional `cleared_claims`,
  disjoint from `focus_claims`). `ingest-review` enforces sidecar scope on both
  claim clearance (`--clear`) and independent review coverage.
- `dispatch.mode`: `"subagents"` requires `subagents_used >= 1` (`subagents_used`
  may exceed `specialists_run` when `results-and-claims` splits into Half A and
  Half B); `"inline"` and `"fallback_unavailable"` require `subagents_used == 0`;
  `specialists_run` counts only executed specialists, **excluding** `self_skipped`
  and `skipped_specialists` (`specialists_run + len(self_skipped) + len(skipped_specialists) <= 7`,
  so set `specialists_run: 6` when `bioinformatics` self-skips as `no_biology`);
  `"self_skipped"` allows only `{"specialist": "bioinformatics", "reason": "no_biology"}`
  and `{"specialist": "results-and-claims", "reason": "no_empirical"}` (when that
  category has 0 findings).
- `report_sha256`: leave `null` before sealing. `--seal-sidecar` refuses to
  silently re-stamp a sidecar already sealed for a different report digest —
  verify sidecar metadata after editing `<report>.md` and reset `report_sha256`
  to `null` before re-sealing.
- `findings`: exact 1-to-1 match in top-to-bottom order (`F1..Fk`) with the
  Markdown report's finding IDs, categories, and lowercase severities
  (`"major"` | `"minor"`). `blocking` is `true`, `false`, or `null` (default by
  severity). `--seal-sidecar` stamps `report_sha256` only after both Markdown
  and sidecar validation pass.
