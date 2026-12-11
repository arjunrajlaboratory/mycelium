# Review Report Template & Formatting Reference

Referenced from `skills/review/SKILL.md` (Step 4). Write the review report to
`.living/outputs/reviews/YYYY-MM-DD-<scope-slug>.md` (for example
`2026-04-24-pr-127.md`, `2026-04-24-working-tree.md`, or
`2026-04-24-melanoma-focus-c7-c8.md` for a scoped review).

Validate the finished report before reporting or writing a handoff:

```bash
python3 "<plugin-root>/skills/core/scripts/validate_review_report.py" <report>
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
