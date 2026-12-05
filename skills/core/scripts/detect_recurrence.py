#!/usr/bin/env python3
"""Scan .living/learnings.md for near-duplicate entries and output a recurrence report.

This module uses ``from __future__ import annotations`` (PEP 563) so PEP 604
union syntax (``str | None``) in type hints works on Python 3.9+ at parse time.

Usage:
    detect_recurrence.py --living-dir PATH [--threshold 0.5] [--report-out FILE]
                         [--include-git-signals]

Computes near-duplicate clusters using:
  - Tag overlap (Jaccard similarity on tag sets)
  - Body keyword overlap (TF-IDF cosine similarity — stdlib only, no sklearn)

Outputs flagged clusters with suggested promotion actions.

Exit codes:
    0   report generated (zero or more clusters found)
    2   bad arguments
    3   .living/learnings.md not found
"""

from __future__ import annotations

import argparse
import math
import re
import subprocess
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

# ---------------------------------------------------------------------------
# Import shared parsing helpers from sibling generate_index module
# ---------------------------------------------------------------------------
_SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(_SCRIPT_DIR))

import generate_index as gi  # noqa: E402
import markdown_fences as fences  # noqa: E402

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
_MITIGATION_LINE_RE = re.compile(
    r"^[\s>]*(?:[-*]\s+)?\*?\*?mitigation_type\*?\*?\s*:\s*(.+?)\s*$", re.IGNORECASE
)
_TAGS_BULLET_LINE_RE = re.compile(
    r"^\s*[-*]\s+\*?\*?Tags\*?\*?\s*:\s*(.+?)\s*$", re.IGNORECASE
)
_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_MD_STRIP_RE = re.compile(r"\*+|`+|_{1,2}|#+")
_TOKEN_RE = re.compile(r"[a-z][a-z0-9\-]{2,}")
_STOPWORDS = frozenset(
    [
        "a",
        "an",
        "the",
        "and",
        "or",
        "but",
        "in",
        "on",
        "at",
        "to",
        "for",
        "of",
        "with",
        "from",
        "by",
        "as",
        "is",
        "are",
        "was",
        "were",
        "be",
        "been",
        "being",
        "have",
        "has",
        "had",
        "do",
        "does",
        "did",
        "will",
        "would",
        "could",
        "should",
        "may",
        "might",
        "shall",
        "can",
        "that",
        "this",
        "it",
        "its",
        "they",
        "their",
        "there",
        "we",
        "our",
        "you",
        "not",
        "no",
        "if",
        "so",
        "when",
        "then",
        "also",
        "each",
        "all",
        "any",
        "into",
        "which",
        "what",
        "how",
        "why",
        "where",
        "who",
    ]
)


# ---------------------------------------------------------------------------
# Entry parsing (extends generate_index.collect_entries with mitigation_type)
# ---------------------------------------------------------------------------


def _slice_entry_text(path: Path, header_prefix: str, header_line_no: int) -> str:
    """Return the entry block starting at header_line_no up to next header or EOF."""
    lines: list[str] = []
    with path.open(encoding="utf-8", errors="replace") as fh:
        # Track fences from the top of the file: a heading inside a fenced
        # example belongs to the entry rather than ending it.
        for n, (raw, fenced) in enumerate(fences.mark_fenced(fh), start=1):
            if n < header_line_no:
                continue
            if n > header_line_no and not fenced:
                if raw.startswith(header_prefix) or (
                    header_prefix == "## " and raw.startswith("### ")
                ):
                    break
            lines.append(raw.rstrip("\n"))
    while lines and lines[-1].strip() == "":
        lines.pop()
    return "\n".join(lines)


def normalize_mitigation_type(raw: str) -> str:
    """Normalize a mitigation_type string including common typo variants."""
    val = (raw or "").strip().strip("*`\"'").lower()
    if not val:
        return "unknown"
    if val in {"structural", "convention", "ambient-awareness"}:
        return val
    if val.startswith("ambient"):
        return "ambient-awareness"
    if val in {"struct", "structual"}:
        return "structural"
    if val in {"conv", "checklist"}:
        return "convention"
    return val


def _extract_mitigation_type(text: str) -> str:
    """Parse the mitigation_type value from an entry body. Returns 'unknown' if absent.

    The field line is chosen exactly as validate_structure chooses it: the
    first line a reader sees (outside fences and comments) that is not an
    indented code example. Only the value handling differs: this reader maps
    common typos to a type, the validator does not.
    """
    if "mitigation_type" not in text.lower():
        return "unknown"
    for _, line, indent in fences.visible_lines(text.splitlines()):
        if indent >= 4:
            continue
        m = _MITIGATION_LINE_RE.match(line)
        if m:
            return normalize_mitigation_type(m.group(1))
    return "unknown"


def _collect_with_fallback(path: Path) -> list[dict]:
    """Collect learning entries from both ### (canonical) and ## (legacy) headers.

    The canonical template uses ``### [YYYY-MM-DD]``.  Pre-feature entries
    written before the mitigation_type PR used ``## [YYYY-MM-DD]``.
    ``generate_index.collect_entries`` only matches one prefix per call, so
    we call it twice and merge, deduplicating by ``line_no``.

    Legacy ``##`` headers that are NOT date-bearing (e.g. ``## Knowledge Summary``,
    ``## Stand-alone entries``) are filtered out by requiring the title to start
    with a ``[YYYY-`` date bracket after stripping the prefix.
    """
    _DATE_BRACKET_RE = re.compile(r"^\[?\d{4}-\d{2}-\d{2}\]?")

    canonical = gi.collect_entries(path, "learnings", "L")

    # Legacy scan: re-open file and collect ## [YYYY-MM-DD] headers manually
    legacy: list[dict] = []
    canonical_lines = {e["line_no"] for e in canonical}
    with path.open(encoding="utf-8", errors="replace") as fh:
        for line_no, (raw, fenced) in enumerate(fences.mark_fenced(fh), start=1):
            line = raw.rstrip()
            if fenced or not line.startswith("## "):
                continue  # Fenced headings are examples, not entries
            title_part = line[3:].strip()
            if not _DATE_BRACKET_RE.match(title_part):
                continue  # Skip non-date ## headers (section titles, etc.)
            if line_no in canonical_lines:
                continue  # Already captured by canonical scan
            import generate_index as _gi_local

            date, clean_title = _gi_local.split_entry_date_and_title(title_part)
            entry: dict = {
                "id": f"L-legacy-{line_no}",
                "title": clean_title or title_part,
                "date": date,
                "tags": [],
                "line_no": line_no,
            }
            legacy.append(entry)

    # Re-number IDs to avoid collisions: canonical keeps L-1…L-N,
    # legacy keeps L-legacy-<lineno> (clearly marked)
    merged = canonical + legacy
    # Sort by line_no so downstream slicing works correctly
    merged.sort(key=lambda e: e["line_no"])
    return merged


def _slice_from_lines(
    fenced_lines: list[tuple[str, bool]],
    header_prefix: str,
    header_line_no: int,
    next_line_no: int | None = None,
) -> str:
    """Slice an entry block from pre-read ``(line_text, fenced)`` tuples."""
    lines: list[str] = []
    n_total = len(fenced_lines)
    start_idx = max(0, header_line_no - 1)
    for idx in range(start_idx, n_total):
        line_text, fenced = fenced_lines[idx]
        line_no = idx + 1
        if next_line_no is not None and line_no >= next_line_no:
            break
        if line_no > header_line_no and not fenced:
            if line_text.startswith(header_prefix) or (
                header_prefix == "## " and line_text.startswith("### ")
            ):
                break
        lines.append(line_text)
    while lines and lines[-1].strip() == "":
        lines.pop()
    return "\n".join(lines)


def collect_learning_records(path: Path) -> list[dict]:
    """Parse learnings.md into enriched records including mitigation_type and body text.

    Extends generate_index.collect_entries by also capturing:
    - ``mitigation_type``: value from **mitigation_type**: field, or "unknown"
    - ``body``: full raw entry text (for TF-IDF)

    Handles both ``### [YYYY-MM-DD]`` (canonical) and ``## [YYYY-MM-DD]``
    (legacy pre-feature format) via ``_collect_with_fallback``.
    """
    base = _collect_with_fallback(path)
    if not base:
        return []
    with path.open(encoding="utf-8", errors="replace") as fh:
        fenced_lines = [
            (raw.rstrip("\n"), fenced) for raw, fenced in fences.mark_fenced(fh)
        ]
    records = []
    for idx, e in enumerate(base):
        # Determine header prefix based on which scan found this entry
        header_prefix = "## " if str(e["id"]).startswith("L-legacy-") else "### "
        next_line_no = base[idx + 1]["line_no"] if idx + 1 < len(base) else None
        body = _slice_from_lines(fenced_lines, header_prefix, e["line_no"], next_line_no)
        tags = list(e.get("tags") or [])
        if not tags:
            for _, ln, indent in fences.visible_lines(body.splitlines()):
                if indent >= 4:
                    continue
                tm = _TAGS_BULLET_LINE_RE.match(ln)
                if tm:
                    raw_t = tm.group(1).strip()
                    if raw_t.startswith("[") and raw_t.endswith("]"):
                        raw_t = raw_t[1:-1].strip()
                    tags = [t.strip() for t in raw_t.split(",") if t.strip()]
                    break
        mitigation_type = _extract_mitigation_type(body)
        records.append(
            {
                **e,
                "tags": tags,
                "mitigation_type": mitigation_type,
                "body": body,
            }
        )
    return records


# ---------------------------------------------------------------------------
# TF-IDF cosine similarity (stdlib only)
# ---------------------------------------------------------------------------


def _tokenize(text: str) -> list[str]:
    """Lowercase, strip markdown formatting, split into word tokens."""
    # Strip HTML comments and markdown bold/italic markers
    text = _COMMENT_RE.sub(" ", text)
    text = _MD_STRIP_RE.sub(" ", text)
    # Keep only word characters of length >= 3
    return [t for t in _TOKEN_RE.findall(text.lower()) if t not in _STOPWORDS]


def _build_tfidf(records: list[dict]) -> list[dict]:
    """Add a ``tfidf`` field (Counter of term→tf_idf_weight) to each record."""
    n_docs = len(records)
    if n_docs == 0:
        return records

    # Term frequency per document
    tf_per_doc: list[Counter] = []
    for r in records:
        tokens = _tokenize(r["body"])
        tf_per_doc.append(Counter(tokens))

    # Document frequency
    df: Counter = Counter()
    for tf in tf_per_doc:
        for term in tf:
            df[term] += 1

    # IDF (smoothed: log((1+N)/(1+df)) + 1)
    idf: dict[str, float] = {}
    for term, freq in df.items():
        idf[term] = math.log((1 + n_docs) / (1 + freq)) + 1.0

    # TF-IDF vectors (raw counts × idf; cache L2 norm for fast exact cosine)
    for i, r in enumerate(records):
        tf = tf_per_doc[i]
        vec: dict[str, float] = {term: count * idf[term] for term, count in tf.items()}
        r["tfidf"] = vec
        r["_tfidf_norm"] = math.sqrt(sum(v * v for v in vec.values()))

    return records


def _cosine(
    vec_a: dict[str, float],
    vec_b: dict[str, float],
    norm_a: float | None = None,
    norm_b: float | None = None,
) -> float:
    """Cosine similarity between two sparse TF-IDF vectors."""
    if not vec_a or not vec_b:
        return 0.0
    if len(vec_a) > len(vec_b):
        vec_a, vec_b = vec_b, vec_a
        norm_a, norm_b = norm_b, norm_a
    dot = sum(w_a * vec_b[term] for term, w_a in vec_a.items() if term in vec_b)
    if dot == 0.0:
        return 0.0
    if norm_a is None:
        norm_a = math.sqrt(sum(v * v for v in vec_a.values()))
    if norm_b is None:
        norm_b = math.sqrt(sum(v * v for v in vec_b.values()))
    if norm_a == 0 or norm_b == 0:
        return 0.0
    return dot / (norm_a * norm_b)


# ---------------------------------------------------------------------------
# Jaccard tag similarity
# ---------------------------------------------------------------------------


def _jaccard_sets(set_a: frozenset[str] | set[str], set_b: frozenset[str] | set[str]) -> float:
    """Jaccard similarity between two pre-lowercased tag sets."""
    if not set_a and not set_b:
        return 0.0
    intersection = len(set_a & set_b)
    if intersection == 0:
        return 0.0
    union = len(set_a) + len(set_b) - intersection
    return intersection / union if union else 0.0


def _jaccard(tags_a: list[str], tags_b: list[str]) -> float:
    """Jaccard similarity between two tag sets. Returns 0.0 if both empty."""
    set_a = {t.lower() for t in tags_a}
    set_b = {t.lower() for t in tags_b}
    return _jaccard_sets(set_a, set_b)


# ---------------------------------------------------------------------------
# Combined similarity
# ---------------------------------------------------------------------------


def _combined_sim(
    a: dict, b: dict, tag_weight: float = 0.5, term_weight: float = 0.5
) -> tuple[float, float, float]:
    """Return (combined, tag_sim, term_sim)."""
    tag_sim = _jaccard(a["tags"], b["tags"])
    term_sim = _cosine(
        a.get("tfidf", {}),
        b.get("tfidf", {}),
        norm_a=a.get("_tfidf_norm"),
        norm_b=b.get("_tfidf_norm"),
    )
    combined = tag_weight * tag_sim + term_weight * term_sim
    return combined, tag_sim, term_sim


# ---------------------------------------------------------------------------
# Cluster construction (union-find over threshold pairs)
# ---------------------------------------------------------------------------


def _unified_allpairs_candidates(
    records: list[dict],
    tag_sets: list[frozenset[str]],
    norms: list[float],
    threshold: float,
) -> set[tuple[int, int]]:
    """Exact unified tag+term AllPairs candidate filter when tag postings are dense."""
    sqrt_half = math.sqrt(0.5)
    vecs: list[dict[tuple[int, str], float]] = []
    df: dict[tuple[int, str], int] = defaultdict(int)
    for i, r in enumerate(records):
        v: dict[tuple[int, str], float] = {}
        ts = tag_sets[i]
        if ts:
            tw = math.sqrt(0.5 / len(ts))
            for t in ts:
                k = (0, t)
                v[k] = tw
                df[k] += 1
        ni = norms[i]
        if ni > 0.0:
            scale = sqrt_half / ni
            for term, w in r.get("tfidf", {}).items():
                k = (1, term)
                v[k] = w * scale
                df[k] += 1
        vecs.append(v)

    tau_sq = max(0.0, threshold - 1e-9) ** 2
    rare_postings: dict[tuple[int, str], list[int]] = defaultdict(list)
    for j, v in enumerate(vecs):
        if not v:
            continue
        ordered = sorted(v.keys(), key=lambda k: -df[k])
        s_sq = 0.0
        in_prefix = True
        for k in ordered:
            if in_prefix:
                w = v[k]
                if s_sq + w * w < tau_sq:
                    s_sq += w * w
                    continue
                in_prefix = False
            rare_postings[k].append(j)

    candidates: set[tuple[int, int]] = set()
    for i, v in enumerate(vecs):
        if not v:
            continue
        seen_j: set[int] = set()
        for k in v:
            for j in rare_postings.get(k, ()):
                if i != j and j not in seen_j:
                    seen_j.add(j)
                    candidates.add((i, j) if i < j else (j, i))
    return candidates


def _candidate_pairs(
    records: list[dict],
    tag_sets: list[frozenset[str]],
    norms: list[float],
    threshold: float,
) -> set[tuple[int, int]]:
    """Return exact candidate index pairs ``(i, j)`` with ``i < j`` that can reach ``threshold``.

    Uses an inverted index over lowercase tags plus an exact Cauchy-Schwarz
    prefix filter (AllPairs) over TF-IDF terms when ``threshold > 0.0``:
      - Any pair sharing >= 1 tag is included via ``tag_postings`` (unless tag
        postings are very dense, in which case ``_unified_allpairs_candidates``
        also prefix-filters frequent tags cleanly).
      - Any pair sharing 0 tags has ``combined = 0.5 * term_sim``, so it can only
        reach ``threshold`` if ``term_sim >= 2 * threshold``. When ``2 * threshold <= 1``,
        omitting each document's most-frequent terms whose squared unit norm sums to
        ``< (2 * threshold - 1e-9)^2`` cannot miss any pair with ``term_sim >= 2 * threshold``.
      - When ``2 * threshold > 1.0`` (``threshold > 0.5``), no tag-disjoint pair can
        reach ``threshold`` because ``0.5 * 1.0 = 0.5 < threshold``.
    """
    candidates: set[tuple[int, int]] = set()
    tag_postings: dict[str, list[int]] = defaultdict(list)
    for i, ts in enumerate(tag_sets):
        for t in ts:
            tag_postings[t].append(i)

    total_tag_pairs = sum(len(p) * (len(p) - 1) // 2 for p in tag_postings.values())
    if total_tag_pairs > 50000:
        return _unified_allpairs_candidates(records, tag_sets, norms, threshold)

    for plist in tag_postings.values():
        m = len(plist)
        for a in range(m):
            ia = plist[a]
            for b in range(a + 1, m):
                candidates.add((ia, plist[b]))

    tau = 2.0 * threshold
    if tau <= 1.0 + 1e-9:
        df: dict[str, int] = defaultdict(int)
        for r in records:
            for term in r.get("tfidf", {}):
                df[term] += 1

        effective_tau = min(1.0, tau)
        tau_sq = max(0.0, effective_tau - 1e-9) ** 2
        rare_postings: dict[str, list[int]] = defaultdict(list)
        for j, r in enumerate(records):
            nj = norms[j]
            if nj == 0.0:
                continue
            vec = r.get("tfidf", {})
            if not vec:
                continue
            ordered = sorted(vec.keys(), key=lambda t: -df[t])
            s_sq = 0.0
            inv_norm_sq = 1.0 / (nj * nj)
            in_prefix = True
            for term in ordered:
                if in_prefix:
                    w = vec[term]
                    add_sq = (w * w) * inv_norm_sq
                    if s_sq + add_sq < tau_sq:
                        s_sq += add_sq
                        continue
                    in_prefix = False
                rare_postings[term].append(j)

        for i, r in enumerate(records):
            if norms[i] == 0.0:
                continue
            vec = r.get("tfidf", {})
            if not vec:
                continue
            seen_j: set[int] = set()
            for term in vec:
                for j in rare_postings.get(term, ()):
                    if i != j and j not in seen_j:
                        seen_j.add(j)
                        candidates.add((i, j) if i < j else (j, i))

    return candidates


def _union_find_cluster(
    records: list[dict],
    threshold: float,
    cohesion_threshold: float = 0.4,
) -> list[tuple[list[tuple[dict, float, float, float]], float]]:
    """Group records into near-duplicate clusters using union-find.

    Returns a list of ``(cluster, avg_pairwise_sim)`` tuples where each
    cluster is a list of ``(record, combined_sim, tag_sim, term_sim)`` tuples
    relative to the cluster representative (entry with lowest index).

    Only clusters with 2+ members AND avg pairwise similarity >=
    ``cohesion_threshold`` are returned.  Chained weak-link clusters (A–B
    and B–C similar but A–C unrelated) are dropped to avoid misleading output.
    """
    n = len(records)
    parent = list(range(n))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(x: int, y: int) -> None:
        parent[find(x)] = find(y)

    tag_sets = [frozenset(t.lower() for t in r["tags"]) for r in records]
    norms = [
        r["_tfidf_norm"]
        if "_tfidf_norm" in r
        else math.sqrt(sum(v * v for v in r.get("tfidf", {}).values()))
        for r in records
    ]
    tfidfs = [r.get("tfidf", {}) for r in records]

    def _pair_sim(i: int, j: int) -> tuple[float, float, float]:
        tag_sim = _jaccard_sets(tag_sets[i], tag_sets[j])
        term_sim = _cosine(tfidfs[i], tfidfs[j], norms[i], norms[j])
        return 0.5 * tag_sim + 0.5 * term_sim, tag_sim, term_sim

    # Similarity matrix (sparse — only pairs exceeding threshold)
    sim_store: dict[tuple[int, int], tuple[float, float, float]] = {}
    if threshold <= 0.0:
        for i in range(n):
            for j in range(i + 1, n):
                combined, tag_sim, term_sim = _pair_sim(i, j)
                if combined >= threshold:
                    union(i, j)
                    sim_store[(i, j)] = (combined, tag_sim, term_sim)
    else:
        for i, j in _candidate_pairs(records, tag_sets, norms, threshold):
            combined, tag_sim, term_sim = _pair_sim(i, j)
            if combined >= threshold:
                union(i, j)
                sim_store[(i, j)] = (combined, tag_sim, term_sim)

    # Group by root
    groups: dict[int, list[int]] = defaultdict(list)
    for i in range(n):
        groups[find(i)].append(i)

    clusters = []
    for members in groups.values():
        if len(members) < 2:
            continue
        # Build cluster with similarity to representative (first member)
        rep = members[0]
        cluster: list[tuple[dict, float, float, float]] = []
        for idx in members:
            if idx == rep:
                cluster.append((records[idx], 1.0, 1.0, 1.0))
            else:
                key = (min(rep, idx), max(rep, idx))
                sims = sim_store.get(key)
                if sims is None:
                    # Compute on-demand if union merged via intermediary
                    sims = _pair_sim(rep, idx)
                cluster.append((records[idx], sims[0], sims[1], sims[2]))
        # Cohesion check: discard chain-linked clusters
        total = 0.0
        count = 0
        for a_i in range(len(members)):
            ia = members[a_i]
            for b_i in range(a_i + 1, len(members)):
                ib = members[b_i]
                key = (ia, ib) if ia < ib else (ib, ia)
                sims = sim_store.get(key)
                if sims is None:
                    sims = _pair_sim(ia, ib)
                total += sims[0]
                count += 1
        avg_cohesion = total / count if count else 1.0
        if avg_cohesion >= cohesion_threshold:
            clusters.append((cluster, avg_cohesion))

    return clusters


# ---------------------------------------------------------------------------
# Cluster cohesion validation
# ---------------------------------------------------------------------------


def cluster_max_pairwise_sim(members: list[dict]) -> float:
    """Compute maximum combined similarity across all unordered pairs in ``members``."""
    if len(members) < 2:
        return 0.0
    best = 0.0
    for i in range(len(members)):
        for j in range(i + 1, len(members)):
            combined, _, _ = _combined_sim(members[i], members[j])
            if combined > best:
                best = combined
    return best


def _avg_pairwise_sim(members: list[int], records: list[dict]) -> float:
    """Compute average pairwise combined similarity for a set of member indices."""
    if len(members) < 2:
        return 1.0
    total = 0.0
    count = 0
    for i in range(len(members)):
        for j in range(i + 1, len(members)):
            combined, _, _ = _combined_sim(records[members[i]], records[members[j]])
            total += combined
            count += 1
    return total / count if count else 0.0


def _validate_cohesion(
    cluster: list[tuple[dict, float, float, float]],
    records: list[dict],
    cohesion_threshold: float,
) -> tuple[list[tuple[dict, float, float, float]], float]:
    """Validate that a cluster is internally cohesive (not just chain-linked).

    Returns ``(cluster, avg_pairwise_sim)``.  If avg pairwise similarity is
    below ``cohesion_threshold``, returns an empty list (cluster is discarded)
    together with the computed avg so callers can log it.

    Rationale: union-find can chain A–B (sim=0.6) and B–C (sim=0.55) into
    {A,B,C} even when A–C similarity is 0.0.  Requiring minimum average
    pairwise cohesion eliminates these misleading transitive clusters.
    """
    # Reconstruct member indices by matching record IDs back to ``records``
    id_to_idx = {r["id"]: i for i, r in enumerate(records)}
    member_indices = [
        id_to_idx[rec["id"]] for rec, *_ in cluster if rec["id"] in id_to_idx
    ]
    avg = _avg_pairwise_sim(member_indices, records)
    if avg < cohesion_threshold:
        return [], avg
    return cluster, avg


# ---------------------------------------------------------------------------
# Git signal extraction
# ---------------------------------------------------------------------------


def _git_signals(repo_dir: Path, since: str | None, until: str | None) -> list[str]:
    """Return commit messages near a date range that suggest regressions."""
    pattern = r"fix:|revert:|again|broke|regress"
    try:
        cmd = ["git", "-C", str(repo_dir), "log", "--oneline"]
        if since:
            cmd += [f"--after={since}"]
        if until:
            cmd += [f"--before={until}"]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        if result.returncode != 0:
            return []
        matches = []
        for line in result.stdout.splitlines():
            if re.search(pattern, line, re.IGNORECASE):
                matches.append(line.strip())
        return matches
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return []


# ---------------------------------------------------------------------------
# Cluster theme derivation
# ---------------------------------------------------------------------------


def _cluster_theme(cluster: list[tuple[dict, float, float, float]]) -> str:
    """Derive a short theme label from shared tags or top TF-IDF terms."""
    all_tags: list[str] = []
    for rec, *_ in cluster:
        all_tags.extend(t.lower() for t in rec["tags"])
    if all_tags:
        tag_counts = Counter(all_tags)
        # Use the most common tag(s) as the theme
        most_common = tag_counts.most_common(3)
        return " / ".join(tag for tag, _ in most_common)

    # Fall back to top TF-IDF terms across the cluster
    all_terms: Counter = Counter()
    for rec, *_ in cluster:
        all_terms.update(rec.get("tfidf", {}))
    if all_terms:
        return " / ".join(t for t, _ in all_terms.most_common(3))

    return "unclassified"


# ---------------------------------------------------------------------------
# Suggested action
# ---------------------------------------------------------------------------


def _suggest_action(cluster: list[tuple[dict, float, float, float]]) -> str:
    """Return a human-readable suggested action for a cluster."""
    records = [rec for rec, *_ in cluster]
    mitigations = [r["mitigation_type"] for r in records]
    m_set = set(mitigations)
    n = len(records)

    if m_set == {"structural"}:
        return (
            f"All {n} entries are already structural mitigations. "
            "Review whether they cover the same invariant and consolidate if so."
        )
    if m_set == {"convention"}:
        return (
            f"All {n} entries are convention-level mitigations. "
            "Consolidate into a single conventions.md entry, then assess whether "
            "a structural mitigation (test / type constraint) is now warranted."
        )
    if "ambient-awareness" in m_set and "structural" not in m_set:
        # All ambient or mix of ambient+convention
        ambient_count = mitigations.count("ambient-awareness")
        return (
            f"{ambient_count} of {n} entries are ambient-awareness on overlapping topics. "
            "Promote to a single conventions.md entry OR convert to a structural "
            "mitigation (e.g., a test that validates the invariant these entries describe)."
        )
    if "structural" in m_set and "ambient-awareness" in m_set:
        return (
            "Mixed cluster: some entries are structural, some are ambient-awareness. "
            "Check whether the structural mitigation fully covers the ambient-awareness cases. "
            "If so, mark the ambient-awareness entries as superseded and remove them."
        )
    # Generic fallback
    return (
        f"Cluster of {n} related entries. Review for consolidation into a single "
        "convention or structural mitigation."
    )


# ---------------------------------------------------------------------------
# Report formatting
# ---------------------------------------------------------------------------


def _format_cluster_block(
    cluster: list[tuple[dict, float, float, float]],
    avg_cohesion: float,
    cluster_idx: int,
    include_git: bool,
    repo_dir: Path | None,
) -> list[str]:
    """Render a single cluster block into markdown lines."""
    lines: list[str] = []
    theme = _cluster_theme(cluster)
    sims = [s for _, s, _, _ in cluster if s < 1.0]
    max_sim = max(sims) if sims else 0.0
    tag_sims = [ts for _, _, ts, _ in cluster if ts < 1.0]
    term_sims = [ks for _, _, _, ks in cluster if ks < 1.0]
    avg_tag = sum(tag_sims) / len(tag_sims) if tag_sims else 0.0
    avg_term = sum(term_sims) / len(term_sims) if term_sims else 0.0

    lines.append(f"### Cluster {cluster_idx}: {theme}")
    lines.append(
        f"**Similarity**: {max_sim:.2f} (tags={avg_tag:.2f}, terms={avg_term:.2f}, "
        f"cohesion={avg_cohesion:.2f})"
    )
    lines.append("**Entries**:")
    for rec, _sim, _tag_sim, _term_sim in cluster:
        entry_id = rec["id"]
        date = rec["date"] or "undated"
        title = rec["title"]
        mit = rec["mitigation_type"]
        lines.append(f'- {entry_id} ({date}): "{title}" [mitigation_type: {mit}]')

    if include_git and repo_dir:
        dates = sorted(r["date"] for r, *_ in cluster if r.get("date"))
        since = dates[0] if dates else None
        until = dates[-1] if dates else None
        git_hits = _git_signals(repo_dir, since, until)
        if git_hits:
            lines.append(
                "**Git signals** (fix/revert/regress commits near these dates):"
            )
            for g in git_hits[:5]:
                lines.append(f"  - `{g}`")

    lines.append(f"**Suggested action**: {_suggest_action(cluster)}")
    lines.append("")
    return lines


def _format_report(
    records: list[dict],
    clusters: list[tuple[list[tuple[dict, float, float, float]], float]],
    standalone: list[dict],
    living_dir: Path,
    include_git: bool,
    repo_dir: Path | None,
    strong_threshold: float = 0.65,
    review_threshold: float = 0.45,
) -> str:
    """Format the recurrence report with tiered bands.

    Clusters are split into:
    - **Strong** (max_sim >= strong_threshold): high-confidence recurrences,
      promotion suggested.
    - **Review** (max_sim >= review_threshold and < strong_threshold): possible
      recurrences requiring human judgment.
    """
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    n_entries = len(records)
    n_flagged = sum(len(c) for c, _ in clusters)
    n_clusters = len(clusters)

    lines: list[str] = [
        "# Recurrence Detection Report",
        f"Generated: {now_iso}",
        f"Living dir: {living_dir}",
        f"Thresholds: strong>={strong_threshold:.2f}, review>={review_threshold:.2f}",
        "",
        "## Summary",
        (
            f"{n_entries} entries parsed, {n_flagged} flagged "
            f"in {n_clusters} potential recurrence cluster{'s' if n_clusters != 1 else ''}."
        ),
        "",
    ]

    # Split clusters into bands based on their max pairwise similarity
    strong_clusters: list[tuple[list[tuple[dict, float, float, float]], float]] = []
    review_clusters: list[tuple[list[tuple[dict, float, float, float]], float]] = []
    for cluster, avg_cohesion in clusters:
        sims = [s for _, s, _, _ in cluster if s < 1.0]
        max_sim = max(sims) if sims else 0.0
        if max_sim >= strong_threshold:
            strong_clusters.append((cluster, avg_cohesion))
        elif max_sim >= review_threshold:
            review_clusters.append((cluster, avg_cohesion))
        # Below review_threshold: cohesion-validated but low signal — skip

    global_idx = 1

    if strong_clusters:
        lines.append("## Strong recurrence clusters")
        lines.append(
            f"*{len(strong_clusters)} cluster{'s' if len(strong_clusters) != 1 else ''} "
            f"with similarity >= {strong_threshold:.2f}. "
            "Suggested action: Convert to convention or structural mitigation.*"
        )
        lines.append("")
        for cluster, avg_cohesion in strong_clusters:
            lines.extend(
                _format_cluster_block(
                    cluster, avg_cohesion, global_idx, include_git, repo_dir
                )
            )
            global_idx += 1
    else:
        lines.append("## Strong recurrence clusters")
        lines.append("")
        lines.append(
            f"No strong-band clusters detected (threshold >= {strong_threshold:.2f})."
        )
        lines.append("")

    if review_clusters:
        lines.append("## Review-band clusters")
        lines.append(
            f"*{len(review_clusters)} cluster{'s' if len(review_clusters) != 1 else ''} "
            f"with similarity >= {review_threshold:.2f} and < {strong_threshold:.2f}. "
            "Suggested action: Human review recommended — possible recurrence on weak signal.*"
        )
        lines.append("")
        for cluster, avg_cohesion in review_clusters:
            lines.extend(
                _format_cluster_block(
                    cluster, avg_cohesion, global_idx, include_git, repo_dir
                )
            )
            global_idx += 1
    else:
        lines.append("## Review-band clusters")
        lines.append("")
        lines.append(
            f"No review-band clusters detected "
            f"(threshold >= {review_threshold:.2f} and < {strong_threshold:.2f})."
        )
        lines.append("")

    lines.append("## Stand-alone entries (no recurrence)")
    lines.append("")
    if standalone:
        lines.append(f"{len(standalone)} entries with no near-duplicates.")
        lines.append("")
        for rec in standalone:
            entry_id = rec["id"]
            date = rec["date"] or "undated"
            title = rec["title"]
            mit = rec["mitigation_type"]
            lines.append(f'- {entry_id} ({date}): "{title}" [mitigation_type: {mit}]')
    else:
        lines.append("All entries were grouped into clusters.")

    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main() -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Scan .living/learnings.md for near-duplicate entries and "
            "output a recurrence report with promotion suggestions."
        )
    )
    parser.add_argument(
        "--living-dir",
        required=True,
        type=Path,
        metavar="PATH",
        help="Path to the .living/ directory.",
    )
    parser.add_argument(
        "--threshold",
        type=float,
        default=None,
        metavar="FLOAT",
        help=(
            "Backward-compatible alias: sets both --strong-threshold and "
            "--review-threshold to the same value (0.0–1.0). "
            "If specified, overrides the individual band thresholds."
        ),
    )
    parser.add_argument(
        "--strong-threshold",
        type=float,
        default=0.65,
        metavar="FLOAT",
        help=(
            "Minimum combined similarity for a high-confidence 'strong' recurrence "
            "cluster (default: 0.65). Suggested action: promote to convention or "
            "structural mitigation."
        ),
    )
    parser.add_argument(
        "--review-threshold",
        type=float,
        default=0.45,
        metavar="FLOAT",
        help=(
            "Minimum combined similarity for a 'review-band' cluster requiring human "
            "judgment (default: 0.45). Clusters below this value are suppressed."
        ),
    )
    parser.add_argument(
        "--cohesion-threshold",
        type=float,
        default=0.4,
        metavar="FLOAT",
        help=(
            "Minimum average pairwise similarity within a cluster (default: 0.4). "
            "Clusters that fail this check are discarded as chain-linked artifacts."
        ),
    )
    parser.add_argument(
        "--report-out",
        type=Path,
        default=None,
        metavar="FILE",
        help="Write the report to FILE instead of stdout.",
    )
    parser.add_argument(
        "--include-git-signals",
        action="store_true",
        default=False,
        help=(
            "Attempt to query git log in the repo containing --living-dir "
            "for fix/revert/regress commits near clustered entry dates."
        ),
    )

    args = parser.parse_args()

    living_dir: Path = args.living_dir.resolve()
    learnings_path = living_dir / "learnings.md"

    if not learnings_path.exists():
        print(
            f"error: {learnings_path} not found. "
            "Pass a valid --living-dir that contains learnings.md.",
            file=sys.stderr,
        )
        sys.exit(3)

    # Resolve thresholds: --threshold is a backward-compatible alias
    def _clamp(v: float) -> float:
        return max(0.0, min(1.0, v))

    if args.threshold is not None:
        strong_threshold = _clamp(args.threshold)
        review_threshold = _clamp(args.threshold)
    else:
        strong_threshold = _clamp(args.strong_threshold)
        review_threshold = _clamp(args.review_threshold)

    cohesion_threshold = _clamp(args.cohesion_threshold)

    # union-find scan threshold = review_threshold (lowest band to consider)
    scan_threshold = min(strong_threshold, review_threshold)

    # Parse entries
    records = collect_learning_records(learnings_path)
    if not records:
        report = (
            "# Recurrence Detection Report\n"
            f"Generated: {datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}\n"
            f"Living dir: {living_dir}\n\n"
            "## Summary\n"
            "0 entries parsed. Nothing to analyse.\n"
        )
        if args.report_out:
            args.report_out.write_text(report, encoding="utf-8")
        else:
            print(report, end="")
        sys.exit(0)

    # Build TF-IDF vectors
    records = _build_tfidf(records)

    # Detect clusters (returns list of (cluster, avg_cohesion) tuples)
    clusters = _union_find_cluster(records, scan_threshold, cohesion_threshold)
    # Sort clusters largest-first
    clusters.sort(key=lambda c: -len(c[0]))

    # Identify stand-alone entries (not in any cohesion-validated cluster)
    clustered_ids = {r["id"] for cluster, _ in clusters for r, *_ in cluster}
    standalone = [r for r in records if r["id"] not in clustered_ids]

    # Derive repo_dir for git signals (walk up from living_dir)
    repo_dir: Path | None = None
    if args.include_git_signals:
        candidate = living_dir.parent
        while candidate != candidate.parent:
            if (candidate / ".git").exists():
                repo_dir = candidate
                break
            candidate = candidate.parent

    report = _format_report(
        records,
        clusters,
        standalone,
        living_dir,
        args.include_git_signals,
        repo_dir,
        strong_threshold=strong_threshold,
        review_threshold=review_threshold,
    )

    if args.report_out:
        args.report_out.parent.mkdir(parents=True, exist_ok=True)
        args.report_out.write_text(report, encoding="utf-8")
        print(f"Report written to {args.report_out}", file=sys.stderr)
    else:
        print(report, end="")

    sys.exit(0)


if __name__ == "__main__":
    main()
