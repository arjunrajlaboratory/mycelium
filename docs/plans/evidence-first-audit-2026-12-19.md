# Empirical Lineage & Shell-Parser Audit (2026-12-19)

**Scope:** Read-only replay and quantitative audit across 14 real scientific
repositories (325 committed `.living/log/data-lineage/*.json` manifests: 131
across 4 DVC repositories and 194 across 10 non-workflow repositories; 127 v2
observer-era manifests; 96 recent manifests from the final 5 days). Repository
names and local paths are omitted.

This audit answers the two empirical questions raised before undertaking the
larger architecture change in [evidence-first-lineage.md](evidence-first-lineage.md):

1. **Why did historical `LINEAGE GAP` warnings survive the existing
   reconciliation in `extract_data_lineage.format_lineage_gap_from_stream()`?**
2. **How often does the shell + static AST parser (`extract_data_lineage_event.py`)
   supply unique, necessary provenance facts beyond structured workflow records
   (DVC/Snakemake) and direct `io_observer` observations?**

---

## 1. Why `LINEAGE GAP` warnings survived existing reconciliation

`format_lineage_gap_from_stream()` already reconciles `script-unreadable` skips
when a clean `no-known-overlap` observation made zero writes, or when a clean
`no-known-overlap`/`overlap` observation wrote only bookkeeping files plus
`matches-run` declared outputs.

Across all 325 manifests, **343** skip records were evaluated against current
`main` (`fc870a4`):

| Slice | Manifests | Total skips | Reconciled out | Surviving | Reconcile rate |
| --- | ---: | ---: | ---: | ---: | ---: |
| All real repos | 325 | 343 | 17 | 326 | 5.0% |
| v2 observer-era manifests | 127 | 310 | 17 | 293 | 5.5% |
| Recent (last 5 days, DVC repos) | 96 | 167 | 16 | 151 | 9.6% |
| Post-PR-#289 (last 2 days, DVC repos) | 18 | 94 | 16 | 78 | 17.0% |
| Final day (0.13.0-era, DVC repos) | 9 | 59 | 15 | 44 | 25.4% |

### Quantitative breakdown of surviving skips

| Rejection gate in `_is_clean_covered_script_unreadable` | All (n=326) | Post-PR-#289 (n=78) | Final day (n=44) |
| --- | ---: | ---: | ---: |
| `uncovered_non_bookkeeping_write` | 86 (26%) | 34 (44%) | 24 (55%) |
| `overlap_zero_writes` | 44 (13%) | 12 (15%) | 7 (16%) |
| `declared_output_digest_stale_or_changed` | 22 (7%) | 9 (12%) | 7 (16%) |
| `obs_conflict_or_invalid` | 20 (6%) | 16 (21%) | 1 (2%) |
| `obs_outcome:unknown` (pre-PR-#289) | 38 (12%) | 0 | 0 |
| `no_obs_id_or_host_sid` (v1 pre-observer) | 33 (10%) | 0 | 0 |
| `skip_reason:extractor-failed` | 25 (8%) | 0 | 0 |
| `obs_unwatched_disqualifying:symlink` | 21 (6%) | 0 | 0 |
| `obs_outcome:failure` | 15 (5%) | 2 (3%) | 1 (2%) |
| `obs_changes_deleted` | 10 (3%) | 2 (3%) | 1 (2%) |
| `obs_write_unhashed` | 6 (2%) | 3 (4%) | 3 (7%) |
| `overlap_only_bookkeeping_writes` | 3 (1%) | 0 | 0 |
| `obs_changes_capped` / `pre-walk-timeout` / `no_declared_steps` | 3 (1%) | 0 | 0 |

### What actually caused the recent surviving warnings

1. **Command shape — 100% (151/151) of recent surviving skips had
   `skip_detail = "unresolved-variable: <v>"`.**
   Inspecting the sanitized observation commands on the post-PR-#289 slice shows
   **77% (60/78)** — and **82% (36/44)** on the final day — started with the
   same multi-variable shell preamble (`P=$(cat .mycelium/plugin-root); S="$P/...";
   A=...; export PATH=...; ...`) followed by bundled helper calls and/or inline
   file edits (`cat > script.py`, `sed -i`, raw downloads, registry updates).
   Because `export PATH=...` voided earlier shell bindings, every subsequent
   variable-referenced Python invocation became `script-unreadable`.
2. **Why `uncovered_non_bookkeeping_write` dominated (44–55%):**
   The bundled commands modified files outside DVC `outs:` and outside
   `declared_note._bookkeeping()`:
   - Project registries and docs (`README.md`, `analysis/ANALYSIS_MANIFEST.md`,
     `data/DATA_MANIFEST.md`, `todo/TODO_REGISTRY.md`, `todo/*.md`) updated by
     bookkeeping steps in the same wrapper.
   - Code and config edits (`scripts/*.py`, `PLAN.md`, `data_contract.json`)
     written inline via `cat <<'PY'` / `sed -i`.
   - Raw downloaded inputs (`data/raw/**`, `*.partial`, `*.receipt`).
3. **Why `obs_conflict_or_invalid` appeared (16 post-PR-#289, 1 final day):**
   Two causes: (a) a historical redaction-format difference in `bash_cmd`
   between embedded manifest observations and `.mycelium/io/obs/*.ndjson`, and
   (b) a yielded Codex call writing both a `call-unresolved` (`unavailable`)
   record and a later `own-interval-expired` (`unavailable`) record under the
   same `observation_id`. Both records were already `unavailable`, so no clean
   observation was hidden.
4. **Why `overlap_zero_writes` appeared (15–16%):**
   Parallel tool calls (and pre-PR-#289 stale background intervals) overlapped a
   zero-write helper/inspection call; `_is_clean_covered_script_unreadable`
   conservatively refuses to reconcile `overlap` with zero writes.
5. **Why `declared_output_digest_stale_or_changed` appeared (12–16%):**
   Earlier iterations of a DVC stage wrote declared output paths whose SHA-256
   digests were later overwritten by a subsequent `dvc repro` run, so replay
   against the final `declared-steps/` snapshot sees superseded digests.

---

## 2. How much unique information does the shell/AST parser still supply?

Measuring all recorded `actions` and `data_commands` across all 325 manifests,
split by workflow mode:

| Metric | DVC repos (all, 131 manifests) | DVC repos (recent 5d, 4 repos) | Non-workflow repos (194 manifests) |
| --- | ---: | ---: | ---: |
| Actions recorded | 1,104 | 273 | 1,974 |
| Action outputs total | 205 | 46 | 402 |
| — Covered by DVC declared outputs | 39 (19%) | 0 | 0 |
| — Covered by clean `io_observer` | 16 (8%) | 16 (35%) | 0 (v1) |
| — Unique to shell/AST parser | 150 (73%)* | 30 (65%)* | 402 (100% v1; **1** in 35 v2 manifests) |
| — Unique **scientific** outputs (excl. `dvc.yaml`/`reviewed.json` & any-obs) | — | **0 / 46 (0%)** | **1** in v2 manifests |
| Action inputs total | 599 | 53 | 827 |
| — Already in DVC declared inputs | 109 (18%) | 22 (42%) | 0 |
| — Unique to shell/AST parser | 490 (82%) | 31 (58%) | 827 (100%) |
| Script attributions total | 521 | 83 | 603 |
| — Already declared DVC dep scripts | 31 (6%) | 8 (10%) | 0 |
| — Unique to shell/AST parser | 490 (94%) | 75 (90%; 51 `run.sh`/`render.sh` wrappers, 23 aux scripts) | 603 (100%) |
| `data_commands` total | 6,950 | — | 769 |
| — `mentions_only` (0 proven inputs/outputs) | 6,948 (99.97%) | — | 768 (99.87%) |

\*Note: In the recent 5-day DVC slice, once non-clean `io_observer` observations
(`overlap`, etc.) and DVC declared outputs are excluded, only **5** action
outputs were uniquely discovered by the shell parser — all 5 were `dvc.yaml`
(3×) or `reviewed.json` (2×) during `unavailable` observations, and **0** were
scientific result tables or figures.

### Takeaways for architecture decisions

1. **On DVC/Snakemake repositories, the 15.7k-line shell/AST parser currently
   contributes 0% unique scientific output provenance.** Its remaining real
   roles on workflow repositories are:
   - `PostToolUse` work-cycle classification (`--check-execution`),
   - recording thin `run.sh`/`render.sh` wrapper invocations, and
   - capturing *reads* (`inputs`) of undeclared exploratory/audit scripts (since
     `io_observer` never observes reads).
2. **On non-workflow (`tool: none`) repositories, `io_observer` already covers
   nearly all v2 outputs (only 1 shell-unique output across 35 v2 manifests),
   but the shell/AST parser still supplies 100% of read (`inputs`) edges and
   100% of `script` / `script_sha256` attribution.** We therefore cannot remove
   the shell fallback for non-workflow repositories.
3. **`data_commands` is 99.96% `mentions_only` (7,716 / 7,719)** — only 3
   commands across 325 manifests had shell-proven redirection outputs.

---

## 3. Benchmark of `bash_note_hashes()` latency and journal footprint

Measured across 25 repeated runs on three active repositories (each having 5
reflection files under `.living/`):

| Repository profile | Reflection files | Median | p95 | `note_hashes` JSON | Existing `calls.ndjson` avg line |
| --- | ---: | ---: | ---: | ---: | ---: |
| Active DVC repo A | 5 | 0.23 ms | 0.32 ms | 516 B | 328 B (2,405 lines) |
| Active DVC repo B | 5 | 0.37 ms | 0.67 ms | 523 B | 327 B (2,507 lines) |
| Active DVC repo C | 5 | 0.21 ms | 0.26 ms | 531 B | 279 B (390 lines) |

Hashing `.living/` reflection files is fast (< 0.7 ms p95), but embedding the
full `note_hashes` dictionary inline on every `pre` line of `calls.ndjson`
roughly **2.6×** inflates every foreground Bash journal entry. Storing the
per-call note snapshot in a disposable sidecar under `.mycelium/io/notes/` keeps
`calls.ndjson` size unchanged while preserving exact per-file hash comparison.

---

## 4. Recommended immediate scope (before any larger rewrite)

1. **Ship the immediate correctness fixes** for bundled work+note calls
   (reject all overlaps including same-session, move `note_hashes` out of
   `calls.ndjson` into a disposable per-call sidecar, allow empty initial
   `.living/`, and document the snapshot ordering boundary honestly without
   adding brittle shell-grammar special cases).
2. **Ship a standardized, cryptographically verified helper launcher**
   (`python3 .mycelium/helper.py <helper> [args...]`) backed by a bundled
   dispatcher (`skills/core/scripts/mycelium_helper.py`). Because the launcher
   uses a literal path with zero shell variables (`$P`/`$S`), shell preambles
   like `export PATH=...` cannot void it — eliminating the #1 source of live
   `script-unreadable` warnings by construction.
3. **Re-measure live sessions after (1) and (2)** before deciding whether
   Phases 2–4 of [evidence-first-lineage.md](evidence-first-lineage.md) justify
   their implementation cost.
